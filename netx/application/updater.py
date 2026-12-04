"""Self-update helper for NetX across `uv tool`, `pip`, and local `git` installations (`netx update`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.request

from netx import __version__

NETX_GITHUB_REPO = 'https://github.com/FORMiND-Lab/NetX.git'
NETX_RELEASES_API = 'https://api.github.com/repos/FORMiND-Lab/NetX/releases/latest'
NETX_TAGS_API = 'https://api.github.com/repos/FORMiND-Lab/NetX/tags?per_page=20'


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def detect_install_mode() -> str:
    """Return 'git' (editable checkout), 'uv_tool' (`uv tool install`), or 'pip'."""
    repo = _repo_root()
    if (repo / '.git').exists() and (repo / 'pyproject.toml').is_file():
        return 'git'
    py_norm = os.path.abspath(sys.executable).replace('\\', '/')
    if '/uv/tools/' in py_norm:
        return 'uv_tool'
    return 'pip'


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _semver_key(tag: str) -> tuple[int, ...]:
    nums = re.findall(r'\d+', tag)
    return tuple(int(n) for n in nums) if nums else (0,)


def _fetch_latest_github_tag(timeout: float = 20.0) -> str | None:
    headers = {'User-Agent': 'netx-cli'}
    try:
        req = urllib.request.Request(NETX_RELEASES_API, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            tag = data.get('tag_name')
            if isinstance(tag, str) and tag.strip():
                return tag.strip()
    except Exception:
        pass
    try:
        req = urllib.request.Request(NETX_TAGS_API, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            items = json.loads(resp.read().decode('utf-8'))
            tags = [it['name'] for it in items if isinstance(it, dict) and isinstance(it.get('name'), str) and it['name'].startswith('v')]
            if tags:
                tags.sort(key=_semver_key, reverse=True)
                return tags[0]
    except Exception:
        pass
    return None


def _read_version_from_file(repo: Path) -> str:
    init_py = repo / 'netx' / '__init__.py'
    if init_py.is_file():
        m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', init_py.read_text(encoding='utf-8'), re.M)
        if m:
            return m.group(1)
    return __version__


def install_cli_wrappers(repo: Path, python_exe: str | None = None, bin_dir: Path | None = None) -> list[str]:
    """Install/refresh lightweight executable wrappers (`netx`, `netx-mcp`, `netx-agent`) into `bin_dir`."""
    py = os.path.abspath(python_exe or sys.executable)
    target_dir = Path(bin_dir or (Path.home() / '.local' / 'bin')).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    for name, mod in (
        ('netx', 'netx.cli'),
        ('netx-mcp', 'netx.server.mcp'),
        ('netx-agent', 'netx.agent.investigator'),
    ):
        wrapper = target_dir / name
        content = (
            '#!/bin/sh\n'
            f'export PYTHONPATH="{repo}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
            f'exec "{py}" -m {mod} "$@"\n'
        )
        wrapper.write_text(content, encoding='utf-8')
        wrapper.chmod(0o755)
        installed.append(str(wrapper))
    return installed


def _refresh_skills_via_python(py_exe: str) -> list[dict]:
    try:
        r = subprocess.run(
            [py_exe, '-c', 'import json; from netx.server.setup_agent import refresh_installed_skills; print(json.dumps(refresh_installed_skills()))'],
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout.strip())
    except Exception:
        pass
    return []


def _update_package_install(
    mode: str,
    *,
    version: str | None,
    release: bool,
    check_only: bool,
) -> dict:
    latest_tag = _fetch_latest_github_tag()
    if version:
        target_ref = version
    elif release:
        if not latest_tag:
            raise RuntimeError('could not fetch latest release tag from GitHub (check network connectivity)')
        target_ref = latest_tag
    else:
        target_ref = latest_tag or 'main'

    latest_ver = latest_tag.lstrip('v') if latest_tag else None
    update_available = bool(
        (version and version.lstrip('v') != __version__)
        or (latest_ver and _semver_key(latest_ver) > _semver_key(__version__))
        or (not latest_ver and not version)
    )

    summary = {
        'install_mode': mode,
        'current_version': __version__,
        'latest_release_tag': latest_tag,
        'target_ref': target_ref,
        'update_available': update_available,
    }
    if check_only:
        summary['status'] = 'update_available' if update_available else 'up_to_date'
        summary['updated'] = False
        return summary

    spec = f'netx[all] @ git+{NETX_GITHUB_REPO}@{target_ref}'
    py_ver = f'{sys.version_info.major}.{sys.version_info.minor}'

    if mode == 'uv_tool':
        uv_bin = shutil.which('uv')
        if not uv_bin:
            raise RuntimeError('uv not found on PATH; cannot upgrade uv tool installation')
        cmd = [uv_bin, 'tool', 'install', '--force', '--reinstall', '--python', py_ver, spec]
        r = _run(cmd, timeout=600.0)
        if r.returncode != 0:
            raise RuntimeError(f'uv tool upgrade failed: {(r.stderr or r.stdout).strip()[-500:]}')
        method = ' '.join(cmd)
    else:
        cmd = [sys.executable, '-m', 'pip', 'install', '--upgrade', spec]
        r = _run(cmd, timeout=600.0)
        if r.returncode != 0:
            raise RuntimeError(f'pip upgrade failed: {(r.stderr or r.stdout).strip()[-500:]}')
        method = ' '.join(cmd)

    # Query newly installed version & refresh copied user skills using the updated interpreter
    ver_r = _run([sys.executable, '-c', 'from netx import __version__; print(__version__)'], timeout=15.0)
    new_version = ver_r.stdout.strip() if ver_r.returncode == 0 and ver_r.stdout.strip() else __version__
    skills_refreshed = _refresh_skills_via_python(sys.executable)

    summary.update({
        'status': 'updated',
        'updated': True,
        'new_version': new_version,
        'upgrade_command': method,
        'skills_refreshed': skills_refreshed,
        'hint': 'Restart your coding agent (Claude Code / Codex / DSH) to load updated MCP tools and skills.',
    })
    return summary


def update_netx(
    *,
    version: str | None = None,
    release: bool = False,
    check_only: bool = False,
    skip_sync: bool = False,
    bin_dir: str | None = None,
) -> dict:
    """Check for and optionally apply NetX updates across uv tool, pip, or git checkout installs."""
    mode = detect_install_mode()
    if mode != 'git':
        return _update_package_install(mode, version=version, release=release, check_only=check_only)

    repo = _repo_root()
    cur_sha_r = _run(['git', 'rev-parse', '--short', 'HEAD'], cwd=repo)
    cur_sha = cur_sha_r.stdout.strip() if cur_sha_r.returncode == 0 else 'unknown'
    cur_full_r = _run(['git', 'rev-parse', 'HEAD'], cwd=repo)
    cur_full = cur_full_r.stdout.strip() if cur_full_r.returncode == 0 else ''
    cur_branch_r = _run(['git', 'symbolic-ref', '--short', 'HEAD'], cwd=repo)
    cur_branch = cur_branch_r.stdout.strip() if cur_branch_r.returncode == 0 else None

    fetch_r = _run(['git', 'fetch', '--tags', '--prune', 'origin'], cwd=repo, timeout=90.0)
    if fetch_r.returncode != 0:
        raise RuntimeError(f'git fetch failed: {(fetch_r.stderr or fetch_r.stdout).strip()[:400]}')

    tags_r = _run(['git', 'tag', '-l', 'v*', '--sort=-v:refname'], cwd=repo)
    tags = [t.strip() for t in tags_r.stdout.splitlines() if t.strip()]
    latest_tag = tags[0] if tags else None

    if version:
        target_ref = version
    elif release:
        if not latest_tag:
            raise RuntimeError('no v* release tags found on origin')
        target_ref = latest_tag
    elif cur_branch:
        target_ref = f'origin/{cur_branch}'
    else:
        target_ref = latest_tag or 'origin/main'

    tgt_full_r = _run(['git', 'rev-parse', f'{target_ref}^{{commit}}'], cwd=repo)
    if tgt_full_r.returncode != 0:
        raise RuntimeError(f'cannot resolve target ref {target_ref!r}: {(tgt_full_r.stderr or tgt_full_r.stdout).strip()[:300]}')
    tgt_full = tgt_full_r.stdout.strip()
    tgt_sha = tgt_full[:len(cur_sha) or 7]
    update_available = bool(cur_full and tgt_full != cur_full)

    dirty_r = _run(['git', 'status', '--porcelain'], cwd=repo)
    is_dirty = bool(dirty_r.stdout.strip())

    summary = {
        'install_mode': 'git',
        'repo': str(repo),
        'current_version': __version__,
        'current_commit': cur_sha,
        'current_branch': cur_branch,
        'latest_release_tag': latest_tag,
        'target_ref': target_ref,
        'target_commit': tgt_sha,
        'update_available': update_available,
        'dirty_worktree': is_dirty,
    }

    if check_only:
        summary['status'] = 'update_available' if update_available else 'up_to_date'
        summary['updated'] = False
        return summary

    if is_dirty:
        raise RuntimeError(
            f'refusing to update dirty working tree at {repo}; commit or stash local changes first'
        )

    if update_available:
        if version or release or not cur_branch:
            co = _run(['git', 'checkout', target_ref], cwd=repo)
        else:
            co = _run(['git', 'merge', '--ff-only', target_ref], cwd=repo)
        if co.returncode != 0:
            raise RuntimeError(f'git update to {target_ref!r} failed: {(co.stderr or co.stdout).strip()[:400]}')

    sync_method = 'skipped'
    if not skip_sync:
        uv_bin = shutil.which('uv')
        venv_py = repo / '.venv' / 'bin' / 'python'
        if uv_bin and (venv_py.exists() or os.path.abspath(sys.executable).startswith(str(repo / '.venv'))):
            sr = _run([uv_bin, 'sync', '--all-extras', '--locked'], cwd=repo, timeout=300.0)
            if sr.returncode != 0:
                sr = _run([uv_bin, 'sync', '--all-extras'], cwd=repo, timeout=300.0)
            if sr.returncode != 0:
                raise RuntimeError(f'uv sync failed: {(sr.stderr or sr.stdout).strip()[:400]}')
            sync_method = 'uv sync --all-extras'
        else:
            pr = _run([sys.executable, '-m', 'pip', 'install', '-e', f'{repo}[all]'], cwd=repo, timeout=300.0)
            if pr.returncode != 0:
                raise RuntimeError(f'pip install failed: {(pr.stderr or pr.stdout).strip()[:400]}')
            sync_method = 'pip install -e .[all]'

    eff_py = str(repo / '.venv' / 'bin' / 'python') if (repo / '.venv' / 'bin' / 'python').exists() else sys.executable
    wrappers: list[str] = []
    target_bin = Path(bin_dir).expanduser() if bin_dir else (Path.home() / '.local' / 'bin')
    if bin_dir or (target_bin / 'netx').exists():
        wrappers = install_cli_wrappers(repo, python_exe=eff_py, bin_dir=target_bin)
    skills_refreshed = _refresh_skills_via_python(eff_py)

    new_version = _read_version_from_file(repo)
    summary.update({
        'status': 'updated' if update_available else 'up_to_date',
        'updated': update_available,
        'new_version': new_version,
        'new_commit': tgt_sha,
        'sync_method': sync_method,
        'wrappers_refreshed': wrappers,
        'skills_refreshed': skills_refreshed,
        'hint': 'Restart your coding agent (Claude Code / Codex / DSH) to load updated MCP tools and skills.',
    })
    return summary
