"""Recover general RTL idioms and prove the complete emitted module.

Each output word is matched against the idiom library over its support input
words using netlist simulation. Matched outputs are emitted as idiom RTL;
unmatched outputs keep their original gate cone, so the artifact is always a
complete design with the original public interface. Acceptance comes only from
the independent whole-artifact check, never from simulation agreement.
"""
from __future__ import annotations

import random
import time

from netx.circuit.sim import sim_words
from netx.expr.ast import verilog_name
from netx.regress.idioms import fitted_threshold, library, lookup_table, matches, vectors
from netx.verify.cec import netlist_to_verilog

MAX_SUPPORT_WORDS = 16
MAX_TABLE_BITS = 12


def propose(session, deadline_monotonic=None, seed=0):
    """Return {output: (candidate, offset, inverted)} for outputs an idiom matches."""
    base = session.base
    if session.focus_spec or session.states:
        raise ValueError('idiom recovery requires the original combinational view')
    widths = {w.name: w.width for w in base.in_words}
    rng = random.Random(seed)
    envs = vectors(widths, rng)
    if session.legal:
        envs = [e | {p: rng.choice(v) for p, v in session.legal.items() if p in e} for e in envs]
    observed = sim_words(base, {w: [e[w] for e in envs] for w in widths})
    chosen, tried = {}, {}
    by_net = {b: w for w in base.in_words for b in w.bits}
    for out in base.out_words:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            break
        support = sorted({by_net[b].name for b in base.support_pis(out.bits)},
                         key=[w.name for w in base.in_words].index)
        if not support:
            value = observed[out.name][0]
            chosen[out.name] = (lookup_table([], out.width, [value]), 0, False)
            continue
        if len(support) > MAX_SUPPORT_WORDS:
            continue
        candidates = library([(w, widths[w]) for w in support], out.width)
        tried[out.name] = len(candidates)
        mask = (1 << out.width) - 1
        for inverted in (False, True):
            ys = [(y ^ mask) if inverted else y for y in observed[out.name]]
            fitted = [fitted_threshold(support[0], widths[support[0]], envs, ys)] if out.width == 1 and len(support) == 1 else []
            pool = candidates + [c for c in fitted if c is not None]
            hit = next(((c, offs[0]) for c in pool if (offs := matches(c, envs, ys, out.width))), None)
            if hit:
                chosen[out.name] = (hit[0], hit[1], inverted)
                break
        if out.name not in chosen and sum(widths[w] for w in support) <= MAX_TABLE_BITS:
            chosen[out.name] = (table(base, out, [(w, widths[w]) for w in support], widths), 0, False)
    return chosen, tried, len(envs)


def table(base, out, support, widths):
    """Exhaustively simulate the output over its support; other inputs are irrelevant."""
    k = sum(n for _, n in support)
    columns = {w: [0] * (1 << k) for w in widths}
    for index in range(1 << k):
        shift = 0
        for w, n in support:
            columns[w][index] = (index >> shift) & ((1 << n) - 1)
            shift += n
    return lookup_table(support, out.width, sim_words(base, columns)[out.name])


def emit(session, chosen, *, include_residual=True):
    """Complete Verilog: idiom outputs plus original gate cones (or stubs when `include_residual=False`)."""
    base = session.base
    name = verilog_name
    span = lambda width: f'[{width - 1}:0] ' if width > 1 else ''
    refs = {w.name: name(w.name) for w in base.in_words}
    residual = [w for w in base.out_words if w.name not in chosen]
    body = []
    for k, out in enumerate(base.out_words):
        if out.name not in chosen:
            continue
        candidate, offset, inverted = chosen[out.name]
        temp = f'netx_t{k}'
        natural = max(candidate.natural_width, out.width * (offset + 1))
        body.append(f'  wire [{natural - 1}:0] {temp};')
        body += candidate.emit(temp, refs)
        lo = offset * out.width
        value = f'{temp}[{lo + out.width - 1}:{lo}]'
        body.append(f'  assign {name(out.name)} = {"~" if inverted else ""}{value};')
    modules = []
    if residual:
        if include_residual:
            modules.append(netlist_to_verilog(base, residual, 'netx_residual'))
            links = [f'.{name(w.name)}({name(w.name)})' for w in base.in_words + residual]
            body.append(f'  netx_residual residual({", ".join(links)});')
        else:
            body.append(f'  // TODO: {len(residual)} unmatched residual outputs omitted from skeleton')
    ports = base.in_words + base.out_words
    inner = ([f'module netx_idioms({", ".join(name(w.name) for w in ports)});'] +
             [f'  input {span(w.width)}{name(w.name)};' for w in base.in_words] +
             [f'  output {span(w.width)}{name(w.name)};' for w in base.out_words] + body + ['endmodule'])
    public = lambda n: '\\' + n + ' '
    top = (['module top(' + ', '.join(public(n) for n in base.formal_port_names()) + ');'] +
           [f'  input {span(w.width)}{public(w.name)};' for w in base.in_words] +
           [f'  output {span(w.width)}{public(w.name)};' for w in base.out_words] +
           ['  netx_idioms recovered(' + ', '.join(f'.{name(w.name)}({public(w.name)})' for w in ports) + ');',
            'endmodule'])
    return '\n'.join(modules + ['\n'.join(inner), '\n'.join(top)]) + '\n'


def recover_idioms(session, abc_timeout=60.0, budget_s=600.0, *, deadline_monotonic=None):
    """Match general idioms per output, emit one complete module and prove it."""
    from netx.providers.rtl_artifact import check_artifact
    started = time.monotonic()
    deadline = started + budget_s
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)
    chosen, tried, samples = propose(session, deadline)
    residual_names = [w.name for w in session.base.out_words if w.name not in chosen]
    lut_outputs = [o for o, (c, _, _) in chosen.items() if c.name.startswith('lookup_table/')]
    report = {'recovery_method': 'idioms', 'samples': samples,
              'idioms_recovered_count': len(chosen),
              'residual_output_count': len(residual_names),
              'idiom_outputs': {o: dict(c.describe(), offset=j, inverted=inv) for o, (c, j, inv) in chosen.items()},
              'candidates_tried': tried,
              'residual_outputs': residual_names,
              'proposal_seconds': round(time.monotonic() - started, 3)}
    if lut_outputs:
        report['lookup_table_outputs'] = lut_outputs
        report['semantic_warning'] = (
            f'Proved baseline uses truth-table ROM fallback for outputs {lut_outputs}; '
            'consider lifting word-level/behavioral semantics via check_rtl_rewrite.'
        )
    if not chosen:
        return dict(report, status='unknown', reason='no idiom matched any output on the simulated vectors')
    verilog = emit(session, chosen, include_residual=True)
    if len(verilog.encode('utf-8')) > 2_000_000:
        skeleton = emit(session, chosen, include_residual=False)
        extra = {}
        if len(skeleton.encode('utf-8')) <= 1_500_000:
            extra['idiom_skeleton_verilog'] = skeleton
        return dict(
            report,
            **extra,
            status='unknown',
            abstraction='partial: emitted residual netlist exceeds 2 MB source cap',
            reason=(
                f'recovered {len(chosen)}/{len(session.base.out_words)} outputs as compact idioms, but appending '
                f'{len(residual_names)} raw residual gate cones is {len(verilog.encode("utf-8"))} UTF-8 bytes (>2000000); '
                'read idiom_skeleton_verilog (via read_evidence if compacted) to reuse the recovered outputs directly '
                'and fill in the remaining residual outputs before calling check_artifact'
            ),
        )
    result = check_artifact(session, verilog, abc_timeout=abc_timeout, arithmetic_timeout=0,
                            deadline_monotonic=deadline)
    result.update(report)
    result['abstraction'] = ('complete' if not report['residual_outputs'] else 'partial: residual outputs keep '
                             'their original gate cones')
    return result
