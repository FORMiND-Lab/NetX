from contextlib import closing
import itertools
from pathlib import Path
import pytest
from netx.eco.iccad21 import Case2021
from netx.eco.incumbent_resynthesis import Program,Ref,propose,pools,settings
from netx.eco.incumbent_resubstitution import propose as local_propose
from netx.eco.patch_artifact import apply,logical
from netx.domain.patch_cost import eco_patch_cost
from netx.providers.eco_proof import prove
from netx.eco.constant_repair import _values
from netx.sat.engine import Cnf,SatSolver


def make_case(root,n=0,old_import=True):
    ins=['en','a','b']+[f'v{i}' for i in range(n)];outs=['o']+(['z'] if old_import else [])+[f'y{i}' for i in range(n)]
    header='module top('+','.join(ins+outs)+');input '+','.join(ins)+';output '+','.join(outs)+';'
    old=header+'and go(o,en,a);'+('buf gz(z,a);' if old_import else '')+''.join(f'buf g{i}(y{i},v{i});' for i in range(n))+'endmodule'
    new=header+'and go(o,en,b);'+('not gz(z,a);' if old_import else '')+''.join(f'not g{i}(y{i},v{i});' for i in range(n))+'endmodule'
    patchouts=['a']+(['z'] if old_import else [])+[f'y{i}' for i in range(n)];pin=['en','b']+(['a_in'] if old_import else [])+[f'v{i}' for i in range(n)]
    patch='module top_eco('+','.join(patchouts+pin)+');output '+','.join(patchouts)+';input '+','.join(pin)+';and ga(a,en,b);'+('not gz(z,a_in);' if old_import else '')+''.join(f'not g{i}(y{i},v{i});' for i in range(n))+'endmodule'
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(root/name).write_text(text)
    return Case2021(str(root)),patch


def test_full_output_care_reduces_incumbent_with_more_than_eight_necessary_other_repairs(tmp_path):
    case,text=make_case(tmp_path,n=9);assert eco_patch_cost(text)['cost']==13
    assert prove(case,text,5.)['raw_source']['status']=='proved'
    local=local_propose(case,text,budget_s=5.);assert not local['ok']
    result=propose(case,text,budget_s=10.,max_groups=1)
    assert result['ok'] and result['incumbent_targets']==11,result
    candidate=result['candidates'][0];assert candidate['cost']==11 and candidate['status']=='candidate'
    assert 'actual artifact unproved' in candidate['program_check']
    p=prove(case,candidate['patch_verilog'],5.);assert p['status']==p['raw_source']['status']=='proved'
    # Removing en from the new a function changes this node on en=0,b=1;
    # the complete public outputs are still correct, with z reading OLD a.
    actual=apply(case.g1,candidate['patch_verilog']);inputs={'en':0,'a':0,'b':1}|{f'v{i}':0 for i in range(9)}
    assert _values(actual,inputs)==_values(case.r2,inputs)


def test_typed_program_matches_actual_patch_for_all_inputs_and_preserves_old_pi_import(tmp_path):
    case,text=make_case(tmp_path);program=Program(case,text);names={logical(n):b for b,n in case.g1.net_names.items()};a,b,z=[names[n] for n in ('a','b','z')];selected=[a];options=[{'target':a,'kind':'buf','inputs':[b],'inverted':[False]}]
    assert program.fixed(selected)[0][Ref('new',z)].inputs==(Ref('old',a),)
    candidate,actual=program.emit(selected,options);assert 'a_in' in candidate and eco_patch_cost(candidate)['cost']==2
    for values in itertools.product([0,1],repeat=3):
        inputs=dict(zip(['en','a','b'],values));cnf=Cnf();pi={n:cnf.new_var() for n in case.g1.pis}
        for w in case.g1.in_words:cnf.set_const(pi[w.bits[0]],bool(inputs[w.name]))
        choice=cnf.new_var();cnf.set_const(choice,True);out=program.encode(cnf,selected,options,[choice],pi);expected=_values(actual,inputs);solver=SatSolver(cnf)
        assert solver.solve([]) is True
        for w in case.g1.out_words:
            for i,n in enumerate(w.bits):assert solver.solve([-out[n] if expected[w.name][0]>>i&1 else out[n]]) is False
    assert prove(case,candidate,5.)['raw_source']['status']=='proved'


def test_component_cycle_check_matches_actual_all_fanout_reconnection(tmp_path):
    case,text=make_case(tmp_path);program=Program(case,text);names={logical(n):b for b,n in case.g1.net_names.items()};a,o=names['a'],names['o']
    chosen=[{'target':a,'kind':'buf','inputs':[o],'inverted':[False]}]
    assert program.cyclic([a],chosen)
    with pytest.raises(ValueError,match='cyclic'):program.emit([a],chosen)


def test_component_cycle_constraints_match_the_full_typed_graph(tmp_path):
    from netx.eco.incumbent_resynthesis import _constrain_acyclic_choices

    source = ('module top(a,b,c,s,z);input a,b,c;output s,z;wire x,y,p,q,h;'
              'and gx(x,a,b);xor gy(y,b,c);buf gp(p,x);buf gq(q,y);'
              'buf gz(z,y);buf gh(h,z);xor gs(s,q,h);endmodule')
    patch = ('module top_eco(x,y,z,a,b,p);output x,y,z;input a,b,p;wire carried;'
             'buf gx(x,a);buf gy(y,b);not gt(carried,p);buf gz(z,carried);endmodule')
    for name in ('g1.v', 'r1.v', 'r2.v'):
        (tmp_path / name).write_text(source)
    case = Case2021(str(tmp_path))
    program = Program(case, patch)
    names = {logical(name): bit for bit, name in case.g1.net_names.items()}
    selected = [names['x'], names['y']]
    options = [
        {'target': target, 'kind': 'buf', 'inputs': [names[donor]], 'inverted': [False]}
        for target in selected for donor in ('a', 'x', 'y', 'p', 'q', 'h')
    ]
    _, imports, constants, _ = program.fixed(selected)
    cnf = Cnf()
    choices, _ = settings(cnf, selected, options, imports, constants)
    assert _constrain_acyclic_choices(cnf, program, selected, options, choices) == 4
    # x <- q sees new y, and y <- h sees new x through the retained z patch.
    assert program.cyclic(selected, [options[4], options[-1]])
    # Old x and old y retain their native drivers. Both are legal donors.
    assert not program.cyclic(selected, [options[1], options[8]])
    with closing(SatSolver(cnf)) as solver:
        for first, second in itertools.product(range(6), range(6, 12)):
            acyclic = not program.cyclic(selected, [options[first], options[second]])
            assert solver.solve([choices[first], choices[second]]) is acyclic


def test_exact_full_cost_bounds_include_fixed_shared_imports_constants_and_binary_inversions(tmp_path):
    case,text=make_case(tmp_path)
    text=text.replace(';and ga',';wire shared;and ga').replace('not gz(z,a_in);',"xor inv(shared,a_in,1'b1);buf gz(z,shared);")
    assert prove(case,text,5.)['raw_source']['status']=='proved'
    program=Program(case,text);a=next(n for n in program.targets if logical(case.g1.net_names[n])=='a');selected=[a];options=pools(program,selected,3,'binary');fixed,imports,constants,base=program.fixed(selected)
    for index,option in enumerate(options):
        if program.cyclic(selected,[option]):continue
        candidate,_=program.emit(selected,[option]);cost=eco_patch_cost(candidate)['cost'];extra=cost-base;cnf=Cnf();choices,bounds=settings(cnf,selected,options,imports,constants,8);solver=SatSolver(cnf);mask=[v if i==index else -v for i,v in enumerate(choices)]
        assert solver.solve(mask+([bounds[extra]] if bounds[extra] is not None else [])) is True
        if extra:assert solver.solve(mask+([bounds[extra-1]] if bounds[extra-1] is not None else [])) is False


@pytest.mark.parametrize('kind,expected',[('xor',lambda a:a),('xnor',lambda a:not a)])
def test_unary_parity_gate_encoding_is_constrained(kind,expected):
    from netx.eco.joint_resubstitution import _gate
    cnf=Cnf();a=cnf.new_var();out=cnf.new_var();_gate(cnf,kind,out,[a]);solver=SatSolver(cnf)
    for value in [False,True]:
        wrong=-out if expected(value) else out
        assert solver.solve([a if value else -a,wrong]) is False


@pytest.mark.parametrize('kwargs',[{'pool_cap':0},{'support_cap':17},{'max_groups':9},{'max_iterations':257},{'family':'free'},{'budget_s':float('nan')}])
def test_component_bounds_reject_before_source_parsing(kwargs):
    with pytest.raises(ValueError):propose(None,'',**kwargs)


@pytest.mark.parametrize('transport',['application','cli','mcp'])
def test_shared_application_cli_and_stdio_mcp_admit_only_complete_component_artifact(tmp_path,transport):
    import hashlib,json,os,sys,subprocess,asyncio
    from netx.application.service import Investigation
    case,patch=make_case(tmp_path,n=9);app=Investigation(tmp_path/'db');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':25.})
    assert call('propose_patch',{'verilog':patch})['status']=='candidate'
    baseline=call('combine',{'abc_timeout':3.});assert baseline['status']=='proved' and baseline['result']['patch_cost_audit']['cost']==12
    # combine already substitutes en in this fixture, leaving AND(b,b).
    # This transport check verifies the new phase; raw global-care behavior
    # and old/new semantics are covered independently above.
    text=baseline['result']['patch_v'];state=app.ledger.get(sid)[2];args={'evidence_id':baseline['evidence_id'],'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'budget_s':15.,'abc_timeout':3.,'component_resynthesis':True,'component_targets':['a'],'local_resubstitution':False}
    if transport=='application':result=call('improve_patch',args)
    elif transport=='cli':
        command=[sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'improve_patch','--args',json.dumps(args),'--timeout','25']
        p=subprocess.run(command,capture_output=True,text=True,timeout=35);assert p.returncode==0,p.stderr;result=json.loads(p.stdout)
    else:
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        async def run():
            params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(app.ledger.root),PYTHONPATH=str(Path(__file__).parents[1])))
            def value(r):assert not r.isError;return r.structuredContent or json.loads(r.content[0].text)
            async with stdio_client(params) as (rd,wr):
                async with ClientSession(rd,wr) as client:
                    await client.initialize();spec=value(await client.call_tool('operations',{'session_id':sid}))['improve_patch']['schema'];assert spec['properties']['component_resynthesis']=={'type':'boolean'}
                    return value(await client.call_tool('invoke',{'session_id':sid,'operation':'improve_patch','arguments':args,'timeout':25.}))
        result=asyncio.run(run())
    q=result['result'];assert result['status']=='proved' and q['improvement']['selected_cost']==11 and q['improvement']['selected_source']=='incumbent-component',result
    assert q['artifact_application']['status']==q['artifact_application']['raw_source']['status']=='proved' and app.ledger.get(sid)[2]==state
    assert q['artifact_application']['artifact_sha256']==q['artifact_application']['raw_source']['artifact_sha256']==hashlib.sha256(q['patch_v'].encode()).hexdigest()
    assert q['improvement']['attempts'][0]['mode']=='incumbent-component'


def test_old_internal_driver_recomputes_from_new_fanins_while_pi_import_stays_old(tmp_path):
    old='module top(a,b,en,o,z);input a,b,en;output o,z;wire x;and gx(x,a,en);buf go(o,x);buf gz(z,a);endmodule'
    new='module top(a,b,en,o,z);input a,b,en;output o,z;wire x;and gx(x,b,en);not go(o,x);not gz(z,a);endmodule'
    patch='module top_eco(a,x,z,en,b,x_in,a_in);output a,x,z;input en,b,x_in,a_in;and ga(a,en,b);not gx(x,x_in);not gz(z,a_in);endmodule'
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(text)
    case=Case2021(str(tmp_path));assert prove(case,patch,5.)['raw_source']['status']=='proved'
    program=Program(case,patch);names={logical(n):b for b,n in case.g1.net_names.items()};a,b,x,z=[names[n] for n in ['a','b','x','z']];selected=[a];option={'target':a,'kind':'buf','inputs':[b],'inverted':[False]}
    candidate,actual=program.emit(selected,[option]);assert prove(case,candidate,5.)['raw_source']['status']=='proved'
    for values in itertools.product([0,1],repeat=3):
        inputs=dict(zip(['a','b','en'],values));cnf=Cnf();pis={n:cnf.new_var() for n in case.g1.pis}
        for word in case.g1.in_words:cnf.set_const(pis[word.bits[0]],bool(inputs[word.name]))
        choice=cnf.new_var();cnf.set_const(choice,True);out=program.encode(cnf,selected,[option],[choice],pis);expected=_values(case.r2,inputs);assert expected==_values(actual,inputs);solver=SatSolver(cnf)
        for word in case.g1.out_words:
            lit=out[word.bits[0]];assert solver.solve([-lit if expected[word.name][0] else lit]) is False


def test_deep_original_graph_cycle_check_and_emission_do_not_use_python_recursion(tmp_path):
    n=1400;body=''.join('buf g'+str(i)+'(n'+str(i)+','+('a' if i==0 else 'n'+str(i-1))+');' for i in range(n))
    old='module top(a,b,o);input a,b;output o;wire '+','.join('n'+str(i) for i in range(n))+';'+body+'buf out(o,n'+str(n-1)+');endmodule'
    for name in ['g1.v','r1.v','r2.v']:(tmp_path/name).write_text(old)
    patch='module top_eco(a,b);output a;input b;buf g(a,b);endmodule';case=Case2021(str(tmp_path));program=Program(case,patch);names={logical(v):k for k,v in case.g1.net_names.items()};a,b,o=[names[k] for k in ['a','b','o']]
    assert program.cyclic([a],[{'target':a,'kind':'buf','inputs':[o],'inverted':[False]}])
    assert not program.cyclic([a],[{'target':a,'kind':'buf','inputs':[b],'inverted':[False]}])
    candidate,_=program.emit([a],[{'target':a,'kind':'buf','inputs':[b],'inverted':[False]}]);assert eco_patch_cost(candidate)['cost']==1


@pytest.mark.parametrize('recipes',[
    [('const',[],[],1),('const',[],[],1)],
    [('const',[],[],0),('const',[],[],1)],
    [('not',['b'],[False],None),('buf',['b'],[False],None)],
    [('and',['en','b'],[False,False],None),('not',['b'],[False],None)],
    [('and',['en','b'],[True,False],None),('and',['en','b'],[False,True],None)],
])
def test_multi_root_shared_port_and_constant_cost_is_counted_once(tmp_path,recipes):
    case,text=make_case(tmp_path,n=9);program=Program(case,text);names={logical(n):b for b,n in case.g1.net_names.items()};selected=[names['a'],names['z']];chosen=[]
    for target,(kind,inputs,inverted,value) in zip(selected,recipes):
        o={'target':target,'kind':kind,'inputs':[names[n] for n in inputs],'inverted':inverted}
        if value is not None:o['value']=value
        chosen.append(o)
    candidate,_=program.emit(selected,chosen);actual_cost=eco_patch_cost(candidate)['cost'];_,imports,constants,base=program.fixed(selected);cnf=Cnf();choices,bounds=settings(cnf,selected,chosen,imports,constants,8);solver=SatSolver(cnf);extra=actual_cost-base
    assert solver.solve(choices+([bounds[extra]] if bounds[extra] is not None else [])) is True
    if extra:assert solver.solve(choices+([bounds[extra-1]] if bounds[extra-1] is not None else [])) is False


def test_explicit_component_targets_are_bound_to_existing_incumbent_outputs(tmp_path):
    case,text=make_case(tmp_path,n=9);result=propose(case,text,budget_s=5.,target_names=['a']);assert result['ok'] and result['group_selection']=='explicit-incumbent-outputs' and result['groups_planned']==1
    for names in [['missing'],['a','a'],['a',r'\a']]:
        with pytest.raises(ValueError,match='unique existing incumbent'):propose(case,text,target_names=names,budget_s=5.)


def test_automatic_group_can_coordinate_constant_replacements_across_unrelated_target_names(tmp_path):
    old='module top(a,x,y,z,o,p);input a,x,y,z;output o,p;wire e,f; xnor g1(e,x,y);xnor g2(f,y,z);and g3(o,e,f);not g4(p,a);endmodule'
    new="module top(a,x,y,z,o,p);input a,x,y,z;output o,p;buf g1(o,1'b1);buf g2(p,a);endmodule"
    patch="module top_eco(x,y,z,p,a);output x,y,z,p;input a;buf gx(x,1'b1);buf gy(y,1'b1);buf gz(z,1'b1);buf gp(p,a);endmodule"
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(text)
    case=Case2021(str(tmp_path));assert eco_patch_cost(patch)['cost']==2 and prove(case,patch,5.)['raw_source']['status']=='proved'
    assert not local_propose(case,patch,budget_s=5.)['ok']
    # Every proper subset of the three constants changed to a fails when a=0.
    for subset in itertools.chain(itertools.combinations('xyz',1),itertools.combinations('xyz',2)):
        bad=patch
        for name in subset:bad=bad.replace('('+name+",1'b1)",'('+name+',a)')
        assert _values(apply(case.g1,bad),{'a':0,'x':0,'y':0,'z':0})!=_values(case.r2,{'a':0,'x':0,'y':0,'z':0})
    r=propose(case,patch,budget_s=5.,max_groups=1);assert r['ok'],r
    candidate=r['candidates'][0];assert candidate['cost']==1 and len(candidate['selected_targets'])==4
    assert prove(case,candidate['patch_verilog'],5.)['raw_source']['status']=='proved'
