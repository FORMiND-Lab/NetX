from itertools import product
import pytest
from netx.eco.partial_truth import infer,completions,reduce_variables


def test_every_three_variable_function_is_recovered_from_all_assignments():
    values={10:0b10101010,20:0b11001100,30:0b11110000}
    for table in range(256):
        options,truncated=infer([30,10,20],values,255,table,255,16)
        assert options and not truncated
        assert len(options)==1 and options[0]['signature']==table
        variables,reduced=options[0]['variables'],options[0]['table']
        for assignment in range(8):
            index=sum(((assignment>>([10,20,30].index(v)))&1)<<i for i,v in enumerate(variables))
            assert reduced>>index&1==table>>assignment&1


def test_conflicting_class_rejects_and_missing_classes_stay_explicit_completions():
    options,_=infer([0],{0:0},3,1,3,16);assert not options
    tables,truncated=completions(3,1,2,3)
    assert len(tables)==3 and truncated and all(t&1 and not t&2 for t in tables)


def test_duplicate_variables_and_nonessential_leaves_are_removed():
    options,_=infer([7,7],{7:0b10},3,2,3)
    assert options[0]['variables']==(7,) and options[0]['table']==2
    assert reduce_variables([1,2,3],0b10101010)==((1,),2)


@pytest.mark.parametrize('args',[(4,0,0,1),(2,1,1,1),(2,0,0,0)])
def test_invalid_truth_bounds(args):
    with pytest.raises(ValueError):completions(*args)
