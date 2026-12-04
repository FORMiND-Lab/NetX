"""Cross-agent MCP & Skill configuration generator/installer for Claude Code, Codex, and DeepSeek DSH."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import sys
from netx.application.toolchain import diagnose_environment, ensure_tool_path


SUPPORTED_AGENTS = ('claude', 'codex', 'dsh', 'generic')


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


def _mcp_launch_spec(workspace: str | None = None, *, allow_export_path: bool = True) -> dict:
    """Build an absolute, non-login-shell-safe stdio MCP launch specification."""
    ensure_tool_path()
    diag = diagnose_environment(workspace or str(Path.home() / '.cache' / 'netx' / 'workspace'))
    # Preserve venv symlinks (never .resolve(), which dereferences .venv/bin/python outside the venv!)
    py_exe = os.path.abspath(sys.executable)
    ws = diag['workspace']
    env: dict[str, str] = {
        'NETX_WORKSPACE': ws,
        'NETX_RESPONSE_VIEW': 'compact',
        'NETX_MCP_TOOLSET': 'core',
    }
    if allow_export_path:
        env['NETX_ALLOW_EXPORT_PATH'] = '1'
    if _is_editable_checkout():
        env['PYTHONPATH'] = str(_repo_root())
    for bin_name, env_key in (
        ('yosys', 'NETX_YOSYS'),
        ('yosys-abc', 'NETX_ABC'),
        ('arisca', 'NETX_ARISCA'),
        ('bitwuzla', 'NETX_BITWUZLA'),
    ):
        p = diag['binaries'].get(bin_name, {}).get('path')
        if p:
            env[env_key] = p
    return {
        'command': py_exe,
        'args': ['-m', 'netx.server.mcp'],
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
    existing = ''
    if config_path.is_file():
        existing = config_path.read_text(encoding='utf-8')
        backup = config_path.with_suffix(config_path.suffix + '.bak')
        if not backup.exists():
            shutil.copyfile(config_path, backup)
    marked = re.compile(r'# >>> netx-mcp >>>.*?# <<< netx-mcp <<<\n?', re.S)
    if marked.search(existing):
        updated = marked.sub(block, existing)
    elif re.search(r'^\s*-\s*id:\s*[\'"]?mcp-netx[\'"]?\s*$', existing, re.M):
        raise ValueError(
            f'{config_path} already contains an unmanaged mcp-netx entry; '
            'update or remove it before running --install'
        )
    else:
        sep = '' if (not existing or existing.endswith('\n\n')) else ('\n' if existing.endswith('\n') else '\n\n')
        updated = existing + sep + block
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


def _link_or_copy_skill(src: Path, dst: Path) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    prefer_copy = not _is_editable_checkout()
    if dst.is_symlink():
        if not prefer_copy and dst.resolve() == src.resolve():
            return 'unchanged-symlink'
        dst.unlink()
    elif dst.exists():
        shutil.rmtree(dst)
    if prefer_copy:
        shutil.copytree(src, dst)
        return 'copied'
    try:
        os.symlink(src, dst, target_is_directory=True)
        return 'symlinked'
    except OSError:
        shutil.copytree(src, dst)
        return 'copied'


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
    """Re-sync any existing user-level NetX skill directories after a package update."""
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
            action = _link_or_copy_skill(src, dst)
            refreshed.append({'target': str(dst), 'action': action})
    return refreshed


def _upsert_json_mcp(config_path: Path, spec: dict) -> str:
    data: dict = {}
    if config_path.is_file():
        data = json.loads(config_path.read_text(encoding='utf-8'))
        backup = config_path.with_suffix(config_path.suffix + '.bak')
        if not backup.exists():
            shutil.copyfile(config_path, backup)
    servers = data.setdefault('mcpServers', {})
    if not isinstance(servers, dict):
        raise ValueError(f'expected mcpServers object in {config_path}')
    servers['netx'] = {
        'command': spec['command'],
        'args': spec['args'],
        'env': spec['env'],
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    return 'updated'


def _upsert_codex_toml(config_path: Path, block: str) -> str:
    existing = ''
    if config_path.is_file():
        existing = config_path.read_text(encoding='utf-8')
        backup = config_path.with_suffix(config_path.suffix + '.bak')
        if not backup.exists():
            shutil.copyfile(config_path, backup)
    marked = re.compile(r'# >>> netx-mcp >>>.*?# <<< netx-mcp <<<\n?', re.S)
    if marked.search(existing):
        updated = marked.sub(block, existing)
    elif re.search(r'^\[mcp_servers\.netx\]\s*$', existing, re.M):
        raise ValueError(
            f'{config_path} already contains an unmanaged [mcp_servers.netx] section; '
            'update it manually or remove it before running --install'
        )
    else:
        sep = '' if (not existing or existing.endswith('\n\n')) else ('\n' if existing.endswith('\n') else '\n\n')
        updated = existing + sep + block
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
) -> dict:
    """Preview (install=False) or install (install=True) NetX MCP + Skill for one agent."""
    plan = build_agent_plan(
        agent, scope=scope, workspace=workspace,
        project_dir=project_dir, dsh_dir=dsh_dir, dsh_profile=dsh_profile,
    )
    spec = plan.pop('spec')
    result = dict(plan, installed=False, actions=[])
    if not install or agent == 'generic':
        result['ready'] = spec['diagnostics']['ready']
        result['missing_required'] = spec['diagnostics']['missing_required']
        return result

    skill_targets = plan.get('skill_targets') or [plan['skill_target']]
    for target in skill_targets:
        skill_action = _link_or_copy_skill(Path(plan['skill_source']), Path(target))
        result['actions'].append({'kind': 'skill', 'target': target, 'action': skill_action})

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
    result['installed'] = True
    result['ready'] = spec['diagnostics']['ready']
    result['missing_required'] = spec['diagnostics']['missing_required']
    return result


def run_interactive_setup(
    *,
    scope: str = 'user',
    workspace: str | None = None,
    project_dir: str | None = None,
    dsh_dir: str | None = None,
    dsh_profile: str | None = None,
) -> int:
    """REA-style interactive setup wizard: check/install EDA tools, pick agents, install MCP + Skill."""
    from netx import __version__
    from netx.application.tool_installer import install_eda_tools

    print(f'\nNetX v{__version__} — Interactive Setup\n')
    ensure_tool_path()
    diag = diagnose_environment(workspace or str(Path.home() / '.cache' / 'netx' / 'workspace'))
    bins = diag['binaries']

    print('1. Local EDA toolchain check:')
    for name in ('yosys', 'yosys-abc', 'bitwuzla', 'arisca'):
        info = bins.get(name, {})
        tag = 'OK' if info.get('available') else ('MISSING (required)' if info.get('required') else 'missing (optional)')
        loc = f" ({info['path']})" if info.get('path') else ''
        print(f'   - {name:10s}: {tag}{loc}')

    missing_any = [t for t in ('yosys', 'yosys-abc', 'bitwuzla', 'arisca') if not bins.get(t, {}).get('available')]
    if missing_any:
        default_yn = 'Y/n' if not diag['ready'] else 'y/N'
        ans = input(f'\nInstall missing EDA tools ({", ".join(missing_any)}) into ~/.local? [{default_yn}]: ').strip().lower()
        want_install = (ans in ('y', 'yes')) if diag['ready'] else (ans in ('', 'y', 'yes'))
        if want_install:
            res = install_eda_tools(quiet=False)
            for k, v in res.get('actions', {}).items():
                print(f'   -> {k}: {v.get("status")}' + (f" ({v.get('reason')})" if v.get('reason') else ''))

    detected = detect_installed_agents()
    print('\n2. Select coding agents to connect (MCP server + NetX Skill):')
    choices = [('1', 'claude', 'Claude Code (~/.claude.json + ~/.claude/skills/netx)'),
               ('2', 'codex', 'OpenAI Codex CLI (~/.codex/config.toml + ~/.agents/skills/netx)'),
               ('3', 'dsh', 'DeepSeek Harness / DSH (~/.dsh/profiles/.../cordis.patch.yml)'),
               ('4', 'generic', 'Print generic stdio MCP JSON (Cursor / Windsurf / custom)')]
    for num, key, label in choices:
        mark = ' [detected]' if key in detected else ''
        print(f'   [{num}] {label}{mark}')

    default_pick = ','.join(detected) if detected else 'claude'
    raw = input(f'\nEnter numbers or names (comma-separated, or "all") [default: {default_pick}]: ').strip()
    if not raw:
        selected = detected or ['claude']
    elif raw.lower() == 'all':
        selected = ['claude', 'codex', 'dsh']
    else:
        num_map = {'1': 'claude', '2': 'codex', '3': 'dsh', '4': 'generic'}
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
        )
        if ag == 'generic':
            print('Generic stdio MCP configuration:\n')
            print(json.dumps(res['mcp_config'], indent=2))
            print(f"\nSkill path: {res['skill_source']}\n")
        else:
            print(f'[OK] Connected {ag}:')
            for act in res['actions']:
                print(f"     - {act['kind']}: {act['target']} ({act['action']})")

    print('\nSetup complete! Restart your agent and try asking:')
    print('  "Recover compact high-level behavioral Verilog from /path/to/top_primitive.v and formally prove equivalence."')
    print('\nRun `netx update` anytime to upgrade to the latest release.\n')
    return 0
