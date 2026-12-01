"""Generic, case-isolated MCP tools for the Agent-without-NetX baseline.

This server imports no NetX code. The model receives plain file/program tools
with an OS-specific isolation policy and no network access.
"""
from __future__ import annotations
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import stat
import subprocess
import sys
import time


def sandbox_profile(root: Path, executable_paths=()):
    root=root.resolve()
    reads=['/System','/usr','/bin','/sbin','/Library/Apple','/opt/homebrew','/dev']
    filters=['(literal "/")','(literal "/opt")']
    filters += ['(subpath '+json.dumps(p)+')' for p in reads]
    filters += ['(subpath '+json.dumps(str(root))+')']
    filters += ['(literal '+json.dumps(str(Path(p).resolve()))+')' for p in executable_paths]
    return '\n'.join(['(version 1)','(deny default)','(allow process-exec)','(allow process-fork)',
        '(allow signal (target self))','(allow sysctl-read)',
        '(allow file-read-metadata)','(allow file-read* '+' '.join(filters)+')',
        '(allow file-write* (subpath '+json.dumps(str(root/'work'))+') (subpath '+json.dumps(str(root/'tmp'))+') (literal "/dev/null"))',
        '(allow file-ioctl)'])+'\n'


def linux_sandbox(root: Path, programs, bwrap=None):
    """Build a Bubblewrap command with a private root and fixed tool mounts.

    ``NETX_LAB_BWRAP`` may name a user-installed Bubblewrap (0.8 or newer, for
    ``--disable-userns``). The isolation probes still run through it and fail
    closed. A Yosys outside the distribution runtime gets its own read-only
    share directory and its ABC at the sibling name Yosys's ``abc`` pass uses.
    """
    bwrap = Path(bwrap or os.environ.get('NETX_LAB_BWRAP') or '/usr/bin/bwrap')
    if not bwrap.is_absolute():
        raise ValueError('Bubblewrap path must be absolute')
    command = [
        str(bwrap), '--unshare-user', '--disable-userns', '--unshare-pid',
        '--unshare-ipc', '--unshare-net', '--unshare-uts', '--die-with-parent',
        '--new-session', '--cap-drop', 'ALL',
    ]
    runtime = (
        '/usr/bin', '/usr/lib', '/usr/lib64', '/usr/libexec',
        '/usr/share/yosys', '/usr/share/locale', '/usr/share/zoneinfo',
    )
    for directory in runtime:
        command.extend(['--ro-bind-try', directory, directory])
    for directory in ('/bin', '/lib', '/lib64'):
        path = Path(directory)
        if path.is_symlink():
            command.extend(['--symlink', str(path.resolve()), directory])
        else:
            command.extend(['--ro-bind-try', directory, directory])
    command.extend(['--ro-bind-try', '/etc/ld.so.cache', '/etc/ld.so.cache'])
    sandbox_programs = {}
    bound_prefixes = set()

    def _suite_target(binary: Path):
        target = binary
        try:
            if target.is_file() and target.stat().st_size <= 512:
                head = target.read_bytes()
                if head.startswith(b'#!'):
                    for line in head.decode('utf-8', 'ignore').splitlines()[1:]:
                        s = line.strip()
                        if s.startswith('exec '):
                            parts = s[5:].split()
                            if parts:
                                cand = Path(parts[0].strip('"\''))
                                if cand.is_absolute() and cand.is_file():
                                    target = cand.resolve()
                                    break
        except OSError:
            pass
        if target.parent.name == 'bin':
            prefix = target.parent.parent
            if ((prefix / 'libexec' / target.name).is_file()
                    and (prefix / 'lib' / 'ld-linux-x86-64.so.2').is_file()
                    and not prefix.is_relative_to(root)
                    and not root.is_relative_to(prefix)
                    and str(prefix) not in ('/', '/usr', '/etc', '/home', '/var', '/tmp')):
                return prefix, target
        return None, binary

    for name, path in sorted(programs.items()):
        if name not in ('python','yosys','abc','arisca'):
            raise ValueError(f'unsupported Linux lab program: {name}')
        binary = Path(path).resolve()
        if binary.is_relative_to(root):
            raise ValueError('Linux lab executables must be outside the case')
        suite_prefix, suite_target = _suite_target(binary) if name in ('yosys', 'abc') else (None, binary)
        if suite_prefix is not None:
            if str(suite_prefix) not in bound_prefixes:
                command.extend(['--ro-bind', str(suite_prefix), str(suite_prefix)])
                bound_prefixes.add(str(suite_prefix))
            command.extend(['--symlink', str(suite_target), '/tools/' + name])
            if name == 'abc':
                command.extend(['--symlink', str(suite_target), '/tools/yosys-abc'])
            sandbox_programs[name] = str(suite_target)
        elif any(binary.is_relative_to(directory) for directory in runtime):
            sandbox_programs[name] = str(binary)
        else:
            sandbox_programs[name] = '/tools/'+name
            command.extend(['--ro-bind', str(binary), sandbox_programs[name]])
    if sandbox_programs.get('yosys') == '/tools/yosys':
        share = Path(programs['yosys']).resolve().parent.parent/'share'/'yosys'
        if share.is_dir() and not share.is_relative_to(root):
            command.extend(['--ro-bind', str(share), str(share)])
        if sandbox_programs.get('abc') == '/tools/abc':
            command.extend(['--ro-bind', str(Path(programs['abc']).resolve()), '/tools/yosys-abc'])
    command.extend([
        '--proc', '/proc', '--dev', '/dev',
        '--ro-bind', str(root), '/case',
        '--bind', str(root/'work'), '/case/work',
        '--bind', str(root/'tmp'), '/case/tmp',
        '--symlink', '/case/tmp', '/tmp',
        '--remount-ro', '/', '--chdir', '/case/work', '--',
    ])
    return command, sandbox_programs


def confined(root:Path,path:str,write=False):
    candidate=(root/path).resolve()
    if not candidate.is_relative_to(root.resolve()):raise ValueError('path is outside the anonymous case')
    if write and not candidate.is_relative_to((root/'work').resolve()):raise ValueError('writes are limited to work/')
    return candidate


def safe_open(root:Path,path:str,write=False):
    """Open beneath a fixed directory FD, rejecting symlinks at every level."""
    value=Path(path)
    if value.is_absolute() or '..' in value.parts:raise ValueError('use a case-relative path without ..')
    parts=[part for part in value.parts if part!='.']
    if not parts:raise ValueError('expected a file path')
    if write and parts[0]!='work':raise ValueError('writes are limited to work/')
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if write:
                try:os.mkdir(part,dir_fd=fd)
                except FileExistsError:pass
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=child
        flags=(os.O_WRONLY|os.O_CREAT|os.O_TRUNC if write else os.O_RDONLY)|os.O_NOFOLLOW
        result=os.open(parts[-1],flags|os.O_NONBLOCK,0o600,dir_fd=fd)
        if not stat.S_ISREG(os.fstat(result).st_mode):
            os.close(result);raise ValueError('only regular files are supported')
        return result
    finally:os.close(fd)


class Lab:
    def __init__(self,root,deadline,programs,log_path,artifact=None,started=None):
        self.root=Path(root).resolve();self.deadline=deadline;self.programs=programs;self.log_path=Path(log_path)
        self.backend=sys.platform
        if self.backend=='darwin':
            self.profile=sandbox_profile(self.root,programs.values())
            self.launcher=['/usr/bin/sandbox-exec','-p',self.profile]
            self.case_root=self.root
            self.path='/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin'
        elif self.backend=='linux':
            self.launcher,self.programs=linux_sandbox(self.root,programs)
            self.profile=json.dumps(self.launcher)
            self.case_root=Path('/case')
            self.path='/usr/bin:/bin:/tools'
        else:
            raise ValueError(f'unsupported lab sandbox platform: {self.backend}')
        if artifact not in (None,'candidate.v','patch.v'):raise ValueError('unknown artifact name')
        self.artifact=artifact;self.started=started;self.last_snapshot=None
    def remaining(self):
        left=self.deadline-time.time()
        if left<=0:raise ValueError('case wall-clock deadline reached')
        return left
    def record(self,operation,arguments,result,seconds):
        row={'operation':operation,'arguments':arguments,'seconds':seconds,'timestamp':time.time(),
             'result_sha256':hashlib.sha256(json.dumps(result,sort_keys=True).encode()).hexdigest(),
             'child_user_cpu_seconds':result.get('child_user_cpu_seconds',0) if isinstance(result,dict) else 0,
             'child_system_cpu_seconds':result.get('child_system_cpu_seconds',0) if isinstance(result,dict) else 0,
             'resource_observation':result.get('resource_observation') if isinstance(result,dict) else None}
        with self.log_path.open('a') as f:f.write(json.dumps(row)+'\n')
        self.observe_artifact()
    def observe_artifact(self):
        # No proof/score feedback is exposed to the Agent. Observe only after a
        # tool returns. The start precedes reading; only capture completion
        # bounds when the saved bytes became available to the evaluator.
        if self.artifact is None or self.started is None:return
        observed=time.monotonic();directory=self.log_path.parent/'artifact-snapshots'
        try:
            with os.fdopen(safe_open(self.root,'work/'+self.artifact),'rb') as stream:data=stream.read()
        except FileNotFoundError:return
        except (OSError,ValueError) as exc:
            row={'observed_elapsed_seconds':observed-self.started,'status':'rejected-nonregular-or-unreadable','reason':str(exc)[:500]}
        else:
            sha=hashlib.sha256(data).hexdigest()
            if sha==self.last_snapshot:return
            directory.mkdir(exist_ok=True)
            name=sha+'.v';target=directory/name
            if not target.exists():target.write_bytes(data)
            self.last_snapshot=sha
            row={'observed_elapsed_seconds':observed-self.started,'status':'snapshot','sha256':sha,'bytes':len(data),'snapshot':name,
                 'timing_scope':'post-tool snapshot; completion bounds availability of captured bytes, not exact file creation time'}
        row.update(schema='agent-only-artifact-observation.v2',
                   capture_started_elapsed_seconds=observed-self.started,
                   capture_completed_elapsed_seconds=time.monotonic()-self.started,
                   observed_elapsed_seconds_semantics='legacy capture-start timestamp, not a completion upper bound')
        with (self.log_path.parent/'artifact-observations.jsonl').open('a') as f:f.write(json.dumps(row)+'\n')

    def list_files(self,path='.'):
        started=time.monotonic();self.remaining();value=Path(path)
        if value.is_absolute() or '..' in value.parts:raise ValueError('use a case-relative directory')
        fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            for part in value.parts:
                if part=='.':continue
                child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd);os.close(fd);fd=child
            with os.scandir(fd) as entries:
                result=[{'name':str(value/entry.name),'directory':entry.is_dir(follow_symlinks=False),
                         'symlink':entry.is_symlink(),'bytes':entry.stat(follow_symlinks=False).st_size if entry.is_file(follow_symlinks=False) else None}
                        for entry in sorted(entries,key=lambda e:e.name)]
        finally:os.close(fd)
        self.record('list_files',{'path':path},result,time.monotonic()-started);return result
    def read_file(self,path,offset=0,limit=20000):
        started=time.monotonic();self.remaining()
        if offset<0 or not 1<=limit<=64000:raise ValueError('invalid page')
        with os.fdopen(safe_open(self.root,path),'r') as stream:text=stream.read()
        result={'text':text[offset:offset+limit],'characters':len(text),'offset':offset,'next_offset':offset+limit if offset+limit<len(text) else None}
        self.record('read_file',{'path':path,'offset':offset,'limit':limit},result,time.monotonic()-started);return result
    def write_file(self,path,text):
        started=time.monotonic();self.remaining()
        if len(text.encode())>2_000_000:raise ValueError('one write is limited to 2 MB')
        with os.fdopen(safe_open(self.root,path,True),'w') as stream:stream.write(text)
        result={'path':str(Path(path)),'bytes':len(text.encode()),'sha256':hashlib.sha256(text.encode()).hexdigest()}
        self.record('write_file',{'path':path,'text_sha256':result['sha256']},result,time.monotonic()-started);return result
    def run_program(self,program,arguments,timeout=30.):
        started=time.monotonic();left=self.remaining()
        if program not in self.programs:raise ValueError('program must be python, yosys, abc or arisca')
        if not all(isinstance(v,str) for v in arguments):raise ValueError('arguments must be strings')
        limit=min(float(timeout),left,1800.)
        if limit<=0:raise ValueError('positive timeout required')
        command=[self.programs[program]]+(['-I','-S'] if program=='python' else [])+arguments
        env={'PATH':self.path,'HOME':str(self.case_root/'work'),
             'TMPDIR':str(self.case_root/'tmp'),'PYTHONNOUSERSITE':'1','LANG':'en_US.UTF-8','RUST_LOG':'info'}
        def limits():
            os.setsid();resource.setrlimit(resource.RLIMIT_CORE,(0,0));resource.setrlimit(resource.RLIMIT_FSIZE,(64*1024*1024,64*1024*1024))
            resource.setrlimit(resource.RLIMIT_CPU,(math.ceil(limit)+1,math.ceil(limit)+2))
        usage0=resource.getrusage(resource.RUSAGE_CHILDREN);timed_out=False
        process=subprocess.Popen([*self.launcher,*command],cwd=self.root/'work',env=env,
            stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,preexec_fn=limits)
        try:stdout,stderr=process.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            timed_out=True
            try:os.killpg(process.pid,9)
            except ProcessLookupError:pass
            stdout,stderr=process.communicate()
        # Reap ordinary background descendants even after their root exits.
        try:os.killpg(process.pid,9)
        except ProcessLookupError:pass
        usage1=resource.getrusage(resource.RUSAGE_CHILDREN)
        result={'exit_code':process.returncode,'timed_out':timed_out,'stdout':stdout[-48000:],'stderr':stderr[-16000:],
                'output_truncated':len(stdout)>48000 or len(stderr)>16000,'seconds':time.monotonic()-started,
                'child_user_cpu_seconds':usage1.ru_utime-usage0.ru_utime,'child_system_cpu_seconds':usage1.ru_stime-usage0.ru_stime,
                'resource_observation':{'direct_arisca_portfolio_argument':program=='arisca' and any(a.startswith('--portfolio') for a in arguments),
                    'possible_indirect_portfolio_text':program=='python' and any('--portfolio' in a for a in arguments),
                    'worker_count_enforced':False,
                    'limitation':'Agent Python/system code may launch EDA indirectly; portfolio text/argv audit does not certify single-worker execution'}}
        self.record('run_program',{'program':program,'arguments':arguments,'timeout':limit},result,result['seconds']);return result


def main():
    from mcp.server.fastmcp import FastMCP
    root=Path(os.environ['AGENT_ONLY_ROOT']);programs=json.loads(os.environ['AGENT_ONLY_PROGRAMS'])
    lab=Lab(root,float(os.environ['AGENT_ONLY_DEADLINE']),programs,os.environ['AGENT_ONLY_LOG'],
            artifact=os.environ.get('AGENT_ONLY_ARTIFACT') or None,
            started=float(os.environ['AGENT_ONLY_STARTED_MONOTONIC']) if os.environ.get('AGENT_ONLY_STARTED_MONOTONIC') else None)
    server=FastMCP('generic-circuit-lab',instructions='Plain files and standard programs in one anonymous case. This generic lab exposes no NetX APIs or benchmark answers.')
    @server.tool()
    def list_files(path:str='.') -> list:
        """List files inside the anonymous case. Paths are relative to its root."""
        return lab.list_files(path)
    @server.tool()
    def read_file(path:str,offset:int=0,limit:int=20000) -> dict:
        """Read a UTF-8 file inside the anonymous case, with pagination."""
        return lab.read_file(path,offset,limit)
    @server.tool()
    def write_file(path:str,text:str) -> dict:
        """Write a UTF-8 file under work/; inputs are read-only."""
        return lab.write_file(path,text)
    @server.tool()
    def run_program(program:str,arguments:list[str],timeout:float=30.) -> dict:
        """Run python, yosys, abc or arisca in work/. Python is isolated (-I -S).

        The OS sandbox denies network and all user files outside this case;
        standard system runtimes and Arisca's executable are readable. Commands
        may create their own scripts. Standard executables can also be launched
        by Python within the same sandbox. This is generic execution, not an
        existing netlist recovery/patching/verification API.
        """
        return lab.run_program(program,arguments,timeout)
    server.run()


if __name__=='__main__':main()
