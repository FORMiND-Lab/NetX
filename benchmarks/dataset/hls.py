"""Runtime-input CHStone/MachSuite preparation for the calibration cohort."""
import ctypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .builder import DatasetError

BAMBU_RELEASE = '2024.10'
BAMBU_URL = 'https://release.bambuhls.eu/bambu-2024.10.AppImage'
POLYPHONY_REVISION = '6fffcad9c60f3497c0e007628aabe8916409444f'
BAMBU_REVISION = 'c2ba6936ca2ed63137095fea0b630a1c66e20e63-main'


def bfs_vectors():
    """Losslessly packed eight-node graphs and an independent queue BFS oracle."""
    import random
    rng=random.Random(97173)
    cases=[(0,0,0,0,0)]
    cases += [tuple(rng.getrandbits(64) for _ in range(4))+(rng.randrange(8),) for _ in range(40)]
    heads=sum(((i if i<7 else 7)|((i+1 if i<7 else 7)<<6))<<(12*i) for i in range(8))
    edges=sum((i+1)<<(3*i) for i in range(7))
    cases.append((heads&((1<<64)-1),heads>>64,edges,0,0))
    rows=[]
    for args in cases:
        heads=args[0]|(args[1]<<64);edges=args[2]|(args[3]<<64)
        level=[None]*8;level[args[4]&7]=0;queue=[args[4]&7]
        for node in queue:
            entry=(heads>>(12*node))&4095
            for edge in range((entry&63)%33,(entry>>6)%33):
                target=(edges>>(3*edge))&7
                if level[target] is None:
                    level[target]=level[node]+1;queue.append(target)
        counts=[sum(x==i for x in level) for i in range(8)]
        packed=sum((0 if v is None else v+1)<<(4*i) for i,v in enumerate(level))
        packed += sum(v<<(32+4*i) for i,v in enumerate(counts))
        rows.append((*args,packed))
    return rows


def zero_bambu_memories(rtl):
    """A deterministic model for the zero-initialized RAMs in the BFS build."""
    rtl=rtl.replace('memory [0:n_elements-1]','memory [0:2**$clog2(n_elements)-1]')
    rtl=rtl.replace('if (MEMORY_INIT_file != "")','if (1)')
    rtl=re.sub(r'\$readmemb\(MEMORY_INIT_file,\s*memory,\s*0,\s*n_elements-1\);',
               'for (integer init_word=0;init_word<2**$clog2(n_elements);init_word=init_word+1) memory[init_word]=0;',rtl)
    rtl=rtl.replace('if (write_enable_mem)','if (write_enable_mem && address_inw_mem<n_elements)')
    rtl=rtl.replace('<= memory[address_inr_mem];',"<= address_inr_mem<n_elements ? memory[address_inr_mem] : '0;")
    for i in (0,1):
        address=f'address_in_mem[BITSIZE_address_in*{i}+:BITSIZE_address_in]'
        rtl=rtl.replace(f'if(write_enable_mem[{i}])',f'if(write_enable_mem[{i}] && {address}<n_elements)')
        rtl=rtl.replace(f'<= memory[{address}];',f"<= {address}<n_elements ? memory[{address}] : '0;")
    model=re.search(r'module STD_DP_BRAM\b.*?endmodule',rtl,re.S)
    if model:
        combined=model[0].replace('  end\n  always @(posedge clock)\n  begin\n      if(READ_ONLY_MEMORY==0)',
                                  '      if(READ_ONLY_MEMORY==0)')
        rtl=rtl[:model.start()]+combined+rtl[model.end():]
    return rtl


def bambu_bfs(root):
    from .builder import PACKAGE_DIR
    from netx.verify.sequential import EDA,execute,write_log
    directory=root/'netx_generated/bfs8';directory.mkdir(parents=True,exist_ok=True)
    header=(root/'bfs/bulk/bfs.h').read_text().replace('#define SCALE 8','#define SCALE 3').replace('#define EDGE_FACTOR 16','#define EDGE_FACTOR 4')
    # The kernel uses only these exact-width integer types. The upstream
    # standard-library includes belong to its host test harness.
    header=re.sub(r'^#include[^\n]+\n','',header,flags=re.M)
    header='typedef unsigned long long uint64_t;\ntypedef unsigned char uint8_t;\ntypedef signed char int8_t;\n#define INT8_MAX 127\n'+header
    files={'bfs.h':header,'bfs.c':(root/'bfs/bulk/bfs.c').read_text(),
           'bfs_runtime.c':(PACKAGE_DIR/'hard/machsuite_bfs.c').read_text()}
    unchanged=all((directory/name).is_file() and (directory/name).read_text()==body for name,body in files.items())
    for name,body in files.items():(directory/name).write_text(body)
    executable=Path(os.environ.get('NETX_BAMBU','/tmp/netx-hard-tools/bambu/usr/bin/bambu'))
    app=executable.parents[2]
    prefix=['env','APPDIR='+str(app),'LD_LIBRARY_PATH='+str(app/'usr/lib'),str(executable)]
    version=execute(prefix+['--version'],directory,20)
    if BAMBU_REVISION not in version.stdout:raise DatasetError('BFS requires the pinned Bambu revision')
    if not unchanged or not (directory/'bfs_runtime.v').is_file():
        args=prefix+[str(directory/'bfs_runtime.c'),'--top-fname=bfs_runtime','--compiler=I386_CLANG12','--generate-interface=INFER','--clock-period=10']
        run=execute(args,directory,600);write_log(directory/'hls.log',' '.join(args)+'\n'+run.stdout)
        if run.returncode:raise DatasetError('BFS HLS failed: '+run.stdout[-600:])
    for p in directory.glob('*.mem'):
        if any(set(word)-{'0'} for word in p.read_text().split()):raise DatasetError('BFS has unexpected nonzero memory initialization')
    path=directory/'bfs_runtime.v';path.write_text(zero_bambu_memories(path.read_text()))
    shutil.copyfile(PACKAGE_DIR/'hard/bfs_closed.sv',directory/'bfs_closed.sv')
    rows=bfs_vectors();evidence=directory/'validation';evidence.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-bfs-native-') as temporary:
        lib=Path(temporary)/'native.so'
        run=execute(['gcc','-O2','-shared','-fPIC','bfs_runtime.c','-o',str(lib)],directory,60)
        write_log(evidence/'native.log',run.stdout)
        if run.returncode:raise DatasetError('BFS native oracle compilation failed')
        function=ctypes.CDLL(str(lib)).bfs_runtime;function.argtypes=[ctypes.c_uint64]*4+[ctypes.c_uint8];function.restype=ctypes.c_uint64
        if any(function(*row[:-1])!=row[-1] for row in rows):raise DatasetError('BFS disagrees with independent queue oracle')
    lines=[]
    for i,row in enumerate(rows):
        lines += ['while(!ready) @(negedge clk);']
        lines += [f"{name}={8 if name=='source' else 64}'h{value:x};" for name,value in zip(('nh0','nh1','ed0','ed1','source'),row[:-1])]
        lines += ['start=1;@(negedge clk);start=0;nh0=~nh0;nh1=~nh1;ed0=~ed0;ed1=~ed1;source=~source;cycles=0;',
                  'while(!done && cycles<20000) begin @(negedge clk);cycles=cycles+1;end',
                  f'if(!done || result!==64\'h{row[-1]:016x}) $fatal(1,"BFS vector {i} mismatch got %h",result);',
                  '@(negedge clk);@(negedge clk);']
    tb='module tb;reg clk=0,rst=0,start=0;always #5 clk=~clk;reg [63:0] nh0=0,nh1=0,ed0=0,ed1=0;reg [7:0] source=0;wire ready,done;wire [63:0] result;integer cycles;bfs_closed dut(.*);initial begin repeat(5) @(negedge clk);rst=1;\n'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("BFS PASS");$finish;end endmodule\n')
    run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp','bfs_runtime.v','bfs_closed.sv','validation/testbench.sv'],directory,120)
    write_log(evidence/'compile.log',run.stdout)
    if run.returncode:raise DatasetError('BFS RTL functional test compilation failed')
    run=execute([str(EDA/'vvp'),'test.vvp'],directory,120);write_log(evidence/'simulation.log',run.stdout)
    (directory/'test.vvp').unlink()
    if run.returncode or 'BFS PASS' not in run.stdout:raise DatasetError('BFS RTL differs from independent queue oracle')
    return directory,{'status':'PASS','cases':len(rows),'seed':97173,'oracle':'independent queue BFS, native C and complete RTL outputs',
                      'compiler_revision':BAMBU_REVISION,'runtime_inputs':True}


def bambu_sparse_hmm(root,family):
    """Two bounded MachSuite kernels with packed, runtime-owned inputs."""
    import random
    from netx.verify.sequential import EDA,execute,write_log
    sparse=family=='spmv';directory=root/'netx_generated'/family;directory.mkdir(parents=True,exist_ok=True)
    if sparse:
        name='spmv';inputs=['vals','cols','rows','vec'];relative='spmv/crs'
        header='typedef signed int int32_t;\n#define TYPE int32_t\n#define N 4\n#define NNZ 8\n'
        body='''TYPE val[8],v[4],out[4];int32_t c[8],r[5];
for(unsigned i=0;i<8;i++){val[i]=(signed char)(vals>>(8*i));c[i]=(cols>>(2*i))&3;}
for(unsigned i=0;i<4;i++)v[i]=(signed char)(vec>>(8*i));
for(unsigned i=0;i<5;i++)r[i]=((rows>>(4*i))&15)%9;
spmv(val,c,r,v,out);unsigned long long result=0;
for(unsigned i=0;i<4;i++)result|=(unsigned long long)(out[i]&65535)<<(16*i);
return result;'''
    else:
        name='viterbi';inputs=['obsword','initword','trlo','trhi','emlo','emhi'];relative='viterbi/viterbi'
        header='typedef unsigned char tok_t;typedef double prob_t;typedef unsigned char state_t;typedef signed int step_t;\n#define N_STATES 4\n#define N_OBS 8\n#define N_TOKENS 4\n'
        body='''tok_t obs[8];state_t path[8];prob_t init[4],transition[16],emission[16];
for(unsigned i=0;i<8;i++)obs[i]=(obsword>>(2*i))&3;
for(unsigned i=0;i<4;i++)init[i]=(initword>>(8*i))&255;
for(unsigned i=0;i<16;i++){transition[i]=((i<8?trlo>>(8*i):trhi>>(8*(i-8)))&255);emission[i]=((i<8?emlo>>(8*i):emhi>>(8*(i-8)))&255);}
viterbi(obs,init,transition,emission,path);unsigned long long result=0;
for(unsigned i=0;i<8;i++)result|=(unsigned long long)path[i]<<(8*i);
return result;'''
    (directory/(name+'.h')).write_text(header);shutil.copyfile(root/relative/(name+'.c'),directory/(name+'.c'))
    (directory/'kernel.c').write_text('#include "'+name+'.c"\nunsigned long long kernel('+','.join('unsigned long long '+p for p in inputs)+'){\n'+body+'\n}\n')
    executable=Path(os.environ.get('NETX_BAMBU','/tmp/netx-hard-tools/bambu/usr/bin/bambu'));app=executable.parents[2]
    prefix=['env','APPDIR='+str(app),'LD_LIBRARY_PATH='+str(app/'usr/lib'),str(executable)]
    version=execute(prefix+['--version'],directory,20)
    if BAMBU_REVISION not in version.stdout:raise DatasetError('MachSuite requires the pinned Bambu revision')
    if not (directory/'kernel.v').is_file():
        args=prefix+[str(directory/'kernel.c'),'--top-fname=kernel','--compiler=I386_CLANG12','--generate-interface=INFER','--clock-period=10']
        run=execute(args,directory,600);write_log(directory/'hls.log',' '.join(args)+'\n'+run.stdout)
        if run.returncode:raise DatasetError(f'{family} HLS failed: '+run.stdout[-500:])
    path=directory/'kernel.v';path.write_text(zero_bambu_memories(path.read_text()))
    registers=','.join('saved_'+p for p in inputs)
    connections=','.join('.'+p+'(saved_'+p+')' for p in inputs)
    clear=''.join('saved_'+p+'<=0;' for p in inputs);latch=''.join('saved_'+p+'<='+p+';' for p in inputs)
    (directory/'kernel_closed.sv').write_text('module kernel_closed(input clk,rst,start,input [63:0] '+','.join(inputs)+''',
output ready,output reg done,output reg [63:0] result);
reg [1:0] phase;reg [63:0] '''+registers+''';wire core_done;wire [63:0] value;
assign ready=phase==0;kernel core(.clock(clk),.reset(rst),.start_port(phase==1),.done_port(core_done),.return_port(value),'''+connections+''');
always @(posedge clk) begin
 if(!rst) begin phase<=0;done<=0;result<=0;'''+clear+'''end
 else begin done<=0;case(phase)
 0:if(start) begin '''+latch+'''phase<=1;end
 1:phase<=2;
 2:if(core_done) begin result<=value;done<=1;phase<=0;end
 default:phase<=0;endcase end
end endmodule
''')
    rng=random.Random(97173);cases=[];pack=lambda a,w:sum((v&((1<<w)-1))<<(w*i) for i,v in enumerate(a))
    for case in range(80):
        if sparse:
            vals=[rng.randrange(-128,128) for _ in range(8)];cols=[rng.randrange(4) for _ in range(8)];v=[rng.randrange(-128,128) for _ in range(4)]
            rows=[rng.randrange(9) for _ in range(5)]
            if case%2==0:rows=sorted(rows)
            want=[sum(vals[j]*v[cols[j]] for j in range(rows[i],rows[i+1])) for i in range(4)]
            arguments=[pack(vals,8),pack(cols,2),pack(rows,4),pack(v,8)];answer=pack(want,16)
        else:
            obs=[rng.randrange(4) for _ in range(8)];initial=[rng.randrange(256) for _ in range(4)]
            trans=[[rng.randrange(256) for _ in range(4)] for _ in range(4)];emit=[[rng.randrange(256) for _ in range(4)] for _ in range(4)]
            if case==0:trans=[[0]*4 for _ in range(4)];emit=[[0]*4 for _ in range(4)];initial=[0]*4
            costs=[[initial[s]+emit[s][obs[0]] for s in range(4)]]
            for token in obs[1:]:costs.append([min(costs[-1][p]+trans[p][s] for p in range(4))+emit[s][token] for s in range(4)])
            path=[0]*8;path[7]=min(range(4),key=lambda s:costs[7][s])
            for t in reversed(range(7)):path[t]=min(range(4),key=lambda s:costs[t][s]+trans[s][path[t+1]])
            tr=sum(trans,[]);em=sum(emit,[]);arguments=[pack(obs,2),pack(initial,8),pack(tr[:8],8),pack(tr[8:],8),pack(em[:8],8),pack(em[8:],8)];answer=pack(path,8)
        cases.append((arguments,answer))
    evidence=directory/'validation';evidence.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-mach-native-') as temporary:
        lib=Path(temporary)/'native.so';run=execute(['gcc','-O2','-shared','-fPIC','kernel.c','-o',str(lib)],directory,60);write_log(evidence/'native.log',run.stdout)
        if run.returncode:raise DatasetError(f'{family} native oracle compilation failed')
        fn=ctypes.CDLL(str(lib)).kernel;fn.argtypes=[ctypes.c_uint64]*len(inputs);fn.restype=ctypes.c_uint64
        if any(fn(*a)!=v for a,v in cases):raise DatasetError(f'{family} disagrees with independent Python oracle')
    lines=[]
    for i,(arguments,want) in enumerate(cases):
        lines.append('while(!ready) @(negedge clk);'+''.join(f"{p}=64'h{v:x};" for p,v in zip(inputs,arguments)))
        lines += ['start=1;@(negedge clk);start=0;'+''.join(p+'=~'+p+';' for p in inputs)+'cycles=0;',
                  'while(!done && cycles<100000) begin @(negedge clk);cycles=cycles+1;end',
                  f"if(!done || result!==64'h{want:x}) $fatal(1,\"MachSuite {family} case {i}: %h\",result);@(negedge clk);@(negedge clk);"]
    tb='module tb;reg clk=0,rst=0,start=0;always #5 clk=~clk;reg [63:0] '+','.join(p+'=0' for p in inputs)+';wire ready,done;wire [63:0] result;integer cycles;kernel_closed dut(.*);initial begin repeat(5) @(negedge clk);rst=1;\n'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("MACHSUITE PASS");$finish;end endmodule\n')
    run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp','kernel.v','kernel_closed.sv','validation/testbench.sv'],directory,120);write_log(evidence/'compile.log',run.stdout)
    if run.returncode:raise DatasetError(f'{family} RTL test compilation failed')
    run=execute([str(EDA/'vvp'),'test.vvp'],directory,180);write_log(evidence/'simulation.log',run.stdout);(directory/'test.vvp').unlink()
    if run.returncode or 'MACHSUITE PASS' not in run.stdout:raise DatasetError(f'{family} RTL differs from independent oracle: '+run.stdout[-300:])
    return directory,{'status':'PASS','cases':len(cases),'seed':97173,'oracle':'independent Python sparse multiplication' if sparse else 'independent shortest-path HMM dynamic program',
                      'compiler_revision':BAMBU_REVISION,'runtime_inputs':True}


def bambu_sort(root):
    import random
    from netx.verify.sequential import EDA,execute,write_log
    directory=root/'netx_generated/merge16';directory.mkdir(parents=True,exist_ok=True)
    (directory/'sort.h').write_text('typedef signed int int32_t;\n#define SIZE 16\n#define TYPE int32_t\n')
    shutil.copyfile(root/'sort/merge/sort.c',directory/'sort.c')
    (directory/'sort_runtime.c').write_text('''#include "sort.c"
unsigned long long sort_runtime(unsigned long long low,unsigned long long high,unsigned part){
TYPE a[SIZE];
for(unsigned i=0;i<SIZE;i++) a[i]=(signed char)((i<8 ? low>>(8*i) : high>>(8*(i-8)))&255);
ms_mergesort(a);
unsigned long long out=0;
for(unsigned i=0;i<8;i++) out|=(unsigned long long)(a[i+8*(part&1)]&255)<<(8*i);
return out;}
''')
    executable=Path(os.environ.get('NETX_BAMBU','/tmp/netx-hard-tools/bambu/usr/bin/bambu'));app=executable.parents[2]
    prefix=['env','APPDIR='+str(app),'LD_LIBRARY_PATH='+str(app/'usr/lib'),str(executable)]
    version=execute(prefix+['--version'],directory,20)
    if BAMBU_REVISION not in version.stdout:raise DatasetError('Merge sort requires the pinned Bambu revision')
    if not (directory/'sort_runtime.v').is_file():
        args=prefix+[str(directory/'sort_runtime.c'),'--top-fname=sort_runtime','--compiler=I386_CLANG12','--generate-interface=INFER','--clock-period=10']
        run=execute(args,directory,600);write_log(directory/'hls.log',' '.join(args)+'\n'+run.stdout)
        if run.returncode:raise DatasetError('Merge sort HLS failed: '+run.stdout[-500:])
    path=directory/'sort_runtime.v';path.write_text(zero_bambu_memories(path.read_text()))
    (directory/'sort_closed.sv').write_text('''module sort_closed(input clk,rst,start,input [63:0] low,high,input [31:0] part,
output ready,output reg done,output reg [63:0] result);
reg [1:0] phase;reg [63:0] l,h;reg [31:0] p;wire core_done;wire [63:0] value;
assign ready=phase==0;
sort_runtime core(.clock(clk),.reset(rst),.start_port(phase==1),.low(l),.high(h),.part(p),.done_port(core_done),.return_port(value));
always @(posedge clk) begin
 if(!rst) begin phase<=0;l<=0;h<=0;p<=0;done<=0;result<=0;end
 else begin done<=0;case(phase)
 0:if(start) begin l<=low;h<=high;p<=part;phase<=1;end
 1:phase<=2;
 2:if(core_done) begin result<=value;done<=1;phase<=0;end
 default:phase<=0;endcase end
end endmodule
''')
    rng=random.Random(97173);rows=[]
    vectors=[list(range(-8,8)),list(range(7,-9,-1)),[0]*16,[-128,127]*8]
    vectors += [[rng.randrange(-128,128) for _ in range(16)] for _ in range(76)]
    for values in vectors:
        lo=sum((v&255)<<(8*i) for i,v in enumerate(values[:8]));hi=sum((v&255)<<(8*i) for i,v in enumerate(values[8:]))
        ordered=sorted(values)
        for part in [0,1]:rows.append((lo,hi,part,sum((v&255)<<(8*i) for i,v in enumerate(ordered[part*8:part*8+8]))))
    evidence=directory/'validation';evidence.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-sort-native-') as temporary:
        lib=Path(temporary)/'native.so';run=execute(['gcc','-O2','-shared','-fPIC','sort_runtime.c','-o',str(lib)],directory,60)
        write_log(evidence/'native.log',run.stdout)
        if run.returncode:raise DatasetError('Merge sort native oracle compilation failed')
        fn=ctypes.CDLL(str(lib)).sort_runtime;fn.argtypes=[ctypes.c_uint64,ctypes.c_uint64,ctypes.c_uint32];fn.restype=ctypes.c_uint64
        if any(fn(*r[:3])!=r[3] for r in rows):raise DatasetError('MachSuite merge sort disagrees with Python sorting')
    lines=[]
    for i,(lo,hi,part,want) in enumerate(rows):
        lines += [f"while(!ready) @(negedge clk);low=64'h{lo:x};high=64'h{hi:x};part=32'd{part};start=1;@(negedge clk);start=0;low=~low;high=~high;part=~part;cycles=0;",
                  'while(!done && cycles<20000) begin @(negedge clk);cycles=cycles+1;end',
                  f"if(!done || result!==64'h{want:x}) $fatal(1,\"Sort case {i}: %h\",result);@(negedge clk);@(negedge clk);"]
    tb='module tb;reg clk=0,rst=0,start=0;always #5 clk=~clk;reg [63:0] low=0,high=0;reg [31:0] part=0;wire ready,done;wire [63:0] result;integer cycles;sort_closed dut(.*);initial begin repeat(5) @(negedge clk);rst=1;\n'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("SORT PASS");$finish;end endmodule\n')
    run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp','sort_runtime.v','sort_closed.sv','validation/testbench.sv'],directory,120)
    write_log(evidence/'compile.log',run.stdout)
    if run.returncode:raise DatasetError('Merge sort RTL compilation failed')
    run=execute([str(EDA/'vvp'),'test.vvp'],directory,120);write_log(evidence/'simulation.log',run.stdout)
    (directory/'test.vvp').unlink()
    if run.returncode or 'SORT PASS' not in run.stdout:raise DatasetError('Merge sort RTL differs from independent sorting oracle')
    return directory,{'status':'PASS','cases':len(rows),'seed':97173,'oracle':'Python signed sorting, native MachSuite and generated RTL',
                      'compiler_revision':BAMBU_REVISION,'runtime_inputs':True}


def bambu_adpcm(root):
    """Stateful G.722 encoder with runtime samples and an explicit init command."""
    import random
    from netx.verify.sequential import EDA,execute,write_log
    directory=root/'netx_generated/adpcm';directory.mkdir(parents=True,exist_ok=True)
    upstream=(root/'src/adpcm/adpcm.c').read_text()
    source=re.sub(r'\blong\b','long long',upstream.split('#define SIZE')[0].replace('#include <stdio.h>',''))
    source+='\nunsigned int adpcm_runtime(unsigned int initialize, short x0, short x1) {if(initialize) reset();return encode(x0,x1);}\n'
    path=directory/'adpcm.c'
    unchanged=path.is_file() and path.read_text()==source
    path.write_text(source)
    executable=Path(os.environ.get('NETX_BAMBU','/tmp/netx-hard-tools/bambu/usr/bin/bambu'));app=executable.parents[2]
    prefix=['env','APPDIR='+str(app),'LD_LIBRARY_PATH='+str(app/'usr/lib'),str(executable)]
    if BAMBU_REVISION not in execute(prefix+['--version'],directory,20).stdout:raise DatasetError('ADPCM requires pinned Bambu')
    rtl=directory/'adpcm_runtime.v'
    if not unchanged or not rtl.is_file():
        args=prefix+[str(path),'--top-fname=adpcm_runtime','--compiler=I386_CLANG12','--generate-interface=INFER','--clock-period=10']
        run=execute(args,directory,600);write_log(directory/'hls.log',' '.join(args)+'\n'+run.stdout)
        if run.returncode:raise DatasetError('ADPCM HLS failed: '+run.stdout[-500:])
    text=rtl.read_text()
    marker='// Defined RAM bounds; original ROM/RAM initialization retained.\n'
    if not text.startswith(marker):
        text=zero_bambu_memories(text)
        clear='for (integer init_word=0;init_word<2**$clog2(n_elements);init_word=init_word+1) memory[init_word]=0;'
        text=text.replace(clear,clear+'\nif (MEMORY_INIT_file != "") $readmemb(MEMORY_INIT_file, memory, 0, n_elements-1);')
        for memory in directory.glob('*.mem'):text=text.replace('"'+memory.name+'"','"'+str(memory)+'"')
        rtl.write_text(marker+text)
    # These library defaults are unused once parameterized. Yosys parses
    # default module bodies eagerly, so an absent default filename must be empty.
    text=rtl.read_text().replace('"array_a.mem"','""').replace('"array.mem"','""')
    rtl.write_text(text)
    wrapper='''module adpcm_closed(input clk,rst,start,initialize,input [15:0] x0,x1,
output ready,output reg done,output reg [31:0] result);
reg [1:0] phase;reg init_q;reg [15:0] a,b;wire finished;wire [31:0] value;
assign ready=phase==0;
adpcm_runtime core(.clock(clk),.reset(rst),.start_port(phase==1),.initialize({31'd0,init_q}),.x0(a),.x1(b),.done_port(finished),.return_port(value));
always @(posedge clk) begin
 if(!rst) begin phase<=0;init_q<=0;a<=0;b<=0;done<=0;result<=0;end
 else begin done<=0;case(phase)
 0:if(start) begin a<=x0;b<=x1;init_q<=initialize;phase<=1;end
 1:phase<=2;
 2:if(finished) begin result<=value;done<=1;phase<=0;end
 default:phase<=0;endcase end
end endmodule
'''
    (directory/'adpcm_closed.sv').write_text(wrapper)
    data=[int(v.strip(),0) for v in re.search(r'const int test_data\[SIZE\] = \{(.*?)\}',upstream,re.S)[1].split(',') if v.strip()]
    expected=[int(v.strip(),0) for v in re.search(r'const int test_compressed\[SIZE\] = \{(.*?)\}',upstream,re.S)[1].split(',') if v.strip()]
    rng=random.Random(97173)
    vectors=[(int(i==0),data[2*i],data[2*i+1]) for i in range(len(expected))]
    vectors += [(int(i%16==0),rng.randrange(-32768,32768),rng.randrange(-32768,32768)) for i in range(64)]
    evidence=directory/'validation';evidence.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-adpcm-native-') as temporary:
        lib=Path(temporary)/'native.so'
        run=execute(['gcc','-O2','-fwrapv','-shared','-fPIC','adpcm.c','-o',str(lib)],directory,60)
        write_log(evidence/'native.log',run.stdout)
        if run.returncode:raise DatasetError('ADPCM native compilation failed')
        function=ctypes.CDLL(str(lib)).adpcm_runtime
        function.argtypes=[ctypes.c_uint,ctypes.c_short,ctypes.c_short];function.restype=ctypes.c_uint
        outputs=[function(*v) for v in vectors]
        if outputs[:len(expected)]!=expected:raise DatasetError('ADPCM disagrees with upstream G.722 vectors')
    lines=[]
    for i,((initialize,a,b),value) in enumerate(zip(vectors,outputs)):
        lines += ['while(!ready) @(negedge clk);',f"initialize={initialize};x0=16'h{a&65535:x};x1=16'h{b&65535:x};start=1;@(negedge clk);start=0;x0=~x0;x1=~x1;initialize=~initialize;cycles=0;",
                  'while(!done && cycles<20000) begin @(negedge clk);cycles=cycles+1;end',
                  f'if(!done || result!==32\'h{value:x}) $fatal(1,"ADPCM vector {i}: %h",result);','@(negedge clk);']
    tb='module tb;reg clk=0,rst=0,start=0,initialize=0;always #5 clk=~clk;reg [15:0] x0=0,x1=0;wire ready,done;wire [31:0] result;integer cycles;adpcm_closed dut(.*);initial begin repeat(5) @(negedge clk);rst=1;\n'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("ADPCM PASS");$finish;end endmodule\n')
    run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp','adpcm_runtime.v','adpcm_closed.sv','validation/testbench.sv'],directory,120)
    write_log(evidence/'compile.log',run.stdout)
    if run.returncode:raise DatasetError('ADPCM RTL test compilation failed')
    run=execute([str(EDA/'vvp'),'test.vvp'],directory,180);write_log(evidence/'simulation.log',run.stdout)
    (directory/'test.vvp').unlink()
    if run.returncode or 'ADPCM PASS' not in run.stdout:raise DatasetError('ADPCM RTL disagrees with native oracle')
    return directory,{'status':'PASS','cases':len(vectors),'seed':97173,'oracle':'upstream G.722 vectors and runtime native C',
                      'compiler_revision':BAMBU_REVISION,'runtime_inputs':True,'arithmetic':'32-bit int, signed 64-bit long products, signed 16-bit samples'}


def bambu_nw(root: Path, index: int):
    """Compile complete NW, closing its inferred ports with byte-array models."""
    from netx.verify.sequential import execute
    executable = os.environ.get('NETX_BAMBU') or shutil.which('bambu')
    if not executable:
        raise DatasetError('Bambu 2024.10 is required; set NETX_BAMBU to its executable')
    version = subprocess.run([executable, '--version'], capture_output=True, text=True, timeout=20)
    if BAMBU_REVISION not in version.stdout+version.stderr:
        raise DatasetError('the Bambu executable does not match the pinned compiler revision')
    native = test_native(root, 'nw', index)
    source_path, entry, _ = source(root, 'nw', index)
    directory = root/'netx_generated'/f'nw_{index}'
    directory.mkdir(parents=True, exist_ok=True)
    for p in source_path.parent.glob('*.[ch]'):
        shutil.copyfile(p, directory/p.name)
    command = [str(Path(executable).resolve()), str(directory/source_path.name), '--top-fname='+entry,
               '--compiler=I386_CLANG12', '--generate-interface=INFER', '--clock-period=10']
    run = execute(command, directory, 600)
    (directory/'hls.log').write_text(' '.join(command)+'\n'+run.stdout)
    if run.returncode or not (directory/'nw_runtime.v').exists():
        raise DatasetError('NW HLS failed: '+run.stdout[-1500:])
    # Bambu emits local score/trace RAMs initialized to zero. Materialize the
    # exact initialization in RTL, removing external files from the DUT.
    memories = list(directory.glob('*.mem'))
    if not memories or any(set(p.read_text().split())-{'0'*8, '0'*32} for p in memories):
        raise DatasetError('unexpected nonzero NW memory initialization')
    rtl = (directory/'nw_runtime.v').read_text()
    if '$readmemb(MEMORY_INIT_file, memory, 0, n_elements-1);' not in rtl:
        raise DatasetError('Bambu memory-model layout changed')
    rtl = rtl.replace('if (MEMORY_INIT_file != "")', 'if (1)')
    rtl = rtl.replace('$readmemb(MEMORY_INIT_file, memory, 0, n_elements-1);',
                      'for (integer init_word=0; init_word<n_elements; init_word=init_word+1) memory[init_word]=0;')
    # Explicit deterministic RAM contract: addresses beyond the logical array
    # read zero and ignore writes. Padding the physical backing to a power of
    # two avoids undriven read-mux leaves in memory_map; padding is never writable.
    rtl = rtl.replace('memory [0:n_elements-1]', 'memory [0:2**$clog2(n_elements)-1]')
    rtl = rtl.replace('init_word<n_elements', 'init_word<2**$clog2(n_elements)')
    rtl = rtl.replace('if (write_enable_mem)', 'if (write_enable_mem && address_inw_mem<n_elements)')
    rtl = rtl.replace('write_enable_mem1 <= write_enable_mem;',
                      'write_enable_mem1 <= write_enable_mem && address_inw_mem<n_elements;')
    rtl = rtl.replace('<= memory[address_inr_mem];',
                      "<= address_inr_mem<n_elements ? memory[address_inr_mem] : {BITSIZE_data_out{1'b0}};")
    for port in (0,1):
        address=f'address_in_mem[BITSIZE_address_in*{port}+:BITSIZE_address_in]'
        rtl = rtl.replace(f'if(write_enable_mem[{port}])',
                          f'if(write_enable_mem[{port}] && {address}<n_elements)')
        rtl = rtl.replace(f'<= memory[{address}];',
                          f"<= {address}<n_elements ? memory[{address}] : {{BITSIZE_data_out{{1'b0}}}};")
    dp = re.search(r'module STD_DP_BRAM\b.*?endmodule', rtl, re.S)
    if not dp:
        raise DatasetError('Bambu dual-port memory model changed')
    # One process gives simultaneous same-address writes an explicit port-1
    # priority, matching the interface wrapper's deterministic collision rule.
    model = dp[0].replace('  end\n  always @(posedge clock)\n  begin\n      if(READ_ONLY_MEMORY==0)',
                         '      if(READ_ONLY_MEMORY==0)')
    rtl = rtl[:dp.start()]+model+rtl[dp.end():]
    (directory/'nw_runtime.v').write_text(rtl)
    length = (32, 64)[index]
    width = length.bit_length()-1
    declarations, connections, updates = [], [], []
    for name in ('a','b'):
        for port in (0,1):
            declarations += [f'wire [{width-1}:0] {name}_address{port}; wire {name}_ce{port};',
                             f'reg [7:0] {name}_q{port}=0;']
            connections += [f'.{name}_{field}{port}({name}_{field}{port})' for field in ('address','ce','q')]
            updates += [f'if ({name}_ce{port}) {name}_q{port} <= seq_{name}[8*{name}_address{port}+:8];']
        for port in (0,1):
            declarations += [f'wire [{width}:0] out_{name}_address{port}; wire out_{name}_ce{port}, out_{name}_we{port}; wire [7:0] out_{name}_d{port};']
            connections += [f'.out_{name}_{field}{port}(out_{name}_{field}{port})' for field in ('address','ce','we','d')]
            updates += [f'if (out_{name}_ce{port} && out_{name}_we{port}) aligned_{name}[8*out_{name}_address{port}+:8] <= out_{name}_d{port};']
    wrapper = f'''// Complete NW core with synchronous input array reads and deterministic
// output arrays. Runtime sequence words may vary on every cycle. On concurrent
// writes to the same output byte, port 1 has priority. Reset clears visible
// results; local score/trace memories have the pinned zero initialization.
module nw_closed(input clk, rst, start,
input [{8*length-1}:0] seq_a,seq_b,
output done, output reg [{16*length-1}:0] aligned_a,aligned_b);
initial begin aligned_a=0; aligned_b=0; end
{chr(10).join(declarations)}
nw_runtime core(.clock(clk),.reset(rst),.start_port(start),.done_port(done),{','.join(connections)});
always @(posedge clk) begin
  if (!rst) begin aligned_a<=0; aligned_b<=0; end
  else begin
    {chr(10).join(updates)}
  end
end
endmodule
'''
    (directory/'nw_closed.sv').write_text(wrapper)
    validation = test_nw_rtl(directory, length)
    validation['native_oracle'] = native
    validation['compiler_revision'] = BAMBU_REVISION
    shutil.copyfile(root/'LICENSE',directory/'LICENSE')
    return directory, validation


def test_nw_rtl(directory: Path, length: int):
    """Compare full traceback bytes with an independent Python DP oracle."""
    import random
    from netx.verify.sequential import execute, EDA
    rng=random.Random(97173)
    vectors=[(b'A'*length,b'T'*length),(b'A'*length,b'A'*length)]
    vectors += [(bytes(rng.choice(b'ACGT') for _ in range(length)), bytes(rng.choice(b'ACGT') for _ in range(length))) for _ in range(8)]
    body=[]
    for a,b in vectors:
        scores=[[-j for j in range(length+1)]]
        for i,y in enumerate(b,1):
            row=[-i]
            for j,x in enumerate(a,1):
                row.append(max(row[-1]-1,scores[-1][j]-1,scores[-1][j-1]+(1 if x==y else -1)))
            scores.append(row)
        i=j=length;outa=bytearray();outb=bytearray()
        while i or j:
            if j and scores[i][j]==scores[i][j-1]-1:
                j-=1;outa.append(a[j]);outb.append(ord('-'))
            elif i and scores[i][j]==scores[i-1][j]-1:
                i-=1;outa.append(ord('-'));outb.append(b[i])
            else:
                i-=1;j-=1;outa.append(a[j]);outb.append(b[i])
        def constant(v,n):return f"{n*8}'h{int.from_bytes(v.ljust(n,b'_'),'little'):x}"
        body += [f'seq_a={constant(a,length)}; seq_b={constant(b,length)};',
                 'start=1; @(negedge clk); start=0; cycles=0;',
                 'while(!done && cycles<200000) begin @(negedge clk); cycles=cycles+1; end',
                 f'if (!done || aligned_a!=={constant(outa,2*length)} || aligned_b!=={constant(outb,2*length)}) $fatal(1,"NW traceback mismatch");',
                 '@(negedge clk); @(negedge clk);']
    test=f'''module testbench;
reg clk=0,rst=0,start=0; always #5 clk=~clk;
reg [{length*8-1}:0] seq_a=0,seq_b=0;
wire done;wire [{length*16-1}:0] aligned_a,aligned_b;integer cycles;
nw_closed dut(.*);
reg [3:0] probe_address=15;reg [1:0] probe_write=0;reg [15:0] probe_data=0;
wire [15:0] probe_q;reg memory_checked=0;
STD_DP_BRAM #(.BITSIZE_address_in(2),.BITSIZE_data_in(8),.BITSIZE_data_out(8),
  .n_elements(3),.MEMORY_INIT_file("")) memory_probe(.clock(clk),.write_enable(probe_write),
  .data_in(probe_data),.address_in(probe_address),.data_out(probe_q));
initial begin
  repeat(2) @(negedge clk);probe_write=3;probe_data=16'hbeef;
  @(negedge clk);probe_write=0;repeat(2) @(negedge clk);
  if(probe_q!==0) $fatal(1,"out-of-range memory must read zero and ignore writes");
  probe_address=10;probe_write=3;probe_data=16'haabb;
  @(negedge clk);probe_write=0;repeat(2) @(negedge clk);
  if(probe_q!==16'haaaa) $fatal(1,"memory port 1 must win a write collision");
  memory_checked=1;
end
initial begin
repeat(3) @(negedge clk);rst=1;
{chr(10).join(body)}
rst=0;repeat(3) @(negedge clk);
if (aligned_a!==0 || aligned_b!==0) $fatal(1,"NW reset");
if (!memory_checked) $fatal(1,"memory checks incomplete");
$display("PASS");$finish;end
initial begin #30000000;$fatal(1,"NW watchdog");end
endmodule
'''
    (directory/'testbench.sv').write_text(test)
    log=''
    for command in ([str(EDA/'iverilog'),'-g2012','-s','testbench','-o','simulation','nw_runtime.v','nw_closed.sv','testbench.sv'],
                    [str(EDA/'vvp'),'simulation']):
        run=execute(command,directory,180);log+=run.stdout
        if run.returncode:break
    (directory/'simulation.log').write_text(log)
    if run.returncode or 'PASS' not in log:
        raise DatasetError('NW RTL functional test failed: '+log[-1600:])
    return {'status':'PASS','vectors':len(vectors),'length':length,'oracle':'independent Python DP and exact complete traceback, with repeated start/reset'}


def polyphony_chstone(root: Path, family: str, index: int = 0):
    """Build the author's runtime-input CHStone port and its assertion bench."""
    import os
    import sys
    from netx.verify.sequential import execute, EDA
    if family not in {'dfdiv','dfadd','dfmul','mips','motion','gsm','blowfish','chenidct'}:
        raise DatasetError('unsupported CHStone port')
    directory = root / 'netx_generated' / f'{family}_{index}'
    directory.mkdir(parents=True, exist_ok=True)
    if family=='chenidct':
        text=(root/'tests/chstone/jpeg/chenidct_pipe.py').read_text()
        head,bench=text.split('@testbench',1)
        wrapper="""
from polyphony import module
from polyphony.modules import Handshake
@module
class ChenIDctBlock:
    def __init__(self):
        self.din=Handshake(int, "in")
        self.dout=Handshake(int, "out")
        self.append_worker(self.main)
    def main(self):
        x=[0]*64
        y=[0]*64
        while True:
            for i in range(64):
                x[i]=self.din.rd()
            ChenIDct(x,y)
            for i in range(64):
                self.dout.wr(y[i])
"""
        bench=bench.replace('def test():','def test():\n    m=ChenIDctBlock()').replace('    ChenIDct(ins, outs)',
            '    for i in range(64):\n        m.din.wr(ins[i])\n    for i in range(64):\n        outs[i]=m.dout.rd()')
        text=head+wrapper+'\n@testbench'+bench
    else:
        text = (root/f'tests/chstone/{family}/{family}_module.py').read_text()
    if family in {'dfdiv','dfadd','dfmul'}:
        # Remove only the harness request limit, retaining all arithmetic loops.
        start=text.index(f'    def {family}_main(');end=text.index('@testbench',start)
        worker=re.sub(r'        i = 0\n        while i < \d+:','        while True:',text[start:end])
        text=text[:start]+worker.replace('            i = i + 1\n','')+text[end:]
    if index:
        text = 'from polyphony import rule\n' + text
        text = text.replace('    def float64_div(', "    @rule(scheduling='sequential')\n    def float64_div(")
    (directory/'kernel.py').write_text(text)
    env = dict(os.environ, PYTHONPATH=str(root))
    command = [sys.executable, '-m', 'polyphony.compiler', str(directory/'kernel.py'), '-d', str(directory), '-o', 'kernel']
    run = execute(command, directory, 300, env=env)
    log = run.stdout
    if run.returncode:
        (directory/'hls.log').write_text(log)
        raise DatasetError(f'Polyphony {family} synthesis failed: '+log[-2000:])
    for command in [[str(EDA/'iverilog'), '-g2012', '-s', 'test', '-I', str(directory), '-o', 'simulation', 'kernel.v', 'test.v'],
                    [str(EDA/'vvp'), 'simulation']]:
        run = execute(command, directory, 120)
        log += run.stdout
        if run.returncode:
            (directory/'hls.log').write_text(log)
            raise DatasetError(f'Polyphony {family} RTL test failed: '+log[-2000:])
    (directory/'hls.log').write_text(log)
    if 'finish' not in log or 'ASSERTION FAILED' in log.upper():
        raise DatasetError('HLS testbench did not complete its expected-value assertions')
    shutil.copyfile(root/'LICENSE', directory/'LICENSE')
    return directory, {'status':'PASS','runtime_inputs':True,'family':family,
                       'oracle':'CHStone published expected outputs, asserted on synthesized RTL with runtime input handshakes'}


def source(root: Path, family: str, index: int):
    """Keep test-vector mains outside synthesis and make all workload data inputs."""
    if family == 'dfdiv':
        return root / 'src/dfdiv/softfloat.c', 'float64_div', ['a', 'b']
    if family == 'jpeg':
        directory = root / 'src/jpeg'
        path = directory / 'netx_jpeg.c'
        path.write_text('''/* Runtime-input derivative of the CHStone JPEG entry point.
Original copyright and license notices remain in the included source files. */
/* printf is removed below, but exit on malformed data is preserved. */
extern void exit(int);
#define printf(...) ((void)0)
#include "global.h"
#include "decode.h"
#include "init.h"
#include "marker.c"
#include "chenidct.c"
#include "huffman.h"
#include "decode.c"
#include "huffman.c"
#include "jfif_read.c"
void jpeg_runtime(unsigned char input[JPEG_FILE_SIZE], unsigned char pixels[RGB_NUM*BMP_OUT_SIZE], unsigned dims[2]) {
  main_result = 0;
  jpeg_read(input);
  for (int c=0;c<RGB_NUM;c++)
    for (int i=0;i<BMP_OUT_SIZE;i++) pixels[c*BMP_OUT_SIZE+i]=OutData_comp_buf[c][i];
  dims[0]=OutData_image_width; dims[1]=OutData_image_height;
}
''')
        return path, 'jpeg_runtime', ['input']
    if family == 'nw':
        original = root / 'nw/nw'
        directory = root / f'netx_nw_{index}'
        directory.mkdir(exist_ok=True)
        length = (32, 64)[index]
        # The supplied benchmark header fixes lengths at 128. These are actual
        # problem-size variants, not claimed to have identical interfaces.
        header = (original / 'nw.h').read_text().replace('#include "support.h"', '')
        # These harness-only headers are unused by needwun. Keeping them would
        # require host libc headers in the hardware compiler's 32-bit frontend.
        header = header.replace('#include <stdio.h>', '').replace('#include <stdlib.h>', '')
        header = header.replace('#define ALEN 128', f'#define ALEN {length}').replace('#define BLEN 128', f'#define BLEN {length}')
        (directory/'nw.h').write_text(header)
        shutil.copyfile(original/'nw.c', directory/'nw.c')
        path = directory/'netx_nw.c'
        path.write_text('''/* Runtime-input wrapper for MachSuite needwun. */
#include "nw.c"
void nw_runtime(char a[ALEN], char b[BLEN], char out_a[ALEN+BLEN], char out_b[ALEN+BLEN]) {
  int matrix[(ALEN+1)*(BLEN+1)];
  char trace[(ALEN+1)*(BLEN+1)];
  /* The original entry reads traceback border cells without writing them.
     Specify the gap directions so arbitrary runtime sequences are defined. */
  for(int i=0;i<=ALEN;i++) trace[i]='<';
  for(int j=0;j<=BLEN;j++) trace[j*(ALEN+1)]='^';
  needwun(a,b,out_a,out_b,matrix,trace);
}
''')
        return path, 'nw_runtime', ['a', 'b']
    raise DatasetError('unknown HLS calibration family')


def test_native(root: Path, family: str, index: int):
    """Independent expected values, before requesting HLS or model recovery."""
    import random
    path, top, _ = source(root, family, index)
    with tempfile.TemporaryDirectory(prefix='netx-hls-native-') as temporary:
        library = Path(temporary)/'kernel.so'
        command=['gcc','-shared','-fPIC','-O2','-std=c99','-fwrapv','-o',str(library),str(path)]
        p=subprocess.run(command,capture_output=True,text=True,timeout=60)
        if p.returncode:
            raise DatasetError('native HLS-input compilation failed: '+p.stderr[-2000:])
        dll=ctypes.CDLL(str(library))
        if family == 'dfdiv':
            text=(root/'src/dfdiv/dfdiv.c').read_text()
            arrays=[]
            for name in ('a_input','b_input','z_output'):
                body=re.search(r'\b'+name+r'\[N\]\s*=\s*\{(.*?)\}',text,re.S)[1]
                arrays.append([int(s,16) for s in re.findall(r'0x([0-9a-fA-F]+)ULL',body)])
            function=getattr(dll,top);function.argtypes=[ctypes.c_uint64]*2;function.restype=ctypes.c_uint64
            assert len(arrays[0])==len(arrays[1])==len(arrays[2])==22
            for a,b,expected in zip(*arrays):
                if function(a,b)!=expected:raise DatasetError('CHStone division oracle mismatch')
            return {'status':'PASS','vectors':22,'oracle':'published CHStone expected bit patterns, including exceptional operands'}
        if family == 'jpeg':
            size, pixels=5310,3*5310
            test=(ctypes.c_ubyte*5207).in_dll(dll,'hana_jpg')
            expected=(ctypes.c_ubyte*pixels).in_dll(dll,'hana_bmp')
            inp=(ctypes.c_ubyte*size)(*test);out=(ctypes.c_ubyte*pixels)();dims=(ctypes.c_uint*2)()
            getattr(dll,top)(inp,out,dims)
            if bytes(out)!=bytes(expected) or list(dims)!=[90,59]:
                raise DatasetError('CHStone JPEG oracle mismatch')
            return {'status':'PASS','pixels':pixels,'oracle':'published CHStone complete image and dimensions'}
        length=(32,64)[index];rng=random.Random(97173)
        for _ in range(10):
            a=bytes(rng.choice(b'ACGT') for _ in range(length));b=bytes(rng.choice(b'ACGT') for _ in range(length))
            outa=ctypes.create_string_buffer(2*length);outb=ctypes.create_string_buffer(2*length)
            getattr(dll,top)(a,b,outa,outb)
            x,y=outa.raw.rstrip(b'_'),outb.raw.rstrip(b'_')
            if x.replace(b'-',b'')!=a[::-1] or y.replace(b'-',b'')!=b[::-1] or len(x)!=len(y):
                raise DatasetError('NW traceback does not reproduce the runtime inputs')
            row=list(range(0,-length-1,-1))
            for i,c in enumerate(a,1):
                new=[-i]
                for j,d in enumerate(b,1):new.append(max(row[j-1]+(1 if c==d else -1),row[j]-1,new[j-1]-1))
                row=new
            score=sum(1 if c==d else -1 for c,d in zip(x,y))
            if score!=row[-1]:raise DatasetError('NW alignment is not globally optimal')
        return {'status':'PASS','vectors':10,'length':length,'oracle':'independent dynamic-programming score and complete traceback reconstruction'}
