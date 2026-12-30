"""Cross-agent MCP & Skill configuration generator/installer for Claude Code, Codex, and DeepSeek DSH."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from netx.application.toolchain import diagnose_environment, ensure_tool_path, netx_home, toolchain_dir


SUPPORTED_AGENTS = ('claude', 'codex', 'dsh', 'generic')
SKILL_MARKER_NAME = '.netx-managed.json'


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _is_editable_checkout() -> bool:
    repo = _repo_root()
    return (repo / 'pyproject.toml').is_file() and (repo / 'netx' / '__init__.py').is_file()


def skill_source_dir() -> Path:
    """Locate `SKILL.md` from either an editable repo checkout or installed package data."""
    if _is_editable_checkout():
        cand = _repo_root() / 'skills' / 'netx'
        if (cand / 'SKILL.md').is_file():
            return cand
    bundled = Path(__file__).resolve().parents[1] / 'skills' / 'netx'
    if (bundled / 'SKILL.md').is_file():
        return bundled
    raise FileNotFoundError(f'NetX SKILL.md not found in {_repo_root() / "skills" / "netx"} or {bundled}')


def _is_ephemeral_uvx_env(py_exe: str) -> bool:
    norm = py_exe.replace('\\', '/')
    return '/archive-v' in norm or '/cache/uv/' in norm or '/uv/cache/' in norm


def _mcp_launch_spec(workspace: str | None = None, *, allow_export_path: bool = True) -> dict:
    """Build an absolute, non-login-shell-safe stdio MCP launch specification."""
    ensure_tool_path()
    diag = diagnose_environment(workspace or str(Path.home() / '.cache' / 'netx' / 'workspace'))
    # Preserve venv symlinks (never .resolve(), which dereferences .venv/bin/python outside the venv!)
    py_exe = os.path.abspath(sys.executable)
    ws = diag['workspace']
    env: dict[str, str] = {
        'NETX_WORKSPACE': ws,
        'NETX_RESPONSE_VIEW': 'focused',
        'NETX_MCP_TOOLSET': 'core',
    }
    if allow_export_path:
        env['NETX_ALLOW_EXPORT_PATH'] = '1'
    if _is_editable_checkout():
        command = py_exe
        args = ['-m', 'netx.server.mcp']
        env['PYTHONPATH'] = str(_repo_root())
    elif _is_ephemeral_uvx_env(py_exe):
        from netx import __version__
        command = shutil.which('uvx') or 'uvx'
        args = ['--from', f'netx-eda=={__version__}', 'netx-mcp']
    else:
        command = py_exe
        args = ['-m', 'netx.server.mcp']
    for bin_name, env_key in (
        ('yosys', 'NETX_YOSYS'),
        ('yosys-abc', 'NETX_ABC'),
        ('arisca', 'NETX_ARISCA'),
        ('bitwuzla', 'NETX_BITWUZLA'),
        ('btormc', 'NETX_BTORMC'),
    ):
        p = diag['binaries'].get(bin_name, {}).get('path')
        if p:
            env[env_key] = p
    return {
        'command': command,
        'args': args,
        'env': env,
        'workspace': ws,
        'diagnostics': diag,
    }


def _toml_quote(value: str) -> str:
    return json.dumps(value)


def _render_codex_toml_block(spec: dict) -> str:
    args_s = ', '.join(_toml_quote(a) for a in spec['args'])
    lines = [
        '# >>> netx-mcp >>>',
        '[mcp_servers.netx]',
        f"command = {_toml_quote(spec['command'])}",
        f'args = [{args_s}]',
        'startup_timeout_sec = 30',
        'tool_timeout_sec = 600',
        '',
        '[mcp_servers.netx.env]',
    ]
    for k, v in sorted(spec['env'].items()):
        lines.append(f'{k} = {_toml_quote(v)}')
    lines.append('# <<< netx-mcp <<<')
    return '\n'.join(lines) + '\n'


def _render_dsh_yaml_block(spec: dict) -> str:
    args_s = ', '.join(json.dumps(a) for a in spec['args'])
    dsh_env = dict(spec['env'])
    # DSH's MCP transport cancels synchronous tool calls at ~60s; auto-detach long proofs at 45s
    # into NetX's background job manager so agents can poll_job() across multi-minute proofs.
    dsh_env.setdefault('NETX_MCP_SYNC_WAIT_CAP_S', '45')
    lines = [
        '# >>> netx-mcp >>>',
        '- insert:',
        '  - id: mcp-netx',
        "    name: '@deepseek-ai/dsh-mcp-client'",
        '    config:',
        '      serverName: netx',
        '      transport: stdio',
        f"      command: {json.dumps(spec['command'])}",
        f'      args: [{args_s}]',
        '      env:',
    ]
    for k, v in sorted(dsh_env.items()):
        lines.append(f'        {k}: {json.dumps(v)}')
    lines.append('# <<< netx-mcp <<<')
    return '\n'.join(lines) + '\n'


def _upsert_dsh_cordis_patch(config_path: Path, block: str) -> str:
    """Idempotently merge the NetX `- insert:` block into DSH `cordis.patch.yml` without disturbing custom YAML tags."""
    existing = config_path.read_text(encoding='utf-8') if config_path.is_file() else ''
    marked = re.compile(r'# >>> netx-mcp >>>.*?# <<< netx-mcp <<<\n?', re.S)
    if marked.search(existing):
        updated = marked.sub(lambda _m: block, existing)
    elif re.search(r'^\s*-\s*id:\s*[\'"]?mcp-netx[\'"]?\s*$', existing, re.M):
        raise ValueError(
            f'{config_path} already contains an unmanaged mcp-netx entry; '
            'update or remove it before running --install'
        )
    else:
        sep = '' if (not existing or existing.endswith('\n\n')) else ('\n' if existing.endswith('\n') else '\n\n')
        updated = existing + sep + block
    if config_path.is_file():
        backup = config_path.with_suffix(config_path.suffix + '.bak')
        if not backup.exists():
            shutil.copyfile(config_path, backup)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(updated, encoding='utf-8')
    return 'updated'


def _resolve_dsh_profile_dir(dsh_dir: str | None, dsh_profile: str | None, *, scope: str, proj: Path, home: Path) -> tuple[Path, Path, str]:
    """Return `(dsh_home, profile_dir, profile_name)` targeting the active DSH desktop/web profile."""
    if dsh_dir:
        raw = Path(dsh_dir).expanduser().resolve()
        # Allow passing either DSH home (~/.dsh) or a direct profile dir (~/.dsh/profiles/desktop)
        if dsh_profile is None and ((raw / 'cordis.patch.yml').is_file() or raw.parent.name == 'profiles'):
            dsh_home = raw.parent.parent if raw.parent.name == 'profiles' else raw
            return dsh_home, raw, raw.name
        dsh_home = raw
    elif scope == 'project':
        dsh_home = proj / '.dsh'
    else:
        dsh_home = Path(os.environ.get('DSH_HOME') or (home / '.dsh')).expanduser().resolve()

    profiles_root = dsh_home / 'profiles'
    if dsh_profile:
        prof = dsh_profile
    elif (profiles_root / 'desktop').is_dir():
        prof = 'desktop'
    elif (profiles_root / 'web').is_dir():
        prof = 'web'
    elif profiles_root.is_dir():
        existing = sorted(
            d.name for d in profiles_root.iterdir()
            if d.is_dir() and (d / 'cordis.patch.yml').is_file()
        )
        prof = existing[0] if existing else 'desktop'
    else:
        prof = 'desktop'
    return dsh_home, profiles_root / prof, prof


def _hash_tree(root: Path, *, ignore: frozenset[str] = frozenset()) -> dict[str, str]:
    """Return `{rel_posix_path: sha256}` for all files under `root`, ignoring names in `ignore`."""
    out: dict[str, str] = {}
    for cur_root, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignore)
        cur = Path(cur_root)
        for fname in sorted(filenames):
            if fname in ignore:
                continue
            p = cur / fname
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                out[rel] = 'symlink:' + os.readlink(p)
            else:
                out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _is_netx_package_skill_dir(path: Path) -> bool:
    """Return True if `path` looks like a NetX package or checkout `skills/netx` directory."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if resolved.parts[-2:] != ('skills', 'netx') or not (resolved / 'SKILL.md').is_file():
        return False
    root = resolved.parent.parent
    return (
        ((root / 'pyproject.toml').is_file() and (root / 'netx' / '__init__.py').is_file())
        or (root / '__init__.py').is_file()
    )


def _inspect_skill_target(src: Path, dst: Path) -> dict:
    """Classify an existing skill target so user-customized skills are never silently deleted."""
    if not dst.exists() and not dst.is_symlink():
        return {'state': 'missing', 'safe': True, 'reason': None}

    if dst.is_symlink():
        try:
            target_resolved = dst.resolve(strict=True)
        except OSError:
            raw = os.readlink(dst)
            return {
                'state': 'broken-symlink',
                'safe': False,
                'reason': f'{dst} is an existing broken symlink (-> {raw})',
            }
        if target_resolved == src.resolve():
            return {'state': 'managed-symlink-exact', 'safe': True, 'reason': None}
        if _is_netx_package_skill_dir(target_resolved):
            return {'state': 'managed-symlink-other-netx', 'safe': True, 'reason': None}
        return {
            'state': 'custom-symlink',
            'safe': False,
            'reason': f'{dst} is a symlink to custom directory {os.readlink(dst)}',
        }

    if not dst.is_dir():
        return {
            'state': 'custom-file',
            'safe': False,
            'reason': f'{dst} already exists and is not a NetX-managed skill directory',
        }

    marker_path = dst / SKILL_MARKER_NAME
    actual_hashes = _hash_tree(dst, ignore=frozenset({SKILL_MARKER_NAME}))
    if marker_path.is_file():
        try:
            marker = json.loads(marker_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            marker = None
        if isinstance(marker, dict) and marker.get('managed_by') == 'netx' and isinstance(marker.get('files'), dict):
            if actual_hashes == marker['files']:
                return {'state': 'managed-copy', 'safe': True, 'reason': None}
            return {
                'state': 'modified-managed',
                'safe': False,
                'reason': f'{dst} contains local modifications to the installed NetX skill',
            }

    expected_hashes = _hash_tree(src, ignore=frozenset({SKILL_MARKER_NAME}))
    if actual_hashes == expected_hashes:
        return {'state': 'matching-copy', 'safe': True, 'reason': None}

    return {
        'state': 'custom-dir',
        'safe': False,
        'reason': f'{dst} already exists with custom or unmanaged skill files',
    }


def _unique_backup_path(dst: Path) -> Path:
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    cand = dst.parent / f'{dst.name}.bak.{stamp}'
    idx = 1
    while cand.exists() or cand.is_symlink():
        cand = dst.parent / f'{dst.name}.bak.{stamp}-{idx}'
        idx += 1
    return cand


def _write_skill_marker(dst: Path, src: Path) -> None:
    from netx import __version__
    hashes = _hash_tree(dst, ignore=frozenset({SKILL_MARKER_NAME}))
    payload = {
        'managed_by': 'netx',
        'version': __version__,
        'source': str(src),
        'files': hashes,
    }
    (dst / SKILL_MARKER_NAME).write_text(json.dumps(payload, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def _stage_skill_copy(src: Path, parent: Path) -> Path:
    stage = Path(tempfile.mkdtemp(prefix='.netx-skill-stage-', dir=str(parent)))
    try:
        shutil.copytree(src, stage, dirs_exist_ok=True)
        _write_skill_marker(stage, src)
        return stage
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _atomic_replace_skill(dst: Path, staged: Path, *, backup_existing: bool) -> str | None:
    """Atomically swap `staged` into `dst`, keeping a timestamped backup if requested."""
    backup_path: Path | None = None
    old_aside: Path | None = None
    try:
        if dst.exists() or dst.is_symlink():
            if backup_existing:
                backup_path = _unique_backup_path(dst)
                dst.rename(backup_path)
            else:
                old_aside = Path(tempfile.mkdtemp(prefix='.netx-skill-old-', dir=str(dst.parent)))
                old_slot = old_aside / dst.name
                dst.rename(old_slot)
        staged.rename(dst)
    except Exception:
        # Roll back if dst was moved aside and rename failed
        if not dst.exists() and not dst.is_symlink():
            if backup_path and (backup_path.exists() or backup_path.is_symlink()):
                backup_path.rename(dst)
                backup_path = None
            elif old_aside and ((old_aside / dst.name).exists() or (old_aside / dst.name).is_symlink()):
                (old_aside / dst.name).rename(dst)
        if staged.is_symlink():
            staged.unlink(missing_ok=True)
        elif staged.exists():
            shutil.rmtree(staged, ignore_errors=True)
        if old_aside and old_aside.exists():
            shutil.rmtree(old_aside, ignore_errors=True)
        raise
    if old_aside and old_aside.exists():
        shutil.rmtree(old_aside, ignore_errors=True)
    return str(backup_path) if backup_path else None


def _link_or_copy_skill(src: Path, dst: Path, *, force: bool = False) -> tuple[str, str | None]:
    info = _inspect_skill_target(src, dst)
    if not info['safe'] and not force:
        raise ValueError(
            f"{info['reason']}; move/remove it first or re-run with --force to back it up and replace it"
        )
    dst.parent.mkdir(parents=True, exist_ok=True)
    prefer_copy = not _is_editable_checkout()
    backup_existing = not info['safe']

    if not prefer_copy and info['state'] == 'managed-symlink-exact':
        return 'unchanged-symlink', None

    if prefer_copy:
        staged = _stage_skill_copy(src, dst.parent)
        backup = _atomic_replace_skill(dst, staged, backup_existing=backup_existing)
        return ('copied-with-backup' if backup else 'copied'), backup

    # Editable checkout: stage symlink (or fallback copy) before touching dst
    tmp_dir = Path(tempfile.mkdtemp(prefix='.netx-skill-stage-', dir=str(dst.parent)))
    staged_link = tmp_dir / dst.name
    try:
        try:
            os.symlink(src, staged_link, target_is_directory=True)
            mode = 'symlinked'
        except OSError:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            staged = _stage_skill_copy(src, dst.parent)
            backup = _atomic_replace_skill(dst, staged, backup_existing=backup_existing)
            return ('copied-with-backup' if backup else 'copied'), backup
        backup = _atomic_replace_skill(dst, staged_link, backup_existing=backup_existing)
        return (f'{mode}-with-backup' if backup else mode), backup
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _check_mcp_config_conflict(agent: str, plan: dict) -> str | None:
    """Validate that the target MCP config file has no unmanaged conflict or syntax error before writing."""
    mcp_raw = plan.get('mcp_config_path')
    if not mcp_raw:
        return None
    config_path = Path(mcp_raw)
    if not config_path.is_file():
        return None
    try:
        existing = config_path.read_text(encoding='utf-8')
    except OSError as exc:
        return f'cannot read {config_path}: {exc}'

    if agent == 'claude':
        try:
            data = json.loads(existing)
        except ValueError as exc:
            return f'{config_path} contains invalid JSON: {exc}'
        if not isinstance(data, dict):
            return f'expected top-level JSON object in {config_path}'
        servers = data.get('mcpServers')
        if servers is not None and not isinstance(servers, dict):
            return f'expected mcpServers object in {config_path}'
        return None

    marked = re.compile(r'# >>> netx-mcp >>>.*?# <<< netx-mcp <<<\n?', re.S)
    if agent == 'codex':
        if not marked.search(existing) and re.search(r'^\[mcp_servers\.netx(?:\.|\])', existing, re.M):
            return (
                f'{config_path} already contains an unmanaged [mcp_servers.netx] section; '
                'update it manually or remove it before running --install'
            )
        return None

    if agent == 'dsh':
        if not marked.search(existing) and re.search(r'^\s*-\s*id:\s*[\'"]?mcp-netx[\'"]?\s*$', existing, re.M):
            return (
                f'{config_path} already contains an unmanaged mcp-netx entry; '
                'update or remove it before running --install'
            )
        return None

    return None


def validate_agent_setup(agent: str, plan: dict, *, force: bool = False) -> list[str]:
    """Check all MCP config and Skill conflicts for `plan` without modifying any file on disk."""
    if agent == 'generic':
        return []
    conflicts: list[str] = []
    cfg_err = _check_mcp_config_conflict(agent, plan)
    if cfg_err:
        conflicts.append(cfg_err)
    src = Path(plan['skill_source'])
    skill_targets = plan.get('skill_targets') or [plan['skill_target']]
    for target in skill_targets:
        info = _inspect_skill_target(src, Path(target))
        if not info['safe'] and not force:
            conflicts.append(
                f"{info['reason']}; move/remove it first or re-run with --force to back it up and replace it"
            )
    return conflicts


def detect_installed_agents() -> list[str]:
    """Return coding agents detected on this machine (`claude`, `codex`, `dsh`)."""
    home = Path.home()
    found: list[str] = []
    if shutil.which('claude') or (home / '.claude.json').is_file() or (home / '.claude').is_dir():
        found.append('claude')
    if shutil.which('codex') or (home / '.codex').is_dir():
        found.append('codex')
    dsh_home = Path(os.environ.get('DSH_HOME') or (home / '.dsh')).expanduser()
    if shutil.which('dsh') or dsh_home.is_dir():
        found.append('dsh')
    return found


def refresh_installed_skills() -> list[dict]:
    """Re-sync any existing user-level NetX-managed skill directories after a package update.

    Custom or user-modified skill directories are preserved untouched.
    """
    src = skill_source_dir()
    home = Path.home()
    dsh_home = Path(os.environ.get('DSH_HOME') or (home / '.dsh')).expanduser()
    candidates = [
        home / '.claude' / 'skills' / 'netx',
        home / '.agents' / 'skills' / 'netx',
        dsh_home / 'skills' / 'netx',
    ]
    refreshed: list[dict] = []
    for dst in candidates:
        if dst.exists() or dst.is_symlink():
            info = _inspect_skill_target(src, dst)
            if not info['safe']:
                refreshed.append({'target': str(dst), 'action': 'skipped-custom', 'reason': info['reason']})
                continue
            action, backup = _link_or_copy_skill(src, dst, force=False)
            item = {'target': str(dst), 'action': action}
            if backup:
                item['backup'] = backup
            refreshed.append(item)
    return refreshed


def _upsert_json_mcp(config_path: Path, spec: dict) -> str:
    data: dict = {}
    if config_path.is_file():
        data = json.loads(config_path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            raise ValueError(f'expected top-level JSON object in {config_path}')
    servers = data.setdefault('mcpServers', {})
    if not isinstance(servers, dict):
        raise ValueError(f'expected mcpServers object in {config_path}')
    servers['netx'] = {
        'command': spec['command'],
        'args': spec['args'],
        'env': spec['env'],
    }
    if config_path.is_file():
        backup = config_path.with_suffix(config_path.suffix + '.bak')
        if not backup.exists():
            shutil.copyfile(config_path, backup)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    return 'updated'


def _upsert_codex_toml(config_path: Path, block: str) -> str:
    existing = config_path.read_text(encoding='utf-8') if config_path.is_file() else ''
    marked = re.compile(r'# >>> netx-mcp >>>.*?# <<< netx-mcp <<<\n?', re.S)
    if marked.search(existing):
        updated = marked.sub(lambda _m: block, existing)
    elif re.search(r'^\[mcp_servers\.netx(?:\.|\])', existing, re.M):
        raise ValueError(
            f'{config_path} already contains an unmanaged [mcp_servers.netx] section; '
            'update it manually or remove it before running --install'
        )
    else:
        sep = '' if (not existing or existing.endswith('\n\n')) else ('\n' if existing.endswith('\n') else '\n\n')
        updated = existing + sep + block
    if config_path.is_file():
        backup = config_path.with_suffix(config_path.suffix + '.bak')
        if not backup.exists():
            shutil.copyfile(config_path, backup)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(updated, encoding='utf-8')
    return 'updated'


def build_agent_plan(
    agent: str,
    *,
    scope: str = 'user',
    workspace: str | None = None,
    project_dir: str | None = None,
    dsh_dir: str | None = None,
    dsh_profile: str | None = None,
) -> dict:
    """Build exact MCP + Skill configuration plan for `claude`, `codex`, `dsh`, or `generic`."""
    if agent not in SUPPORTED_AGENTS:
        raise ValueError(f'unsupported agent {agent!r}; expected one of {SUPPORTED_AGENTS}')
    if scope not in ('user', 'project'):
        raise ValueError("scope must be 'user' or 'project'")

    spec = _mcp_launch_spec(workspace=workspace)
    src_skill = skill_source_dir()
    home = Path.home()
    proj = Path(project_dir).expanduser().resolve() if project_dir else Path.cwd().resolve()

    if agent == 'claude':
        mcp_path = (proj / '.mcp.json') if scope == 'project' else (home / '.claude.json')
        skill_dst = (proj / '.claude' / 'skills' / 'netx') if scope == 'project' else (home / '.claude' / 'skills' / 'netx')
        mcp_json = {'mcpServers': {'netx': {'command': spec['command'], 'args': spec['args'], 'env': spec['env']}}}
        env_flags = ' '.join(f'-e {k}={v}' for k, v in sorted(spec['env'].items()))
        cli_cmd = f"claude mcp add netx -s {scope} {env_flags} -- {spec['command']} {' '.join(spec['args'])}"
        return {
            'agent': 'claude',
            'scope': scope,
            'skill_source': str(src_skill),
            'skill_target': str(skill_dst),
            'mcp_config_path': str(mcp_path),
            'mcp_config': mcp_json,
            'claude_cli_command': cli_cmd,
            'spec': spec,
        }

    if agent == 'codex':
        mcp_path = (proj / '.codex' / 'config.toml') if scope == 'project' else (home / '.codex' / 'config.toml')
        skill_dst = (proj / '.agents' / 'skills' / 'netx') if scope == 'project' else (home / '.agents' / 'skills' / 'netx')
        toml_block = _render_codex_toml_block(spec)
        return {
            'agent': 'codex',
            'scope': scope,
            'skill_source': str(src_skill),
            'skill_target': str(skill_dst),
            'mcp_config_path': str(mcp_path),
            'mcp_toml_block': toml_block,
            'spec': spec,
        }

    if agent == 'dsh':
        dsh_home, profile_dir, profile_name = _resolve_dsh_profile_dir(
            dsh_dir, dsh_profile, scope=scope, proj=proj, home=home,
        )
        mcp_path = profile_dir / 'cordis.patch.yml'
        # DSH discovers user skills from ~/.dsh/skills/<name>; also link legacy/profile paths for compatibility.
        skill_dst = dsh_home / 'skills' / 'netx'
        profile_skill_dst = profile_dir / 'agents' / 'skills' / 'netx'
        global_skill_dst = dsh_home / 'agents' / 'skills' / 'netx'
        skill_targets = list(dict.fromkeys((str(skill_dst), str(profile_skill_dst), str(global_skill_dst))))
        yaml_block = _render_dsh_yaml_block(spec)
        return {
            'agent': 'dsh',
            'scope': scope,
            'dsh_home': str(dsh_home),
            'dsh_profile': profile_name,
            'skill_source': str(src_skill),
            'skill_target': str(skill_dst),
            'skill_targets': skill_targets,
            'global_skill_target': str(global_skill_dst),
            'mcp_config_path': str(mcp_path),
            'mcp_yaml_block': yaml_block,
            'note': (
                f'Merges the managed NetX MCP `- insert:` block directly into {mcp_path} '
                f'(profile={profile_name}) and links skills/netx/SKILL.md into {skill_dst}.'
            ),
            'spec': spec,
        }

    # generic
    mcp_json = {'mcpServers': {'netx': {'command': spec['command'], 'args': spec['args'], 'env': spec['env']}}}
    return {
        'agent': 'generic',
        'scope': scope,
        'skill_source': str(src_skill),
        'skill_target': str(src_skill),
        'mcp_config_path': None,
        'mcp_config': mcp_json,
        'spec': spec,
    }


def apply_agent_setup(
    agent: str,
    *,
    scope: str = 'user',
    workspace: str | None = None,
    project_dir: str | None = None,
    dsh_dir: str | None = None,
    dsh_profile: str | None = None,
    install: bool = False,
    force: bool = False,
) -> dict:
    """Preview (install=False) or install (install=True) NetX MCP + Skill for one agent.

    Pre-validates all MCP config and Skill conflicts before modifying any file on disk,
    and writes MCP config before atomically installing/updating the Skill directory.
    """
    plan = build_agent_plan(
        agent, scope=scope, workspace=workspace,
        project_dir=project_dir, dsh_dir=dsh_dir, dsh_profile=dsh_profile,
    )
    conflicts = validate_agent_setup(agent, plan, force=force)
    spec = plan.pop('spec')
    result = dict(plan, installed=False, actions=[])
    if conflicts:
        result['conflicts'] = conflicts
    if not install or agent == 'generic':
        result['ready'] = spec['diagnostics']['ready']
        result['missing_required'] = spec['diagnostics']['missing_required']
        return result

    if conflicts:
        raise ValueError('; '.join(conflicts))

    # Write MCP config first so a config failure never touches existing Skill files.
    mcp_path = Path(plan['mcp_config_path'])
    if agent == 'claude':
        act = _upsert_json_mcp(mcp_path, spec)
    elif agent == 'codex':
        act = _upsert_codex_toml(mcp_path, plan['mcp_toml_block'])
    elif agent == 'dsh':
        act = _upsert_dsh_cordis_patch(mcp_path, plan['mcp_yaml_block'])
    else:
        act = 'skipped'
    result['actions'].append({'kind': 'mcp_config', 'target': str(mcp_path), 'action': act})

    skill_targets = plan.get('skill_targets') or [plan['skill_target']]
    for target in skill_targets:
        skill_action, backup = _link_or_copy_skill(Path(plan['skill_source']), Path(target), force=force)
        entry = {'kind': 'skill', 'target': target, 'action': skill_action}
        if backup:
            entry['backup'] = backup
        result['actions'].append(entry)

    result['installed'] = True
    result['ready'] = spec['diagnostics']['ready']
    result['missing_required'] = spec['diagnostics']['missing_required']
    return result


def apply_agents_setup(
    agents: tuple[str, ...] | list[str],
    *,
    scope: str = 'user',
    workspace: str | None = None,
    project_dir: str | None = None,
    dsh_dir: str | None = None,
    dsh_profile: str | None = None,
    install: bool = False,
    force: bool = False,
) -> list[dict]:
    """Validate all target agents up front, then apply setup without partial writes on conflict."""
    if install:
        all_conflicts: list[str] = []
        for ag in agents:
            plan = build_agent_plan(
                ag, scope=scope, workspace=workspace,
                project_dir=project_dir, dsh_dir=dsh_dir, dsh_profile=dsh_profile,
            )
            all_conflicts.extend(validate_agent_setup(ag, plan, force=force))
        if all_conflicts:
            raise ValueError('; '.join(all_conflicts))
    return [
        apply_agent_setup(
            ag,
            scope=scope,
            workspace=workspace,
            project_dir=project_dir,
            dsh_dir=dsh_dir,
            dsh_profile=dsh_profile,
            install=install,
            force=force,
        )
        for ag in agents
    ]


def run_interactive_setup(
    *,
    scope: str = 'user',
    workspace: str | None = None,
    project_dir: str | None = None,
    dsh_dir: str | None = None,
    dsh_profile: str | None = None,
    force: bool = False,
) -> int:
    """REA-style interactive setup wizard: check/install EDA tools, pick agents, install MCP + Skill."""
    from netx import __version__
    from netx.application.tool_installer import install_eda_tools

    print(f'\nNetX v{__version__} — Interactive Setup\n')
    ensure_tool_path()
    eff_ws = workspace or str(Path.home() / '.cache' / 'netx' / 'workspace')
    diag = diagnose_environment(eff_ws)
    bins = diag['binaries']

    print('1. Local EDA toolchain check:')
    setup_tools = ('yosys', 'yosys-abc', 'bitwuzla', 'btormc', 'arisca')
    for name in setup_tools:
        info = bins.get(name, {})
        tag = 'OK' if info.get('available') else ('MISSING (required)' if info.get('required') else 'missing (optional)')
        loc = f" ({info['path']})" if info.get('path') else ''
        print(f'   - {name:10s}: {tag}{loc}')

    missing_any = [t for t in setup_tools if not bins.get(t, {}).get('available')]
    if missing_any:
        default_yn = 'Y/n' if not diag['ready'] else 'y/N'
        ans = input(f'\nInstall missing EDA tools ({", ".join(missing_any)}) into {toolchain_dir()}? [{default_yn}]: ').strip().lower()
        want_install = (ans in ('y', 'yes')) if diag['ready'] else (ans in ('', 'y', 'yes'))
        if want_install:
            res = install_eda_tools(quiet=False)
            for k, v in res.get('actions', {}).items():
                print(f'   -> {k}: {v.get("status")}' + (f" ({v.get('reason')})" if v.get('reason') else ''))
            if not res.get('ready', False):
                missing_req = ', '.join(res.get('missing_required') or [])
                print(f'\n[ERROR] Required EDA tools are still missing ({missing_req}).', file=sys.stderr)
                print('Aborting setup before modifying agent configs. Fix tool installation and re-run `netx setup`.', file=sys.stderr)
                return 1
        elif not diag['ready']:
            missing_req = ', '.join(diag.get('missing_required') or [])
            cont = input(f'\nRequired EDA tools ({missing_req}) are still missing. Write agent config anyway? [y/N]: ').strip().lower()
            if cont not in ('y', 'yes'):
                print('Aborted setup. Install required EDA tools via `netx install-tools` and re-run `netx setup`.')
                return 1

    detected = detect_installed_agents()
    num_map = {'1': 'claude', '2': 'codex', '3': 'dsh', '4': 'generic'}
    if detected:
        print('\n2. Detected coding agents (proposed MCP + Skill plan):')
        for ag in detected:
            preview = build_agent_plan(
                ag, scope=scope, workspace=workspace,
                project_dir=project_dir, dsh_dir=dsh_dir, dsh_profile=dsh_profile,
            )
            print(f'   - {ag}:')
            print(f"       MCP config : {preview['mcp_config_path']}")
            print(f"       NetX Skill : {preview['skill_target']}")
        raw = input(
            f'\nPress Enter to connect {", ".join(detected)} '
            '(or type names to override: claude, codex, dsh, generic, all; "n" to cancel) [Y]: '
        ).strip()
        low = raw.lower()
        if not raw or low in ('y', 'yes'):
            selected = list(detected)
        elif low in ('n', 'no', 'q', 'quit'):
            print('Setup cancelled; no agent configs were modified.')
            return 0
        elif low == 'all':
            selected = ['claude', 'codex', 'dsh']
        else:
            selected = []
            for tok in raw.replace(' ', ',').split(','):
                t = tok.strip().lower()
                if not t:
                    continue
                mapped = num_map.get(t, t)
                if mapped in SUPPORTED_AGENTS and mapped not in selected:
                    selected.append(mapped)
            if not selected:
                print('No valid agents selected; aborting setup.')
                return 1
    else:
        print('\n2. No local Claude Code, Codex, or DSH installation detected:')
        choices = [('1', 'claude', 'Claude Code (~/.claude.json + ~/.claude/skills/netx)'),
                   ('2', 'codex', 'OpenAI Codex CLI (~/.codex/config.toml + ~/.agents/skills/netx)'),
                   ('3', 'dsh', 'DeepSeek Harness / DSH (~/.dsh/profiles/.../cordis.patch.yml)'),
                   ('4', 'generic', 'Print generic stdio MCP JSON')]
        for num, key, label in choices:
            print(f'   [{num}] {label}')
        raw = input('\nEnter numbers or names (comma-separated, or "all") [default: generic]: ').strip()
        if not raw:
            selected = ['generic']
        elif raw.lower() == 'all':
            selected = ['claude', 'codex', 'dsh']
        else:
            selected = []
            for tok in raw.replace(' ', ',').split(','):
                t = tok.strip().lower()
                if not t:
                    continue
                mapped = num_map.get(t, t)
                if mapped in SUPPORTED_AGENTS and mapped not in selected:
                    selected.append(mapped)
            if not selected:
                print('No valid agents selected; aborting setup.')
                return 1

    install_targets = [ag for ag in selected if ag != 'generic']
    if install_targets:
        try:
            all_conflicts: list[str] = []
            for ag in install_targets:
                plan = build_agent_plan(
                    ag, scope=scope, workspace=workspace,
                    project_dir=project_dir, dsh_dir=dsh_dir, dsh_profile=dsh_profile,
                )
                all_conflicts.extend(validate_agent_setup(ag, plan, force=force))
            if all_conflicts:
                print('\n[ERROR] Setup aborted before modifying any files due to existing conflicts:', file=sys.stderr)
                for msg in all_conflicts:
                    print(f'  - {msg}', file=sys.stderr)
                return 1
        except Exception as exc:
            print(f'\n[ERROR] {exc}', file=sys.stderr)
            return 1

    print('')
    for ag in selected:
        install_flag = ag != 'generic'
        res = apply_agent_setup(
            ag,
            scope=scope,
            workspace=workspace,
            project_dir=project_dir,
            dsh_dir=dsh_dir,
            dsh_profile=dsh_profile,
            install=install_flag,
            force=force,
        )
        if ag == 'generic':
            print('Generic stdio MCP configuration:\n')
            print(json.dumps(res['mcp_config'], indent=2))
            print(f"\nSkill path: {res['skill_source']}\n")
        else:
            print(f'[OK] Connected {ag}:')
            for act in res['actions']:
                bak = f" [backup: {act['backup']}]" if act.get('backup') else ''
                print(f"     - {act['kind']}: {act['target']} ({act['action']}){bak}")

    print('\nSetup complete! Restart your agent and try asking:')
    print('  "Recover compact high-level behavioral Verilog from /path/to/top_primitive.v and formally prove equivalence."')
    print('\nRun `uvx netx-eda@latest setup` anytime to upgrade to the latest release.\n')
    return 0


def _remove_managed_block(config_path: Path, *, dry_run: bool) -> str:
    if not config_path.is_file():
        return 'not-present'
    existing = config_path.read_text(encoding='utf-8')
    marked = re.compile(r'\n?# >>> netx-mcp >>>.*?# <<< netx-mcp <<<\n?', re.S)
    if not marked.search(existing):
        return 'not-present'
    if dry_run:
        return 'would-remove'
    updated = marked.sub('\n', existing).strip()
    config_path.write_text((updated + '\n') if updated else '', encoding='utf-8')
    return 'removed'


def _remove_managed_skill(dst: Path, *, dry_run: bool) -> dict:
    if not dst.exists() and not dst.is_symlink():
        return {'kind': 'skill', 'target': str(dst), 'action': 'not-present'}
    src = skill_source_dir()
    info = _inspect_skill_target(src, dst)
    if not info['safe']:
        return {'kind': 'skill', 'target': str(dst), 'action': 'skipped-custom', 'reason': info['reason']}
    if dry_run:
        return {'kind': 'skill', 'target': str(dst), 'action': 'would-remove'}
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    else:
        shutil.rmtree(dst)
    return {'kind': 'skill', 'target': str(dst), 'action': 'removed'}


def uninstall_agent_setup(
    agent: str,
    *,
    scope: str = 'user',
    project_dir: str | None = None,
    dsh_dir: str | None = None,
    dsh_profile: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Disconnect NetX MCP config and remove NetX-managed Skill directories for one agent."""
    if agent not in ('claude', 'codex', 'dsh'):
        raise ValueError(f'unsupported uninstall agent {agent!r}; expected claude, codex, or dsh')
    plan = build_agent_plan(
        agent, scope=scope, project_dir=project_dir, dsh_dir=dsh_dir, dsh_profile=dsh_profile,
    )
    actions: list[dict] = []
    mcp_path = Path(plan['mcp_config_path'])
    if agent == 'claude':
        if not mcp_path.is_file():
            act = 'not-present'
        else:
            data = json.loads(mcp_path.read_text(encoding='utf-8'))
            servers = data.get('mcpServers') if isinstance(data, dict) else None
            if isinstance(servers, dict) and 'netx' in servers:
                if dry_run:
                    act = 'would-remove'
                else:
                    del servers['netx']
                    mcp_path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
                    act = 'removed'
            else:
                act = 'not-present'
        actions.append({'kind': 'mcp_config', 'target': str(mcp_path), 'action': act})
    else:
        act = _remove_managed_block(mcp_path, dry_run=dry_run)
        actions.append({'kind': 'mcp_config', 'target': str(mcp_path), 'action': act})

    skill_targets = plan.get('skill_targets') or [plan['skill_target']]
    for target in skill_targets:
        actions.append(_remove_managed_skill(Path(target), dry_run=dry_run))
    return {'agent': agent, 'scope': scope, 'dry_run': dry_run, 'actions': actions}


def uninstall_netx(
    agents: tuple[str, ...] | list[str] | None = None,
    *,
    scope: str = 'user',
    project_dir: str | None = None,
    dsh_dir: str | None = None,
    dsh_profile: str | None = None,
    purge_data: bool = False,
    dry_run: bool = False,
) -> dict:
    """Disconnect NetX from coding agents and optionally purge `~/.netx` + `~/.cache/netx`."""
    from netx.application.tool_installer import is_managed_toolchain_dir

    targets = tuple(agents) if agents else ('claude', 'codex', 'dsh')
    agent_results = [
        uninstall_agent_setup(
            ag, scope=scope, project_dir=project_dir, dsh_dir=dsh_dir, dsh_profile=dsh_profile, dry_run=dry_run,
        )
        for ag in targets
    ]

    data_actions: list[dict] = []
    if purge_data:
        tc = toolchain_dir()
        nh = netx_home()
        cache_dir = Path.home() / '.cache' / 'netx'

        tc_removed = False
        if not tc.exists():
            data_actions.append({'kind': 'data', 'target': str(tc), 'action': 'not-present'})
        elif not is_managed_toolchain_dir(tc):
            data_actions.append({'kind': 'data', 'target': str(tc), 'action': 'skipped-unmanaged'})
        elif dry_run:
            tc_removed = True
            data_actions.append({'kind': 'data', 'target': str(tc), 'action': 'would-remove'})
        else:
            shutil.rmtree(tc)
            tc_removed = True
            data_actions.append({'kind': 'data', 'target': str(tc), 'action': 'removed'})

        if not nh.exists():
            data_actions.append({'kind': 'data', 'target': str(nh), 'action': 'not-present'})
        elif nh.is_dir():
            remaining = [c.name for c in nh.iterdir() if not (tc_removed and c == tc)]
            if remaining:
                data_actions.append({'kind': 'data', 'target': str(nh), 'action': 'skipped-nonempty'})
            elif dry_run:
                data_actions.append({'kind': 'data', 'target': str(nh), 'action': 'would-remove'})
            else:
                shutil.rmtree(nh)
                data_actions.append({'kind': 'data', 'target': str(nh), 'action': 'removed'})

        if not cache_dir.exists():
            data_actions.append({'kind': 'data', 'target': str(cache_dir), 'action': 'not-present'})
        elif cache_dir.is_dir():
            if dry_run:
                data_actions.append({'kind': 'data', 'target': str(cache_dir), 'action': 'would-remove'})
            else:
                shutil.rmtree(cache_dir)
                data_actions.append({'kind': 'data', 'target': str(cache_dir), 'action': 'removed'})

    return {
        'status': 'dry-run' if dry_run else 'uninstalled',
        'dry_run': dry_run,
        'purge_data': purge_data,
        'agents': agent_results,
        'data': data_actions,
    }
