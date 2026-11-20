"""Replay one exact ordered CNF in a disposable, deadline-owned process."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from .engine import dimacs_lines


REPLAY_SOLVERS = ('Kissat404', 'Cadical300')


def _solver(name):
    if name not in REPLAY_SOLVERS:
        raise ValueError('unknown fixed-bank SAT solver')
    try:
        from pysat import solvers
    except ImportError:
        return None
    return getattr(solvers, name, None)


def available(name):
    return _solver(name) is not None


def _solve(path, name):
    solver_factory = _solver(name)
    if solver_factory is None:
        raise ValueError('requested PySAT solver is unavailable')
    digest = sha256()
    count = 0
    with path.open('rb') as stream:
        header = stream.readline()
        digest.update(header)
        kind, format_name, variables, expected = header.split()
        variables, expected = int(variables), int(expected)
        if (kind, format_name) != (b'p', b'cnf') or min(variables, expected) < 0:
            raise ValueError('invalid generated DIMACS header')

        def clauses():
            nonlocal count
            for line in stream:
                digest.update(line)
                literals = list(map(int, line.split()))
                if not literals or literals[-1] != 0 or any(
                    lit == 0 or abs(lit) > variables for lit in literals[:-1]
                ):
                    raise ValueError('invalid generated DIMACS clause')
                count += 1
                yield literals[:-1]

        with solver_factory(bootstrap_with=clauses()) as solver:
            if count != expected:
                raise ValueError('generated DIMACS clause count mismatch')
            satisfiable = solver.solve()
    return {'solver': name, 'variables': variables, 'clauses': count,
            'dimacs_sha256': digest.hexdigest(), 'satisfiable': satisfiable}


def replay(cnf, name, remaining):
    """Return a native verdict and exact input fingerprint, or an unknown verdict."""
    digest = sha256()
    with TemporaryDirectory(prefix='netx-dimacs-replay-') as directory:
        path = Path(directory) / 'query.cnf'
        with path.open('wb') as stream:
            for index, line in enumerate(dimacs_lines(cnf)):
                if index % 4096 == 0:
                    remaining()
                stream.write(line)
                digest.update(line)
        fingerprint = digest.hexdigest()
        try:
            completed = subprocess.run(
                [sys.executable, '-m', __name__, name, str(path)],
                timeout=remaining(), check=True, capture_output=True, text=True,
            )
            remaining()
        except (TimeoutError, subprocess.TimeoutExpired):
            return None, fingerprint, 'fixed-bank SAT deadline'
        result = json.loads(completed.stdout)
    verdict = result.get('satisfiable')
    if (result.get('solver') != name or result.get('dimacs_sha256') != fingerprint
            or result.get('variables') != cnf.nvars or result.get('clauses') != len(cnf.clauses)
            or (verdict is not None and type(verdict) is not bool)):
        raise ValueError('native solver replay receipt does not match the exact query')
    return verdict, fingerprint, None


if __name__ == '__main__':
    print(json.dumps(_solve(Path(sys.argv[2]), sys.argv[1])))
