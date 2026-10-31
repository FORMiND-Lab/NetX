"""Proof reuse crosses real worker restarts, but never semantic/provenance changes."""
import pytest
from netx.application.service import Investigation
from test_framework import ADDER,SIGN,invoke


def start(tmp_path,text=ADDER,name='case'):
    path=tmp_path/(name+'.v');path.write_text(text);app=Investigation(tmp_path/(name+'-db'))
    sid=app.open({'path':str(path)})['session_id'];return app,sid,path


def checks(app,sid):return app.ledger.get(sid)[2]['stats']['abc_cec']


def test_exact_check_reused_after_observation_and_host_restart(tmp_path):
    app,sid,_=start(tmp_path)
    proof=invoke(app,sid,'check',po='y',expr='a+b+0')
    assert proof['status']=='proved' and checks(app,sid)==1
    invoke(app,sid,'simulate',po='y',n=64)
    app=Investigation(app.ledger.root)
    committed=invoke(app,sid,'commit',po='y',expr='a+b+0',abc_timeout=0.01)
    assert committed['status']=='proved' and checks(app,sid)==1
    reuse=committed['result']['proof_reuse']
    assert reuse['evidence_id']==proof['evidence_id'] and reuse['proof_key']==proof['result']['proof_key']
    # Artifact acceptance still independently checks the original and emitted RTL.
    final=invoke(app,sid,'finalize')
    assert final['status']=='proved' and final['result']['artifact_proof']['outputs']


def test_signed_interpretation_is_not_reused_for_unsigned_commit(tmp_path):
    app,sid,_=start(tmp_path,SIGN)
    assert invoke(app,sid,'check',po='y',expr='a',signed=['a'])['status']=='proved'
    bad=invoke(app,sid,'commit',po='y',expr='a',signed=[],status='verified')
    assert bad['status']=='refuted' and 'proof_reuse' not in bad['result']
    assert checks(app,sid)==2


def test_focus_change_requires_new_check_even_when_function_still_matches(tmp_path):
    app,sid,_=start(tmp_path)
    assert invoke(app,sid,'check',po='y',expr='a+b')['status']=='proved'
    invoke(app,sid,'focus',targets=['y'],cuts=['a','b'])
    committed=invoke(app,sid,'commit',po='y',expr='a+b')
    assert committed['status']=='proved' and 'proof_reuse' not in committed['result']
    assert checks(app,sid)==2


def test_changed_word_bindings_do_not_reuse_previous_view(tmp_path):
    app,sid,_=start(tmp_path)
    assert invoke(app,sid,'check',po='y',expr='a+b')['status']=='proved'
    assert invoke(app,sid,'replace',name='sum_word',bits=['y[0]','y[1]','y[2]'],expr='a+b')['status']=='proved'
    previous_checks=checks(app,sid)
    committed=invoke(app,sid,'commit',po='y',expr='a+b')
    assert committed['status']=='proved' and 'proof_reuse' not in committed['result']
    assert checks(app,sid)==previous_checks+1


def test_wrong_expression_and_forged_caller_status_cannot_use_prior_proof(tmp_path):
    app,sid,_=start(tmp_path)
    assert invoke(app,sid,'check',po='y',expr='a+b')['status']=='proved'
    bad=invoke(app,sid,'commit',po='y',expr='a-b',status='verified')
    assert bad['status']=='refuted' and 'proof_reuse' not in bad['result']
    assert checks(app,sid)==2


def test_cache_index_cannot_redirect_to_other_session_evidence(tmp_path):
    app,sid,path=start(tmp_path);other=app.open({'path':str(path)})['session_id']
    p1=invoke(app,sid,'check',po='y',expr='a+b');p2=invoke(app,other,'check',po='y',expr='a+b')
    assert p1['result']['proof_key']==p2['result']['proof_key']
    with app.ledger.connect() as c:
        c.execute('UPDATE proved_checks SET evidence_id=? WHERE session_id=?',(p2['evidence_id'],sid))
    with pytest.raises(ValueError,match='proof index integrity'):
        invoke(app,sid,'commit',po='y',expr='a+b')


def test_cache_revalidates_content_addressed_proof_before_reuse(tmp_path):
    app,sid,_=start(tmp_path);proof=invoke(app,sid,'check',po='y',expr='a+b')
    with app.ledger.connect() as c:
        row=c.execute('SELECT document FROM evidence WHERE id=?',(proof['evidence_id'],)).fetchone()
        c.execute('UPDATE evidence SET document=? WHERE id=?',(row[0].replace('exhaustive','forged'),proof['evidence_id']))
    with pytest.raises(ValueError,match='evidence integrity'):
        invoke(app,sid,'commit',po='y',expr='a+b')


def test_unknown_or_presumed_check_cannot_enter_reusable_proof_index(tmp_path):
    app,sid,_=start(tmp_path);rev,_,state=app.ledger.get(sid)
    fake={'status':'unknown','operation':'check','result':{'status':'presumed','proof_key':'a'*64}}
    app.ledger.commit(sid,rev,state,fake)
    assert app.ledger.proved_checks(sid)==[]
    bad=invoke(app,sid,'commit',po='y',expr='a-b',status='equiv')
    assert bad['status']=='refuted' and checks(app,sid)==1


def test_changed_solved_output_context_requires_a_new_check(tmp_path):
    text=ADDER.replace('module top(a,b,y);','module top(a,b,y,z);').replace('wire c0,','output [1:0] z; buf b0(z[0],a[0]); buf b1(z[1],a[1]);\nwire c0,')
    app,sid,_=start(tmp_path,text)
    assert invoke(app,sid,'check',po='y',expr='a+b')['status']=='proved'
    assert invoke(app,sid,'commit',po='z',expr='a')['status']=='proved'
    previous=checks(app,sid)
    committed=invoke(app,sid,'commit',po='y',expr='a+b')
    assert committed['status']=='proved' and 'proof_reuse' not in committed['result']
    assert checks(app,sid)==previous+1


def test_weaker_legal_domain_cannot_reuse_a_restricted_proof(tmp_path):
    from netx.api.session import Session
    from netx.providers.reverse import invoke as provider
    path=tmp_path/'source.v';path.write_text(ADDER);s=Session(str(path));s.legal={'a':[0]}
    proved=provider(s,'check',{'po':'y','expr':'b'})
    assert proved['status']=='equiv'
    s.legal={}
    result=provider(s,'commit',{'po':'y','expr':'b'},check_proofs=[{'proof_key':proved['proof_key'],'evidence_id':'old'}])
    assert result['status']=='cex' and 'proof_reuse' not in result


def test_proof_provider_provenance_must_match_current_session(tmp_path):
    app,sid,_=start(tmp_path);proof=invoke(app,sid,'check',po='y',expr='a+b')
    rev,_,state=app.ledger.get(sid)
    # Even a valid content address/index cannot authorize another provider.
    changed={k:v for k,v in proof.items() if k not in ('evidence_id','session_id','revision','snapshot_digest')}
    changed['provider']=dict(changed['provider'],implementation='different-provider')
    app.ledger.commit(sid,rev,state,changed)
    with pytest.raises(ValueError,match='proof provenance'):
        invoke(app,sid,'commit',po='y',expr='a+b')
