from pathlib import Path
from time import monotonic

from exp.rtl_cost import source_cost
from netx.api.session import Session
from netx.contracts.decomposition import validate
from netx.regress.weighted_accumulator import propose

CASE = Path(__file__).parents[1] / 'benchmarks' / 'iccad22' / 'testcase' / 'test24' / 'top_primitive.v'


def test_weighted_accumulator_shares_opposite_coefficients_and_keeps_physical_cuts():
    graph = Session(str(CASE)).base
    outputs, text, spec = propose(graph, monotonic()+10.)
    assert set(outputs) == {w.name for w in graph.out_words}
    assert source_cost(text, top='top')['cost'] == 86
    entries = validate(spec)['entries']
    assert len(entries) == 28
    assert entries[-1]['bits'] == [graph.net_names[bit] for bit in graph.out_words[0].bits]
    assert len({bit for e in entries for bit in e['bits']}) == 488
