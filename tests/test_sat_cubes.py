import itertools
from netx.sat.learn import Instance,Resynthesizer


class Care:
    def __init__(self,width,kind='or',care_bit=None):self.width=width;self.kind=kind;self.care_bit=care_bit
    def instance(self,enc,tag):
        p=[enc.cnf.new_var() for _ in range(self.width)];out=enc.cnf.new_var()
        if self.kind=='or':enc.cnf.gate_or(out,p)
        elif self.kind=='and':enc.cnf.gate_and(out,p)
        elif self.kind=='parity':
            value=p[0]
            for bit in p[1:]:
                v=enc.cnf.new_var();enc.cnf.gate_xor2(v,value,bit);value=v
            enc.cnf.eq(out,value)
        onset,offset=out,-out
        if self.care_bit is not None:
            onset=enc.cnf.new_var();offset=enc.cnf.new_var()
            enc.cnf.gate_and(onset,[p[self.care_bit],out]);enc.cnf.gate_and(offset,[p[self.care_bit],-out])
        return Instance({(f'p{i}',0):bit for i,bit in enumerate(p)},onset,offset,dict(enumerate(p)))
    def infeasible_literal(self,*args):return None


def value(cubes,bits):return any(all(v is None or v==b for v,b in zip(c,bits)) for c in cubes)


def test_wide_independent_onset_is_covered_without_truth_table_enumeration():
    # 2**31 positive assignments, covered by only 32 one-literal cubes.
    r=Resynthesizer(Care(32),range(32));cubes=r.exact_cubes(list(range(32)),max_cubes=32)
    assert len(cubes)==32 and all(sum(x is not None for x in c)==1 for c in cubes)
    assert not value(cubes,[0]*32)
    for i in range(32):assert value(cubes,[int(j==i) for j in range(32)])


def test_cover_matches_exhaustive_truth_tables_and_invalid_support_fails():
    for kind in ('or','and','parity'):
        r=Resynthesizer(Care(5,kind),range(5));cubes=r.exact_cubes(list(range(5)))
        assert cubes is not None
        for bits in itertools.product((0,1),repeat=5):
            expected=any(bits) if kind=='or' else all(bits) if kind=='and' else sum(bits)%2
            assert value(cubes,bits)==bool(expected)
    assert r.exact_cubes([0,1]) is None
    assert r.exact_cubes(list(range(5)),max_cubes=2) is None


def test_dont_cares_can_generalize_to_constant_and_unknown_never_completes(monkeypatch):
    r=Resynthesizer(Care(5,'or',care_bit=0),range(5))
    assert r.exact_cubes(list(range(5)))==[(None,)*5]
    from netx.sat import learn
    monkeypatch.setattr(learn.SatSolver,'solve',lambda *args:None)
    assert r.exact_cubes(list(range(5))) is None
