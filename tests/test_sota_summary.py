from benchmarks.sota_summary import pairwise


def test_pairwise_scores_only_shared_cases_and_flags_higher_costs():
    result = pairwise({'a': 2, 'b': 4, 'c': 9}, {'a': 2, 'b': 8, 'd': 1})
    assert result['cases'] == 2 and result['netx_lower'] == ['b'] and result['netx_higher'] == []
    assert result['netx_score'] == 2.0 and result['reference_score'] == 1.5
    assert pairwise({'a': 3}, {'a': 2})['netx_higher'] == ['a']
