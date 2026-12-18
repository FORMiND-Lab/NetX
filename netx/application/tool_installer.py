"""Private EDA toolchain installer for NetX (`netx install-tools`).

Installs missing EDA binaries (`yosys`, `yosys-abc`, `bitwuzla`, `iverilog`,
`vvp`, `sby`, `arisca`) into NetX's private toolchain directory
(`~/.netx/toolchain`, overridable via `NETX_TOOLCHAIN_DIR` or `--toolchain-dir`).

Strategy:
  1. Download verified prebuilt `netx-toolchain-<platform>.tar.gz` from GitHub Releases
     (or use explicit `--bundle <path-or-url>`).
  2. If no prebuilt bundle exists for this platform/release, fall back to YosysHQ
     OSS CAD Suite (+ optional source Arisca build if `git` and `cargo` are available),
     still isolated inside `~/.netx/toolchain`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request

from netx import __version__
from netx.application.toolchain import diagnose_environment, ensure_tool_path, toolchain_dir

CORE_EDA_TOOLS = ('yosys', 'yosys-abc', 'bitwuzla', 'iverilog', 'vvp', 'sby')
ARISCA_REPO = 'https://github.com/LittleBlackCQ/arisca.git'
ARISCA_REV = 'ba259cd574a38e1770acd5edca18f4658183bb03'
OSS_CAD_RELEASE_API = 'https://api.github.com/repos/YosysHQ/oss-cad-suite-build/releases?per_page=50'
NETX_RELEASE_BY_TAG_API = 'https://api.github.com/repos/FORMiND-Lab/NetX/releases/tags/v{version}'
NETX_RELEASE_LATEST_API = 'https://api.github.com/repos/FORMiND-Lab/NetX/releases/latest'


def _detect_platform() -> str | None:
    mapping = {
        ('Linux', 'x86_64'): 'linux-x64',
        ('Linux', 'amd64'): 'linux-x64',
        ('Linux', 'aarch64'): 'linux-arm64',
        ('Linux', 'arm64'): 'linux-arm64',
        ('Darwin', 'arm64'): 'darwin-arm64',
        ('Darwin', 'x86_64'): 'darwin-x64',
    }
    return mapping.get((platform.system(), platform.machine().lower()))


def is_managed_toolchain_dir(path: Path) -> bool:
    """Return True iff `path` is a NetX-managed toolchain directory."""
    mf = path / 'manifest.json'
    if not mf.is_file():
        return False
    try:
        data = json.loads(mf.read_text(encoding='utf-8'))
        return isinstance(data, dict) and data.get('managed_by') == 'netx'
    except (OSError, ValueError):
        return False


def _gh_headers(url: str) -> dict[str, str]:
    headers = {'User-Agent': 'netx-cli'}
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token and url.startswith('https://api.github.com/'):
        headers['Authorization'] = f'Bearer {token}'
    if url.startswith('https://api.github.com/'):
        headers['Accept'] = 'application/vnd.github+json'
    return headers


def _fetch_json(url: str, timeout: float = 30.0) -> dict:
    req = urllib.request.Request(url, headers=_gh_headers(url))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _download_file(url: str, dst: Path, timeout: float = 600.0) -> str:
    req = urllib.request.Request(url, headers=_gh_headers(url))
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=timeout) as resp, dst.open('wb') as out:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            h.update(chunk)
    return h.hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _safe_extract_tar(tar: tarfile.TarFile, dest: Path, *, skip_outside_links: bool = False) -> None:
    dest_resolved = dest.resolve()
    safe_members: list[tarfile.TarInfo] = []
    for member in tar.getmembers():
        target = (dest / member.name).resolve()
        if target != dest_resolved and dest_resolved not in target.parents:
            raise RuntimeError(f'unsafe tar archive entry: {member.name}')
        if member.issym() or member.islnk():
            link_base = target.parent if member.issym() else dest_resolved
            link_target = (link_base / member.linkname).resolve()
            if link_target != dest_resolved and dest_resolved not in link_target.parents:
                if skip_outside_links:
                    continue
                raise RuntimeError(f'unsafe tar link target: {member.name} -> {member.linkname}')
        safe_members.append(member)
    if hasattr(tarfile, 'data_filter'):
        if skip_outside_links:
            def _filt(member: tarfile.TarInfo, dest_path: str):
                try:
                    return tarfile.data_filter(member, dest_path)
                except (tarfile.LinkOutsideDestinationError, tarfile.AbsoluteLinkError, tarfile.SpecialFileError):
                    return None
            tar.extractall(path=dest, members=safe_members, filter=_filt)
        else:
            tar.extractall(path=dest, members=safe_members, filter='data')
    else:
        tar.extractall(path=dest, members=safe_members)


def _assert_safe_toolchain_target(tc_dir: Path) -> None:
    """Refuse to overwrite or claim a non-empty directory not owned by NetX (e.g. ~/.local)."""
    if tc_dir.exists() and not is_managed_toolchain_dir(tc_dir):
        if not tc_dir.is_dir() or any(tc_dir.iterdir()):
            raise RuntimeError(
                f'refusing to overwrite non-empty unmanaged directory {tc_dir}; '
                'use an empty directory or default ~/.netx/toolchain'
            )


def _write_relocatable_wrapper(path: Path, rel_target: str, comment: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    path.write_text(
        f'#!/bin/sh\n# {comment}\nHERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\nexec "$HERE/{rel_target}" "$@"\n',
        encoding='utf-8',
    )
    path.chmod(0o755)


def _write_manifest(tc_dir: Path, payload: dict) -> None:
    existing: dict = {}
    mf = tc_dir / 'manifest.json'
    if mf.is_file():
        try:
            loaded = json.loads(mf.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            pass
    existing.update({
        'schema': 'netx.toolchain.v1',
        'managed_by': 'netx',
        'installed_at': datetime.now(timezone.utc).isoformat(),
        **payload,
    })
    mf.write_text(json.dumps(existing, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def _find_prebuilt_bundle_release(plat: str) -> tuple[str, str, str] | None:
    """Return `(asset_name, asset_url, sha256_url)` for `netx-toolchain-<plat>.tar.gz`, or None."""
    target_name = f'netx-toolchain-{plat}.tar.gz'
    sha_name = f'{target_name}.sha256'
    urls = (
        NETX_RELEASE_BY_TAG_API.format(version=__version__),
        NETX_RELEASE_LATEST_API,
        'https://api.github.com/repos/FORMiND-Lab/NetX/releases/tags/toolchain-latest',
    )
    for api_url in urls:
        try:
            rel = _fetch_json(api_url, timeout=15.0)
        except Exception:
            continue
        assets = {a.get('name'): a.get('browser_download_url') for a in rel.get('assets', []) if isinstance(a, dict)}
        if assets.get(target_name) and assets.get(sha_name):
            return target_name, assets[target_name], assets[sha_name]
    return None


def _install_prebuilt_bundle(tc_dir: Path, *, bundle: str | None, plat: str | None, log_fn) -> dict | None:
    """Install a prebuilt minimal NetX toolchain bundle into `tc_dir`. Returns None if unavailable."""
    _assert_safe_toolchain_target(tc_dir)
    expected_sha: str | None = None
    with tempfile.TemporaryDirectory(prefix='netx-bundle-') as tmp:
        tmp_path = Path(tmp)
        if bundle:
            if bundle.startswith(('https://', 'http://')):
                asset_name = Path(bundle.split('?', 1)[0]).name or 'netx-toolchain.tar.gz'
                archive = tmp_path / asset_name
                log_fn(f'Downloading toolchain bundle {bundle} ...')
                actual_sha = _download_file(bundle, archive)
            else:
                archive = Path(bundle).expanduser().resolve()
                if not archive.is_file():
                    raise FileNotFoundError(f'toolchain bundle not found: {bundle}')
                asset_name = archive.name
                actual_sha = _sha256_file(archive)
                log_fn(f'Using local NetX toolchain bundle: {archive}')
        else:
            if not plat:
                return None
            found = _find_prebuilt_bundle_release(plat)
            if not found:
                return None
            asset_name, asset_url, sha_url = found
            archive = tmp_path / asset_name
            log_fn(f'Downloading prebuilt NetX toolchain ({asset_name}) ...')
            actual_sha = _download_file(asset_url, archive)
            sha_file = tmp_path / f'{asset_name}.sha256'
            _download_file(sha_url, sha_file, timeout=30.0)
            tokens = sha_file.read_text(encoding='utf-8').strip().split()
            expected_sha = tokens[0].lower() if tokens else ''
            if len(expected_sha) != 64 or actual_sha.lower() != expected_sha:
                raise RuntimeError(
                    f'SHA-256 verification failed for {asset_name}: expected {expected_sha or "<empty>"}, got {actual_sha}'
                )

        tc_dir.parent.mkdir(parents=True, exist_ok=True)
        stage_wrap = Path(tempfile.mkdtemp(prefix='.netx-tc-stage-', dir=str(tc_dir.parent)))
        try:
            with tarfile.open(archive, 'r:*') as tar:
                _safe_extract_tar(tar, stage_wrap)
            staged = stage_wrap / 'netx-toolchain' if (stage_wrap / 'netx-toolchain' / 'bin').is_dir() else stage_wrap
            if not (staged / 'bin').is_dir():
                raise RuntimeError(f'toolchain bundle {asset_name} is missing bin/ directory')
            _write_manifest(staged, {
                'platform': plat or 'custom',
                'source': 'prebuilt-bundle',
                'asset': asset_name,
                'archive_sha256': actual_sha,
            })
            if tc_dir.exists():
                shutil.rmtree(tc_dir)
            if staged != stage_wrap:
                staged.rename(tc_dir)
                shutil.rmtree(stage_wrap, ignore_errors=True)
            else:
                stage_wrap.rename(tc_dir)
        except Exception:
            shutil.rmtree(stage_wrap, ignore_errors=True)
            raise

    bins = sorted(p.name for p in (tc_dir / 'bin').iterdir() if p.is_file())
    log_fn(f'Installed private NetX toolchain into {tc_dir} (tools: {", ".join(bins)})')
    return {'status': 'installed', 'source': 'prebuilt-bundle', 'asset': asset_name, 'toolchain_dir': str(tc_dir), 'binaries': bins}


def _install_oss_cad_suite(tc_dir: Path, *, plat: str | None, log_fn) -> dict:
    _assert_safe_toolchain_target(tc_dir)
    if not plat:
        return {
            'status': 'skipped',
            'reason': f'unsupported OS/arch ({platform.system()}/{platform.machine()}); install yosys and yosys-abc manually',
        }
    log_fn(f'Querying recent YosysHQ/oss-cad-suite-build releases for {plat}...')
    asset_url = asset_name = None
    for page in range(1, 4):
        raw_rels = _fetch_json(f'{OSS_CAD_RELEASE_API}&page={page}')
        releases = raw_rels if isinstance(raw_rels, list) else [raw_rels]
        if not releases:
            break
        for rel in releases:
            if not isinstance(rel, dict) or rel.get('draft'):
                continue
            for asset in rel.get('assets', []):
                name = asset.get('name', '')
                if f'oss-cad-suite-{plat}-' in name and name.endswith('.tgz'):
                    asset_url = asset.get('browser_download_url')
                    asset_name = name
                    break
            if asset_url:
                break
        if asset_url:
            break
    if not asset_url:
        return {'status': 'failed', 'reason': f'no OSS CAD Suite asset found for {plat}'}

    tc_dir.mkdir(parents=True, exist_ok=True)
    bin_dir = tc_dir / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='netx-osscad-') as tmp:
        tarball = Path(tmp) / (asset_name or 'oss-cad-suite.tgz')
        log_fn(f'Downloading {asset_url} ...')
        archive_sha = _download_file(asset_url, tarball)
        log_fn(f'Extracting OSS CAD Suite into {tc_dir / "oss-cad-suite"} ...')
        target_dir = tc_dir / 'oss-cad-suite'
        if target_dir.exists():
            shutil.rmtree(target_dir)
        with tarfile.open(tarball, 'r:gz') as tar:
            _safe_extract_tar(tar, tc_dir, skip_outside_links=True)

    installed_bins: list[str] = []
    for tool in ('yosys', 'yosys-abc', 'bitwuzla', 'sby', 'yosys-smtbmc', 'iverilog', 'vvp'):
        src = tc_dir / 'oss-cad-suite' / 'bin' / tool
        if src.is_file():
            wrap = bin_dir / tool
            _write_relocatable_wrapper(wrap, f'../oss-cad-suite/bin/{tool}', f'netx-toolchain: {asset_name}')
            installed_bins.append(str(wrap))
    _write_manifest(tc_dir, {'platform': plat, 'source': 'oss-cad-suite', 'oss_cad_suite_asset': asset_name, 'oss_cad_suite_sha256': archive_sha})
    log_fn(f'Installed OSS CAD Suite tools into {bin_dir}: {", ".join(Path(b).name for b in installed_bins)}')
    return {'status': 'installed', 'asset': asset_name, 'binaries': installed_bins, 'toolchain_dir': str(tc_dir)}


def _install_arisca(tc_dir: Path, *, log_fn) -> dict:
    _assert_safe_toolchain_target(tc_dir)
    git_bin = shutil.which('git')
    if not git_bin:
        return {'status': 'skipped', 'reason': 'git not found on PATH'}
    cargo_bin = shutil.which('cargo') or (str(Path.home() / '.cargo' / 'bin' / 'cargo') if (Path.home() / '.cargo' / 'bin' / 'cargo').is_file() else None)
    if not cargo_bin:
        return {
            'status': 'skipped',
            'reason': 'cargo (Rust toolchain) not found; install Rust via https://rustup.rs and re-run `netx install-tools` for wide multiplier SCA',
        }

    with tempfile.TemporaryDirectory(prefix='netx-arisca-') as tmp:
        src_dir = Path(tmp) / 'arisca-src'
        log_fn(f'Cloning Arisca ({ARISCA_REPO}) ...')
        r = subprocess.run([git_bin, 'clone', '--recursive', ARISCA_REPO, str(src_dir)], capture_output=True, text=True)
        if r.returncode != 0:
            return {'status': 'failed', 'reason': (r.stderr or r.stdout).strip()[:400]}
        log_fn(f'Building Arisca release binary at {ARISCA_REV[:10]} ...')
        for gcmd in (
            [git_bin, '-C', str(src_dir), 'checkout', ARISCA_REV],
            [git_bin, '-C', str(src_dir), 'submodule', 'sync', '--recursive'],
            [git_bin, '-C', str(src_dir), 'submodule', 'update', '--init', '--recursive'],
        ):
            gr = subprocess.run(gcmd, capture_output=True, text=True)
            if gr.returncode != 0:
                return {'status': 'failed', 'reason': (gr.stderr or gr.stdout).strip()[:400]}

        env = dict(os.environ)
        env['PATH'] = f"{Path(cargo_bin).parent}:{env.get('PATH', '')}"
        build = subprocess.run([cargo_bin, 'build', '--release'], cwd=str(src_dir), env=env, capture_output=True, text=True)
        if build.returncode != 0:
            return {'status': 'failed', 'reason': (build.stderr or build.stdout).strip()[-400:]}
        exe = src_dir / 'target' / 'release' / 'arisca'
        if not exe.is_file():
            return {'status': 'failed', 'reason': 'cargo build succeeded without target/release/arisca'}

        arisca_dir = tc_dir / 'arisca'
        arisca_dir.mkdir(parents=True, exist_ok=True)
        dst_exe = arisca_dir / 'arisca'
        shutil.copy2(exe, dst_exe)
        dst_exe.chmod(0o755)
        for extra in ('LICENSE', 'portfolio.toml'):
            if (src_dir / extra).is_file():
                shutil.copy2(src_dir / extra, arisca_dir / extra)

    wrap = tc_dir / 'bin' / 'arisca'
    _write_relocatable_wrapper(wrap, '../arisca/arisca', f'netx-toolchain: arisca {ARISCA_REV[:10]}')
    _write_manifest(tc_dir, {'arisca_rev': ARISCA_REV})
    log_fn(f'Installed arisca -> {wrap}')
    return {'status': 'installed', 'path': str(wrap), 'toolchain_dir': str(tc_dir)}


def install_eda_tools(
    *,
    prefix: str | Path | None = None,
    toolchain_root: str | Path | None = None,
    bundle: str | None = None,
    skip_eda: bool = False,
    skip_arisca: bool = False,
    check_only: bool = False,
    quiet: bool = False,
) -> dict:
    """Probe local EDA tools and install missing binaries into `~/.netx/toolchain`."""
    eff_dir = Path(toolchain_root or prefix).expanduser().resolve() if (toolchain_root or prefix) else toolchain_dir()
    eff_bundle = (bundle or os.environ.get('NETX_TOOLCHAIN_BUNDLE') or '').strip() or None

    prev_tc = os.environ.get('NETX_TOOLCHAIN_DIR')
    prev_path = os.environ.get('PATH')
    overridden = eff_dir != toolchain_dir()
    if overridden:
        os.environ['NETX_TOOLCHAIN_DIR'] = str(eff_dir)

    try:
        ensure_tool_path()
        before = diagnose_environment()
        bins = before['binaries']
        have_eda = all(bins.get(t, {}).get('available') for t in CORE_EDA_TOOLS)
        have_arisca = bool(bins.get('arisca', {}).get('available'))

        def _log(msg: str) -> None:
            if not quiet:
                print(f'[netx-tools] {msg}', file=sys.stderr, flush=True)

        if check_only:
            return {
                'status': 'ready' if before['ready'] else 'missing_tools',
                'ready': before['ready'],
                'toolchain_dir': str(eff_dir),
                'prefix': str(eff_dir),
                'check_only': True,
                'binaries': {k: {'available': v['available'], 'path': v['path'], 'source': v.get('source'), 'required': v['required']} for k, v in bins.items()},
                'missing_required': before['missing_required'],
                'missing_optional': before['missing_optional'],
            }

        actions: dict[str, dict] = {}
        plat = _detect_platform()
        need_any = (not skip_eda and not have_eda) or (not skip_arisca and not have_arisca)

        if eff_bundle or (need_any and not skip_eda and not skip_arisca):
            try:
                bundle_res = _install_prebuilt_bundle(eff_dir, bundle=eff_bundle, plat=plat, log_fn=_log)
                if bundle_res is not None:
                    actions['prebuilt_bundle'] = bundle_res
            except Exception as exc:
                if eff_bundle:
                    raise
                actions['prebuilt_bundle'] = {'status': 'fallback', 'reason': str(exc)[:300]}

        ensure_tool_path()
        mid = diagnose_environment()['binaries']
        have_eda = all(mid.get(t, {}).get('available') for t in CORE_EDA_TOOLS)
        have_arisca = bool(mid.get('arisca', {}).get('available'))

        if not skip_eda:
            if have_eda:
                if 'prebuilt_bundle' not in actions or actions['prebuilt_bundle'].get('status') != 'installed':
                    _log('Reusing existing EDA binaries (yosys, yosys-abc, bitwuzla, iverilog, vvp, sby).')
                    actions['oss_cad_suite'] = {'status': 'reused'}
            else:
                try:
                    actions['oss_cad_suite'] = _install_oss_cad_suite(eff_dir, plat=plat, log_fn=_log)
                except Exception as exc:
                    actions['oss_cad_suite'] = {'status': 'failed', 'reason': str(exc)[:400]}
        else:
            actions['oss_cad_suite'] = {'status': 'skipped'}

        if not skip_arisca:
            if have_arisca:
                if 'prebuilt_bundle' not in actions or actions['prebuilt_bundle'].get('status') != 'installed':
                    _log(f"Reusing existing arisca ({mid['arisca']['path']}).")
                    actions['arisca'] = {'status': 'reused', 'path': mid['arisca']['path']}
            else:
                try:
                    actions['arisca'] = _install_arisca(eff_dir, log_fn=_log)
                except Exception as exc:
                    actions['arisca'] = {'status': 'failed', 'reason': str(exc)[:400]}
        else:
            actions['arisca'] = {'status': 'skipped'}

        ensure_tool_path()
        after = diagnose_environment()
        return {
            'status': 'ready' if after['ready'] else 'incomplete',
            'ready': after['ready'],
            'toolchain_dir': str(eff_dir),
            'prefix': str(eff_dir),
            'actions': actions,
            'missing_required': after['missing_required'],
            'missing_optional': after['missing_optional'],
            'binaries': {k: {'available': v['available'], 'path': v['path'], 'source': v.get('source')} for k, v in after['binaries'].items()},
        }
    finally:
        if overridden:
            if prev_tc is None:
                os.environ.pop('NETX_TOOLCHAIN_DIR', None)
            else:
                os.environ['NETX_TOOLCHAIN_DIR'] = prev_tc
            if prev_path is None:
                os.environ.pop('PATH', None)
            else:
                os.environ['PATH'] = prev_path
