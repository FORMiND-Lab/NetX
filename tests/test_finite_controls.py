import asyncio
import itertools
import json
import os
from pathlib import Path
import sys
import pytest

from netx.circuit.verilog import parse_verilog_netlist
from netx.api.exprparse import parse_expr
from netx.expr import ast
from netx.verify import finite_controls as finite
from netx.verify.cec import CecResult
from netx.verify.diagnostics import traced

TEXT='''module top(a,c,d,y);input [28:0] a;input [2:0] c,d;output y;
wire t;xor p(t,a[0],c[0]);xor q(y,t,d[0]);endmodule'''


def design(text=TEXT, expression='a^c^d'):
    nl=parse_verilog_netlist(text)
    return nl,parse_expr(expression,{w.name:w.width for w in nl.in_words})


def run(nl,expr,signed=set(),timeout=30):
    @traced
    def check():
        proof=finite.prove(nl,nl.out_words[0],expr,signed,timeout,probe=False)
        return CecResult('equiv' if proof else 'presumed',detail=proof or '')
    result=check()
    coverage=next((a for a in result.proof_diagnostics['attempts'] if a['kind']=='partition-coverage'),None)
    return result,coverage


def test_actual_complete_coverage_and_exact_aig_cache():
    nl,expr=design();before=(list(nl.gates),list(nl.pis))
    r,c=run(nl,expr)
    assert r.status=='equiv' and '64 cases' in r.detail
    assert c['complete_coverage'] and c['completed_cases']==c['proved_cases']==64
    assert c['cec_calls']+c['exact_aig_cache_hits']==64 and c['exact_aig_cache_hits']>0
    assert c['cache_bytes']<=finite.MAX_CACHE_BYTES and len(c['coverage_digest'])==64
    assert before==(nl.gates,nl.pis)


def test_real_last_branch_failure_does_not_prove_prefix():
    nl,expr=design(expression='(a^c^d)+((c==7)*(d==7))')
    r,c=run(nl,expr)
    assert r.status=='presumed' and not r.detail
    assert c['completed_cases']==64 and c['proved_cases']==63
    assert c['failed_case']=={'c':7,'d':7} and c['backend_status']=='cex'
    assert c['status']=='unknown' and not c.get('complete_coverage')


def test_signed_controls_and_native_one_bit_keep_integer_semantics(tmp_path):
    from netx.circuit.aiger import parse_aiger
    from netx.verify.cec import _to_aig
    # Native one-bit c remains 0/1 even when marked signed. d is signed5.
    from netx.circuit.netlist import Word
    words=[Word('a',list(range(8)),True),Word('c',[8],True),Word('d',list(range(9,14)),True)]
    expr=parse_expr('(a+(c<<3)+(d>>2))',{w.name:w.width for w in words})
    text=ast.expr_to_verilog('top',words,{'y':(expr,10,False)},{'a','c','d'})
    source=tmp_path/'source.v';source.write_text(text);aig=tmp_path/'source.aig';_to_aig(str(source),str(aig),'top',30)
    r,c=run(parse_aiger(str(aig)),expr,{'a','c','d'})
    assert r.status=='equiv' and c['proved_cases']==64


@pytest.mark.parametrize('budget',[0,-1,True,float('nan'),float('inf'),1])
def test_invalid_or_insufficient_budget_never_starts_backend(monkeypatch,budget):
    import netx.verify.cec as cec
    def fail(*args,**kwargs):raise AssertionError('backend must not start')
    monkeypatch.setattr(cec,'_to_aig',fail)
    nl,expr=design();r,c=run(nl,expr,timeout=budget)
    assert r.status=='presumed' and c is None


def test_aliased_input_words_are_rejected_before_partitioning():
    nl,expr=design();nl.in_words[1].bits[0]=nl.in_words[0].bits[0]
    r,c=run(nl,expr);assert r.status=='presumed' and c is None


def test_late_backend_success_is_never_admitted(monkeypatch):
    import netx.verify.cec as cec
    now=[0.0];monkeypatch.setattr(finite.time,'monotonic',lambda:now[0])
    def front(source,aig,*args):Path(aig).write_bytes(Path(source).read_bytes())
    def late(*args):now[0]=31.;return 'equiv','Networks are equivalent'
    monkeypatch.setattr(cec,'_to_aig',front);monkeypatch.setattr(cec,'_abc_cec',late)
    nl,expr=design();r,c=run(nl,expr)
    assert r.status=='presumed' and c['status']=='unknown'
    assert c['proved_cases']==1 and not c.get('complete_coverage') and 'deadline' in c['reason']


def test_unknown_leaf_never_populates_a_success_cache(monkeypatch):
    import netx.verify.cec as cec
    monkeypatch.setattr(cec,'_abc_cec',lambda *args:('presumed','timeout'))
    nl,expr=design();r,c=run(nl,expr)
    assert r.status=='presumed' and c['proved_cases']==0 and c['cec_calls']==1
    assert c['exact_aig_cache_hits']==0 and c['backend_status']=='presumed'


def test_cache_disabled_still_proves_all_actual_leaves(monkeypatch):
    monkeypatch.setattr(finite,'MAX_CACHE_BYTES',0)
    nl,expr=design();r,c=run(nl,expr)
    assert r.status=='equiv' and c['cec_calls']==64 and c['exact_aig_cache_hits']==0 and c['cache_bytes']==0


def test_mcp_direct_control_proof_admits_overlay_with_durable_evidence(tmp_path):
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.domain.identity import digest
    source=tmp_path/'target.v';source.write_text(TEXT)
    def value(reply):
        assert not reply.isError
        return reply.structuredContent or json.loads(reply.content[0].text)
    async def exercise():
        env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'mcp-db'),PYTHONPATH=str(Path(__file__).parents[1]))
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=env)
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                sid=value(await client.call_tool('open_target',{'path':str(source)}))['session_id']
                proof=value(await client.call_tool('invoke',{'session_id':sid,'operation':'replace','arguments':{'name':'parity','bits':['y'],'expr':'a^c^d','abc_timeout':30},'timeout':60}))
                assert proof['status']=='proved' and proof['result']['proof']=='abc'
                attempts=proof['result']['proof_diagnostics']['attempts']
                c=next(x for x in attempts if x['kind']=='direct-control-probe')
                assert c['status']=='equiv' and c['seconds'] < c['budget_seconds']
                assert not any(x['kind']=='partition-coverage' for x in attempts)
                evidence=value(await client.call_tool('inspect_evidence',{'evidence_id':proof['evidence_id']}))
                assert digest({k:v for k,v in evidence.items() if k!='evidence_id'})==proof['evidence_id']
                ir=value(await client.call_tool('invoke',{'session_id':sid,'operation':'inspect_ir','arguments':{}}))['result']
                assert ir['word_nodes'][0]['proof_reference']=={'session_id':sid,'revision':proof['revision']}
                # A separate failed call must not install a word in that session.
                other=value(await client.call_tool('open_target',{'path':str(source)}))['session_id']
                failed=value(await client.call_tool('invoke',{'session_id':other,'operation':'replace','arguments':{'name':'bad','bits':['y'],'expr':'(a^c^d)+1','abc_timeout':30},'timeout':60}))
                assert failed['status']=='refuted'
                ir=value(await client.call_tool('invoke',{'session_id':other,'operation':'inspect_ir','arguments':{}}))['result']
                assert not ir['word_nodes']
    asyncio.run(exercise())


def test_unknown_direct_probe_falls_through_to_complete_real_partition(monkeypatch):
    import netx.verify.cec as cec
    original=cec._abc_cec
    probes=[]
    def backend(a,b,budget):
        if Path(a).name=='probe-original.aig':
            probes.append(budget)
            return 'presumed','injected direct-probe timeout'
        return original(a,b,budget)
    monkeypatch.setattr(cec,'_abc_cec',backend)
    nl,expr=design()
    result=cec.check_expr(nl,nl.out_words[0],expr,abc_timeout=30)
    assert result.status=='equiv' and result.detail.startswith('exhaustive-finite-controls(')
    assert len(probes)==1 and 0<probes[0]<=finite.DIRECT_PROBE_SECONDS
    c=next(x for x in result.proof_diagnostics['attempts'] if x['kind']=='partition-coverage')
    assert c['complete_coverage'] and c['proved_cases']==64


def test_raw_probe_counterexample_does_not_refute_legal_domain():
    import netx.verify.cec as cec
    nl,expr=design(expression='(a^c^d)+((c==7)*(d==7))')
    result=cec.check_expr(nl,nl.out_words[0],expr,abc_timeout=30,legal={'c':list(range(7))})
    assert result.status=='equiv'
    attempts=result.proof_diagnostics['attempts']
    probe=next(x for x in attempts if x['kind']=='direct-control-probe')
    assert probe['backend_status']=='cex' and probe['status']=='unknown'
    partition=next(x for x in attempts if x['kind']=='partition-coverage')
    assert partition['backend_status']=='cex' and partition['status']=='unknown'
    assert any(x.get('stage')=='abc-miter-including-preprocessing' and x['status']=='equiv' for x in attempts)


def test_direct_probe_rejects_backend_success_after_its_deadline(monkeypatch):
    import netx.verify.cec as cec
    now=[0.0];monkeypatch.setattr(finite.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(cec,'_to_aig',lambda source,aig,*args:Path(aig).write_bytes(b'fake-for-deadline-test'))
    def late(*args):now[0]=3.;return 'equiv','Networks are equivalent'
    monkeypatch.setattr(cec,'_abc_cec',late)
    nl,expr=design()
    assert not finite._direct_probe(nl,nl.out_words[0],expr,set(),2,None)


def test_probe_cannot_extend_outer_partition_budget(monkeypatch):
    now=[0.0];monkeypatch.setattr(finite.time,'monotonic',lambda:now[0])
    def late_probe(*args):now[0]=31.;return True
    monkeypatch.setattr(finite,'_direct_probe',late_probe)
    nl,expr=design()
    assert finite.prove(nl,nl.out_words[0],expr,set(),30) is None
