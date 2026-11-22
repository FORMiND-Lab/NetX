"""General word-level RTL idioms as recovery hypotheses.

Gate-level netlists from any source contain the same handful of non-polynomial
datapath and control idioms: variable shifts and rotations, decoders, priority
and leading-zero encoders, population counts, reductions, N-way selection with
an index, and multiplexers. Each idiom here is a parametric template over the
output word's support input words. A template is only a *hypothesis*: it must
match the netlist on every simulated vector to be proposed, and a proposal is
accepted only by an independent whole-artifact equivalence proof.

Nothing here depends on a benchmark, port naming convention or cost formula.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
import random
from typing import Callable

MAX_DECODE_BITS = 12
MAX_AMOUNT_BITS = 16
MAX_SELECT_WORDS = 16


@dataclass(frozen=True)
class Candidate:
    """One idiom instance: Python semantics plus its Verilog realization."""
    name: str
    inputs: tuple[str, ...]
    natural_width: int
    evaluate: Callable[[dict[str, int]], int] = field(compare=False, repr=False)
    emit: Callable[[str, dict[str, str]], list[str]] = field(compare=False, repr=False)
    rank: int = 0  # smaller first; roughly operator count

    def describe(self):
        return {'idiom': self.name, 'inputs': list(self.inputs), 'natural_width': self.natural_width}


def _bits(n):
    return max(1, (n - 1).bit_length()) if n > 1 else 1


def _index_width(n):
    return max(1, n.bit_length())


# ---- semantic helpers --------------------------------------------------------

def _popcount(x):
    return bin(x).count('1')


def _ctz(x, n, empty):
    return (x & -x).bit_length() - 1 if x else empty


def _msb(x, empty):
    return x.bit_length() - 1 if x else empty


def _rotl(x, s, n):
    s %= n
    return ((x << s) | (x >> (n - s))) & ((1 << n) - 1)


def _signed(x, n):
    return x - (1 << n) if x >> (n - 1) else x


# ---- Verilog helpers --------------------------------------------------------------
# Every emitter returns body lines that assign the wire named `out` from the
# referenced input identifiers. Loops use constant bounds and synthesize.

def _chain(out, width, terms, empty):
    """Priority chain: later (condition, value) terms override earlier ones."""
    lines = [f"  wire [{width - 1}:0] {out}_c0 = {width}'d{empty};"]
    for k, (cond, value) in enumerate(terms, 1):
        lines.append(f"  wire [{width - 1}:0] {out}_c{k} = {cond} ? {width}'d{value} : {out}_c{k - 1};")
    return lines + [f'  assign {out} = {out}_c{len(terms)};']


def unary(word, n, width_hint):
    """Single-word idioms over input `word` of width `n`."""
    a = (word,)
    iw = _index_width(n)
    out = []
    out.append(Candidate('popcount', a, iw, lambda e, w=word: _popcount(e[w]),
                         lambda o, r, w=word, n=n, iw=iw: [
                             f"  assign {o} = " + ' + '.join(f"{iw}'d0 + {r[w]}[{i}]" if i == 0 else f"{r[w]}[{i}]"
                                                             for i in range(n)) + ';'], 2))
    for label, empty in (('zero', 0), ('width', n), ('ones', (1 << iw) - 1)):
        out.append(Candidate(f'lowest_set_index/empty={label}', a, iw,
                             lambda e, w=word, n=n, z=empty: _ctz(e[w], n, z),
                             lambda o, r, w=word, n=n, iw=iw, z=empty:
                                 _chain(o, iw, [(f'{r[w]}[{i}]', i) for i in reversed(range(n))], z), 3))
        out.append(Candidate(f'highest_set_index/empty={label}', a, iw,
                             lambda e, w=word, z=empty: _msb(e[w], z),
                             lambda o, r, w=word, n=n, iw=iw, z=empty:
                                 _chain(o, iw, [(f'{r[w]}[{i}]', i) for i in range(n)], z), 3))
    out.append(Candidate('leading_zero_count', a, iw,
                         lambda e, w=word, n=n: n - e[w].bit_length(),
                         lambda o, r, w=word, n=n, iw=iw:
                             _chain(o, iw, [(f'{r[w]}[{i}]', n - 1 - i) for i in range(n)], n), 3))
    mask = (1 << n) - 1
    for op, fn in (('|', lambda x: int(x != 0)), ('&', lambda x, m=mask: int(x == m)),
                   ('^', lambda x: _popcount(x) & 1)):
        out.append(Candidate(f'reduce{op}', a, 1, lambda e, w=word, f=fn: f(e[w]),
                             lambda o, r, w=word, op=op: [f'  assign {o} = {op}{r[w]};'], 1))
    if n <= MAX_DECODE_BITS:
        out.append(Candidate('decode', a, 1 << n, lambda e, w=word: 1 << e[w],
                             lambda o, r, w=word, n=n: [f"  assign {o} = {1 << n}'d1 << {r[w]};"], 1))
    out.append(Candidate('gray', a, n, lambda e, w=word: e[w] ^ (e[w] >> 1),
                         lambda o, r, w=word: [f'  assign {o} = {r[w]} ^ ({r[w]} >> 1);'], 2))
    out.append(Candidate('bit_reverse', a, n, lambda e, w=word, n=n: int(format(e[w], f'0{n}b')[::-1], 2),
                         lambda o, r, w=word, n=n: [f"  assign {o} = {{{', '.join(f'{r[w]}[{i}]' for i in range(n))}}};"], 2))
    return out


def shifts(data, n, amount, m):
    """Variable shifts and rotations of `data` (n bits) by `amount` (m bits)."""
    if m > MAX_AMOUNT_BITS:
        return []
    mask = (1 << n) - 1
    d, s = data, amount
    ops = [
        ('shift_left', lambda e: (e[d] << e[s]) & mask, lambda o, r: [f'  assign {o} = {r[d]} << {r[s]};'], 1),
        ('shift_right', lambda e: e[d] >> e[s], lambda o, r: [f'  assign {o} = {r[d]} >> {r[s]};'], 1),
        ('shift_right_arith', lambda e: (_signed(e[d], n) >> e[s]) & mask,
         lambda o, r: [f'  assign {o} = $signed({r[d]}) >>> {r[s]};'], 1),
    ]
    rot = lambda o, r, left: [f'  wire [{2 * n - 1}:0] {o}_rot = {{{r[d]}, {r[d]}}} {"<<" if left else ">>"} ({r[s]} % {n});',
                              f'  assign {o} = {o}_rot[{2 * n - 1 if left else n - 1}:{n if left else 0}];']
    ops += [('rotate_left', lambda e: _rotl(e[d], e[s], n), lambda o, r: rot(o, r, True), 2),
            ('rotate_right', lambda e: _rotl(e[d], -e[s] % n, n), lambda o, r: rot(o, r, False), 2)]
    return [Candidate(name, (d, s), n, fn, em, rank) for name, fn, em, rank in ops]


def selection(words, n):
    """Max/min of equal-width words, with the index of the selected word."""
    if not 2 <= len(words) <= MAX_SELECT_WORDS:
        return []
    k, iw = len(words), _bits(len(words))
    out = []
    for signed in (False, True):
        view = (lambda x: _signed(x, n)) if signed else (lambda x: x)
        cast = (lambda t: f'$signed({t})') if signed else (lambda t: t)
        for kind in ('max', 'min'):
            for tie in ('first', 'last'):
                better = {('max', 'first'): '>', ('max', 'last'): '>=',
                          ('min', 'first'): '<', ('min', 'last'): '<='}[kind, tie]
                pick = {'>': lambda a, b: a > b, '>=': lambda a, b: a >= b,
                        '<': lambda a, b: a < b, '<=': lambda a, b: a <= b}[better]

                def run(e, view=view, pick=pick):
                    best, index = e[words[0]], 0
                    for i, w in enumerate(words[1:], 1):
                        if pick(view(e[w]), view(best)):
                            best, index = e[w], i
                    return best, index

                def chain(o, r, cast=cast, better=better, want_index=False):
                    lines = [f'  wire [{n - 1}:0] {o}_v0 = {r[words[0]]};', f'  wire [{iw - 1}:0] {o}_i0 = 0;']
                    for i, w in enumerate(words[1:], 1):
                        c = f'{cast(r[w])} {better} {cast(f"{o}_v{i - 1}")}'
                        lines += [f'  wire [{n - 1}:0] {o}_v{i} = ({c}) ? {r[w]} : {o}_v{i - 1};',
                                  f'  wire [{iw - 1}:0] {o}_i{i} = ({c}) ? {iw}\'d{i} : {o}_i{i - 1};']
                    return lines + [f'  assign {o} = {o}_{"i" if want_index else "v"}{k - 1};']
                label = f'{kind}{"_signed" if signed else ""}/ties={tie}'
                out.append(Candidate(label, tuple(words), n, lambda e, run=run: run(e)[0],
                                     lambda o, r, chain=chain: chain(o, r), k))
                out.append(Candidate('arg' + label, tuple(words), iw, lambda e, run=run: run(e)[1],
                                     lambda o, r, chain=chain: chain(o, r, want_index=True), k))
    return out


def multiplexers(words, n, select, m):
    if not 2 <= len(words) <= min(MAX_SELECT_WORDS, 1 << m):
        return []
    k = len(words)

    def emit(o, r):
        terms = ''.join(f"({r[select]} == {m}'d{i}) ? {r[w]} : " for i, w in enumerate(words))
        return [f"  assign {o} = {terms}{n}'d0;"]
    return [Candidate('mux', (*words, select), n,
                      lambda e: e[words[e[select]]] if e[select] < k else 0, emit, 1)]


def bitwise(a, b):
    return [Candidate(f'bitwise{op}', (a, b), 0, fn,
                      lambda o, r, op=op: [f'  assign {o} = {r[a]} {op} {r[b]};'], 1)
            for op, fn in (('&', lambda e: e[a] & e[b]), ('|', lambda e: e[a] | e[b]),
                           ('^', lambda e: e[a] ^ e[b]))]


def arbitration(req, n, pointer):
    """Fixed and round-robin grants over a request word."""
    mask = (1 << n) - 1
    out = [Candidate('isolate_lowest_set', (req,), n, lambda e: e[req] & -e[req] & mask,
                     lambda o, r: [f'  assign {o} = {r[req]} & (~{r[req]} + {n}\'d1);'], 2),
           Candidate('isolate_highest_set', (req,), n, lambda e: (1 << (e[req].bit_length() - 1)) if e[req] else 0,
                     lambda o, r: [f"  wire [{n - 1}:0] {o}_h0 = {n}'d0;"] +
                     [f"  wire [{n - 1}:0] {o}_h{i + 1} = {r[req]}[{i}] ? {n}'d{1 << i} : {o}_h{i};" for i in range(n)] +
                     [f'  assign {o} = {o}_h{n};'], 3)]
    if pointer is None:
        return out

    def round_robin(e):
        # Grant the first request at or above the pointer, wrapping around.
        double = e[req] | (e[req] << n)
        g = double & ~(double - e[pointer])
        return (g | (g >> n)) & mask
    out.append(Candidate('round_robin_grant', (req, pointer), n, round_robin,
                         lambda o, r: [f'  wire [{2 * n - 1}:0] {o}_d = {{{r[req]}, {r[req]}}};',
                                       f"  wire [{2 * n - 1}:0] {o}_g = {o}_d & ~({o}_d - {{{n}'d0, {r[pointer]}}});",
                                       f'  assign {o} = {o}_g[{n - 1}:0] | {o}_g[{2 * n - 1}:{n}];'], 4))
    return out


def fitted_threshold(word, n, envs, ys):
    """popcount(word) >= t with t read from the observations, if consistent."""
    counts = [_popcount(e[word]) for e in envs]
    ones = [c for c, y in zip(counts, ys) if y == 1]
    zeros = [c for c, y in zip(counts, ys) if y == 0]
    if not ones or not zeros or max(zeros) >= min(ones):
        return None
    t, iw = min(ones), _index_width(n)
    return Candidate(f'popcount_at_least/{t}', (word,), 1, lambda e: int(_popcount(e[word]) >= t),
                     lambda o, r: [f"  wire [{iw - 1}:0] {o}_pc = " +
                                   ' + '.join(f"{iw}'d0 + {r[word]}[{i}]" if i == 0 else f'{r[word]}[{i}]' for i in range(n)) + ';',
                                   f"  assign {o} = {o}_pc >= {iw}'d{t};"], 3)


def lookup_table(support, width, table):
    """Exact case table over the concatenated support (first word least significant)."""
    names = [w for w, _ in support]
    k = sum(n for _, n in support)

    def index(e):
        value, shift = 0, 0
        for w, n in support:
            value |= e[w] << shift
            shift += n
        return value

    def emit(o, r):
        if not names:
            return [f"  assign {o} = {width}'d{table[0]};"]
        key = '{' + ', '.join(r[w] for w in reversed(names)) + '}'
        rom = sum(v << (i * width) for i, v in enumerate(table))
        return [f"  wire [{width * len(table) - 1}:0] {o}_rom = {width * len(table)}'h{rom:x};",
                f"  wire [{k - 1}:0] {o}_key = {key};",
                f"  wire [{width * len(table) - 1}:0] {o}_row = {o}_rom >> ({o}_key * {width});",
                f'  assign {o} = {o}_row[{width - 1}:0];']
    return Candidate('constant' if not names else f'lookup_table/{k}-bit', tuple(names), width, lambda e: table[index(e)], emit, 10)


def library(support, width):
    """Instantiate every applicable template over the support words of one output."""
    names = [w for w, _ in support]
    widths = dict(support)
    out = []
    for w in names:
        out += unary(w, widths[w], width)
    for d, s in ((d, s) for d in names for s in names if d != s):
        out += shifts(d, widths[d], s, widths[s])
    by_width = {}
    for w in names:
        by_width.setdefault(widths[w], []).append(w)
    for n, group in by_width.items():
        if len(group) >= 2:
            out += selection(group, n)
            for a, b in combinations(group, 2):
                out += [dict_replace(c, natural_width=n) for c in bitwise(a, b)]
        for s in names:
            if s not in group:
                out += multiplexers(group, n, s, widths[s])
    for w in names:
        if widths[w] == width:
            pointers = [p for p in names if p != w and widths[p] == width]
            out += arbitration(w, width, pointers[0] if len(pointers) == 1 else None)
    return sorted(out, key=lambda c: (c.rank, len(c.inputs)))


def dict_replace(c, **changes):
    return Candidate(**({f: getattr(c, f) for f in ('name', 'inputs', 'natural_width', 'evaluate', 'emit', 'rank')} | changes))


def vectors(widths, rng: random.Random, count=192):
    """Random plus structured assignments that separate the idioms above."""
    names = list(widths)
    envs = [{w: rng.getrandbits(widths[w]) for w in names} for _ in range(count)]
    for w in names:
        n = widths[w]
        for value in (0, (1 << n) - 1, 1, 1 << (n - 1)):
            envs.append({x: rng.getrandbits(widths[x]) for x in names} | {w: value})
        for _ in range(min(n, 64)):
            envs.append({x: rng.getrandbits(widths[x]) for x in names} | {w: 1 << rng.randrange(n)})
            envs.append({x: rng.getrandbits(widths[x]) for x in names} | {w: rng.getrandbits(min(n, 3))})
    same = {}
    for w in names:
        same.setdefault(widths[w], []).append(w)
    for group in same.values():
        if len(group) > 1:
            for _ in range(32):
                v = rng.getrandbits(widths[group[0]])
                envs.append({x: rng.getrandbits(widths[x]) for x in names} | {w: v for w in group})
    return envs


def matches(candidate, envs, observed, width):
    """Offsets j such that the output equals natural value bits [j*width +: width]."""
    mask = (1 << width) - 1
    span = max(1, -(-max(candidate.natural_width, width) // width))
    offsets = set(range(span))
    for env, y in zip(envs, observed):
        v = candidate.evaluate(env)
        offsets = {j for j in offsets if (v >> (j * width)) & mask == y}
        if not offsets:
            return []
    return sorted(offsets)
