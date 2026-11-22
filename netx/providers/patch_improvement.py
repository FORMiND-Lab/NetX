"""Strictly cheaper ECO proposals with preserved exact-artifact proof reuse.

The host authenticates the selected certificate. Search is an owned child phase;
only fresh whole-artifact proofs admit a cheaper selection, never its SAT label.
"""
from __future__ import annotations
import hashlib
import math
import time
from pathlib import Path
from netx.domain.patch_cost import eco_patch_cost
from netx.circuit.verilog import parse_verilog_netlist
from netx.eco.patch_artifact import logical
from netx.eco.functional import Case2021
from .eco_proof import prove


def improve(directory,baseline,search_runner,*,budget_s=60.,abc_timeout=30.,pool_cap=64,
            support_cap=8,max_targets=8,max_iterations=128,family='binary',local_resubstitution=True,component_resynthesis=False,component_targets=None,source_sharing=False,sharing_pool_cap=512,shared_material=False,relocate_cuts=False,observability_dont_cares=False,deadline_monotonic=None):
    if any(type(v) not in (int,float) or not math.isfinite(v) or not 0<v<=1800 for v in (budget_s,abc_timeout)):
        raise ValueError('finite positive budget_s/abc_timeout up to1800 required')
    if type(local_resubstitution) is not bool:raise ValueError('local_resubstitution must be boolean')
    if type(observability_dont_cares) is not bool:
        raise ValueError('observability_dont_cares must be boolean')
    if observability_dont_cares and not local_resubstitution:
        raise ValueError('observability_dont_cares requires local_resubstitution')
    if type(component_resynthesis) is not bool:raise ValueError('component_resynthesis must be boolean')
    if type(source_sharing) is not bool:raise ValueError('source_sharing must be boolean')
    if type(shared_material) is not bool:raise ValueError('shared_material must be boolean')
    if type(relocate_cuts) is not bool:raise ValueError('relocate_cuts must be boolean')
    if type(sharing_pool_cap) is not int or not 1<=sharing_pool_cap<=512:raise ValueError('sharing_pool_cap must be an integer1..512')
    if component_targets is not None and not component_resynthesis:raise ValueError('component_targets requires component_resynthesis=true')
    directory=Path(directory)
    start=time.monotonic();deadline=min(start+budget_s,deadline_monotonic-.15) if deadline_monotonic is not None else start+budget_s
    text=baseline['patch_v'];original=text;cost=eco_patch_cost(text)['cost'];original_cost=cost
    proof=baseline['artifact_application'];attempts=[];selected_source='baseline'
    def finish(reason):
        h=hashlib.sha256(text.encode()).hexdigest()
        report={'status':'improved' if cost<original_cost else 'not-improved','original_cost':original_cost,
                'selected_cost':cost,'strict_cost_bound':max(0,original_cost-1),'search_cost_cap':32,
                'search_cost_cap_scope':'joint-library phases only; incumbent phases retain arbitrary total target sets, with component groups up to8 and full actual cost bounds',
                'improved':cost<original_cost,'selected_source':selected_source,'attempts':attempts,
                'source_sharing':{'requested':source_sharing,'eligible':1<=original_cost-1<=2,'pool_cap':sharing_pool_cap,'target_limit':'all considered points; max_targets applies to other joint-library modes'},
                'shared_material':{'requested':shared_material,'max_search_cost':8,'pool_cap':pool_cap},
                'relocate_cuts':{'requested':relocate_cuts,'site_cap_per_subset':pool_cap,'max_drops':min(3,max_targets),'sat_query_cap':max_iterations},
                'reason':reason,'seconds':time.monotonic()-start,
                'scope':'bounded incumbent-cone, component, source-sharing, shared material and cut-relocation resynthesis; no global optimum or infeasibility claim'}
        return {'status':'proved','cec':'equiv','patch_v':text,'patch_cost_audit':eco_patch_cost(text),
                'artifact_application':proof,'improvement':report,'staged':False,
                'baseline_reference':{k:baseline[k] for k in ('source_evidence_id','source_revision','artifact_sha256')},
                'proof_reuse':{'evidence_id':baseline['source_evidence_id'],
                    'scope':'host-authenticated exact original-G1/R2 artifact certificate; selected baseline only'} if selected_source=='baseline' else None,
                'next':'explicitly export this evidence/artifact SHA to select the returned bytes; session patch staging is unchanged'}
    if cost<=1:return finish('no positive-cost candidate strictly below current cost in this library')
    if time.monotonic()>=deadline:return finish('improvement budget exhausted before search')
    try:
        case=Case2021(str(directory));source_sha=baseline['artifact_application']['raw_source']['source_sha256'];patch=parse_verilog_netlist(text);names={logical(n):b for b,n in case.g1.net_names.items()}
        points=[names[logical(w.name)] for w in patch.out_words]
        modes=[('selected-points',points),('automatic',None)] if 1<=len(points)<=8 else [('automatic',None)]
        if local_resubstitution:modes.insert(0,('incumbent-local',None))
        if component_resynthesis:modes.insert(0,('incumbent-component',None))
        if relocate_cuts:modes.insert(0,('incumbent-relocate',None))
        if shared_material:modes.insert(0,('incumbent-material',None))
        if source_sharing and 1<=cost-1<=2:modes.insert(0,('incumbent-sharing',None))
        search_fractions = {'incumbent-sharing': .6, 'incumbent-component': .4, 'incumbent-material': .4,
                            'incumbent-relocate': .4}
        for index,(mode,targets) in enumerate(modes):
            left=deadline-time.monotonic()
            if cost<=1 or left<.25:break
            # Reserve time for BOTH graph and independent raw-source checks.
            # One SAT query cannot consume the saved baseline or full call.
            fraction = search_fractions.get(mode, .6/(len(modes)-index))
            search_seconds = max(.001,left*fraction)
            settings={'target_bits':targets,'pool_cap':pool_cap,'support_cap':support_cap,
                      'max_targets':max_targets,'max_cost':cost-1 if mode in ('incumbent-component','incumbent-relocate') else min(32,cost-1),'family':family,
                      'max_iterations':max_iterations,'budget_s':search_seconds}
            if mode in ('incumbent-local','incumbent-component','incumbent-relocate'):settings.update(strategy=mode,incumbent_patch_v=text)
            if mode=='incumbent-local':settings['observability_dont_cares']=observability_dont_cares
            if mode=='incumbent-component':settings['component_target_names']=component_targets
            if mode=='incumbent-sharing':settings={'strategy':mode,'incumbent_patch_v':text,'pool_cap':sharing_pool_cap,'max_cost':cost-1,'max_iterations':max_iterations,'budget_s':search_seconds}
            if mode=='incumbent-material':
                settings.update(strategy=mode,incumbent_patch_v=text,max_cost=min(8,cost-1))
            row={'mode':mode,'max_cost':settings['max_cost'],'budget_seconds':search_seconds};attempts.append(row)
            answer=search_runner(settings,search_seconds);proposal=answer.get('result',{});row['search']=proposal
            if answer.get('timeout') or answer.get('error'):
                row.update(status='unknown',reason=answer.get('reason'));continue
            candidates=proposal.get('candidates') if 'candidates' in proposal else [proposal]
            if not proposal.get('ok') or not isinstance(candidates,list):row['status']='unknown';continue
            row['candidate_checks']=[]
            for candidate_proposal in candidates[:8]:
                if not isinstance(candidate_proposal,dict):continue
                candidate=candidate_proposal.get('patch_verilog')
                if not isinstance(candidate,str):continue
                try:candidate_cost=eco_patch_cost(candidate)['cost']
                except (ValueError,TypeError,IndexError) as exc:
                    row['candidate_checks'].append({'status':'unsupported','reason':str(exc)[:500]});continue
                candidate_sha=hashlib.sha256(candidate.encode()).hexdigest()
                check={'candidate_cost':candidate_cost,'artifact_sha256':candidate_sha};row['candidate_checks'].append(check)
                if candidate_cost>=cost:check.update(status='not-cheaper',reason='actual source cost failed strict bound');continue
                left=deadline-time.monotonic()
                if left<=0:check.update(status='unknown',reason='no candidate proof budget');break
                candidate_proof=prove(case,candidate,min(abc_timeout,left/2))
                check['artifact_application']=candidate_proof;check['status']=candidate_proof['status']
                # Legacy single-proposal fields stay available; the complete
                # list is authoritative when a local phase emits several.
                row.update(check)
                if candidate_proof['status']!='proved':continue
                if (candidate_proof.get('artifact_sha256')!=candidate_sha
                    or candidate_proof.get('raw_source',{}).get('status')!='proved'
                    or candidate_proof.get('raw_source',{}).get('source_sha256')!=source_sha
                    or candidate_proof.get('raw_source',{}).get('artifact_sha256')!=candidate_sha):
                    check.update(selection_status='rejected',selection_reason='certificate artifact/source binding mismatch');continue
                if time.monotonic()>=deadline:
                    check.update(selection_status='rejected',selection_reason='candidate proof completed after improvement deadline');continue
                text,proof,cost,selected_source=candidate,candidate_proof,candidate_cost,mode
                check.update(selected=True,selection_status='selected')
        return finish('search phases completed or budget exhausted; retained best independently proved selection')
    except Exception as exc:return finish(f'{type(exc).__name__}: {exc}'[:1500])
