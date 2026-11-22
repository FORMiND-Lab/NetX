"""Local scalar-patch resubstitution over correlated original-G1 signals.

Keeps arbitrary incumbent target sets and all unaffected patch logic.
A target can be removed when reconnecting its old driver passes the local
SAT check and the full raw-source proof.
Sampling proposes. SAT filters node equality or public-output observability
inside the incumbent graph. The caller must prove the full raw-source patch.
"""
from __future__ import annotations
import hashlib
import itertools
import math
import time
import numpy as np
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.sim import simulate
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.patch_artifact import apply,logical
from netx.eco.functional import vid,_forward_reachable
from netx.eco.joint_resubstitution import _FAMILY,_gate
from netx.sat.engine import Tseitin,SatSolver


def emit(patch,root,option,*,omit_output=None,input_bindings=None):
    """Replace one cone and optionally stop rectifying one redundant output.

    Dropping y reconnects original G1.y. Existing y_in imports must then use y,
    while imports for remaining targets keep their old-driver _in convention.
    Physical input bindings are checked again after actual patch composition.
    """
    original_outputs={w.bits[0]:logical(w.name) for w in patch.out_words}
    if omit_output is not None and (omit_output!=root or root not in original_outputs or len(original_outputs)<=1):
        raise ValueError('cannot omit this patch target')
    omitted=original_outputs.get(omit_output)
    outputs={b:n for b,n in original_outputs.items() if b!=omit_output}
    def import_name(name):return omitted if omitted is not None and name==omitted+'_in' else name
    inputs={w.bits[0]:logical(w.name) for w in patch.in_words}
    used=set(patch.net_names.values())|set(outputs.values())|{n for n,b in option['inputs']}
    wires=[];body=[];imports={};cache={};drivers=patch.driver_map()
    def fresh():
        n='netx_local_'+str(len(used))
        while n in used:n+='x'
        used.add(n);wires.append(n);return n
    def external(name,bit=None):
        if bit is None and input_bindings is not None:bit=input_bindings[name]
        name=import_name(name)
        if name in outputs.values():raise ValueError('local import collides with patch output')
        if name in imports and bit is not None and imports[name] not in (None,bit):raise ValueError('ambiguous local import')
        if name not in imports or bit is not None:imports[name]=bit
        return name
    def gate(kind,out,args):
        ref=lambda n:n if n in ("1'b0","1'b1") else vid(n)
        body.append(kind+' netx_l'+str(len(body))+'('+', '.join(ref(n) for n in [out]+args)+');')
    def ref(bit):
        if bit==patch.const0:return "1'b0"
        if bit==patch.const1:return "1'b1"
        if bit in cache:return cache[bit]
        if bit in inputs:value=external(inputs[bit])
        elif bit==root:
            kind=option['kind']
            if kind=='const':value="1'b"+str(option['value'])
            else:
                args=[]
                for (n,b),inv in zip(option['inputs'],option['inverted']):
                    n=external(n,b)
                    if inv:z=fresh();gate('not',z,[n]);n=z
                    args.append(n)
                if kind=='buf':value=args[0]
                else:value=outputs[bit] if bit in outputs else fresh();gate(kind,value,args)
        else:
            g=drivers[bit];args=[ref(n) for n in g.ins];value=outputs[bit] if bit in outputs else fresh();gate(g.kind,value,args)
        cache[bit]=value;return value
    for bit,name in outputs.items():
        value=ref(bit)
        if value!=name:gate('buf',name,[value])
    names=list(outputs.values())+list(imports)
    lines=['module top_eco('+', '.join(vid(n) for n in names)+');']
    lines+=['output '+vid(n)+';' for n in outputs.values()]
    lines+=['input '+vid(n)+';' for n in imports]
    lines+=['wire '+vid(n)+';' for n in wires]
    return '\n'.join(lines+body+['endmodule'])+'\n',imports


def _packed_signature(values):
    return int.from_bytes(values.astype('<u8', copy=False).tobytes(), 'little')


def _witness_signature(option, values, mask):
    """Evaluate a replacement on the packed exact SAT witnesses."""
    kind = option['kind']
    if kind == 'const':
        return mask if option['value'] else 0
    args = [values[bit] ^ mask if inv else values[bit]
            for (_, bit), inv in zip(option['inputs'], option['inverted'], strict=True)]
    if kind == 'buf':
        return args[0]
    if kind == 'not':
        return args[0] ^ mask
    a, b = args
    if kind in ('and', 'nand'):
        value = a & b
    elif kind in ('or', 'nor'):
        value = a | b
    else:
        value = a ^ b
    return value ^ mask if kind in ('nand', 'nor', 'xnor') else value


def _observability_literal(solver, gates, literals, root, public_outputs):
    """Compare the incumbent with a copy whose local root is flipped."""
    flipped = {root: -literals[root]}
    for gate in gates:
        if gate.out == root or not any(net in flipped for net in gate.ins):
            continue
        inputs = [flipped.get(net, literals[net]) for net in gate.ins]
        flipped[gate.out] = solver.new_var()
        _gate(solver, gate.kind, flipped[gate.out], inputs)
    differences = []
    for net in public_outputs:
        if net in flipped:
            changed = solver.new_var()
            solver.gate_xor2(changed, literals[net], flipped[net])
            differences.append(changed)
    observed = solver.new_var()
    solver.gate_or(observed, differences)
    return observed


def propose(case,text,*,pool_cap=32,max_candidates=8,max_sat_checks=64,budget_s=10.,family='binary',
            observability_dont_cares=False):
    for name,value,cap in [('pool_cap',pool_cap,64),('max_candidates',max_candidates,8),('max_sat_checks',max_sat_checks,128)]:
        if type(value) is not int or not 1<=value<=cap:raise ValueError(name+' outside configured bounds')
    if family not in ('unary','binary') or type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not 0<budget_s<=1800:raise ValueError('invalid local family or budget')
    if type(observability_dont_cares) is not bool:
        raise ValueError('observability_dont_cares must be boolean')
    start=time.monotonic();deadline=start+budget_s;old_cost=eco_patch_cost(text)['cost'];patch=parse_verilog_netlist(text)
    composed,mapping=apply(case.g1,text,return_mapping=True)
    original_names={logical(n):b for b,n in case.g1.net_names.items()}
    targets={original_names[logical(w.name)] for w in patch.out_words}
    stable=set(case.g1.net_names)-_forward_reachable(case.g1,targets)
    inputs=[(logical(w.name),mapping[w.bits[0]]) for w in patch.in_words]
    rng=np.random.default_rng(230177);lanes=4
    values={n:rng.integers(0,2**64,size=lanes,dtype=np.uint64) for n in composed.pis}
    # Zero/all-one are included in addition to random packed stimuli. Samples
    # are only a filter; every retained match also receives an exact SAT query.
    for a in values.values():a[0]&=~np.uint64(1);a[0]|=np.uint64(2)
    needed,gates=patch.fanin_cone(patch.pos)
    # Old target drivers and dead patch roots may no longer feed a public PO.
    # Probe them explicitly in this private copy; the authoritative G1/R2 and
    # the candidate's eventual full-output proof are not modified.
    public_outputs=tuple(composed.pos)
    composed.pos=list(dict.fromkeys(composed.pos+list(targets)+[mapping[n] for n in needed]))
    if hasattr(composed,'_topo_cache'):delattr(composed,'_topo_cache')
    actual=simulate(composed,values,lanes)
    packed = {net: _packed_signature(value) for net, value in actual.items()}
    all_samples = (1 << (64 * lanes)) - 1
    target_roots={w.bits[0]:logical(w.name) for w in patch.out_words}
    input_bindings=dict(inputs)
    roots=sorted((g.out for g in gates),key=lambda n:(-len(patch.fanin_cone([n])[1]),n))[:64]
    fanout={}
    for g in case.g1.gates:
        for n in g.ins:fanout.setdefault(n,[]).append(g.out)
    candidates=[];seen=set();checks=0;sample_matches=0;examined=0;solver=None;lits=None
    observability = {}
    witness_count = witness_rejections = 0
    exact_check = 'public-output observability' if observability_dont_cares else 'node equality'
    def finish(reason):
        if solver is not None:
            solver.close()
        candidates.sort(key=lambda p:(p['cost'],p['artifact_sha256']))
        return {'status':'candidate' if candidates else 'unknown','ok':bool(candidates),'candidates':candidates,
                'method':'incumbent-cone resubstitution with original-signal correlation',
                'incumbent_cost':old_cost,'incumbent_targets':len(targets),'roots_examined':examined,'roots_total':len(roots),
                'pool_cap':pool_cap,'max_candidates':max_candidates,'sample_matches':sample_matches,
                'sat_checks':checks,'reason':reason,'seconds':time.monotonic()-start,
                'observability_dont_cares':observability_dont_cares,
                'observability_counterexamples':witness_count,'witness_rejections':witness_rejections,
                'scope':f'SAT {exact_check} in parsed incumbent; emitted candidates require full graph/raw-source proof'}
    def find_mismatch(root,option):
        nonlocal solver,lits,checks
        if solver is None:
            enc=Tseitin();pis={n:enc.cnf.new_var() for n in composed.pis};lits=enc.encode(composed,pis);solver=SatSolver(enc.cnf)
        if option['kind']=='const':rhs=None
        else:
            args=[-lits[b] if inv else lits[b] for (n,b),inv in zip(option['inputs'],option['inverted'])]
            if option['kind']=='buf':rhs=args[0]
            elif option['kind']=='not':rhs=-args[0]
            else:rhs=solver.new_var();_gate(solver,option['kind'],rhs,args)
        checks+=1
        left=lits[mapping[root]]
        if rhs is None:assumption=left if option['value']==0 else -left
        else:assumption=solver.new_var();solver.gate_xor2(assumption,left,rhs)
        assumptions = [assumption]
        if observability_dont_cares:
            if root not in observability:
                observability[root] = _observability_literal(
                    solver, composed.topo_gates(), lits, mapping[root], public_outputs)
            # A Boolean substitute can only matter when its value differs
            # and flipping the original root changes a public output.
            assumptions.append(observability[root])
        return solver.solve(assumptions)
    for root in roots:
        examined+=1
        if time.monotonic()>=deadline:return finish('local budget exhausted')
        cone,_=patch.fanin_cone([root]);dep=[(logical(w.name),mapping[w.bits[0]]) for w in patch.in_words if w.bits[0] in cone]
        near=[]
        for n,b in dep:
            near.extend(x for x in fanout.get(b,[]) if x in stable)
        for n in list(near):near.extend(x for x in fanout.get(n,[]) if x in stable)
        extras=[(logical(case.g1.net_names[b]),b) for b in dict.fromkeys(near) if b in actual]
        # Prioritize this root's original driver even if the incumbent already
        # imports more signals than pool_cap; it can expose a redundant cut.
        own=[] if root not in target_roots else [(target_roots[root]+'_in',original_names[target_roots[root]])]
        pool=list(dict.fromkeys(own+dep+inputs+extras))
        composed_root = mapping[root]
        target_value = actual[composed_root]
        care_mask = all_samples
        if observability_dont_cares:
            downstream = _forward_reachable(composed, {composed_root})
            # The SAT check evaluates the substitute on the old circuit.
            # Its operands must have the same value after the root changes.
            pool = [item for item in pool if item[1] not in downstream]
            flipped = simulate(composed, values, lanes, forced={composed_root: ~target_value})
            care = np.zeros(lanes, dtype=np.uint64)
            for net in public_outputs:
                care |= actual[net] ^ flipped[net]
            care_mask = _packed_signature(care)
        pool = pool[:pool_cap]
        sample_signatures = {bit: packed[bit] & care_mask for _, bit in pool}
        wanted = packed[composed_root] & care_mask
        signatures = dict.fromkeys([composed_root, *(bit for _, bit in pool)], 0)
        witness_mask = 0
        def options():
            for v in (0,1):yield {'kind':'const','value':v,'inputs':[],'inverted':[]},care_mask if v else 0
            for item in pool:
                value=sample_signatures[item[1]]
                for kind,out in [('buf',value),('not',value ^ care_mask)]:yield {'kind':kind,'inputs':[item],'inverted':[False]},out
            if family=='binary':
                for x,y in itertools.combinations(pool,2):
                    left,right=sample_signatures[x[1]],sample_signatures[y[1]]
                    for kind,ix,iy in _FAMILY:
                        a=left ^ care_mask if ix else left
                        b=right ^ care_mask if iy else right
                        v=a&b if kind in ('and','nand') else a|b if kind in ('or','nor') else a^b
                        if kind in ('nand','nor','xnor'):v ^= care_mask
                        yield {'kind':kind,'inputs':[x,y],'inverted':[bool(ix),bool(iy)]},v
        for index,(option,value) in enumerate(options()):
            if index%64==0 and time.monotonic()>=deadline:return finish('local budget exhausted')
            if value != wanted:continue
            sample_matches+=1
            if witness_mask and _witness_signature(option, signatures, witness_mask) != signatures[composed_root]:
                witness_rejections += 1
                continue
            try:
                variants=[None]
                if (root in target_roots and len(target_roots)>1 and option['kind']=='buf'
                    and option['inputs']==[(target_roots[root]+'_in',original_names[target_roots[root]])]):
                    variants.insert(0,root)
                prepared=[]
                for omitted in variants:
                    candidate,imports=emit(patch,root,option,omit_output=omitted,input_bindings=input_bindings)
                    cost=eco_patch_cost(candidate)['cost'];h=hashlib.sha256(candidate.encode()).hexdigest()
                    if cost<old_cost and h not in seen:prepared.append((candidate,imports,cost,h,omitted))
                if not prepared:continue
                if checks>=max_sat_checks:return finish('SAT match-query limit')
                result = find_mismatch(root, option)
                if result is not False:
                    if result is True and observability_dont_cares:
                        # This model already satisfies the exact care condition
                        # for this root. Reuse it against all later replacements.
                        marker = witness_mask + 1
                        witness_mask |= marker
                        for bit in signatures:
                            if solver.value(lits[bit]):
                                signatures[bit] |= marker
                        witness_count += 1
                    continue
                for candidate,imports,cost,h,omitted in prepared:
                    try:
                        _,newmap=apply(case.g1,candidate,return_mapping=True);parsed=parse_verilog_netlist(candidate)
                        # Reconnect all imports by original physical identity,
                        # including _in renames for an omitted target. SAT alone
                        # cannot rule out cycles introduced by reconnection.
                        for w in parsed.in_words:
                            name=logical(w.name);expected=imports[name]
                            if expected is None or newmap[w.bits[0]]!=expected:raise ValueError('local input mapping mismatch')
                    except ValueError:continue
                    seen.add(h);candidates.append({'status':'candidate','patch_verilog':candidate,'cost':cost,
                        'artifact_sha256':h,'root':patch.net_names[root],'replacement':option,
                        'removed_target':target_roots[omitted] if omitted is not None else None,
                        'target_count':len(parsed.out_words),
                        'node_check':f'UNSAT {exact_check} violation in parsed incumbent; actual artifact unproved'})
                    if len(candidates)>=max_candidates:return finish('candidate limit')
            except ValueError:continue
    candidates.sort(key=lambda p:(p['cost'],p['artifact_sha256']));return finish('bounded local proposals exhausted')
