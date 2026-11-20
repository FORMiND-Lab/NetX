import pytest

from benchmarks.installed_contest_audit import _compare_reference


@pytest.mark.parametrize(
    ('suite', 'cost_key', 'points', 'expected'),
    [
        ('reverse', 'rtlrex_typed_source_cost', 100, {'netx': '180', 'reference': '500/3'}),
        ('eco2021', 'functionaleco_cost', 1, {'netx': '9/5', 'reference': '5/3'}),
    ],
)
def test_normalization_uses_the_smaller_cost_per_case(suite, cost_key, points, expected):
    baseline = {
        'reference': 'comparison arm',
        'reference_revision': 'frozen',
        'metric': 'cost',
        'proved_cases_each': 2,
        'rows': [
            {'case': 'case_a', cost_key: 3},
            {'case': 'case_b', cost_key: 4},
        ],
    }
    measured = [
        {'case': 'case_a', 'host_grade': {'cost': 2}},
        {'case': 'case_b', 'host_grade': {'cost': 5}},
    ]

    comparison = _compare_reference(suite, measured, baseline)

    assert comparison['netx_cost'] == comparison['reference_cost'] == 7
    assert comparison['points_per_case'] == points
    assert comparison['pair_normalized_score'] == expected
