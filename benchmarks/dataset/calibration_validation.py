"""Independent functional oracles for the frozen hard-netlist calibration."""
from fractions import Fraction
import json
from pathlib import Path
import random
import subprocess
import time

from .builder import write_json
from netx.verify.sequential import EDA

FORMATS = [(8, 23), (11, 52), (5, 10), (5, 2), (8, 7)]


def power2(n):
    return Fraction(2**n) if n >= 0 else Fraction(1, 2**-n)


def decode(bits, fmt):
    e, m = FORMATS[fmt]
    sign = -1 if bits >> (e+m) else 1
    exponent, mantissa = (bits >> m) & (2**e-1), bits & (2**m-1)
    return sign * (Fraction(mantissa, 2**m) + bool(exponent)) * power2(max(exponent, 1) - (2**(e-1)-1))


def rounded(value, fmt, mode):
    e, m = FORMATS[fmt]
    bias, sign = 2**(e-1)-1, int(value < 0)
    value = abs(value)
    if not value:
        return (int(mode == 2) << (e+m)), 0
    exponent = value.numerator.bit_length() - value.denominator.bit_length()
    if value < power2(exponent):
        exponent -= 1
    exponent = max(exponent, 1-bias)
    scaled = value / power2(exponent-m)
    integer = scaled.numerator // scaled.denominator
    remainder = scaled-integer
    increment = ((mode == 0 and (remainder > Fraction(1, 2) or (remainder == Fraction(1, 2) and integer & 1)))
                 or (mode == 2 and sign and remainder) or (mode == 3 and not sign and remainder)
                 or (mode == 4 and remainder >= Fraction(1, 2)))
    integer += bool(increment)
    if integer >= 2**(m+1):
        integer //= 2; exponent += 1
    if exponent > bias:
        infinity = mode in (0, 4) or (mode == 2 and sign) or (mode == 3 and not sign)
        return ((sign << (e+m)) | ((2**e-1) << m) - (not infinity)), 5
    biased = exponent+bias if integer >= 2**m else 0
    flags = int(bool(remainder)) | (2 if not biased and remainder else 0)
    return (sign << (e+m)) | (biased << m) | (integer & (2**m-1)), flags


def simulate(sample, body, declarations=''):
    contract = json.loads((sample/'agent/contract.json').read_text())
    mapping = json.loads((sample/'evaluator/mapping.json').read_text())['ports']
    reverse = {v:k for k,v in mapping.items()}
    directory = sample/'evaluator/functional'
    directory.mkdir(parents=True, exist_ok=True)
    text = ['module testbench;']
    for p in contract['ports']:
        text.append(f"{'reg' if p['direction']=='input' else 'wire'} [{p['width']-1}:0] {reverse[p['name']]};")
    text += ['recovered dut('+','.join(f'.{public}({name})' for name,public in mapping.items())+');', declarations,
             'initial begin']
    text += [reverse[p['name']]+" = 0;" for p in contract['ports'] if p['direction']=='input']
    text += [body, '$display("PASS"); $finish; end', 'initial begin #1000000; $fatal(1,"watchdog"); end', 'endmodule']
    (directory/'testbench.sv').write_text('\n'.join(text)+'\n')
    start=time.monotonic()
    log=''
    status='FAIL'
    try:
        for command in [[str(EDA/'iverilog'),'-g2012','-s','testbench','-o','simulation','../reference.v','testbench.sv'],[str(EDA/'vvp'),'simulation']]:
            result=subprocess.run(command,cwd=directory,capture_output=True,text=True,timeout=120)
            log+=result.stdout+result.stderr
            if result.returncode:break
        else:
            status='PASS' if 'PASS' in log else 'FAIL'
    except subprocess.TimeoutExpired:
        log+='functional simulation timeout\n'
    except OSError as exc:
        status='TOOL_ERROR'; log+=str(exc)
    (directory/'simulation.log').write_text(log)
    report={'status':status,'seconds':time.monotonic()-start,'oracle':'independent functional test; not an equivalence proof'}
    write_json(directory/'result.json',report)
    build=json.loads((sample/'evaluator/build.json').read_text())
    build['functional_test']=report
    write_json(sample/'evaluator/build.json',build)
    return report


def fma(sample):
    recipe=json.loads((sample/'evaluator/recipe.json').read_text())
    mask=recipe['source']['parameters']['FpFmtConfig']
    enabled=[f for f in range(5) if mask & (1 << (4-f))]
    width=max(sum(FORMATS[f])+1 for f in enabled)
    rng=random.Random(97173)
    body=['rst_ni=1; is_boxed_i=\'1; in_valid_i=1; mask_i=1;']
    for i in range(300):
        sf,af,df=[rng.choice(enabled) for _ in range(3)]
        bits=[]
        for f in (sf,sf,af):
            e,m=FORMATS[f];bias=2**(e-1)-1
            bits.append((rng.randrange(2) << (e+m)) | ((bias+rng.randrange(-3,4)) << m) | rng.randrange(2**m))
        value=decode(bits[0],sf)*decode(bits[1],sf)+decode(bits[2],af)
        mode=i%5
        answer,flags=rounded(value,df,mode)
        answer|=((2**width-1) ^ (2**(sum(FORMATS[df])+1)-1))
        packed=sum(b << (k*width) for k,b in enumerate(bits))
        body += [f"operands_i={3*width}'h{packed:x}; src_fmt_i={sf}; src2_fmt_i={af}; dst_fmt_i={df}; rnd_mode_i={mode}; out_ready_i={i%2}; #1;",
                 f"if(result_o !== {width}'h{answer:x} || status_o !== 5'd{flags}) $fatal(1,\"FMA vector {i}: %h %h\",result_o,status_o);"]
    return simulate(sample,'\n'.join(body))


def corundum(sample):
    # An externally driven descriptor -> DMA -> transmit -> completion transaction,
    # with channel stalls. Expected fields follow the descriptor interface, not
    # an RTL state-machine transcription.
    body = r'''
    rst=1; step; step; rst=0; enable=1;
    while(!s_axis_tx_req_ready) step;
    s_axis_tx_req_queue=3; s_axis_tx_req_tag=7; s_axis_tx_req_dest=5;
    s_axis_tx_req_valid=1; step; s_axis_tx_req_valid=0;
    while(!m_axis_desc_req_valid) step;
    if(m_axis_desc_req_queue!==3 || m_axis_desc_req_tag!==0) $fatal(1,"descriptor request");
    repeat(4) begin step; if(!m_axis_desc_req_valid || m_axis_desc_req_queue!==3) $fatal(1,"descriptor stall"); end
    m_axis_desc_req_ready=1; step; m_axis_desc_req_ready=0;
    s_axis_desc_req_status_tag=0; s_axis_desc_req_status_queue=3;
    s_axis_desc_req_status_ptr=16'h17; s_axis_desc_req_status_cpl=4;
    s_axis_desc_req_status_valid=1; step; s_axis_desc_req_status_valid=0;
    while(!s_axis_desc_tready) step;
    s_axis_desc_tdata={64'h123456789abc0000,32'd128,32'h900e0000};
    s_axis_desc_tkeep='1; s_axis_desc_tlast=1; s_axis_desc_tid=0; s_axis_desc_tvalid=1;
    step; s_axis_desc_tvalid=0;
    while(!m_axis_dma_read_desc_valid) step;
    if(m_axis_dma_read_desc_dma_addr!==64'h123456789abc0000 || m_axis_dma_read_desc_len!==128 || m_axis_dma_read_desc_tag!==0) $fatal(1,"DMA fields");
    repeat(4) begin step; if(!m_axis_dma_read_desc_valid || m_axis_dma_read_desc_len!==128) $fatal(1,"DMA stall"); end
    m_axis_dma_read_desc_ready=1; step; m_axis_dma_read_desc_ready=0;
    s_axis_dma_read_desc_status_tag=0; s_axis_dma_read_desc_status_valid=1;
    step; s_axis_dma_read_desc_status_valid=0;
    while(!m_axis_tx_desc_valid) step;
    if(m_axis_tx_desc_len!==128 || m_axis_tx_desc_id!==3 || m_axis_tx_desc_dest!==5) $fatal(1,"TX fields");
    if(!m_axis_tx_csum_cmd_valid || !m_axis_tx_csum_cmd_csum_enable || m_axis_tx_csum_cmd_csum_start!==14 || m_axis_tx_csum_cmd_csum_offset!==30) $fatal(1,"checksum fields");
    repeat(4) begin step; if(!m_axis_tx_desc_valid || m_axis_tx_desc_len!==128) $fatal(1,"TX stall"); end
    m_axis_tx_desc_ready=1; m_axis_tx_csum_cmd_ready=1;
    step; m_axis_tx_desc_ready=0; m_axis_tx_csum_cmd_ready=0;
    s_axis_tx_desc_status_tag=0; s_axis_tx_desc_status_valid=1;
    s_axis_tx_cpl_tag=16'h8000; s_axis_tx_cpl_ts=96'h123456780000;
    s_axis_tx_cpl_valid=1; step; s_axis_tx_desc_status_valid=0; s_axis_tx_cpl_valid=0;
    while(!m_axis_cpl_req_valid) step;
    if(m_axis_cpl_req_queue!==4 || m_axis_cpl_req_data[15:0]!==3 || m_axis_cpl_req_data[31:16]!==16'h17 || m_axis_cpl_req_data[47:32]!==128) $fatal(1,"completion fields");
    repeat(4) begin step; if(!m_axis_cpl_req_valid) $fatal(1,"completion stall"); end
    m_axis_cpl_req_ready=1; step; m_axis_cpl_req_ready=0;
    s_axis_cpl_req_status_tag=0; s_axis_cpl_req_status_valid=1;
    step; s_axis_cpl_req_status_valid=0;
    while(!m_axis_tx_req_status_valid) step;
    if(m_axis_tx_req_status_tag!==7 || m_axis_tx_req_status_len!==128) $fatal(1,"request completion");
    step;
    while(!s_axis_tx_req_ready) step;
    s_axis_tx_req_queue=2; s_axis_tx_req_tag=9; s_axis_tx_req_valid=1;
    step; s_axis_tx_req_valid=0;
    while(!m_axis_desc_req_valid) step;
    response_tag=m_axis_desc_req_tag;
    m_axis_desc_req_ready=1; step; m_axis_desc_req_ready=0;
    s_axis_desc_req_status_tag=response_tag; s_axis_desc_req_status_empty=1;
    s_axis_desc_req_status_valid=1; step; s_axis_desc_req_status_valid=0;
    while(!m_axis_tx_req_status_valid) step;
    if(m_axis_tx_req_status_tag!==9 || m_axis_tx_req_status_len!==0) $fatal(1,"empty queue completion");
    rst=1; step;
    if(m_axis_tx_desc_valid || m_axis_cpl_req_valid || m_axis_desc_req_valid || m_axis_dma_read_desc_valid) $fatal(1,"repeated reset");
    '''
    return simulate(sample, body, 'reg [7:0] response_tag; task step; begin clk=0; #4; clk=1; #1; clk=0; #1; end endtask')


def idma(sample):
    declarations = r'''
    reg [7:0] memory [0:8191];
    integer cycle=0,read_left=0,write_left=0,read_addr=0,write_addr=0,read_size=0,write_size=0;
    integer k,base,responses=0,read_bursts=0,write_bursts=0;
    reg pending_b=0;
    task step;
      begin
        clk_i=0;
        axi_ar_ready_i=(read_left==0) && (cycle%3!=0);
        axi_aw_ready_i=(write_left==0) && !pending_b && (cycle%4!=0);
        axi_r_valid_i=(read_left!=0) && (cycle%5!=0);
        axi_r_last_i=(read_left==1);
        base=read_addr & ~3;
        axi_r_data_i={memory[base+3],memory[base+2],memory[base+1],memory[base]};
        axi_w_ready_i=(write_left!=0) && (cycle%3!=1);
        axi_b_valid_i=pending_b;
        #2;
        if(rsp_valid_o && rsp_ready_i) begin
          if(rsp_error_o) $fatal(1,"unexpected transfer error");
          responses=responses+1;
        end
        if(axi_r_valid_i && axi_r_ready_o) begin
          read_left=read_left-1; read_addr=(read_addr & ~((1<<read_size)-1))+(1<<read_size);
        end
        if(axi_b_valid_i && axi_b_ready_o) pending_b=0;
        if(axi_w_valid_o && axi_w_ready_i) begin
          base=write_addr & ~3;
          for(k=0;k<4;k=k+1) if(axi_w_strb_o[k]) memory[base+k]=axi_w_data_o[k*8+:8];
          if(axi_w_last_o !== (write_left==1)) $fatal(1,"AXI last beat");
          write_left=write_left-1;write_addr=(write_addr & ~((1<<write_size)-1))+(1<<write_size);
          if(write_left==0) pending_b=1;
        end
        if(axi_ar_valid_o && axi_ar_ready_i) begin
          read_addr=axi_ar_addr_o;read_left=axi_ar_len_o+1;read_size=axi_ar_size_o;
          read_bursts=read_bursts+1;
        end
        if(axi_aw_valid_o && axi_aw_ready_i) begin
          if(axi_aw_user_o!==1) $fatal(1,"request user field lost");
          write_addr=axi_aw_addr_o;write_left=axi_aw_len_o+1;write_size=axi_aw_size_o;
          write_bursts=write_bursts+1;
        end
        clk_i=1;#2;clk_i=0;#1;cycle=cycle+1;
      end
    endtask
    task request(input integer src,dst,length);
      begin
        req_src_addr_i=src; req_dst_addr_i=dst; req_length_i=length;
        req_valid_i=1;
        #1; while(!req_ready_o) step;
        step; req_valid_i=0;
      end
    endtask
    '''
    body = r'''
    for(k=0;k<8192;k=k+1) memory[k]=(k*17+31)&255;
    rst_ni=0;step;step;rst_ni=1;
    req_src_burst_i=1;req_dst_burst_i=1;req_last_i=1;rsp_ready_i=1;req_user_i=1;
    request(32'h101,32'h203,17);
    request(32'hffb,32'h7fd,21);
    while(responses<2) step;
    for(k=0;k<8192;k=k+1) begin
      if(k>=32'h203 && k<32'h214) begin
        if(memory[k]!==(((k-32'h203+32'h101)*17+31)&255)) $fatal(1,"unaligned transfer %h",k);
      end else if(k>=32'h7fd && k<32'h812) begin
        if(memory[k]!==(((k-32'h7fd+32'hffb)*17+31)&255)) $fatal(1,"page-crossing transfer %h",k);
      end else if(memory[k]!==((k*17+31)&255)) $fatal(1,"write outside transfer %h",k);
    end
    if(read_bursts<3 || write_bursts<2) $fatal(1,"page splitting not exercised");
    rst_ni=0;step;step;
    '''
    return simulate(sample, body, declarations)
