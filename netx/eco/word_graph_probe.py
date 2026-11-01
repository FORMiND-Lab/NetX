"""Bounded parsed-graph qualification; independent raw-source proof is external."""
import time
from ..sat.engine import Tseitin,SatSolver
from ..sat.equiv import _shared_pi
from .constant_repair import _values


def probe(a,b,conflicts=50000):
    for field in ('in_words','out_words'):
        if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('parsed word-graph interface mismatch')
    start=time.monotonic();enc=Tseitin();names,api,bpi=_shared_pi(enc,a,b);left=enc.encode(a,api);right=enc.encode(b,bpi);other={w.name:w for w in b.out_words};diff=[]
    for w in a.out_words:
        for x,y in zip(w.bits,other[w.name].bits):d=enc.cnf.new_var();enc.cnf.gate_xor2(d,left[x],right[y]);diff.append(d)
    different=enc.cnf.new_var();enc.cnf.gate_or(different,diff)
    if len(enc.cnf.clauses)>2000000:return {'status':'unknown','reason':'parsed-graph clause bound','proof_admission':False}
    solver=SatSolver(enc.cnf)
    try:
        answer=solver.solve([different],conflicts=conflicts);witness=None
        if answer:
            witness={w.name:sum(int(solver.value(names[w.name,i]))<<i for i in range(w.width)) for w in a.in_words}
            if _values(a,witness)==_values(b,witness):raise ValueError('word parsed-graph counterexample failed actual simulation')
        return {'status':'refuted' if answer else 'proved' if answer is False else 'unknown','method':'bounded-parsed-all-output-sat','conflicts':conflicts,'counterexample':witness,'counterexample_replayed':answer is True,'seconds':time.monotonic()-start,'proof_admission':False,'scope':'Exact parsed all-output graph only; raw G1/R2 source bridge not checked. No IR or complete-artifact admission.'}
    finally:solver.close()
