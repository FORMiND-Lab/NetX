"""Self-update helper for NetX across `uv tool`, `pip`, and local `git` installations (`netx update`)."""
from __future__ import annotations

from dataclasses import dataclass, field
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

from netx import __version__

NETX_PYPI_PACKAGE = 'netx-eda'
NETX_PYPI_JSON_API = f'https://pypi.org/pypi/{NETX_PYPI_PACKAGE}/json'
NETX_GITHUB_REPO = 'https://github.com/FORMiND-Lab/NetX.git'
NETX_GITHUB_SSH_REPO = 'ssh://git@github.com/FORMiND-Lab/NetX.git'
NETX_RELEASES_API = 'https://api.github.com/repos/FORMiND-Lab/NetX/releases/latest'
NETX_TAGS_API = 'https://api.github.com/repos/FORMiND-Lab/NetX/tags?per_page=20'

_SEMVER_TAG_RE = re.compile(r'^v?(\d+(?:\.\d+)*)(?:[-.]?(.+))?$')
_RELEASE_TAG_RE = re.compile(r'^v\d+(?:\.\d+)*(?:[-.].+)?$')
_HEX_SHA_RE = re.compile(r'^[0-9a-fA-F]{7,40}$')


@dataclass
class _ApiTagProbe:
    ok: bool = False
    tag: str | None = None
    source: str | None = None
    http_status: int | None = None
    error_kind: str | None = None  # 'auth' | 'auth_or_not_found' | 'rate_limit' | 'network' | 'http_error' | 'other'
    error_detail: str | None = None


@dataclass
class _GitRemoteProbe:
    ok: bool = False
    repo_url: str = NETX_GITHUB_REPO
    head_sha: str | None = None
    heads: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    latest_tag: str | None = None
    error_kind: str | None = None  # 'auth' | 'network' | 'missing_git' | 'other'
    error_detail: str | None = None


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def detect_install_mode() -> str:
    """Return 'git' (editable checkout), 'uv_tool' (`uv tool install`), or 'pip'."""
    repo = _repo_root()
    if (repo / '.git').exists() and (repo / 'pyproject.toml').is_file():
        return 'git'
    py_norm = os.path.abspath(sys.executable).replace('\\', '/')
    if '/uv/tools/' in py_norm or (Path(sys.prefix) / 'uv-receipt.toml').is_file():
        return 'uv_tool'
    return 'pip'


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 120.0,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _git_noninteractive_env() -> dict[str, str]:
    env = dict(os.environ)
    env['GIT_TERMINAL_PROMPT'] = '0'
    env.setdefault('GIT_SSH_COMMAND', 'ssh -o BatchMode=yes -o ConnectTimeout=10')
    return env


def _semver_key(tag: str) -> tuple[tuple[int, ...], int, tuple]:
    m = _SEMVER_TAG_RE.match(tag.strip())
    if not m:
        return ((0, 0, 0), 0, ())
    core = tuple(int(n) for n in m.group(1).split('.'))
    while len(core) < 3:
        core = core + (0,)
    pre = m.group(2)
    if not pre:
        return (core, 1, ())
    pre_parts = tuple(
        (0, int(tok)) if tok.isdigit() else (1, tok.lower())
        for tok in re.findall(r'\d+|[A-Za-z]+', pre)
    )
    return (core, 0, pre_parts)


def _is_release_tag(ref: str | None) -> bool:
    return bool(ref and _RELEASE_TAG_RE.match(ref.strip()))


def _looks_like_sha(ref: str | None) -> bool:
    return bool(ref and _HEX_SHA_RE.match(ref.strip()))


def _same_commit(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    al, bl = a.strip().lower(), b.strip().lower()
    return al == bl or al.startswith(bl) or bl.startswith(al)


def _is_remote_git_url(url: str | None) -> bool:
    if not url or not isinstance(url, str):
        return False
    u = url.strip()
    if u.startswith(('https://', 'http://', 'ssh://', 'git://')):
        return True
    # SCP-like syntax: git@github.com:org/repo.git
    return bool(re.match(r'^[^/\s]+@[^/\s:]+:.+', u))


def _normalize_pip_git_url(url: str) -> str:
    """Convert SCP-style git@host:org/repo.git to ssh://git@host/org/repo.git for pip/uv."""
    u = url.strip()
    m = re.match(r'^([^/\s]+@[^/\s:]+):(.+)$', u)
    if m and not u.startswith(('http://', 'https://', 'ssh://', 'git://')):
        return f'ssh://{m.group(1)}/{m.group(2).lstrip("/")}'
    return u


def _sanitize_url(url: str) -> str:
    """Strip HTTP basic-auth userinfo/tokens from URLs before returning in output or errors."""
    if not url.startswith(('http://', 'https://')):
        return url
    parts = urllib.parse.urlsplit(url)
    if '@' not in parts.netloc:
        return url
    host = parts.netloc.rsplit('@', 1)[1]
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def _is_canonical_https_repo(url: str) -> bool:
    norm = _sanitize_url(url).rstrip('/').lower()
    return norm in (
        'https://github.com/formind-lab/netx',
        'https://github.com/formind-lab/netx.git',
    )


def _read_installed_vcs_info() -> dict[str, str | bool | None]:
    """Read PEP 610 `direct_url.json` metadata for `netx-eda`."""
    info: dict[str, str | bool | None] = {
        'has_direct_url': False,
        'url': None,
        'vcs': None,
        'commit_id': None,
        'requested_revision': None,
    }
    try:
        dist = importlib.metadata.distribution(NETX_PYPI_PACKAGE)
        raw = dist.read_text('direct_url.json')
        if not raw:
            return info
        info['has_direct_url'] = True
        data = json.loads(raw)
    except Exception:
        return info
    if not isinstance(data, dict):
        return info
    url = data.get('url')
    if isinstance(url, str) and url.strip():
        info['url'] = url.strip()
    vcs_info = data.get('vcs_info')
    if isinstance(vcs_info, dict):
        vcs = vcs_info.get('vcs')
        cid = vcs_info.get('commit_id')
        req = vcs_info.get('requested_revision')
        if isinstance(vcs, str) and vcs.strip():
            info['vcs'] = vcs.strip()
        if isinstance(cid, str) and cid.strip():
            info['commit_id'] = cid.strip()
        if isinstance(req, str) and req.strip():
            info['requested_revision'] = req.strip()
    return info


def _classify_git_error(stderr: str) -> str:
    low = stderr.lower()
    auth_markers = (
        'authentication failed',
        'could not read username',
        'terminal prompts disabled',
        'permission denied',
        'repository not found',
        'returned error: 401',
        'returned error: 403',
        'returned error: 404',
        'invalid username or password',
        'host key verification failed',
        'access denied',
    )
    if any(m in low for m in auth_markers):
        return 'auth'
    net_markers = (
        'could not resolve host',
        'temporary failure in name resolution',
        'name or service not known',
        'connection timed out',
        'operation timed out',
        'timed out',
        'connection refused',
        'network is unreachable',
        'failed to connect',
        "couldn't connect",
        'ssl',
        'gnutls',
        'could not resolve proxy',
    )
    if any(m in low for m in net_markers):
        return 'network'
    return 'other'


def _parse_ls_remote(stdout: str) -> tuple[str | None, dict[str, str], dict[str, str]]:
    head_sha: str | None = None
    heads: dict[str, str] = {}
    tags_raw: dict[str, str] = {}
    tags_peeled: dict[str, str] = {}
    for line in stdout.splitlines():
        parts = line.strip().split('\t', 1)
        if len(parts) != 2:
            continue
        sha, ref = parts[0].strip(), parts[1].strip()
        if ref == 'HEAD':
            head_sha = sha
        elif ref.startswith('refs/heads/'):
            heads[ref[len('refs/heads/'):]] = sha
        elif ref.startswith('refs/tags/'):
            name = ref[len('refs/tags/'):]
            if name.endswith('^{}'):
                tags_peeled[name[:-3]] = sha
            else:
                tags_raw[name] = sha
    # For annotated tags, prefer the peeled commit SHA (`^{}`) over the tag object SHA.
    tags = {name: tags_peeled.get(name, sha) for name, sha in tags_raw.items()}
    return head_sha, heads, tags


def _probe_git_remote(
    repo_url: str,
    *,
    extra_refs: list[str] | None = None,
    timeout: float = 20.0,
) -> _GitRemoteProbe:
    git_bin = shutil.which('git')
    if not git_bin:
        return _GitRemoteProbe(
            ok=False,
            repo_url=_sanitize_url(repo_url),
            error_kind='missing_git',
            error_detail='git executable not found on PATH',
        )

    patterns = ['HEAD', 'refs/heads/main', 'refs/tags/v*']
    for ref in (extra_refs or ()):
        if ref and not _looks_like_sha(ref):
            patterns.append(f'refs/heads/{ref}')
            patterns.append(f'refs/tags/{ref}')
            patterns.append(f'refs/tags/{ref}^{{}}')
    unique_patterns = list(dict.fromkeys(patterns))

    def _attempt(url: str) -> _GitRemoteProbe:
        try:
            r = _run(
                [git_bin, 'ls-remote', url, *unique_patterns],
                timeout=timeout,
                env=_git_noninteractive_env(),
            )
        except subprocess.TimeoutExpired:
            return _GitRemoteProbe(
                ok=False,
                repo_url=_sanitize_url(url),
                error_kind='network',
                error_detail=f'git ls-remote timed out after {int(timeout)}s',
            )
        except OSError as exc:
            return _GitRemoteProbe(
                ok=False,
                repo_url=_sanitize_url(url),
                error_kind='other',
                error_detail=str(exc),
            )
        if r.returncode != 0:
            err = (r.stderr or r.stdout).strip().replace('\n', ' | ')[:300]
            return _GitRemoteProbe(
                ok=False,
                repo_url=_sanitize_url(url),
                error_kind=_classify_git_error(err),
                error_detail=err or f'git ls-remote exited with code {r.returncode}',
            )
        head_sha, heads, tags = _parse_ls_remote(r.stdout)
        vtags = [t for t in tags if _is_release_tag(t)]
        vtags.sort(key=_semver_key, reverse=True)
        return _GitRemoteProbe(
            ok=True,
            repo_url=url,
            head_sha=head_sha,
            heads=heads,
            tags=tags,
            latest_tag=vtags[0] if vtags else None,
        )

    probe = _attempt(repo_url)
    if not probe.ok and probe.error_kind == 'auth' and _is_canonical_https_repo(repo_url):
        ssh_probe = _attempt(NETX_GITHUB_SSH_REPO)
        if ssh_probe.ok:
            return ssh_probe
    return probe


def _probe_github_release_tag(timeout: float = 20.0) -> _ApiTagProbe:
    headers = {'User-Agent': 'netx-cli', 'Accept': 'application/vnd.github+json'}
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token:
        headers['Authorization'] = f'Bearer {token}'

    def _classify_http(exc: urllib.error.HTTPError, endpoint: str) -> _ApiTagProbe:
        code = exc.code
        body = ''
        try:
            body = exc.read(512).decode('utf-8', errors='replace')
        except Exception:
            pass
        remaining = exc.headers.get('X-RateLimit-Remaining') if exc.headers else None
        if code == 401:
            return _ApiTagProbe(
                ok=False,
                http_status=code,
                error_kind='auth',
                error_detail=f'GitHub API {endpoint} returned HTTP 401 Unauthorized (check GITHUB_TOKEN/GH_TOKEN)',
            )
        if code == 403:
            if remaining == '0' or 'rate limit' in body.lower():
                return _ApiTagProbe(
                    ok=False,
                    http_status=code,
                    error_kind='rate_limit',
                    error_detail=f'GitHub API {endpoint} returned HTTP 403 rate limit exceeded (set GITHUB_TOKEN/GH_TOKEN)',
                )
            return _ApiTagProbe(
                ok=False,
                http_status=code,
                error_kind='auth',
                error_detail=f'GitHub API {endpoint} returned HTTP 403 Forbidden (check GITHUB_TOKEN/GH_TOKEN permissions)',
            )
        if code == 404:
            if token:
                detail = (
                    f'GitHub API {endpoint} returned HTTP 404 '
                    '(token may lack repository read access, or repository/release not found)'
                )
            else:
                detail = (
                    f'GitHub API {endpoint} returned HTTP 404 without GITHUB_TOKEN/GH_TOKEN '
                    '(private repositories return 404 to unauthenticated API requests)'
                )
            return _ApiTagProbe(
                ok=False,
                http_status=code,
                error_kind='auth_or_not_found',
                error_detail=detail,
            )
        return _ApiTagProbe(
            ok=False,
            http_status=code,
            error_kind='http_error',
            error_detail=f'GitHub API {endpoint} returned HTTP {code}',
        )

    rel_probe: _ApiTagProbe | None = None
    try:
        req = urllib.request.Request(NETX_RELEASES_API, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            tag = data.get('tag_name')
            if isinstance(tag, str) and tag.strip():
                return _ApiTagProbe(ok=True, tag=tag.strip(), source='github_releases_api', http_status=200)
    except urllib.error.HTTPError as exc:
        rel_probe = _classify_http(exc, '/releases/latest')
        # Auth/rate-limit errors won't succeed on /tags either; fail fast with the accurate reason.
        if rel_probe.error_kind in ('auth', 'rate_limit'):
            return rel_probe
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return _ApiTagProbe(
            ok=False,
            error_kind='network',
            error_detail=f'GitHub API network error: {getattr(exc, "reason", exc)}',
        )
    except Exception as exc:
        rel_probe = _ApiTagProbe(ok=False, error_kind='other', error_detail=f'GitHub API error: {exc}')

    # `/releases/latest` returns 404 when tags exist without a published GitHub Release (or for private repos).
    try:
        req = urllib.request.Request(NETX_TAGS_API, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            items = json.loads(resp.read().decode('utf-8'))
            tags = [
                it['name'].strip()
                for it in items
                if isinstance(it, dict) and isinstance(it.get('name'), str) and _is_release_tag(it['name'])
            ]
            if tags:
                tags.sort(key=_semver_key, reverse=True)
                return _ApiTagProbe(ok=True, tag=tags[0], source='github_tags_api', http_status=200)
            return _ApiTagProbe(ok=True, tag=None, source='github_tags_api', http_status=200)
    except urllib.error.HTTPError as exc:
        return _classify_http(exc, '/tags')
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return _ApiTagProbe(
            ok=False,
            error_kind='network',
            error_detail=f'GitHub API network error: {getattr(exc, "reason", exc)}',
        )
    except Exception as exc:
        return rel_probe or _ApiTagProbe(ok=False, error_kind='other', error_detail=f'GitHub API error: {exc}')


def _fetch_latest_github_tag(timeout: float = 20.0) -> str | None:
    """Backward-compatible helper returning the latest release tag or None."""
    probe = _probe_github_release_tag(timeout=timeout)
    return probe.tag if probe.ok else None


def _format_remote_error(action: str, api_probe: _ApiTagProbe | None, git_probe: _GitRemoteProbe | None) -> str:
    details: list[str] = []
    kinds: set[str] = set()
    if api_probe and not api_probe.ok:
        if api_probe.error_kind:
            kinds.add(api_probe.error_kind)
        if api_probe.error_detail:
            details.append(api_probe.error_detail)
    if git_probe and not git_probe.ok:
        if git_probe.error_kind:
            kinds.add(git_probe.error_kind)
        if git_probe.error_detail:
            details.append(f'git ls-remote ({_sanitize_url(git_probe.repo_url)}): {git_probe.error_detail}')

    if kinds & {'auth', 'auth_or_not_found'}:
        category = 'authentication or repository access error'
        hint = ' Set GITHUB_TOKEN/GH_TOKEN or configure Git credentials for private repository access.'
    elif 'rate_limit' in kinds:
        category = 'GitHub API rate limit exceeded'
        hint = ' Set GITHUB_TOKEN/GH_TOKEN for authenticated requests.'
    elif kinds and kinds <= {'network', 'missing_git'}:
        category = 'network connectivity error'
        hint = ' Check network connectivity to GitHub.'
    else:
        category = 'remote lookup error'
        hint = ''

    detail_str = '; '.join(details) if details else 'no remote metadata available'
    return f'{action} ({category}): {detail_str}.{hint}'


def _read_version_from_file(repo: Path) -> str:
    init_py = repo / 'netx' / '__init__.py'
    if init_py.is_file():
        m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', init_py.read_text(encoding='utf-8'), re.M)
        if m:
            return m.group(1)
    return __version__


def install_cli_wrappers(repo: Path, python_exe: str | None = None, bin_dir: Path | None = None) -> list[str]:
    """Install/refresh lightweight executable wrappers (`netx`, `netx-mcp`) into `bin_dir`."""
    py = os.path.abspath(python_exe or sys.executable)
    target_dir = Path(bin_dir or (Path.home() / '.local' / 'bin')).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    for name, mod in (
        ('netx', 'netx.cli'),
        ('netx-mcp', 'netx.server.mcp'),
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


def _resolve_target_commit(target_ref: str, git_probe: _GitRemoteProbe) -> str | None:
    if not git_probe.ok:
        return None
    if target_ref in git_probe.tags:
        return git_probe.tags[target_ref]
    if target_ref in git_probe.heads:
        return git_probe.heads[target_ref]
    if target_ref == 'main' and git_probe.head_sha:
        return git_probe.head_sha
    if _looks_like_sha(target_ref):
        return target_ref
    return None


def _probe_pypi_latest(package: str = NETX_PYPI_PACKAGE, timeout: float = 20.0) -> tuple[str | None, set[str]]:
    url = f'https://pypi.org/pypi/{package}/json'
    req = urllib.request.Request(url, headers={'User-Agent': 'netx-cli', 'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, set()
        raise RuntimeError(f'PyPI check failed for {package} (HTTP {exc.code})') from exc
    except Exception as exc:
        raise RuntimeError(f'PyPI check failed for {package}: {exc}') from exc
    latest = (data.get('info') or {}).get('version') if isinstance(data, dict) else None
    releases = data.get('releases') if isinstance(data, dict) else {}
    versions = {str(v) for v in releases} if isinstance(releases, dict) else set()
    if isinstance(latest, str) and latest.strip():
        versions.add(latest.strip())
        return latest.strip(), versions
    return None, versions


def _update_pypi_install(mode: str, *, version: str | None, check_only: bool) -> dict | None:
    latest, versions = _probe_pypi_latest(NETX_PYPI_PACKAGE)
    if latest is None:
        return None
    if version:
        target_ver = version.lstrip('v')
        if versions and target_ver not in versions:
            raise RuntimeError(f'version {version!r} not found on PyPI for {NETX_PYPI_PACKAGE}')
        update_available = target_ver != __version__
    else:
        target_ver = latest
        update_available = _semver_key(latest) > _semver_key(__version__)

    summary: dict = {
        'install_mode': mode,
        'install_source': 'pypi',
        'package': NETX_PYPI_PACKAGE,
        'current_version': __version__,
        'latest_release_tag': f'v{latest}',
        'target_ref': f'v{target_ver}',
        'update_available': update_available,
    }
    if check_only or not update_available:
        summary['status'] = 'update_available' if update_available else 'up_to_date'
        summary['updated'] = False
        if not check_only:
            summary['new_version'] = __version__
            summary['skills_refreshed'] = _refresh_skills_via_python(sys.executable)
        return summary

    spec = f'{NETX_PYPI_PACKAGE}=={target_ver}'
    py_ver = f'{sys.version_info.major}.{sys.version_info.minor}'
    if mode == 'uv_tool':
        uv_bin = shutil.which('uv')
        if not uv_bin:
            raise RuntimeError('uv not found on PATH; cannot upgrade uv tool installation')
        cmd = [uv_bin, 'tool', 'install', '--force', '--reinstall', '--python', py_ver, spec]
    else:
        cmd = [sys.executable, '-m', 'pip', 'install', '--upgrade', spec]
    r = _run(cmd, timeout=600.0)
    if r.returncode != 0:
        raise RuntimeError(f'upgrade failed: {(r.stderr or r.stdout).strip()[-500:]}')
    ver_r = _run([sys.executable, '-c', 'from netx import __version__; print(__version__)'], timeout=15.0)
    new_version = ver_r.stdout.strip() if ver_r.returncode == 0 and ver_r.stdout.strip() else target_ver
    summary.update({
        'status': 'updated',
        'updated': True,
        'new_version': new_version,
        'upgrade_command': ' '.join(cmd),
        'skills_refreshed': _refresh_skills_via_python(sys.executable),
        'hint': 'Restart your coding agent (Claude Code / Codex / DSH) to load updated MCP tools and skills.',
    })
    return summary


def _update_package_install(
    mode: str,
    *,
    version: str | None,
    release: bool,
    check_only: bool,
) -> dict:
    py_norm = os.path.abspath(sys.executable).replace('\\', '/')
    if '/archive-v' in py_norm or '/cache/uv/' in py_norm or '/uv/cache/' in py_norm:
        raise RuntimeError(
            'netx update is not supported inside an ephemeral uvx environment; '
            'run `uvx netx-eda@latest setup` to upgrade.'
        )
    vcs = _read_installed_vcs_info()
    is_pypi = vcs.get('vcs') != 'git' and not vcs.get('url') and not vcs.get('has_direct_url')
    wants_pypi_ver = (version is None) or bool(re.match(r'^v?\d+\.\d+', version.strip()))
    if is_pypi and not release and wants_pypi_ver:
        pypi_res = _update_pypi_install(mode, version=version, check_only=check_only)
        if pypi_res is not None:
            return pypi_res
    current_commit = vcs['commit_id'] if vcs['vcs'] == 'git' else None
    requested_revision = vcs['requested_revision'] if vcs['vcs'] == 'git' else None
    installed_url = vcs['url'] if vcs['vcs'] == 'git' and _is_remote_git_url(vcs['url']) else None
    repo_url = installed_url or NETX_GITHUB_REPO

    extra_refs: list[str] = []
    if version:
        extra_refs.append(version)
    if requested_revision:
        extra_refs.append(requested_revision)

    git_probe = _probe_git_remote(repo_url, extra_refs=extra_refs)
    api_probe: _ApiTagProbe | None = None
    if release or not git_probe.ok:
        api_probe = _probe_github_release_tag()

    latest_tag: str | None = None
    tag_source: str | None = None
    if api_probe and api_probe.ok and api_probe.tag:
        latest_tag = api_probe.tag
        tag_source = api_probe.source
    elif git_probe.ok and git_probe.latest_tag:
        latest_tag = git_probe.latest_tag
        tag_source = 'git'

    if version:
        target_ref = version
    elif release:
        if not latest_tag:
            if git_probe.ok or (api_probe and api_probe.ok):
                raise RuntimeError('no v* release tags found on remote repository')
            raise RuntimeError(_format_remote_error('could not fetch latest release tag', api_probe, git_probe))
        target_ref = latest_tag
    else:
        # Default `netx update`: stay on release track if installed from a release tag or non-VCS wheel;
        # stay on branch track (`requested_revision` or `main`) if installed from a Git branch/HEAD.
        if current_commit and not _is_release_tag(requested_revision):
            target_ref = requested_revision or 'main'
        elif latest_tag:
            target_ref = latest_tag
        else:
            target_ref = 'main'

    target_commit = _resolve_target_commit(target_ref, git_probe)
    if version and git_probe.ok and target_commit is None:
        raise RuntimeError(f'cannot resolve target ref {target_ref!r} on remote repository {_sanitize_url(git_probe.repo_url)}')

    latest_ver = latest_tag.lstrip('v') if latest_tag else None
    same_commit = _same_commit(current_commit, target_commit)

    if current_commit and target_commit:
        if same_commit:
            update_available = False
        elif release:
            if latest_ver and _semver_key(latest_ver) > _semver_key(__version__):
                update_available = True
            elif latest_ver and _semver_key(latest_ver) < _semver_key(__version__):
                update_available = False
            else:
                # Same semver (e.g. 1.0.0): only treat as update if the pinned release tag itself moved.
                update_available = bool(requested_revision == target_ref)
        else:
            update_available = True
    elif version:
        if current_commit and _looks_like_sha(version):
            update_available = not _same_commit(current_commit, version)
        else:
            update_available = version.lstrip('v') != __version__
    elif release:
        update_available = bool(latest_ver and _semver_key(latest_ver) > _semver_key(__version__))
    elif latest_ver is not None and not current_commit:
        update_available = _semver_key(latest_ver) > _semver_key(__version__)
    elif git_probe.ok and not current_commit:
        # Remote Git was reachable, but package lacks VCS commit metadata and no v* tags exist yet.
        update_available = False
    else:
        # Neither commit comparison nor release tag metadata succeeded — fail loudly instead of false-positive.
        if api_probe is None:
            api_probe = _probe_github_release_tag()
        if api_probe.ok and api_probe.tag and not current_commit:
            latest_tag = api_probe.tag
            tag_source = api_probe.source
            target_ref = latest_tag
            latest_ver = latest_tag.lstrip('v')
            update_available = _semver_key(latest_ver) > _semver_key(__version__)
        else:
            raise RuntimeError(_format_remote_error('could not check for NetX updates', api_probe, git_probe))

    effective_repo = git_probe.repo_url if git_probe.ok else repo_url
    summary: dict = {
        'install_mode': mode,
        'current_version': __version__,
        'latest_release_tag': latest_tag,
        'target_ref': target_ref,
        'update_available': update_available,
    }
    if current_commit:
        summary['current_commit'] = current_commit[:7]
    if target_commit:
        summary['target_commit'] = target_commit[:7]
    if tag_source:
        summary['tag_source'] = tag_source

    if check_only:
        summary['status'] = 'update_available' if update_available else 'up_to_date'
        summary['updated'] = False
        return summary

    # Skip redundant reinstall when the exact target commit is already installed.
    if same_commit:
        skills_refreshed = _refresh_skills_via_python(sys.executable)
        summary.update({
            'status': 'up_to_date',
            'updated': False,
            'new_version': __version__,
            'skills_refreshed': skills_refreshed,
        })
        return summary

    spec = f'git+{_normalize_pip_git_url(effective_repo)}@{target_ref}'
    py_ver = f'{sys.version_info.major}.{sys.version_info.minor}'

    if mode == 'uv_tool':
        uv_bin = shutil.which('uv')
        if not uv_bin:
            raise RuntimeError('uv not found on PATH; cannot upgrade uv tool installation')
        cmd = [uv_bin, 'tool', 'install', '--force', '--reinstall', '--python', py_ver, spec]
        r = _run(cmd, timeout=600.0)
        if r.returncode != 0:
            raise RuntimeError(f'uv tool upgrade failed: {(r.stderr or r.stdout).strip()[-500:]}')
        method = ' '.join(cmd[:-1] + [f'git+{_sanitize_url(_normalize_pip_git_url(effective_repo))}@{target_ref}'])
    else:
        cmd = [sys.executable, '-m', 'pip', 'install', '--upgrade', spec]
        r = _run(cmd, timeout=600.0)
        if r.returncode != 0:
            raise RuntimeError(f'pip upgrade failed: {(r.stderr or r.stdout).strip()[-500:]}')
        method = ' '.join(cmd[:-1] + [f'git+{_sanitize_url(_normalize_pip_git_url(effective_repo))}@{target_ref}'])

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

    fetch_r = _run(['git', 'fetch', '--tags', '--prune', 'origin'], cwd=repo, timeout=90.0, env=_git_noninteractive_env())
    if fetch_r.returncode != 0:
        err = (fetch_r.stderr or fetch_r.stdout).strip()[:400]
        kind = _classify_git_error(err)
        label = 'authentication error' if kind == 'auth' else ('network error' if kind == 'network' else 'error')
        raise RuntimeError(f'git fetch failed ({label}): {err}')

    tags_r = _run(['git', 'tag', '-l', 'v*', '--sort=-v:refname'], cwd=repo)
    tags = [t.strip() for t in tags_r.stdout.splitlines() if _is_release_tag(t.strip())]
    tags.sort(key=_semver_key, reverse=True)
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

    if not cur_full or tgt_full == cur_full:
        update_available = False
    elif not version and not release and cur_branch:
        # Local branch ahead of origin/<branch> has no remote updates to fast-forward pull.
        anc_r = _run(['git', 'merge-base', '--is-ancestor', tgt_full, cur_full], cwd=repo)
        update_available = anc_r.returncode != 0
    elif release and latest_tag:
        latest_ver = latest_tag.lstrip('v')
        if _semver_key(latest_ver) > _semver_key(__version__):
            update_available = True
        elif _semver_key(latest_ver) < _semver_key(__version__):
            update_available = False
        else:
            anc_r = _run(['git', 'merge-base', '--is-ancestor', tgt_full, cur_full], cwd=repo)
            update_available = anc_r.returncode != 0
    else:
        update_available = True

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

    if update_available or ((version or release) and cur_full and tgt_full != cur_full):
        if version or release or not cur_branch:
            co = _run(['git', 'checkout', target_ref], cwd=repo)
        else:
            co = _run(['git', 'merge', '--ff-only', target_ref], cwd=repo)
        if co.returncode != 0:
            raise RuntimeError(f'git update to {target_ref!r} failed: {(co.stderr or co.stdout).strip()[:400]}')
        did_update = True
    else:
        did_update = False

    sync_method = 'skipped'
    if not skip_sync:
        uv_bin = shutil.which('uv')
        venv_py = repo / '.venv' / 'bin' / 'python'
        if uv_bin and (venv_py.exists() or os.path.abspath(sys.executable).startswith(str(repo / '.venv'))):
            sr = _run([uv_bin, 'sync', '--locked'], cwd=repo, timeout=300.0)
            if sr.returncode != 0:
                raise RuntimeError(f'uv sync --locked failed: {(sr.stderr or sr.stdout).strip()[:400]}')
            sync_method = 'uv sync --locked'
        else:
            pr = _run([sys.executable, '-m', 'pip', 'install', '-e', str(repo)], cwd=repo, timeout=300.0)
            if pr.returncode != 0:
                raise RuntimeError(f'pip install failed: {(pr.stderr or pr.stdout).strip()[:400]}')
            sync_method = 'pip install -e .'

    eff_py = str(repo / '.venv' / 'bin' / 'python') if (repo / '.venv' / 'bin' / 'python').exists() else sys.executable
    wrappers: list[str] = []
    target_bin = Path(bin_dir).expanduser() if bin_dir else (Path.home() / '.local' / 'bin')
    if bin_dir or (target_bin / 'netx').exists():
        wrappers = install_cli_wrappers(repo, python_exe=eff_py, bin_dir=target_bin)
    skills_refreshed = _refresh_skills_via_python(eff_py)

    new_version = _read_version_from_file(repo)
    summary.update({
        'status': 'updated' if did_update else 'up_to_date',
        'updated': did_update,
        'new_version': new_version,
        'new_commit': tgt_sha,
        'sync_method': sync_method,
        'wrappers_refreshed': wrappers,
        'skills_refreshed': skills_refreshed,
        'hint': 'Restart your coding agent (Claude Code / Codex / DSH) to load updated MCP tools and skills.',
    })
    return summary
