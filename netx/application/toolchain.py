"""Bind configured external executables to an investigation's evidence."""
from functools import lru_cache
import hashlib
import importlib.metadata
import os
from pathlib import Path
import shutil
import sys


def netx_home() -> Path:
    """Private NetX user directory (`$NETX_HOME` or `~/.netx`)."""
    raw = os.environ.get("NETX_HOME", "").strip()
    return Path(raw).expanduser().resolve() if raw else (Path.home() / ".netx")


def toolchain_dir() -> Path:
    """Private NetX-managed EDA toolchain directory (`$NETX_TOOLCHAIN_DIR` or `~/.netx/toolchain`)."""
    raw = os.environ.get("NETX_TOOLCHAIN_DIR", "").strip()
    return Path(raw).expanduser().resolve() if raw else (netx_home() / "toolchain")


def extra_tool_dirs() -> list[str]:
    """Standard non-login install locations checked after PATH for EDA binaries."""
    home = Path.home()
    candidates = (
        toolchain_dir() / "bin",
        Path(sys.executable).parent,
        home / ".local" / "bin",
        home / ".local" / "opt" / "oss-cad-suite" / "bin",
        Path("/opt/oss-cad-suite/bin"),
        Path("/usr/local/bin"),
        Path("/opt/homebrew/bin"),
    )
    out: list[str] = []
    seen: set[str] = set()
    for p in candidates:
        s = str(p)
        if s not in seen and p.is_dir():
            seen.add(s)
            out.append(s)
    return out


def ensure_tool_path() -> None:
    """Ensure private `~/.netx/toolchain/bin` and standard EDA dirs are on PATH."""
    cur = os.environ.get("PATH", "")
    parts = [p for p in cur.split(os.pathsep) if p]
    tc_bin = toolchain_dir() / "bin"
    if tc_bin.is_dir():
        tc_s = str(tc_bin)
        parts = [tc_s] + [p for p in parts if p != tc_s]
    seen = set(parts)
    added = [d for d in extra_tool_dirs() if d not in seen]
    new_path = os.pathsep.join(parts + added)
    if new_path != cur:
        os.environ["PATH"] = new_path


def _search_path() -> str:
    cur = os.environ.get("PATH", "")
    tc_bin = toolchain_dir() / "bin"
    head = ([str(tc_bin)] if tc_bin.is_dir() else []) + [str(Path(sys.executable).parent)]
    parts = head + [p for p in cur.split(os.pathsep) if p] + extra_tool_dirs()
    dedup = list(dict.fromkeys(parts))
    return os.pathsep.join(dedup)


@lru_cache(maxsize=64)
def _hash(path, size, mtime_ns, ctime_ns):
    h=hashlib.sha256()
    with open(path,'rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
    return h.hexdigest()


def fingerprints():
    result={}
    search=_search_path()
    for name,configured in (('yosys',os.environ.get('NETX_YOSYS','yosys')),
                            ('yosys-abc',os.environ.get('NETX_ABC','yosys-abc')),
                            ('bitwuzla',os.environ.get('NETX_BITWUZLA','bitwuzla')),
                            ('btormc',os.environ.get('NETX_BTORMC','btormc')),
                            ('sby',os.environ.get('NETX_SBY','sby')),
                            ('iverilog',os.environ.get('NETX_IVERILOG','iverilog')),
                            ('vvp',os.environ.get('NETX_VVP','vvp')),
                            ('rIC3',os.environ.get('NETX_RIC3','rIC3')),
                            ('arisca',os.environ.get('NETX_ARISCA','arisca')),
                            ('amulet',os.environ.get('NETX_AMULET','amulet'))):
        path=shutil.which(configured,path=search)
        item={'configured':configured,'path':path}
        if name=='arisca':item['mode']=os.environ.get('NETX_ARISCA_MODE','single')
        if path:
            p=Path(path).resolve();s=p.stat()
            item.update(realpath=str(p),sha256=_hash(str(p),s.st_size,s.st_mtime_ns,s.st_ctime_ns))
        result[name]=item
    return result


def diagnose_environment(workspace=None) -> dict:
    """Inspect EDA binaries and Python dependencies for `netx doctor` and MCP health checks."""
    search = _search_path()
    bin_specs = (
        ('yosys', 'NETX_YOSYS', 'yosys', True, 'RTL elaboration and AIG lowering'),
        ('yosys-abc', 'NETX_ABC', 'yosys-abc', True, 'Combinational & sequential equivalence checking (CEC / dprove / PDR)'),
        ('iverilog', 'NETX_IVERILOG', 'iverilog', False, 'Sequential co-simulation and sim-diff compiler (recommended for sequential targets)'),
        ('vvp', 'NETX_VVP', 'vvp', False, 'Icarus Verilog simulation runtime (recommended for sequential targets)'),
        ('arisca', 'NETX_ARISCA', 'arisca', False, 'Algebraic SCA verifier for wide multipliers/squarers'),
        ('bitwuzla', 'NETX_BITWUZLA', 'bitwuzla', False, 'Word-level SMT solver for compact RTL-to-RTL bridges and k-induction'),
        ('btormc', 'NETX_BTORMC', 'btormc', False, 'Bounded model checking for trigger witnesses and sequential audit invariants'),
        ('rIC3', 'NETX_RIC3', 'rIC3', False, 'Optional fast IC3/PDR engine for sequential equivalence checking'),
        ('sby', 'NETX_SBY', 'sby', False, 'Optional SymbiYosys sequential/BMC frontend'),
        ('amulet', 'NETX_AMULET', 'amulet', False, 'Optional multiplier verifier'),
    )
    binaries = {}
    missing_req = []
    missing_opt = []
    for name, env_var, default_bin, required, role in bin_specs:
        configured = os.environ.get(env_var, default_bin) if env_var else default_bin
        found = shutil.which(configured, path=search)
        if not found and configured != default_bin:
            found = shutil.which(default_bin, path=search)
        avail = bool(found)
        tc_bin = toolchain_dir() / 'bin'
        src_kind = None
        if found:
            fp = Path(found).resolve()
            tc_resolved = toolchain_dir().resolve()
            src_kind = 'bundled' if (tc_resolved in fp.parents or Path(found).parent.resolve() == tc_bin.resolve()) else 'system'
        binaries[name] = {
            'available': avail,
            'required': required,
            'configured': configured,
            'env_var': env_var,
            'path': str(Path(found).resolve()) if found else None,
            'source': src_kind,
            'role': role,
        }
        if not avail:
            (missing_req if required else missing_opt).append(name)

    pkg_specs = (
        ('mcp', 'mcp', True, 'Stdio MCP server for Claude Code / Codex / DeepSeek DSH'),
        ('pyslang', 'pyslang', True, 'Source-RTL operator cost auditing (audit_cost)'),
        ('python-sat', 'pysat', True, 'Certified adder-polynomial arithmetic recovery (bounded SAT), cube lookahead, and fault localization (UNSAT-core MCS)'),
        ('numpy', 'numpy', True, 'Bit-parallel multi-density simulation'),
        ('pydantic', 'pydantic', True, 'Request/evidence contract validation'),
        ('jsonschema', 'jsonschema', True, 'Operation argument schema validation'),
        ('psutil', 'psutil', True, 'Isolated worker process-group management'),
    )
    packages = {}
    for dist_name, mod_name, required, role in pkg_specs:
        try:
            ver = importlib.metadata.version(dist_name)
            avail = True
        except importlib.metadata.PackageNotFoundError:
            ver = None
            avail = False
        packages[dist_name] = {'available': avail, 'required': required, 'version': ver, 'role': role}
        if not avail:
            (missing_req if required else missing_opt).append(dist_name)

    native_ok = False
    try:
        import netx._native  # noqa: F401
        native_ok = True
    except Exception:
        native_ok = False
    packages['netx._native'] = {
        'available': native_ok,
        'required': False,
        'version': 'compiled' if native_ok else None,
        'role': 'Optional C++ SIMD accelerator for exhaustive <=24-bit EPS proofs',
    }

    from netx.verify.omp_eps import diagnose_omp_eps_toolchain

    cxx_info = diagnose_omp_eps_toolchain()
    binaries['c++'] = {
        'available': cxx_info['available'],
        'required': False,
        'configured': os.environ.get('NETX_CXX') or os.environ.get('CXX') or 'c++',
        'env_var': 'NETX_CXX',
        'path': cxx_info['compiler'],
        'source': cxx_info.get('source'),
        'role': 'Optional C++17 compiler for multi-threaded SIMD exhaustive EPS proofs (21..32 PIs)',
        **({'error': cxx_info['error']} if cxx_info.get('error') else {}),
        **({'last_compile_error': cxx_info['last_compile_error']} if cxx_info.get('last_compile_error') else {}),
    }

    resolved_ws = str(Path(workspace or os.environ.get('NETX_WORKSPACE') or '.netx').expanduser().resolve())
    return {
        'status': 'ready' if not missing_req else 'missing-required-tools',
        'ready': not missing_req,
        'python': {'executable': sys.executable, 'version': sys.version.split()[0]},
        'workspace': resolved_ws,
        'toolchain_dir': str(toolchain_dir()),
        'binaries': binaries,
        'python_packages': packages,
        'missing_required': missing_req,
        'missing_optional': missing_opt,
        'install_hint': 'uvx netx-eda setup',
    }
