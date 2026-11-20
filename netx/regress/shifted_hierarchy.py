"""Propose physical cuts for shifted multiply-add lanes and their accumulators.

Simulation identifies candidate words and their uses. These are proposals for
the independent actual-component checker, with no expression or IR admission.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import reduce
from itertools import product
from random import Random
import time

from netx.circuit.netlist import Netlist, Word
from netx.circuit.sim import pack_word_values, simulate, sim_words, to_signed, unpack_word_values
from netx.contracts.decomposition import MAX_COMPONENT_CONTEXTS
from netx.expr import ast

SAMPLE_LANES = 8
MAX_MODELS = 10000


@dataclass
class _Cut:
    expr: ast.Expr
    bits: tuple[int, ...]


class _Samples:
    def __init__(self, view, seed):
        self.view = view
        rng = Random(seed)
        self.rows = [{w.name: rng.getrandbits(w.width) for w in view.in_words}
                     for _ in range(64 * SAMPLE_LANES)]
        packed = {b: value for w in view.in_words for b, value in
                  pack_word_values(w, [r[w.name] for r in self.rows], SAMPLE_LANES).items()}
        self.values = simulate(view, packed, SAMPLE_LANES)
        self.index = defaultdict(list)
        for gate in view.topo_gates():
            if gate.out in view.net_names:
                self.index[self.values[gate.out].tobytes()].append(gate.out)
        self.drivers = view.driver_map()
        for options in self.index.values():
            options.sort(key=lambda bit: self.drivers[bit].kind in ('buf', 'not'))
        self.support = {}

    def matching_bits(self, expected, operands, width, *, prefer_public=False):
        targets = pack_word_values(Word('result', list(range(width)), False), expected, SAMPLE_LANES)
        if prefer_public:
            for output in self.view.out_words:
                if output.width == width and all(
                    (self.values[bit] == targets[i]).all() for i, bit in enumerate(output.bits)
                ):
                    return tuple(output.bits)
        allowed = {b for word in self.view.in_words if word.name in operands for b in word.bits}
        bits = []
        used = set()
        for i in range(width):
            for bit in self.index.get(targets[i].tobytes(), ()):
                if bit in used:
                    continue
                if bit not in self.support:
                    self.support[bit] = self.view.support_pis([bit])
                if self.support[bit] <= allowed:
                    bits.append(bit)
                    used.add(bit)
                    break
            else:
                break
        return tuple(bits)

    def locate(self, expr, width):
        expected = [ast.evaluate(expr, row) & ((1 << width) - 1) for row in self.rows]
        bits = self.matching_bits(expected, ast.variables(expr), width)
        return bits if len(bits) == width else None

    def agrees(self, output, expr):
        actual = unpack_word_values(output, self.values, len(self.rows))
        return all(ast.evaluate(expr, row) % (1 << output.width) == value
                   for row, value in zip(self.rows, actual))


def _groups(graph):
    support = {b: 1 << i for i, w in enumerate(graph.in_words) for b in w.bits}
    support.update({b: 0 for b in (graph.const0, graph.const1) if b is not None})
    counts = Counter()
    for gate in graph.topo_gates():
        mask = 0
        for b in gate.ins:
            mask |= support[b]
        support[gate.out] = mask
        if mask.bit_count() == 4:
            counts[mask] += 1
    for mask, _ in counts.most_common():
        words = sorted((w for i, w in enumerate(graph.in_words) if mask >> i & 1),
                       key=lambda w: w.width)
        if 3 <= words[0].width == words[1].width <= 9 and words[2].width >= 11:
            yield words


def _interpolations(graph, width, deadline):
    probes = _Samples(graph, 1808)
    model_count = 0
    hits = {}
    for u, v, l, r in _groups(graph):
        for (a, b), (m, k) in product(((u, v), (v, u)), ((l, r), (r, l))):
            words = (a, b, m, k)
            names = [w.name for w in words]
            for signs in product((False, True), repeat=4):
                values = [tuple(to_signed(row[w.name], w.width) if signed else row[w.name]
                                for w, signed in zip(words, signs)) for row in probes.rows]
                for shift in range(1, 13):
                    model_count += 1
                    if model_count > MAX_MODELS or time.monotonic() >= deadline:
                        return None
                    mask = (1 << width) - 1
                    expected = [(((x - y) * z >> shift) + offset) & mask
                                for x, y, z, offset in values]
                    low = pack_word_values(Word('low', [0], False), expected, SAMPLE_LANES)[0]
                    if low.tobytes() not in probes.index:
                        continue
                    bits = probes.matching_bits(expected, names, width, prefer_public=True)
                    if len(bits) < width - 2 or bits in hits:
                        continue
                    if len(bits) < width and any(
                        to_signed(n & ((1 << len(bits)) - 1), len(bits)) & mask != n for n in expected
                    ):
                        continue
                    x, y, z, offset = [
                        ast.Mod2k(ast.Var(w.name), w.width, True) if signed else ast.Var(w.name)
                        for w, signed in zip(words, signs)
                    ]
                    hits[bits] = _Cut(ast.Add(ast.Shr(ast.Mul(ast.Sub(x, y), z), shift), offset), bits)
    return list(hits.values())


def _scale_group(view, lanes, output):
    """Infer the common control and each unsigned scaled product from free inputs."""
    widths = {w.name: w.width for w in view.in_words}
    controls = [n for n, width in widths.items() if width == 1]
    operands = [n for n, width in widths.items() if 9 <= width < output.width and n not in lanes]
    if not 1 <= len(controls) <= 4:
        return None
    samples = ((1, 256), (256, 1), (127, 127), (255, 255))
    rows = []
    domains = {}
    for control in controls:
        begin = len(rows)
        rows.append({control: 1})
        for lane, operand in product(lanes, operands):
            for a, b in samples:
                rows.extend(({control: 1, lane: a, operand: b}, {control: 1, lane: a},
                             {control: 1, operand: b}))
        domains[control] = begin
    observations = sim_words(view, {word: [row.get(word, 0) for row in rows]
                                   for word in widths})[output.name]
    mask = (1 << output.width) - 1
    possibilities = []
    for control, i in domains.items():
        baseline = observations[i]
        i += 1
        scales = {}
        for lane, operand in product(lanes, operands):
            residuals = []
            for _ in samples:
                both, left, right = observations[i:i+3]
                residuals.append((both - left - right + baseline) & mask)
                i += 3
            fits = [shift for shift in range(1, 13) if all(
                (a * b >> shift) & mask == residual
                for (a, b), residual in zip(samples, residuals)
            )]
            if len(fits) == 1:
                scales.setdefault(lane, []).append(ast.Shr(ast.Mul(ast.Var(lane), ast.Var(operand)), fits[0]))
        if all(len(scales.get(lane, ())) == 1 for lane in lanes):
            possibilities.append((control, [scales[lane][0] for lane in lanes]))
    return possibilities[0] if len(possibilities) == 1 else None


class _Hierarchy:
    def __init__(self, graph):
        self.graph = graph
        self.words = []
        self.entries = []
        self.modules = []
        self.bindings = []
        self.partitions = []
        self.widths = {w.name: w.width for w in graph.in_words}
        self.used = set(self.widths) | {w.name for w in graph.out_words}

    def add(self, expr, bits, name=None, controls=(), chunk=MAX_COMPONENT_CONTEXTS):
        if bits is None:
            return None
        if len(set(bits)) != len(bits) or set(bits) & {b for word in self.words for b in word.bits}:
            return None
        i = len(self.entries)
        name = name or f'cut{i}'
        while name in self.used:
            name += 'x'
        self.used.add(name)
        module, instance = f'wordblock{i}', f'wordinst{i}'
        width = len(bits)
        seen = sorted(ast.variables(expr))
        port = 'value'
        while port in seen:
            port += 'x'
        self.modules.append(ast.expr_to_verilog(module, [Word(n, list(range(self.widths[n])), True)
                                                       for n in seen], {port: (expr, width, False)}))
        self.bindings.append(f'wire [{width-1}:0] {name};')
        pins = [f'.{n}({n})' for n in seen] + [f'.{port}({name})']
        self.bindings.append(f'{module} {instance}({", ".join(pins)});')
        self.entries.append({'name':name,'bits':[self.graph.net_names[b] for b in bits],
                             'expr':ast.to_string(expr),
                             'component':{'instance_path':[instance], 'output':port,
                                          'inputs':{n:n for n in seen}}})
        self.words.append(Word(name, list(bits), True))
        self.widths[name] = width
        if controls:
            contexts = 1 << sum(self.widths[n] for n in controls)
            self.partitions.append({'word':name,'controls':list(controls),
                                    'contexts':contexts,'chunk_size':min(contexts,chunk)})
        return ast.Var(name)

    def sample(self):
        return _Samples(self.graph.cut(self.graph.out_words, self.words), 1808 + len(self.words))

    def emit(self, outputs):
        words = self.graph.in_words + self.graph.out_words
        top = [f'module top({", ".join(self.graph.formal_port_names())});']
        for w in words:
            direction = 'input' if w.is_input else 'output'
            span = f'[{w.width-1}:0] ' if w.width>1 else ''
            top.append(f'{direction} {span}{w.name};')

        def render(expr, width):
            if isinstance(expr, ast.Var):
                return expr.name
            if isinstance(expr, ast.Slice) and isinstance(expr.a, ast.Var):
                return f'{expr.a.name}[{expr.hi}:{expr.lo}]'
            if isinstance(expr, ast.Const):
                return f"{width}'d{expr.val}"
            if isinstance(expr, ast.Add):
                return f'({render(expr.a,width)} + {render(expr.b,width)})'
            if isinstance(expr, ast.Ite):
                return f'({render(expr.c,width)} ? {render(expr.t,width)} : {render(expr.f,width)})'
            raise ValueError('unsupported residual expression')

        for out, expr in outputs:
            top_assignment = f'assign {out.name} = {render(expr, out.width)};'
            self.bindings.append(top_assignment)
        return '\n'.join([*self.modules, *top, *self.bindings, 'endmodule', ''])


def _tail(hierarchy, fit, width):
    shifted, bias = fit.a, fit.b
    mul = shifted.a
    diff_width = max(hierarchy.widths[n] for n in ast.variables(mul.a)) + 1
    sample = hierarchy.sample()
    diff = hierarchy.add(mul.a, sample.locate(mul.a, diff_width))
    if diff is None:
        return None
    poly = ast.Shr(ast.Mul(ast.Mod2k(diff, diff_width, True), mul.b), shifted.k)
    prod_width = diff_width + max(hierarchy.widths[n] for n in ast.variables(mul.b)) - shifted.k
    if not 1 <= prod_width <= width:
        return None
    sample = hierarchy.sample()
    prod = hierarchy.add(poly, sample.locate(poly, prod_width))
    if prod is None:
        return None
    signed = ast.Mod2k(prod, prod_width, True)
    views = [prod, signed] + [ast.Mod2k(signed, k, False) for k in range(prod_width + 1, width)]
    sample = hierarchy.sample()
    tails = []
    for value in views:
        candidate = ast.Add(value, bias)
        bits = sample.locate(candidate, width)
        if bits is not None:
            tails.append((candidate, bits))
    return hierarchy.add(*tails[0]) if len(tails) == 1 else None


def propose(graph: Netlist, deadline):
    """Find an original-input hierarchy and bounded partition schedule."""
    if (time.monotonic() >= deadline or not 8 <= len(graph.in_words) <= 64 or len(graph.out_words) != 2
            or not 14 <= graph.out_words[0].width == graph.out_words[1].width <= 24
            or len(graph.gates) > 50000):
        return None
    if any(ast.verilog_name(w.name) != w.name for w in graph.in_words + graph.out_words):
        return None
    width = graph.out_words[0].width
    hits = _interpolations(graph, width, deadline)
    if not hits or not 4 <= len(hits) <= 12:
        return None
    tails = [h.expr for h in hits if len(h.bits) < width]
    if len(tails) != 1:
        return None
    base_candidates = [(i,h,out) for i,h in enumerate(hits) for out in graph.out_words
                       if tuple(out.bits) == h.bits]
    if len(base_candidates) != 1:
        return None
    base_index, _, base_out = base_candidates[0]
    final_out = next(w for w in graph.out_words if w.name != base_out.name)
    h = _Hierarchy(graph)
    lanes = []
    for i, hit in enumerate(hits):
        if len(hit.bits) != width:
            continue
        names = sorted(ast.variables(hit.expr), key=lambda n: (h.widths[n],n))
        narrow = names[:2]
        if sum(h.widths[n] for n in narrow) > 14:
            return None
        word = h.add(hit.expr, hit.bits, f'tap{i}', controls=narrow)
        if word is None:
            return None
        if i == base_index:
            base = word
        else:
            lanes.append(word.name)
    sample = h.sample()
    scale = _scale_group(sample.view, lanes, final_out)
    if scale is None:
        return None
    selector, scales = scale
    sum_terms = []
    uncut = []
    for term in scales:
        materialized = h.add(term, sample.locate(term, width))
        sum_terms.append(materialized or term)
        if materialized is None:
            uncut.append(term)
    if len(uncut)>1:
        return None
    controls = sorted(n for term in uncut for n in ast.variables(term) if h.widths[n]<=9)
    adder = reduce(ast.Add,sum_terms)
    sample = h.sample()
    # A scaled-accumulator proof prepares and binds the same component once
    # per chunk. Keep the chunk bounded while amortizing that preparation.
    total = h.add(adder, sample.locate(adder, width), controls=controls, chunk=128)
    if total is None:
        return None
    tail = _tail(h,tails[0],width)
    if tail is None:
        return None
    sample = h.sample()
    if time.monotonic() >= deadline or not sample.agrees(base_out,base):
        return None
    partial = ast.Add(base,ast.Ite(ast.Var(selector),total,ast.Const(0)))
    forms = [ast.Add(partial,ast.Ite(ast.Var(w.name),tail,ast.Const(0)))
             for w in sample.view.in_words if w.width==1 and w.name!=selector]
    compatible = [e for e in forms if sample.agrees(final_out,e)]
    chunk_count = sum((row['contexts']+row['chunk_size']-1)//row['chunk_size'] for row in h.partitions)
    if len(compatible)!=1 or chunk_count>64:
        return None
    return (h.emit([(base_out,base),(final_out,compatible[0])]),
            {'schema':'netx.decomposition.v1','entries':h.entries},h.partitions)
