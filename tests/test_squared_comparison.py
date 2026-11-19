from pathlib import Path

from exp.rtl_cost import source_cost
from netx.api.session import Session
from netx.contracts.decomposition import validate
from netx.regress.squared_comparison import propose


def test_squared_comparison_discovers_shared_cuts_from_the_original_graph():
    source = Path(__file__).resolve().parents[1] / 'benchmarks/iccad22/testcase/test28/top_primitive.v'
    graph = Session(str(source)).base
    forms, text, decomposition = propose(graph)
    assert set(forms) == {word.name for word in graph.out_words}
    validate(decomposition)
    entries = decomposition['entries']
    assert sorted(len(item['bits']) for item in entries) == [23] * 3 + [24] * 6
    assert {bit for item in entries for bit in item['bits']} <= set(graph.net_names.values())
    audit = source_cost(text, top='top')
    assert audit['cost'] == 27
    products = [op for op in audit['operations'] if op['operator'] == '*']
    assert len(products) == 12
    assert all(op['width'] == 22 and op['signed'] is False for op in products)
