"""Propose a weighted sum of narrow pairs and a shifted public output."""

from collections import defaultdict
from functools import reduce
from itertools import combinations
from random import Random
import time

from netx.circuit.sim import sim_words, to_signed
from netx.expr import ast
from netx.regress.shifted_hierarchy import _Hierarchy, _Samples


def _input(expr, width, signed):
    return ast.Mod2k(expr, width, True) if signed else expr


def _weights(graph, inputs, width, primary):
    """Classify each unary response and match modular carry loss across pairs."""
    high = 1 << (width - 1)
    word_mask = (1 << width) - 1
    mask = (1 << primary.width) - 1
    rows = [{}]
    positions = {}
    for name in inputs:
        start = len(rows)
        rows.extend({name: n} for n in (1, high, word_mask))
        positions[name] = start
    names = [w.name for w in graph.in_words]
    samples = lambda vectors: sim_words(graph, {n:[e.get(n,0) for e in vectors] for n in names})[primary.name]
    by_word = samples(rows)
    if by_word[0]:
        return None
    weights = {}
    modes = {}
    for name in inputs:
        i = positions[name]
        coef = to_signed(by_word[i], primary.width)
        if coef == 0:
            if by_word[i:i+3] != [0,0,0]:
                return None
            continue
        values = by_word[i+1:i+3]
        interpretations = {
            'unsigned':(high,word_mask),
            'signed':(-high,-1),
            'extended':((1 << (width + 1))-high,(1 << (width + 1))-1),
        }
        fits = [mode for mode, samples in interpretations.items()
                if [coef * value & mask for value in samples] == values]
        if len(fits) != 1:
            return None
        weights[name], modes[name] = coef, fits[0]
    pairs = [(a,b) for a,b in combinations(weights,2)
             if modes[a]==modes[b]=='extended' and weights[a]==weights[b]]
    by_pair = samples([{a:word_mask,b:high} for a,b in pairs]) if pairs else []
    partners = {}
    taken = set()
    for (a,b), value in zip(pairs,by_pair):
        residual = (value-by_word[positions[a]+2]-by_word[positions[b]+1]) & mask
        if not residual:
            continue
        if (a in taken or b in taken or residual != (-(1 << (width + 1))*weights[a]) & mask):
            return None
        partners[a] = b
        taken.update((a,b))
    if taken != {name for name,mode in modes.items() if mode=='extended'} or len(partners)<2:
        return None
    return weights,modes,partners


def _sum(groups):
    """Share a coefficient across its positive and negative input groups."""
    values = {coef:reduce(ast.Add,terms) for coef,terms in groups.items()}
    positive = []
    negative = []
    for coef, value in values.items():
        if coef > 0:
            if -coef in values:
                value = ast.Sub(value, values[-coef])
            positive.append(ast.Mul(ast.Const(coef),value))
        elif -coef not in values:
            negative.append(ast.Mul(ast.Const(-coef),value))
    if not positive:
        return None
    result = reduce(ast.Add,positive)
    for term in negative:
        result = ast.Sub(result,term)
    return result


def propose(graph, deadline):
    if time.monotonic() >= deadline or len(graph.out_words)!=2 or len(graph.gates)>50000:
        return None
    primary, shifted = sorted(graph.out_words,key=lambda w:-w.width)
    selectors = [w.name for w in graph.in_words if w.width==1]
    inputs = [w.name for w in graph.in_words if w.width>1]
    sizes = {w.width for w in graph.in_words if w.width>1}
    if (len(selectors)!=1 or not 8<=len(inputs)<=96 or len(sizes)!=1
            or not primary.width>shifted.width>=8
            or any(ast.verilog_name(w.name)!=w.name for w in graph.in_words+graph.out_words)):
        return None
    width, = sizes
    if not 6<=width<=20 or primary.width <= width+1:
        return None
    inferred = _weights(graph,inputs,width,primary)
    if inferred is None:
        return None
    weights,modes,partners = inferred
    h = _Hierarchy(graph)
    samples = _Samples(graph,81)
    groups = defaultdict(list)
    formulas = {}
    taken = set()

    def signed_pair(a,b):
        return ast.Add(_input(ast.Var(a),width,True),_input(ast.Var(b),width,True))

    def bind(a,b,signed):
        expr = signed_pair(a,b)
        cut = h.add(expr,samples.locate(expr,width+1))
        if cut is None:
            return False
        value = _input(cut,width+1,signed)
        groups[weights[a]].append(value)
        formulas[cut.name] = ast.Mod2k(expr,width+1,False)
        taken.update((a,b))
        return True

    for a,b in partners.items():
        if not bind(a,b,False):
            return None
    for a,b in combinations(weights,2):
        if not {a,b} & taken and modes[a]==modes[b]=='signed' and weights[a]==weights[b]:
            bind(a,b,True)
    for name,coef in weights.items():
        if name not in taken:
            groups[coef].append(_input(ast.Var(name),width,modes[name]=='signed'))
    accumulator = _sum(groups)
    if accumulator is None:
        return None
    span = primary.width - shifted.width
    bias = ast.Var(selectors[0])

    def shift(value):
        return ast.Add(ast.Slice(value,primary.width-1,span),bias)

    expanded = ast.substitute(accumulator, formulas)
    if not samples.agrees(primary,expanded) or not samples.agrees(shifted,shift(expanded)):
        return None
    sample = h.sample()
    if time.monotonic()>=deadline or not sample.agrees(primary,accumulator):
        return None
    base = h.add(accumulator,tuple(primary.bits))
    if base is None:
        return None
    sample = h.sample()
    if not sample.agrees(shifted,shift(base)):
        return None
    text = h.emit([(primary,base),(shifted,shift(base))])
    spec = {'schema':'netx.decomposition.v1','entries':h.entries}
    return {primary.name:expanded,shifted.name:shift(expanded)},text,spec
