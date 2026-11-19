import math
from netx.eco.session import EcoSession, Patch
from netx.eco.patchgen import _patch_module
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.cec import _to_aig


def test_binary_cover_preserves_truth_and_published_cost():
    session=EcoSession.__new__(EcoSession)
    cubes=[(None,'a&b&~c',[('a',False),('b',False),('c',True)]),
           (None,'d&e&f&g',[('d',False),('e',False),('f',False),('g',False)]),
           (None,'h',[('h',False)])]
    patch=session._build_sop_patch('y',cubes)
    old=Patch('y','sop','unused',ops=[('not',['c'],'nc'),('and',['a','b','nc'],'x'),
              ('and',['d','e','f','g'],'z'),('or',['x','z','h'],'y')],support=tuple('abcdefgh'))
    assert eco_patch_cost(_patch_module(patch,'top_eco'))['cost']==eco_patch_cost(_patch_module(old,'top_eco'))['cost']
    for pattern in range(256):
        values={name:bool(pattern>>i&1) for i,name in enumerate('abcdefgh')}
        expected=(values['a'] and values['b'] and not values['c']) or all(values[n] for n in 'defg') or values['h']
        for kind,inputs,output in patch.ops:
            v=[values[n] for n in inputs]
            values[output]=not v[0] if kind=='not' else all(v) if kind=='and' else any(v)
        assert values[patch.ops[-1][2]]==expected


def test_wide_cover_compiles_without_recursive_wide_primitive(tmp_path):
    session=EcoSession.__new__(EcoSession);n=8192
    patch=session._build_sop_patch('y',[(None,f'x{i}',[(f'x{i}',False)]) for i in range(n)])
    depth={f'x{i}':0 for i in range(n)}
    for kind,inputs,output in patch.ops:
        assert kind=='or' and len(inputs)==2
        depth[output]=1+max(depth[name] for name in inputs)
    assert len(patch.ops)==n-1 and depth[patch.ops[-1][2]]==math.ceil(math.log2(n))
    path=tmp_path/'patch.v';path.write_text(_patch_module(patch,'top_eco'))
    _to_aig(str(path),str(tmp_path/'patch.aig'),'top_eco',30)
    assert (tmp_path/'patch.aig').stat().st_size>0


def test_overlapping_products_share_inversion_and_binary_subexpression():
    session = EcoSession.__new__(EcoSession)
    cubes = [(None,f'~a&b&{tail}',[('a',True),('b',False),(tail,False)]) for tail in 'cde']
    patch = session._build_sop_patch('y',cubes)
    kinds = [kind for kind,_,_ in patch.ops]
    assert kinds.count('not')==1
    assert kinds.count('and')==4
    assert kinds.count('or')==2
    for pattern in range(32):
        values = {name:bool(pattern>>i&1) for i,name in enumerate('abcde')}
        expected = not values['a'] and values['b'] and any(values[n] for n in 'cde')
        for kind,inputs,output in patch.ops:
            args = [values[name] for name in inputs]
            values[output] = not args[0] if kind=='not' else all(args) if kind=='and' else any(args)
        assert values[patch.ops[-1][2]]==expected


def test_duplicate_wire_products_reduce_to_the_physical_signal():
    session = EcoSession.__new__(EcoSession)
    product = (None,'a',[('a',False)])
    patch = session._build_sop_patch('y',[product,product])
    assert patch.kind=='wire' and patch.expr=='a' and patch.support==('a',)
