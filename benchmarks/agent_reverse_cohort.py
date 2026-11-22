"""Merge sharded matched Agent runs (reverse engineering or weighted ECO) into one paired report.

Each shard is an ``agent_only --paired-plan`` output directory. Every planned
trial stays in the denominator: an unfinished or failed trial counts as not
accepted, never as missing. A case is accepted only when the trusted final
grader proved the actual artifact within the case deadline and the artifact
passed the reduction threshold. For ICCAD2022 A, published RTLREX costs come
from the source-verified public contest table and are aligned by case name;
suites without a published reference (EPFL) report no reference column.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ARMS = ('netx', 'pure')
CASES = tuple(f'test{n:02d}' for n in range(1, 31))
SUITES = {'reverse': CASES}


def arm_of(trial):
    return 'pure' if trial['netx_policy'] is None else 'netx'


def tokens(report):
    usage = report.get('usage') or {}
    if not report.get('usage_complete') or not {'input_tokens', 'output_tokens'} <= usage.keys():
        return None, None
    total = usage['input_tokens'] + usage['output_tokens']
    cached = usage.get('cached_input_tokens')
    return total, (None if cached is None else total - cached)


def trial_row(trial, report):
    if report is None:
        return {'status': 'not-run', 'accepted': False, 'workflow_seconds': None, 'cost': None,
                'tokens': None, 'uncached_tokens': None, 'netx_calls': 0, 'lab_calls': 0}
    accepted = bool(report.get('quality_accepted') and report.get('within_case_deadline'))
    total, uncached = tokens(report)
    calls = report.get('calls') or []
    return {'status': report['status'], 'accepted': accepted,
            'workflow_seconds': round(report['seconds'], 3),
            'cost': report.get('cost_audit', {}).get('cost') if accepted else None,
            'patch_size': report.get('cost_audit', {}).get('patch_size') if accepted else None,
            'tokens': total, 'uncached_tokens': uncached,
            'netx_calls': sum(c.get('server') == 'netx' for c in calls),
            'lab_calls': sum(c.get('server') == 'lab' for c in calls),
            'artifact_sha256': report.get('artifact_sha256'),
            'timed_out': report.get('timed_out'), 'transport_abort': report.get('transport_abort')}


def load_shard(directory):
    directory = Path(directory)
    plan = json.loads((directory / 'plan.json').read_text())
    summary = json.loads((directory / 'summary.json').read_text())
    trials = plan['execution_order']
    rows = summary['rows']
    out = []
    for index, trial in enumerate(trials):
        identifier = f'{index:02d}-{trial["suite"]}-{trial["case"]}-{trial["netx_policy"] or "pure"}'
        out.append((trial, index, rows.get(identifier)))
    return out


def merge(shards, reference, suite='reverse'):
    cases = {}
    configuration = set()
    if suite == 'epfl':
        from benchmarks.epfl import CASES as EPFL
        expected = tuple(EPFL)
    elif suite == 'eco2017':
        from benchmarks.iccad2017 import UNITS
        expected = tuple(UNITS)
    else:
        expected = SUITES[suite]
    for shard in shards:
        for trial, position, report in load_shard(shard):
            if trial['suite'] != suite:
                raise ValueError(f'expected only {suite} trials')
            configuration.add((trial['model'], trial['reasoning'], trial['grader']))
            arms = cases.setdefault(trial['case'], {})
            arm = arm_of(trial)
            if arm in arms:
                raise ValueError(f'duplicate {arm} trial for {trial["case"]}')
            arms[arm] = trial_row(trial, report) | {'position_in_pair': None, 'shard_index': position,
                                                    'policy': trial['netx_policy']}
    if set(cases) != set(expected) or any(set(a) != set(ARMS) for a in cases.values()):
        raise ValueError('expected one NetX and one pure trial for each case of the suite')
    if len(configuration) != 1:
        raise ValueError('all trials must share model, reasoning and grader')
    for arms in cases.values():
        first = min(ARMS, key=lambda arm: arms[arm]['shard_index'])
        for arm in ARMS:
            arms[arm]['position_in_pair'] = 0 if arm == first else 1
    rtlrex = ({row['case']: row['rtlrex_typed_source_cost'] for row in reference['ICCAD2022-A']['rows']}
              if reference is not None else {})
    rows = [{'case': case, 'rtlrex_cost': rtlrex.get(case), **{arm: cases[case][arm] for arm in ARMS}}
            for case in expected]
    return {'configuration': dict(zip(('model', 'reasoning', 'grader'), configuration.pop())),
            'rows': rows, 'summary': summarize(rows)}


def total(values):
    values = [v for v in values if v is not None]
    return round(sum(values), 3) if values else 0


def summarize(rows):
    result = {}
    finished = [r for r in rows if all(r[arm]['status'] != 'not-run' for arm in ARMS)]
    for arm in ARMS:
        accepted = [r for r in rows if r[arm]['accepted']]
        result[arm] = {
            'accepted_cases': len(accepted),
            'accepted_cost_sum': sum(r[arm]['cost'] for r in accepted),
            'workflow_seconds': total(r[arm]['workflow_seconds'] for r in finished),
            'tokens_including_cached_input': total(r[arm]['tokens'] for r in finished),
            'uncached_input_plus_output_tokens': total(r[arm]['uncached_tokens'] for r in finished),
            'cases_with_complete_tokens': sum(r[arm]['tokens'] is not None for r in finished),
            'seconds_per_accepted_case': (round(total(r[arm]['workflow_seconds'] for r in finished) / len(accepted), 3)
                                          if accepted else None),
            'rtlrex_cost_on_accepted': sum(r['rtlrex_cost'] or 0 for r in accepted),
            'cases_at_or_below_rtlrex': sum(r['rtlrex_cost'] is not None and r[arm]['cost'] <= r['rtlrex_cost'] for r in accepted),
            'cases_below_rtlrex': sorted(r['case'] for r in accepted
                                         if r['rtlrex_cost'] is not None and r[arm]['cost'] < r['rtlrex_cost']),
            'statuses': {s: sum(r[arm]['status'] == s for r in rows) for s in sorted({r[arm]['status'] for r in rows})},
        }
    joint = [r for r in rows if r['netx']['accepted'] and r['pure']['accepted']]
    both_tokens = [r for r in finished if r['netx']['tokens'] is not None and r['pure']['tokens'] is not None]
    result['joint'] = {
        'accepted_cases': len(joint),
        'cost_sum': {arm: sum(r[arm]['cost'] for r in joint) for arm in ARMS} | {'rtlrex': sum(r['rtlrex_cost'] or 0 for r in joint)},
        'netx_only_accepted': sorted(r['case'] for r in rows if r['netx']['accepted'] and not r['pure']['accepted']),
        'pure_only_accepted': sorted(r['case'] for r in rows if r['pure']['accepted'] and not r['netx']['accepted']),
        'netx_lower_cost': sorted(r['case'] for r in joint if r['netx']['cost'] < r['pure']['cost']),
        'pure_lower_cost': sorted(r['case'] for r in joint if r['pure']['cost'] < r['netx']['cost']),
        'faster_arm': {arm: sum(r[arm]['workflow_seconds'] < r[other]['workflow_seconds'] for r in finished)
                       for arm, other in (('netx', 'pure'), ('pure', 'netx'))},
        'token_matched_cases': len(both_tokens),
        'token_matched_sum': {arm: total(r[arm]['tokens'] for r in both_tokens) for arm in ARMS},
        'uncached_token_matched_sum': {arm: total(r[arm]['uncached_tokens'] for r in both_tokens) for arm in ARMS},
    }
    result['complete'] = len(finished) == len(rows)
    result['finished_pairs'] = len(finished)
    return result


def markdown(report):
    lines = ['| Case | RTLREX | NetX cost | Pure cost | NetX s | Pure s | NetX tokens | Pure tokens | NetX calls |',
             '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    fmt = lambda v: '—' if v is None else (f'{v:,.0f}' if isinstance(v, float) else f'{v:,}')
    for r in report['rows']:
        cost = lambda arm: str(r[arm]['cost']) if r[arm]['accepted'] else r[arm]['status']
        lines.append(f"| {r['case']} | {'—' if r['rtlrex_cost'] is None else r['rtlrex_cost']} | {cost('netx')} | {cost('pure')} | "
                     f"{fmt(r['netx']['workflow_seconds'])} | {fmt(r['pure']['workflow_seconds'])} | "
                     f"{fmt(r['netx']['tokens'])} | {fmt(r['pure']['tokens'])} | {r['netx']['netx_calls']} |")
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('shards', nargs='+')
    parser.add_argument('--reference', default=str(Path(__file__).resolve().parents[1] / 'docs/framework/public-contest-results.json'))
    parser.add_argument('--out', required=True)
    parser.add_argument('--markdown')
    parser.add_argument('--suite', choices=['reverse', 'epfl', 'eco2017'], default='reverse')
    args = parser.parse_args()
    reference = json.loads(Path(args.reference).read_text()) if args.suite == 'reverse' else None
    report = merge(args.shards, reference, args.suite)
    report = {'schema': 'netx.matched-reverse-agent-cohort.v1', 'suite': args.suite, 'sota_claim': False, **report}
    Path(args.out).write_text(json.dumps(report, indent=2) + '\n')
    if args.markdown:
        Path(args.markdown).write_text(markdown(report))
    print(json.dumps(report['summary'], indent=2))


if __name__ == '__main__':
    main()
