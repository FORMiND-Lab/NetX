"""Infer squared-sum comparisons and candidate physical word boundaries."""
from collections import Counter, defaultdict
from itertools import combinations
from random import Random

from netx.circuit.netlist import Netlist, Word
from netx.circuit.sim import pack_word_values, simulate, unpack_word_values
from netx.expr import ast


def _candidate_bits(graph, by_pattern, operand_bits, expected, width, lanes):
    reference = pack_word_values(Word('value', list(range(width)), False), expected, lanes)
    result = []
    for index in range(width):
        options = by_pattern.get(reference[index].tobytes(), ())
        bit = next((bit for bit in options if graph.support_pis([bit]) <= operand_bits), None)
        if bit is None:
            return None
        result.append(graph.net_names[bit])
    return result if len(set(result)) == width else None


def _square(name):
    operand = ast.Var(name)
    return ast.Mul(operand, operand)


def _unsigned_norm(module, operands, squared, widths, output, width):
    """Keep each square at its exact unsigned product width before adding."""
    lines = [f'module {module}({", ".join((*operands, output))});']
    lines.extend(f'  input [{widths[name] - 1}:0] {name};' for name in operands)
    lines.append(f'  output [{width - 1}:0] {output};')
    used = set(operands) | {output}
    summands = []
    for operand in operands:
        if operand not in squared:
            summands.append(operand)
            continue
        product = f'square_{len(summands)}'
        while product in used:
            product += 'x'
        used.add(product)
        lines.append(f'  wire [{2 * widths[operand] - 1}:0] {product};')
        lines.append(f'  assign {product} = {operand} * {operand};')
        summands.append(product)
    lines.append(f'  assign {output} = {" + ".join(summands)};')
    return '\n'.join([*lines, 'endmodule'])


def propose(graph: Netlist) -> tuple[dict[str, ast.Expr], str, dict] | None:
    """Propose explicit hierarchical RTL and its original-cut proof obligations.

    One-hot probes identify the two comparison sides. Directed and random
    samples identify full two- and three-square buses by bit value and support.
    The caller must verify component bodies, the raw source, and residual wiring.
    """
    inputs, outputs = graph.in_words, graph.out_words
    if not (6 <= len(inputs) <= 20 and 1 <= len(outputs) <= 12 and len(graph.gates) <= 16000):
        return None
    if any(word.width != 1 for word in outputs) or any(not 4 <= word.width <= 16 for word in inputs):
        return None
    names = [word.name for word in inputs + outputs]
    if len(set(names)) != len(names) or any(ast.verilog_name(name) != name for name in names):
        return None

    words = {word.name: word for word in inputs}
    supports = {}
    for word in outputs:
        cone = graph.support_pis(word.bits)
        support = tuple(name for name, item in words.items() if cone.intersection(item.bits))
        if len(support) != 6:
            return None
        supports[word.name] = support

    lanes = 8
    zeros = dict.fromkeys(words, 0)
    probes = [zeros, *(dict(zeros, **{name: 1}) for name in words)]
    for name, word in words.items():
        probes.extend(dict(zeros, **{name: sample}) for sample in
                      (2, 3, (1 << word.width) - 1, 1 << (word.width - 1)))
    rng = Random(1663)
    probes.extend({name: rng.getrandbits(word.width) for name, word in words.items()}
                  for _ in range(64 * lanes - len(probes)))
    packed = {bit: values for name, word in words.items()
              for bit, values in pack_word_values(word, [row[name] for row in probes], lanes).items()}
    simulation = simulate(graph, packed, lanes)

    sides = {}
    for word in outputs:
        values = unpack_word_values(word, simulation, len(probes))
        if values[0] != 0:
            return None
        high = tuple(name for name, value in zip(words, values[1:len(words) + 1]) if value)
        low = tuple(name for name in supports[word.name] if name not in high)
        if not (len(high) == len(low) == 3 and set(high) <= set(supports[word.name])):
            return None
        if any(int(sum(row[n] ** 2 for n in high) > sum(row[n] ** 2 for n in low)) != value
               for row, value in zip(probes, values)):
            return None
        sides[word.name] = high, low

    groups = {group for pair in sides.values() for group in pair}
    pair_uses = Counter(pair for group in groups for pair in combinations(group, 2))
    by_pattern = defaultdict(list)
    for bit, values in simulation.items():
        if bit in graph.net_names:
            by_pattern[values.tobytes()].append(bit)
    candidates = {}
    for group in sorted(groups | set(pair_uses), key=lambda group: (len(group), group)):
        width = sum(((1 << words[name].width) - 1) ** 2 for name in group).bit_length()
        values = [sum(row[name] ** 2 for name in group) for row in probes]
        allowed = {bit for name in group for bit in words[name].bits}
        bits = _candidate_bits(graph, by_pattern, allowed, values, width, lanes)
        if bits is not None:
            candidates[group] = bits
    if not groups <= candidates.keys():
        return None

    parts = {}
    for group in sorted(groups):
        available = [pair for pair in combinations(group, 2) if pair in candidates]
        if not available:
            return None
        parts[group] = max(available, key=lambda pair: pair_uses[pair])
    return _emit(graph, candidates, parts, sides)


def _emit(graph, candidates, parts, sides):
    modules, entries, bindings = [], [], {}
    widths = {word.name: word.width for word in graph.in_words}
    ports = [word.name for word in graph.in_words + graph.out_words]
    used = set(ports) | set(graph.net_names.values())
    lines = ['module top(' + ', '.join(ports) + ');']
    lines.extend(f'input [{word.width - 1}:0] {word.name};' for word in graph.in_words)
    lines.extend(f'output {word.name};' for word in graph.out_words)
    seen_bits = set()
    expressions = {}
    for group in sorted(set(parts) | set(parts.values()), key=lambda group: (len(group), group)):
        bits = candidates[group]
        if seen_bits.intersection(bits):
            return None
        seen_bits.update(bits)
        index = len(entries)
        name = f'norm{index}'
        while name in used:
            name += 'x'
        used.add(name)
        module, instance = f'norm_component{index}', f'part{index}'
        while instance in used:
            instance += 'x'
        used.add(instance)
        width = len(bits)
        bindings[group] = name
        widths[name] = width
        if group in parts:
            pair = parts[group]
            leftover, = set(group) - set(pair)
            operands = (bindings[pair], leftover)
            squared = (leftover,)
            expr = ast.Add(ast.Var(operands[0]), _square(leftover))
            expressions[group] = ast.Add(expressions[pair], _square(leftover))
        else:
            operands = group
            squared = operands
            expr = expressions[group] = ast.Add(*map(_square, operands))
        out = 'value'
        while out in operands:
            out += 'x'
        modules.append(_unsigned_norm(module, operands, squared, widths, out, width))
        lines.append(f'wire [{width - 1}:0] {name};')
        wiring = ', '.join([f'.{n}({n})' for n in operands] + [f'.{out}({name})'])
        lines.append(f'{module} {instance}({wiring});')
        entries.append({'name': name, 'bits': bits, 'expr': ast.to_string(expr),
                        'component': {'instance_path': [instance], 'output': out,
                                      'inputs': {n: n for n in operands}}})
    forms = {}
    for name, (high, low) in sides.items():
        lines.append(f'assign {name} = ({bindings[high]} > {bindings[low]});')
        forms[name] = ast.Cmp('>', expressions[high], expressions[low])
    return forms, '\n'.join([*modules, *lines, 'endmodule', '']), {'schema': 'netx.decomposition.v1', 'entries': entries}
