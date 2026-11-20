from pathlib import Path
from itertools import combinations, product
import asyncio,copy,hashlib,json,os,subprocess,sys
import pytest
from netx.circuit.netlist import Word
from netx.eco.word_rewire import word_domains,profiles,patterns,propose
from netx.eco.iccad21 import Case2021
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case,MUX_A,MUX_B,open_app


def test_signature_index_preserves_exact_binary_matches():
    import random
    from netx.eco.joint_resubstitution import _FAMILY
    from netx.eco.word_rewire import _binary_signature_matches

    rng = random.Random(814)
    mask = 0b111111
    for _ in range(24):
        support = rng.sample(range(100), 14)
        columns = [0, mask, 0b001010, 0b001010, 0b110101]
        columns.extend(rng.getrandbits(6) for _ in range(len(support) - len(columns)))
        values = dict(zip(support, columns, strict=True))
        wanted = set(rng.sample(range(mask + 1), 13)) | {0, mask}
        expected = set()
        for x, y in combinations(support, 2):
            for kind, invert_x, invert_y in _FAMILY:
                left = values[x] ^ (mask if invert_x else 0)
                right = values[y] ^ (mask if invert_y else 0)
                if kind in ('and', 'nand'):
                    result = left & right
                elif kind in ('or', 'nor'):
                    result = left | right
                else:
                    result = left ^ right
                if kind in ('nand', 'nor', 'xnor'):
                    result ^= mask
                if result in wanted:
                    expected.add((result, ('binary', kind, x, y, invert_x, invert_y)))
        actual = list(_binary_signature_matches(support, values, wanted, mask, lambda: None))
        assert len(actual) == len(expected)
        assert set(actual) == expected


def encoder(width,reverse=False,stem='bits',out='address'):
    k=(width-1).bit_length();signals=[];body=[]
    for i in range(width):
        rest=list(range(i+1,width)) if reverse else list(range(i))
        h='hit'+str(i);signals.append(h)
        if rest:
            block='blocked'+str(i);take='take'+str(i);signals.extend([block,take]);body += ['or('+block+','+','.join(stem+f'[{j}]' for j in rest)+');','not('+take+','+block+');','and('+h+','+stem+f'[{i}],'+take+');']
        else:body.append('buf('+h+','+stem+f'[{i}]);')
    for j in range(k):body.append('or('+out+f'[{j}],'+','.join('hit'+str(i) for i in range(width) if i>>j&1)+');')
    body.append('or(flag,'+','.join(stem+f'[{i}]' for i in range(width))+');')
    return f'module top({stem},{out},flag);input [{width-1}:0] {stem};output [{k-1}:0] {out};output flag;wire '+','.join(signals)+';'+''.join(body)+'endmodule'


@pytest.mark.parametrize('width',[1,3,4,8,16,24])
def test_word_domains_are_total_bijections_with_explicit_phases(width):
    ds=word_domains(width);assert len(ds)==len({(p,i) for _,p,i in ds})
    assert all(sorted(p)==list(range(width)) and type(inv) is bool for _,p,inv in ds)
    if width>1:assert any(p==tuple(reversed(range(width))) and not inv for _,p,inv in ds)


def test_whole_word_profiles_and_equal_width_swaps_preserve_original_pi_sources():
    ws=[Word('aa',[2,5,7,8],True),Word('zz',[11,13,17,19],True),Word('enable',[23],True)];ps,truncated=profiles(ws,128);known={n for w in ws for n in w.bits}
    assert not truncated and ps[0]['mapping']=={} and any(p['label'].startswith('swap-words') for p in ps)
    for p in ps:
        full={n:p['mapping'].get(n,(n,False))[0] for n in known};assert set(full.values())==known
    assert profiles(ws,1)[1] is True


def test_structured_patterns_cover_zero_one_and_each_onehot_onecold_with_reproducible_digest():
    ws=[Word('renamed',list(range(8)),True)];a,meta=patterns(ws,256)
    assert patterns(ws,256)==(a,meta)
    values={r['renamed'] for r in a};assert {0,255}|{1<<i for i in range(8)}|{255^(1<<i) for i in range(8)}<=values
    tiny,_=patterns([Word('one',[0],True)],128);assert len(tiny)==128 and {x['one'] for x in tiny}=={0,1}


@pytest.mark.parametrize('width,stem,out',[(4,'payload','code'),(8,'q7','destination'),(16,'renamed_bus','answer')])
def test_renamed_priority_encoders_reuse_word_direction_with_proved_actual_patches(tmp_path,width,stem,out):
    c=case(tmp_path,encoder(width,False,stem,out),encoder(width,True,stem,out));r=propose(c,budget_s=20.,max_profiles=32,patterns_count=512)
    assert r['status']=='candidate' and not r['proof_admission'],r
    good=[p for p in r['candidates'] if prove(c,p['patch_v'],5.)['status']=='proved'];assert good,r
    assert min(p['cost'] for p in good)<=width+2*(width-1).bit_length()+1
    assert any(p['input_profile']['words'].get(stem,{}).get('permutation')==list(reversed(range(width))) for p in good)
    assert all(p['sampled_all_outputs_match'] and not p['whole_artifact_proved'] for p in r['candidates'])


def test_word_swaps_on_scalar_inputs_are_applied_with_original_pi_old_values(tmp_path):
    c=case(tmp_path,MUX_A,MUX_B);r=propose(c,budget_s=10.,patterns_count=256,max_profiles=32)
    assert r['status']=='candidate',r
    good=[p for p in r['candidates'] if p['cost']<=2 and prove(c,p['patch_v'],5.)['status']=='proved'];assert good,r


def test_initially_equal_extra_output_remains_in_actual_resimulation_and_full_proof(tmp_path):
    old=MUX_A.replace('c,y);','c,y,q);').replace('output y;','output y,q;buf(q,a);')
    new=MUX_B.replace('c,y);','c,y,q);').replace('output y;','output y,q;buf(q,a);');c=case(tmp_path,old,new)
    r=propose(c,budget_s=10.,patterns_count=256,max_profiles=32);assert r['status']=='candidate',r
    assert all(prove(c,p['patch_v'],5.)['status']=='proved' for p in r['candidates'])


def test_word_rewire_reuses_primary_inputs_and_retains_an_old_unary_tap():
    source = Path(__file__).parents[1] / 'benchmarks' / 'iccad21' / 'test13'
    target = Case2021(str(source))
    result = propose(target, budget_s=30., max_profiles=128, support_cap=256,
                     patterns_count=1024, max_refinements=0)
    candidate = result['candidates'][0]
    assert candidate['cost'] == 37
    assert candidate['input_profile']['reused_primary_inputs']
    assert not candidate['whole_artifact_proved']
    from netx.verify.source_patch import verify
    proof = verify(source / 'g1.v', source / 'r2.v', candidate['patch_v'], 10.)
    assert proof['status'] == 'proved'
    assert proof['artifact_sha256'] == candidate['artifact_sha256']


@pytest.mark.parametrize('changes',[{'max_profiles':0},{'support_cap':257},{'beam':17},{'max_candidates':0},{'patterns_count':127},{'patterns_count':True},{'budget_s':float('inf')},{'max_refinements':5},{'max_refinements':True},{'conflicts':0}])
def test_invalid_word_bounds_rejected(tmp_path,changes):
    c=case(tmp_path,MUX_A,MUX_B)
    with pytest.raises(ValueError):propose(c,**changes)


def test_cli_and_live_mcp_read_exact_candidate_then_explicitly_stage_and_prove(tmp_path):
    app,sid=open_app(tmp_path);root=Path(__file__).resolve().parents[1];env=dict(os.environ,PYTHONPATH=str(root));before=copy.deepcopy(app.ledger.get(sid)[2]);args={'budget_s':10.,'patterns':256,'max_profiles':32}
    r=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'propose_word_rewire','--args',json.dumps(args),'--timeout','30'],cwd=root,env=env,text=True,capture_output=True,check=True);cli=json.loads(r.stdout);assert cli['status']=='candidate' and app.ledger.get(sid)[2]==before
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        def unpack(v):return v.structuredContent or json.loads(v.content[0].text)
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize();response=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'propose_word_rewire','arguments':args,'timeout':30.}));assert response['status']=='candidate'
                text=unpack(await client.call_tool('inspect_evidence',{'evidence_id':response['evidence_id'],'field':'/candidates/0/patch_v'}))['text']
                assert app.ledger.get(sid)[2]==before
                await client.call_tool('invoke',{'session_id':sid,'operation':'propose_patch','arguments':{'verilog':text},'timeout':30.})
                checked=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':30.}))
                return response,checked,text
    mcp,checked,text=asyncio.run(run());assert checked['status']=='proved'
    a=app.ledger.evidence(cli['evidence_id']);b=app.ledger.evidence(mcp['evidence_id']);assert a['result']['candidates'][0]['artifact_sha256']==b['result']['candidates'][0]['artifact_sha256']==hashlib.sha256(text.encode()).hexdigest()
    assert app.ledger.evidence(checked['evidence_id'])['result']['artifact_application']['raw_source']['status']=='proved'


def test_non_power_of_two_rotation_is_not_a_priority_encoder_template(tmp_path):
    width=6
    old='module top(payload,result);input [5:0] payload;output [5:0] result;'+''.join(f'buf(result[{i}],payload[{i}]);' for i in range(width))+'endmodule'
    new='module top(payload,result);input [5:0] payload;output [5:0] result;'+''.join(f'buf(result[{i}],payload[{(i+1)%width}]);' for i in range(width))+'endmodule';c=case(tmp_path,old,new)
    r=propose(c,budget_s=10.,patterns_count=256,max_profiles=32);assert r['status']=='candidate',r
    assert any(p['label']=='single-word-rotate1' and not p['missing_g1_bits'] for p in r['profiles'])
    assert prove(c,r['candidates'][0]['patch_v'],5.)['status']=='proved'


def test_deliberately_weak_samples_never_become_artifact_admission(tmp_path,monkeypatch):
    from netx.domain.identity import digest
    old='module top(a,b,y);input a,b;output y;and(y,a,b);endmodule';new=old.replace('and(','xor(');c=case(tmp_path,old,new)
    def weak(words,count,seed=48071):
        rows=[{w.name:0 for w in words} for _ in range(count)]
        return rows,{'patterns':count,'assignments_sha256':digest(rows),'scope':'test-only deliberately incomplete sample'}
    monkeypatch.setattr('netx.eco.word_rewire.patterns',weak)
    r=propose(c,budget_s=5.,patterns_count=128,max_profiles=16,max_refinements=0);assert r['status']=='candidate' and not r['proof_admission']
    assert all(not p['whole_artifact_proved'] for p in r['candidates'])
    assert any(prove(c,p['patch_v'],5.)['status']=='refuted' for p in r['candidates'])


def test_single_input_phase_with_shared_output_and_residual_changes():
    fixture = Path(__file__).resolve().parents[1] / 'benchmarks' / 'iccad21' / 'test12'
    inputs = Case2021(str(fixture))
    result = propose(inputs, budget_s=20., max_profiles=128, support_cap=256, patterns_count=1024)
    assert result['status'] == 'candidate' and not result['proof_admission']
    candidate = result['candidates'][0]
    assert candidate['input_profile']['label'] == 'single-input-phase'
    assert not candidate['whole_artifact_proved'] and candidate['cost'] == 16
    assert prove(inputs, candidate['patch_v'], 5.)['raw_source']['status'] == 'proved'
