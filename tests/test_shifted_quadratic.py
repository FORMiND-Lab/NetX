import itertools
import pytest
from netx.regress.shifted import fit
from netx.api.exprparse import parse_expr
from netx.expr.ast import evaluate

@pytest.mark.parametrize('shift',[0,1,2])
@pytest.mark.parametrize('signed',[(),('a',),('a','b')])
@pytest.mark.parametrize('constant',[-17,3,257])
def test_exhaustive_signed_modular_quadratics_and_remainders(shift,signed,constant):
    widths={'a':5,'b':5};vectors=[{'a':a,'b':b} for a,b in itertools.product(range(32),repeat=2)]
    def oracle(envs):
        out=[]
        for e in envs:
            a=e.get('a',0);b=e.get('b',0)
            if 'a' in signed and a>=16:a-=32
            if 'b' in signed and b>=16:b-=32
            out.append(((2*a*a-3*a*b+5*a-2*b+constant)>>shift)%4096)
        return out
    r=fit(oracle,widths,12,['a','b'],vectors,signed=signed,max_shift=3,coefficient_bound=8)
    assert r['status']=='candidate' and r['candidates']
    for candidate in r['candidates']:
        expr=parse_expr(candidate['expr'],widths)
        assert [evaluate(expr,e)%4096 for e in vectors]==oracle(vectors)
    assert any(c['shift']==shift for c in r['candidates'])

def test_hidden_remainder_is_identified_without_enumeration():
    vs=[{'a':a} for a in range(256)]
    r=fit(lambda es:[(e.get('a',0)+19)>>5 for e in es],{'a':8},10,['a'],vs,max_shift=5)
    c=next(c for c in r['candidates'] if c['shift']==5)
    assert c['constant']==19 and c['constant_remainder_interval']==[19,19]

def test_omitted_word_varies_in_validation_and_rejects_fit():
    vs=[{'a':a,'b':b} for a,b in itertools.product(range(16),repeat=2)]
    r=fit(lambda es:[(e.get('a',0)+e.get('b',0))%256 for e in es],{'a':4,'b':4},8,['a'],vs,max_shift=2)
    assert r['status']=='unknown' and not r['candidates']

def test_wrong_signed_interpretation_does_not_fit():
    vs=[{'a':a} for a in range(32)]
    oracle=lambda es:[((e.get('a',0) if e.get('a',0)<16 else e.get('a',0)-32)>>1)%256 for e in es]
    assert not fit(oracle,{'a':5},8,['a'],vs,max_shift=2)['candidates']
    assert fit(oracle,{'a':5},8,['a'],vs,max_shift=2,signed=['a'])['candidates']

def test_finite_samples_can_miss_a_counterexample_and_never_become_proof():
    oracle=lambda es:[int(e.get('a',0)==255) for e in es]
    r=fit(oracle,{'a':8},8,['a'],[{'a':0}]*16,max_shift=3)
    assert r['status']=='candidate'
    e=parse_expr(r['candidates'][0]['expr'],{'a':8})
    assert evaluate(e,{'a':255})!=oracle([{'a':255}])[0]

def test_budget_refuses_before_any_oracle_call():
    def unexpected(es):raise AssertionError('oracle must not run')
    with pytest.raises(ValueError,match='budget'):
        fit(unexpected,{'a':8},8,['a'],[{'a':0}]*4,max_shift=3,max_probes=1)

@pytest.mark.parametrize('kwargs',[{'names':[]},{'names':['a','a']},{'max_shift':33},{'coefficient_bound':0},{'signed':['unknown']},{'validation':[{'a':256}]}])
def test_reject_bad_parameters(kwargs):
    opts=dict(widths={'a':8},output_width=8,names=['a'],validation=[{'a':0}]);opts.update(kwargs)
    with pytest.raises(ValueError):fit(lambda es:[0]*len(es),**opts)

def test_macro_is_sampled_candidate_then_requires_actual_proof(tmp_path):
    from netx.application.service import Investigation
    from netx.domain.identity import digest
    path=tmp_path/'top.v';path.write_text('module top(a,y);input [3:0] a;output [2:0] y;assign y=a[3:1];endmodule')
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(path)})['session_id']
    schemas=app.operations(sid);assert 'probe_shifted_quadratic' in schemas
    candidate=app.call({'session_id':sid,'operation':'probe_shifted_quadratic','arguments':{'po':'y','n_check':64}})
    assert candidate['status']=='candidate' and candidate['result']['status']=='candidate'
    state=app.ledger.get(sid)[2];assert not state['solved'] and not state['entries']
    expr=candidate['result']['candidates'][0]['expr']
    record=app.call({'session_id':sid,'operation':'check','arguments':{'po':'y','expr':expr}})
    assert record['status']=='proved'
    assert digest({k:v for k,v in record.items() if k!='evidence_id'})==record['evidence_id']
    assert not app.ledger.get(sid)[2]['solved']


def test_large_automatic_support_is_unsupported_before_sampling():
    from types import SimpleNamespace
    from netx.api.macros import probe_shifted_quadratic
    class Session:
        def _po(self,name):return SimpleNamespace(width=16)
        def _fixed_norm(self,fixed):return {}
        def _support(self,word):return [SimpleNamespace(name='x'+str(i)) for i in range(33)]
        def _full_envs(self,*a,**k):raise AssertionError('must not sample outside support bound')
    r=probe_shifted_quadratic(Session(),'y')
    assert r['status']=='unsupported' and r['support_words']==33


def test_full_input_probe_finds_a_real_shift_and_skips_unshifted_affine_words(tmp_path):
    from netx.expr.ast import Shr
    from netx.regress.shifted import full_input_shifted_hypothesis
    from netx.verify.rtl_text import lower_text

    source = """
        module top(input [15:0] a, b, output [24:0] y);
          wire [24:0] sum = a + b;
          assign y = sum >> 3;
        endmodule
    """
    graph = lower_text(source, tmp_path / 'shifted.aig', 10.)
    shifted = full_input_shifted_hypothesis(graph)
    assert isinstance(shifted, Shr) and shifted.k == 3
    for a, b in itertools.product((0, 1, 7, 8, 255, 65535), repeat=2):
        assert evaluate(shifted, {'a': a, 'b': b}) == (a + b) >> 3

    unshifted = lower_text(source.replace('sum >> 3', 'sum'), tmp_path / 'plain.aig', 10.)
    assert full_input_shifted_hypothesis(unshifted) is None
