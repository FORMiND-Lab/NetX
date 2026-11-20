"""Exact bounded equality of two complete output words in one Boolean view.

All independent PI bits are enumerated once, as a contiguous binary counter.
No word arithmetic, fitted expression, sampled equality, prior solved label,
or partial coverage can establish equivalence. The enclosing worker owns the hard process deadline.
"""
import hashlib,math,sys,time
import numpy as np
from netx.poly.adders import _snapshot,view_digest
from netx.circuit.sim import simulate
from netx.verify.cec import _pack


_FULL_LANE = np.uint64(0xffffffffffffffff)
# Bit 0 of each lane corresponds to the first binary-counter assignment.
_LOW_COUNTER_MASKS = (
    0xaaaaaaaaaaaaaaaa, 0xcccccccccccccccc, 0xf0f0f0f0f0f0f0f0,
    0xff00ff00ff00ff00, 0xffff0000ffff0000, 0xffffffff00000000,
)


def _counter_inputs(pis, start, count):
    lanes = (count + 63) // 64
    if start % 64 == 0 and count % 64 == 0:
        # The first six counter bits repeat within each lane. Higher bits are
        # constant within a lane and become the bits of the lane index.
        lane_index = np.arange(start // 64, start // 64 + lanes, dtype=np.uint64)
        inputs = {net: np.full(lanes, mask, dtype=np.uint64)
                  for net, mask in zip(pis, _LOW_COUNTER_MASKS)}
        for bit, net in enumerate(pis[6:]):
            inputs[net] = ((lane_index >> np.uint64(bit)) & np.uint64(1)) * _FULL_LANE
        return inputs

    # Keep arbitrary chunk boundaries and the existing zero-filled padding.
    index = np.arange(start, start + count, dtype=np.uint64)
    return {net: _pack((index >> np.uint64(bit)) & np.uint64(1), lanes)
            for bit, net in enumerate(pis)}


def prove_pair(nl,timeout=180,*,max_patterns=1<<25,chunk_patterns=1<<16,progress=None):
    start_time=time.monotonic();report={'status':'unknown','complete':False,
        'method':'exhaustive-actual-boolean-graph-word-pair','covered_patterns':0,
        'chunks':0,'counterexample':None,
        'scope':'Every raw assignment to every independent PI of this supplied graph; exactly both complete output words. Free-cut refutation is not a whole-design refutation.'}
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout<=0:
        raise ValueError('positive finite timeout required')
    if type(max_patterns) is not int or not 1<=max_patterns<=1<<25:
        raise ValueError('pattern bound must be an integer in1..2^25')
    if type(chunk_patterns) is not int or not 1<=chunk_patterns<=1<<16:
        raise ValueError('chunk bound must be an integer in1..2^16')
    deadline=start_time+timeout;chain='0'*64
    def remaining():
        if time.monotonic()>=deadline:raise TimeoutError('complete actual-pair enumeration deadline')
    try:
        if sys.byteorder!='little':raise ValueError('requires little-endian packed-lane runtime')
        n=_snapshot(nl)
        if len(n.out_words)!=2 or n.out_words[0].width!=n.out_words[1].width:
            raise ValueError('exactly two equal-width complete output words required')
        if len(n.gates)>20000:raise ValueError('gate bound20000')
        if len(n.pis)>25:raise ValueError('independent PI bit bound25')
        total=1<<len(n.pis);report.update(planned_patterns=total,pi_bits=len(n.pis),view_digest=view_digest(n),
            max_patterns=max_patterns,chunk_patterns=chunk_patterns,gate_count=len(n.gates),gate_lane_work=0,
            input_bit_order=[{'word':w.name,'bit':i,'net':b} for w in n.in_words for i,b in enumerate(w.bits)])
        if total>max_patterns:raise ValueError('complete input domain exceeds pattern bound')
        lhs,rhs=n.out_words;topo=len(n.topo_gates())
        for start in range(0,total,chunk_patterns):
            remaining();count=min(chunk_patterns,total-start);lanes=(count+63)//64
            inputs=_counter_inputs(n.pis,start,count)
            values=simulate(n,inputs,lanes);remaining()
            difference=np.zeros(lanes,dtype=np.uint64);out_hash=hashlib.sha256()
            for a,b in zip(lhs.bits,rhs.bits):
                difference|=values[a]^values[b]
                out_hash.update(values[a].tobytes());out_hash.update(values[b].tobytes())
            if count%64:difference[-1]&=np.uint64((1<<(count%64))-1)
            report['covered_patterns']+=count;report['chunks']+=1;report['gate_lane_work']+=topo*lanes
            chain=hashlib.sha256((chain+str(start)+':'+str(count)+':'+out_hash.hexdigest()).encode()).hexdigest()
            report['coverage_digest']=chain
            wrong=np.flatnonzero(difference)
            if len(wrong):
                lane=int(wrong[0]);bits=int(difference[lane]);offset=(bits&-bits).bit_length()-1
                pattern=start+lane*64+offset;assert start<=pattern<start+count
                raw={};position=0
                for w in n.in_words:
                    raw[w.name]=(pattern>>position)&((1<<w.width)-1);position+=w.width
                # Values come directly from this actual bit-graph evaluation.
                value=lambda w:sum(((int(values[b][lane])>>offset)&1)<<i for i,b in enumerate(w.bits))
                actual=[value(lhs),value(rhs)];assert actual[0]!=actual[1]
                remaining();report.update(status='refuted',counterexample=raw,counterexample_pattern=pattern,
                    counterexample_outputs=actual,reason='Actual supplied output words differ on the recorded raw PI assignment')
                break
            remaining()
            if progress is not None:progress(dict(report))
        else:
            remaining()
            if report['covered_patterns']!=total:raise ValueError('incomplete input coverage')
            report.update(status='proved',complete=True)
    except (ValueError,KeyError,TypeError,RecursionError,TimeoutError,MemoryError) as exc:
        report.update(status='unknown',complete=False,reason=type(exc).__name__+': '+str(exc))
    if time.monotonic()>=deadline:
        report.update(status='unknown',complete=False,reason='Result observed at/after complete enumeration deadline')
    report['seconds']=time.monotonic()-start_time
    return report
