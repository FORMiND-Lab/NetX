from benchmarks.sota_summary import pairwise


def test_pairwise_scores_only_shared_cases_and_flags_higher_costs():
    result = pairwise({'a': 2, 'b': 4, 'c': 9}, {'a': 2, 'b': 8, 'd': 1})
    assert result['cases'] == 2 and result['netx_lower'] == ['b'] and result['netx_higher'] == []
    assert result['netx_score'] == 2.0 and result['reference_score'] == 1.5
    assert pairwise({'a': 3}, {'a': 2})['netx_higher'] == ['a']


def test_published_claim_holds_on_recorded_results():
    import subprocess, sys, json
    out = subprocess.run([sys.executable, '-m', 'benchmarks.sota_summary'], capture_output=True, text=True, check=True).stdout
    report = json.loads(out)
    assert report['claim']['holds'] is True
    assert all(v['netx'] <= v['published_minimum']
               for v in report['ICCAD2022-A']['cases_without_contest_best'].values())


def test_iccad2017_points_are_recomputed_from_the_recorded_run():
    from benchmarks.sota_summary import iccad2017
    report = iccad2017()
    assert report['valid_units'] == 20
    assert report['claim']['holds'] is True
    # At or below the first-place team's cost on every unit.
    assert report['comparisons']['cada020']['netx_higher'] == []
    assert report['comparisons']['cada081']['netx_higher'] == ['unit11', 'unit6']
