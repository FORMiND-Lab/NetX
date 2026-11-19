"""Recover compact word arithmetic from bounded tables of bit-control cofactors.

Simulation proposes affine responses and physical sum cuts. The tables are
never evidence of equivalence. The caller checks the emitted RTL as a whole.
"""

from collections import Counter
from dataclasses import dataclass
from itertools import combinations, product
from random import Random
import time

import numpy as np

from netx.circuit.netlist import Netlist, Word
from netx.circuit.sim import simulate
from netx.expr import ast
from netx.regress.shifted_hierarchy import _Samples


MAX_CONTROLS = 14
MAX_VARIANTS = 8
MAX_CUTS = 3
MAX_GAIN = 8
VALIDATION_BANKS = 12


@dataclass
class Profile:
    controls: tuple[str, ...]
    terms: tuple[ast.Expr, ...]
    coefficients: np.ndarray


class InterruptSearch(Exception):
    pass


def _split(rows, controls, index):
    yes = (np.arange(len(rows)) >> index) & 1 != 0
    return rows[~yes], rows[yes], controls[:index] + controls[index + 1:]


def _profile(graph, output, budget):
    controls = [word for word in graph.in_words if word.width == 1]
    data = [word for word in graph.in_words if word.width > 1]
    if not 3 <= len(controls) <= MAX_CONTROLS or len(data) > 24:
        return None
    count = 1 << len(controls)
    lanes = (count + 63) // 64
    ordinal = np.arange(lanes * 64, dtype=np.uint64)
    shifts = np.arange(64, dtype=np.uint64)
    zero = np.zeros(lanes, dtype=np.uint64)
    one = ~zero
    packed = {bit: zero for word in data for bit in word.bits}
    for i, control in enumerate(controls):
        values = (ordinal >> i) & 1
        packed[control.bits[0]] = np.bitwise_or.reduce(values.reshape(-1, 64) << shifts, axis=1)
    modulus = 1 << output.width

    def centered(values, period):
        return (values + period // 2) % period - period // 2

    def observe(bits):
        budget()
        values = simulate(graph, packed | dict.fromkeys(bits, one), lanes)
        result = np.zeros(count, dtype=np.int32)
        for i, bit in enumerate(output.bits):
            unpacked = ((values[bit][:, None] >> shifts) & 1).ravel()[:count]
            result |= unpacked.astype(np.int32) << i
        return result

    bias = observe(())
    columns = [centered(bias, modulus)]
    terms = [ast.Const(1)]
    signed_modes = [(None, False)]
    for word in data:
        gain = centered(observe(word.bits[:1]) - bias, modulus)
        position = min(word.width, output.width) - 1
        high = centered(observe([word.bits[position]]) - bias, modulus)
        factor = 1 << position
        if (high % factor).any():
            return None
        if not gain.any() and not high.any():
            continue
        if np.abs(gain).max() > MAX_GAIN:
            return None
        scaled = high // factor
        period = modulus // factor
        modes = [(gain, False)]
        if not np.array_equal(scaled, centered(gain, period)):
            if np.array_equal(scaled, centered(-gain, period)):
                modes = [(gain, True)]
            elif period >= 4 and not ((gain - scaled) % 2).any():
                modes = [((gain + scaled) // 2, False), ((gain - scaled) // 2, True)]
            else:
                return None
        for coeff, signed in modes:
            if coeff.any():
                word_expr = ast.Var(word.name)
                terms.append(ast.Mod2k(word_expr, word.width, True) if signed else word_expr)
                columns.append(coeff)
                signed_modes.append((word, signed))
    if len(terms) < 3:
        return None
    matrix = np.column_stack(columns)
    rng = Random(173)
    corners = [{word.name: (1 << word.width) - 1 for word in data},
               {word.name: 1 << (word.width - 1) for word in data}]
    banks = corners + [{word.name: rng.getrandbits(word.width) for word in data}
                       for _ in range(VALIDATION_BANKS)]
    for bank in banks:
        bits = [bit for word in data for i, bit in enumerate(word.bits) if bank[word.name] >> i & 1]
        scalars = [1]
        for word, signed in signed_modes[1:]:
            raw = bank[word.name]
            scalars.append(centered(raw, 1 << word.width) if signed else raw)
        if not np.array_equal((matrix @ np.array(scalars, dtype=np.int64)) % modulus, observe(bits)):
            return None
    names = tuple(word.name for word in controls)
    for name in tuple(names):
        low, high, remaining = _split(matrix, names, names.index(name))
        changed = np.flatnonzero(np.any(low != high, axis=0))
        if len(changed) == 1 and changed[0] != 0:
            j = changed[0]
            if np.array_equal(low[:, j], -high[:, j]):
                terms[j] = ast.Ite(ast.Var(name), terms[j], ast.Neg(terms[j]))
                matrix, names = high, remaining
    return Profile(names, tuple(terms), matrix)


def _leaf(row):
    return ('word', tuple(int(x) for x in row))


def _add(left, right):
    if left[0] == 'word' and not any(left[1]):
        return right
    if right[0] == 'word' and not any(right[1]):
        return left
    return ('sum', left, right)


def _estimate(node):
    kind, *args = node
    if kind == 'word':
        coeff = args[0]
        return (max(0, sum(value != 0 for value in coeff) - 1)
                + sum(abs(value) > 1 for value in coeff[1:])
                + int(not any(value > 0 for value in coeff) and any(coeff)))
    if kind == 'sum':
        return 1 + _estimate(args[0]) + _estimate(args[1])
    if kind == 'if':
        return 1 + _estimate(args[1]) + _estimate(args[2])
    return 2 + _estimate(args[1])


def _priority(rows, names, hoist, budget):
    memo = {}

    def fit(matrix, controls, allow_hoist):
        budget()
        if np.all(matrix == matrix[0]):
            return _leaf(matrix[0])
        key = (controls, matrix.tobytes(), allow_hoist)
        if key in memo:
            return memo[key]
        splits = []
        for i, control in enumerate(controls):
            lo, hi, rest = _split(matrix, controls, i)
            if np.array_equal(lo, hi):
                return fit(lo, rest, allow_hoist)
            counts = sorted(len(np.unique(branch, axis=0)) for branch in (lo, hi))
            splits.append((counts, control, lo, hi, rest))
        _, control, lo, hi, rest = min(splits, key=lambda split: split[0])
        t, f = fit(hi, rest, hoist), fit(lo, rest, hoist)
        tree = t if t == f else ('if', control, t, f)
        if allow_hoist:
            common = np.maximum(matrix.min(axis=0), 0) + np.minimum(matrix.max(axis=0), 0)
            if common.any():
                alternative = _add(_leaf(common), fit(matrix - common, controls, False))
                if _estimate(alternative) < _estimate(tree):
                    tree = alternative
        memo[key] = tree
        return tree

    return fit(rows, names, hoist)


def _groups(matrix, controls, separator):
    """Controls in different components have no mixed finite differences."""
    indices = [i for i, control in enumerate(controls) if control != separator]
    neighbors = {i: set() for i in indices}
    rows = np.arange(len(matrix))
    for i, j in combinations(indices, 2):
        base = rows[(rows & ((1 << i) | (1 << j))) == 0]
        if np.any(matrix[base] + matrix[base | (1 << i) | (1 << j)]
                  != matrix[base | (1 << i)] + matrix[base | (1 << j)]):
            neighbors[i].add(j)
            neighbors[j].add(i)
    groups = []
    while neighbors:
        todo = [next(iter(neighbors))]
        group = []
        while todo:
            i = todo.pop()
            if i in neighbors:
                group.append(i)
                todo.extend(neighbors.pop(i))
        groups.append(sorted(group))
    return sorted(groups, key=lambda group: (-len(group), group))


def _project(matrix, controls, members, overlap, anchor, relative):
    active = sorted(members + ([controls.index(overlap)] if overlap is not None else []))
    local = np.arange(1 << len(active))
    rows = np.full(len(local), anchor)
    for i, j in enumerate(active):
        rows = (rows & ~(1 << j)) | (((local >> i) & 1) << j)
    values = matrix[rows]
    if relative:
        mask = sum(1 << i for i in members)
        values = values - matrix[(rows & ~mask) | (anchor & mask)]
    return values, tuple(controls[i] for i in active)


def _variants(profile, budget):
    rows, controls = profile.coefficients, profile.controls

    def choices(matrix, names, overlap=None):
        plain = [_priority(matrix, names, hoist, budget) for hoist in (True, False)]
        if overlap is not None and overlap in names:
            phase = 1 - 2 * ((np.arange(len(matrix)) >> names.index(overlap)) & 1)
            for polarity, hoist in product((1, -1), (True, False)):
                tree = _priority(matrix * (phase * polarity)[:, None], names, hoist, budget)
                plain.append(('polarity', overlap, tree, polarity == 1))
        return sorted(dict.fromkeys(plain), key=_estimate)[:2]

    result = choices(rows, controls)
    for i, control in enumerate(controls):
        budget()
        low, high, names = _split(rows, controls, i)
        if np.array_equal(low, high) or ((low - high) % 2).any():
            continue
        signed = choices((low - high) // 2, names)
        unsigned = choices((low + high) // 2, names)
        result.extend(_add(('polarity', control, a, True), b) for a, b in product(signed, unsigned))
    for overlap in (None, *controls):
        budget()
        groups = _groups(rows, controls, overlap)
        if len(groups) != 2:
            continue
        for (first, second), anchor in product((groups, groups[::-1]), (0, len(rows) - 1)):
            a, ac = _project(rows, controls, first, overlap, anchor, False)
            b, bc = _project(rows, controls, second, overlap, anchor, True)
            shifts = [np.zeros(rows.shape[1], dtype=np.int32)]
            if overlap is not None:
                low, high, _ = _split(a, ac, ac.index(overlap))
                vectors, counts = np.unique(low + high, axis=0, return_counts=True)
                most = vectors[np.argmax(counts)]
                if most.any() and not (most % 2).any():
                    shifts.append(most // 2)
            for shift in shifts:
                result.extend(_add(x, y) for x, y in product(choices(a - shift, ac, overlap),
                                                            choices(b + shift, bc, overlap)))
    return sorted(dict.fromkeys(result), key=_estimate)[:MAX_VARIANTS]


def _render(trees, profiles):
    def terms(node, profile):
        return tuple((t, v) for t, v in zip(profile.terms, node[1]) if v)

    leaves = {}

    def collect(node, profile):
        kind, *args = node
        if kind == 'word':
            key = terms(node, profile)
            leaves[key] = [(t, v) for t, v in key if t != ast.Const(1)]
            leaves[key] += [(ast.Const(v), 1) for t, v in key if t == ast.Const(1)]
        elif kind == 'sum':
            collect(args[0], profile)
            collect(args[1], profile)
        else:
            collect(args[1], profile)
            if kind == 'if':
                collect(args[2], profile)

    def scale(expr, gain):
        if gain == 1:
            return expr
        return ast.Neg(expr) if gain == -1 else ast.Mul(ast.Const(gain), expr)

    def join(pair):
        (a, x), (b, y) = pair
        if (x, y) == (1, -1):
            return ast.Sub(a, b), 1
        if (x, y) == (-1, 1):
            return ast.Sub(b, a), 1
        if x == y == -1:
            return ast.Add(a, b), -1
        return ast.Add(scale(a, x), scale(b, y)), 1

    for tree, profile in zip(trees, profiles):
        collect(tree, profile)
    while any(len(values) > 1 for values in leaves.values()):
        freq = Counter(tuple(sorted(pair, key=repr)) for values in leaves.values()
                       for pair in combinations(values, 2))
        pair = max(freq, key=lambda p: (freq[p], all(abs(v) == 1 for _, v in p),
                                        sum(v == 1 for _, v in p), repr(p)))
        for values in leaves.values():
            if all(item in values for item in pair):
                for item in pair:
                    values.remove(item)
                values.insert(0, join(pair))

    def emit(node, profile):
        kind, *args = node
        if kind == 'word':
            values = leaves[terms(node, profile)]
            return scale(*values[0]) if values else ast.Const(0)
        if kind == 'sum':
            return ast.Add(emit(args[0], profile), emit(args[1], profile))
        control, t, f = args
        t = emit(t, profile)
        if kind == 'if':
            f = emit(f, profile)
            if isinstance(t, ast.Add) and isinstance(f, ast.Add):
                for shared, other in ((t.a, t.b), (t.b, t.a)):
                    if shared == f.a or shared == f.b:
                        remainder = f.b if shared == f.a else f.a
                        return ast.Add(shared, ast.Ite(ast.Var(control), other, remainder))
            return ast.Ite(ast.Var(control), t, f)
        yes, no = (ast.Neg(t), t) if f else (t, ast.Neg(t))
        return ast.Ite(ast.Var(control), yes, no)

    return [emit(tree, profile) for tree, profile in zip(trees, profiles)]


def _sum_cuts(graph, words, budget):
    samples = _Samples(graph, 2729)
    names = {word.name for word in graph.in_words + graph.out_words}
    name = 'netx_pair'
    while name in names:
        name += '_'
    found = {}
    for a, b in combinations(words, 2):
        budget()
        expr = ast.Add(ast.Var(a.name), ast.Var(b.name))
        values = [row[a.name] + row[b.name] for row in samples.rows]
        for width in (max(a.width, b.width) + 1, max(a.width, b.width)):
            bits = samples.matching_bits(values, (a.name, b.name), width)
            if len(bits) != width or any(bits[:len(prior)] == prior for prior in found):
                continue
            found[bits] = Word(name, list(bits), True), ast.Mod2k(expr, width, False)
            break
    yield from sorted(found.values(), key=lambda item: -item[0].width)[:MAX_CUTS]


def propose(graph: Netlist, deadline):
    """Return bounded priority-affine proposals for closed-source CEC."""
    def budget():
        if time.monotonic() >= deadline:
            raise InterruptSearch

    outputs = graph.out_words
    data = [word for word in graph.in_words if word.width > 1]
    if (len(outputs) != 2 or not 3 <= len(data) <= 24 or len(graph.gates) > 20_000
            or not all(4 <= word.width <= 16 for word in outputs)
            or not all(word.width <= 20 for word in data)
            or sum(word.width == 1 for word in graph.in_words) < 4):
        return []
    try:
        def attempt(cut=None, pair=None):
            profiles = [_profile(graph.cut([word], [cut] if cut else []), word, budget) for word in outputs]
            if any(profile is None for profile in profiles):
                return []
            candidates = {}
            for trees in product(*(_variants(profile, budget) for profile in profiles)):
                budget()
                forms = _render(trees, profiles)
                if cut:
                    forms = [ast.substitute(expr, {cut.name: pair}) for expr in forms]
                nodes = set()
                pending = forms[:]
                while pending:
                    node = pending.pop()
                    if node not in nodes:
                        nodes.add(node)
                        pending.extend(ast.children(node))
                price = sum(not isinstance(node, (ast.Var, ast.Const, ast.Mod2k)) for node in nodes)
                candidates.setdefault(tuple(forms), price)
            return [dict(zip((w.name for w in outputs), forms))
                    for forms in sorted(candidates, key=candidates.get)[:3]]

        direct = attempt()
        if direct:
            return direct
        for cut, expr in _sum_cuts(graph, data, budget):
            fitted = attempt(cut, expr)
            if fitted:
                return fitted
    except InterruptSearch:
        pass
    return []
