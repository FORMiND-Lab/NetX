import json

from benchmarks.epfl import CASES, summarize


def write(root, case, record, fields=None, seconds=1.0):
    d = root / case
    d.mkdir(parents=True)
    (d / 'portfolio.json').write_text(json.dumps(record))
    (d / 'seconds').write_text(str(seconds))
    if fields is not None:
        (d / 'evidence-fields.json').write_text(json.dumps(fields))


def test_summary_counts_partial_and_compacted_idiom_results_honestly(tmp_path):
    proved = {'status': 'proved', 'result': {'portfolio': {'selected_strategy': 'idioms', 'strategy_trials': []},
                                              'residual_outputs': [], 'idiom_outputs': {'y': {'idiom': 'decode'}},
                                              'rtl_cost_audit': {'candidate_cost': 4}, 'artifact_proof': {'artifact_sha256': 'a'}}}
    compact = {'status': 'proved', 'result': {'omitted': True, 'selected_strategy': 'idioms', 'candidate_cost': 9}}
    write(tmp_path, 'dec', proved)
    write(tmp_path, 'i2c', compact, {'residual_outputs': ['x', 'z'], 'idiom_outputs': {}, 'abstraction': 'partial'})
    write(tmp_path, 'ctrl', compact)  # compacted without fields: residual unknown, never counted complete
    write(tmp_path, 'adder', {'status': 'unknown', 'result': {}})
    report = summarize(tmp_path)
    rows = {r['case']: r for r in report['rows']}
    assert report['cases'] == len(CASES) and report['proved'] == 3
    assert report['complete_abstraction'] == 1
    assert rows['i2c']['residual_outputs'] == 2 and rows['i2c']['source_cost'] == 9
    assert rows['ctrl']['residual_outputs'] is None and rows['bar']['status'] == 'missing'
