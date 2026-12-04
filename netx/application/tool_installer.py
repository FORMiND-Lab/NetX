"""Built-in probe-first EDA toolchain installer for NetX (`netx install-tools`).

Reuses existing local `yosys`, `yosys-abc`, `bitwuzla`, and `arisca` binaries
and installs only what is missing into `<prefix>/opt` + `<prefix>/bin`.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

from netx.application.toolchain import diagnose_environment, ensure_tool_path

ARISCA_REPO = 'https://github.com/LittleBlackCQ/arisca.git'
ARISCA_REV = 'ba259cd574a38e1770acd5edca18f4658183bb03'
OSS_CAD_RELEASE_API = 'https://api.github.com/repos/YosysHQ/oss-cad-suite-build/releases/latest'


def _detect_oss_cad_platform() -> str | None:
    sys_name = platform.system()
    machine = platform.machine().lower()
    mapping = {
        ('Linux', 'x86_64'): 'linux-x64',
        ('Linux', 'amd64'): 'linux-x64',
        ('Linux', 'aarch64'): 'linux-arm64',
        ('Linux', 'arm64'): 'linux-arm64',
        ('Darwin', 'arm64'): 'darwin-arm64',
        ('Darwin', 'x86_64'): 'darwin-x64',
    }
    return mapping.get((sys_name, machine))


def _fetch_json(url: str, timeout: float = 30.0) -> dict:
    headers = {'User-Agent': 'netx-cli'}
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token and 'api.github.com' in url:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _safe_extract_tar(tar: tarfile.TarFile, dest: Path) -> None:
    dest_resolved = dest.resolve()
    for member in tar.getmembers():
        target = (dest / member.name).resolve()
        if target != dest_resolved and dest_resolved not in target.parents:
            raise RuntimeError(f'unsafe tar archive entry: {member.name}')
    if sys.version_info >= (3, 12):
        tar.extractall(path=dest, filter='data')
    else:
        tar.extractall(path=dest)


def _install_oss_cad_suite(prefix: Path, *, log_fn) -> dict:
    plat = _detect_oss_cad_platform()
    if not plat:
        return {
            'status': 'skipped',
            'reason': f'unsupported OS/arch ({platform.system()}/{platform.machine()}); install yosys and yosys-abc manually',
        }
    log_fn(f'Querying latest YosysHQ/oss-cad-suite-build release for {plat}...')
    rel = _fetch_json(OSS_CAD_RELEASE_API)
    asset_url = None
    asset_name = None
    for asset in rel.get('assets', []):
        name = asset.get('name', '')
        if f'oss-cad-suite-{plat}-' in name and name.endswith('.tgz'):
            asset_url = asset.get('browser_download_url')
            asset_name = name
            break
    if not asset_url:
        return {'status': 'failed', 'reason': f'no OSS CAD Suite asset found for {plat}'}

    opt_dir = prefix / 'opt'
    bin_dir = prefix / 'bin'
    opt_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='netx-osscad-') as tmp:
        tarball = Path(tmp) / (asset_name or 'oss-cad-suite.tgz')
        log_fn(f'Downloading {asset_url} ...')
        req = urllib.request.Request(asset_url, headers={'User-Agent': 'netx-cli'})
        with urllib.request.urlopen(req, timeout=600.0) as resp, tarball.open('wb') as out:
            shutil.copyfileobj(resp, out, length=1024 * 1024)
        log_fn(f'Extracting OSS CAD Suite into {opt_dir / "oss-cad-suite"} ...')
        target_dir = opt_dir / 'oss-cad-suite'
        if target_dir.exists():
            shutil.rmtree(target_dir)
        with tarfile.open(tarball, 'r:gz') as tar:
            _safe_extract_tar(tar, opt_dir)

    installed_bins: list[str] = []
    for tool in ('yosys', 'yosys-abc', 'bitwuzla', 'sby'):
        src = opt_dir / 'oss-cad-suite' / 'bin' / tool
        if src.is_file():
            wrap = bin_dir / tool
            wrap.write_text(f'#!/bin/sh\nexec "{src}" "$@"\n', encoding='utf-8')
            wrap.chmod(0o755)
            installed_bins.append(str(wrap))
    log_fn(f'Installed OSS CAD Suite wrappers into {bin_dir}: {", ".join(Path(b).name for b in installed_bins)}')
    return {'status': 'installed', 'asset': asset_name, 'binaries': installed_bins}


def _install_arisca(prefix: Path, *, log_fn) -> dict:
    git_bin = shutil.which('git')
    if not git_bin:
        return {'status': 'skipped', 'reason': 'git not found on PATH'}
    cargo_bin = shutil.which('cargo')
    if not cargo_bin:
        cand = Path.home() / '.cargo' / 'bin' / 'cargo'
        if cand.is_file():
            cargo_bin = str(cand)
    if not cargo_bin:
        return {
            'status': 'skipped',
            'reason': 'cargo (Rust toolchain) not found; install Rust via https://rustup.rs and re-run `netx install-tools` for wide multiplier SCA',
        }

    opt_dir = prefix / 'opt'
    bin_dir = prefix / 'bin'
    opt_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    src_dir = opt_dir / 'arisca'

    if not (src_dir / '.git').exists():
        log_fn(f'Cloning Arisca ({ARISCA_REPO}) into {src_dir} ...')
        r = subprocess.run([git_bin, 'clone', '--recursive', ARISCA_REPO, str(src_dir)], capture_output=True, text=True)
        if r.returncode != 0:
            return {'status': 'failed', 'reason': (r.stderr or r.stdout).strip()[:400]}

    log_fn(f'Building Arisca release binary at {ARISCA_REV[:10]} ...')
    subprocess.run([git_bin, '-C', str(src_dir), 'fetch', '--all', '--tags'], capture_output=True, text=True)
    subprocess.run([git_bin, '-C', str(src_dir), 'checkout', ARISCA_REV], capture_output=True, text=True)
    subprocess.run([git_bin, '-C', str(src_dir), 'submodule', 'sync', '--recursive'], capture_output=True, text=True)
    subprocess.run([git_bin, '-C', str(src_dir), 'submodule', 'update', '--init', '--recursive'], capture_output=True, text=True)

    env = dict(os.environ)
    env['PATH'] = f"{Path(cargo_bin).parent}:{env.get('PATH', '')}"
    build = subprocess.run([cargo_bin, 'build', '--release'], cwd=str(src_dir), env=env, capture_output=True, text=True)
    if build.returncode != 0:
        return {'status': 'failed', 'reason': (build.stderr or build.stdout).strip()[-400:]}

    exe = src_dir / 'target' / 'release' / 'arisca'
    if not exe.is_file():
        return {'status': 'failed', 'reason': 'cargo build succeeded without target/release/arisca'}
    link = bin_dir / 'arisca'
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(exe)
    log_fn(f'Installed arisca -> {link}')
    return {'status': 'installed', 'path': str(link)}


def install_eda_tools(
    *,
    prefix: str | Path | None = None,
    skip_eda: bool = False,
    skip_arisca: bool = False,
    check_only: bool = False,
    quiet: bool = False,
) -> dict:
    """Probe local EDA tools and install only what is missing into `<prefix>` (default `~/.local`)."""
    eff_prefix = Path(prefix or os.environ.get('NETX_INSTALL_PREFIX') or (Path.home() / '.local')).expanduser().resolve()
    ensure_tool_path()
    # Also ensure chosen prefix/bin is probed
    extra_bin = str(eff_prefix / 'bin')
    if extra_bin not in os.environ.get('PATH', '').split(os.pathsep):
        os.environ['PATH'] = f"{extra_bin}{os.pathsep}{os.environ.get('PATH', '')}"

    before = diagnose_environment()
    bins = before['binaries']
    have_eda = all(bins.get(t, {}).get('available') for t in ('yosys', 'yosys-abc', 'bitwuzla'))
    have_arisca = bool(bins.get('arisca', {}).get('available'))

    def _log(msg: str) -> None:
        if not quiet:
            print(f'[netx-tools] {msg}', file=sys.stderr, flush=True)

    actions: dict[str, dict] = {}
    if check_only:
        return {
            'status': 'ready' if before['ready'] else 'missing_tools',
            'prefix': str(eff_prefix),
            'check_only': True,
            'binaries': {k: {'available': v['available'], 'path': v['path'], 'required': v['required']} for k, v in bins.items()},
            'missing_required': before['missing_required'],
            'missing_optional': before['missing_optional'],
        }

    if not skip_eda:
        if have_eda:
            _log('Reusing existing yosys, yosys-abc, and bitwuzla.')
            actions['oss_cad_suite'] = {'status': 'reused'}
        else:
            try:
                actions['oss_cad_suite'] = _install_oss_cad_suite(eff_prefix, log_fn=_log)
            except Exception as exc:
                actions['oss_cad_suite'] = {'status': 'failed', 'reason': str(exc)[:400]}
    else:
        actions['oss_cad_suite'] = {'status': 'skipped'}

    if not skip_arisca:
        if have_arisca:
            _log(f"Reusing existing arisca ({bins['arisca']['path']}).")
            actions['arisca'] = {'status': 'reused', 'path': bins['arisca']['path']}
        else:
            try:
                actions['arisca'] = _install_arisca(eff_prefix, log_fn=_log)
            except Exception as exc:
                actions['arisca'] = {'status': 'failed', 'reason': str(exc)[:400]}
    else:
        actions['arisca'] = {'status': 'skipped'}

    after = diagnose_environment()
    return {
        'status': 'ready' if after['ready'] else 'incomplete',
        'ready': after['ready'],
        'prefix': str(eff_prefix),
        'actions': actions,
        'missing_required': after['missing_required'],
        'missing_optional': after['missing_optional'],
        'binaries': {k: {'available': v['available'], 'path': v['path']} for k, v in after['binaries'].items()},
    }
