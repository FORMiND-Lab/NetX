from __future__ import annotations
import hashlib
import json
from pathlib import Path


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


_NON_PROOF_MODULES = frozenset({'cli.py', 'server/setup_agent.py'})


def implementation_id():
    root = Path(__file__).parents[1]
    return digest({
        rel: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob('*.py'))
        if '__pycache__' not in str(p)
        and (rel := p.relative_to(root).as_posix()) not in _NON_PROOF_MODULES
    })
