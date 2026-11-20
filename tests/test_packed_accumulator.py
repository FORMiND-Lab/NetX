from hashlib import sha256
from itertools import permutations
import json

import pytest

from benchmarks.pa30_packed_accumulator import (
    _TERMS,
    _candidate_orders,
    _partial_products,
    _prove_digit,
    _rewrite,
)
from benchmarks.public_artifacts import FRAMEWORK


def test_packing_density_minimizes_partial_products_for_mixed_widths():
    terms = _TERMS[-4:]
    orders = [order for window, order in _candidate_orders(4) if window == terms]
    assert min(map(_partial_products, orders)) == min(map(_partial_products, permutations(terms)))

    full_orders = [order for _, order in _candidate_orders(len(_TERMS))]
    assert len(set(full_orders)) == len(full_orders) == 25
    assert {_partial_products(order) for order in full_orders[1:]} == {3525}


def test_permuted_packing_proves_and_preserves_input_coefficient_pairs():
    reference = (FRAMEWORK / 'artifacts/iccad2022-a/test24.v').read_text()
    report = json.loads((FRAMEWORK / 'reverse-packed-accumulator-results.json').read_bytes())
    for row in report['candidates']:
        terms = tuple(tuple(term) for term in row['terms'])
        assert sha256(_rewrite(reference, terms).encode()).hexdigest() == row['candidate_sha256']

    terms = _TERMS
    order = next(order for window, order in _candidate_orders(len(terms)) if window == terms and order != terms)
    candidate = _rewrite(reference, terms, order)
    assert _prove_digit(candidate, reference, terms, order)['radix_bits'] == 29
    with pytest.raises(ValueError, match='reconstruct the exact reference'):
        _prove_digit(candidate, reference, terms)

    (left, a), (right, b), *tail = order
    mismatched = ((left, b), (right, a), *tail)
    with pytest.raises(ValueError, match='preserve every input and coefficient pair'):
        _rewrite(reference, terms, mismatched)
