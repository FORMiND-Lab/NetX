"""Actual module bodies versus original free-cut Boolean functions.

Proposed expressions and saved overlay labels supply no semantics here.
Every local relation, the complete canonical/raw original bridge, and universal
residual/public-output/EVERY-component-input wiring must independently prove.
This endpoint never admits the proposed expressions or word overlay.
"""
from __future__ import annotations
import hashlib,math,subprocess,tempfile,time
from pathlib import Path

from netx.api.session import Session
from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Word
from netx.contracts.decomposition import validate
from netx.domain.identity import digest
from netx.poly.adders import _snapshot,view_digest
from netx.verify.bit_pair import prove_pair
from netx.verify.component_graphs import ComponentStructure, join_actual_module
from netx.verify.compositional import verify_residual
from netx.verify.decomposition import Components,original_bridge
from netx.verify.cec import _to_aig,_abc_cec,netlist_to_verilog
from netx.verify.rtl_text import lower_text


_REUSE_LIVE_PROOF_INPUT_BITS = 20


def _direct(pair,root,timeout):
    """Both actual Boolean graphs, explicitly identical complete public order."""
    deadline=time.monotonic()+timeout
    def remaining():
        left=deadline-time.monotonic()
        if left<=0:raise TimeoutError('actual component direct CEC deadline')
        return left
    try:
        for side,word in zip(('left','right'),pair.out_words):
            (root/(side+'.v')).write_text(netlist_to_verilog(pair,[Word('result',list(word.bits),False)],'top'))
            _to_aig(str(root/(side+'.v')),str(root/(side+'.aig')),'top',remaining())
        status,detail=_abc_cec(str(root/'left.aig'),str(root/'right.aig'),remaining())
        remaining()
        return {'status':'proved' if status=='equiv' else 'unknown','backend_status':status,
                'method':'actual-component-direct-cec','detail':detail[-2000:]}
    except (ValueError,TimeoutError,OSError,subprocess.SubprocessError) as exc:
        return {'status':'unknown','method':'actual-component-direct-cec',
                'reason':type(exc).__name__+': '+str(exc)}


def verify(session,text,proposal,raw_original,timeout=30.,*,partition=False,refinement_depth=0,
           component_proofs=None,original_source_sha256=None):
    started=time.monotonic()
    report={'status':'unknown','method':'actual-source-freecut-hierarchy',
        'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),
        'components':[],'outputs':[{'po':w.name,'width':w.width,'status':'unknown'} for w in session.base.out_words],
        'definition_policy':'Untrusted physical word/component bindings only; expression/context/solved labels ignored. Complete original-source bridge, actual body relations and universal wiring are required.',
        'proposed_expression_semantics_certified':False,'overlay_admission':False}
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout<=0:
        raise ValueError('finite positive actual hierarchy timeout required')
    if type(partition) is not bool:raise ValueError('partition selector must be Boolean')
    if type(refinement_depth) is not int or not 0<=refinement_depth<=3 or (refinement_depth and not partition):raise ValueError('refinement requires bounded partition mode')
    if partition:report['method']='actual-source-freecut-hierarchy-bdd-partition'
    if refinement_depth:report['method']='actual-source-freecut-hierarchy-refined-bdd-partition'
    deadline=started+timeout
    component_proofs=[] if component_proofs is None else component_proofs
    used_chunks=set()
    structure = ComponentStructure()
    proved_structures = {}
    if component_proofs and original_source_sha256!=hashlib.sha256(Path(session.path).read_bytes()).hexdigest():
        raise ValueError('component proof original source mismatch')
    def remaining():
        left=deadline-time.monotonic()
        if left<=0:raise TimeoutError('complete actual hierarchy deadline')
        return left
    try:
        validate(proposal);report['proposal_digest']=digest(proposal)
        if session.states or session.focus_spec:raise ValueError('requires original combinational source')
        fresh=Session(session.path,session.seed);fresh.fold_path=None
        if fresh.states:raise ValueError('requires original combinational source')
        fresh.words={};fresh.entries={};fresh.solved={};fresh.proof_links={};base=_snapshot(fresh.base)
        with tempfile.TemporaryDirectory(prefix='netx-actual-hierarchy-') as tmp:
            root=Path(tmp);candidate=lower_text(text,root/'candidate.aig',remaining())
            interface=lambda n:{(w.name,w.width,w.is_input) for w in n.in_words+n.out_words}
            if interface(candidate)!=interface(raw_original):
                return dict(report,status='refuted',reason='actual candidate public interface mismatch')
            bridge=original_bridge(base,raw_original,root,remaining(),direct_aig=True)
            report['original_bridge']=bridge
            remaining()
            if bridge['status']!='proved':raise ValueError('complete original source bridge did not prove')
            front=Components(text,proposal['entries'],remaining());components=[];owned=set()
            count=sum('component' in e for e in proposal['entries'])
            for entry in proposal['entries']:
                remaining();name=entry['name']
                if 'group' in entry:
                    fresh.group(name,entry['group']);continue
                fresh._new_name(name)
                bits=[fresh._net(b) for b in entry['bits']]
                if (len(set(bits))!=len(bits) or set(bits)&(set(base.pis)|owned)
                        or not set(bits)<=set(base.driver_map())):
                    raise ValueError('component target must have distinct fresh driven original bits')
                owned.update(bits);target=Word(name,bits,False);selected=front.bindings[name]
                ports=dict(selected['inputs']);available={w.name:w for w in fresh._current_words()}
                if not set(ports)<=set(available) or len(set(ports.values()))!=len(ports):
                    raise ValueError('component binding must use distinct ports and prior original words')
                if selected['output'] in ports.values():raise ValueError('component output/input port collision')
                view=_snapshot(fresh._block(target,uses=set(ports)))
                C=root/('component_'+str(len(components)));C.mkdir();front.to_aig(text,selected['module'],C/'actual.aig',remaining())
                actual=_snapshot(parse_aiger(str(C/'actual.aig')))
                pair=join_actual_module(view,target,actual,{port:available[n] for n,port in ports.items()},selected['output'])
                row={'word':name,'module':selected['module'],'instance_path':selected['instance_path'],
                    'status':'unknown','source_target_bits':list(bits),
                    'source_input_binding':{n:list(available[n].bits) for n in sorted(ports)},
                    'independent_inputs':[(w.name,w.width) for w in pair.in_words],
                    'view_digest':view_digest(pair),'actual_aig_sha256':hashlib.sha256((C/'actual.aig').read_bytes()).hexdigest(),
                    'scope':'All independent original/free-cut input values of this local graph; no proposed expression semantics'}
                left_count=count-len(components)
                saved=None
                if component_proofs:
                    from netx.verify.component_chunks import identity,reuse
                    saved=reuse(pair,identity(original_source_sha256,report['artifact_sha256'],proposal,row),component_proofs,remaining)
                if saved is not None:
                    row['chunk_proofs']=saved;row['status']=saved['status'];used_chunks.update(saved['evidence_ids'])
                match = None
                # Intern large pairs even when this verification started
                # without receipts. Prove the first occurrence in this run.
                reuse_live = len(pair.pis) >= _REUSE_LIVE_PROOF_INPUT_BITS
                if (component_proofs or reuse_live) and (saved is None or saved['status'] == 'proved'):
                    match = structure.match_key(pair, remaining)
                    if match is not None and saved is None:
                        key, order = match
                        if key in proved_structures:
                            peer, peer_view, peer_order = proved_structures[key]
                            row['status'] = 'proved'
                            row['structural_reuse'] = {
                                'method': 'identical-pair-under-input-word-bijection',
                                'reference_word': peer, 'reference_view_digest': peer_view,
                                'input_mapping': dict(zip(peer_order, order, strict=True)),
                            }
                per_component=min(10.,remaining()/left_count)
                if saved is not None:row['enumeration']={'status':'skipped','reason':'explicit saved-chunk coverage; no hidden missing-range solve'}
                elif 'structural_reuse' in row:row['enumeration']={'status':'skipped','reason':'same proved pair under a bit-preserving word bijection'}
                elif len(pair.pis)<=25 and len(pair.gates)<=20000:
                    enum=prove_pair(pair,per_component);row['enumeration']=enum
                    if enum['status']=='proved':row['status']='proved'
                else:row['enumeration']={'status':'skipped','reason':'complete domain or graph exceeds enumeration bounds'}
                if saved is None and row['status']!='proved':
                    attempt=_direct(pair,C,min(5.,remaining()/left_count));row['direct_attempt']=attempt
                    if attempt['status']=='proved':row['status']='proved'
                if saved is None and partition and row['status']!='proved':
                    from netx.verify.bdd_pair import prove_pair as bdd_pair
                    whole=bdd_pair(pair,min(5.,remaining()/left_count))
                    row['bdd_attempt']=whole
                    if whole['status']=='proved':row['status']='proved'
                    else:
                        from netx.verify.bit_partition import prove_pair as partition_pair
                        attempt=partition_pair(pair,min(3600.,remaining()/left_count),
                            **({'refinement_depth':refinement_depth,'leaf_seconds':120.} if refinement_depth else {}))
                        row['partition']=attempt
                        if attempt['status']=='proved':row['status']='proved'
                if match is not None and row['status'] == 'proved' and (saved is not None or reuse_live):
                    key, order = match
                    proved_structures.setdefault(key, (name, row['view_digest'], order))
                report['components'].append(row);remaining()
                # A local, non-persisted CUT declaration for later obligations.
                # Unknown words have NO assumed function: every bit is free.
                spec={k:v for k,v in entry.items() if k not in ('name','component')}
                fresh._enter(name,spec)
                components.append((selected['module'],name,spec,sorted(ports),ports,selected['output']))
            if used_chunks!={r['evidence_id'] for r in component_proofs}:raise ValueError('unused component proof scope')
            report['composition']=verify_residual(base,{n:fresh.words[n] for n in fresh.entries},components,text,remaining(),
                composition_loader=front.abstract,shared_deadline=deadline)
            remaining()
            report['component_frontend']={'artifact_sha256':front.artifact_sha256,
                'shared_lowerings':front.shared_lowerings,'standalone_lowerings':front.standalone_lowerings}
            if (len(report['components'])==count and all(c['status']=='proved' for c in report['components'])
                    and report['composition']['status']=='equiv'):
                report['status']='proved'
                for row in report['outputs']:row['status']='proved'
            else:report['reason']='Every local component and universal wiring must prove; partial or abstract differences are inconclusive for the complete artifact'
    except (ValueError,KeyError,TypeError,RecursionError,TimeoutError,OSError,subprocess.SubprocessError) as exc:
        report['reason']=type(exc).__name__+': '+str(exc)
    if time.monotonic()>=deadline:
        report['status']='unknown';report['reason']='Result observed at/after complete actual hierarchy deadline'
        for row in report['outputs']:row['status']='unknown'
    report['seconds']=time.monotonic()-started
    return report
