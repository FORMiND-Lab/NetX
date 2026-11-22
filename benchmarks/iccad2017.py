"""ICCAD 2017 CAD Contest Problem A (resource-aware patch generation) runner and grader.

`run` solves one unit through the ordinary NetX application (task
``eco-weighted``) and writes the contest outputs: ``patch.v`` (module
``patch``) and ``out.v`` (F.v with one ``patch`` instance driving every
target). `grade` checks those files independently of NetX's solver: Yosys
lowers out.v+patch.v and G.v to AIGER and ABC ``cec`` matches outputs by name.
It also recomputes the contest metrics: resource cost (weight sum of the
distinct F signals the patch reads) and patch size (gate count). `compare`
ranks NetX against the organizer's published top-three table with the contest
rules (cost, then patch size, then runtime).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

UNITS = [f'unit{i}' for i in range(1, 21)]
LIMIT = 1800.0
GATES = ('and', 'or', 'nand', 'nor', 'xor', 'xnor', 'not', 'buf')
RANK_SCORES = (10, 7, 5, 4, 3, 2)
YOSYS = os.environ.get('NETX_YOSYS', 'yosys')
ABC = os.environ.get('NETX_ABC', 'yosys-abc')


def weights(unit):
    table = {}
    for line in (Path(unit) / 'weight.txt').read_text().splitlines():
        parts = line.split()
        if len(parts) == 2:
            table[parts[0]] = int(parts[1])
    return table


def targets(unit):
    return sorted(set(re.findall(r'\bt_\d+\b', (Path(unit) / 'F.v').read_text())), key=lambda t: int(t[2:]))


def emit(patches, target_names):
    """One `patch` module: outputs drive the targets, inputs are distinct F signals."""
    support = list(dict.fromkeys(s for t in target_names for s in patches[t]['support']))
    ins = {s: f'i{k}' for k, s in enumerate(support)}
    outs = {t: f'o{k}' for k, t in enumerate(target_names)}
    lines, body = [], []
    for t in target_names:
        p = patches[t]
        local = {}
        ref = lambda x: local.get(x, ins.get(x, x))
        if not p['ops']:
            if p['kind'] == 'const':
                body.append(f"  assign {outs[t]} = 1'b{p['const']};")
            elif p['kind'] == 'wire' and p['support']:
                body.append(f"  buf ({outs[t]}, {ins[p['support'][0]]});")
            else:
                raise ValueError(f'unsupported patch kind for {t}: {p["kind"]}')
            continue
        for k, (_kind, _ins, out) in enumerate(p['ops']):
            local[out] = outs[t] if k == len(p['ops']) - 1 else f'n_{outs[t]}_{k}'
        for kind, args, out in p['ops']:
            if kind not in GATES:
                raise ValueError(f'unsupported gate {kind}')
            if local[out] != outs[t]:
                body.append(f'  wire {local[out]};')
            body.append(f"  {kind} ({local[out]}, {', '.join(ref(a) for a in args)});")
    ports = list(outs.values()) + list(ins.values())
    lines.append(f"module patch ({', '.join(ports)});")
    lines += [f'  output {o};' for o in outs.values()] + [f'  input {i};' for i in ins.values()]
    lines += body + ['endmodule']
    connections = [f'.{outs[t]}({t})' for t in target_names] + [f'.{ins[s]}({s})' for s in support]
    return '\n'.join(lines) + '\n', f"patch p0 ({', '.join(connections)});"


def splice(f_text, instance):
    position = f_text.rindex('endmodule')
    return f_text[:position] + instance + '\n' + f_text[position:]


def grade(unit, patch_v, out_v, timeout=600.0):
    unit = Path(unit)
    gates = len(re.findall(r'^\s*(?:' + '|'.join(GATES) + r')\b', patch_v, re.M))
    ins = re.findall(r'\.(i\d+)\(([^)]+)\)', out_v[out_v.rindex('patch p0'):])
    table = weights(unit)
    missing = [s for _, s in ins if s.strip() not in table]
    cost = sum(table.get(s.strip(), 0) for _, s in ins)
    with tempfile.TemporaryDirectory(prefix='netx-iccad17-') as directory:
        root = Path(directory)
        (root / 'patch.v').write_text(patch_v)
        (root / 'out.v').write_text(out_v)
        (root / 'G.v').write_text((unit / 'G.v').read_text())
        lower = lambda files, aig: subprocess.run(
            [YOSYS, '-Q', '-q', '-p', f'read_verilog {files}; hierarchy -check -top top; flatten; proc; '
             f'opt_clean; aigmap; write_aiger -symbols {aig}'],
            cwd=root, capture_output=True, text=True, timeout=timeout)
        a, b = lower('out.v patch.v', 'impl.aig'), lower('G.v', 'gold.aig')
        if a.returncode or b.returncode:
            return {'status': 'invalid', 'reason': (a.stderr + b.stderr)[-1500:]}
        done = subprocess.run([ABC, '-c', 'cec gold.aig impl.aig'], cwd=root, capture_output=True,
                              text=True, timeout=timeout)
    verdict = (done.stdout + done.stderr).strip().splitlines()[-1:] or ['']
    status = 'equivalent' if 'Networks are equivalent' in verdict[0] else (
        'not-equivalent' if 'NOT EQUIVALENT' in verdict[0].upper() else 'unknown')
    if missing:
        # Nets absent from weight.txt have infinite weight (W:INF): not legal base nodes.
        status = 'illegal-support'
    return {'status': status, 'verdict': verdict[0][:300], 'resource_cost': cost, 'patch_size': gates,
            'support': [s.strip() for _, s in ins], 'unweighted_support': missing}


def run(unit, out, limit=LIMIT, strategy='sequential'):
    from netx.application.service import Investigation
    unit, out = Path(unit).resolve(), Path(out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    app = Investigation(out / 'workspace')
    opened = app.open({'path': str(unit / 'F.v'), 'task': 'eco-weighted', 'golden': str(unit / 'G.v'),
                       'weights': str(unit / 'weight.txt')}, timeout=60)
    left = limit - (time.monotonic() - started) - 60
    # The solver keeps ~3 minutes for its final CEC, the patch minimizer and the grade.
    arguments = {'budget_s': max(1., min(1800., left - 180)), 'strategy': strategy}
    record = app.call({'session_id': opened['session_id'], 'operation': 'solve',
                       'arguments': arguments, 'timeout': max(1., left)})
    if record.get('result', {}).get('omitted'):
        record = app.ledger.evidence(record['evidence_id'])
    seconds = time.monotonic() - started
    report = {'unit': unit.name, 'netx_status': record['status'], 'solver_seconds': round(seconds, 3),
              'evidence_id': record.get('evidence_id'), 'strategy': strategy}
    result = record.get('result', {})
    report['solver'] = {k: result.get(k) for k in ('strategy', 'orders_tried', 'order_costs', 'order',
                                                   'improvement_passes') if k in result}
    if result.get('cec') == 'equiv' and result.get('patches'):
        names = targets(unit)
        patch_v, instance = emit(result['patches'], names)
        out_v = splice((unit / 'F.v').read_text(), instance)
        (out / 'patch.v').write_text(patch_v)
        (out / 'out.v').write_text(out_v)
        report['solver_resource_cost'] = sum(p.get('resource_cost', 0) for p in result['patches'].values())
        report['support_proven_optimal'] = result.get('proven_optimal')
        # The contest times the contestant's program only, so this first,
        # purely evaluative grade is excluded from solver_seconds. The check of
        # the minimized patch decides what is submitted and stays counted.
        g0 = time.monotonic(); report['grade'] = grade(unit, patch_v, out_v); grading = time.monotonic() - g0
        # Same support, fewer gates: keep it only if the independent grade still proves it.
        from netx.eco.patch_minimize import minimize_patch_module
        smaller, report['patch_minimization'] = minimize_patch_module(patch_v)
        if smaller != patch_v and time.monotonic() - started < limit - 30:
            check = grade(unit, smaller, out_v)
            report['patch_minimization']['grade'] = check
            if (check['status'] == 'equivalent' and check['resource_cost'] == report['grade']['resource_cost']
                    and check['patch_size'] < report['grade']['patch_size']):
                patch_v, report['grade'] = smaller, check
                (out / 'patch.v').write_text(patch_v)
        seconds = time.monotonic() - started - grading
        report['solver_seconds'] = round(seconds, 3)
        report['grading_seconds'] = round(grading, 3)
    else:
        report['reason'] = str(result.get('reason') or record.get('reason'))[:1000]
    report['within_limit'] = seconds <= limit
    (out / 'report.json').write_text(json.dumps(report, indent=1))
    return report


def compare(run_dir, official):
    """Rank NetX among the published top three per unit with the contest rules."""
    doc = json.loads(Path(official).read_text())
    rows, total = [], {'netx': 0, **{t: 0 for t in doc['teams']}}
    for k, unit in enumerate(doc['units']):
        path = Path(run_dir) / unit / 'report.json'
        r = json.loads(path.read_text()) if path.exists() else {}
        g = r.get('grade') or {}
        ok = g.get('status') == 'equivalent' and r.get('within_limit')
        entries = [('netx', (g['resource_cost'], g['patch_size'], r['solver_seconds']))] if ok else []
        for team, data in doc['teams'].items():
            if data['cost'][k] is not None:
                entries.append((team, (data['cost'][k], data['patch_size'][k], data['seconds'][k])))
        entries.sort(key=lambda e: e[1])
        scores = {name: (RANK_SCORES[i] if i < len(RANK_SCORES) else 1) for i, (name, _) in enumerate(entries)}
        for name in total:
            total[name] += scores.get(name, 0)
        best = min((e[1][0] for e in entries if e[0] != 'netx'), default=None)
        rows.append({'unit': unit, 'netx_cost': g.get('resource_cost') if ok else None,
                     'netx_patch_size': g.get('patch_size') if ok else None,
                     'netx_seconds': r.get('solver_seconds'), 'netx_valid': bool(ok),
                     'best_top3_cost': best, 'rank_among_top3_and_netx': [e[0] for e in entries],
                     'netx_points': scores.get('netx', 0)})
    return {'scope': 'NetX inserted into the published top-three per-unit table; other teams omitted, so '
                     'points are relative to these four entries, not the official 14-team scores.',
            'points': total, 'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    r = sub.add_parser('run'); r.add_argument('unit'); r.add_argument('--out', required=True)
    r.add_argument('--limit', type=float, default=LIMIT)
    r.add_argument('--strategy', choices=('sequential', 'joint', 'best'), default='sequential')
    c = sub.add_parser('compare'); c.add_argument('run_dir'); c.add_argument('--out')
    c.add_argument('--official', default=str(Path(__file__).resolve().parents[1]
                                             / 'docs/framework/literature/iccad2017-a-final.json'))
    args = parser.parse_args()
    if args.command == 'run':
        print(json.dumps(run(args.unit, args.out, args.limit, args.strategy), indent=1))
    else:
        report = compare(args.run_dir, args.official)
        if args.out:
            Path(args.out).write_text(json.dumps(report, indent=1))
        print(json.dumps(report['points']))


if __name__ == '__main__':
    main()
