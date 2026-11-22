"""Resubstitute patch logic using stable original-G1 signals.

Matches are certified over shared original inputs, not independent patch ports.
Acceptance therefore requires proof of the actual whole patched design.
"""
from __future__ import annotations
import hashlib
import time
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.patch_artifact import apply,verify,logical
from netx.eco.functional import _forward_reachable,vid
from netx.sat.structural_match import verified_matches


def optimize(case,text,timeout=30.):
    started=time.monotonic()
    digest=lambda value:hashlib.sha256(value.encode()).hexdigest()
    report={'status':'unknown','method':'SAT-certified stable-G1 resubstitution + actual application CEC',
            'original_sha256':digest(text)}
    try:
        original=eco_patch_cost(text)['cost'];report['original_cost']=original
        patch=parse_verilog_netlist(text);composed,mapping=apply(case.g1,text,return_mapping=True)
        g1names={logical(name):bit for bit,name in case.g1.net_names.items()}
        targets={g1names[logical(w.name)] for w in patch.out_words}
        unstable=_forward_reachable(case.g1,targets)
        eligible=set(case.g1.net_names)-unstable
        drivers=patch.driver_map()
        matching_deadline=started+timeout/2
        matches=verified_matches(case.g1,composed,lanes=16,eligible_a=eligible,
                                 eligible_b={mapping[bit] for bit in drivers},
                                 deadline=matching_deadline)
        report['stable_matches']=len(matches)
        report['matching_budget_seconds']=timeout/2
        report['matching_deadline_reached']=time.monotonic()>=matching_deadline
        report['matching_budget_scope']='cooperative checks between phases/SAT queries; worker enforces hard call deadline'
        if time.monotonic()-started>=timeout:return text,dict(report,reason='matching exhausted budget')
        outputs={w.bits[0]:logical(w.name) for w in patch.out_words}
        inputs={w.bits[0]:logical(w.name) for w in patch.in_words}
        labels=dict(outputs);used=set(g1names)|set(patch.net_names.values())|set(outputs.values())
        ports=set();wires=[];body=[];cache={};inversions={}
        def fresh():
            name='netx_context_'+str(len(used))
            while name in used:name+='x'
            used.add(name);wires.append(name);return name
        def gate(kind,out,ins):
            signals=[v if v in ("1'b0","1'b1") else vid(v) for v in [out,*ins]]
            body.append(f"  {kind} netx_c{len(body)}({', '.join(signals)});")
        def old_leaf(bit,inverted):
            if bit==case.g1.const0:return "1'b1" if inverted else "1'b0"
            if bit==case.g1.const1:return "1'b0" if inverted else "1'b1"
            name=logical(case.g1.net_names[bit]);ports.add(name)
            if not inverted:return name
            if name not in inversions:
                output=fresh();gate('not',output,[name]);inversions[name]=output
            return inversions[name]
        def ref(bit):
            if bit==patch.const0:return "1'b0"
            if bit==patch.const1:return "1'b1"
            if bit in cache:return cache[bit]
            if bit in inputs:
                name=inputs[bit];ports.add(name)
            elif mapping[bit] in matches:
                name=old_leaf(*matches[mapping[bit]])
            else:
                g=drivers[bit];ins=[ref(i) for i in g.ins]
                name=labels.get(bit)
                if name is None:name=fresh()
                gate(g.kind,name,ins)
            cache[bit]=name;return name
        for bit,name in outputs.items():
            source=ref(bit)
            if source!=name:gate('buf',name,[source])
        if ports & set(outputs.values()):raise ValueError('context input aliases a patch output')
        names=list(outputs.values())+sorted(ports)
        lines=['module top_eco('+', '.join(vid(n) for n in names)+');']
        lines += ['  output '+vid(n)+';' for n in outputs.values()]
        lines += ['  input '+vid(n)+';' for n in sorted(ports)]
        lines += ['  wire '+vid(n)+';' for n in wires]
        candidate='\n'.join(lines+body+['endmodule'])+'\n'
        cost=eco_patch_cost(candidate)['cost'];report['candidate_cost']=cost
        if cost>=original:return text,dict(report,status='not-improved',selected_cost=original)
        left=timeout-(time.monotonic()-started)
        if left<=0:return text,dict(report,reason='candidate generation exhausted budget')
        proof=verify(case,candidate,left);report['artifact_application']=proof
        if proof['status']!='proved':return text,dict(report,reason='contextual candidate not proved; retained original')
        return candidate,dict(report,status='proved',selected_cost=cost,artifact_sha256=digest(candidate))
    except Exception as exc:
        return text,dict(report,reason=f'{type(exc).__name__}: {exc}'[:1500])
