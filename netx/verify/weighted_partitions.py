"""Prove grouped packing of non-contiguous terms in a fixed-width accumulator."""
from dataclasses import dataclass
from heapq import nsmallest
from itertools import combinations
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from pyslang import ast

from .rtl_text import closed_word_module, lower_text
from .weighted_packing import (
    Layout,
    Term,
    UnsupportedPacking,
    _bind,
    _check_multiply,
    _compile,
    _density_orders,
    _remaining,
    _shape,
    _span,
    _term,
    _type,
    _unsigned_operand,
    _unsigned_port_bits,
    _unwrap,
)

AUTOMATIC_TARGET_LIMIT = 4


@dataclass(frozen=True)
class Lane:
    index: int
    operands: tuple[Term, ...]
    coefficient: int
    maximum: int

    @property
    def width(self):
        return self.maximum.bit_length()


def _spine(initializer):
    """Expose only add/sub nodes with the accumulator's exact modular width."""
    word_type = _type(initializer)
    node = initializer
    chain = []
    while (isinstance(node, ast.BinaryExpression)
           and node.op in (ast.BinaryOperator.Add, ast.BinaryOperator.Subtract)
           and all(_type(x) == word_type for x in (node, node.left, node.right))):
        chain.append((node.op == ast.BinaryOperator.Subtract, node.right))
        node = node.left
    chain.append((False, node))
    return list(reversed(chain))


def _lane(index, expr, inputs, word_type):
    simple = _term(expr, inputs, word_type)
    if simple is not None:
        return Lane(index, (simple,), simple.coefficient, (1 << simple.width) - 1)
    if (not isinstance(expr, ast.BinaryExpression) or expr.op != ast.BinaryOperator.Multiply
            or _type(expr) != word_type):
        return None
    # A sum of two zero-extended inputs is also an unsigned lane. The
    # accumulator-width addition has the same value whenever its bound fits.
    for literal_expr, add in ((expr.left, expr.right), (expr.right, expr.left)):
        literal, _ = _unwrap(literal_expr)
        if not (isinstance(literal, ast.IntegerLiteral) and not literal_expr.constant.hasUnknown()
                and isinstance(add, ast.BinaryExpression) and add.op == ast.BinaryOperator.Add
                and _type(add) == word_type):
            continue
        coefficient = int(literal_expr.constant.value)
        parts = [_unsigned_operand(part, inputs) for part in (add.left, add.right)]
        if coefficient > 0 and all(parts):
            maximum = sum((1 << part[2]) - 1 for part in parts)
            if maximum.bit_length() <= word_type[0]:
                operands = tuple(Term(*part, coefficient) for part in parts)
                return Lane(index, operands, coefficient, maximum)
    return None


def _lanes(instance, initializer, chain):
    inputs = {port.internalSymbol.lexicalPath for port in instance.body.portList
              if port.direction == ast.ArgumentDirection.In and port.internalSymbol is not None
              and port.name == port.internalSymbol.name}
    word_type = _type(initializer)
    return [lane for i, (minus, expr) in enumerate(chain)
            if not minus and (lane := _lane(i, expr, inputs, word_type)) is not None]


def _targets(reference, deadline):
    _compilation, root = _compile(reference)
    modules = {}
    counts = {}

    def visit(symbol):
        if isinstance(symbol, ast.InstanceSymbol):
            _remaining(deadline)
            if not symbol.body.parameters:
                module = symbol.definition.name
                modules.setdefault(module, symbol)
                counts[module] = counts.get(module, 0) + 1

    root.visit(visit)
    candidates = []
    for module, instance in modules.items():
        if not re.fullmatch(r'[A-Za-z_][\w$]*', module):
            continue
        for wire in instance.body:
            _remaining(deadline)
            if (not isinstance(wire, ast.NetSymbol) or wire.netType.name != 'wire'
                    or not re.fullmatch(r'[A-Za-z_][\w$]*', wire.name)
                    or not isinstance(wire.initializer, ast.BinaryExpression)
                    or not 2 <= wire.type.bitWidth <= 128 or _type(wire) != _type(wire.initializer)):
                continue
            lanes = _lanes(instance, wire.initializer, _spine(wire.initializer))
            size = len(lanes)
            if 4 <= size <= 16:
                candidates.append((-(size - 3) * counts[module], module, wire.name, size))
    return nsmallest(AUTOMATIC_TARGET_LIMIT, candidates)


def _partial_products(order):
    width = cost = 0
    for lane in order:
        width += lane.width
        cost += width * lane.coefficient.bit_count()
    return cost


def _rank(groups):
    return sum(map(_partial_products, groups)), tuple(tuple(lane.index for lane in g) for g in groups)


def _partitions(lanes, sizes, trials, deadline):
    def ordered(group):
        return next(_density_orders(group, 1))

    if len(sizes) == 1:
        return [(order,) for order in _density_orders(lanes, trials)]
    if len(sizes) == 2:
        def candidates():
            for i, left in enumerate(combinations(lanes, sizes[0])):
                if i % 256 == 0:
                    _remaining(deadline)
                right = [lane for lane in lanes if lane not in left]
                yield ordered(left), ordered(right)

        return nsmallest(trials, candidates(), key=_rank)

    candidates = set()
    for sequence in (lanes, list(reversed(lanes)), ordered(lanes)):
        groups = [[] for _ in sizes]
        for lane in sequence:
            available = [i for i, (group, size) in enumerate(zip(groups, sizes, strict=True)) if len(group) < size]
            index = min(available, key=lambda i: _partial_products(ordered(groups[i] + [lane]))
                        - _partial_products(ordered(groups[i])))
            groups[index].append(lane)
        candidates.add(tuple(map(ordered, groups)))
    return nsmallest(trials, candidates, key=_rank)


def _group_layout(order):
    # In digit n-1-k, input i pairs with coefficient i+k. Upper digits
    # are truncated. Bound every retained and lower digit individually.
    bound = max(sum(lane.maximum * term.coefficient for lane, term in zip(order, order[shift:]))
                for shift in range(len(order)))
    radix = bound.bit_length()
    constant = sum(lane.coefficient << (radix * i) for i, lane in enumerate(reversed(order)))
    return Layout(order, radix, bound, constant)


def _render(reference, symbol, chain, layouts, prefix):
    raw = reference.encode()
    node = symbol.initializer
    declaration = symbol.syntax.parent.sourceRange.start.offset
    start, end = _span(node)
    if not 0 <= declaration <= start < end <= len(raw):
        raise UnsupportedPacking('the grouped accumulator has no rewritable source span')
    word_width, signed = _type(node)
    sign = ' signed' if signed else ''
    insertion = {}
    removed = set()
    wires = []
    for i, layout in enumerate(layouts):
        group = f'{prefix}g{i}_'
        radix, width = layout.radix, layout.width
        names = []
        for j, lane in enumerate(layout.terms):
            name = f'{group}lane{j}'
            expression = ' + '.join(term.port for term in lane.operands)
            wires.append(f'wire [{radix - 1}:0] {name} = {expression};')
            names.append(name)
        packed = ', '.join(reversed(names))
        wires.extend([
            f'wire [{width - 1}:0] {group}a = {{{packed}}};',
            f"wire [{width - 1}:0] {group}p = {group}a * {width}'h{layout.constant:x};",
            f'wire{sign} [{word_width - 1}:0] {group}sum = {group}p[{width - 1}:{width - radix}];',
        ])
        indices = {lane.index for lane in layout.terms}
        if indices & removed:
            raise UnsupportedPacking('a term appears in more than one group')
        removed.update(indices)
        insertion[min(indices)] = group + 'sum'

    entries = []
    for i, (minus, expression) in enumerate(chain):
        if i in insertion:
            entries.append((False, insertion[i]))
        elif i not in removed:
            entries.append((minus, expression))
    if entries[0][0]:
        raise UnsupportedPacking('the grouped expression lost its initial positive operand')

    def spelling(expr):
        if isinstance(expr, str):
            return expr.encode()
        low, high = _span(expr)
        if not start <= low < high <= end:
            raise UnsupportedPacking('a retained operand lies outside the accumulator')
        return raw[low:high]

    joined = spelling(entries[0][1])
    for minus, expression in entries[1:]:
        joined = b'(' + joined + (b' - (' if minus else b' + (') + spelling(expression) + b'))'
    declarations = ('\n  ' + '\n  '.join(wires) + '\n  ').encode()
    return (raw[:declaration] + declarations + raw[declaration:start] + joined + raw[end:]).decode(), entries


def _check_spine(text, module, signal, entries, word_type):
    _compilation, _, symbol = _bind(text, module, signal)
    actual = _spine(symbol.initializer)
    if len(actual) != len(entries) or _type(symbol.initializer) != word_type:
        raise UnsupportedPacking('grouped arithmetic changed its width or retained operand count')
    for (minus, before), (after_minus, after) in zip(entries, actual, strict=True):
        if minus != after_minus:
            raise UnsupportedPacking('a retained operand changed arithmetic sign')
        if isinstance(before, str):
            if (not isinstance(after, ast.NamedValueExpression) or after.symbol.name != before
                    or _type(after) != word_type):
                raise UnsupportedPacking('the grouped chain does not read the certified packed sum')
        elif _shape(before) != _shape(after):
            raise UnsupportedPacking('a retained operand changed its elaborated meaning')


def _check_lane(after, name, ports, radix):
    bits = after['netnames'][name]['bits']
    if len(bits) != radix:
        raise UnsupportedPacking('packed lane has a different width')
    padded = [port + ['0'] * (radix - len(port)) for port in ports]
    if len(padded) == 1:
        if bits != padded[0]:
            raise UnsupportedPacking('packed lane does not read the certified unsigned input')
        return bits
    matches = [cell for cell in after['cells'].values() if cell['connections'].get('Y') == bits]
    if len(matches) != 1:
        raise UnsupportedPacking('expected exactly one lane pre-addition')
    cell = matches[0]
    params = cell['parameters']
    conn = cell['connections']
    operands = [pins + ['0'] * (radix - len(pins)) for pins in (conn['A'], conn['B'])]
    if (cell['type'] != '$add' or any(int(params[flag], 2) for flag in ('A_SIGNED', 'B_SIGNED'))
            or int(params['Y_WIDTH'], 2) != radix or sorted(operands, key=repr) != sorted(padded, key=repr)):
        raise UnsupportedPacking('packed lane pre-adder differs from the certified inputs')
    return bits


def pack_grouped(reference, module, signal, *, group_sizes, order_trials, deadline):
    if (type(group_sizes) is not list or not 1 <= len(group_sizes) <= 3
            or any(type(size) is not int or not 4 <= size <= 16 for size in group_sizes)
            or sum(group_sizes) > 16):
        raise UnsupportedPacking('group_sizes requires one to three groups of 4 to 16 terms, totaling at most 16')
    _compilation, instance, symbol = _bind(reference, module, signal)
    word_type = _type(symbol.initializer)
    chain = _spine(symbol.initializer)
    lanes = _lanes(instance, symbol.initializer, chain)
    if len(lanes) != sum(group_sizes):
        raise UnsupportedPacking(f'group_sizes must cover all {len(lanes)} eligible positive terms')

    prefix = 'netx_grouped_'
    while re.search(r'(?<![\w$])' + prefix, reference):
        prefix += 'x'
    best = None
    measured = 0
    partitions = _partitions(lanes, group_sizes, order_trials, deadline)
    with TemporaryDirectory(prefix='netx-grouped-packing-') as directory:
        for groups in partitions:
            _remaining(deadline)
            layouts = [_group_layout(group) for group in groups]
            if any(layout.radix > word_type[0] for layout in layouts):
                continue
            text, entries = _render(reference, symbol, chain, layouts, prefix)
            nodes = None
            if order_trials > 1:
                path = Path(directory) / 'variant.aig'
                lower_text(text, path, _remaining(deadline))
                with path.open('rb') as stream:
                    nodes = int(stream.readline().split()[5])
                measured += 1
            if best is None or nodes < best[0]:
                best = nodes, text, entries, layouts
    if best is None:
        raise UnsupportedPacking('no tested partition has a carry-free radix within the accumulator width')
    nodes, text, entries, layouts = best
    # The spine uses one modular width throughout. Its signed interpretation
    # does not change addition or subtraction of the represented bit patterns.
    _check_spine(text, module, signal, entries, word_type)
    before = closed_word_module(reference, _remaining(deadline), top=module)
    after = closed_word_module(text, _remaining(deadline), top=module)
    for i, layout in enumerate(layouts):
        group = f'{prefix}g{i}_'
        packed = []
        for j, lane in enumerate(layout.terms):
            for operand in lane.operands:
                _unsigned_port_bits(before, operand)
            ports = [_unsigned_port_bits(after, operand) for operand in lane.operands]
            packed.extend(_check_lane(after, f'{group}lane{j}', ports, layout.radix))
        _check_multiply(after, group, layout, word_type[0], packed)
    _remaining(deadline)
    return text, {
        'module': module, 'signal': signal, 'word_width': word_type[0],
        'group_sizes': list(group_sizes), 'orders_measured': measured, 'aig_ands': nodes,
        'groups': [
            {
                'radix_bits': layout.radix, 'packed_product_width': layout.width,
                'maximum_convolution_digit': layout.bound,
                'active_partial_products': _partial_products(layout.terms),
                'ports': [[term.port for term in lane.operands] for lane in layout.terms],
                'coefficients': [lane.coefficient for lane in layout.terms],
            }
            for layout in layouts
        ],
    }


def pack_best(reference, *, deadline):
    """Try the most promising accumulators and select the cheapest proved rewrite."""
    from netx.providers.rtl_cost import source_cost

    best = None
    checked = 0
    for _, module, signal, size in _targets(reference, deadline):
        shapes = [[size]]
        if size >= 8:
            shapes.append([(size + 1) // 2, size // 2])
        for groups in shapes:
            _remaining(deadline)
            try:
                text, certificate = pack_grouped(reference, module, signal, group_sizes=groups,
                                                 order_trials=1, deadline=deadline)
                cost = source_cost(text, top='top')['cost']
            except ValueError:
                continue
            checked += 1
            if best is None or cost < best[0]:
                best = cost, text, certificate
            # The single-product plan has the lowest source-operation cost.
            break
    if best is None:
        raise UnsupportedPacking('no supported weighted accumulator in the proved artifact')
    _, text, certificate = best
    return text, dict(certificate, automatic=True, proved_layouts=checked)
