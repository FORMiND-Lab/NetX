from fractions import Fraction
from itertools import combinations, permutations

import pytest

from benchmarks.eco_alignment import compare, worst_alignment


@pytest.mark.parametrize('omitted', [0, 1, 2])
def test_worst_alignment_agrees_with_exhaustive_partial_pairing(omitted):
    netx = [1, 2, 2, 7, 10]
    reference = [1, 3, 4, 4, 9]
    count = len(netx)

    def margin(left, right):
        pairs = [(netx[i], reference[j]) for i, j in zip(left, right, strict=True)]
        return sum(Fraction(min(a, b), a) - Fraction(min(a, b), b) for a, b in pairs)

    expected = min(margin(left, right)
                   for n in range(count - omitted, count + 1)
                   for left in combinations(range(count), n)
                   for right in permutations(range(count), n))
    result, indices = worst_alignment(netx, reference, unmatched=omitted)
    left, right = zip(*[(i, j) for i, j in enumerate(indices) if j is not None], strict=True)
    assert len(left) >= count - omitted and len(right) == len(set(right))
    assert result == margin(left, right) == expected
    assert compare(netx, reference, unmatched=omitted)['minimum_score_margin'] == str(expected)


@pytest.mark.parametrize('omitted', [-1, 2, True])
def test_worst_alignment_rejects_invalid_omission_bound(omitted):
    with pytest.raises(ValueError, match='omission limit'):
        worst_alignment([1, 2], [2, 3], unmatched=omitted)
