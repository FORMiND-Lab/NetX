"""Bounded original-graph difference witnesses; no equivalence admission."""
from ..sat.engine import Tseitin,SatSolver
from ..sat.equiv import _shared_pi
from .constant_repair import _values


def differences(a,b,*,conflicts=50000,max_checks=32,max_witnesses=8,check=lambda:None):
    for name,value,maximum in [('conflicts',conflicts,1000000),('max_checks',max_checks,128),('max_witnesses',max_witnesses,16)]:
        if type(value) is not int or not 1<=value<=maximum:raise ValueError(name+' outside bounded range')
    for field in ('in_words','out_words'):
        if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('care seed interface mismatch')
    check();enc=Tseitin();names,api,bpi=_shared_pi(enc,a,b);left=enc.encode(a,api);check();right=enc.encode(b,bpi)
    by_name={w.name:w for w in b.out_words};queries=[]
    # Round-robin public words rather than spending all checks on one wide PO.
    for bit in range(max((w.width for w in a.out_words),default=0)):
        for word in a.out_words:
            if bit>=word.width:continue
            d=enc.cnf.new_var();enc.cnf.gate_xor2(d,left[word.bits[bit]],right[by_name[word.name].bits[bit]])
            queries.append((word.name,bit,d))
    result={'status':'observed','witnesses':[],'queries':[],'total_output_bits':len(queries),'limits':{'conflicts':conflicts,'max_checks':max_checks,'max_witnesses':max_witnesses,'clauses':2000000},'proof_admission':False,'scope':'Replayed concrete original G1/R2 parsed-graph difference seeds only. No raw-source bridge, equivalence or patch feasibility admission.'}
    if len(enc.cnf.clauses)>2000000:result['reason']='care seed CNF clause bound';return result
    solver=SatSolver(enc.cnf);seen=set()
    try:
        for name,bit,d in queries[:max_checks]:
            check();answer=solver.solve([d],conflicts=conflicts)
            observation={'output_bit':[name,bit],'status':'sat' if answer is True else 'unsat' if answer is False else 'unknown'}
            if answer is True:
                inputs={w.name:sum(int(solver.value(names[w.name,i]))<<i for i in range(w.width)) for w in a.in_words}
                av,bv=_values(a,inputs),_values(b,inputs)
                if not (((av[name][0]^bv[name][0])>>bit)&1):raise ValueError('care seed model fails independent original-graph replay')
                observation.update(inputs=inputs,resimulation_checked=True)
                key=tuple(sorted(inputs.items()))
                if key not in seen:
                    seen.add(key);result['witnesses'].append({'inputs':inputs,'output_bit':[name,bit],'resimulation_checked':True})
            result['queries'].append(observation)
            if len(result['witnesses'])>=max_witnesses:break
        result.update(status='candidate' if result['witnesses'] else 'observed',checked_output_bits=len(result['queries']),truncated=len(result['queries'])<len(queries),unknown_checks=sum(q['status']=='unknown' for q in result['queries']))
        return result
    finally:solver.close()
