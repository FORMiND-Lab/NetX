import json

import pytest

from benchmarks.agent_reverse_cohort import CASES, markdown, merge


def report(seconds, cost, accepted=True, tokens=(100, 40, 10)):
    total_in, cached, out = tokens
    return {'status': 'proved' if accepted else 'timeout', 'quality_accepted': accepted,
            'within_case_deadline': True, 'seconds': seconds, 'cost_audit': {'cost': cost},
            'usage_complete': True, 'usage': {'input_tokens': total_in, 'cached_input_tokens': cached,
                                              'output_tokens': out},
            'calls': [{'server': 'netx'}, {'server': 'lab'}], 'artifact_sha256': 'a' * 64}


def shard(tmp_path, name, cases, skip=()):
    order, rows = [], {}
    for case in cases:
        for policy in ('reverse-portfolio', None):
            index = len(order)
            order.append({'suite': 'reverse', 'case': case, 'netx_policy': policy, 'grader': 'partitioned',
                          'model': 'm', 'reasoning': 'high'})
            key = f'{index:02d}-reverse-{case}-{policy or "pure"}'
            if (case, policy) in skip:
                continue
            rows[key] = report(10. if policy else 30., 3 if policy else 5, accepted=(case != 'test02' or bool(policy)))
    directory = tmp_path / name
    directory.mkdir()
    (directory / 'plan.json').write_text(json.dumps({'execution_order': order}))
    (directory / 'summary.json').write_text(json.dumps({'rows': rows}))
    return directory


def reference():
    return {'ICCAD2022-A': {'rows': [{'case': c, 'rtlrex_typed_source_cost': 4} for c in CASES]}}


def test_merge_keeps_every_planned_trial(tmp_path):
    shards = [shard(tmp_path, 'a', CASES[:15]), shard(tmp_path, 'b', CASES[15:], skip={('test30', None)})]
    result = merge(shards, reference())
    summary = result['summary']
    assert summary['finished_pairs'] == 29 and not summary['complete']
    assert summary['netx']['accepted_cases'] == 30
    assert summary['pure']['accepted_cases'] == 28  # test02 timed out, test30 not run
    assert summary['pure']['statuses']['not-run'] == 1
    assert summary['joint']['netx_only_accepted'] == ['test02', 'test30']
    assert summary['netx']['cases_below_rtlrex'] == list(CASES)
    assert summary['joint']['token_matched_sum'] == {'netx': 29 * 110, 'pure': 29 * 110}
    assert summary['joint']['uncached_token_matched_sum'] == {'netx': 29 * 70, 'pure': 29 * 70}
    assert result['rows'][0]['netx']['position_in_pair'] == 0
    assert '| test30 | 4 | 3 | not-run |' in markdown(result)


def test_merge_rejects_missing_arm(tmp_path):
    with pytest.raises(ValueError):
        merge([shard(tmp_path, 'a', CASES[:29])], reference())
