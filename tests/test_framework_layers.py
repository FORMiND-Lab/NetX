"""Keep shared NetX internals independent of their CLI, MCP and Agent adapters."""

import ast
from importlib.util import resolve_name
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LAYERS = (
    {'netx', 'netx.domain'},
    {'netx.contracts'},
    {'netx.circuit', 'netx.eco', 'netx.expr', 'netx.flow', 'netx.poly',
     'netx.regress', 'netx.sat', 'netx.verify'},
    {'netx.api'},
    {'netx.providers'},
    {'netx.application'},
    {'netx.agent', 'netx.api.cli', 'netx.cli', 'netx.mcp_server', 'netx.server'},
)
# These proof backends construct a fresh, unannotated symbolic session.
EXISTING_OUTWARD_IMPORTS = {
    ('netx.verify.actual_hierarchy', 'netx.api.session'),
    ('netx.verify.component_chunks', 'netx.api.session'),
    ('netx.verify.decomposition', 'netx.api.session'),
}


def _layer(module):
    candidate = module
    while candidate != 'netx':
        for rank, families in enumerate(LAYERS):
            if candidate in families:
                return rank
        candidate = candidate.rpartition('.')[0]
    if candidate == module == 'netx':
        return 0
    raise AssertionError(f'No architecture layer declared for {module}')


def _imports(tree, package, modules):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            paths = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ''
            if node.level:
                base = resolve_name('.' * node.level + base, package)
            paths = [base, *(f'{base}.{item.name}' for item in node.names)]
        else:
            continue
        for path in paths:
            if path in modules:
                yield path


def test_framework_imports_follow_declared_layers():
    sources = {}
    for path in sorted((ROOT / 'netx').rglob('*.py')):
        parts = path.relative_to(ROOT).with_suffix('').parts
        module = '.'.join(parts[:-1] if path.name == '__init__.py' else parts)
        sources[module] = (path, '.'.join(parts[:-1]), _layer(module))
    outward = set()
    for module, (path, package, layer) in sources.items():
        for target in _imports(ast.parse(path.read_bytes(), filename=str(path)), package, sources):
            if sources[target][2] > layer:
                outward.add((module, target))
    added = outward - EXISTING_OUTWARD_IMPORTS
    removed = EXISTING_OUTWARD_IMPORTS - outward
    assert not added, f'New outward imports {sorted(added)}'
    assert not removed, f'Remove stale outward-import entries {sorted(removed)}'
