from netx.providers import patch_export
from netx.providers.patch_export import optimize,emit_scalar
from netx.domain.patch_cost import eco_patch_cost


def test_factoring_actual_patch_and_output_aliases(monkeypatch):
    text='''module top_eco(a,b,c,o,q);input a,b,c;output o,q;wire x,y,z;
and g0(x,a,b);and g1(y,a,c);or g2(z,x,y);buf g3(o,z);buf g4(q,z);endmodule'''
    real_run=patch_export.subprocess.run

    def check_script(argv,*args,**kwargs):
        if argv[0]==patch_export.YOSYS and 'cwd' in kwargs:
            # Yosys 0.52 splits comma-separated ABC gate arguments in -p.
            assert argv[2]=='-s'
            assert 'abc -g AND,NAND,OR,NOR,XOR,XNOR' in (kwargs['cwd']/argv[3]).read_text().splitlines()
        return real_run(argv,*args,**kwargs)

    monkeypatch.setattr(patch_export.subprocess,'run',check_script)
    candidate,proof=optimize(text)
    assert proof['status']=='proved',proof
    assert proof['optimized_cost']<proof['original_cost']
    assert eco_patch_cost(candidate)['cost']==proof['selected_cost']


def test_constant_escaped_interface_and_refused_cec(monkeypatch):
    text=r'''module top_eco(a, \y[0] );input a;output \y[0] ;assign \y[0] =1'b1;endmodule'''
    candidate,proof=optimize(text)
    assert proof['status']=='proved',proof
    assert 'buf' in candidate and eco_patch_cost(candidate)['cost']==2
    real=patch_export.subprocess.run
    def refused(argv,*args,**kwargs):
        result=real(argv,*args,**kwargs)
        if argv[0]==patch_export.ABC:
            result.returncode=1;result.stdout='Networks are equivalent'
        return result
    monkeypatch.setattr(patch_export.subprocess,'run',refused)
    candidate,proof=optimize(text)
    assert candidate==text and proof['status']=='unknown'
