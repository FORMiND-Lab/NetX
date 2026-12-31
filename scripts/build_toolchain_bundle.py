#!/usr/bin/env python3
"""Build a trimmed, self-relocating native EDA toolchain bundle for NetX.

Packages ONLY the native & formal binaries NetX uses (`yosys`, `yosys-abc`,
`bitwuzla`, `btormc`, `iverilog`, `vvp`, `sby`, `yosys-smtbmc`, and precompiled `arisca`
+ `portfolio.toml`), along with their transitive shared libraries, `lib/ivl/`,
`share/yosys/` (+ pure-Python `click` for `sby`), upstream license notices,
and `manifest.json`.
"""
from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import resource
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

ARISCA_REPO = 'https://github.com/LittleBlackCQ/arisca.git'
ARISCA_REV = 'ba259cd574a38e1770acd5edca18f4658183bb03'
OSS_CAD_RELEASES_API = 'https://api.github.com/repos/YosysHQ/oss-cad-suite-build/releases?per_page=50'
OSS_CAD_NATIVE_TOOLS = ('yosys', 'yosys-abc', 'bitwuzla', 'btormc', 'iverilog', 'vvp')
OSS_CAD_PYTHON_TOOLS = ('sby', 'yosys-smtbmc')
OSS_CAD_TOOLS = OSS_CAD_NATIVE_TOOLS + OSS_CAD_PYTHON_TOOLS
VERIFY_MEMORY_BYTES = 4 * 1024**3
VERIFY_TIMEOUT_SECONDS = 90
IVL_KEEP_PREFIXES = (
    'ivl', 'vvp', 'null', 'system.vpi', 'v2005_math.vpi',
    'v2009.vpi', 'va_math.vpi', 'vpi_debug.vpi', 'include',
)
LINUX_CORE_LIB_PREFIXES = (
    'ld-linux', 'libc.so', 'libm.so', 'libdl.so', 'libpthread.so',
    'librt.so', 'libgcc_s.so', 'libstdc++.so', 'libresolv.so',
    'libnss_', 'libutil.so', 'libcrypt.so',
)


def detect_platform() -> str:
    mapping = {
        ('Linux', 'x86_64'): 'linux-x64',
        ('Linux', 'amd64'): 'linux-x64',
        ('Linux', 'aarch64'): 'linux-arm64',
        ('Linux', 'arm64'): 'linux-arm64',
        ('Darwin', 'arm64'): 'darwin-arm64',
        ('Darwin', 'x86_64'): 'darwin-x64',
    }
    plat = mapping.get((platform.system(), platform.machine().lower()))
    if not plat:
        raise RuntimeError(f'Unsupported host platform: {platform.system()}/{platform.machine()}')
    return plat


def _gh_headers(url: str) -> dict[str, str]:
    headers = {'User-Agent': 'netx-toolchain-builder'}
    tok = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if tok and url.startswith('https://api.github.com/'):
        headers['Authorization'] = f'Bearer {tok}'
    if url.startswith('https://api.github.com/'):
        headers['Accept'] = 'application/vnd.github+json'
    return headers


def _fetch_oss_cad_release(plat: str) -> tuple[str, str, str]:
    for page in range(1, 4):
        url = f'{OSS_CAD_RELEASES_API}&page={page}'
        req = urllib.request.Request(url, headers=_gh_headers(url))
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            releases = json.loads(resp.read().decode('utf-8'))
        if isinstance(releases, dict):
            releases = [releases]
        if not releases:
            break
        for rel in releases:
            if not isinstance(rel, dict) or rel.get('draft'):
                continue
            tag = rel.get('tag_name') or 'latest'
            for asset in rel.get('assets', []):
                name = asset.get('name', '')
                if f'oss-cad-suite-{plat}-' in name and name.endswith('.tgz'):
                    return tag, name, asset['browser_download_url']
    raise RuntimeError(f'No oss-cad-suite-{plat}-*.tgz asset found in recent releases ({OSS_CAD_RELEASES_API})')


def _extract_oss_cad(tar: tarfile.TarFile, dest: Path) -> None:
    """Extract upstream OSS CAD Suite safely, skipping broken out-of-tree symlinks (e.g. Adwaita icons)."""
    if hasattr(tarfile, 'data_filter'):
        def _filt(member: tarfile.TarInfo, dest_path: str):
            try:
                return tarfile.data_filter(member, dest_path)
            except (tarfile.LinkOutsideDestinationError, tarfile.AbsoluteLinkError, tarfile.SpecialFileError):
                return None
        tar.extractall(path=dest, filter=_filt)
    else:
        tar.extractall(path=dest)


def _download(url: str, dest: Path) -> None:
    print(f'[bundle] Downloading {url} ...', flush=True)
    req = urllib.request.Request(url, headers=_gh_headers(url))
    with urllib.request.urlopen(req, timeout=600.0) as resp, dest.open('wb') as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)


def _copy_entry(src_root: Path, dst_root: Path, rel: Path, copied: set[Path]) -> list[Path]:
    src_root_norm = os.path.normpath(str(src_root.resolve()))
    real_files: list[Path] = []
    cur = rel
    seen: set[Path] = set()
    while cur not in seen:
        seen.add(cur)
        src = src_root / cur
        if not src.exists() and not src.is_symlink():
            break
        dst = dst_root / cur
        if cur not in copied:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                os.symlink(os.readlink(src), dst)
                copied.add(cur)
            elif src.is_file():
                shutil.copy2(src, dst)
                copied.add(cur)
                real_files.append(src)
            elif src.is_dir():
                shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
                copied.add(cur)
                break
        if src.is_symlink():
            lt = os.readlink(src)
            nxt = os.path.normpath(lt if os.path.isabs(lt) else os.path.join(os.path.dirname(str(src)), lt))
            if os.path.commonpath([src_root_norm, nxt]) != src_root_norm:
                break
            rel_s = os.path.relpath(nxt, src_root_norm)
            if rel_s == '.':
                break
            cur = Path(rel_s)
        else:
            if src.is_file() and src not in real_files:
                real_files.append(src)
            break
    return real_files


def _elf_needed(path: Path) -> list[str]:
    for cmd, pat in (
        (['readelf', '-d', str(path)], re.compile(r'\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]')),
        (['objdump', '-p', str(path)], re.compile(r'NEEDED\s+(\S+)')),
    ):
        if shutil.which(cmd[0]):
            r = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if r.returncode == 0:
                return pat.findall(r.stdout)
    return []


def _macho_needed(path: Path) -> list[str]:
    if not shutil.which('otool'):
        return []
    r = subprocess.run(['otool', '-L', str(path)], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        return []
    deps: list[str] = []
    for line in r.stdout.splitlines()[1:]:
        dep = line.strip().split(' (compatibility', 1)[0].strip()
        if dep and not dep.startswith(('/System/', '/usr/lib/')):
            deps.append(dep)
    return deps


def _extract_wrapper_refs(script_path: Path, src_root: Path) -> list[Path]:
    try:
        raw = script_path.read_bytes()
    except OSError:
        return []
    if len(raw) > 65536 or b'\x00' in raw[:1024]:
        return []
    text = raw.decode('utf-8', errors='ignore')
    refs: list[Path] = []
    for m in re.finditer(r'(?:bin|libexec|lib|share)/[A-Za-z0-9._+/=-]+', text):
        rel = Path(m.group(0))
        # Never drag OSS CAD Suite's embedded tabbypy3 / libpython via generic wrapper env vars
        if rel.name == 'tabbypy3' or 'python' in rel.parts:
            continue
        if (src_root / rel).exists() or (src_root / rel).is_symlink():
            refs.append(rel)
    return refs


def _is_python_script(path: Path) -> bool:
    try:
        raw = path.read_bytes()[:2048]
    except OSError:
        return False
    if b'\x00' in raw:
        return False
    head = raw.decode('utf-8', errors='ignore')
    first = head.splitlines()[0] if head else ''
    return 'python' in first.lower() or ('import ' in head and 'sys.path' in head)


def _write_python_tool_wrapper(path: Path, tool: str, comment: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'#!/bin/sh\n# {comment}\n'
        'HERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\n'
        'TOP="$(CDPATH= cd -- "$HERE/.." && pwd)"\n'
        'export PATH="$TOP/../bin:$HERE:$PATH"\n'
        'export PYTHONPATH="$TOP/share/yosys/python3${PYTHONPATH:+:$PYTHONPATH}"\n'
        f'exec "${{NETX_PYTHON:-python3}}" "$TOP/libexec/{tool}" "$@"\n',
        encoding='utf-8',
    )
    path.chmod(0o755)


def trim_oss_cad_suite(src_root: Path, dst_root: Path, plat: str) -> dict:
    src_root = src_root.resolve()
    dst_root.mkdir(parents=True, exist_ok=True)
    copied: set[Path] = set()
    worklist: deque[Path] = deque()
    scanned: set[Path] = set()

    def enqueue(rel: Path) -> None:
        for rf in _copy_entry(src_root, dst_root, rel, copied):
            if rf not in scanned:
                worklist.append(rf)
            for ref in _extract_wrapper_refs(rf, src_root):
                for rf2 in _copy_entry(src_root, dst_root, ref, copied):
                    if rf2 not in scanned:
                        worklist.append(rf2)

    for tool in OSS_CAD_NATIVE_TOOLS:
        for sub in ('bin', 'libexec', 'lib'):
            cand = Path(sub) / tool
            if (src_root / cand).exists() or (src_root / cand).is_symlink():
                enqueue(cand)

    # Yosys's internal `abc` pass spawns `<yosys-exe-dir>/../lib/yosys-abc` (which on Linux OSS CAD Suite
    # is a `../bin/yosys-abc` symlink that Python 3.10's backported tarfile.data_filter can strip).
    # Materialize `lib/yosys-abc` as a real self-relocating POSIX wrapper so it survives all tar extractors.
    if (dst_root / 'bin' / 'yosys-abc').exists():
        lib_abc = dst_root / 'lib' / 'yosys-abc'
        lib_abc.parent.mkdir(parents=True, exist_ok=True)
        if lib_abc.exists() or lib_abc.is_symlink():
            lib_abc.unlink()
        write_wrapper(lib_abc, '../bin/yosys-abc', 'netx-toolchain: yosys internal abc helper')

    # Copy Icarus Verilog runtime targets/VPIs and trace ivl/ivlpp wrappers + shared-lib deps
    ivl_dir = src_root / 'lib' / 'ivl'
    if ivl_dir.is_dir():
        for entry in sorted(ivl_dir.iterdir()):
            if not any(entry.name.startswith(pfx) for pfx in IVL_KEEP_PREFIXES):
                continue
            rel = entry.relative_to(src_root)
            if entry.is_dir() and not entry.is_symlink():
                _copy_entry(src_root, dst_root, rel, copied)
            else:
                enqueue(rel)

    for meta in ('VERSION', 'environment', 'share/yosys', 'license', 'share/licenses', 'LICENSE', 'COPYING'):
        if (src_root / meta).exists():
            _copy_entry(src_root, dst_root, Path(meta), copied)

    # Strip precompiled __pycache__ under share/yosys/python3 to keep bundle clean & portable
    py3_dir = dst_root / 'share' / 'yosys' / 'python3'
    if py3_dir.is_dir():
        for pc in list(py3_dir.rglob('__pycache__')):
            if pc.is_dir():
                shutil.rmtree(pc, ignore_errors=True)

    # Bundle pure-Python `sby` + `yosys-smtbmc` with bundled `click` (avoids 294 MiB tabbypy3)
    py_tools_bundled: list[str] = []
    for pytool in OSS_CAD_PYTHON_TOOLS:
        src_py = None
        for cand in (src_root / 'libexec' / pytool, src_root / 'bin' / pytool):
            if cand.is_file() and _is_python_script(cand):
                src_py = cand
                break
        if src_py is not None:
            dst_py = dst_root / 'libexec' / pytool
            dst_py.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_py, dst_py)
            dst_py.chmod(0o755)
            _write_python_tool_wrapper(
                dst_root / 'bin' / pytool,
                pytool,
                f'netx-toolchain: {pytool} via system python3 + bundled sby/click modules',
            )
            py_tools_bundled.append(pytool)

    if py_tools_bundled:
        click_src = None
        for sp in sorted((src_root / 'lib').glob('python3*/site-packages/click')):
            if sp.is_dir():
                click_src = sp
                break
        if click_src is not None:
            py3_dir.mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                click_src,
                py3_dir / 'click',
                ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo'),
                dirs_exist_ok=True,
            )
            for lic_p in sorted(click_src.parent.glob('click-*.dist-info/*LICENSE*')):
                if lic_p.is_file():
                    lic_dst = dst_root / 'share' / 'licenses' / 'click'
                    lic_dst.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(lic_p, lic_dst / lic_p.name)

    lib_dir = src_root / 'lib'
    if plat.startswith('linux-') and lib_dir.is_dir():
        for entry in lib_dir.iterdir():
            if any(entry.name.startswith(pfx) for pfx in LINUX_CORE_LIB_PREFIXES):
                enqueue(entry.relative_to(src_root))

    lib_index: dict[str, list[Path]] = {}
    for sub in ('lib', 'libexec'):
        base = src_root / sub
        if base.is_dir():
            for cur_root, _dirs, files in os.walk(base):
                for fname in files:
                    lib_index.setdefault(fname, []).append((Path(cur_root) / fname).relative_to(src_root))

    is_macos = plat.startswith('darwin-')
    while worklist:
        bin_file = worklist.popleft()
        if bin_file in scanned or not bin_file.is_file():
            continue
        scanned.add(bin_file)
        for dep in (_macho_needed(bin_file) if is_macos else _elf_needed(bin_file)):
            for rel_lib in lib_index.get(Path(dep).name, []):
                enqueue(rel_lib)

    return {'copied_entries': len(copied), 'scanned_binaries': len(scanned)}


def build_arisca(work_dir: Path, dst_dir: Path) -> dict:
    git_bin = shutil.which('git')
    cargo_bin = shutil.which('cargo') or str(Path.home() / '.cargo' / 'bin' / 'cargo')
    if not git_bin or not Path(cargo_bin).is_file():
        raise RuntimeError('git and cargo are required to build Arisca')
    src_dir = work_dir / 'arisca-src'
    subprocess.run([git_bin, 'clone', '--recursive', ARISCA_REPO, str(src_dir)], check=True)
    subprocess.run([git_bin, '-C', str(src_dir), 'checkout', ARISCA_REV], check=True)
    subprocess.run([git_bin, '-C', str(src_dir), 'submodule', 'sync', '--recursive'], check=True)
    subprocess.run([git_bin, '-C', str(src_dir), 'submodule', 'update', '--init', '--recursive'], check=True)
    subprocess.run([cargo_bin, 'build', '--release'], cwd=str(src_dir), check=True)

    dst_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_dir / 'target' / 'release' / 'arisca', dst_dir / 'arisca')
    (dst_dir / 'arisca').chmod(0o755)
    shutil.copy2(src_dir / 'portfolio.toml', dst_dir / 'portfolio.toml')
    for lic in ('LICENSE', 'LICENSE.md', 'COPYING'):
        if (src_dir / lic).is_file():
            shutil.copy2(src_dir / lic, dst_dir / 'LICENSE')
            break
    return {'revision': ARISCA_REV}


def write_wrapper(path: Path, rel_target: str, comment: str) -> None:
    path.write_text(
        f'#!/bin/sh\n# {comment}\nHERE="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\nexec "$HERE/{rel_target}" "$@"\n',
        encoding='utf-8',
    )
    path.chmod(0o755)


def _limit_solver_memory() -> None:
    limit = VERIFY_MEMORY_BYTES
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    resource.setrlimit(resource.RLIMIT_AS, (limit, hard))


def _group_rss_bytes(pgid: int) -> int:
    rows = subprocess.run(
        ['/bin/ps', '-ax', '-o', 'pgid=', '-o', 'rss='],
        check=True, capture_output=True, text=True, timeout=3, start_new_session=True,
    ).stdout.splitlines()
    total_kib = 0
    for row in rows:
        if row.strip():
            group, rss = row.split()
            if int(group) == pgid:
                total_kib += int(rss)
    return total_kib * 1024


def _communicate_macos(proc: subprocess.Popen[str]) -> tuple[str, str]:
    # Darwin can reserve more virtual address space than the limit before exec.
    # Bound the resident memory of the solver and its children instead.
    deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, VERIFY_TIMEOUT_SECONDS)
        try:
            return proc.communicate(timeout=min(remaining, 0.25))
        except subprocess.TimeoutExpired:
            if _group_rss_bytes(proc.pid) > VERIFY_MEMORY_BYTES:
                raise MemoryError(f'Bundle verification exceeded {VERIFY_MEMORY_BYTES} bytes RSS: {proc.args}')


def _run_verify(cmd: list[str], *, env: dict[str, str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    macos = sys.platform == 'darwin'
    with subprocess.Popen(
        cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True, preexec_fn=None if macos else _limit_solver_memory,
    ) as proc:
        try:
            if macos:
                stdout, stderr = _communicate_macos(proc)
            else:
                stdout, stderr = proc.communicate(timeout=VERIFY_TIMEOUT_SECONDS)
            if proc.returncode != 0:
                raise RuntimeError(
                    f'Bundle verification command failed (rc={proc.returncode}): {cmd}\n'
                    f'--- stdout ---\n{stdout[-3000:]}\n--- stderr ---\n{stderr[-3000:]}'
                )
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
        except BaseException:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                if sig == signal.SIGTERM:
                    time.sleep(0.2)
            raise


def verify_bundle(archive_path: Path, *, include_arisca: bool) -> dict:
    versions: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix='netx-bundle-verify-') as td:
        root = Path(td)
        ext = root / 'extracted'
        ext.mkdir()
        with tarfile.open(archive_path, 'r:gz') as tar:
            tar.extractall(path=ext, filter='data') if hasattr(tarfile, 'data_filter') else tar.extractall(path=ext)
        tc = ext / 'netx-toolchain'
        bin_dir = tc / 'bin'
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(root), 'NETX_PYTHON': sys.executable}
        work = root / 'work'
        work.mkdir()

        yosys = str(bin_dir / 'yosys')
        versions['yosys'] = _run_verify([yosys, '-V'], env=env).stdout.strip().splitlines()[0]
        (work / 'a.v').write_text('module top(input [3:0] a, input [3:0] b, output [4:0] y); assign y = a + b; endmodule\n')
        (work / 'b.v').write_text('module top(input [3:0] a, input [3:0] b, output [4:0] y); assign y = b + a; endmodule\n')
        for s in ('a', 'b'):
            _run_verify(
                [yosys, '-Q', '-p', f'read_verilog -sv {s}.v; hierarchy -check -top top; proc; flatten; techmap; abc -g AND,OR,XOR; aigmap; write_aiger -symbols {s}.aig'],
                cwd=work, env=env,
            )

        abc = str(bin_dir / 'yosys-abc')
        r_abc = _run_verify([abc, '-c', 'cec a.aig b.aig'], cwd=work, env=env)
        assert 'Networks are equivalent' in r_abc.stdout, r_abc.stdout
        versions['yosys-abc'] = 'yosys-abc'

        bw = str(bin_dir / 'bitwuzla')
        versions['bitwuzla'] = _run_verify([bw, '--version'], env=env).stdout.strip().splitlines()[0]

        btormc = str(bin_dir / 'btormc')
        versions['btormc'] = _run_verify([btormc, '--version'], env=env).stdout.strip().splitlines()[0]
        # q starts at zero and toggles, so the first witness must be at step 1.
        (work / 'toggle.btor2').write_text(
            '1 sort bitvec 1\n2 zero 1\n3 state 1 q\n4 init 1 3 2\n'
            '5 not 1 3\n6 next 1 3 5\n7 bad 3\n', encoding='ascii',
        )
        witness = _run_verify([btormc, '--kmax', '1', 'toggle.btor2'], cwd=work, env=env)
        if witness.stdout.splitlines()[:4] != ['sat', 'b0', '@0', '@1']:
            raise RuntimeError(f'Unexpected btormc witness: {witness.stdout!r}')

        # Verify Icarus Verilog (`iverilog` + `vvp` + `null.tgt`) in isolated PATH=/usr/bin:/bin
        iverilog = str(bin_dir / 'iverilog')
        vvp = str(bin_dir / 'vvp')
        versions['iverilog'] = _run_verify([iverilog, '-V'], env=env).stdout.strip().splitlines()[0]
        (work / 'cnt.v').write_text(
            'module cnt(input clk, input rst, output reg [1:0] q);\n'
            '  always @(posedge clk or posedge rst) if (rst) q <= 2\'d0; else q <= q + 2\'d1;\n'
            'endmodule\n',
            encoding='utf-8',
        )
        (work / 'tb.v').write_text(
            '`timescale 1ns/1ps\n'
            'module tb;\n'
            '  reg clk = 0, rst = 1; wire [1:0] q;\n'
            '  cnt dut(.clk(clk), .rst(rst), .q(q));\n'
            '  initial begin\n'
            '    #1; clk=1; #1; clk=0; rst=0;\n'
            '    repeat (3) begin #1; clk=1; #1; clk=0; end\n'
            '    $display("OK_CNT=%0d", q); $finish;\n'
            '  end\n'
            'endmodule\n',
            encoding='utf-8',
        )
        _run_verify([iverilog, '-g2012', '-t', 'null', 'cnt.v'], cwd=work, env=env)
        _run_verify([iverilog, '-g2012', '-o', 'cnt.vvp', 'cnt.v', 'tb.v'], cwd=work, env=env)
        r_vvp = _run_verify([vvp, 'cnt.vvp'], cwd=work, env=env)
        assert 'OK_CNT=3' in r_vvp.stdout, r_vvp.stdout
        versions['vvp'] = 'vvp'

        # Verify SymbiYosys (`sby` + `yosys-smtbmc` + `bitwuzla`) in isolated PATH=/usr/bin:/bin
        sby = str(bin_dir / 'sby')
        versions['sby'] = _run_verify([sby, '--version'], env=env).stdout.strip().splitlines()[0]
        (work / 'miter.sv').write_text(
            'module miter(input clk, input rst);\n'
            '  reg [1:0] q1 = 2\'d0, q2 = 2\'d0;\n'
            '  always @(posedge clk) begin\n'
            '    if (rst) begin q1 <= 2\'d0; q2 <= 2\'d0; end\n'
            '    else begin q1 <= q1 + 2\'d1; q2 <= {q2[1] ^ q2[0], ~q2[0]}; end\n'
            '  end\n'
            '  always @(posedge clk) assert(q1 == q2);\n'
            'endmodule\n',
            encoding='utf-8',
        )
        (work / 'chk.sby').write_text(
            '[options]\nmode prove\ndepth 4\n\n[engines]\nsmtbmc bitwuzla\n\n'
            '[script]\nread_verilog -formal miter.sv\nprep -top miter\n\n[files]\nmiter.sv\n',
            encoding='utf-8',
        )
        r_sby = _run_verify([sby, '-f', 'chk.sby'], cwd=work, env=env)
        assert 'DONE (PASS' in (r_sby.stdout + r_sby.stderr), r_sby.stdout + r_sby.stderr
        versions['yosys-smtbmc'] = 'yosys-smtbmc'

        if include_arisca:
            arisca = str(bin_dir / 'arisca')
            mul1 = work / 'mul1.aag'
            mul1.write_text('aag 3 2 0 1 1\n2\n4\n6\n6 2 4\n', encoding='utf-8')
            r_ar = _run_verify(
                [arisca, str(mul1), '--portfolio', '--portfolio-config', str(tc / 'arisca' / 'portfolio.toml'), '--spec', '[1]*[1]'],
                cwd=work, env=env,
            )
            assert 'Verification success' in (r_ar.stdout + r_ar.stderr)
            versions['arisca'] = f'arisca {ARISCA_REV[:10]}'
    print(f'[bundle] Verification PASSED: {json.dumps(versions)}', flush=True)
    return versions


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out-dir', required=True)
    ap.add_argument('--platform', default=None)
    ap.add_argument('--oss-cad-tarball', default=None)
    ap.add_argument('--oss-cad-dir', default=None, help='Use an already-extracted local oss-cad-suite directory')
    ap.add_argument('--skip-arisca', action='store_true')
    args = ap.parse_args(argv)

    plat = args.platform or detect_platform()
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='netx-tc-build-') as tmp:
        work = Path(tmp)
        bundle_root = work / 'netx-toolchain'
        bin_dir = bundle_root / 'bin'
        lic_dir = bundle_root / 'licenses'
        bin_dir.mkdir(parents=True)
        lic_dir.mkdir(parents=True)

        osscad_raw: Path | None = None
        if args.oss_cad_dir:
            osscad_src = Path(args.oss_cad_dir).expanduser().resolve()
            if not osscad_src.is_dir():
                raise RuntimeError(f'--oss-cad-dir not found: {osscad_src}')
            osscad_tag, osscad_asset = 'local', osscad_src.name
        else:
            if args.oss_cad_tarball:
                osscad_tgz = Path(args.oss_cad_tarball).expanduser().resolve()
                osscad_tag, osscad_asset = 'local', osscad_tgz.name
            else:
                osscad_tag, osscad_asset, osscad_url = _fetch_oss_cad_release(plat)
                osscad_tgz = work / osscad_asset
                _download(osscad_url, osscad_tgz)

            osscad_raw = work / 'raw-osscad'
            osscad_raw.mkdir()
            with tarfile.open(osscad_tgz, 'r:gz') as tar:
                _extract_oss_cad(tar, osscad_raw)
            osscad_src = osscad_raw / 'oss-cad-suite'

        trim_oss_cad_suite(osscad_src, bundle_root / 'oss-cad-suite', plat)
        lic_keywords = ('yosys', 'abc', 'bitwuzla', 'boolector', 'btor', 'lingeling', 'iverilog', 'icarus', 'sby', 'symbiyosys', 'click')
        for sdir in (
            osscad_src / 'license',
            osscad_src / 'share' / 'licenses',
            bundle_root / 'oss-cad-suite' / 'share' / 'licenses',
        ):
            if sdir.is_dir():
                for entry in sorted(sdir.rglob('*')):
                    if entry.is_file() and any(k in entry.name.lower() or k in entry.parent.name.lower() for k in lic_keywords):
                        shutil.copy2(entry, lic_dir / entry.name)
        if osscad_raw is not None:
            shutil.rmtree(osscad_raw, ignore_errors=True)

        bundled_tools: list[str] = []
        for tool in OSS_CAD_TOOLS:
            if (bundle_root / 'oss-cad-suite' / 'bin' / tool).exists():
                write_wrapper(bin_dir / tool, f'../oss-cad-suite/bin/{tool}', f'netx-toolchain: {osscad_asset} ({plat})')
                bundled_tools.append(tool)

        arisca_info = None
        if not args.skip_arisca:
            arisca_info = build_arisca(work, bundle_root / 'arisca')
            write_wrapper(bin_dir / 'arisca', '../arisca/arisca', f'netx-toolchain: arisca {ARISCA_REV[:10]} ({plat})')
            if (bundle_root / 'arisca' / 'LICENSE').is_file():
                shutil.copy2(bundle_root / 'arisca' / 'LICENSE', lic_dir / 'LICENSE-ARISCA-GPL-3.0')
            (lic_dir / 'ARISCA-SOURCE.txt').write_text(
                f'Arisca corresponding source (GPL-3.0): {ARISCA_REPO} @ {ARISCA_REV}\n'
                f'Build: git clone --recursive {ARISCA_REPO} && git checkout {ARISCA_REV} && git submodule update --init --recursive && cargo build --release\n',
                encoding='utf-8',
            )

        manifest = {
            'schema': 'netx.toolchain.v1',
            'managed_by': 'netx',
            'platform': plat,
            'built_at': datetime.now(timezone.utc).isoformat(),
            'oss_cad_suite_tag': osscad_tag,
            'oss_cad_suite_asset': osscad_asset,
            'arisca_rev': ARISCA_REV if arisca_info else None,
            'tools': sorted(bundled_tools + (['arisca'] if arisca_info else [])),
        }
        (bundle_root / 'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')

        archive_name = f'netx-toolchain-{plat}.tar.gz'
        archive_path = out_dir / archive_name
        with tarfile.open(archive_path, 'w:gz', compresslevel=6) as tar:
            tar.add(bundle_root, arcname='netx-toolchain')
        manifest['tool_versions'] = verify_bundle(archive_path, include_arisca=bool(arisca_info))
        (bundle_root / 'manifest.json').write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        with tarfile.open(archive_path, 'w:gz', compresslevel=6) as tar:
            tar.add(bundle_root, arcname='netx-toolchain')

        h = hashlib.sha256()
        with archive_path.open('rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                h.update(chunk)
        digest = h.hexdigest()
        (out_dir / f'{archive_name}.sha256').write_text(f'{digest}  {archive_name}\n', encoding='utf-8')
        print(f'[bundle] Built {archive_path} ({archive_path.stat().st_size / (1024 * 1024):.1f} MiB, sha256={digest})', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
