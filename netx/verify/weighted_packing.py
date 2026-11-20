"""Compose a bounded unsigned digit-product proof for a typed weighted sum."""

from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby, islice, permutations, product
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic

from pyslang import ast, syntax

from .rtl_text import closed_word_module, lower_text, validate_text


class UnsupportedPacking(ValueError):
    """The selected RTL could not be expressed using the supported sum proof."""


@dataclass(frozen=True)
class Term:
    port: str
    operand: str
    width: int
    coefficient: int


@dataclass(frozen=True)
class Layout:
    terms: tuple[Term, ...]
    radix: int
    bound: int
    constant: int

    @property
    def width(self):
        return self.radix * len(self.terms)


def _type(expr):
    kind = expr.type
    return kind.bitWidth, kind.isSigned


def _shape(expr, cut=None):
    """Fingerprint retained syntax-affecting semantics across elaborations."""
    kind = _type(expr)
    if cut == 0:
        return ('cut', kind)
    if isinstance(expr, ast.BinaryExpression):
        return expr.op, kind, _shape(expr.left, None if cut is None else cut - 1), _shape(expr.right)
    if cut is not None:
        raise UnsupportedPacking('replacement is outside the typed addition chain')
    if isinstance(expr, ast.UnaryExpression):
        return expr.op, kind, _shape(expr.operand)
    if isinstance(expr, ast.ConversionExpression):
        return expr.conversionKind, expr.isImplicit, kind, _shape(expr.operand)
    if isinstance(expr, ast.NamedValueExpression):
        return 'reference', kind, expr.symbol.lexicalPath
    if isinstance(expr, ast.IntegerLiteral):
        return 'integer', kind, str(expr.value)
    raise UnsupportedPacking('unsupported expression in the retained accumulator')


def _compile(text):
    validate_text(text, allow_processes=False)
    tree = syntax.SyntaxTree.fromText(text)
    compilation = ast.Compilation()
    compilation.addSyntaxTree(tree)
    root = compilation.getRoot()
    if any(diagnostic.isError() for diagnostic in compilation.getAllDiagnostics()):
        raise UnsupportedPacking('the RTL does not elaborate without errors')
    return compilation, root


def _bind(text, module, signal):
    compilation, root = _compile(text)
    instances = []

    def find(symbol):
        if isinstance(symbol, ast.InstanceSymbol) and symbol.definition.name == module:
            instances.append(symbol)

    root.visit(find)
    if not instances or any(instance.body.parameters for instance in instances):
        raise UnsupportedPacking('select an instantiated parameter-free module')
    instance = instances[0]
    symbol = instance.body.find(signal)
    if (not isinstance(symbol, ast.NetSymbol) or symbol.netType.name != 'wire'
            or symbol.initializer is None or symbol.syntax is None
            or not isinstance(symbol.syntax.parent, syntax.NetDeclarationSyntax)
            or not 2 <= symbol.type.bitWidth <= 128):
        raise UnsupportedPacking('select an initialized 2- to 128-bit wire')
    owner = symbol.syntax.parent.parent
    if owner is None or owner.sourceRange.start != instance.definition.syntax.sourceRange.start:
        raise UnsupportedPacking('select a wire declared directly in the requested module')
    if _type(symbol.initializer) != _type(symbol):
        raise UnsupportedPacking('the initializer needs an exact-width arithmetic type')
    return compilation, instance, symbol


def _unwrap(expr):
    conversions = []
    while isinstance(expr, ast.ConversionExpression) and expr.isImplicit:
        conversions.append(_type(expr))
        expr = expr.operand
    return expr, conversions


def _unsigned_operand(expr, inputs):
    expr, conversions = _unwrap(expr)
    if not isinstance(expr, ast.NamedValueExpression):
        return None
    operand = expr.symbol.name
    direct = expr
    if direct.symbol.lexicalPath not in inputs:
        symbol = direct.symbol
        if not isinstance(symbol, ast.NetSymbol) or symbol.netType.name != 'wire' or symbol.initializer is None:
            return None
        direct, alias_conversions = _unwrap(symbol.initializer)
        conversions.extend([_type(symbol), *alias_conversions])
    if not isinstance(direct, ast.NamedValueExpression) or direct.symbol.lexicalPath not in inputs:
        return None
    width, signed = _type(direct)
    if (not re.fullmatch(r'[A-Za-z_$][A-Za-z0-9_$]*', direct.symbol.name)
            or not width or signed or any(w < width or (s and w == width) for w, s in conversions)):
        return None
    return direct.symbol.name, operand, width


def _term(expr, inputs, word_type):
    if (not isinstance(expr, ast.BinaryExpression) or expr.op != ast.BinaryOperator.Multiply
            or _type(expr) != word_type):
        return None
    for left, right in ((expr.left, expr.right), (expr.right, expr.left)):
        literal, _ = _unwrap(left)
        if not isinstance(literal, ast.IntegerLiteral) or left.constant.hasUnknown():
            continue
        coefficient = int(left.constant.value)
        operand = _unsigned_operand(right, inputs)
        if coefficient > 0 and operand:
            return Term(*operand, coefficient)
    return None


def _plan(instance, initializer, lanes):
    inputs = {port.internalSymbol.lexicalPath for port in instance.body.portList
              if port.direction == ast.ArgumentDirection.In and port.internalSymbol is not None
              and port.name == port.internalSymbol.name}
    word_type = _type(initializer)
    chain = []
    node = initializer
    while (isinstance(node, ast.BinaryExpression) and _type(node) == word_type
           and node.op in (ast.BinaryOperator.Add, ast.BinaryOperator.Subtract)
           and _type(node.left) == word_type and _type(node.right) == word_type):
        match = _term(node.right, inputs, word_type) if node.op == ast.BinaryOperator.Add else None
        chain.append((len(chain), node, match))
        node = node.left
    chain.append((len(chain), node, _term(node, inputs, word_type)))
    maximum = lanes if lanes is not None else 10
    minimum = lanes if lanes is not None else 4
    for count in range(maximum, minimum - 1, -1):
        for start in range(len(chain) - count, -1, -1):
            window = chain[start:start + count]
            terms = tuple(entry[2] for entry in reversed(window))
            if any(term is None for term in terms):
                continue
            bound = sum(term.coefficient for term in terms) * ((1 << max(t.width for t in terms)) - 1)
            if bound.bit_length() <= word_type[0]:
                last = window[-1]
                anchor = None if last[0] == len(chain) - 1 else last[1].left
                return window[0][0], window[0][1], anchor, terms, bound
    raise UnsupportedPacking('no eligible contiguous weighted sum fits the requested lanes and wire width')


def _density_orders(terms, count):
    def density(term):
        return Fraction(term.coefficient.bit_count(), term.width)

    ranked = sorted(terms, key=density, reverse=True)
    # Materialize only the requested prefix of each group. At most count
    # members of a Cartesian axis can contribute to its first count tuples.
    groups = (tuple(islice(permutations(group), count)) for _, group in groupby(ranked, density))
    for blocks in islice(product(*groups), count):
        yield tuple(term for block in blocks for term in block)


def _layouts(terms, bound, count):
    radix = bound.bit_length()
    for order in _density_orders(terms, count):
        constant = sum(term.coefficient << (index * radix) for index, term in enumerate(reversed(order)))
        yield Layout(order, radix, bound, constant)


def _span(expr):
    expr, _ = _unwrap(expr)
    if expr.syntax is None:
        raise UnsupportedPacking('the selected expression has no source span')
    region = expr.syntax.sourceRange
    return region.start.offset, region.end.offset


def _render(text, node, anchor, declaration, prefix, layout):
    raw = text.encode()
    start, end = _span(node)
    if not 0 <= declaration <= start < end <= len(raw):
        raise UnsupportedPacking('source spans do not form a single local rewrite')
    sign = ' signed' if node.type.isSigned else ''
    radix, width = layout.radix, layout.width
    lanes = [f'{prefix}lane{i}' for i in range(len(layout.terms))]
    wires = [f'wire [{radix - 1}:0] {name} = {term.port};'
             for name, term in zip(lanes, layout.terms, strict=True)]
    operand = ', '.join(reversed(lanes))
    wires.extend([
        f'wire [{width - 1}:0] {prefix}a = {{{operand}}};',
        f"wire [{width - 1}:0] {prefix}p = {prefix}a * {width}'h{layout.constant:x};",
        f'wire{sign} [{node.type.bitWidth - 1}:0] {prefix}sum = {prefix}p[{width - 1}:{width - radix}];',
    ])
    replacement = f'{prefix}sum'.encode()
    if anchor is not None:
        left, right = _span(anchor)
        if not start <= left < right < end:
            raise UnsupportedPacking('accumulator prefix is outside the packed expression')
        replacement = b'(' + raw[left:right] + b' + ' + replacement + b')'
    return (raw[:declaration] + ('\n  ' + '\n  '.join(wires) + '\n  ').encode()
            + raw[declaration:start] + replacement + raw[end:]).decode()


def _check_structure(before, after, depth, anchor, module, signal, sum_name):
    _compilation, _, symbol = _bind(after, module, signal)
    expr = symbol.initializer
    if _shape(before, depth) != _shape(expr, depth):
        raise UnsupportedPacking('retained arithmetic changed during elaboration')
    for _ in range(depth):
        expr = expr.left
    if anchor is not None:
        if (not isinstance(expr, ast.BinaryExpression) or expr.op != ast.BinaryOperator.Add
                or _shape(anchor) != _shape(expr.left) or _type(expr.right) != _type(expr)):
            raise UnsupportedPacking('the packed addition changed its retained prefix')
        expr = expr.right
    if not isinstance(expr, ast.NamedValueExpression) or expr.symbol.name != sum_name:
        raise UnsupportedPacking('the rewritten sum does not reference the proved packed digit')


def _remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError('weighted packing deadline')
    return left


def _unsigned_port_bits(graph, term):
    word = graph['ports'][term.port]
    bits = word['bits']
    alias = graph['netnames'][term.operand]['bits']
    if (word['direction'] != 'input' or word.get('signed') or len(bits) != term.width
            or len(alias) < len(bits) or alias != bits + ['0'] * (len(alias) - len(bits))):
        raise UnsupportedPacking('a weighted input is not the same zero-extended unsigned port')
    return bits


def _check_multiply(after, prefix, layout, word_width, packed):
    radix, total = layout.radix, layout.width
    names = after['netnames']
    product_bits = names[prefix + 'p']['bits']
    matches = [cell for cell in after['cells'].values() if cell['connections'].get('Y') == product_bits]
    coefficient = ['1' if layout.constant >> i & 1 else '0' for i in range(total)]
    if len(matches) != 1:
        raise UnsupportedPacking('expected exactly one packed multiplication driver')
    multiply = matches[0]
    parameters, connections = multiply['parameters'], multiply['connections']
    if (multiply['type'] != '$mul' or any(int(parameters[flag], 2) for flag in ('A_SIGNED', 'B_SIGNED'))
            or int(parameters['Y_WIDTH'], 2) != total or len(product_bits) != total
            or connections['A'] != packed or connections['B'] != coefficient
            or names[prefix + 'sum']['bits'] != product_bits[-radix:] + ['0'] * (word_width - radix)):
        raise UnsupportedPacking('the elaborated packed product differs from its digit certificate')


def _check_product(reference, candidate, module, prefix, layout, word_width, deadline):
    before = closed_word_module(reference, _remaining(deadline), top=module)
    after = closed_word_module(candidate, _remaining(deadline), top=module)
    packed = []
    for term in layout.terms:
        _unsigned_port_bits(before, term)
        bits = _unsigned_port_bits(after, term)
        packed.extend(bits + ['0'] * (layout.radix - term.width))
    _check_multiply(after, prefix, layout, word_width, packed)


def pack(reference, module, signal, *, lanes=None, order_trials=1, deadline):
    """Return a proved rewrite and its local proof, starting from exact reference bytes."""
    _compilation, instance, symbol = _bind(reference, module, signal)
    depth, node, anchor, terms, bound = _plan(instance, symbol.initializer, lanes)
    prefix = 'netx_packed_'
    while re.search(r'(?<![\w$])' + prefix, reference):
        prefix += 'x'
    declaration = symbol.syntax.parent.sourceRange.start.offset
    best = None
    measured = 0
    with TemporaryDirectory(prefix='netx-packing-') as directory:
        for layout in _layouts(terms, bound, order_trials):
            _remaining(deadline)
            text = _render(reference, node, anchor, declaration, prefix, layout)
            nodes = None
            if order_trials > 1:
                path = Path(directory) / 'variant.aig'
                lower_text(text, path, _remaining(deadline))
                with path.open('rb') as stream:
                    nodes = int(stream.readline().split()[5])
                measured += 1
            if best is None or nodes < best[0]:
                best = nodes, text, layout
    nodes, text, layout = best
    _check_structure(symbol.initializer, text, depth, anchor, module, signal, prefix + 'sum')
    _check_product(reference, text, module, prefix, layout, symbol.type.bitWidth, deadline)
    _remaining(deadline)
    # Each coefficient multiplies at most one raw input per convolution digit.
    # The shared bound prevents every lower carry into the retained dot product.
    return text, {
        'module': module, 'signal': signal, 'word_width': symbol.type.bitWidth,
        'radix_bits': layout.radix, 'packed_product_width': layout.width,
        'maximum_convolution_digit': layout.bound,
        'ports': [term.port for term in layout.terms],
        'input_widths': [term.width for term in layout.terms],
        'coefficients': [term.coefficient for term in layout.terms],
        'orders_measured': measured, 'aig_ands': nodes,
    }
