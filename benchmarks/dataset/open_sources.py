"""Whole open-source blocks, with upstream functional tests and frozen pins."""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

from .builder import DatasetError, write_json
from .hard_cases import SOURCES, acquire, included_headers
from .recovery import build_recovery, qualify_prepared
from netx.verify.sequential import EDA, execute, write_log


CRYPTO = ('secworks_aes', 'sha256', 'sha512', 'chacha', 'salsa20', 'blake2s', 'poly1305', 'prince')


def recipe_for(cache, name):
    key = 'picorv32' if name.startswith('picorv32') else name
    if name == 'usb_host':
        source = acquire(cache, name)
        repo, revision = SOURCES[name]
        rtl = ['src_v/'+n+'.v' for n in ('usbh_host', 'usbh_sie', 'usbh_fifo', 'usbh_crc5', 'usbh_crc16')]
        return source, {'schema_version': 1, 'id': 'usb_host_core', 'mode': 'sequential-recovery',
            'project': {'name': repo, 'upstream_url': 'https://github.com/'+repo, 'revision': revision},
            'source': {'top': 'usbh_host', 'frontend': 'verilog', 'verilog_files': rtl,
                       'files': rtl+['src_v/usbh_host_defs.v'], 'include_dirs': ['src_v'], 'defines': [], 'parameters': {}},
            'formal': {'clock': 'clk_i', 'reset': 'rst_i', 'reset_active': 1,
                       'expected': 'equivalent', 'proof_timeout_seconds': 1800},
            'recovery': {'family': name, 'origin': 'real', 'axis': 'state', 'variant': 'full_host',
                         'pair_kind': 'independent_design', 'seed': 97173, 'mapping': 'simple',
                         'initial_state': 'zero_uninitialized', 'require_functional_test': True, 'category': 'usb_protocol',
                         'abstraction': ['Express USB token/data/handshake packet generation and CRC5/CRC16 processing.',
                                         'Express runtime transfer lengths, transmit/receive FIFOs and byte counts.',
                                         'Express split AXI-Lite requests, SOF/EOP timing, timeout/error IRQs and reset.']}}, {'kind': 'usb_host'}
    if name == 'vortex_cp':
        source = acquire(cache, 'vortex')
        generated = source/'netx_generated'
        generated.mkdir(exist_ok=True)
        for kind in ('config', 'types'):
            run = subprocess.run(['python3', str(source/'ci/gen_config.py'), '--config', str(source/f'VX_{kind}.toml'),
                                  '--format', 'verilog', '--output', str(generated/f'VX_{kind}.vh'), *(['--resolved'] if kind == 'types' else [])],
                                 env=dict(os.environ, XLEN='32'), capture_output=True, text=True, timeout=60)
            if run.returncode:
                raise DatasetError('Vortex configuration: ' + run.stderr[-1500:])
        packages = ['hw/rtl/VX_gpu_pkg.sv', 'hw/rtl/VX_trace_pkg.sv', 'hw/rtl/cp/VX_cp_pkg.sv']
        cp = 'arbiter axil_regfile axil_s_if completion core dcr_proxy dma engine engine_bid_if event_unit fetch gpu_if gpu_slice launch unpack'.split()
        libs = 'cyclic_arbiter demux dp_ram elastic_buffer fifo_queue find_first generic_arbiter gto_arbiter lzc matrix_arbiter mm_axi_arb mm_axi_slice mm_axi_xbar onehot_encoder pending_size pipe_buffer pipe_register priority_arbiter priority_encoder rr_arbiter scan skid_buffer stream_buffer toggle_buffer'.split()
        rtl = packages + ['hw/rtl/cp/VX_cp_'+n+'.sv' for n in cp] + ['hw/rtl/libs/VX_'+n+'.sv' for n in libs]
        rtl += ['hw/rtl/mem/VX_mem_axi_'+n+'.sv' for n in ('if', 'slice', 'xbar')]
        rtl += ['hw/unittest/cp_core/VX_cp_core_top.sv']
        includes = ['netx_generated', 'hw/rtl', 'hw/rtl/cp', 'hw/rtl/libs', 'hw/rtl/mem', 'hw/rtl/interfaces']
        repo, revision = SOURCES['vortex']
        return source, {'schema_version': 1, 'id': 'vortex_cp_core', 'mode': 'sequential-recovery',
            'project': {'name': repo, 'upstream_url': 'https://github.com/'+repo, 'revision': revision},
            'source': {'top': 'VX_cp_core_top', 'original_module': 'VX_cp_core', 'frontend': 'slang',
                       'allow_use_before_declare': True,
                       'verilog_files': rtl, 'files': rtl+included_headers(source, rtl, includes), 'include_dirs': includes,
                       'defines': ['VX_CFG_XLEN=32', 'VX_CFG_XLEN_32'], 'parameters': {}},
            'formal': {'clock': 'clk', 'reset': 'reset', 'reset_active': 1, 'expected': 'equivalent', 'proof_timeout_seconds': 1800},
            'recovery': {'family': name, 'origin': 'real', 'axis': 'control', 'variant': 'full_cp',
                         'pair_kind': 'independent_design', 'seed': 97173, 'mapping': 'simple',
                         'initial_state': 'zero_uninitialized', 'require_functional_test': True, 'category': 'gpu_command_processor',
                         'abstraction': ['Express command-ring fetch/decode, address/sequence arithmetic and completion records.',
                                         'Express host/device DMA, GPU launch, DCR programming and event synchronization.',
                                         'Express AXI/AXI-Lite stalls, queue reset, arbitration, outstanding transactions and errors.']}}, {'kind': 'vortex_cp'}
    if name in {'litesata', 'litedram_axi'}:
        key = 'litesata' if name == 'litesata' else 'litedram'
        source = acquire(cache, key)
        dependencies = [acquire(cache, key) for key in ('migen_litex', 'litex')]
        python = Path('/tmp/netx-open-tests/bin/python')
        if not python.is_file():
            raise DatasetError('Migen tests require Python with colorama and pyserial installed')
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, [*dependencies, source])), PYTHONHASHSEED='0')
        generated = source / 'netx_generated'
        generated.mkdir(exist_ok=True)
        script = """from types import SimpleNamespace
from migen import Module, ClockDomain
from migen.fhdl import verilog
from litesata.common import stream, phy_description
from litesata.core import LiteSATACore
phy = SimpleNamespace(sink=stream.Endpoint(phy_description(32), name='phy_tx'),
                      source=stream.Endpoint(phy_description(32), name='phy_rx'))
dut = Module()
dut.clock_domains.cd_sys = ClockDomain('sys')
dut.submodules.core = core = LiteSATACore(phy)
ios = {dut.cd_sys.clk, dut.cd_sys.rst}
for endpoint in (phy.sink, phy.source, core.sink, core.source):
    ios.update(endpoint.flatten())
verilog.convert(dut, ios=ios, name='litesata_core').write('netx_generated/litesata_core.v')
"""
        if name == 'litedram_axi':
            script = """from migen import Module, ClockDomain
from migen.fhdl import verilog
from litedram.common import LiteDRAMNativePort
from litedram.frontend.axi import LiteDRAMAXIPort, LiteDRAMAXI2Native
axi = LiteDRAMAXIPort(data_width=32, address_width=32, id_width=8)
port = LiteDRAMNativePort('both', 32, 32)
dut = Module()
dut.clock_domains.cd_sys = ClockDomain('sys')
dut.submodules.bridge = LiteDRAMAXI2Native(axi, port, with_read_modify_write=True)
ios = {dut.cd_sys.clk, dut.cd_sys.rst}
for record in (axi.aw, axi.w, axi.b, axi.ar, axi.r, port.cmd, port.wdata, port.rdata):
    ios.update(record.flatten())
verilog.convert(dut, ios=ios, name='litedram_axi_core').write('netx_generated/litedram_axi_core.v')
"""
        run = subprocess.run([str(python), '-c', script], cwd=source, env=env, capture_output=True, text=True, timeout=120)
        if run.returncode:
            raise DatasetError(name + ' generation: ' + run.stderr[-2000:])
        repo, revision = SOURCES[key]
        top = name + '_core'
        rtl = ['netx_generated/' + top + '.v']
        recipe = {'schema_version': 1, 'id': top, 'mode': 'sequential-recovery',
            'project': {'name': repo, 'upstream_url': 'https://github.com/' + repo, 'revision': revision},
            'source': {'top': top, 'original_module': 'LiteSATACore' if name == 'litesata' else 'LiteDRAMAXI2Native', 'frontend': 'verilog',
                       'verilog_files': rtl, 'files': rtl, 'include_dirs': [], 'defines': [], 'parameters': {}},
            'formal': {'clock': 'sys_clk', 'reset': 'sys_rst', 'reset_active': 1,
                       'expected': 'equivalent', 'proof_timeout_seconds': 1800},
            'recovery': {'family': name, 'origin': 'real', 'axis': 'state', 'variant': '32bit_full_core',
                         'pair_kind': 'independent_design', 'seed': 97173, 'mapping': 'simple',
                         'initial_state': 'zero_uninitialized', 'require_functional_test': True,
                         'category': 'storage_protocol',
                         'dependencies': [{'name': SOURCES[k][0], 'revision': SOURCES[k][1]} for k in ('migen_litex', 'litex')],
                         'abstraction': ['Express SATA command FIS encoding/decoding, sector/count arithmetic and payload transfer.',
                                         'Express CRC and scrambling updates, link primitives and transport packet boundaries.',
                                         'Express command/link state, backpressure, retry/error responses and reset.']}}
        tests = ['test.test_command', 'test.test_bist']
        oracle = 'upstream full-core HDD read/write and BIST with randomized link/command stalls'
        if name == 'litedram_axi':
            recipe['recovery'].update(category='memory_controller_bridge', variant='read_modify_write',
                abstraction=['Express AXI burst address/length/ID handling and native-memory request conversion.',
                             'Express partial byte writes through read-modify-write arbitration and data merging.',
                             'Express independent read/write buffering, stalls, response ordering and reset.'])
            tests = ['test.test_axi']
            oracle = 'upstream DRAMMemory oracle with random bursts, read/write stalls, IDs and partial write RMW tests'
        return source, recipe, {'kind': 'migen', 'python': str(python), 'env': env, 'tests': tests, 'oracle': oracle}
    if name=='tdma_scheduler':
        source=acquire(cache,'corundum')/'fpga/common';repo,revision=SOURCES['corundum'];rtl=['rtl/tdma_scheduler.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'verilog','verilog_files':rtl,'files':rtl+['tb/tdma_scheduler/test_tdma_scheduler.py'],
                      'include_dirs':[],'defines':[],'parameters':{'INDEX_WIDTH':8}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'time_triggered_scheduling',
                        'abstraction':['Express seconds/nanoseconds normalization, schedule and timeslot timestamp arithmetic.',
                                       'Express runtime schedule/active-period updates, slot index and start/end/active intervals.',
                                       'Express time-step resynchronization, lock/error conditions, enable gating and reset.']}}, {'kind':'tdma_scheduler'}
    if name in {'eth_mac_10g','eth_phy_10g'}:
        source=acquire(cache,'ethernet');repo,revision=SOURCES['ethernet'];generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        header,body=(source/'rtl'/f'{name}.v').read_text().split('\n);',1)
        # The upstream tests already use synchronous RX/TX clocks and resets.
        # Close those domains together in the selected single-clock variant.
        body=re.sub(r'\btx_clk\b','rx_clk',body);body=re.sub(r'\btx_rst\b','rx_rst',body)
        (generated/f'{name}.v').write_text(header+'\n);'+body)
        if name=='eth_mac_10g':
            modules=['axis_xgmii_rx_32','axis_xgmii_rx_64','axis_xgmii_tx_32','axis_xgmii_tx_64',
                     'mac_ctrl_rx','mac_ctrl_tx','mac_pause_ctrl_rx','mac_pause_ctrl_tx','lfsr']
            params={'DATA_WIDTH':64,'KEEP_WIDTH':8,'CTRL_WIDTH':8,'ENABLE_PADDING':1,'ENABLE_DIC':1,'MIN_FRAME_LENGTH':64,
                    'PTP_TS_ENABLE':1,'PTP_TS_FMT_TOD':1,'PTP_TS_WIDTH':96,'TX_PTP_TS_CTRL_IN_TUSER':1,
                    'TX_PTP_TAG_ENABLE':1,'TX_PTP_TAG_WIDTH':16,'TX_USER_WIDTH':18,'RX_USER_WIDTH':97,'PFC_ENABLE':1,'PAUSE_ENABLE':1}
            checks=['Express packet framing, padding, byte lanes, CRC generation/checking and deficit idle count.',
                    'Express PTP timestamp/tag handling and link/per-priority pause packet generation and consumption.',
                    'Express interacting TX/RX control, underrun/error/status paths, stalls and reset.']
        else:
            modules=[name+p for p in ['_rx','_rx_if','_rx_ber_mon','_rx_frame_sync','_rx_watchdog','_tx','_tx_if']]
            modules+=['xgmii_baser_dec_64','xgmii_baser_enc_64','lfsr']
            params={'DATA_WIDTH':64,'CTRL_WIDTH':8,'HDR_WIDTH':2,'BIT_REVERSE':0,'SCRAMBLER_DISABLE':0,'PRBS31_ENABLE':1,
                    'TX_SERDES_PIPELINE':2,'RX_SERDES_PIPELINE':2,'BITSLIP_HIGH_CYCLES':1,'BITSLIP_LOW_CYCLES':8,'COUNT_125US':195}
            checks=['Express XGMII/64b66b block coding and scrambling/descrambling polynomial updates.',
                    'Express PRBS31 generation/checking, block lock, bit slip, BER and watchdog counters.',
                    'Express RX/TX pipelines, malformed blocks, recovery/status transitions and reset.']
        rtl=['netx_generated/'+name+'.v']+['rtl/'+p+'.v' for p in modules]
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'verilog','verilog_files':rtl,'files':rtl+['rtl/'+name+'.v',f'tb/{name}/test_{name}.py'],
                      'include_dirs':[],'defines':[],'parameters':params},
            'formal':{'clock':'rx_clk','reset':'rx_rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'single_clock','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,
                        'category':'ethernet_mac' if name=='eth_mac_10g' else 'ethernet_phy','abstraction':checks}}, {'kind':'cocotb','top':name,'files':[]}
    if name=='koios_reduction':
        source=acquire(cache,'vtr');repo,revision=SOURCES['vtr'];rtl=['vtr_flow/benchmarks/verilog/koios/reduction_layer.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':'VTR/Koios','upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'reduction_unit','frontend':'verilog','verilog_files':rtl,'files':rtl,'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'reset','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'boundary','variant':'128_inputs','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'neural_reduction',
                        'abstraction':['Express all 128 inputs through the pipelined sum/max/min reduction.',
                                       'Express the shared mode-dependent operators, 20-bit intermediate precision and feedback accumulation.',
                                       'Express mode changes across in-flight stages and synchronous reset of every pipeline stage.']}}, {'kind':'koios_reduction'}
    if name in {'machsuite_spmv','machsuite_viterbi'}:
        from .hls import bambu_sparse_hmm
        family=name.split('_')[1];root=acquire(cache,'machsuite');source,validation=bambu_sparse_hmm(root,family);repo,revision=SOURCES['machsuite']
        checks=(['Express signed values, sparse row ranges, gathered vector operands and dot-product accumulation.',
                 'Express data-dependent inner-loop bounds, indirect column accesses and packed row results.',
                 'Express latched runtime arrays, memory/control sequencing, completion and reset.'] if family=='spmv' else
                ['Express transition/emission likelihood accumulation and minimum selection over predecessor states.',
                 'Express observation iteration, likelihood storage, final-state selection and backward path reconstruction.',
                 'Express runtime tables, floating-point additions/comparisons, launch/completion and reset.'])
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'kernel_closed','original_module':family,'frontend':'verilog','verilog_files':['kernel.v','kernel_closed.sv'],
                      'files':['kernel.v','kernel_closed.sv','kernel.c',family+'.c',family+'.h'],'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'crs4_integer' if family=='spmv' else 'hmm4x8_double',
                        'pair_kind':'independent_design','seed':97173,'mapping':'simple','initial_state':'zero_uninitialized',
                        'require_functional_test':True,'category':'sparse_linear_algebra' if family=='spmv' else 'dynamic_programming','abstraction':checks}}, {'kind':'hls','validation':validation}
    if name=='machsuite_merge':
        from .hls import bambu_sort
        root=acquire(cache,'machsuite');source,validation=bambu_sort(root);repo,revision=SOURCES['machsuite']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'sort_closed','original_module':'ms_mergesort','frontend':'verilog',
                      'verilog_files':['sort_runtime.v','sort_closed.sv'],'files':['sort_runtime.v','sort_closed.sv','sort.c','sort.h','sort_runtime.c'],
                      'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'merge16','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'sorting',
                        'abstraction':['Express signed input unpacking, merge comparisons and sorted output selection.',
                                       'Express merge passes, temporary array addressing, data-dependent indices and loop termination.',
                                       'Express latched runtime arguments, launch/completion state, result holding and reset.']}}, {'kind':'hls','validation':validation}
    if name in {'queue_manager','ptp_clock'}:
        key='corundum' if name=='queue_manager' else 'ethernet'
        source=acquire(cache,key);repo,revision=SOURCES[key]
        if key=='corundum':source=source/'fpga/common'
        params=({'ADDR_WIDTH':64,'REQ_TAG_WIDTH':8,'OP_TABLE_SIZE':16,'OP_TAG_WIDTH':8,
                 'QUEUE_INDEX_WIDTH':8,'CPL_INDEX_WIDTH':8,'QUEUE_PTR_WIDTH':16,'LOG_QUEUE_SIZE_WIDTH':4,
                 'DESC_SIZE':16,'LOG_BLOCK_SIZE_WIDTH':2,'PIPELINE':2,'AXIL_DATA_WIDTH':32,'AXIL_ADDR_WIDTH':13,'AXIL_STRB_WIDTH':4}
                if name=='queue_manager' else {'PERIOD_NS_WIDTH':4,'OFFSET_NS_WIDTH':4,'DRIFT_NS_WIDTH':4,'FNS_WIDTH':16,
                    'PERIOD_NS':6,'PERIOD_FNS':0x6666,'DRIFT_ENABLE':1,'DRIFT_NS':0,'DRIFT_FNS':2,'DRIFT_RATE':5,'PIPELINE_OUTPUT':0})
        checks=(['Express per-queue configuration, descriptor address/size and producer/consumer pointer arithmetic.',
                 'Express operation-table allocation, outstanding dequeues, commit ordering and empty/error responses.',
                 'Express AXI-Lite byte writes, request/response/doorbell stalls, concurrent updates and reset.'] if name=='queue_manager' else
                ['Express 96-bit seconds/nanoseconds and 64-bit fractional timestamp arithmetic and rollover.',
                 'Express signed offset adjustments, periodic fractional drift correction and update intervals.',
                 'Express timestamp loads, step/pps pulses, simultaneous configuration changes and reset.'])
        rtl=['rtl/'+name+'.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'verilog','verilog_files':rtl,'files':rtl+[f'tb/{name}/test_{name}.py'],
                      'include_dirs':[],'defines':[],'parameters':params},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,
                        'category':'transaction_queues' if name=='queue_manager' else 'timekeeping','abstraction':checks}}, {'kind':'cocotb','top':name,'files':[]}
    if name=='freecores_fpu':
        source=acquire(cache,name);repo,revision=SOURCES[name];generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        (generated/'fpu_pipeline.v').write_text('''module fpu_pipeline(input clk,rst,input in_valid,input [1:0] rmode,input [2:0] op,
input [31:0] a,b,output out_valid,output [31:0] result,output [7:0] status);
wire [31:0] raw;wire [7:0] flags;reg [3:0] valid=0;
fpu core(.clk(clk),.rmode(rmode),.fpu_op(op),.opa(a),.opb(b),.out(raw),
.inf(flags[7]),.snan(flags[6]),.qnan(flags[5]),.ine(flags[4]),.overflow(flags[3]),.underflow(flags[2]),.zero(flags[1]),.div_by_zero(flags[0]));
always @(posedge clk) if(rst) valid<=0;else valid<={valid[2:0],in_valid};
assign out_valid=valid[3];assign result=out_valid ? raw : 32'd0;assign status=out_valid ? flags : 8'd0;
endmodule
''')
        rtl=[]
        for path in sorted((source/'verilog').glob('*.v')):
            # Upstream debug taps refer to its original testbench hierarchy.
            # Simulate the exact synthesis-visible logic with those taps absent.
            text=re.sub(r'// synopsys translate_off.*?// synopsys translate_on','',path.read_text(),flags=re.S)
            target=generated/path.name;target.write_text(text);rtl.append(str(target.relative_to(source)))
        rtl+=['netx_generated/fpu_pipeline.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'fpu_pipeline','original_module':'fpu','frontend':'verilog','verilog_files':rtl,'files':rtl+['test_bench/test_top.v'],
                      'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'boundary','variant':'all_ops_pipeline','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'floating_point',
                        'abstraction':['Express runtime add/subtract/multiply/divide and integer conversion operations.',
                                       'Express exponent alignment, significand normalization, rounding and exception flags.',
                                       'Express operation/control pipelines, input validity and reset-flushed output validity.']}}, {'kind':'freecores_fpu'}
    if name=='hazard3':
        source=acquire(cache,name);repo,revision=SOURCES[name];generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        text=(source/'hdl/hazard3_cpu_1port.v').read_text().replace('module hazard3_cpu_1port','module hazard3_single_clock')
        text=re.sub(r'\s*input wire\s+clk_always_on,','',text).replace('(clk_always_on)','(clk)').replace('posedge clk_always_on','posedge clk')
        (generated/'hazard3_single_clock.v').write_text(text)
        rtl=['hdl/'+line.split()[1] for line in (source/'hdl/hazard3.f').read_text().splitlines() if line.startswith('file ')]
        rtl+=['netx_generated/hazard3_single_clock.v'];includes=['hdl']
        params={'EXTENSION_ZBA':1,'EXTENSION_ZBB':1,'EXTENSION_ZBS':1,'EXTENSION_ZCB':1,'EXTENSION_ZCMP':1,
                'EXTENSION_ZIFENCEI':1,'EXTENSION_XH3IRQ':1,'NUM_IRQS':16}
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'hazard3_single_clock','original_module':'hazard3_cpu_1port','frontend':'slang','verilog_files':rtl,
                      'files':rtl+included_headers(source,rtl,includes),'include_dirs':includes,'defines':[],'parameters':params},
            'formal':{'clock':'clk','reset':'rst_n','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'single_clock_imac_bitmanip','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'processor',
                        'abstraction':['Express instruction/operand decode, arithmetic, mul/div, compressed instructions and register updates.',
                                       'Express fetch/load-store arbitration, AHB address/data phases, byte selection and stalls.',
                                       'Express branches, traps, interrupt priorities, debug/CSR state and reset sequencing.']}}, {'kind':'hazard3'}
    if name=='axisrle':
        source=acquire(cache,'wbscope');repo,revision=SOURCES['wbscope'];generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        shutil.copyfile(acquire(cache,'zipcpu')/'rtl/ex/skidbuffer.v',generated/'skidbuffer.v')
        rtl=['rtl/axisrle.v','netx_generated/skidbuffer.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'verilog','verilog_files':rtl,'files':rtl,'include_dirs':[],'defines':[],
                      'parameters':{'C_AXIS_DATA_WIDTH':12}},
            'formal':{'clock':'S_AXI_ACLK','reset':'S_AXI_ARESETN','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'trace_compression',
                        'dependencies':[{'name':SOURCES['zipcpu'][0],'revision':SOURCES['zipcpu'][1],'path':'rtl/ex/skidbuffer.v'}],
                        'abstraction':['Express literal/repetition token encoding and run-length accumulation/overflow.',
                                       'Express sticky asynchronous trigger/encoding requests and single trigger attribution.',
                                       'Express skid/intermediate/output pipeline acceptance, backpressure and reset priorities.']}}, {'kind':'axisrle'}
    if name in {'udp_checksum_gen_64','axis_stat_counter','axis_wb_master'}:
        key='wishbone' if name=='axis_wb_master' else 'ethernet'
        source=acquire(cache,key);repo,revision=SOURCES[key]
        if name=='axis_stat_counter':source=source/'lib/axis'
        params={};test_top=name
        if name=='udp_checksum_gen_64':
            rtl=['rtl/udp_checksum_gen_64.v','lib/axis/rtl/axis_fifo.v']
            params={'PAYLOAD_FIFO_DEPTH':2048,'HEADER_FIFO_DEPTH':8}
            checks=['Express folded UDP pseudoheader/payload checksum, byte validity and odd-byte alignment.',
                    'Express packet length/header completion, payload and header queues and their addresses.',
                    'Express input/output handshakes, partial frames, simultaneous transactions and reset.']
        elif name=='axis_stat_counter':
            rtl=['rtl/axis_stat_counter.v'];params={'DATA_WIDTH':64,'KEEP_WIDTH':8}
            checks=['Express accepted-byte, frame and tick counting with exact byte-mask treatment.',
                    'Express triggered counter snapshots and tagged serialized report construction.',
                    'Express report backpressure, concurrent monitoring, trigger priority and reset.']
        else:
            rtl=['rtl/axis_wb_master.v'];test_top='axis_wb_master_8_32'
            params={'AXIS_DATA_WIDTH':8,'WB_DATA_WIDTH':32,'WB_ADDR_WIDTH':32,'COUNT_SIZE':16,'IMPLICIT_FRAMING':0}
            checks=['Express command/address/length parsing and byte assembly across incoming stream beats.',
                    'Express Wishbone read/write requests, byte enables, address increments and response serialization.',
                    'Express malformed frames, bus errors, stream/bus stalls and reset priorities.']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo+('/lib/axis' if name=='axis_stat_counter' else ''),'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'verilog','verilog_files':rtl,'files':rtl+[f'tb/test_{test_top}.py',f'tb/test_{test_top}.v'],
                      'include_dirs':[],'defines':[],'parameters':params},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,
                        'category':'packet_checksum' if name=='udp_checksum_gen_64' else 'instrumentation' if name=='axis_stat_counter' else 'transaction_bridge',
                        'abstraction':checks}}, {'kind':'myhdl','top':test_top,'files':[]}
    if name == 'des3_transaction':
        source=acquire(cache,'des');repo,revision=SOURCES['des'];generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        (generated/'des3_transaction.v').write_text('''module des3_transaction(
input clk,rst,start,decrypt,input [63:0] block_in,input [55:0] key1,key2,key3,
input out_ready,output in_ready,output reg out_valid,output reg [63:0] result);
reg active;reg [5:0] round;reg [63:0] message;reg [55:0] k1,k2,k3;reg mode;
wire [63:0] value;assign in_ready=!active && (!out_valid || out_ready);
des3 core(.clk(clk),.desIn(message),.key1(k1),.key2(k2),.key3(k3),.decrypt(mode),.roundSel(round),.desOut(value));
always @(posedge clk) begin
 if(rst) begin active<=0;round<=0;message<=0;k1<=0;k2<=0;k3<=0;mode<=0;out_valid<=0;result<=0;end
 else begin
  if(out_ready) out_valid<=0;
  if(start && in_ready) begin active<=1;round<=0;message<=block_in;k1<=key1;k2<=key2;k3<=key3;mode<=decrypt;end
  else if(active) begin
   if(round==47) begin result<=value;out_valid<=1;active<=0;end
   else round<=round+1'b1;
  end
 end
end
endmodule
''')
        rtl=['rtl/verilog/common/'+p.name for p in sorted((source/'rtl/verilog/common').glob('*.v'))]
        rtl+=['rtl/verilog/area_opt/des3.v','rtl/verilog/area_opt/key_sel3.v','rtl/verilog/area_opt/key_sel.v','netx_generated/des3_transaction.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'original_module':'des3','frontend':'verilog','verilog_files':rtl,
                      'files':rtl+['bench/verilog/des3_test_ao.v'],'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'des3','origin':'real','axis':'boundary','variant':'area_transaction','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'block_cipher',
                        'abstraction':['Express DES Feistel updates, the eight nonlinear S-boxes and bit permutations.',
                                       'Express the three-key EDE/DED schedule and all 48 round transitions.',
                                       'Express latched transactions, response backpressure, result holding and reset.']}}, {'kind':'des3'}
    if name == 'arlet6502':
        source=acquire(cache,name);repo,revision=SOURCES[name];rtl=['cpu.v','ALU.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'cpu','original_module':'cpu','frontend':'verilog','verilog_files':rtl,'files':rtl+['README.md'],
                      'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'reset','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'processor_8bit',
                        'abstraction':['Express 6502 instruction decoding, addressing modes, ALU and status flags.',
                                       'Express program counter, register/stack updates, interrupt/reset sequencing and microcycles.',
                                       'Express synchronous memory read/write timing, RDY stalls and exact output updates.']}}, {'kind':'arlet6502'}
    if name == 'neorv32_cpu':
        root=acquire(cache,'neorv32');repo,revision=SOURCES['neorv32']
        source,validation=neorv32_source(root)
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'neorv32_cpu','original_module':'neorv32_cpu','frontend':'verilog',
                      'verilog_files':['neorv32_cpu.v'],'files':['neorv32_cpu.v','LICENSE'],
                      'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk_i','reset':'rstn_i','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'imc_bitmanip','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'processor',
                        'abstraction':['Express instruction fetch/decode, register-file semantics, ALU and multiply/divide execution.',
                                       'Express compressed instructions, branches, bit manipulation, CSR/trap/interrupt state and control priorities.',
                                       'Express instruction/data bus transactions, load/store byte handling, stalls and asynchronous reset.']}}, {'kind':'hls','validation':validation}
    if name in {'axis_ram_switch','axis_frame_length_adjust_fifo'}:
        source=acquire(cache,'ethernet')/'lib/axis';repo,revision=SOURCES['ethernet']
        if name=='axis_ram_switch':
            generated=source/'netx_generated';generated.mkdir(exist_ok=True)
            run=execute(['python3',str(source/'rtl/axis_ram_switch_wrap.py'),'-p','2','2'],generated,30)
            if run.returncode:raise DatasetError('RAM switch test wrapper generation failed')
            rtl=['rtl/'+p+'.v' for p in ('axis_ram_switch','axis_adapter','arbiter','priority_encoder')]
            rtl+=['netx_generated/axis_ram_switch_wrap_2x2.v']
            params={'S_COUNT':2,'M_COUNT':2,'FIFO_DEPTH':4096,'CMD_FIFO_DEPTH':32,'SPEEDUP':0,
                    'S_DATA_WIDTH':32,'S_KEEP_ENABLE':1,'S_KEEP_WIDTH':4,'M_DATA_WIDTH':32,'M_KEEP_ENABLE':1,'M_KEEP_WIDTH':4,
                    'ID_ENABLE':1,'S_ID_WIDTH':16,'M_ID_WIDTH':17,'M_DEST_WIDTH':8,'S_DEST_WIDTH':9,
                    'USER_ENABLE':1,'USER_WIDTH':1,'USER_BAD_FRAME_VALUE':1,'USER_BAD_FRAME_MASK':1,
                    'DROP_BAD_FRAME':0,'DROP_WHEN_FULL':0,'UPDATE_TID':1,'ARB_TYPE_ROUND_ROBIN':1,'ARB_LSB_HIGH_PRIORITY':1,'RAM_PIPELINE':2}
            test={'kind':'cocotb','top':name,'simulation_top':'axis_ram_switch_wrap_2x2','fixed_parameters':['S_COUNT','M_COUNT']}
            checks=['Express per-input frame assembly, shared packet RAM and address allocation.',
                    'Express command queues, packet-preserving routing and competing RAM/output arbitration.',
                    'Express stream width adaptation, byte validity, bad-frame/full conditions, stalls and reset.']
        else:
            rtl=['rtl/'+p+'.v' for p in ('axis_frame_length_adjust_fifo','axis_frame_length_adjust','axis_fifo')]
            params={'DATA_WIDTH':32,'KEEP_ENABLE':1,'KEEP_WIDTH':4,'ID_ENABLE':1,'ID_WIDTH':8,'DEST_ENABLE':1,'DEST_WIDTH':8,
                    'USER_ENABLE':1,'USER_WIDTH':1,'FRAME_FIFO_DEPTH':1024,'HEADER_FIFO_DEPTH':8}
            test={'kind':'cocotb','top':name}
            checks=['Express frame-length measurement, runtime truncation/padding and final-byte masks.',
                    'Express the separate frame and status queues and their ordered completion metadata.',
                    'Express stalls, FIFO overflow, user errors and reset/partial-frame handling.']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo+'/lib/axis','upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'slang','verilog_files':rtl,'files':rtl+[f'tb/{name}/test_{name}.py'],
                      'include_dirs':[],'defines':[],'parameters':params},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,
                        'category':'packet_storage' if name=='axis_ram_switch' else 'packet_framing','abstraction':checks}},test
    if name == 'qflexpress':
        source=acquire(cache,'qspiflash');repo,revision=SOURCES['qspiflash'];rtl=['rtl/qflexpress.v']
        generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        text=(source/rtl[0]).read_text()
        text=re.sub(r'(localparam\s+DW\s*=\s*32),',r'\1',text)
        (generated/'qflexpress.v').write_text(text);rtl=['netx_generated/qflexpress.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'verilog','verilog_files':rtl,
                      'files':rtl+['rtl/qflexpress.v','bench/cpp/qflexpress_tb.cpp','bench/cpp/flashsim.cpp'],
                      'include_dirs':[],'defines':[],'parameters':{'NDUMMY':8}},
            'formal':{'clock':'i_clk','reset':'i_reset','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,
                        'category':'flash_storage','abstraction':['Express startup command sequencing, SPI/quad lane shifting and read assembly.',
                                       'Express sequential-address request pipelining and configuration/program/erase command paths.',
                                       'Express bus acknowledgement/stall, chip-select timing, byte order and reset.']}}, {'kind':'qflexpress'}
    if name == 'omsp_timer':
        source=acquire(cache,'openmsp430');repo,revision=SOURCES['openmsp430']
        rtl=['core/rtl/verilog/periph/omsp_timerA.v','core/rtl/verilog/omsp_sync_cell.v']
        includes=['core/rtl/verilog/periph','core/rtl/verilog']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'omsp_timerA','frontend':'verilog','verilog_files':rtl,
                      'files':rtl+included_headers(source,rtl,includes),'include_dirs':includes,'defines':[],'parameters':{}},
            'formal':{'clock':'mclk','reset':'puc_rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'omsp_timer','origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','require_functional_test':True,'category':'timer_capture',
                        'abstraction':['Express timer up/continuous/up-down modes, clock selection, prescaling and freeze.',
                                       'Express three capture/compare channels, edge selection, PWM and interrupt priorities.',
                                       'Express peripheral register reads/writes, flag side effects and asynchronous reset.']}}, {'kind':'omsp_timer'}
    if name == 'ascon_verilog':
        source=acquire(cache,name);repo,revision=SOURCES[name];rtl=['rtl/ascon_core.sv'];includes=['rtl']
        generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        text=(source/rtl[0]).read_text().replace('fsm_t fsm_d, fsm_q;',
            "fsm_t fsm_d, fsm_q; logic [4:0] fsm_q_bits;\n  assign fsm_q = fsm_t'(fsm_q_bits);")
        text=text.replace('.data_q(fsm_q)', '.data_q(fsm_q_bits)')
        (generated/'ascon_core.sv').write_text(text);rtl=['netx_generated/ascon_core.sv']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'ascon_core','frontend':'slang','verilog_files':rtl,
                      'files':rtl+included_headers(source,rtl,includes)+['rtl/ascon_core.sv','LICENSE','test.py','ascon.py','Makefile'],
                      'include_dirs':includes,'defines':['V3'],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'ascon','origin':'real','axis':'boundary','variant':'v3','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','require_functional_test':True,'category':'authenticated_encryption',
                        'abstraction':['Express the full duplex permutation, nonlinear substitution, rotations and round constants.',
                                       'Express encryption/decryption/hash/XOF modes, key addition, domain separation and partial-block padding.',
                                       'Express key/data handshakes, squeezing, authentication, stalls and reset.']}}, {'kind':'ascon'}
    if name == 'wb_conmax':
        source=acquire(cache,name);repo,revision=SOURCES[name]
        rtl=sorted(str(p.relative_to(source)) for p in (source/'rtl/verilog').glob('*.v') if p.name!='wb_conmax_defines.v')
        includes=['rtl/verilog','bench/verilog']
        tests=['bench/verilog/'+p for p in ('test_bench_top.v','wb_slv_model.v','wb_mast_model.v')]
        generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        text=(source/tests[0]).read_text().replace('repeat(100)\t@(posedge clk);\n$finish;',
            'repeat(100) @(posedge clk);\nif(error_cnt) $fatal(1,"WISHBONE regression failed");\n$display("CONMAX PASS");$finish;')
        (generated/'test_bench_top.v').write_text(text);tests[0]='netx_generated/test_bench_top.v'
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'wb_conmax_top','frontend':'verilog','verilog_files':rtl,
                      'files':rtl+tests+included_headers(source,rtl+tests,includes),'include_dirs':includes,'defines':[],'parameters':{}},
            'formal':{'clock':'clk_i','reset':'rst_i','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','require_functional_test':True,'category':'bus_fabric',
                        'abstraction':['Express eight-master/sixteen-slave address, data and response routing.',
                                       'Express programmable priority registers and per-slave arbitration with transaction ownership.',
                                       'Express byte enables, cycle/strobe/ack/error/retry interaction and reset.']}}, {
            'kind':'verilog','top':'test','files':tests,'success':'CONMAX PASS','failure':r'\bERROR:'}
    if name == 'mor1kx_alu':
        source=acquire(cache,'mor1kx');repo,revision=SOURCES['mor1kx']
        original='rtl/verilog/mor1kx_execute_alu.v';text=(source/original).read_text()
        settings={'FEATURE_MULTIPLIER':'SERIAL','FEATURE_DIVIDER':'SERIAL','OPTION_SHIFTER':'SERIAL',
                  'FEATURE_OVERFLOW':'ENABLED','FEATURE_ADDC':'ENABLED','FEATURE_ROR':'ENABLED',
                  'FEATURE_EXT':'ENABLED','FEATURE_CMOV':'ENABLED','FEATURE_FFL1':'REGISTERED'}
        for parameter,value in settings.items():
            text,count=re.subn(r'(parameter\s+'+parameter+r'\s*=\s*)"[^"]*"',r'\1"'+value+'"',text,count=1)
            if count!=1:raise DatasetError('MOR1KX parameter missing: '+parameter)
        generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        (generated/'mor1kx_execute_alu.v').write_text(text)
        rtl=['netx_generated/mor1kx_execute_alu.v'];includes=['rtl/verilog']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'mor1kx_execute_alu','frontend':'verilog','verilog_files':rtl,
                      'files':rtl+[original]+included_headers(source,rtl,includes),'include_dirs':includes,'defines':['SYNTHESIS'],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'mor1kx_alu','origin':'real','axis':'boundary','variant':'serial','pair_kind':'independent_design',
                        'seed':97173,'mapping':'simple','initial_state':'zero_uninitialized','require_functional_test':True,'category':'execution',
                        'abstraction':['Express arithmetic/logic, extension, shifts, conditional moves and first/last-one operations.',
                                       'Express serial multiplication and signed/unsigned division recurrences, completion and flags.',
                                       'Express operand/immediate/branch selection, decode/execute holds, result priority and reset.']}}, {'kind':'mor1kx_alu'}
    if name == 'lzrw1_decompress':
        source=acquire(cache,'lzrw1');repo,revision=SOURCES['lzrw1']
        rtl=['decompressor/history_buffer.sv','decompressor/decompressor_top.sv']
        generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        original=rtl[-1]
        text=(source/original).read_text()
        # Upstream trailing SVA checks are simulation diagnostics only.
        (generated/'decompressor_top.sv').write_text(text.split('// assertions')[0]+'endmodule\n')
        rtl[-1]='netx_generated/decompressor_top.sv'
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'decompressor_top','frontend':'slang','verilog_files':rtl,
                      'files':rtl+[original,'license.md'],'include_dirs':[],'defines':[],
                      'parameters':{'HISTORY_SIZE':256}},
            'formal':{'clock':'clock','reset':'reset','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'lzrw1','origin':'real','axis':'state','variant':'decompress',
                        'pair_kind':'independent_design','seed':97173,'mapping':'simple',
                        'require_functional_test':True,'category':'compression',
                        'abstraction':['Express literal and length/offset token decoding and output byte selection.',
                                       'Express the circular history, overlapping copies, wraparound and data-dependent completion.',
                                       'Express busy/input acceptance, output-valid timing and asynchronous reset.']}}, {'kind':'lzrw1'}
    if name in {'arp','ip','axis_baser_rx_64','axis_cobs_decode','axil_interconnect','axi_interconnect','uart'}:
        key={'arp':'ethernet','ip':'ethernet','axis_baser_rx_64':'ethernet','axis_cobs_decode':'ethernet',
             'axil_interconnect':'axi','axi_interconnect':'axi','uart':'uart'}[name]
        source=acquire(cache,key);repo,revision=SOURCES[key]
        if name=='axis_cobs_decode':source=source/'lib/axis'
        test_top=name+'_4x4' if name in {'axil_interconnect','axi_interconnect'} else 'uart_tx' if name=='uart' else name
        text=(source/f'tb/test_{test_top}.py').read_text()
        rtl=[p.replace('%s',name) for p in re.findall(r'srcs.append\("\.\./([^"\n]+)"',text)]
        # The test wrapper's explicit defaults equal the parameterized RTL;
        # address windows for AXI-lite are automatically assigned identically.
        parameters={'S_COUNT':4,'M_COUNT':4} if name in {'axil_interconnect','axi_interconnect'} else {}
        if name=='arp':parameters={'CACHE_ADDR_WIDTH':2,'REQUEST_RETRY_COUNT':4,'REQUEST_RETRY_INTERVAL':150,'REQUEST_TIMEOUT':400}
        if name=='uart':rtl=['rtl/uart.v','rtl/uart_rx.v','rtl/uart_tx.v']
        tests=[f'tb/test_{test_top}.py',f'tb/test_{test_top}.v']
        checks={
            'axis_baser_rx_64':['Express 64b/66b block and control-code decoding, lane alignment and start/terminate detection.',
                                'Express packet assembly, CRC32 updates, tail-byte selection and FCS validation.',
                                'Express receive state, invalid block/frame paths, output timing and reset.'],
            'arp':['Express ARP packet parsing/emission and request/reply address selection.',
                   'Express cache lookup/update, retry timing and request completion.',
                   'Express both packet handshakes, errors, stalls and reset.'],
            'ip':['Express Ethernet/IP header fields, length/checksum handling and payload progression.',
                  'Express ARP query/response coordination, routing and unreachable/error paths.',
                  'Express concurrent transmit/receive handshakes, buffering and reset.'],
            'axis_cobs_decode':['Express COBS run lengths, literal bytes and inserted zero bytes.',
                                'Express malformed-block detection, packet termination and error propagation.',
                                'Express input/output backpressure, pending byte state and reset.'],
            'axi_interconnect':['Express AXI burst fields, byte strobes and address-region routing.',
                                'Express shared read/write arbitration, ID/response routing and burst beat updates.',
                                'Express transaction holds, decode errors, all channel handshakes and reset.'],
            'axil_interconnect':['Express AXI-lite address-region decoding and per-master target selection.',
                                 'Express arbitration, separate read/write transaction progression and response routing.',
                                 'Express channel holds, byte strobes, decode errors and reset.'],
            'uart':['Express start/data/stop bit serialization and receive sampling at the configured baud period.',
                    'Express counters, transmit/receive progress, framing/overrun errors and data buffering.',
                    'Express stream handshakes, simultaneous transmit/receive activity and reset.']}
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo+('/lib/axis' if name=='axis_cobs_decode' else ''),'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'verilog_files':rtl,'files':rtl+tests,'frontend':'slang' if name in {'arp','axis_baser_rx_64'} else 'verilog','include_dirs':[],'defines':[],'parameters':parameters},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,
                        'category':{'arp':'network','ip':'network','axis_baser_rx_64':'ethernet_pcs','axis_cobs_decode':'byte_encoding',
                                    'axil_interconnect':'bus_interconnect','axi_interconnect':'bus_interconnect','uart':'serial_communication'}[name],
                        'abstraction':checks[name]}}, {'kind':'uart' if name=='uart' else 'myhdl','top':test_top,'files':tests}
    if name in {'pi_controller','vtr_diffeq'}:
        key='foc' if name=='pi_controller' else 'vtr';source=acquire(cache,key);repo,revision=SOURCES[key]
        top='pi_controller' if key=='foc' else 'diffeq_paj_convert'
        rtl=['RTL/foc/pi_controller.v' if key=='foc' else 'vtr_flow/benchmarks/verilog/diffeq1.v']
        checks=([
            'Express signed tracking error, proportional gain and accumulated integral error.',
            'Express the 57-bit truncated products, symmetric saturation and fixed-point output slice.',
            'Express all five pipeline stages, sample enables, coefficient capture and reset.'] if key=='foc' else [
            'Express the coupled differential-equation recurrence and exact modulo-32-bit products/sums.',
            'Express runtime initial conditions, step size, termination bound and data-dependent iteration.',
            'Express load/iterate/output scheduling, held outputs and reset behavior.'])
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':top,'frontend':'verilog','verilog_files':rtl,'files':rtl,'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rstn' if key=='foc' else 'reset','reset_active':0 if key=='foc' else 1,
                      'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,'mapping':'simple',
                        'category':'motor_control' if key=='foc' else 'numerical_integration','abstraction':checks}}, {'kind':'numeric'}
    if name=='spdif':
        source=acquire(cache,'audio');repo,revision=SOURCES['audio'];rtl=['src_v/spdif_core.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'spdif_core','frontend':'verilog','verilog_files':rtl,'files':rtl+['LICENSE'],
                      'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk_i','reset':'rst_i','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'digital_audio',
                        'abstraction':['Express stereo sample capture, left/right selection and 192-frame audio blocks.',
                                       'Express Z/X/Y preambles, subframe layout, parity and biphase-mark coding.',
                                       'Express bit enables, request timing, held output and reset.']}}, {'kind':'spdif'}
    if name=='zip_pfcache':
        source=acquire(cache,'zipcpu');repo,revision=SOURCES['zipcpu'];rtl=['rtl/core/pfcache.v']
        tests=['sim/verilator/'+f for f in ('pfcache_tb.cpp','testb.h','memsim.cpp','memsim.h','byteswap.cpp','byteswap.h')]
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'pfcache','frontend':'verilog','verilog_files':rtl,'files':rtl+tests,'include_dirs':[],
                      'defines':[],'parameters':{'LGCACHELEN':8,'LGLINES':5}},
            'formal':{'clock':'i_clk','reset':'i_reset','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,'category':'instruction_cache',
                        'abstraction':['Express cache data/tag storage, line/index/offset selection and hit decisions.',
                                       'Express Wishbone burst fills, request/response addressing, errors and invalidation.',
                                       'Express new-PC redirection, instruction stalls, fill cancellation and reset.']}}, {'kind':'zip_pfcache'}
    if name in {'pcie_msix','pcie_tlp_fifo_mux'}:
        source=acquire(cache,'pcie');repo,revision=SOURCES['pcie'];includes=[]
        tests=[f'tb/{name}/test_{name}.py'];test={'kind':'cocotb','top':name,'files':tests}
        if name=='pcie_msix':
            rtl=['rtl/pcie_msix.v'];params={'IRQ_INDEX_WIDTH':6,'AXIL_ADDR_WIDTH':11}
            checks=['Express MSI-X table reads/writes, byte strobes, per-vector masks and pending bits.',
                    'Express interrupt selection, delayed retry/unmask handling and address/data TLP creation.',
                    'Express AXI-lite and interrupt/TLP handshakes, global enable/mask and reset.']
        else:
            generated=source/'netx_generated';generated.mkdir(exist_ok=True)
            run=execute(['python3',str(source/'rtl/pcie_tlp_fifo_mux_wrap.py'),'-p','4'],generated,30)
            if run.returncode:raise DatasetError('PCIe FIFO wrapper generation failed')
            rtl=['rtl/'+f+'.v' for f in ('pcie_tlp_fifo_mux','pcie_tlp_fc_count','pcie_tlp_fifo_raw')]
            rtl+=['netx_generated/pcie_tlp_fifo_mux_wrap_4.v']
            params={'PORTS':4,'TLP_DATA_WIDTH':256,'TLP_STRB_WIDTH':8,'TLP_HDR_WIDTH':128,'SEQ_NUM_WIDTH':6,
                    'IN_TLP_SEG_COUNT':2,'OUT_TLP_SEG_COUNT':2,'ARB_TYPE_ROUND_ROBIN':1,'ARB_LSB_HIGH_PRIORITY':1,
                    'FIFO_DEPTH':4096,'FIFO_WATERMARK':2048}
            test['simulation_top']='pcie_tlp_fifo_mux_wrap_4'
            checks=['Express multiport packet FIFOs, segment packing, start/end markers and metadata storage.',
                    'Express packet-preserving round-robin arbitration and output segment assembly.',
                    'Express flow-control credits, fill/watermark state, concurrent enqueue/dequeue and reset.']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'verilog','verilog_files':rtl,'files':rtl+tests,'include_dirs':[],
                      'defines':[],'parameters':params},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,
                        'category':'interrupt_delivery' if name=='pcie_msix' else 'packet_switch','abstraction':checks}},test
    if name=='sudoku':
        source=acquire(cache,'sudoku');repo,revision=SOURCES['sudoku']
        rtl=['rtl/'+f+'.v' for f in ('sudoku_search','sudoku','piece','minPiece')]
        # The upstream $finish/$stop calls only diagnose X-valued storage;
        # they have no hardware outputs or state updates.
        generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        original_files=list(rtl)
        for i,f in enumerate(rtl):
            fixed=generated/Path(f).name
            fixed.write_text(re.sub(r'\$(?:finish|stop)\(\);','', (source/f).read_text()))
            rtl[i]=str(fixed.relative_to(source))
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'sudoku_search','frontend':'verilog','verilog_files':rtl,'files':rtl+original_files+['LICENSE'],
                      'include_dirs':[],'defines':[],'parameters':{'LG_DEPTH':6}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,'category':'constraint_search',
                        'abstraction':['Express cell candidate masks and row/column/box constraint propagation.',
                                       'Express minimum-choice selection, branch candidates and complete-board backtracking storage.',
                                       'Express propagation/search sequencing, convergence/failure, done/error and reset.']}}, {'kind':'sudoku'}
    if name=='femtorv_gracilis':
        source=acquire(cache,'femtorv');repo,revision=SOURCES['femtorv']
        rtl=['FemtoRV/RTL/PROCESSOR/femtorv32_gracilis.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'FemtoRV32','original_module':'FemtoRV32 (gracilis)','frontend':'verilog','verilog_files':rtl,
                      'files':rtl,'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'reset','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'femtorv','origin':'real','axis':'control','variant':'gracilis','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,'category':'processor',
                        'abstraction':['Express instruction fetch, compressed instruction expansion, decoding and register-file operations.',
                                       'Express ALU, multiply/divide, branch, memory and CSR/interrupt behavior.',
                                       'Express instruction progression, cached fetch fragments, stalls and reset.']}}, {'kind':'rv32'}
    if name in {'chstone_dfadd','chstone_dfmul','chstone_mips','chstone_motion','chstone_gsm','chstone_blowfish','chstone_chenidct'}:
        from .hls import polyphony_chstone
        family=name.split('_',1)[1];root=acquire(cache,'polyphony')
        source,validation=polyphony_chstone(root,family)
        top={'dfadd':'DFADD','mips':'MIPS','motion':'Motion','gsm':'GSM','dfmul':'DFMUL','blowfish':'Blowfish','chenidct':'ChenIDctBlock'}[family]+'_0'
        if family in {'gsm', 'blowfish'}:
            # Give the HLS local memories the same deterministic boundary
            # convention as the NW fixture: out-of-range reads return zero
            # and writes are ignored. Power-of-two, read-only zero padding
            # prevents memory_map from producing undriven read-mux leaves.
            path = source/(top+'.v')
            rtl = path.read_text()
            declarations = list(re.finditer(r'reg signed \[31:0\] (\w+) \[0:(\d+)-1\];', rtl))
            for declaration in declarations:
                array, length = declaration[1], int(declaration[2])
                size = 1 << (length-1).bit_length()
                if size == length:
                    continue
                access = rf'\b{array}\[([^\[\]\n]+)\]'
                def read(match):
                    return f'(($unsigned({match[1]}) < {length}) ? {array}[{match[1]}] : 32\'sd0)'
                # Protect write statements before replacing read expressions;
                # begin/end preserves the surrounding if/else association.
                writes = []
                def write(match):
                    index, operator, value = match[1], match[2], re.sub(access, read, match[3])
                    writes.append(f'begin if ($unsigned({index}) < {length}) {array}[{index}] {operator} {value}; end ')
                    return f'__HLS_WRITE_{len(writes)-1}__'
                rtl = re.sub(access+r'\s*(<=|=(?!=))\s*([^;]+);', write, rtl)
                rtl = re.sub(access, read, rtl)
                for index, statement in enumerate(writes):
                    rtl = rtl.replace(f'__HLS_WRITE_{index}__', statement)
                padding = f'initial begin for (integer pad_{array}={length}; pad_{array}<{size}; pad_{array}=pad_{array}+1) {array}[pad_{array}]=0; end'
                rtl = rtl.replace(declaration[0], f'reg signed [31:0] {array} [0:{size}-1];\n  {padding}')
            path.write_text(rtl)
            for command in ([str(EDA/'iverilog'), '-g2012', '-s', 'test', '-I', str(source), '-o', 'simulation', 'kernel.v', 'test.v'],
                            [str(EDA/'vvp'), 'simulation']):
                run = execute(command, source, 120)
                with (source/'hls.log').open('a') as log:
                    log.write(run.stdout)
                if run.returncode or (command[0] == str(EDA/'vvp') and ('finish' not in run.stdout or 'ASSERTION FAILED' in run.stdout.upper())):
                    raise DatasetError(f'{family} deterministic-memory functional test failed: '+run.stdout[-2000:])
            validation = {**validation, 'memory_model': 'out-of-range reads zero; writes ignored; read-only zero padding'}
        descriptions={
            'dfmul':['Express binary64 significand multiplication and exponent/sign combination.',
                     'Express normalization, rounding, subnormals and special values.',
                     'Express runtime operand/result handshakes and reset.'],
            'blowfish':['Express key expansion, mutable S-box/P-array updates and the Feistel cipher rounds.',
                        'Express byte selection, feedback mode and running block/chunk state.',
                        'Express runtime stream input, output ordering, completion and reset.'],
            'chenidct':['Express the complete two-dimensional Chen IDCT and signed fixed-point butterflies.',
                        'Express row/column indexing, intermediate storage, scaling and final rounding.',
                        'Express runtime 64-value block collection, computation, output handshakes and reset.'],
            'dfadd':['Express binary64 significand alignment, signed addition/subtraction and cancellation.',
                     'Express normalization, rounding and special floating-point values.',
                     'Express operand/result handshakes, iteration and reset.'],
            'mips':['Express execution of the benchmark instruction program, register file and data memory.',
                    'Express data-dependent comparisons, branches, loads/stores and the sorting workload.',
                    'Express runtime input collection, instruction counting, result emission and reset.'],
            'motion':['Express variable-length motion-code and residual-bit decoding.',
                      'Express motion prediction, field selection, signed wrapping and predictor updates.',
                      'Express runtime bitstream buffering, consumption, result handshakes and reset.'],
            'gsm':['Express sample scaling, autocorrelation and reflection-coefficient recurrence.',
                   'Express fixed-point saturation, normalization, division and log-area quantization.',
                   'Express runtime sample collection, variable iteration, output scheduling and reset.']}
        files=sorted(p.name for p in source.glob('*.v'))+['kernel.py','LICENSE']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':'CHStone/Polyphony','upstream_url':'https://github.com/polyphony-dev/polyphony','revision':SOURCES['polyphony'][1]},
            'source':{'top':top,'original_module':'ChenIDct' if family=='chenidct' else family+'_main','frontend':'verilog','verilog_files':[top+'.v'],
                      'files':files,'include_dirs':['.'],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'chstone_'+family,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,'mapping':'simple',
                        **({'elaboration_timeout_seconds': 900} if family == 'blowfish' else {}),
                        'category':{'dfadd':'floating_point','dfmul':'floating_point','blowfish':'block_cipher','chenidct':'image_transform','mips':'instruction_execution','motion':'video_decoding','gsm':'speech_processing'}[family],
                        'abstraction':descriptions[family]}}, {'kind':'polyphony','validation':validation}
    if name=='svpwm':
        source=acquire(cache,'foc');repo,revision=SOURCES['foc'];rtl=['RTL/foc/svpwm.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'svpwm','frontend':'verilog','verilog_files':rtl,'files':rtl+['SIM/tb_svpwm.v'],
                      'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rstn','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'svpwm','origin':'real','axis':'boundary','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,'category':'motor_control',
                        'abstraction':['Express amplitude scaling, three-phase offsets and the seven-segment modulation lookup.',
                                       'Express the shared multiplier schedule and duty/bound calculations.',
                                       'Express the 2048-clock carrier, PWM enables, phase outputs and reset behavior.']}}, {'kind':'svpwm'}
    if name=='ptp_rtc':
        source=acquire(cache,'ptp1588');repo,revision=SOURCES['ptp1588'];rtl=['rtl/rtc/rtc.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'rtc','frontend':'verilog','verilog_files':rtl,'files':rtl+['sim/rtc/rtc_timer_tb.v'],
                      'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'ptp_rtc','origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'initial_state':'zero_uninitialized','require_functional_test':True,'category':'timekeeping',
                        'abstraction':['Express fixed-point period, delta-sigma fractional carry and nanosecond/second accumulation.',
                                       'Express period loading and marked one-cycle drift adjustment with countdown completion.',
                                       'Express direct time loading, PPS, output precision and reset/hold priorities.']}}, {'kind':'ptp_rtc'}
    if name=='fixed_sqrt':
        source=acquire(cache,'fixedpoint');repo,revision=SOURCES['fixedpoint'];rtl=['RTL/fixedpoint.v']
        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'fxp_sqrt_pipe','frontend':'slang','verilog_files':rtl,'files':rtl,
                      'include_dirs':[],'defines':[],'parameters':{'WII':32,'WIF':0,'WOI':17,'WOF':0,'ROUND':1}},
            'formal':{'clock':'clk','reset':'rstn','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'fixed_sqrt','origin':'real','axis':'boundary','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'fixed_point',
                        'abstraction':['Express magnitude extraction and the successive root-bit/remainder decisions.',
                                       'Express signed output conversion, width limits and overflow.',
                                       'Express all eighteen pipeline stages and asynchronous reset behavior.']}}, {'kind':'fixed_sqrt'}
    if name in {'hardfloat_fma','hardfloat_fma16','hardfloat_divsqrt'}:
        source=acquire(cache,'hardfloat');repo,revision=SOURCES['hardfloat']
        generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        (generated/'fma32.v').write_text('''module fma32(input [31:0] a,b,c,input [1:0] op,input [2:0] roundingMode,
input control,output [31:0] result,output [4:0] exceptionFlags);
wire [32:0] ra,rb,rc,rr;
fNToRecFN #(8,24) ca(a,ra),cb(b,rb),cc(c,rc);
mulAddRecFN #(8,24) fma(control,op,ra,rb,rc,roundingMode,rr,exceptionFlags);
recFNToFN #(8,24) out(rr,result);
endmodule
''')
        divsqrt=name=='hardfloat_divsqrt'
        half=name=='hardfloat_fma16'
        if half:
            text=(generated/'fma32.v').read_text().replace('fma32','fma16').replace('[31:0]','[15:0]').replace('[32:0]','[16:0]').replace('#(8,24)','#(5,11)')
            (generated/'fma16.v').write_text(text)
        top='divsqrt32' if divsqrt else 'fma16' if half else 'fma32'
        if divsqrt:
            (generated/'divsqrt32.v').write_text("""module divsqrt32(input clk,rstn,control,inValid,sqrtOp,
input [31:0] a,b,input [2:0] roundingMode,output inReady,outValid,sqrtOpOut,
output [31:0] result,output [4:0] exceptionFlags);
wire [32:0] ra,rb,rr;
fNToRecFN #(8,24) ca(a,ra),cb(b,rb);
divSqrtRecFN_small #(8,24,0) core(rstn,clk,control,inReady,inValid,sqrtOp,ra,rb,roundingMode,outValid,sqrtOpOut,rr,exceptionFlags);
recFNToFN #(8,24) out(rr,result);
endmodule
""")
        rtl=['source/'+p+'.v' for p in ['HardFloat_primitives','HardFloat_rawFN','isSigNaNRecFN','fNToRecFN','recFNToFN',('divSqrtRecFN_small' if divsqrt else 'mulAddRecFN')]]
        rtl+=['source/RISCV/HardFloat_specialize.v','netx_generated/'+top+'.v'];includes=['source','source/RISCV']
        if divsqrt:
            fixed=generated/'divSqrtRecFN_small.v'
            fixed.write_text((source/'source/divSqrtRecFN_small.v').read_text().replace('    wire sqrtOpOut;',''))
            rtl=[str(fixed.relative_to(source)) if f=='source/divSqrtRecFN_small.v' else f for f in rtl]

        return source,{'schema_version':1,'id':name+'_core','mode':'sequential-recovery' if divsqrt else 'combinational-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':top,'original_module':'divSqrtRecFN_small' if divsqrt else 'mulAddRecFN','frontend':'verilog','verilog_files':rtl,
                      'files':rtl+included_headers(source,rtl,includes),'include_dirs':includes,'defines':[],'parameters':{}},
            'formal':{**({'clock':'clk','reset':'rstn','reset_active':0} if divsqrt else {}),'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'hardfloat','origin':'real','axis':'boundary','variant':top,'pair_kind':'independent_design',
                        'seed':97173,**({'mapping':'simple'} if half else {}),'require_functional_test':True,**({'initial_state':'zero_uninitialized'} if divsqrt else {}),'category':'floating_point',
                        'abstraction':(['Express shared division/square-root recurrence, remainder tests and data-dependent special-case completion.',
                                        'Express normalization, subnormal results, rounding, NaNs and all exception flags.',
                                        'Express operation capture, iteration, ready/valid timing and reset.'] if divsqrt else ['Express the full fused product/add alignment and cancellation with a single final rounding.',
                                       'Express normalization, subnormal results, all rounding modes and exact widths.',
                                       'Express NaN/infinity/zero handling, operation signs and all exception flags.'])}}, {'kind':'hardfloat'}
    if name in {'axis_eth_fcs_insert_64','slowsymf','cheapspectral','subfildown','shalfband','lzma','png','qoi','mpeg2','modexp'}:
        return interface_recipe(cache,name)
    if name in {'bextdep','bitmanip_full'}:
        full=name=='bitmanip_full';key='bitmanip_full' if full else 'bitmanip'
        source=acquire(cache,key);repo,revision=SOURCES[key]
        top='rvb_full' if full else 'rvb_bextdep'
        modules=[top]+(['rvb_bextdep','rvb_bitcnt','rvb_bmatxor','rvb_clmul','rvb_crc','rvb_shifter','rvb_simple'] if full else [])
        rtl=[f'verilog/{module}/{module}.v' for module in modules]
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':top,'frontend':'verilog','verilog_files':rtl,
                      'files':rtl+[f'verilog/{top}/testbench.v',f'verilog/{top}/testdata.cc'],
                      'include_dirs':[],'defines':[],'parameters':{'XLEN':64,**({} if full else {'GREV':1,'SHFL':1,'FFS':2})}},
            'formal':{'clock':'clock','reset':'reset','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'riscv_bitmanip','origin':'real','axis':'boundary','variant':name,'pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'bit_permutation','initial_state':'zero_uninitialized',
                        'abstraction':(['Express instruction decoding and shared operand/result selection across the complete bit-operation unit.',
                                        'Express extraction/deposition, permutations, counts, carryless products, binary matrices, CRC and shift/logic operations.',
                                        'Express 32/64-bit width semantics, coordinated pipelines, ready/valid stalls and reset behavior.'] if full else
                                       ['Express mask-directed bit extraction/deposition and prefix population counts.',
                                       'Express shared shuffle/unshuffle, generalized reversal and OR-combine permutations, including 32-bit sign extension.',
                                       'Express the two-stage pipeline, ready/valid backpressure and reset behavior.'])}}, {'kind':'bextdep'}
    if name=='cpu8051':
        source=acquire(cache,name);repo,revision=SOURCES[name]
        generated=source/'netx_generated/rtl';generated.mkdir(parents=True,exist_ok=True)
        shutil.copytree(source/'rtl/verilog',generated,dirs_exist_ok=True)
        defines=generated/'oc8051_defines.v'
        defines.write_text(defines.read_text().replace('`define OC8051_RAM_GENERIC','// Use the upstream behavioral RAM implementation.'))
        excluded={'oc8051_defines.v','oc8051_timescale.v','oc8051_alu_test.v','oc8051_rom.v',
                  'oc8051_icache.v','oc8051_wb_iinterface.v','oc8051_cache_ram.v','oc8051_ram_64x32_dual_bist.v'}
        rtl=sorted(str(p.relative_to(source)) for p in generated.glob('*.v') if p.name not in excluded)
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'oc8051_top','frontend':'verilog','verilog_files':rtl,
                      'files':rtl+included_headers(source,rtl,['netx_generated/rtl']),
                      'include_dirs':['netx_generated/rtl'],'defines':['SYNTHESIS'],'parameters':{}},
            'formal':{'clock':'wb_clk_i','reset':'wb_rst_i','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'microcontroller',
                        'initial_state':'zero_uninitialized',
                        'abstraction':['Express 8051 instruction decoding, accumulator/ALU/flags, register banks and stack operations.',
                                       'Express variable-length instruction progression, memory transactions and multiply/divide state.',
                                       'Express interrupts, timers, serial I/O, bus stalls and reset priorities.']}}, {'kind':'cpu8051'}
    if name=='e203_alu':
        source=acquire(cache,'realbench');repo,revision=SOURCES['realbench'];directory='system/e203_cpu_top'
        names=['e203_exu_alu','e203_exu_alu_bjp','e203_exu_alu_csrctrl','e203_exu_alu_dpath',
               'e203_exu_alu_lsuagu','e203_exu_alu_muldiv','e203_exu_alu_rglr','e203_exu_nice','sirv_gnrl_dffs','sirv_gnrl_bufs']
        rtl=[directory+'/'+n+'.v' for n in names]
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'ref_e203_exu_alu','original_module':'e203_exu_alu','frontend':'verilog','verilog_files':rtl,
                      'files':rtl+included_headers(source,rtl,[directory]),'include_dirs':[directory],'defines':['SYNTHESIS'],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst_n','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'boundary','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'shared_execution',
                        'initial_state':'zero_uninitialized',
                        'abstraction':['Express the shared arithmetic/logic datapath and operand/result selection for ALU, branch, address and multiply/divide operations.',
                                       'Express multiply/divide iteration and shared intermediate-register updates.',
                                       'Express commit/writeback, CSR and memory handshakes, exceptions, cancellation and reset priorities.']}}, {'kind':'e203_alu'}
    if name=='cv32_alu':
        source=acquire(cache,'cv32e40p');repo,revision=SOURCES['cv32e40p']
        rtl=['rtl/include/cv32e40p_pkg.sv']+['rtl/'+n+'.sv' for n in ('cv32e40p_alu','cv32e40p_alu_div','cv32e40p_ff_one','cv32e40p_popcnt')]
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'cv32e40p_alu','frontend':'slang','verilog_files':rtl,
                      'files':rtl,'include_dirs':['rtl/include'],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst_n','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'boundary','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'simd_execution',
                        'abstraction':['Express shared scalar/SIMD arithmetic, lane widths, shifts, bit operations and comparisons.',
                                       'Express shuffle/pack/complex arithmetic and exact result selection.',
                                       'Express signed/unsigned quotient/remainder iteration, completion, hold and reset.']}}, {'kind':'cv32_alu'}
    if name=='bitonic':
        source=acquire(cache,name);repo,revision=SOURCES[name]
        generated=source/'netx_generated';generated.mkdir(exist_ok=True)
        script=(source/'gen_pipelined_bitonic.py').read_text().replace('len(x) / 2','len(x) // 2')
        script=script.replace('print "Stages:" + str( pipeline_reg_positions )','print("Stages:" + str(pipeline_reg_positions))')
        script=script.replace('sortIn = range(0,SORT_SIZE)','sortIn = list(range(0,SORT_SIZE))')
        (generated/'gen_pipelined_bitonic.py').write_text(script)
        (generated/'params.py').write_text('SORT_SIZE=32\nDATA_WIDTH=64\nPIPELINE_STAGES=1\n')
        run=execute(['env','PYTHONHASHSEED=97173','python3','gen_pipelined_bitonic.py'],generated,30)
        if run.returncode:raise DatasetError('bitonic generator failed: '+run.stdout[-500:])
        rtl=(generated/'bitonic.v').read_text().replace('input clk,','input clk,rst,').replace('(clk,','(clk,rst,')
        rtl=re.sub(r'always @\(posedge clk\) begin\s*end','',rtl)
        (generated/'bitonic.v').write_text('`include "sys_defs.vh"\n'+rtl)
        comparators=(source/'rtl/comp_swap.v').read_text().replace('input clk,','input clk,rst,')
        comparators=comparators.replace('a_o <= a_next;','a_o <= rst ? 0 : a_next;').replace('b_o <= b_next;','b_o <= rst ? 0 : b_next;')
        (generated/'comp_swap.v').write_text('`include "sys_defs.vh"\n'+comparators)
        files=['netx_generated/'+n for n in ('bitonic.v','comp_swap.v','sys_defs.vh')]
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'bitonic_sorter','frontend':'slang','verilog_files':files[:2],
                      'files':files+['gen_pipelined_bitonic.py','rtl/comp_swap.v'],
                      'include_dirs':['netx_generated'],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'boundary','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'sorting',
                        'abstraction':['Express unsigned 64-bit comparisons and conditional exchange of 32 words.',
                                       'Express the bitonic merge/sort stages with the exact fifteen-cycle pipeline.',
                                       'Express synchronous reset and overlapping independent input vectors.']}}, {'kind':'bitonic'}
    if name=='chstone_adpcm':
        from .hls import bambu_adpcm
        upstream=acquire(cache,'chstone');source,validation=bambu_adpcm(upstream)
        repo,revision=SOURCES['chstone']
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'adpcm_closed','original_module':'encode','frontend':'verilog',
                      'verilog_files':['adpcm_runtime.v','adpcm_closed.sv'],
                      'files':['adpcm_runtime.v','adpcm_closed.sv','adpcm.c']+[p.name for p in source.glob('*.mem')],
                      'include_dirs':[],'defines':['SYNTHESIS'],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'boundary','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'audio_coding','initial_state':'zero_uninitialized',
                        'hls_validation':validation,'mapping':'simple',
                        'memory_model':'RAM padding starts at zero; original ROM/RAM initializer values are retained; out-of-range reads return zero and writes are ignored.',
                        'abstraction':['Express signed QMF filtering and high/low subband separation.',
                                       'Express adaptive prediction, quantization, scale updates and retained delay lines.',
                                       'Express runtime initialization, input capture, iteration and ready/done behavior.']}}, {'kind':'hls','validation':validation}
    if name=='double_divider':
        source=acquire(cache,'dawson_fpu');repo,revision=SOURCES['dawson_fpu']
        rtl=['double_divider/double_divider.v']
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':name,'frontend':'verilog','verilog_files':rtl,
                      'files':rtl+['COPYING.txt','double_divider/c_test/test.cpp'],
                      'include_dirs':[],'defines':[],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'boundary','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'floating_point','initial_state':'zero_uninitialized',
                        'abstraction':['Express floating-point sign/exponent/significand decoding and exceptional values.',
                                       'Express iterative division, normalization and rounding with explicit widths.',
                                       'Express operand and result handshakes, iteration completion and reset behavior.']}}, {'kind':'double_divider'}
    if name=='machsuite_bfs':
        from .hls import bambu_bfs
        upstream=acquire(cache,'machsuite');source,validation=bambu_bfs(upstream)
        shutil.copyfile(upstream/'LICENSE',source/'LICENSE')
        repo,revision=SOURCES['machsuite']
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'bfs_closed','original_module':'bfs','frontend':'verilog',
                      'verilog_files':['bfs_runtime.v','bfs_closed.sv'],
                      'files':['bfs_runtime.v','bfs_closed.sv','bfs_runtime.c','bfs.c','bfs.h','LICENSE'],
                      'include_dirs':[],'defines':['SYNTHESIS'],'parameters':{}},
            'formal':{'clock':'clk','reset':'rst','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'graph_algorithm',
                        'initial_state':'zero_uninitialized','mapping':'simple','hls_validation':validation,
                        'memory_model':'RAM starts at zero; out-of-range reads return zero and writes are ignored; simultaneous writes give port 1 priority.',
                        'abstraction':['Express CSR graph decoding, frontier traversal, node levels and level counts.',
                                       'Express data-dependent traversal and termination and memory updates.',
                                       'Express start-time input capture, busy/done, held result and reset behavior.']}}, {'kind':'hls','validation':validation}
    if name in {'serv','ultra_riscv','vexriscv_full','vexriscv_small'}:
        key={'serv':'serv','ultra_riscv':'biriscv','vexriscv_full':'vtr','vexriscv_small':'vtr'}[name]
        source=acquire(cache,key);repo,revision=SOURCES[key]
        directory='rtl' if name=='serv' else 'core/riscv'
        if name.startswith('vexriscv_'):directory='vtr_flow/benchmarks/vexriscv'
        rtl=sorted(str(p.relative_to(source)) for p in (source/directory).glob('*.v'))
        top='serv_rf_top' if name=='serv' else 'riscv_core'
        if name.startswith('vexriscv_'):
            top='VexRiscvFullNoMmuNoCache' if name=='vexriscv_full' else 'VexRiscvSmallAndProductive';rtl=[directory+'/'+top+'.v']
        originals=[]
        if name=='serv':
            original='rtl/serv_rf_ram.v';originals=[original]
            generated=source/'netx_generated/serv_rf_ram.v';generated.parent.mkdir(exist_ok=True)
            text=(source/original).read_text()
            text=text.replace('memory [0:depth-1];','memory [0:2**$clog2(depth)-1];\n   initial for(integer k=0;k<2**$clog2(depth);k=k+1) memory[k]=0;')
            text=text.replace('if (i_wen)', 'if (i_wen && i_waddr<depth)')
            text=text.replace("i_ren ? memory[i_raddr] : {width{1'bx}}", "(i_ren && i_raddr<depth) ? memory[i_raddr] : {width{1'b0}}")
            generated.write_text(text)
            rtl=[str(generated.relative_to(source)) if p==original else p for p in rtl]
        return source,{
            'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':top,'frontend':'verilog','verilog_files':rtl,'files':rtl+originals+included_headers(source,rtl,[directory]),
                      'include_dirs':[directory],'defines':['SYNTHESIS'],'parameters':{}},
            'formal':{'clock':'clk_i' if name=='ultra_riscv' else 'clk',
                      'reset':{'serv':'i_rst','ultra_riscv':'rst_i','vexriscv_full':'reset','vexriscv_small':'reset'}[name],
                      'reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'state','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'processor','initial_state':'zero_uninitialized',
                        **({'memory_model':'Register storage starts at zero; disabled or out-of-range reads return zero, out-of-range writes are ignored.'} if name=='serv' else {}),
                        'abstraction':['Express RV32 decode, arithmetic, register and branch operations.',
                                       'Express fetch, loads/stores, stalls and execution state.',
                                       'Express reset, interrupt/trap control and exact cycle-level outputs.']}}, {'kind':'rv32','name':name}
    if name in {'spi_master','i2c','udp_complete','pcie_axi_master','pcie_axi_master_w256','dma_if_axi','reed_solomon','cordic','can','fft','uart16550','sdram_axi','usb_sie','axi_crossbar','sdspi','gzip','jpegls'}:
        return interface_recipe(cache, name)
    source = acquire(cache, key)
    if key == 'jpeg_decoder':
        repo,revision=SOURCES[key]
        rtl=sorted(str(p.relative_to(source)) for p in (source/'src_v').glob('*.v'))
        return source, {
            'schema_version':1,'id':'jpeg_decoder_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'jpeg_core','frontend':'verilog','verilog_files':rtl,
                      'files':rtl+['LICENSE'],'include_dirs':[],'defines':['SYNTHESIS'],
                      'parameters':{'SUPPORT_WRITABLE_DHT':0}},
            'formal':{'clock':'clk_i','reset':'rst_i','reset_active':1,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'jpeg_decoder','origin':'real','axis':'boundary','variant':'core',
                        'pair_kind':'independent_design','seed':97173,'require_functional_test':True,
                        'category':'image_processing','initial_state':'zero_uninitialized',
                        'abstraction':['Express JPEG marker parsing, Huffman decoding and MCU/block progression.',
                                       'Express dequantization, inverse DCT, pixel conversion and buffer addressing.',
                                       'Express input/output stalls, counters, reset and exact cycle behavior.']}}, {'kind':'jpeg'}
    if key == 'picorv32':
        repo, revision = SOURCES[key]
        parameters = {'REGS_INIT_ZERO':1}
        if name == 'picorv32_trace_muldiv':
            parameters.update(ENABLE_TRACE=1, ENABLE_MUL=1, ENABLE_DIV=1)
        return source, {
            'schema_version':1, 'id':name+'_core', 'mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':'picorv32','frontend':'verilog','verilog_files':['picorv32.v'],
                      'files':['picorv32.v','COPYING'],'include_dirs':[],'defines':['SYNTHESIS'],
                      'parameters':parameters},
            'formal':{'clock':'clk','reset':'resetn','reset_active':0,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':'picorv32','origin':'real','axis':'control','variant':'core',
                        'pair_kind':'independent_design','seed':97173,'require_functional_test':True,
                        'category':'processor','initial_state':'zero_uninitialized',
                        'abstraction':['Express instruction decoding and the RV32 arithmetic, branch and register operations.',
                                       'Express instruction fetch, loads/stores, memory stalls and transaction state.',
                                       'Express trap, counters, reset and all cycle-level outputs without copied gate cones.']}}, None
    top = 'aes_core' if name == 'secworks_aes' else name + '_core'
    rtl = sorted(str(p.relative_to(source)) for p in (source/'src/rtl').glob('*.v'))
    test = f'src/tb/tb_{top}.v'
    headers = included_headers(source, rtl, ['src/rtl'])
    repo, revision = SOURCES[name]
    recipe = {
        'schema_version': 1, 'id': name + '_core', 'mode': 'sequential-recovery',
        'project': {'name': repo, 'upstream_url': 'https://github.com/' + repo, 'revision': revision},
        'source': {'top': top, 'frontend': 'verilog', 'verilog_files': rtl,
                   'files': rtl + headers + [test, 'LICENSE'], 'include_dirs': ['src/rtl'], 'defines': ['SYNTHESIS'], 'parameters': {}},
        'formal': {'clock': 'clk', 'reset': 'reset_n', 'reset_active': 0,
                   'expected': 'equivalent', 'proof_timeout_seconds': 1800},
        'recovery': {'family': name, 'origin': 'real', 'axis': 'boundary', 'variant': 'core',
                     'pair_kind': 'independent_design', 'seed': 97173, 'require_functional_test': True,
                     'category': 'cryptography',
                     'abstraction': [
                         f'Express the {top} word or byte transformations and state update operations.',
                         'Express round progression, message/key scheduling and operation selection.',
                         'Express ready/valid, initialization, reset and exact cycle behavior without gate transcription.']}}
    return source, recipe, test


def interface_recipe(cache, name):
    key = 'ethernet' if name=='udp_complete' else 'pcie' if name in {'pcie_axi_master','pcie_axi_master_w256','dma_if_axi'} else name
    if name=='axis_eth_fcs_insert_64':key='ethernet'
    if name in {'slowsymf','cheapspectral','subfildown','shalfband'}:key='dspfilters'
    if name=='usb_sie':key='usbhostslave'
    if name=='axi_crossbar':key='axi'
    source = acquire(cache, key)
    repo, revision = SOURCES[key]
    parameters = {}
    if key=='modexp':
        top='modexp';rtl=['src/rtl/'+p+'.v' for p in ['modexp','modexp_core','montprod','residue','adder32','shl32','shr32',
               'blockmem1r1w','blockmem2r1w','blockmem2r1wptr','blockmem2rptr1w']]
        includes=[];tests=['src/tb/tb_modexp.v']
        test={'kind':'verilog','top':'tb_modexp','files':tests,'success':'test cases completed successfully','failure':'ERROR|NOT successful'}
        clock,reset,active='clk','reset_n',0
    elif key=='mpeg2':
        top='mpeg2encoder';rtl=['RTL/mpeg2encoder.v'];includes=[];tests=['SIM/tb_mpeg2encoder.v']
        test={'kind':'mpeg2','top':top,'files':tests};parameters={'XL':2,'YL':2,'VECTOR_LEVEL':1,'Q_LEVEL':2}
        clock,reset,active='clk','rstn',0
    elif key=='qoi':
        top='qoi_compressor';rtl=['RTL/qoi_compressor.v'];includes=[]
        tests=['SIM_compressor/tb_qoi_compressor.v','SIM_compressor/tb_save_result_to_file.v']
        test={'kind':'qoi','top':top,'files':tests}
        clock,reset,active='clk','rstn',0
    elif key in {'lzma','png'}:
        top='lzma_compressor_top' if key=='lzma' else 'hard_png'
        rtl=sorted(str(p.relative_to(source)) for p in (source/'RTL').glob('*.v'));includes=[]
        tests=sorted(str(p.relative_to(source)) for p in (source/'SIM').glob('tb_*.v'))
        test={'kind':key,'top':top,'files':tests}
        clock,reset,active='clk','rstn',0
        if key=='png':
            generated=source/'netx_generated/huffman_builder.v';generated.parent.mkdir(exist_ok=True)
            text=(source/'RTL/huffman_builder.v').read_text()
            text=text.replace('blcount  [0 : BITLENGTH-1]', 'blcount  [0 : (1<<CODEBITS)-1]')
            text=text.replace('nextcode [0 : BITLENGTH]', 'nextcode [0 : (1<<CODEBITS)-1]')
            text=text.replace('mem_huffman_bitlens [0 : NUMCODES-1]', 'mem_huffman_bitlens [0 : (1<<clogb2(NUMCODES-1))-1]')
            text=text.replace('mem_tree2d [0 : 2*NUMCODES-1]', 'mem_tree2d [0 : (1<<clogb2(2*NUMCODES-1))-1]')
            text=text.replace('if(wren)\n', 'if(wren && wraddr<NUMCODES)\n')
            text=text.replace('mem_huffman_bitlens[mem_rdaddr]', "(mem_rdaddr<NUMCODES ? mem_huffman_bitlens[mem_rdaddr] : '0)")
            text=text.replace('if( ~clear_tree2d | (valid & rdfilled) )', 'if( (~clear_tree2d | (valid & rdfilled)) && (~clear_tree2d ? clearidx : tpos)<2*NUMCODES )')
            text=text.replace('mem_tree2d[ (alldone ? rdaddr : ntpos ) ]', "((alldone ? rdaddr : ntpos)<2*NUMCODES ? mem_tree2d[ (alldone ? rdaddr : ntpos ) ] : '0)")
            text=text.replace('endmodule', '''initial begin
for(integer z=0;z<(1<<CODEBITS);z=z+1) begin blcount[z]=0;nextcode[z]=0;end
for(integer z=0;z<(1<<clogb2(NUMCODES-1));z=z+1) mem_huffman_bitlens[z]=0;
for(integer z=0;z<(1<<clogb2(2*NUMCODES-1));z=z+1) mem_tree2d[z]=0;
end
endmodule''')
            generated.write_text(text);rtl=[str(generated.relative_to(source)) if p=='RTL/huffman_builder.v' else p for p in rtl]
    elif key=='dspfilters':
        top=name;rtl=[f'rtl/{top}.v'];includes=[]
        tests=[f'bench/cpp/{top}_tb.cpp','bench/cpp/filtertb.h','bench/cpp/filtertb.cpp']
        test={'kind':'dspfilter','top':top,'files':tests}
        clock,reset,active='i_clk','i_reset',1
    elif key=='jpegls':
        top='jls_encoder';includes=[]
        generated=source/'netx_generated/jls_encoder.v';generated.parent.mkdir(exist_ok=True)
        text=(source/'RTL/jls_encoder.v').read_text()
        initial=[]
        for memory,lo,hi,width in [('Nram',0,365,6),('Aram',0,365,13),('Bram',0,365,7),('Cram',1,364,8)]:
            text=text.replace(f'{memory} [{lo}:{hi}]',f'{memory} [0:511]')
            initial.append(f'{memory}[init_word]=0;')
            # Keep every source write, with a defined model for invalid addresses.
            text=re.sub(r'('+memory+r')\[([^\]\n]+)\](\s*<=\s*[^;]+;)',
                        lambda m:f'if (({m[2]})>={lo} && ({m[2]})<={hi}) '+m[0],text)
        text=text.replace('reg [ 7:0] a_x;', 'initial begin for(integer init_word=0;init_word<512;init_word=init_word+1) begin '+''.join(initial)+' end end\nreg [ 7:0] a_x;')
        for memory,index,lo,hi,zero in [('Nram','q',0,365,"6'd0"),('Aram','e_q',0,365,"13'd0"),
                                      ('Bram','q',0,365,"7'sd0"),('Cram','q',1,364,"8'sd0")]:
            text=text.replace(f'{memory}[{index}]',f'(({index}>={lo} && {index}<={hi}) ? {memory}[{index}] : {zero})')
        generated.write_text(text);rtl=[str(generated.relative_to(source))]
        tests=['SIM/tb_jls_encoder.v'];test={'kind':'jpegls','top':top,'files':tests}
        parameters={'NEAR':0};clock,reset,active='clk','rstn',0
    elif key=='gzip':
        top='gzip_compressor_top';rtl=sorted(str(p.relative_to(source)) for p in (source/'RTL').glob('*.v'))
        includes=[];tests=sorted(str(p.relative_to(source)) for p in (source/'SIM').glob('tb_*.v'))
        test={'kind':'gzip','top':top,'files':tests}
        clock,reset,active='clk','rstn',0
    elif key=='sdspi':
        top='sdspi';rtl=sorted(str(p.relative_to(source)) for p in (source/'rtl/spi').glob('*.v'))
        includes=[];tests=['bench/cpp/tb_sdspi.cpp','bench/cpp/sdspisim.cpp']
        test={'kind':'sdspi','top':top,'files':tests}
        clock,reset,active='i_clk','i_sd_reset',1
    elif key=='axi':
        top='axi_crossbar';includes=[]
        tests=['tb/test_axi_crossbar_4x4.py','tb/test_axi_crossbar_4x4.v']
        rtl=['rtl/'+p+'.v' for p in ('axi_crossbar','axi_crossbar_addr','axi_crossbar_rd','axi_crossbar_wr',
                                    'axi_register_rd','axi_register_wr','arbiter','priority_encoder')]
        # Default automatic address assignment matches the upstream test's
        # explicit four 24-bit regions. Its R response buffers use type 1.
        parameters={'S_R_REG_TYPE':85}
        test={'kind':'myhdl','top':'axi_crossbar_4x4','files':tests}
        clock,reset,active='clk','rst',1
    elif key=='usbhostslave':
        top='usbSerialInterfaceEngine';rtl=sorted(str(p.relative_to(source)) for p in (source/'RTL').rglob('*.v'))
        includes=['RTL/include','bench'];tests=['bench/testCase0.v','bench/sepHostSlaveTestHarness.v','model/wb_master_model.v']
        test={'kind':'verilog','top':'testCase0','tops':['testCase0','testHarness'],'files':tests,
              'success':'Finished all tests','failure':r'ERROR|FAILED|Mismatch'}
        clock,reset,active='clk','rst',1
    elif key=='sdram_axi':
        top='sdram_axi';rtl=sorted(str(p.relative_to(source)) for p in (source/'src_v').glob('*.v'))
        includes=['src_v'];tests=sorted(str(p.relative_to(source)) for p in (source/'tb').glob('*.cpp'))
        test={'kind':'systemc','top':top,'files':tests}
        clock,reset,active='clk_i','rst_i',1
    elif key=='reed_solomon':
        top='RsDecodeTop';rtl=sorted(str(p.relative_to(source)) for p in (source/'example/rtl').glob('*.v'))
        memory=source/'example/rtl/RsDecodeDpRam.v'
        defined=source/'netx_generated/RsDecodeDpRam.v';defined.parent.mkdir(exist_ok=True)
        text=memory.read_text(errors='replace')
        text=text.replace('mem[0:351];','mem[0:511];\n   initial for(integer i=0;i<512;i=i+1) mem[i]=0;')
        text=text.replace('if (wren)','if (wren && wraddress<352)')
        text=text.replace('q <= mem[rRdAddr];',"q <= rRdAddr<352 ? mem[rRdAddr] : 9'd0;")
        defined.write_text(text)
        rtl=[str(defined.relative_to(source)) if p=='example/rtl/RsDecodeDpRam.v' else p for p in rtl]
        includes=[];tests=['example/sim/simReedSolomon.v']
        test={'kind':'verilog','top':'simReedSolomon','files':tests,
              'assets':sorted(str(p.relative_to(source)) for p in (source/'example/sim').glob('*.hex')),
              'result_file':'result.out','success':'RS TEST COMPLETED','failure':'NG!!!!'}
        clock,reset,active='CLK','RESET',0
    elif key=='cordic':
        top='seqpolar';rtl=['rtl/seqpolar.v'];includes=[];tests=['bench/cpp/topolar_tb.cpp','bench/cpp/testb.h','rtl/seqpolar.h']
        test={'kind':'verilator','top':top,'files':tests}
        clock,reset,active='i_clk','i_reset',1
    elif key=='fft':
        generated=source/'netx_generated/fft128'
        if not (generated/'rtl/fftmain.v').is_file():
            generated.mkdir(parents=True,exist_ok=True)
            shutil.copytree(source/'rtl',generated/'rtl',dirs_exist_ok=True)
            shutil.copytree(source/'bench/cpp',generated/'bench/cpp',dirs_exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='netx-fft-generator-') as directory:
                work=Path(directory)
                cpp=['bitreverse.cpp','bldstage.cpp','butterfly.cpp','fftgen.cpp','fftlib.cpp','legal.cpp','rounding.cpp','softmpy.cpp']
                run=execute(['g++','-O2',*[str(source/'sw'/p) for p in cpp],'-o','fftgen'],work,120)
                if run.returncode:raise DatasetError('FFT generator compilation failed: '+run.stdout[-300:])
                run=execute([str(work/'fftgen'),'-d',str(generated/'rtl'),'-f','128','-1','-k','1','-p','0','-n','12',
                             '-a',str(generated/'bench/cpp/fftsize.h')],work,120)
                if run.returncode:raise DatasetError('FFT generation failed: '+run.stdout[-300:])
        top='fftmain';rtl=sorted(str(p.relative_to(source)) for p in (generated/'rtl').glob('*.v'))
        includes=[str((generated/'rtl').relative_to(source))];tests=[str((generated/'bench/cpp/fft_tb.cpp').relative_to(source))]
        test={'kind':'verilator','top':top,'files':tests,'generated':str(generated.relative_to(source))}
        clock,reset,active='i_clk','i_reset',1
    elif key in {'spi_master','i2c','can','uart16550'}:
        top, test_top = ('spi_top','tb_spi_top') if key=='spi_master' else ('i2c_master_top','tst_bench_top')
        if key=='can':top,test_top='can_top','can_testbench'
        if key=='uart16550':top,test_top='uart_top','uart_test'
        rtl = sorted(str(p.relative_to(source)) for p in (source/'rtl/verilog').glob('*.v')
                     if p.name not in {'timescale.v','spi_defines.v','i2c_master_defines.v'})
        includes = ['rtl/verilog','bench/verilog']
        tests = sorted(str(p.relative_to(source)) for p in (source/'bench/verilog').glob('*.v'))
        test = {'kind':'verilog','top':test_top,'files':tests}
        clock,reset,active = 'wb_clk_i',('wb_rst_i' if key=='spi_master' else 'arst_i'),1
        if key=='can':
            clock,reset='clk_i','rst_i';test.update(success='CAN Testbench finished',failure=r'\*E|ERROR multiple')
        if key=='uart16550':
            clock,reset='wb_clk_i','wb_rst_i'
            tests=['bench/verilog/uart_test.v','bench/verilog/wb_mast.v']
            test.update(files=tests,success='',expected_rx=[0x81,0x42,0xc3,0x24,0xa5,0x66,0xe7,0x18])
    elif key=='ethernet':
        top=name
        text=(source/f'tb/test_{top}.py').read_text()
        rtl=[p.replace('%s',top) for p in re.findall(r'srcs.append\("\.\./([^"\n]+)"',text)]
        parameters={k:int(v) for k,v in re.findall(r'parameter\s+(\w+)\s*=\s*(\d+)\s*;',
                                                   (source/f'tb/test_{top}.v').read_text())}
        includes=[]
        tests=[f'tb/test_{top}.py',f'tb/test_{top}.v']
        test={'kind':'myhdl','top':top,'files':tests}
        clock,reset,active='clk','rst',1
    else:
        top='pcie_axi_master' if name=='pcie_axi_master_w256' else name
        rtl=[f'rtl/{top}{suffix}.v' for suffix in ('','_rd','_wr')]
        if top=='pcie_axi_master':
            rtl += ['rtl/pcie_tlp_demux.v','rtl/pcie_tlp_fifo.v','rtl/pcie_tlp_fifo_raw.v','rtl/pulse_merge.v']
            width=256 if name=='pcie_axi_master_w256' else 64
            parameters=dict(TLP_DATA_WIDTH=width,TLP_STRB_WIDTH=width//32,TLP_HDR_WIDTH=128,TLP_SEG_COUNT=1,
                            AXI_DATA_WIDTH=width,AXI_ADDR_WIDTH=64,AXI_STRB_WIDTH=width//8,AXI_ID_WIDTH=8,
                            AXI_MAX_BURST_LEN=256,TLP_FORCE_64_BIT_ADDR=0)
        else:
            parameters=dict(AXI_DATA_WIDTH=64,AXI_ADDR_WIDTH=16,AXI_STRB_WIDTH=8,AXI_ID_WIDTH=4,
                            RAM_SEL_WIDTH=2,RAM_ADDR_WIDTH=16,RAM_SEG_COUNT=2,RAM_SEG_DATA_WIDTH=64,
                            RAM_SEG_BE_WIDTH=8,RAM_SEG_ADDR_WIDTH=12,IMM_ENABLE=1,IMM_WIDTH=64,
                            LEN_WIDTH=16,TAG_WIDTH=8,READ_OP_TABLE_SIZE=16,WRITE_OP_TABLE_SIZE=16,
                            READ_USE_AXI_ID=0,WRITE_USE_AXI_ID=1)
        includes=[];tests=[f'tb/{top}/test_{top}.py']
        test={'kind':'cocotb','top':top,'files':tests}
        clock,reset,active='clk','rst',1
    headers=included_headers(source,rtl+tests if key in {'spi_master','i2c','can','uart16550'} else rtl,includes)
    recipe={'schema_version':1,'id':name+'_core','mode':'sequential-recovery',
            'project':{'name':repo,'upstream_url':'https://github.com/'+repo,'revision':revision},
            'source':{'top':top,'frontend':'verilog','verilog_files':rtl,'files':sorted(set(rtl+headers+tests)),
                      'include_dirs':includes,'defines':['SYNTHESIS'],'parameters':parameters},
            'formal':{'clock':clock,'reset':reset,'reset_active':active,'expected':'equivalent','proof_timeout_seconds':1800},
            'recovery':{'family':name,'origin':'real','axis':'control','variant':'core','pair_kind':'independent_design',
                        'seed':97173,'require_functional_test':True,'category':'communication',
                        'initial_state':'zero_uninitialized',
                        'abstraction':[f'Express the {top} protocol fields, payload packing and data selection.',
                                       'Express transaction, counter, address and buffer updates as behavioral operations.',
                                       'Express arbitration, stalls, error/interrupt handling and reset priorities without gate transcription.']}}
    if key=='modexp':
        recipe['recovery'].update(category='public_key_crypto',axis='state',abstraction=[
            'Express multiword modular exponentiation, Montgomery products and residue calculation.',
            'Express limb addressing, exponent-bit selection, accumulation and carry propagation.',
            'Express operand-loading pointers, variable lengths, ready/status and reset priorities.'])
    elif key=='mpeg2':
        recipe['source']['frontend']='slang'
        recipe['formal']['input_constraints']=[{'port':'i_xsize16','values':[4]},{'port':'i_ysize16','values':[4]}]
        recipe['recovery'].update(category='video_coding',axis='boundary',mapping='simple',abstraction=[
            'Express chroma subsampling, motion search/prediction, residuals, DCT and quantization.',
            'Express zig-zag/run-length coding, variable-length bit packing and MPEG2 headers.',
            'Express I/P frame selection, reference-memory updates, stream termination and reset.'])
    elif key=='qoi':
        recipe['recovery'].update(category='image_coding',axis='boundary',abstraction=[
            'Express pixel hash/index lookup, repeats, small differences, luma differences and RGB literals.',
            'Express header/trailer packing, image dimensions and last-pixel handling.',
            'Express both stream handshakes, coordinated pipeline holds, hash initialization and reset.'])
    elif key in {'lzma','png'}:
        recipe['source']['frontend']='slang'
        recipe['recovery'].update(category='compression' if key=='lzma' else 'image_decoding',axis='boundary',mapping='simple',
            abstraction=([
                'Express dictionary match search, literal/length/distance selection and LZMA packet state.',
                'Express adaptive probability updates, range coding, normalization and byte packing.',
                'Express stream acceptance, packet termination, FIFO coordination and reset.'] if key=='lzma' else [
                'Express PNG chunks, DEFLATE Huffman decoding, dictionary copies and stream progression.',
                'Express scanline reconstruction filters, palettes, pixel channels and dimensions.',
                'Express memory addressing, input backpressure, output validity and reset.']))
        if key=='png':
            recipe['source']['files'].append('RTL/huffman_builder.v')
            recipe['recovery']['memory_model']='Huffman storage starts at zero; accesses beyond each original table range read zero and writes are ignored.'
    elif key=='dspfilters':
        recipe['recovery'].update(category='signal_processing',axis='state',abstraction=[
            'Express the signed filter or spectral sums, products, width growth and rounding.',
            'Express coefficient/data storage and address progression with the shared arithmetic schedule.',
            'Express enables, output timing, sample overlap and reset behavior.'])
    elif name=='axis_eth_fcs_insert_64':
        recipe['source']['frontend']='slang'
    elif key=='cordic':
        recipe['recovery'].update(category='signal_processing',axis='state',abstraction=[
            'Express quadrant preparation and signed shift/add CORDIC rotation.',
            'Express angle lookup, magnitude scaling and rounding.',
            'Express iteration, busy/done, auxiliary propagation and reset behavior.'])
    elif key=='reed_solomon':
        recipe['recovery'].update(category='error_correction',axis='boundary',abstraction=[
            'Express Galois-field arithmetic, syndrome and polynomial updates.',
            'Express Euclidean and Chien/Forney iteration, errors and erasures.',
            'Express symbol buffering, correction, result validity and reset/enable priorities.'])
        recipe['source']['files'].append('example/rtl/RsDecodeDpRam.v')
        recipe['recovery']['memory_model']='Storage is initialized to zero; out-of-range reads return zero and writes are ignored.'
    elif key=='fft':
        recipe['source']['files'] += [str(p.relative_to(source)) for p in (generated/'rtl').glob('*.hex')]
        recipe['recovery'].update(category='signal_processing',axis='boundary',abstraction=[
            'Express complex FFT butterflies, twiddle multiplication, width growth and rounding.',
            'Express stage delays, address progression and bit reversal.',
            'Express clock enables, synchronization, reset and exact pipeline latency.'])
    elif key=='sdram_axi':
        recipe['recovery'].update(category='memory_control',axis='control',abstraction=[
            'Express AXI burst addresses, read/write data packing and response tracking.',
            'Express SDRAM bank/row tracking, activation/precharge and refresh scheduling.',
            'Express transaction timing, backpressure, data enables and reset priorities.'])
    elif key=='sdspi':
        recipe['recovery'].update(category='storage_protocol',axis='control',abstraction=[
            'Express SD command formatting, CRC generation/checking and response decoding.',
            'Express serial transfer timing, block length and double-buffer addressing.',
            'Express Wishbone requests, card insertion/removal, errors, interrupts and reset priorities.'])
    elif key=='gzip':
        recipe['recovery'].update(category='compression',axis='boundary',mapping='simple',abstraction=[
            'Express LZ77 match search, distance/length encoding and history updates.',
            'Express dynamic Huffman frequency collection, tree/code construction and bit packing.',
            'Express block boundaries, stream length/CRC, output backpressure and reset behavior.'])
    elif key=='jpegls':
        recipe['source']['files'].append('RTL/jls_encoder.v')
        recipe['recovery']['memory_model']='Context RAM starts at zero; addresses outside each original declared range read zero and ignore writes.'
        recipe['recovery'].update(category='image_coding',axis='boundary',mapping='simple',abstraction=[
            'Express neighborhood prediction, gradient quantization and regular/run mode selection.',
            'Express adaptive context statistics, Golomb coding and bitstream packing.',
            'Express image/line boundaries, line storage, pixel enables and reset behavior.'])
    return source,recipe,test


def processor_test(source, recipe, evidence):
    """A runtime instruction/memory interface; the test ROM is outside the DUT."""
    evidence.mkdir(parents=True,exist_ok=True)
    program=[0x00500093,0x00700113,0x002081b3,0x10000513,0x00352023,0x00052203,
             0x00418463,0x00100073,0x00120293,0x00552223,0x00100073]
    muldiv=recipe['source']['parameters'].get('ENABLE_MUL') and recipe['source']['parameters'].get('ENABLE_DIV')
    if muldiv:
        program[-1:]=[0x02208333,0x021343b3,0x00752423,0x00100073]
    rom='\n'.join(f"32'd{i*4}:mem_rdata=32'h{word:08x};" for i,word in enumerate(program))
    text='''module tb;
reg clk=0,resetn=0; always #5 clk=~clk;
wire trap,mem_valid,mem_instr;wire [31:0] mem_addr,mem_wdata;wire [3:0] mem_wstrb;
reg [31:0] mem_rdata,data0=0,data1=0;integer cycle=0,writes=0;
wire mem_ready=cycle%7!=3 && cycle%7!=4;
picorv32 #(.REGS_INIT_ZERO(1)) dut(.clk(clk),.resetn(resetn),.trap(trap),
 .mem_valid(mem_valid),.mem_instr(mem_instr),.mem_ready(mem_ready),.mem_addr(mem_addr),
 .mem_wdata(mem_wdata),.mem_wstrb(mem_wstrb),.mem_rdata(mem_rdata),
 .pcpi_wr(1'b0),.pcpi_rd(32'd0),.pcpi_wait(1'b0),.pcpi_ready(1'b0),.irq(32'd0));
always @* begin
mem_rdata=32'h00100073;
case(mem_addr)
''' + rom + '''
32'h100:mem_rdata=data0;32'h104:mem_rdata=data1;
endcase
end
always @(posedge clk) begin
cycle<=cycle+1;
if(mem_valid && mem_ready && |mem_wstrb) begin
 if(mem_wstrb!=4'hf) $fatal(1,"unexpected partial store");
 if(mem_addr==32'h100) data0<=mem_wdata;
 else if(mem_addr==32'h104) data1<=mem_wdata;
 else $fatal(1,"unexpected store address");
 writes<=writes+1;
end
if(trap) begin
 if(data0!==32'd12 || data1!==32'd13 || writes!=2) $fatal(1,"processor result mismatch");
 $display("All test cases completed successfully"); $finish;
end
end
initial begin #60;resetn=1;#100000;$fatal(1,"watchdog");end
endmodule
'''
    parameters=','.join(f'.{k}({v})' for k,v in recipe['source']['parameters'].items())
    text=text.replace('#(.REGS_INIT_ZERO(1))', '#('+parameters+')')
    if muldiv:
        text=text.replace('data1=0;', 'data1=0,data2=0;')
        text=text.replace('else $fatal(1,"unexpected store address");',
                          'else if(mem_addr==32\'h108) data2<=mem_wdata; else $fatal(1,"unexpected store address");')
        text=text.replace('writes!=2','writes!=3 || data2!==32\'d7')
    (evidence/'testbench.sv').write_text(text)
    start=time.monotonic()
    run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',
                 str((source/'picorv32.v').resolve()),'testbench.sv'],evidence,120)
    write_log(evidence/'compile.log',run.stdout)
    if run.returncode:raise DatasetError('processor test compilation failed')
    run=execute([str(EDA/'vvp'),'test.vvp'],evidence,60)
    write_log(evidence/'simulation.log',run.stdout)
    (evidence/'test.vvp').unlink()
    return {'status':'PASS' if run.returncode==0 and 'All test cases completed successfully' in run.stdout else 'FAIL',
            'seconds':time.monotonic()-start,'oracle':'runtime RV32 program with arithmetic, conditional branch, loads/stores and bus stalls',
            'muldiv_exercised':bool(muldiv)}


def rv32_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True);start=time.monotonic()
    serv=recipe['source']['top']=='serv_rf_top'
    femto=recipe['source']['top']=='FemtoRV32'
    muldiv=not serv and recipe['source']['top']!='VexRiscvSmallAndProductive'
    program=[0x00500093,0x00700113,0x002081b3,0x10000513,0x00352023,0x00052203,
             0x00418463,0x0000006f,0x00120293,0x00552223]
    if muldiv:program += [0x02208333,0x021343b3,0x00752423]
    program += [0x0000006f]
    if femto:
        packed=b'\x01\x00'+b''.join(p.to_bytes(4,'little') for p in program)+b'\x01\x00'
        program=[int.from_bytes(packed[i:i+4],'little') for i in range(0,len(packed),4)]
    rom='\n'.join(f"32'd{4*i}:instruction=32'h{v:08x};" for i,v in enumerate(program))
    declarations='''reg clk=0,rst=1;always #5 clk=~clk;
integer cycle=0,writes=0;reg [31:0] data0=0,data1=0,data2=0,instruction;
wire [31:0] pc,addr,wdata;wire [3:0] sel;wire fetch,request,write_enable;
wire accept=(cycle%7!=3 && cycle%7!=4);
wire [31:0] rdata=addr==32'h100 ? data0 : addr==32'h104 ? data1 : data2;
'''
    if femto:
        connections='''wire read_strobe;
assign pc=addr;assign fetch=read_strobe;assign request=|sel;assign write_enable=|sel;
FemtoRV32 dut(.clk(clk),.reset(!rst),.interrupt_request(1'b0),
.mem_addr(addr),.mem_wdata(wdata),.mem_wmask(sel),.mem_rstrb(read_strobe),
.mem_rdata(addr>=32'h100 ? rdata : instruction),.mem_rbusy(!accept),.mem_wbusy(!accept));
'''
    elif serv:
        connections='''wire dcyc;
assign request=dcyc;
serv_rf_top dut(.clk(clk),.i_rst(rst),.i_timer_irq(1'b0),
 .o_ibus_adr(pc),.o_ibus_cyc(fetch),.i_ibus_rdt(instruction),.i_ibus_ack(fetch&&accept),
 .o_dbus_adr(addr),.o_dbus_dat(wdata),.o_dbus_sel(sel),.o_dbus_we(write_enable),.o_dbus_cyc(dcyc),
.i_dbus_rdt(rdata),.i_dbus_ack(dcyc&&accept),.i_ext_rd(32'd0),.i_ext_ready(1'b0));
'''
    elif recipe['source']['top'].startswith('VexRiscv'):
        connections='''reg i_valid=0,d_valid=0;reg [31:0] response_inst=0,response_data=0;
wire [1:0] size;assign sel=4'b1111;
always @(posedge clk) begin
 i_valid<=!rst && fetch && accept;response_inst<=instruction;
 d_valid<=!rst && request && accept && !write_enable;response_data<=rdata;
end
VexRiscvFullNoMmuNoCache dut(.clk(clk),.reset(rst),.debugReset(rst),
 .iBus_cmd_valid(fetch),.iBus_cmd_ready(accept),.iBus_cmd_payload_pc(pc),
 .iBus_rsp_valid(i_valid),.iBus_rsp_payload_error(1'b0),.iBus_rsp_payload_inst(response_inst),
 .timerInterrupt(1'b0),.externalInterrupt(1'b0),.softwareInterrupt(1'b0),
 .debug_bus_cmd_valid(1'b0),.debug_bus_cmd_payload_wr(1'b0),.debug_bus_cmd_payload_address(8'd0),.debug_bus_cmd_payload_data(32'd0),
 .dBus_cmd_valid(request),.dBus_cmd_ready(accept),.dBus_cmd_payload_wr(write_enable),
 .dBus_cmd_payload_address(addr),.dBus_cmd_payload_data(wdata),.dBus_cmd_payload_size(size),
 .dBus_rsp_ready(d_valid),.dBus_rsp_error(1'b0),.dBus_rsp_data(response_data));
always @(posedge clk) if(!rst && request && accept && size!=2) $fatal(1,"unexpected transfer width");
'''
    else:
        connections='''wire dread;wire [10:0] tag;reg [10:0] response_tag=0;
reg i_valid=0,d_ack=0;reg [31:0] response_inst=0,response_data=0;
assign request=dread || |sel;assign write_enable=|sel;
always @(posedge clk) begin
 i_valid<=!rst && fetch && accept;response_inst<=instruction;
 d_ack<=!rst && request && accept;response_tag<=tag;response_data<=rdata;
end
riscv_core dut(.clk_i(clk),.rst_i(rst),.intr_i(1'b0),.reset_vector_i(32'd0),.cpu_id_i(32'd0),
 .mem_i_pc_o(pc),.mem_i_rd_o(fetch),.mem_i_accept_i(accept),.mem_i_valid_i(i_valid),.mem_i_error_i(1'b0),.mem_i_inst_i(response_inst),
 .mem_d_addr_o(addr),.mem_d_data_wr_o(wdata),.mem_d_wr_o(sel),.mem_d_rd_o(dread),.mem_d_req_tag_o(tag),
 .mem_d_accept_i(accept),.mem_d_ack_i(d_ack),.mem_d_error_i(1'b0),.mem_d_resp_tag_i(response_tag),.mem_d_data_rd_i(response_data));
'''
    text='module tb;\n'+declarations+connections+'always @* begin instruction=32\'h0000006f;case(pc)\n'+rom+'''\nendcase end
always @(posedge clk) begin
 cycle<=cycle+1;
 if(!rst && request && accept && write_enable) begin
  if(sel!=15) $fatal(1,"partial store");
  if(addr==32'h100) data0<=wdata;
  else if(addr==32'h104) data1<=wdata;
  else if(addr==32'h108) data2<=wdata;
  else $fatal(1,"unexpected store");
  writes<=writes+1;
 end
end
initial begin repeat(5) @(negedge clk);rst=0;
'''+f'while(writes<{3 if muldiv else 2} && cycle<20000) @(negedge clk);\n'+(
        'if(writes!=2 || data0!==12 || data1!==13) $fatal(1,"RV32 result mismatch");' if not muldiv else
        'if(writes!=3 || data0!==12 || data1!==13 || data2!==7) $fatal(1,"RV32IM result mismatch");')+'''
$display("RV32 PASS");$finish;end
endmodule
'''
    (evidence/'testbench.sv').write_text(text)
    if femto:
        # A write strobe initiates the transfer; busy delays completion and is
        # not a ready signal qualifying that one-cycle request.
        text=text.replace('request && accept && write_enable','request && write_enable')
        (evidence/'testbench.sv').write_text(text)
    if recipe['source']['top'].startswith('VexRiscv'):
        text=text.replace('case(pc)',"case(pc & 32'h7fffffff)")
        if not muldiv:
            text=text.replace('VexRiscvFullNoMmuNoCache dut','VexRiscvSmallAndProductive dut').replace(', .debugReset(rst)','').replace(',.debugReset(rst)','')
            text=re.sub(r'^ .*debug_bus_cmd_valid.*\n','',text,flags=re.M)
        (evidence/'testbench.sv').write_text(text)
    with tempfile.TemporaryDirectory(prefix='netx-rv32-test-') as directory:
        work=Path(directory)
        args=([str(EDA/'verilator'),'--binary','--timing','-Wno-fatal','-j','4','--top-module','tb','--Mdir',str(work/'obj')]
              if femto else [str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp'])
        args+=['-I'+str(source/p) for p in recipe['source']['include_dirs']]
        args+=[str(source/p) for p in recipe['source']['verilog_files']]+[str((evidence/'testbench.sv').resolve())]
        run=execute(args,work,180);write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('RV32 program test compilation failed')
        run=execute([str(work/'obj/Vtb')] if femto else [str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
    return {'status':'PASS' if run.returncode==0 and 'RV32 PASS' in run.stdout else 'FAIL',
            'seconds':time.monotonic()-start,'oracle':'runtime RV32 program arithmetic, conditional branch, register file and stalled memory transactions',
            'muldiv_exercised':not serv}


def bextdep_test(source,recipe,evidence):
    top=recipe['source']['top'];full=top=='rvb_full'
    evidence.mkdir(parents=True,exist_ok=True);upstream=source/'verilog'/top
    with tempfile.TemporaryDirectory(prefix='netx-bextdep-') as directory:
        work=Path(directory)
        # The retained RTL/test use the draft names BEXT/BDEP. The same pinned
        # source's instruction reference renamed these mask operations BMEXT/BMDEP.
        generator=(upstream/'testdata.cc').read_text()
        if not full:generator=generator.replace('::bext(','::bmext(').replace('::bdep(','::bmdep(')
        generator=generator.replace('"../../cproofs/common.h"','"'+str(source/'cproofs/common.h')+'"')
        (work/'testdata.cc').write_text(generator)
        run=execute(['g++','-O2','testdata.cc','-o','testdata'],work,60)
        write_log(evidence/'native-compile.log',run.stdout)
        if run.returncode:raise DatasetError('bitmanip native test generator compilation failed')
        run=execute([str(work/'testdata')],work,60)
        if run.returncode:raise DatasetError('bitmanip native vector generation failed')
        shutil.copyfile(work/'testdata_0.hex',evidence/'testdata_0.hex')
        if full:
            # Icarus can spend unbounded delta cycles on the combined unit's
            # combinational processes; use the upstream bench with Verilator.
            run=execute([str(EDA/'verilator'),'--binary','--timing','-Wno-fatal','-j','4',
                         '--top-module','testbench','--Mdir',str(work/'obj'),
                         '-DTESTDATA="testdata_0.hex"','-DENABLE_64BIT',
                         str(upstream/'testbench.v'),*[str(source/p) for p in recipe['source']['verilog_files']]],work,180)
            write_log(evidence/'compile.log',run.stdout)
            if run.returncode:raise DatasetError('full bitmanip upstream test compilation failed')
            run=execute([str(work/'obj/Vtestbench')],work,120)
            write_log(evidence/'simulation.log',run.stdout)
            if run.returncode or not re.search(r'^OK$',run.stdout,re.M) or 'ERROR' in run.stdout:
                raise DatasetError('full bitmanip differs from upstream C oracle')
            return {'status':'PASS','cases':10000,'oracle':'upstream C instruction definitions and randomized-stall RTL test',
                    'rng':'upstream fixed xorshift seeds'}
        run=execute([str(EDA/'iverilog'),'-g2012','-s','testbench','-o','test.vvp',
                     '-DTESTDATA="testdata_0.hex"','-DENABLE_SHFL','-DENABLE_GREV','-DENABLE_64BIT',
                     str(upstream/'testbench.v'),*[str(source/p) for p in recipe['source']['verilog_files']]],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('bitmanip upstream test compilation failed')
        run=execute([str(EDA/'vvp'),'-N','test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or not re.search(r'^OK$',run.stdout,re.M) or 'ERROR' in run.stdout:raise DatasetError('bitmanip differs from upstream C oracle')
    return {'status':'PASS','cases':10000 if full else 1000,
            **({} if full else {'tested_pipeline_stages':[0,1,2,3]}),
            'oracle':'upstream C instruction definitions and randomized-stall RTL test','rng':'upstream fixed xorshift seeds'}


def sudoku_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    cases=[]
    for path in sorted((source/'verif/puzzles').glob('*.hex'))[:16]:
        cells=[int(v,16) for v in path.read_text().split()]
        if len(cells)!=81 or any(v<1 or v>511 for v in cells):raise DatasetError('invalid upstream Sudoku fixture')
        cases.append((path.name,cells))
    lines=[]
    for i,(_,cells) in enumerate(cases):
        board=sum(v<<(9*j) for j,v in enumerate(cells))
        lines.append(f"rst=1;start=0;repeat(3) @(negedge clk);rst=0;inGrid=729'h{board:x};start=1;@(negedge clk);start=0;cycles=0;while(!done && !error && cycles<1000000) begin @(negedge clk);cycles=cycles+1;end if(!done || error) $fatal(1,\"Sudoku case {i} did not solve\");$display(\"CASE {i} %h\",outGrid);@(negedge clk);")
    tb='module tb;reg clk=0,rst=1,start=0;reg [728:0] inGrid=0;wire [728:0] outGrid;wire done,error;integer cycles;always #5 clk=~clk;sudoku_search dut(.*);initial begin\n'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$finish;end endmodule\n')
    with tempfile.TemporaryDirectory(prefix='netx-sudoku-') as temporary:
        work=Path(temporary)
        run=execute([str(EDA/'verilator'),'--binary','--timing','-Wno-fatal','-j','4','--top-module','tb',
                     '--Mdir',str(work/'obj'),*[str(source/f) for f in recipe['source']['verilog_files']],
                     str(evidence/'testbench.sv')],work,180)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('Sudoku simulation compilation failed')
        run=execute([str(work/'obj/Vtb')],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode:raise DatasetError('Sudoku solver failed an upstream puzzle')
    solutions=re.findall(r'^CASE (\d+) ([0-9a-fA-F]+)$',run.stdout,re.M)
    if len(solutions)!=len(cases):raise DatasetError('Sudoku test did not finish all puzzles')
    for index,encoded in solutions:
        mask=int(encoded,16);cells=[(mask>>(9*i))&511 for i in range(81)]
        if any(v==0 or v&(v-1) for v in cells):raise DatasetError('Sudoku result contains an unresolved cell')
        initial=cases[int(index)][1]
        if any(not (a&b) for a,b in zip(initial,cells)):raise DatasetError('Sudoku result changed a given clue')
        groups=[cells[9*r:9*r+9] for r in range(9)]+[cells[c::9] for c in range(9)]
        groups += [[cells[9*(r+dy)+c+dx] for dy in range(3) for dx in range(3)] for r in (0,3,6) for c in (0,3,6)]
        if any(set(g)!={1<<i for i in range(9)} for g in groups):raise DatasetError('Sudoku row/column/box constraint violation')
    return {'status':'PASS','puzzles':[n for n,_ in cases],'oracle':'independent clue, one-hot value and all row/column/3x3-box constraints'}


def zip_pfcache_test(source,recipe,evidence):
    import random
    evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-zip-cache-') as temporary:
        work=Path(temporary);shutil.copytree(source/'sim/verilator',work/'tb')
        rng=random.Random(97173)
        (work/'memory.bin').write_bytes(rng.randbytes(4*(1<<20)))
        fixture=work/'tb/pfcache_tb.cpp'
        text=fixture.read_text().replace('m_mem.load("/dev/urandom")','m_mem.load("memory.bin")')
        text=text.replace('tb->opentrace("pfcache.vcd");','srand(97173);')
        fixture.write_text(text)
        run=execute([str(EDA/'verilator'),'--cc','--exe','--build','--trace','-Wno-fatal','-j','4',
                     '--top-module','pfcache','--Mdir',str(work/'obj'),'-GLGCACHELEN=8','-GLGLINES=5',
                     str(source/'rtl/core/pfcache.v'),str(fixture),str(work/'tb/memsim.cpp'),str(work/'tb/byteswap.cpp'),
                     '-CFLAGS','-I'+str(work/'tb')],work,180)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('upstream ZipCPU prefetch-cache test compilation failed')
        run=execute([str(work/'obj/Vpfcache')],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'SUCCESS!' not in run.stdout:raise DatasetError('upstream ZipCPU prefetch-cache test failed')
    return {'status':'PASS','seed':97173,'oracle':'upstream cache instruction, jump, skip and stalled-bus checks against independent memory model'}


def spdif_test(source,recipe,evidence):
    """Decode the external waveform back into subframes and runtime samples."""
    evidence.mkdir(parents=True,exist_ok=True)
    tb="""module tb;reg clk_i=0,rst_i=1,bit_out_en_i=0;reg [31:0] sample_i=32'h13579bdf;
wire spdif_o,sample_req_o;always #5 clk_i=~clk_i;spdif_core dut(.*);
integer k;always @(negedge clk_i) if(!rst_i && sample_req_o) begin
$display("S %h",sample_i);sample_i=sample_i*32'd1664525+32'd1013904223;end
initial begin repeat(3) @(negedge clk_i);#1;rst_i=0;repeat(3) @(negedge clk_i);
for(k=0;k<800*64;k=k+1) begin
#1;bit_out_en_i=1;@(negedge clk_i);$display("B %b",spdif_o);
#1;bit_out_en_i=0;repeat(2+(k%5==0)) @(negedge clk_i);
end $finish;end endmodule
"""
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-spdif-') as temporary:
        work=Path(temporary)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',str(source/'src_v/spdif_core.v'),str(evidence/'testbench.sv')],work,90)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('SPDIF test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,90)
        if run.returncode:raise DatasetError('SPDIF simulation failed')
    samples=[int(x,16) for x in re.findall(r'^S ([0-9a-fA-F]+)$',run.stdout,re.M)]
    bits=[int(x) for x in re.findall(r'^B ([01])$',run.stdout,re.M)]
    if len(bits)!=800*64 or len(samples)<400:raise DatasetError('SPDIF output/request count mismatch')
    for n in range(800):
        word=bits[n*64:(n+1)*64];preamble=sum(b<<i for i,b in enumerate(word[:8]))
        expected_preamble=0x17 if n%384==0 else 0x27 if n%2 else 0x47
        decoded=sum((word[2*i]^word[2*i+1])<<i for i in range(4,32))
        expected=(samples[n//2]>>(16*(n%2)))&65535
        if preamble!=expected_preamble or (decoded>>12)&65535!=expected or decoded&0x70000ff0 or decoded.bit_count()%2:
            raise DatasetError(f'SPDIF subframe {n} fails independent sample/parity/preamble decoding')
        for i in range(8,64,2):
            if word[i]==word[i-1]:raise DatasetError('SPDIF missing biphase bit-boundary transition')
    write_json(evidence/'decoded.json',{'subframes':800,'stereo_samples':400,'block_boundaries':[0,384,768]})
    write_log(evidence/'simulation.log',f'PASS: {len(bits)} half-bits, 800 subframes, 400 stereo samples, parity/preambles/bit-boundaries')
    return {'status':'PASS','subframes':800,'oracle':'independent external biphase-mark decoding, sample sequence, parity and 192-frame preambles'}


def numeric_test(source,recipe,evidence):
    """Coupled recurrence is the hypothesis; one <=1800s recovery refutes it for this sample."""
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    pi=recipe['source']['top']=='pi_controller'
    lines=[]
    if pi:
        tb="""module tb;reg clk=0,rstn=0,i_en=0;reg [30:0] i_Kp=0,i_Ki=0;
reg signed [15:0] i_aim=0,i_real=0;wire o_en;wire signed [15:0] o_value;
always #5 clk=~clk;pi_controller dut(.*);initial begin repeat(3) @(negedge clk);rstn=1;
"""
        clip=lambda v:max(-(2**31-1),min(2**31-1,v))
        def mul(a,b):
            v=(a*b)&((1<<57)-1)
            return clip(v-(1<<57) if v&(1<<56) else v)
        integral=0
        for i in range(240):
            if i%40==0:
                lines.append('rstn=0;repeat(2) @(negedge clk);rstn=1;');integral=0
            aim=rng.randrange(-32768,32768);actual=rng.randrange(-32768,32768)
            kp=rng.choice([0,1,65536,2**31-1,rng.randrange(2**31)])
            ki=rng.choice([0,1,65536,2**31-1,rng.randrange(2**31)])
            delta=aim-actual;integral=clip(integral+delta);out=(clip(mul(delta,kp)+mul(integral,ki))>>16)&65535
            lines.append(f"i_aim=16'h{aim&65535:x};i_real=16'h{actual&65535:x};i_Kp=31'd{kp};i_Ki=31'd{ki};i_en=1;@(negedge clk);i_en=0;repeat(4) @(negedge clk);if(o_en!==1 || o_value!==16'h{out:x}) $fatal(1,\"PI vector {i} got %h\",o_value);@(negedge clk);")
        oracle='Python integer PI recurrence with exact 57-bit multiplication truncation and saturation'
    else:
        tb="""module tb;reg clk=0,reset=1;reg [31:0] Xinport=0,Yinport=0,Uinport=0,Aport=0,DXport=0;
wire [31:0] Xoutport,Youtport,Uoutport;always #5 clk=~clk;diffeq_paj_convert dut(.*);initial begin
"""
        for i in range(120):
            x=rng.randrange(32);y=rng.getrandbits(32);u=rng.getrandbits(32);dx=rng.randrange(1,8);bound=x+dx*rng.randrange(0,24)
            lines.append(f"reset=1;repeat(2) @(negedge clk);Xinport={x};Yinport=32'h{y:x};Uinport=32'h{u:x};Aport={bound};DXport={dx};reset=0;@(negedge clk);")
            count=0
            while x<bound:
                temp=u*dx;u=(u-temp*3*x-dx*3*y)&0xffffffff;y=(y+temp)&0xffffffff;x=(x+dx)&0xffffffff;count+=1
            lines.append(f"repeat({count+1}) @(negedge clk);if(Xoutport!==32'h{x:x} || Youtport!==32'h{y:x} || Uoutport!==32'h{u:x}) $fatal(1,\"diffeq vector {i}\");")
        oracle='Python unsigned modular recurrence and runtime loop termination'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("NUMERIC PASS");$finish;end endmodule\n')
    with tempfile.TemporaryDirectory(prefix='netx-numeric-') as temporary:
        work=Path(temporary)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',
                     *[str(source/f) for f in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,90)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('numeric test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,90);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'NUMERIC PASS' not in run.stdout:raise DatasetError('numeric reference differs from independent recurrence')
    return {'status':'PASS','cases':240 if pi else 120,'seed':97173,'oracle':oracle}


def hardfloat_test(source,recipe,evidence):
    import ctypes
    import random
    evidence.mkdir(parents=True,exist_ok=True)
    divsqrt=recipe['source']['top']=='divsqrt32'
    half=recipe['source']['top']=='fma16'
    width=16 if half else 32
    soft=acquire(source.parents[1],'softfloat')
    with tempfile.TemporaryDirectory(prefix='netx-softfloat-') as temporary:
        work=Path(temporary);shutil.copytree(soft,work/'softfloat')
        build=work/'softfloat/build/Linux-x86_64-GCC'
        run=execute(['make','-j4','COMPILE_C=gcc -c -fPIC -O2 -DSOFTFLOAT_FAST_INT64 -DSOFTFLOAT_ROUND_ODD -DINLINE_LEVEL=5 -DSOFTFLOAT_FAST_DIV32TO16 -DSOFTFLOAT_FAST_DIV64TO32 -I. -I../../source/8086-SSE -I../../source/include'],build,180)
        write_log(evidence/'oracle-build.log',run.stdout)
        if run.returncode:raise DatasetError('SoftFloat compilation failed')
        oracle='''#include "softfloat.h"
uint64_t oracle(uint32_t a,uint32_t b,uint32_t c,int mode,int control) {
softfloat_roundingMode=mode;softfloat_detectTininess=control;softfloat_exceptionFlags=0;
float32_t x={a},y={b},z={c};float32_t out=f32_mulAdd(x,y,z);
return out.v|((uint64_t)softfloat_exceptionFlags<<32);
}
'''
        if half:oracle=oracle.replace('float32_t','float16_t').replace('f32_','f16_')
        if divsqrt:oracle=oracle.replace('f32_mulAdd(x,y,z)','c ? f32_sqrt(x) : f32_div(x,y)')
        (work/'oracle.c').write_text(oracle)
        run=execute(['gcc','-shared','-fPIC','-I'+str(soft/'source/include'),'oracle.c',str(build/'softfloat.a'),'-o','oracle.so'],work,60)
        if run.returncode:raise DatasetError('SoftFloat oracle linking failed: '+run.stdout[-300:])
        fn=ctypes.CDLL(str(work/'oracle.so')).oracle;fn.argtypes=[ctypes.c_uint32]*3+[ctypes.c_int]*2;fn.restype=ctypes.c_uint64
        rng=random.Random(97173);edges=[0,0x80000000,1,0x7fffff,0x800000,0x3f800000,0xbf800000,0x7f7fffff,0x7f800000,0xff800000,0x7fc00000,0x7f800001]
        if half:edges=[0,0x8000,1,0x3ff,0x400,0x3c00,0xbc00,0x7bff,0x7c00,0xfc00,0x7e00,0x7c01]
        vectors=[(a,b,c) for a in edges for b in edges for c in edges]
        vectors += [tuple(rng.getrandbits(width) for _ in range(3)) for _ in range(1500)]
        lines=[]
        for i,(a,b,c) in enumerate(vectors):
            op=i%4;mode=[0,1,2,3,4,6][i%6];control=i%2
            expected=fn(a,b,i%2,mode,control) if divsqrt else fn(a^((op>>1)<<(width-1)),b,c^((op&1)<<(width-1)),mode,control)
            result=expected&0xffffffff;flags=expected>>32
            compare="((result&32'h7f800000)==32'h7f800000 && (result&32'h007fffff)!=0)" if result&0x7fffffff>0x7f800000 else f"result===32'h{result:08x}"
            if half:
                compare="((result&16'h7c00)==16'h7c00 && (result&16'h03ff)!=0)" if result&0x7fff>0x7c00 else f"result===16'h{result:04x}"
            if divsqrt:
                lines.append(f"while(!inReady) @(negedge clk);a=32'h{a:08x};b=32'h{b:08x};sqrtOp={i%2};roundingMode={mode};control={control};inValid=1;@(negedge clk);inValid=0;cycles=0;while(!outValid && cycles<80) begin @(negedge clk);cycles=cycles+1;end if(!outValid || !({compare}) || exceptionFlags!==5'd{flags} || sqrtOpOut!==1'b{i%2}) $fatal(1,\"DIVSQRT vector {i} got %h %h\",result,exceptionFlags);@(negedge clk);")
                continue
            lines.append(f"a=32'h{a:08x};b=32'h{b:08x};c=32'h{c:08x};op={op};roundingMode={mode};control={control};#5;if(!({compare}) || exceptionFlags!==5'd{flags}) $fatal(1,\"FMA vector {i} got %h %h\",result,exceptionFlags);")
        tb='module tb;reg [31:0] a,b,c;reg [1:0] op;reg [2:0] roundingMode;reg control;wire [31:0] result;wire [4:0] exceptionFlags;fma32 dut(.*);initial begin\n'
        if half:tb=tb.replace('[31:0]','[15:0]').replace('fma32','fma16')
        if divsqrt:
            tb='module tb;reg clk=0,rstn=0,control=0,inValid=0,sqrtOp=0;reg [31:0] a=0,b=0;reg [2:0] roundingMode=0;wire inReady,outValid,sqrtOpOut;wire [31:0] result;wire [4:0] exceptionFlags;integer cycles;always #5 clk=~clk;divsqrt32 dut(.*);initial begin repeat(3) @(negedge clk);rstn=1;\n'
        (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("FMA PASS");$finish;end endmodule\n')
        compiler=([str(EDA/'verilator'),'--binary','--timing','--x-initial','0','--x-assign','0',
                   '-Wno-fatal','-j','4','--top-module','tb','--Mdir',str(work/'obj')] if divsqrt else
                  [str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp'])
        run=execute(compiler+['-I'+str(source/p) for p in recipe['source']['include_dirs']]+
                    [str(source/p) for p in recipe['source']['verilog_files']]+[str(evidence/'testbench.sv')],work,240)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('HardFloat functional test compilation failed')
        run=execute([str(work/'obj/Vtb')] if divsqrt else [str(EDA/'vvp'),'test.vvp'],work,120)
        write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'FMA PASS' not in run.stdout:raise DatasetError('HardFloat differs from SoftFloat')
    return {'status':'PASS','cases':len(vectors),'seed':97173,'oracle':'pinned Berkeley SoftFloat '+('f32_div/f32_sqrt' if divsqrt else 'f16_mulAdd' if half else 'f32_mulAdd')+', including flags and NaN classification',
            'oracle_revision':SOURCES['softfloat'][1]}


def fixed_sqrt_test(source,recipe,evidence):
    import math
    import random
    evidence.mkdir(parents=True,exist_ok=True);rng=random.Random(97173)
    values=[0,1,2,3,4,9,-1,-2,-4,2**31-1,-2**31]
    values += [rng.randrange(-2**31,2**31) for _ in range(256)]
    answers=[(-1 if v<0 else 1)*math.isqrt(abs(v)) for v in values]
    lines=[]
    for i,value in enumerate(values+[0]*18):
        lines.append(f"din=32'h{value&0xffffffff:08x};@(negedge clk);")
        if i>=17:
            expected=answers[i-17] if i-17<len(answers) else 0
            lines.append(f"if(out!==17'h{expected&0x1ffff:x} || overflow!==0) $fatal(1,\"sqrt vector {i-17} got %h\",out);")
    tb='module tb;reg clk=0,rstn=0;reg [31:0] din=0;wire [16:0] out;wire overflow;always #5 clk=~clk;fxp_sqrt_pipe #(.WII(32),.WIF(0),.WOI(17),.WOF(0)) dut(.clk(clk),.rstn(rstn),.in(din),.out(out),.overflow(overflow));initial begin repeat(3) @(negedge clk);rstn=1;\n'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("SQRT PASS");$finish;end endmodule\n')
    with tempfile.TemporaryDirectory(prefix='netx-sqrt-test-') as directory:
        work=Path(directory)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',str(source/'RTL/fixedpoint.v'),str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('fixed-point square-root test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'SQRT PASS' not in run.stdout:raise DatasetError('fixed-point square root differs from integer square-root oracle')
    return {'status':'PASS','cases':len(values),'seed':97173,'oracle':'Python integer square root, signed magnitude and full pipeline latency'}


def ptp_rtc_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    # Load the retained period before loading time. The upstream reset holds
    # the period registers, while clearing the time and delta-sigma pipelines.
    lines=[]
    for period in (1,2,7,8,31,100):
        for adjustment in (-1,0,1,9):
            lines += [f'period_in=40\'d{period<<32};period_ld=1;@(negedge clk);period_ld=0;repeat(10) @(negedge clk);rst=1;repeat(3) @(negedge clk);rst=0;repeat(10) @(negedge clk);',
                      "time_reg_sec_in=48'd17;time_reg_ns_in=38'd255999999000;time_ld=1;@(negedge clk);time_ld=0;",
                      f"expected=64'd{17*256000000000+255999999000};",
                      f"for(integer k=0;k<32;k=k+1) begin @(negedge clk);expected=expected+64'd{period*256};if((time_reg_sec*64'd256000000000+time_reg_ns)!==expected || time_ptp_ns!==(time_reg_ns>>8) || time_ptp_sec!==time_reg_sec) $fatal(1,\"RTC time progression\");end",
                      f"adj_ld_data=4;period_adj=40'h{(adjustment<<32)&((1<<40)-1):010x};adj_ld=1;@(negedge clk);adj_ld=0;expected=expected+64'd{period*256};",
                      f"repeat(24) @(negedge clk);expected=expected+64'd{24*period*256+adjustment*256};",
                      "if((time_reg_sec*64'd256000000000+time_reg_ns)!==expected || !adj_ld_done) $fatal(1,\"RTC marked adjustment\");"]
    tb='''module tb;reg clk=0,rst=1;always #5 clk=~clk;
reg time_ld=0,period_ld=0,adj_ld=0;reg [37:0] time_reg_ns_in=0;reg [47:0] time_reg_sec_in=0;
reg [39:0] period_in=0,period_adj=0;reg [31:0] adj_ld_data=0;wire adj_ld_done,time_one_pps;
wire [37:0] time_reg_ns;wire [47:0] time_reg_sec,time_ptp_sec;wire [31:0] time_ptp_ns;reg [63:0] expected;
rtc dut(.*);initial begin repeat(3) @(negedge clk);rst=0;
'''
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("RTC PASS");$finish;end endmodule\n')
    with tempfile.TemporaryDirectory(prefix='netx-rtc-test-') as directory:
        work=Path(directory)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',str(source/'rtl/rtc/rtc.v'),str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('PTP real-time clock test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,60);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'RTC PASS' not in run.stdout:raise DatasetError('PTP time or marked drift adjustment disagrees with integer oracle')
    return {'status':'PASS','cases':24,'oracle':'integer elapsed time across second rollover, direct loads and signed marked drift adjustment'}


def lzma_test(source,recipe,evidence):
    import lzma
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    payloads=[b'A',b'ABAB'*128,bytes(range(256))*2,bytes(rng.randrange(256) for _ in range(1024)),b'netlist recovery '*80]
    lines=[]
    for i,payload in enumerate(payloads):
        lines += [f'f=$fopen("out{i}.bin","wb");if(f==0) $fatal;']
        for j,byte in enumerate(payload):
            lines += [f'i_data=8\'h{byte:02x};i_last={int(j==len(payload)-1)};i_valid=1;@(posedge clk);while(!i_ready) @(posedge clk);@(negedge clk);i_valid=0;']
            if j%7==0:lines+=['repeat(2) @(negedge clk);']
        lines += [f'while(completed!={i+1}) @(negedge clk);repeat(12) @(negedge clk);']
    tb='''module tb;reg clk=0,rstn=0,i_valid=0,i_last=0;reg [7:0] i_data=0;wire i_ready,o_valid,o_last;wire [7:0] o_data;
integer f=0,completed=0;always #5 clk=~clk;lzma_compressor_top dut(.*);
always @(posedge clk) if(o_valid) begin if(f==0) $fatal; $fwrite(f,"%c",o_data);if(o_last) begin $fclose(f);f=0;completed=completed+1;end end
initial begin #200000000;$fatal(1,"LZMA timeout");end
initial begin repeat(5) @(negedge clk);rstn=1;
'''
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("LZMA PASS");$finish;end endmodule\n')
    with tempfile.TemporaryDirectory(prefix='netx-lzma-test-') as directory:
        work=Path(directory)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',*[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,120)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('LZMA simulation compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'LZMA PASS' not in run.stdout:raise DatasetError('LZMA simulation failed')
        for i,payload in enumerate(payloads):
            # The interface reports packet boundaries; carry the known decoded
            # length in the standard container instead of requiring an EOS marker.
            header=bytes.fromhex('5e00000200')+len(payload).to_bytes(8,'little')
            compressed=header+(work/f'out{i}.bin').read_bytes()
            (evidence/f'input{i}.bin').write_bytes(payload);(evidence/f'output{i}.lzma').write_bytes(compressed)
            try:decoded=lzma.decompress(compressed,format=lzma.FORMAT_ALONE)
            except lzma.LZMAError as exc:raise DatasetError(f'LZMA packet {i} cannot be decoded: {exc}') from exc
            if decoded!=payload:raise DatasetError('LZMA decompression differs from input')
    return {'status':'PASS','cases':len(payloads),'seed':97173,'oracle':'Python/liblzma decompression and exact input-byte comparison'}


def png_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-png-test-') as directory:
        work=Path(directory);shutil.copytree(source/'SIM/test_image',work/'test_image')
        tb=re.sub(r'initial \$dumpvars\([^;]+;','',(source/'SIM/tb_hard_png.v').read_text())
        (work/'testbench.sv').write_text(tb)
        run=execute([str(EDA/'verilator'),'--binary','--timing','-Wno-fatal','-j','4','--top-module','tb_hard_png',
                     '--Mdir',str(work/'obj'),*[str(source/p) for p in recipe['source']['verilog_files']],'testbench.sv'],work,180)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('PNG decoder simulation compilation failed')
        run=execute([str(work/'obj/Vtb_hard_png')],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode:raise DatasetError('PNG decoder simulation failed')
        script='''from pathlib import Path
from PIL import Image
import re
for i in range(1,15):
    img=Image.open(f'test_image/img{i:02d}.png').convert('RGBA')
    lines=Path(f'out{i:02d}.txt').read_text().splitlines()
    assert int(re.search(r'width:(\\d+)',lines[0])[1])==img.width
    assert int(re.search(r'height:(\\d+)',lines[0])[1])==img.height
    pixels=bytes.fromhex(''.join(''.join(lines[1:]).split()))
    assert pixels==img.tobytes(), f'PNG image {i} mismatch'
print('14 PNG images PASS')
'''
        (work/'validate.py').write_text(script)
        python=Path(os.environ.get('NETX_OPEN_TEST_PYTHON','/tmp/netx-open-tests/bin/python'))
        run=execute([str(python),'validate.py'],work,60);write_log(evidence/'comparison.log',run.stdout)
        if run.returncode:raise DatasetError('PNG decoded pixels differ from Pillow')
    return {'status':'PASS','cases':14,'oracle':'Pillow RGBA decoding, full dimensions and exact per-pixel comparison'}


def svpwm_test(source,recipe,evidence):
    import math
    evidence.mkdir(parents=True,exist_ok=True);lines=[];cases=0
    for rho in (0,512,2048,3500):
        for theta in range(0,4096,256):
            waves=[math.cos((theta-i*1365)*2*math.pi/4096) for i in range(3)]
            common=(max(waves)+min(waves))/2
            amplitude=((384*rho)//512+8)
            duties=[512+int(amplitude*(v-common)*2/math.sqrt(3)/8) for v in waves]
            lines += [f'v_rho={rho};v_theta={theta};repeat(6144) @(negedge clk);a=0;b=0;c=0;',
                      'repeat(2048) begin @(negedge clk);if(!pwm_en) $fatal(1,"PWM disabled");a=a+pwm_a;b=b+pwm_b;c=c+pwm_c;end']
            for name,duty in zip('abc',duties):
                lines.append(f'if({name}<{2*duty-6} || {name}>{2*duty+6}) $fatal(1,"SVPWM phase {name} count %d expected {2*duty}",{name});')
            cases+=1
    tb='''module tb;reg clk=0,rstn=0;always #5 clk=~clk;reg [8:0] v_amp=384;reg [11:0] v_rho=0,v_theta=0;
wire pwm_en,pwm_a,pwm_b,pwm_c;integer a,b,c;svpwm dut(.*);initial begin repeat(5) @(negedge clk);
if(pwm_en!==0 || {pwm_a,pwm_b,pwm_c}!==3'b111) $fatal(1,"PWM reset");rstn=1;
'''
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("SVPWM PASS");$finish;end endmodule\n')
    with tempfile.TemporaryDirectory(prefix='netx-svpwm-test-') as directory:
        work=Path(directory)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',str(source/'RTL/foc/svpwm.v'),str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('SVPWM functional test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'SVPWM PASS' not in run.stdout:raise DatasetError('SVPWM differs from three-phase modulation oracle')
    return {'status':'PASS','cases':cases,'oracle':'independent cosine/common-mode injection and full carrier pulse counts',
            'tolerance':'six pulse clocks per 2048-clock carrier, bounding fixed-point lookup/product quantization'}


def qoi_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-qoi-test-') as directory:
        work=Path(directory);shutil.copytree(source/'SIM_compressor/input_ppm',work/'input_ppm');(work/'output_qoi').mkdir()
        for name in ('tb_qoi_compressor.v','tb_save_result_to_file.v'):
            text=(source/'SIM_compressor'/name).read_text().replace(chr(92)*2,'/')
            (work/name).write_text(text)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb_qoi_compressor','-o','test.vvp',
                     str(source/'RTL/qoi_compressor.v'),'tb_qoi_compressor.v','tb_save_result_to_file.v'],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('QOI functional test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,300);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode:raise DatasetError('QOI functional test failed')
        script='''from pathlib import Path
import imagecodecs,numpy as np
from PIL import Image
for i in range(1,20):
    original=np.asarray(Image.open(f'input_ppm/{i:02d}.ppm').convert('RGB'))
    decoded=imagecodecs.qoi_decode(Path(f'output_qoi/{i:02d}.qoi').read_bytes())
    assert np.array_equal(original,decoded[:,:,:3]), f'QOI image {i} mismatch'
print('19 QOI images PASS')
'''
        (work/'validate.py').write_text(script)
        python=Path(os.environ.get('NETX_OPEN_TEST_PYTHON','/tmp/netx-open-tests/bin/python'))
        run=execute([str(python),'validate.py'],work,60);write_log(evidence/'comparison.log',run.stdout)
        if run.returncode:raise DatasetError('QOI decoded pixels differ from original PPM images')
    return {'status':'PASS','cases':19,'oracle':'upstream randomized-stall test, independent imagecodecs decoder and exact pixel comparison'}


def mpeg2_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    python=Path(os.environ.get('NETX_OPEN_TEST_PYTHON','/tmp/netx-open-tests/bin/python'))
    with tempfile.TemporaryDirectory(prefix='netx-mpeg2-test-') as directory:
        work=Path(directory);(work/'data').mkdir();(work/'expected').mkdir()
        tb=(source/'SIM/tb_mpeg2encoder.v').read_text()
        tb=re.sub(r'localparam XL = \d+;', 'localparam XL = 2;',tb)
        tb=re.sub(r'localparam YL = \d+;', 'localparam YL = 2;',tb)
        tb=tb.replace('( 3                   )','( 1                   )')
        for i in range(1,4):
            tb=re.sub(r'(`define VIDEO'+str(i)+r'_IN_YUV_RAW_FILE)\s+"[^"]+"',rf'\1 "data/in{i}.yuv"',tb)
            tb=re.sub(r'(`define VIDEO'+str(i)+r'_OUT_MPEG2_FILE)\s+"[^"]+"',rf'\1 "data/out{i}.m2v"',tb)
            tb=re.sub(r'(`define VIDEO'+str(i)+r'_[XY]SIZE)\s+\d+',r'\1 64',tb)
            frames=[]
            for f in range(4):
                y=bytes((48+i*24 if i==1 else (64+((x+f*4)%64)*2 if i==2 else (180 if (x-f*4)%64<16 and 16<=row<40 else 60)))
                        for row in range(64) for x in range(64))
                frames.append(y+bytes([100+i*8])*4096+bytes([150-i*8])*4096)
            (work/f'data/in{i}.yuv').write_bytes(b''.join(frames))
        (work/'testbench.sv').write_text(tb)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb_mpeg2encoder','-o','test.vvp',
                     str(source/'RTL/mpeg2encoder.v'),'testbench.sv'],work,120)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('MPEG2 functional test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode:raise DatasetError('MPEG2 simulation failed')
        script='''from pathlib import Path
import imageio_ffmpeg,numpy as np,subprocess
ffmpeg=imageio_ffmpeg.get_ffmpeg_exe()
for i in range(1,4):
    subprocess.run([ffmpeg,'-v','error','-i',f'data/out{i}.m2v','-f','rawvideo','-pix_fmt','yuv444p',f'expected/out{i}.yuv'],check=True)
    a=np.frombuffer(Path(f'data/in{i}.yuv').read_bytes(),dtype=np.uint8).astype(np.float64)
    b=np.frombuffer(Path(f'expected/out{i}.yuv').read_bytes(),dtype=np.uint8).astype(np.float64)
    assert a.shape==b.shape, (i,a.shape,b.shape)
    rmse=float(np.sqrt(np.mean((a-b)**2)))
    assert rmse<12, (i,rmse)
    print('MPEG2',i,'frames',4,'RMSE',rmse)
'''
        (work/'validate.py').write_text(script)
        run=execute([str(python),'validate.py'],work,90);write_log(evidence/'comparison.log',run.stdout)
        if run.returncode:raise DatasetError('MPEG2 decoded frames fail dimensions/count or lossy pixel comparison')
        for p in (work/'data').iterdir():shutil.copyfile(p,evidence/p.name)
    return {'status':'PASS','sequences':3,'frames_per_sequence':4,'width':64,'height':64,
            'oracle':'independent FFmpeg decoding, exact frame count and dimensions, YUV444 RMSE below 12'}


def cpu8051_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-8051-') as directory:
        work=Path(directory)
        for path in (source/'bench/verilog').glob('*.v'):
            text=path.read_text().replace('"../../../bench/in/oc8051_xrom.in"','"program.hex"').replace('"../oc8051_ea.in"','"ea.in"')
            (work/path.name).write_text(text)
        shutil.copyfile(source/'sim/rtl_sim/oc8051_ea.in',work/'ea.in')
        args=[str(EDA/'iverilog'),'-g2005','-s','oc8051_tb','-I'+str(source/'netx_generated/rtl'),'-o','test.vvp']
        args += [str(source/p) for p in recipe['source']['verilog_files']]
        args += [str(work/p) for p in ('oc8051_tb.v','oc8051_xram.v','oc8051_xrom.v','oc8051_uart_test.v')]
        base=(work/'oc8051_tb.v').read_text()
        # These bundled programs predate the bench's external-memory result
        # monitor. Their source-defined results are on the GPIO ports.
        monitors={
            'testall':'''always @(posedge clk) if(!rst && p1_out!==8'hff) begin
if(p1_out==127) begin $display(" Passed");$finish;end
else if(p1_out!=0) $fatal(1,"8051 instruction test %0d failed",p1_out);end''',
            'divmul':'''integer result_index=0;reg [7:0] previous_p0=255;
always @(posedge clk) if(!rst && p0_out!=previous_p0) begin previous_p0<=p0_out;
case(result_index) 0:if(p0_out!=10) $fatal(1,"quotient");1:if(p0_out!=4) $fatal(1,"remainder");
2:begin if(p0_out!=134) $fatal(1,"multiply");$display(" Passed");$finish;end endcase
result_index<=result_index+1;end''',
            'gcd':'''always @(posedge clk) if(!rst && p2_out!=255) begin
if(p2_out!=1) $fatal(1,"gcd");$display(" Passed");$finish;end'''}
        for program in ('testall','divmul','gcd'):
            (work/'oc8051_tb.v').write_text(base.replace('endmodule',monitors[program]+'\nendmodule'))
            run=execute(args,work,120);write_log(evidence/(program+'-compile.log'),run.stdout)
            if run.returncode:raise DatasetError('8051 upstream test compilation failed')
            shutil.copyfile(source/'bench/in'/(program+'.in'),work/'program.hex')
            run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/(program+'.log'),run.stdout)
            if run.returncode or ' Passed' not in run.stdout or 'Error:' in run.stdout:raise DatasetError('8051 upstream program failed: '+program)
    return {'status':'PASS','programs':['testall','divmul','gcd'],'oracle':'upstream 111-instruction self-check and source-defined divide/multiply/GCD GPIO results'}


def e203_alu_test(source,recipe,evidence):
    import random
    from .recovery import source_command,yosys
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-e203-') as directory:
        work=Path(directory)
        yosys(work,'ports',source_command(recipe,source)+'\nhierarchy -check -top ref_e203_exu_alu\nproc\nwrite_json ports.json\n')
        ports=json.loads((work/'ports.json').read_text())['modules']['ref_e203_exu_alu']['ports']
        declarations=[]
        for name,p in ports.items():
            w=len(p['bits']);declarations.append(f"{'reg' if p['direction']=='input' else 'wire'} [{w-1}:0] {name}"+('=0;' if p['direction']=='input' else ';'))
        lines=[];count=0
        for _ in range(16):
            a,b=rng.getrandbits(32),rng.getrandbits(32)
            values={'ADD':a+b,'SUB':a-b,'XOR':a^b,'AND':a&b,'OR':a|b,'SLL':a<<(b&31),'SRL':a>>(b&31),'SLTU':int(a<b)}
            mdv={'MUL':a*b,'MULHU':(a*b)>>32,'DIVU':a//b if b else 0xffffffff,'REMU':a%b if b else a}
            for group,operations in [('ALU',values),('MULDIV',mdv)]:
                for op,value in operations.items():
                    lines += [f"@(negedge clk);i_rs1=32'h{a:x};i_rs2=32'h{b:x};i_info=0;i_info[`E203_DECINFO_GRP]=`E203_DECINFO_GRP_{group};i_info[`E203_DECINFO_RV32]=1;i_info[`E203_DECINFO_{group}_{op}]=1;i_valid=1;wbck_o_ready=0;#1;cycles=0;",
                              'while(!wbck_o_valid && cycles<160) begin @(negedge clk);cycles=cycles+1;end repeat(2) @(negedge clk);',
                              f'if(!wbck_o_valid || wbck_o_wdat!==32\'h{value&0xffffffff:x}) $fatal(1,"E203 case {count}: %h",wbck_o_wdat);',
                              'wbck_o_ready=1;@(negedge clk);i_valid=0;']
                    count+=1
        tb='`include "e203_defines.v"\nmodule tb;\n'+'\n'.join(declarations)+'''
always #5 clk=~clk;integer cycles;
ref_e203_exu_alu dut(.*);
initial begin
 i_rdwen=1;i_rdidx=1;oitf_empty=1;mdv_nob2b=1;cmt_o_ready=1;nonflush_cmt_ena=1;agu_icb_cmd_ready=1;
 repeat(5) @(negedge clk);rst_n=1;
'''+ '\n'.join(lines)+'\n$display("E203 PASS");$finish;end endmodule\n'
        (evidence/'testbench.sv').write_text(tb)
        run=execute([str(EDA/'verilator'),'--binary','--timing','--assert','-j','2','-Wno-fatal','--top-module','tb','--Mdir',str(work/'obj'),
                     *['-I'+str(source/p) for p in recipe['source']['include_dirs']],
                     *[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,120)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('E203 ALU test compilation failed')
        run=execute([str(work/'obj/Vtb')],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'E203 PASS' not in run.stdout:raise DatasetError('E203 shared ALU differs from independent integer oracle')
    return {'status':'PASS','cases':count,'seed':97173,'oracle':'Python integer ALU/multiply/divide, shared datapath and stalled writeback'}


def jpegls_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-jpegls-') as directory:
        work=Path(directory);shutil.copytree(source/'SIM/images',work/'images')
        tb=(source/'SIM/tb_jls_encoder.v').read_text().replace('`define NEAR            1','`define NEAR            0')
        tb=tb.replace('`define FILE_NO_FINAL   22','`define FILE_NO_FINAL   12').replace('8192*8192-1','1024*1024-1')
        tb=tb.replace(r'%s\\%s','%s/%s')
        (evidence/'testbench.sv').write_text(tb)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb_jls_encoder','-o','test.vvp',
                     *[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,120)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('JPEG-LS test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or '*** error' in run.stdout:raise DatasetError('JPEG-LS upstream simulation failed')
        # CharLS is independent of the RTL implementation and checks the complete
        # reconstructed image, including stream framing and adaptive contexts.
        script='''from pathlib import Path
from PIL import Image
import numpy as np
import imagecodecs
for i in range(1,13):
    expected=np.array(Image.open(f'images/test{i:03d}.pgm'))
    actual=imagecodecs.jpegls_decode(Path(f'test{i:03d}.jls').read_bytes())
    assert np.array_equal(actual,expected),(i,actual.shape,expected.shape)
print('JPEG-LS PASS')
'''
        (work/'check.py').write_text(script)
        python=Path(os.environ.get('NETX_OPEN_TEST_PYTHON','/tmp/netx-open-tests/bin/python'))
        run=execute([str(python),'check.py'],work,60);write_log(evidence/'roundtrip.log',run.stdout)
        if run.returncode:raise DatasetError('JPEG-LS disagrees with independent CharLS decoder')
        for p in work.glob('*.jls'):shutil.copyfile(p,evidence/p.name)
    return {'status':'PASS','cases':12,'oracle':'upstream test images decoded with CharLS, all pixels compared exactly','NEAR':0}


def cv32_alu_test(source,recipe,evidence):
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    lines=[];cases=0
    for width,mode in ((32,0),(16,2),(8,3)):
        mask=(1<<width)-1
        for _ in range(24):
            a,b=rng.getrandbits(32),rng.getrandbits(32)
            for op in ('ADD','SUB','AND','OR','XOR'):
                values={'ADD':lambda x,y:x+y,'SUB':lambda x,y:x-y,'AND':lambda x,y:x&y,'OR':lambda x,y:x|y,'XOR':lambda x,y:x^y}
                expected=sum((values[op]((a>>i)&mask,(b>>i)&mask)&mask)<<i for i in range(0,32,width))
                lines += [f"@(negedge clk);vector_mode_i=2'd{mode};operator_i=ALU_{op};operand_a_i=32'h{a:08x};operand_b_i=32'h{b:08x};#1;",
                          f'if(result_o!==32\'h{expected:08x}) $fatal(1,"SIMD case {cases}: %h",result_o);']
                cases+=1
    for a,b in [(0,0),(0,17),(1,0xffffffff),(7,100),(0xffffffff,0x12345678)]+[(rng.getrandbits(32),rng.getrandbits(32)) for _ in range(16)]:
        for op,expected in [('DIVU',b//a if a else 0xffffffff),('REMU',b%a if a else b)]:
            lines += [f"@(negedge clk);vector_mode_i=0;operator_i=ALU_{op};operand_a_i=32'h{a:08x};operand_b_i=32'h{b:08x};enable_i=1;ex_ready_i=0;@(negedge clk);enable_i=0;cycles=0;",
                      'while(!ready_o && cycles<80) begin @(negedge clk);cycles=cycles+1;end repeat(3) @(negedge clk);',
                      f'if(!ready_o || result_o!==32\'h{expected:08x}) $fatal(1,"division case {cases}: %h",result_o);',
                      'ex_ready_i=1;@(negedge clk);']
            cases+=1
    tb='''module tb;import cv32e40p_pkg::*;
reg clk=0,rst_n=0,enable_i=0,ex_ready_i=1;always #5 clk=~clk;
alu_opcode_e operator_i=ALU_ADD;reg [31:0] operand_a_i=0,operand_b_i=0,operand_c_i=0;
reg [1:0] vector_mode_i=0,imm_vec_ext_i=0,clpx_shift_i=0;
reg [4:0] bmask_a_i=0,bmask_b_i=0;reg is_clpx_i=0,is_subrot_i=0;
wire [31:0] result_o;wire comparison_result_o,ready_o;integer cycles;
cv32e40p_alu dut(.*);initial begin repeat(5) @(negedge clk);rst_n=1;
'''+ '\n'.join(lines)+'\n$display("CV32 ALU PASS");$finish;end endmodule\n'
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-cv32-alu-') as directory:
        work=Path(directory)
        run=execute([str(EDA/'verilator'),'--binary','--timing','-j','2','-Wno-fatal','--top-module','tb','--Mdir',str(work/'obj'),
                     *[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,180)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('CV32 ALU test compilation failed')
        run=execute([str(work/'obj/Vtb')],work,60);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'CV32 ALU PASS' not in run.stdout:raise DatasetError('CV32 ALU disagrees with integer/lane oracle')
    return {'status':'PASS','cases':cases,'seed':97173,'oracle':'Python integer arithmetic, 8/16/32-bit lanes and quotient/remainder including divide by zero'}


def bitonic_test(source,evidence):
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    vectors=[[0]*32,list(range(32)),list(range(31,-1,-1)),[2**64-1]*32]
    vectors += [[rng.getrandbits(64) for _ in range(32)] for _ in range(60)]
    packed=lambda values:sum(v<<(64*i) for i,v in enumerate(values))
    lines=[]
    for i,vector in enumerate(vectors+[[0]*32]*14):
        lines += [f"@(negedge clk);data_in=2048'h{packed(vector):0512x};@(posedge clk);#1;"]
        if i>=14:lines += [f"if(data_out!==2048'h{packed(sorted(vectors[i-14])):0512x}) $fatal(1,\"sort vector {i-14}\");"]
    tb='module tb;reg clk=0,rst=1;always #5 clk=~clk;reg [2047:0] data_in=0;wire [2047:0] data_out;bitonic_sorter dut(.*);initial begin repeat(5) @(negedge clk);rst=0;\n'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("BITONIC PASS");$finish;end endmodule\n')
    with tempfile.TemporaryDirectory(prefix='netx-bitonic-') as directory:
        work=Path(directory);generated=source/'netx_generated'
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-I'+str(generated),'-o','test.vvp',
                     str(generated/'bitonic.v'),str(generated/'comp_swap.v'),str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('bitonic test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,60);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'BITONIC PASS' not in run.stdout:raise DatasetError('bitonic disagrees with Python sorting oracle')
    return {'status':'PASS','cases':len(vectors),'seed':97173,'oracle':'Python unsigned sorting and full 15-cycle pipeline comparison'}


def gzip_test(source,evidence):
    import gzip
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    frames=[b'A',bytes(rng.randrange(256) for _ in range(257)),(b'abcdefgh'*2100)+bytes(range(256))]
    stimulus=b''.join(frames)
    (evidence/'stimulus.mem').write_text(''.join(f'{v:02x}\n' for v in stimulus))
    lines=[];offset=0
    for frame in frames:
        lines += [f'for(i={offset};i<{offset+len(frame)};i=i+1) begin',
                  f'i_tdata=mem[i];i_tlast=(i=={offset+len(frame)-1});i_tvalid=1;@(posedge clk);while(!i_tready) @(posedge clk);@(negedge clk);end',
                  'i_tvalid=0;i_tlast=0;repeat(3) @(negedge clk);']
        offset+=len(frame)
    tb=f'''module tb;
reg clk=0,rstn=0;always #5 clk=~clk;reg i_tvalid=0,i_tlast=0;reg [7:0] i_tdata=0;
wire i_tready,o_tvalid,o_tlast;wire [31:0] o_tdata;wire [3:0] o_tkeep;
integer cycle=0,finished=0,f=0,i,k;reg [255:0] filename;reg [7:0] mem[0:{len(stimulus)-1}];
wire o_tready=(cycle%7!=3 && cycle%7!=4);
// Match the synthesized configuration; Python checks every decompressed byte.
gzip_compressor_top #(.SIMULATION(0)) dut(.*);
always @(posedge clk) begin cycle<=cycle+1;
 if(cycle>2000000) $fatal(1,"gzip watchdog");
 if(rstn && o_tvalid && o_tready) begin
  if(f==0) begin $sformat(filename,"frame%0d.gz",finished);f=$fopen(filename,"wb");end
  for(k=0;k<4;k=k+1) if(o_tkeep[k]) $fwrite(f,"%c",o_tdata[8*k+:8]);
  if(o_tlast) begin $fclose(f);f=0;finished<=finished+1;end
 end
end
initial begin $readmemh("stimulus.mem",mem);repeat(5) @(negedge clk);rstn=1;
'''+ '\n'.join(lines)+f'\nwhile(finished<{len(frames)}) @(negedge clk);$display("GZIP PASS");$finish;end endmodule\n'
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-gzip-') as directory:
        work=Path(directory);shutil.copyfile(evidence/'stimulus.mem',work/'stimulus.mem')
        run=execute([str(EDA/'verilator'),'--binary','--timing','--assert','-j','2','-Wno-fatal',
                     '--top-module','tb','--Mdir',str(work/'obj'),
                     *[str(p) for p in (source/'RTL').glob('*.v')],str(evidence/'testbench.sv')],work,180)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('gzip test compilation failed')
        run=execute([str(work/'obj/Vtb')],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'GZIP PASS' not in run.stdout:raise DatasetError('gzip simulation failed')
        for i,expected in enumerate(frames):
            path=work/f'frame{i}.gz'
            if gzip.decompress(path.read_bytes())!=expected:raise DatasetError('gzip round trip differs from input bytes')
            shutil.copyfile(path,evidence/path.name)
    return {'status':'PASS','cases':len(frames),'input_bytes':len(stimulus),'seed':97173,'oracle':'Python gzip decompression and byte-exact input comparison, including a multi-block packet'}


def double_divider_test(source, evidence):
    """Use the author's native IEEE division oracle with bounded runtime vectors."""
    import random
    rng=random.Random(97173)
    special=[0,1,0x8000000000000000,0x0010000000000000,0x000fffffffffffff,
             0x3ff0000000000000,0xbff0000000000000,0x7fefffffffffffff,
             0x7ff0000000000000,0xfff0000000000000,0x7ff8000000000001]
    vectors=[(a,b) for a in special for b in special]+[(rng.getrandbits(64),rng.getrandbits(64)) for _ in range(512)]
    evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-double-divider-') as directory:
        work=Path(directory)
        native=(source/'double_divider/c_test/test.cpp').read_text()
        native=native.replace('while(1){','while(cin >> a >> b){').replace('cin >> a;','').replace('cin >> b;','')
        (work/'oracle.cpp').write_text(native)
        run=execute(['g++','-O2','-fno-strict-aliasing','oracle.cpp','-o','oracle'],work,60)
        if run.returncode:raise DatasetError('double divider native oracle compilation failed')
        run=subprocess.run([str(work/'oracle')],input=''.join(f'{a}\n{b}\n' for a,b in vectors),
                           capture_output=True,text=True,timeout=30,check=True)
        expected=[int(x) for x in run.stdout.split()]
        if len(expected)!=len(vectors):raise DatasetError('double divider native oracle omitted vectors')
        lines=[]
        for index,((a,b),z) in enumerate(zip(vectors,expected)):
            nan=(z>>52)&2047==2047 and z&((1<<52)-1)!=0
            condition="!(output_z[62:52]==11'h7ff && output_z[51:0]!=0)" if nan else f"output_z!==64'h{z:016x}"
            lines.extend([f"input_a=64'h{a:016x};input_a_stb=1;while(!input_a_ack) @(negedge clk);@(negedge clk);input_a_stb=0;",
                          f"input_b=64'h{b:016x};input_b_stb=1;while(!input_b_ack) @(negedge clk);@(negedge clk);input_b_stb=0;",
                          'while(!output_z_stb) @(negedge clk);repeat(3) @(negedge clk);',
                          f'if(!output_z_stb || {condition}) $fatal(1,"divider vector {index}: %h",output_z);',
                          'output_z_ack=1;@(negedge clk);output_z_ack=0;'])
        tb='''module tb;
reg clk=0,rst=1;always #5 clk=~clk;
reg [63:0] input_a=0,input_b=0;reg input_a_stb=0,input_b_stb=0,output_z_ack=0;
wire input_a_ack,input_b_ack,output_z_stb;wire [63:0] output_z;
double_divider dut(.*);
initial begin #10000000;$fatal(1,"divider test timeout");end
initial begin repeat(5) @(negedge clk);rst=0;
'''+ '\n'.join(lines)+'\n$display("DIVIDER PASS");$finish;end endmodule\n'
        (evidence/'testbench.sv').write_text(tb)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',
                     str(source/'double_divider/double_divider.v'),str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('double divider test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'DIVIDER PASS' not in run.stdout:raise DatasetError('double divider disagrees with native oracle')
    return {'status':'PASS','cases':len(vectors),'seed':97173,'oracle':'upstream native IEEE division, bit exact except NaN payloads'}


def tdma_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    tb='''module tb;reg clk=0,rst=1;always #5 clk=~clk;
reg [95:0] input_ts_96=0;reg input_ts_step=0,enable=0;
reg [79:0] input_schedule_start=0,input_schedule_period=0,input_timeslot_period=0,input_active_period=0;
reg input_schedule_start_valid=0,input_schedule_period_valid=0,input_timeslot_period_valid=0,input_active_period_valid=0;
wire locked,error,schedule_start,timeslot_start,timeslot_end,timeslot_active;wire [7:0] timeslot_index;
tdma_scheduler #(.INDEX_WIDTH(8)) dut(.*);
integer epoch,i,starts,ends,schedules,position,index_expected;
reg [63:0] base,time_ns,schedule_time;
function [79:0] timestamp80(input [63:0] t);reg [47:0] sec;reg [31:0] ns;begin sec=t/1000000000;ns=t%1000000000;timestamp80={sec,ns};end endfunction
initial begin
for(epoch=0;epoch<2;epoch=epoch+1) begin
 rst=1;enable=0;repeat(4) @(negedge clk);rst=0;
 base=epoch==0 ? 64'd0 : 64'd999995000;schedule_time=base+1000;
 input_schedule_start=timestamp80(schedule_time);input_schedule_period=2000;
 input_timeslot_period=400;input_active_period=300;
 input_schedule_start_valid=1;input_schedule_period_valid=1;input_timeslot_period_valid=1;input_active_period_valid=1;
 input_ts_96={timestamp80(base),16'd0};@(negedge clk);
 input_schedule_start_valid=0;input_schedule_period_valid=0;input_timeslot_period_valid=0;input_active_period_valid=0;enable=1;
 starts=0;ends=0;schedules=0;
 for(i=0;i<15000;i=i+1) begin
  time_ns=base+i;input_ts_96={timestamp80(time_ns),16'd0};@(negedge clk);
  if(i>5000) begin
   if(!locked || error) $fatal(1,"TDMA lock lost");
   position=(time_ns-schedule_time)%400;index_expected=((time_ns-schedule_time)/400)%5;
   if(timeslot_start) begin
    if(position>6 || timeslot_index!=index_expected || !timeslot_active) $fatal(1,"TDMA slot start phase/index");
    starts=starts+1;
   end
   if(schedule_start) begin
    if((time_ns-schedule_time)%2000>6 || timeslot_index!=0 || !timeslot_start) $fatal(1,"TDMA schedule phase");
    schedules=schedules+1;
   end
   if(timeslot_end) begin
    if(position<300 || position>306 || timeslot_active) $fatal(1,"TDMA active-end phase");
    ends=ends+1;
   end
   if(position>6 && position<300 && !timeslot_active) $fatal(1,"TDMA missing active window");
   if(position>306 && timeslot_active) $fatal(1,"TDMA overlong active window");
  end
 end
 if(starts<20 || ends<20 || schedules<4) $fatal(1,"TDMA missing intervals");
end
$display("TDMA PASS");$finish;end endmodule
'''
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-tdma-') as directory:
        work=Path(directory)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',*[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,90)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('TDMA interval test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,90);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'TDMA PASS' not in run.stdout:raise DatasetError('TDMA schedule disagrees with independent interval oracle: '+run.stdout[-300:])
    return {'status':'PASS','cycles':30000,'oracle':'Independent periodic intervals, slot indices, active windows and seconds rollover; fixed six-cycle output-latency bound'}


def koios_reduction_test(source,recipe,evidence):
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    stage=[[0]*(64>>i) for i in range(7)];total=0;lines=[]
    for cycle in range(300):
        mode=cycle//30%3 if cycle<180 else rng.randrange(4)
        reset=cycle in [0,80,170,212]
        values=[rng.getrandbits(16) for _ in range(128)]
        operation=lambda a,b: ((a+b)&0xfffff) if mode==0 else max(a,b) if mode==1 else min(a,b)
        total=0 if reset else operation(total,stage[-1][0])
        inputs=[values]+stage[:-1]
        stage=[[0]*len(old) if reset else [operation(data[j],data[j+1]) for j in range(0,len(data),2)] for old,data in zip(stage,inputs)]
        packed=sum(value<<(16*i) for i,value in enumerate(values))
        lines.append(f"reset={int(reset)};mode=2'd{mode};inp=2048'h{packed:x};@(negedge clk);if(outp!==20'h{total:x}) $fatal(1,\"Koios reduction cycle {cycle} got %h\",outp);")
    ports=','.join(f'.inp{i}(inp[{16*i}+:16])' for i in range(128))
    tb='module tb;reg clk=0,reset=1;always #5 clk=~clk;reg [1:0] mode=0;reg [2047:0] inp=0;wire [19:0] outp;reduction_unit dut(.clk(clk),.reset(reset),.mode(mode),.outp(outp),'+ports+');initial begin @(negedge clk);\n'
    (evidence/'testbench.sv').write_text(tb+'\n'.join(lines)+'\n$display("KOIOS PASS");$finish;end endmodule\n')
    with tempfile.TemporaryDirectory(prefix='netx-koios-') as directory:
        work=Path(directory)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',*[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,90)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('Koios reduction test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,90);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'KOIOS PASS' not in run.stdout:raise DatasetError('Koios reduction disagrees with independent staged reduction: '+run.stdout[-300:])
    return {'status':'PASS','cases':300,'seed':97173,'oracle':'Python staged modular sum/min/max with live mode changes and feedback accumulation'}


def freecores_fpu_test(source,recipe,evidence):
    import ctypes
    import random
    evidence.mkdir(parents=True,exist_ok=True);soft=acquire(source.parents[1],'softfloat');rng=random.Random(97173)
    with tempfile.TemporaryDirectory(prefix='netx-fpu-oracle-') as directory:
        work=Path(directory);shutil.copytree(soft,work/'softfloat');build=work/'softfloat/build/Linux-x86_64-GCC'
        run=execute(['make','-j4','COMPILE_C=gcc -c -fPIC -O2 -DSOFTFLOAT_FAST_INT64 -DSOFTFLOAT_ROUND_ODD -DINLINE_LEVEL=5 -DSOFTFLOAT_FAST_DIV32TO16 -DSOFTFLOAT_FAST_DIV64TO32 -I. -I../../source/8086-SSE -I../../source/include'],build,180)
        write_log(evidence/'oracle-build.log',run.stdout)
        if run.returncode:raise DatasetError('SoftFloat compilation failed')
        (work/'oracle.c').write_text('''#include "softfloat.h"
uint64_t oracle(uint32_t a,uint32_t b,int op,int mode){
float32_t x={a},y={b},z;softfloat_roundingMode=mode;softfloat_detectTininess=softfloat_tininess_afterRounding;softfloat_exceptionFlags=0;
switch(op){case 0:z=f32_add(x,y);break;case 1:z=f32_sub(x,y);break;case 2:z=f32_mul(x,y);break;case 3:z=f32_div(x,y);break;case 4:z=i32_to_f32((int32_t)a);break;default:z.v=f32_to_i32(x,mode,1);break;}
return z.v|((uint64_t)softfloat_exceptionFlags<<32);}
''')
        run=execute(['gcc','-shared','-fPIC','-I'+str(soft/'source/include'),str(work/'oracle.c'),str(build/'softfloat.a'),'-o',str(work/'oracle.so')],work,60)
        if run.returncode:raise DatasetError('FPU oracle linking failed')
        fn=ctypes.CDLL(str(work/'oracle.so')).oracle;fn.argtypes=[ctypes.c_uint32]*2+[ctypes.c_int]*2;fn.restype=ctypes.c_uint64
        edges=[0,0x80000000,1,0x800000,0x3f800000,0xbf800000,0x7f7fffff,0x7f800000,0xff800000,0x7fc00000,0x7f800001]
        vectors=[(a,b,op,mode) for a in edges for b in edges for op in range(4) for mode in range(4)]
        vectors += [(rng.getrandbits(32),rng.getrandbits(32),i%6,i%4) for i in range(600)]
        lines=[]
        for i,(a,b,op,mode) in enumerate(vectors):
            value=fn(a,b,op,[0,1,3,2][mode]);v=value&0xffffffff;flags=value>>32
            comparison="(result[30:23]==8'hff && result[22:0]!=0)" if op!=5 and v&0x7fffffff>0x7f800000 else f"result===32'h{v:08x}"
            lines.append(f"a=32'h{a:x};b=32'h{b:x};op=3'd{op};rmode=2'd{mode};in_valid=1;repeat(4) @(negedge clk);if(!out_valid || !({comparison})) $fatal(1,\"FPU vector {i} got %h expected {v:08x}\",result);")
            # Old FPU reports invalid via NaN class flags; the remaining flags
            # have direct standard meanings and are compared independently.
            wanted=((flags&1)!=0)<<4 | ((flags&4)!=0)<<3 | ((flags&2)!=0)<<2 | ((flags&8)!=0)
            lines.append(f"if((status&8'h1d)!==8'h{wanted:02x}) $fatal(1,\"FPU flags {i}: %h\",status);")
        tb='''module tb;reg clk=0,rst=1,in_valid=0;reg [1:0] rmode=0;reg [2:0] op=0;reg [31:0] a=0,b=0;wire out_valid;wire [31:0] result;wire [7:0] status;
always #5 clk=~clk;fpu_pipeline dut(.*);initial begin repeat(5) @(negedge clk);rst=0;
'''+ '\n'.join(lines)+'''\nrst=1;@(negedge clk);if(out_valid || result!=0 || status!=0) $fatal(1,"FPU reset");$display("FPU PASS");$finish;end endmodule\n'''
        (evidence/'testbench.sv').write_text(tb)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',*[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,90)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('FPU test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'FPU PASS' not in run.stdout:raise DatasetError('FPU SoftFloat oracle mismatch: '+run.stdout[-400:])
    return {'status':'PASS','cases':len(vectors),'seed':97173,'oracle':'Berkeley SoftFloat arithmetic, rounding and exception flags'}


def hazard3_test(source,recipe,evidence):
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    program=[0x00010537];expected=[]
    def load(reg,value):
        value &= 0xffffffff
        program.extend([(((value+0x800)>>12)&0xfffff)<<12 | reg<<7 | 0x37,
                        (value&0xfff)<<20 | reg<<15 | reg<<7 | 0x13])
    def signed(x):return x if x<0x80000000 else x-0x100000000
    def record(value):
        program.append(3<<20|10<<15|2<<12|0x23);expected.append(value&0xffffffff)
    for i in range(288):
        a=rng.getrandbits(32);b=rng.choice([0,1,0xffffffff,0x80000000,rng.getrandbits(32)])
        load(1,a);load(2,b);op=i%16
        if op<8:
            f7=0;f3=op
            value=[a+b,a<<(b&31),int(signed(a)<signed(b)),int(a<b),a^b,a>>(b&31),a|b,a&b][op]
        else:
            f7=1;f3=op-8;sa,sb=signed(a),signed(b)
            q=-1 if b==0 else abs(sa)//abs(sb)*(-1 if (sa<0)!=(sb<0) else 1)
            value=[a*b,(sa*sb)>>32,(sa*b)>>32,(a*b)>>32,q,0xffffffff if b==0 else a//b,
                   sa if b==0 else sa-q*sb,a if b==0 else a%b][f3]
        program.append(f7<<25|2<<20|1<<15|f3<<12|3<<7|0x33);record(value)
    # Loads, a taken branch, and compressed NOP instruction alignment.
    program += [0x00052183,0x00318463,0x0000006f,0x00010001,0x00352023,0x0000006f]
    expected.append(expected[-1])
    rom='\n'.join(f"32'd{4*i}:hrdata=32'h{x:08x};" for i,x in enumerate(program))
    want='\n'.join(f"{i}:if(hwdata!==32'h{x:08x}) $fatal(1,\"Hazard3 result {i}: %h\",hwdata);" for i,x in enumerate(expected))
    params=','.join(f'.{k}({v})' for k,v in recipe['source']['parameters'].items())
    tb='''module tb;reg clk=0,rst_n=0;always #5 clk=~clk;
integer cycle=0,stores=0;reg pending=0,write_pending=0;reg [31:0] address_pending=0,last_data=0;
wire [31:0] haddr,hwdata;reg [31:0] hrdata;wire [1:0] htrans;wire hwrite;wire [2:0] hsize;
wire hready=cycle%9!=3 && cycle%9!=4;
hazard3_single_clock #('''+params+''') dut(.clk(clk),.rst_n(rst_n),.pwrup_ack(1'b1),.unblock_in(1'b0),
.haddr(haddr),.hwrite(hwrite),.htrans(htrans),.hsize(hsize),.hwdata(hwdata),.hrdata(hrdata),
.hready(hready),.hresp(1'b0),.hexokay(1'b1),.fence_rdy(1'b1),
.dbg_req_halt(1'b0),.dbg_req_halt_on_reset(1'b0),.dbg_req_resume(1'b0),.dbg_data0_rdata(32'd0),
.dbg_instr_data(32'd0),.dbg_instr_data_vld(1'b0),.dbg_sbus_addr(32'd0),.dbg_sbus_write(1'b0),
.dbg_sbus_size(2'd2),.dbg_sbus_vld(1'b0),.dbg_sbus_wdata(32'd0),.mhartid_val(32'd0),.eco_version(4'd0),
.irq(16'd0),.soft_irq(1'b0),.timer_irq(1'b0));
always @* begin hrdata=32'h0000006f;if(address_pending==32'h10000) hrdata=last_data;
else case(address_pending & 32'hfffffffc)
'''+rom+'''
endcase end
always @(posedge clk) begin
 cycle<=cycle+1;
 if(!rst_n) begin pending<=0;write_pending<=0;end
 else if(hready) begin
  if(pending && write_pending) begin
   if(address_pending!=32'h10000) $fatal(1,"Unexpected store address");
   case(stores)
'''+want+'''
   default:$fatal(1,"Extra store");endcase
   last_data<=hwdata;stores<=stores+1;
  end
  pending<=htrans[1];write_pending<=hwrite;address_pending<=haddr;
 end
end
initial begin repeat(5) @(negedge clk);rst_n=1;
'''+f'while(stores<{len(expected)} && cycle<200000) @(negedge clk);if(stores!={len(expected)}) $fatal(1,"Hazard3 timeout %d",stores);'+'''
$display("HAZARD3 PASS");$finish;end endmodule
'''
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-hazard3-') as directory:
        work=Path(directory)
        args=[str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp']
        args+=['-I'+str(source/p) for p in recipe['source']['include_dirs']]
        args+=[str(source/p) for p in recipe['source']['verilog_files']]+[str(evidence/'testbench.sv')]
        run=execute(args,work,180);write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('Hazard3 ISA test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'HAZARD3 PASS' not in run.stdout:raise DatasetError('Hazard3 independent ISA test failed: '+run.stdout[-300:])
    return {'status':'PASS','cases':len(expected),'seed':97173,'oracle':'Python RV32IM arithmetic plus taken branch, load, compressed NOPs and stalled AHB transfers'}


def axisrle_test(source,recipe,evidence):
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    values=[]
    for i in range(100):
        values += [rng.randrange(1024)]*rng.choice([1,2,3,20,70,2100])
    # Change the final value repeatedly to flush complete preceding runs. The
    # last pipeline items may remain buffered because this interface has no EOF.
    checked=len(values);values+=list(range(100))
    stim='\n'.join(f"expected[{i}]=11'd{x};" for i,x in enumerate(values))
    tb='''module tb;reg clk=0,rst_n=0;always #5 clk=~clk;
reg iv=0,ordy=0;reg [10:0] data=0;wire ir,ov;wire [11:0] out;wire trigger;
integer sent=0,received=0,cycle=0,j,count;reg [10:0] last=0;
reg [10:0] expected [0:'''+str(len(values)-1)+'''];
axisrle #(.C_AXIS_DATA_WIDTH(12)) dut(.S_AXI_ACLK(clk),.S_AXI_ARESETN(rst_n),
.S_AXIS_TVALID(iv),.S_AXIS_TREADY(ir),.S_AXIS_TDATA(data),.M_AXIS_TVALID(ov),.M_AXIS_TREADY(ordy),
.M_AXIS_TDATA(out),.i_trigger(sent==100),.i_encode(sent%31!=3),.o_trigger(trigger));
always @(posedge clk) if(rst_n) begin
 cycle=cycle+1;
 if(iv && ir) sent=sent+1;
 if(ov && ordy) begin
  count=out[11] ? out[10:0]+1 : 1;
  if(!out[11]) last=out[10:0];
  for(j=0;j<count;j=j+1) begin
   if(received>='''+str(len(values))+''' || last!==expected[received]) $fatal(1,"RLE decode mismatch at %d got %d",received,last);
   received=received+1;
  end
 end
end
initial begin
'''+stim+'''
repeat(4) @(negedge clk);rst_n=1;
while(cycle<200000 && received<'''+str(checked)+''') begin
 ordy=cycle%13!=2 && cycle%13!=3;
 iv=sent<'''+str(len(values))+''' && cycle%11!=1;
 data=expected[sent<'''+str(len(values))+''' ? sent : 0];
 @(negedge clk);
end
if(received<'''+str(checked)+''') $fatal(1,"RLE stream timeout");
$display("RLE PASS");$finish;end endmodule
'''
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-rle-') as directory:
        work=Path(directory)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',*[str(source/f) for f in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,90)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('RLE test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,90);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'RLE PASS' not in run.stdout:raise DatasetError('RLE independent decoder failed: '+run.stdout[-300:])
    return {'status':'PASS','samples':checked,'seed':97173,'oracle':'Independent literal/repetition decoder, changing encode/trigger and stream stalls'}


def des3_test(source,recipe,evidence):
    evidence.mkdir(parents=True,exist_ok=True)
    rows=re.findall(r'x\[\d+\]=320\'h([0-9a-fA-F_]+);',(source/'bench/verilog/des3_test_ao.v').read_text())
    if len(rows)!=10:raise DatasetError('DES3 known-answer set changed')
    strip_parity=lambda value:sum(((value>>(8*i+1))&127)<<(7*i) for i in range(8))
    lines=[]
    for mode in (0,1):
        for i,row in enumerate(rows):
            k1,k2,k3,plain,cipher=[int(word,16) for word in row.split('_')]
            value,answer=(plain,cipher) if mode==0 else (cipher,plain)
            lines.append(f"while(!in_ready) @(negedge clk);key1=56'h{strip_parity(k1):014x};key2=56'h{strip_parity(k2):014x};key3=56'h{strip_parity(k3):014x};block_in=64'h{value:016x};decrypt={mode};start=1;@(negedge clk);start=0;cycles=0;")
            lines.append('while(!out_valid && cycles<60) begin @(negedge clk);cycles=cycles+1;end')
            lines.append(f"if(!out_valid || result!==64'h{answer:016x}) $fatal(1,\"DES3 vector {mode}/{i}: %h\",result);")
            lines.append('repeat(3) begin @(negedge clk);if(!out_valid || in_ready) $fatal(1,"response hold");end out_ready=1;@(negedge clk);out_ready=0;')
    tb='''module tb;reg clk=0,rst=1,start=0,decrypt=0,out_ready=0;reg [63:0] block_in=0;
reg [55:0] key1=0,key2=0,key3=0;wire in_ready,out_valid;wire [63:0] result;integer cycles;
always #5 clk=~clk;des3_transaction dut(.*);
initial begin repeat(3) @(negedge clk);rst=0;
'''+ '\n'.join(lines)+'\n$display("DES3 PASS");$finish;end endmodule\n'
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-des3-') as temporary:
        work=Path(temporary)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',
                     *[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('DES3 functional test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'DES3 PASS' not in run.stdout:raise DatasetError('DES3 differs from upstream known answers')
    return {'status':'PASS','cases':20,'oracle':'ten upstream EDE known answers in both directions, 48-round completion and held response'}


def arlet6502_test(source,recipe,evidence):
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    program=[0xd8,0xa2,0xff,0x9a];expected=[]
    def store(value):
        address=0x200+len(expected);program.extend([0x8d,address&255,address>>8]);expected.append(value&255)
    for i in range(32):
        a,b=rng.randrange(256),rng.randrange(256)
        for op,value,carry in [(0x69,a+b,0),(0xe9,a-b,1),(0x49,a^b,0),(0x29,a&b,0),(0x09,a|b,0)]:
            program.extend([0x38 if carry else 0x18,0xa9,a,op,b]);store(value)
        for op,value,carry in [(0x0a,a<<1,0),(0x4a,a>>1,0),(0x2a,a<<1,0),(0x6a,(a>>1)|128,1)]:
            program.extend([0x38 if carry else 0x18,0xa9,a,op]);store(value)
        program.extend([0xa9,a,0x48,0xa9,0,0x68]);store(a)
        program.extend([0xa9,b,0x85,0x20,0xa9,0,0xa5,0x20]);store(b)
        program.extend([0xa2,a,0xe8,0x8a]);store(a+1)
    address=0xf000+len(program);program.extend([0x4c,address&255,address>>8])
    if len(program)>4090:raise DatasetError('6502 fixture overlaps reset vectors')
    lines=[f"mem[16'h{0xf000+i:04x}]=8'h{v:02x};" for i,v in enumerate(program)]
    lines += [f"expected[{i}]=8'h{v:02x};" for i,v in enumerate(expected)]
    tb='''module tb;
reg clk=0,reset=1,IRQ=0,NMI=0,RDY=1;reg [7:0] DI=0;
wire [15:0] AB;wire [7:0] DO;wire WE;reg [7:0] mem[0:65535];
reg [7:0] expected[0:511];integer i,cycle=0,count=0;
always #5 clk=~clk;cpu dut(.*);
always @(negedge clk) if(!reset) RDY=(cycle%11!=3 && cycle%11!=4);
always @(posedge clk) begin
cycle=cycle+1;
if(RDY) begin
  DI<=mem[AB];
  if(WE && !reset) begin
    mem[AB]<=DO;
    if(AB>=16'h0200 && AB<16'h0400) begin
      if(AB!==16'h0200+count || DO!==expected[count]) $fatal(1,"6502 store %0d address %h value %h expected %h",count,AB,DO,expected[count]);
      count=count+1;
'''+f'      if(count=={len(expected)}) begin $display("6502 ISA PASS");$finish;end\n'+'''
    end
  end
end
if(cycle>100000) $fatal(1,"6502 timeout count %0d",count);
end
initial begin
for(i=0;i<65536;i=i+1) mem[i]=0;
mem[16'hfffc]=0;mem[16'hfffd]=8'hf0;
'''+ '\n'.join(lines)+'\nrepeat(6) @(negedge clk);reset=0;end endmodule\n'
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-6502-') as temporary:
        work=Path(temporary)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',
                     *[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('6502 independent ISA test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or '6502 ISA PASS' not in run.stdout:raise DatasetError('6502 differs from independent ISA/store oracle')
    return {'status':'PASS','cases':len(expected),'seed':97173,
            'oracle':'Python byte arithmetic, shifts, logic, stack/zero-page/index operations; synchronous memory and RDY stalls'}


def neorv32_source(root):
    """Lower one complete VHDL CPU, with runtime instruction/data bus inputs."""
    import random
    directory=root/'netx_generated/cpu';directory.mkdir(parents=True,exist_ok=True)
    evidence=directory/'validation';evidence.mkdir(exist_ok=True)
    features=['RISCV_ISA_C','RISCV_ISA_M','RISCV_ISA_U','RISCV_ISA_Zba','RISCV_ISA_Zbb','RISCV_ISA_Zbs','RISCV_ISA_Zicntr']
    rng=random.Random(97173);program=[0x00004537];expected=[]
    def load(register,value):
        low=value&4095;low=low-4096 if low&2048 else low
        program.extend([((value-low)&0xfffff000)|(register<<7)|0x37,
                        ((low&4095)<<20)|(register<<15)|(register<<7)|0x13])
    signed=lambda v:v-(1<<32) if v>>31 else v
    for i in range(24):
        a,b=rng.getrandbits(32),rng.getrandbits(32);load(1,a);load(2,b);sa,sb=signed(a),signed(b)
        quotient=(abs(sa)//abs(sb))*(-1 if (sa<0)!=(sb<0) else 1)
        ops=[(0,0,a+b),(32,0,a-b),(0,4,a^b),(0,6,a|b),(0,7,a&b),
             (0,1,a<<(b&31)),(0,5,a>>(b&31)),(32,5,sa>>(b&31)),(0,2,int(sa<sb)),(0,3,int(a<b)),
             (1,0,a*b),(1,1,(sa*sb)>>32),(1,3,(a*b)>>32),(1,4,quotient),(1,5,a//b),
             (1,6,sa-quotient*sb),(1,7,a%b)]
        for f7,f3,value in ops:
            program.append((f7<<25)|(2<<20)|(1<<15)|(f3<<12)|(3<<7)|0x33)
            offset=4*len(expected)
            program.append(((offset>>5)<<25)|(3<<20)|(10<<15)|(2<<12)|((offset&31)<<7)|0x23)
            expected.append(value&0xffffffff)
    program.append(0x0000006f)
    words=lambda values:',\n'.join(f'{i}=>x"{v:08x}"' for i,v in enumerate(values))
    tb='''library ieee;use ieee.std_logic_1164.all;use ieee.numeric_std.all;
library neorv32;use neorv32.neorv32_package.all;
entity hard_cpu_tb is end;
architecture tb of hard_cpu_tb is
signal clk:std_ulogic:='0';signal rstn:std_ulogic:='0';
signal iq,dq:bus_req_t;signal ir,dr:bus_rsp_t:=rsp_terminate_c;
type words_t is array(natural range <>) of std_ulogic_vector(31 downto 0);
constant rom:words_t:=(
'''+words(program)+');\nconstant expected:words_t:=(\n'+words(expected)+''');
begin
clk<=not clk after 5 ns;rstn<='1' after 40 ns;
dut:entity neorv32.neorv32_cpu generic map (
'''+','.join(f'{f}=>true' for f in features)+''') port map(
clk_i=>clk,rstn_i=>rstn,mtime_i=>(others=>'0'),trace_o=>open,sleep_o=>open,
msi_i=>'0',mei_i=>'0',mti_i=>'0',firq_i=>(others=>'0'),dbi_i=>'0',
ifence_o=>open,ibus_req_o=>iq,ibus_rsp_i=>ir,dfence_o=>open,dbus_req_o=>dq,dbus_rsp_i=>dr);
process(clk)
variable ip,dp:boolean:=false;variable idelay,ddelay:natural:=0;
variable address:natural:=0;variable count,cycle:natural:=0;
begin if rising_edge(clk) then
  ir<=rsp_terminate_c;dr<=rsp_terminate_c;cycle:=cycle+1;
  if rstn='1' then
    if ip then
      if idelay=0 then ir.ack<='1';ir.data<=rom(address);ip:=false;
      else idelay:=idelay-1;end if;
    elsif iq.stb='1' then
      address:=to_integer(unsigned(iq.addr))/4;
      assert address<rom'length report "fetch outside test program" severity failure;
      ip:=true;idelay:=cycle mod 3;
    end if;
    if dp then
      if ddelay=0 then dr.ack<='1';dp:=false;else ddelay:=ddelay-1;end if;
    elsif dq.stb='1' then
      assert dq.rw='1' and dq.ben="1111" report "unexpected load or byte mask" severity failure;
      assert to_integer(unsigned(dq.addr))=16384+4*count report "store address/order" severity failure;
      assert dq.data=expected(count) report "arithmetic result " & integer'image(count) severity failure;
      count:=count+1;dp:=true;ddelay:=cycle mod 5;
      if count=expected'length then report "NEORV32 ISA PASS";std.env.finish;end if;
    end if;
  end if;
  assert cycle<200000 report "CPU test timeout" severity failure;
end if;end process;
end;
'''
    (evidence/'testbench.vhd').write_text(tb);shutil.copyfile(root/'LICENSE',directory/'LICENSE')
    files=sorted((root/'rtl/core').glob('*.vhd'))
    ghdl=str(EDA/'ghdl')
    with tempfile.TemporaryDirectory(prefix='netx-neorv32-') as temporary:
        work=Path(temporary)
        run=execute([ghdl,'-i','--std=08','--work=neorv32',*[str(p) for p in files],str(evidence/'testbench.vhd')],work,60)
        write_log(evidence/'import.log',run.stdout)
        if run.returncode:raise DatasetError('NEORV32 GHDL import failed')
        run=execute([ghdl,'-m','--std=08','--work=neorv32','hard_cpu_tb'],work,180);write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('NEORV32 independent ISA test compilation failed')
        run=execute([ghdl,'-r','--std=08','--work=neorv32','hard_cpu_tb','--assert-level=error','--ieee-asserts=disable'],work,180)
        write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'NEORV32 ISA PASS' not in run.stdout:raise DatasetError('NEORV32 failed independent arithmetic/store oracle')
        argv=[ghdl,'--synth','--std=08','--work=neorv32','--out=verilog','--no-formal',*['-g'+f+'=true' for f in features],'neorv32_cpu']
        # Synthesis stdout is the actual RTL, not a log subject to truncation.
        with (directory/'neorv32_cpu.v').open('w') as output:
            result=subprocess.run(argv,cwd=work,stdout=output,stderr=subprocess.PIPE,text=True,timeout=300)
        write_log(evidence/'synthesis.log',' '.join(argv)+'\n'+result.stderr)
        if result.returncode:raise DatasetError('NEORV32 VHDL-to-Verilog synthesis failed')
        version=execute([ghdl,'--version'],work,20).stdout.splitlines()[0]
    return directory,{'status':'PASS','oracle':'Python integer ISA results and ordered stores through independently stalled instruction/data buses',
                      'cases':len(expected),'seed':97173,'features':features,'ghdl':version}


def qflexpress_test(source,recipe,evidence):
    import random
    evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-qflexpress-') as temporary:
        work=Path(temporary);shutil.copytree(source/'bench/cpp',work/'tb')
        header=work/'tb/flashsim.h'
        header.write_text(header.read_text().replace('#include "regdefs.h"','#include <cstdint>'))
        fixture=work/'tb/qflexpress_tb.cpp'
        text=fixture.read_text().replace('tb->opentrace("qflexpress.vcd");','')
        text=text.replace('"/dev/urandom"','"flash.bin"').replace('m_flash->debug(true);','m_flash->debug(false);')
        fixture.write_text(text);(work/'flash.bin').write_bytes(random.Random(97173).randbytes(1<<24))
        args=[str(EDA/'verilator'),'--cc','--exe','--build','--trace','-j','4','-Wno-fatal',
              '--top-module','qflexpress','-GNDUMMY=8','--Mdir',str(work/'obj'),str(source/recipe['source']['verilog_files'][0]),
              str(fixture),str(work/'tb/flashsim.cpp'),str(work/'tb/byteswap.cpp'),'-CFLAGS','-I'+str(work/'tb')]
        run=execute(args,work,180);write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('QSPI upstream test compilation failed')
        run=execute([str(work/'obj/Vqflexpress')],work,180);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'SUCCESS!!' not in run.stdout:raise DatasetError('QSPI upstream flash-model regression failed')
    return {'status':'PASS','seed':97173,'oracle':'upstream C++ flash model; reads, pipelining, configuration, programming and erase; seeded 16-MiB flash'}


def omsp_timer_test(source,recipe,evidence):
    import random
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True);lines=[];cases=0
    for mode in (0,1,2,3):
        for divider in range(4):
            for top in (3,31,255):
                lines.append(f'reset_timer;wr(15\'h172,16\'d{top});wr(15\'h160,16\'h{0x200+(divider<<6)+(mode<<4):04x});per_en=1;per_addr=14\'hb8;')
                phase=0;clock_count=0
                for k in range(100):
                    enable=rng.randrange(2);freeze=rng.randrange(5)==0
                    clock_count+=enable
                    advance=clock_count==(1<<divider)
                    if advance:clock_count=0
                    if advance and not freeze:phase+=1
                    value=0 if mode==0 else phase%(top+1) if mode==1 else phase&65535 if mode==2 else top-abs(top-phase%(2*top))
                    lines.append(f'smclk_en={enable};dbg_freeze={int(freeze)};@(negedge mclk);#1;if(per_dout!==16\'d{value}) $fatal(1,"timer case {cases}: %d",per_dout);')
                    cases+=1
    # External rising-edge capture while the timer is stopped has an exact,
    # latency-independent oracle once the synchronizer has settled.
    for v in (0,1,0x1234,0x8000,0xffff):
        lines.append(f'reset_timer;wr(15\'h170,16\'h{v:04x});wr(15\'h164,16\'h4100);ta_cci1a=1;repeat(8) @(negedge mclk);per_en=1;per_addr=14\'hba;#1;if(per_dout!==16\'h{v:04x}) $fatal(1,"capture mismatch");')
    tb='''module tb;
reg mclk=0,puc_rst=0,aclk_en=0,smclk_en=0,dbg_freeze=0,inclk=0,irq_ta0_acc=0;
reg per_en=0;reg [13:0] per_addr=0;reg [15:0] per_din=0;reg [1:0] per_we=0;
reg ta_cci0a=0,ta_cci0b=0,ta_cci1a=0,ta_cci1b=0,ta_cci2a=0,ta_cci2b=0,taclk=0;
wire [15:0] per_dout;wire irq_ta0,irq_ta1,ta_out0,ta_out0_en,ta_out1,ta_out1_en,ta_out2,ta_out2_en;
always #5 mclk=~mclk;omsp_timerA dut(.*);
task reset_timer;begin
@(negedge mclk);puc_rst=1;per_en=0;per_we=0;smclk_en=0;dbg_freeze=0;ta_cci1a=0;
repeat(3) @(negedge mclk);puc_rst=0;
end endtask
task wr(input [14:0] addr,input [15:0] value);begin
per_en=1;per_addr=addr>>1;per_we=3;per_din=value;@(negedge mclk);per_en=0;per_we=0;
end endtask
initial begin
'''+ '\n'.join(lines)+'\n$display("TIMER PASS");$finish;end endmodule\n'
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-omsp-timer-') as temporary:
        work=Path(temporary)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',
                     *['-I'+str(source/p) for p in recipe['source']['include_dirs']],
                     *[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('Timer independent test compilation failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'TIMER PASS' not in run.stdout:raise DatasetError('Timer counter/capture differs from mathematical oracle')
    return {'status':'PASS','counter_cycles':cases,'captures':5,'seed':97173,
            'oracle':'mathematical modulo/triangular counter, all modes/prescalers with enable/freeze, fixed-value edge capture'}


def ascon_test(source,recipe,evidence):
    import xml.etree.ElementTree as ET
    evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-ascon-') as temporary:
        work=Path(temporary);shutil.copytree(source/'rtl',work/'rtl')
        shutil.copyfile(source/recipe['source']['verilog_files'][0],work/'rtl/ascon_core.sv')
        for name in ('Makefile','ascon.py'):shutil.copyfile(source/name,work/name)
        fixture=(source/'test.py').read_text().replace('VERBOSE = 1','VERBOSE = 0')
        fixture=fixture.replace('RUNS = range(0, 10)','RUNS = [0,1,2,3,7,8,9,15,16,17,32,65]')
        fixture=fixture.replace('STALL_INPUT = 0','STALL_INPUT = 1').replace('STALL_OUTPUT = 0','STALL_OUTPUT = 1')
        fixture=fixture.replace('random.seed(31415)','random.seed(97173)')
        fixture=fixture.replace('await cycle_task.complete','await cycle_task').replace('test_enc.func(dut)','test_enc._func(dut)').replace('test_dec.func(dut)','test_dec._func(dut)')
        (evidence/'test.py').write_text(fixture);(work/'test.py').write_text(fixture)
        argv=['env','PATH=/tmp/netx-open-tests/bin:'+str(EDA)+':/usr/bin:/bin',
              'make','-s','SIM=verilator','VARIANT=V3']
        run=execute(argv,work,600);write_log(evidence/'simulation.log',run.stdout)
        report=work/'results.xml'
        if not report.exists():raise DatasetError('Ascon test did not produce results')
        shutil.copyfile(report,evidence/'results.xml');root=ET.parse(report).getroot()
        tests=root.findall('.//testcase')
        if run.returncode or len(tests)<5 or root.findall('.//failure') or root.findall('.//error'):
            raise DatasetError('Ascon upstream software-oracle test failed')
    return {'status':'PASS','tests':len(tests),'seed':97173,
            'oracle':'upstream pyascon encryption/decryption/hash/XOF/custom-XOF checks, input/output stalls and block boundaries'}


def mor1kx_alu_test(source,recipe,evidence):
    # Shared operand/flag selection and simultaneous iteration controllers are
    # the mechanism under test, with one normal-budget recovery as the pilot.
    import random
    from .recovery import source_command,yosys
    rng=random.Random(97173);evidence.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='netx-mor1kx-') as directory:
        work=Path(directory);top=recipe['source']['top']
        yosys(work,'ports',source_command(recipe,source)+f'\nhierarchy -check -top {top}\nproc\nwrite_json ports.json\n')
        ports=json.loads((work/'ports.json').read_text())['modules'][top]['ports']
        declarations=[f"{'reg' if p['direction']=='input' else 'wire'} [{len(p['bits'])-1}:0] {n}"+
                      ('=0;' if p['direction']=='input' else ';') for n,p in ports.items()]
        clear=''.join(n+'=0;' for n,p in ports.items() if p['direction']=='input' and n not in ('clk','rst'))
        lines=[];count=0
        for i in range(24):
            a,b=rng.getrandbits(32),rng.getrandbits(32)
            signed=lambda x:x-(1<<32) if x>>31 else x
            sa,sb=signed(a),signed(b);shift=b&31
            div=(abs(sa)//abs(sb))*(-1 if (sa<0)!=(sb<0) else 1)
            ops=[(0,'op_add_i=1;',a+b),(2,'op_add_i=1;adder_do_sub_i=1;',a-b),
                 (3,'op_alu_i=1;',a&b),(4,'op_alu_i=1;',a|b),(5,'op_alu_i=1;',a^b),
                 (6,'op_mul_i=1;op_mul_unsigned_i=1;',a*b),(6,'op_mul_i=1;op_mul_signed_i=1;',sa*sb),
                 (10,'op_div_i=1;op_div_unsigned_i=1;',a//b),(9,'op_div_i=1;op_div_signed_i=1;',div),
                 (8,'op_shift_i=1;',a<<shift),(8,'op_shift_i=1;opc_alu_secondary_i=1;',a>>shift),
                 (8,'op_shift_i=1;opc_alu_secondary_i=2;',sa>>shift),
                 (8,'op_shift_i=1;opc_alu_secondary_i=3;',(a>>shift)|(a<<(32-shift))),
                 (15,'op_ffl1_i=1;', (a&-a).bit_length()),(15,'op_ffl1_i=1;opc_alu_secondary_i=4;',a.bit_length()),
                 (14,'op_alu_i=1;flag_i=1;',a),(14,'op_alu_i=1;flag_i=0;',b)]
            for opcode,control,value in ops:
                lines.append(f"@(negedge clk);{clear}rfa_i=32'h{a:x};rfb_i=32'h{b:x};opc_alu_i={opcode};{control}decode_valid_i=1;@(negedge clk);decode_valid_i=0;#1;cycles=0;")
                lines.append('while(!alu_valid_o && cycles<40) begin @(negedge clk);#1;cycles=cycles+1;end')
                lines.append(f'if(!alu_valid_o || alu_result_o!==32\'h{value&0xffffffff:x}) $fatal(1,"MOR1KX vector {count} got %h",alu_result_o);')
                count+=1
        tb='module tb;\n'+'\n'.join(declarations)+f'\nalways #5 clk=~clk;integer cycles;{top} dut(.*);\ninitial begin rst=1;opc_alu_i=15;op_alu_i=1;repeat(3) @(negedge clk);rst=0;\n'+ '\n'.join(lines)+'\n$display("MOR1KX PASS");$finish;end endmodule\n'
        (evidence/'testbench.sv').write_text(tb)
        run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',
                     *['-I'+str(source/p) for p in recipe['source']['include_dirs']],
                     *[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,60)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('MOR1KX independent test compile failed')
        run=execute([str(EDA/'vvp'),'test.vvp'],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'MOR1KX PASS' not in run.stdout:raise DatasetError('MOR1KX disagrees with integer oracle')
    return {'status':'PASS','cases':count,'seed':97173,'oracle':'independent Python integer operations at serial completion, 17 operations'}


def lzrw1_test(source, recipe, evidence):
    # Hypothesis: history feedback and token-dependent loop bounds obscure the
    # datapath. One accepted submission before 1800 s refutes this instance.
    evidence.mkdir(parents=True,exist_ok=True)
    vectors=sorted((source/'test_vectors').glob('*_d.bin'))
    if not vectors:raise DatasetError('LZRW1 has no upstream vectors')
    lines=[];total=0
    for index,path in enumerate(vectors):
        prefix=str(path)[:-6];expected=path.read_bytes()
        compressed=Path(prefix+'_c.bin').read_bytes();control=Path(prefix+'_cw.bin').read_bytes()
        tokens=[];decoded=bytearray();position=0;token=0
        while position<len(compressed):
            flag=(control[token//8]>>(7-token%8))&1
            width=2 if flag else 1
            value=int.from_bytes(compressed[position:position+width],'big')
            tokens.append((flag,value));position+=width;token+=1
            if flag:
                length=value>>12;offset=value&4095
                if not 0<offset<=len(decoded):raise DatasetError('invalid upstream LZRW1 offset')
                for _ in range(length):decoded.append(decoded[-offset])
            else:decoded.append(value)
        if decoded!=expected:raise DatasetError('upstream LZRW1 vectors fail independent decompression')
        total+=len(expected)
        lines.append(f'{len(expected)} {len(tokens)}')
        lines.append(' '.join(f'{v:02x}' for v in expected))
        lines.extend(f'{flag} {value:04x}' for flag,value in tokens)
    (evidence/'vectors.txt').write_text('\n'.join(lines)+'\n')
    tb='''module tb;
reg clock=0,reset=1,data_in_valid=0,control_word_in=0;reg [15:0] data_in=0;
wire [7:0] decompressed_byte;wire out_valid,decompressor_busy;
reg [7:0] expected[0:4095];integer count=0,limit=0;
always #5 clock=~clock;
decompressor_top #(.HISTORY_SIZE(256)) dut(.*);
always @(posedge clock) if(!reset && out_valid) begin
  if(count>=limit || decompressed_byte!==expected[count]) $fatal(1,"LZRW1 byte %0d got %h expected %h",count,decompressed_byte,expected[count]);
  count=count+1;
end
initial begin #10000000;$fatal(1,"LZRW1 timeout");end
integer fd,scan,ntokens,i,j,flag,value;
initial begin
fd=$fopen("vectors.txt","r");if(!fd) $fatal(1,"missing vectors");
while(!$feof(fd)) begin
  scan=$fscanf(fd,"%d %d",limit,ntokens);
  if(scan==2) begin
    @(negedge clock);reset=1;data_in_valid=0;repeat(2) @(negedge clock);count=0;
    for(i=0;i<limit;i=i+1) begin scan=$fscanf(fd,"%h",expected[i]);if(scan!=1) $fatal;end
    reset=0;
    for(j=0;j<ntokens;j=j+1) begin
      scan=$fscanf(fd,"%d %h",flag,value);if(scan!=2) $fatal;
      while(decompressor_busy) @(negedge clock);
      data_in=value;control_word_in=flag;data_in_valid=1;
      @(negedge clock);data_in_valid=0;while(decompressor_busy) @(negedge clock);
    end
    repeat(2) @(negedge clock);if(count!=limit) $fatal(1,"LZRW1 output count %0d expected %0d",count,limit);
  end
end
$display("LZRW1 PASS");$finish;end endmodule
'''
    (evidence/'testbench.sv').write_text(tb)
    with tempfile.TemporaryDirectory(prefix='netx-lzrw1-') as temporary:
        work=Path(temporary)
        shutil.copyfile(evidence/'vectors.txt',work/'vectors.txt')
        run=execute([str(EDA/'verilator'),'--binary','--timing','--assert','-Wno-fatal','-j','4',
                     '--top-module','tb','--Mdir',str(work/'obj'),
                     *[str(source/p) for p in recipe['source']['verilog_files']],str(evidence/'testbench.sv')],work,300)
        write_log(evidence/'compile.log',run.stdout)
        if run.returncode:raise DatasetError('LZRW1 test compilation failed')
        run=execute([str(work/'obj/Vtb')],work,120);write_log(evidence/'simulation.log',run.stdout)
        if run.returncode or 'LZRW1 PASS' not in run.stdout:raise DatasetError('LZRW1 output mismatch')
    return {'status':'PASS','vectors':len(vectors),'bytes':total,
            'oracle':'all upstream binary vectors, independent Python token decode and exact RTL output bytes/count'}


def interface_test(source, recipe, test, evidence):
    """Run the author's protocol oracle at the actual build parameters."""
    evidence.mkdir(parents=True,exist_ok=True)
    started=time.monotonic()
    with tempfile.TemporaryDirectory(prefix='netx-protocol-test-') as temporary:
        work=Path(temporary)
        if test['kind']=='verilog':
            for name in test.get('assets',[]):shutil.copyfile(source/name,work/Path(name).name)
            test_files=[str(source/p) for p in test['files']]
            if test['top']=='testCase0':
                harness=source/'bench/sepHostSlaveTestHarness.v'
                text=re.sub(r'(module testHarness\s*\(\s*\)\s*;)',r'\1\nwire USBDPlusPullup, USBDMinusPullup;',harness.read_text())
                (work/'testHarness.v').write_text(text)
                test_files=[str(work/'testHarness.v') if p==str(harness) else p for p in test_files]
            if test['top']=='simReedSolomon':
                # Add only a completion marker to the existing, self-checking
                # test's sole finish branch; retain every upstream comparison.
                fixture=(source/test['files'][0]).read_text().replace('$finish;', '$display("RS TEST COMPLETED"); $finish;')
                (work/'testbench.v').write_text(fixture);test_files=[str(work/'testbench.v')]
            if test['top']=='tb_modexp':
                # The disabled debug displays reference a pre-wrapper hierarchy.
                # Retain every stimulus and expected-result comparison.
                fixture=(source/test['files'][0]).read_text()
                fixture=re.sub(r'always @\*\s*begin : (?:ei_monitor|result_monitor).*?\n    end',
                               '',fixture,flags=re.S)
                (work/'testbench.v').write_text(fixture);test_files=[str(work/'testbench.v')]
            compiled=test['top']=='tb_modexp'
            argv=([str(EDA/'verilator'),'--binary','--timing','-Wno-fatal','-j','4',
                   '--top-module',test['top'],'--Mdir',str(work/'obj')] if compiled else
                  [str(EDA/'iverilog'),'-g2005','-s',test['top'],'-o','test.vvp'])
            for top in test.get('tops',[])[1:]:argv+=['-s',top]
            argv+=['-I'+str(source/p) for p in recipe['source']['include_dirs']]
            argv+=[str(source/p) for p in recipe['source']['verilog_files']]+test_files
            compile_run=execute(argv,work,120);write_log(evidence/'compile.log',compile_run.stdout)
            if compile_run.returncode:raise DatasetError('upstream interface test compilation failed')
            run=execute([str(work/'obj'/('V'+test['top']))] if compiled else [str(EDA/'vvp'),'-n','test.vvp'],work,180)
            extra=''
            if test.get('result_file'):
                extra=(work/test['result_file']).read_text();(evidence/test['result_file']).write_text(extra)
            passed=(run.returncode==0 and test.get('success','Testbench done') in run.stdout
                    and not re.search(test.get('failure',r'\bERROR\b|\bnok\b|compare failed'),run.stdout+extra,re.I))
            if test.get('expected_rx'):
                received=[int(v[-2:],16) for v in re.findall(r'Data out:\s*([0-9a-fA-F]+)',run.stdout)]
                passed=passed and received==test['expected_rx']
        elif test['kind']=='sdspi':
            shutil.copytree(source/'bench/cpp',work/'tb')
            fixture=work/'tb/tb_sdspi.cpp'
            fixture.write_text(fixture.read_text().replace('tb.opentrace(VCD_FILENAME);','srand(97173);'))
            with (work/'sdcard.img').open('wb') as image:image.truncate(64*1024**2)
            args=[str(EDA/'verilator'),'--cc','--exe','--build','-j','2','--trace','-Wno-fatal',
                  '--top-module','sdspi','--Mdir',str(work/'obj'),
                  *[str(source/p) for p in recipe['source']['verilog_files']],
                  str(fixture),str(work/'tb/sdspisim.cpp'),'-CFLAGS','-I'+str(work/'tb')]
            run=execute(args,work,180);write_log(evidence/'compile.log',run.stdout)
            if run.returncode:raise DatasetError('upstream SDSPI test compilation failed')
            run=execute([str(work/'obj/Vsdspi')],work,180)
            passed=run.returncode==0 and 'SUCCESS!' in run.stdout
        elif test['kind']=='systemc':
            shutil.copytree(source/'tb',work/'tb')
            fixture=work/'tb/testbench.h'
            fixture.write_text(fixture.read_text().replace('verilator_trace_enable("verilator.vcd", m_dut);',''))
            systemc=Path('/tmp/netx-hard-tools/systemc/usr')
            lib=systemc/'lib/x86_64-linux-gnu'
            args=['env','SYSTEMC_INCLUDE='+str(systemc/'include'),'SYSTEMC_LIBDIR='+str(lib),
                  str(EDA/'verilator'),'--sc','--exe','--build','-j','2','--trace','--pins-sc-uint','-Wno-fatal',
                  '--timescale-override','1ns/1ns',
                  '--top-module',test['top'],'--Mdir',str(work/'verilated'),
                  *[str(source/p) for p in recipe['source']['verilog_files']],
                  *[str(work/'tb'/Path(p).name) for p in test['files']],
                  '-CFLAGS',f'-I{work/"tb"} -I{systemc/"include"}',
                  '-LDFLAGS',f'-L{lib} -Wl,-rpath,{lib} -lsystemc']
            run=execute(args,work,180);write_log(evidence/'compile.log',run.stdout)
            if run.returncode:raise DatasetError('upstream SystemC test compilation failed')
            run=execute([str(work/'verilated'/('V'+test['top'])),'--trace','0','--seed','97173'],work,600)
            passed=run.returncode==0 and 'Completed memory test sequence' in run.stdout
        elif test['kind']=='dspfilter':
            shutil.copytree(source/'bench/cpp',work/'tb')
            top=test['top'];fixture=work/'tb'/f'{top}_tb.cpp'
            fixture.write_text(re.sub(r'tb->opentrace\([^;]+;', 'srand(97173);',fixture.read_text()))
            args=[str(EDA/'verilator'),'--cc','--exe','--build','-j','4','--trace','-Wno-fatal',
                  '--top-module',top,'--Mdir',str(work/'obj'),
                  *[str(source/p) for p in recipe['source']['verilog_files']],str(fixture),
                  '-CFLAGS',f'-I{work/"tb"}']
            run=execute(args,work,180);write_log(evidence/'compile.log',run.stdout)
            if run.returncode:raise DatasetError('upstream DSP filter test compilation failed')
            run=execute([str(work/'obj'/('V'+top))],work,180)
            passed=run.returncode==0 and 'SUCCESS' in run.stdout
        elif test['kind']=='verilator':
            root=source/test['generated'] if test.get('generated') else source
            shutil.copytree(root/'rtl',work/'rtl');shutil.copytree(root/'bench/cpp',work/'tb')
            top=test['top']
            args=[str(EDA/'verilator'),'--cc','--exe','--build','-j','2','--trace','-Wno-fatal',
                  '--top-module',top,'--Mdir',str(work/'obj')]
            if top=='fftmain':
                fftw=Path('/tmp/netx-hard-tools/fftw/usr')
                args+=['-I'+str(work/'rtl'),str(work/'rtl/fftmain.v'),str(work/'tb/fft_tb.cpp'),str(work/'tb/twoc.cpp'),
                       '-CFLAGS',f'-DROOT_VERILATOR -I{work/"tb"} -I{fftw/"include"}',
                       '-LDFLAGS',f'-L{fftw/"lib/x86_64-linux-gnu"} -Wl,-rpath,{fftw/"lib/x86_64-linux-gnu"} -lfftw3']
                for p in (work/'rtl').glob('*.hex'):shutil.copyfile(p,work/p.name)
            else:
                args+=[str(work/'rtl'/f'{top}.v'),str(work/'tb/topolar_tb.cpp'),'-CFLAGS',f'-DCLOCKS_PER_OUTPUT -I{work/"rtl"} -I{work/"tb"}']
            run=execute(args,work,180);write_log(evidence/'compile.log',run.stdout)
            if run.returncode:raise DatasetError('upstream Verilator test compilation failed')
            run=execute([str(work/'obj'/('V'+top))],work,180)
            passed=run.returncode==0 and 'SUCCESS' in run.stdout
        else:
            python=Path(os.environ.get('NETX_OPEN_TEST_PYTHON','/tmp/netx-open-tests/bin/python'))
            if not python.is_file():raise DatasetError('install the pinned open-source test requirements before building interfaces')
            # The complete testbench helpers are cheap and disposable. Source RTL
            # remains in the pinned cache; simulations never write into it.
            shutil.copytree(source/'tb',work/'tb')
            for name in ('rtl','lib'):
                if (source/name).is_dir():(work/name).symlink_to(source/name,target_is_directory=True)
            if test['kind']=='myhdl':
                vpi=python.parent.parent/'share/myhdl/cosimulation/icarus/myhdl.vpi'
                if not vpi.is_file():raise DatasetError('compile MyHDL Icarus VPI from the pinned test environment')
                shutil.copyfile(vpi,work/'tb/myhdl.vpi')
                test_path=work/'tb'/f'test_{test["top"]}.py'
                if test['top']=='axis_baser_rx_64':
                    fixture=work/'tb/test_axis_baser_rx_64.v'
                    fixture.write_text(re.sub(r'^\s*\.PTP_PERIOD_(?:NS|FNS)\([^\n]+\n','',fixture.read_text(),flags=re.M))
                test_path.write_text(test_path.read_text().replace('vvp -m myhdl ', 'vvp -M. -m myhdl '))
                pythonpath=os.pathsep.join(str(p) for p in (work/'tb',work/'lib/axis/tb') if p.is_dir())
                argv=['env','PYTHONPATH='+pythonpath,str(python),'-m','pytest','-q','-s',f'test_{test["top"]}.py']
                run=execute(argv,work/'tb',600)
                passed=run.returncode==0 and re.search(r'\b1 passed\b',run.stdout)
            else:
                config={'python_search':[str(work/'tb'/test['top']),str(work/'tb')],
                        'verilog_sources':[str(source/p) for p in recipe['source']['verilog_files']],
                        'toplevel':test.get('simulation_top',test['top']),'module':'test_'+test['top'],
                        'parameters':{k:v for k,v in recipe['source']['parameters'].items()
                                      if k not in test.get('fixed_parameters',[]) and not (test.get('simulation_top') and k=='PORTS')},
                        'sim_build':str(work/'sim'),
                        'extra_env':{'OFFSET_GROUP':'0','RANDOM_SEED':'97173',
                                     **({'COCOTB_RESOLVE_X':'RANDOM'} if test['top']=='eth_phy_10g' else {}),
                                     **{'PARAM_'+k:str(v) for k,v in recipe['source']['parameters'].items()}}}
                script='import cocotb_test.simulator\ncocotb_test.simulator.run(**'+repr(config)+')\n'
                (work/'run.py').write_text(script)
                run=execute([str(python),'run.py'],work,600)
                passed=run.returncode==0
        write_log(evidence/'simulation.log',run.stdout)
    return {'status':'PASS' if passed else 'FAIL','seconds':time.monotonic()-started,
            'oracle':'pinned upstream '+test['kind']+' protocol test','parameters':recipe['source']['parameters']}


def jpeg_test(source, recipe, evidence):
    """Feed runtime JPEG bytes; compare RGB pixels with the author's C model."""
    evidence.mkdir(parents=True,exist_ok=True)
    started=time.monotonic()
    python=os.environ.get('NETX_OPEN_TEST_PYTHON','/tmp/netx-open-tests/bin/python')
    with tempfile.TemporaryDirectory(prefix='netx-jpeg-test-') as temporary:
        work=Path(temporary)
        generate='''from PIL import Image
for index,mode in enumerate(('L','RGB','RGB')):
 im=Image.new(mode,(16,16))
 for y in range(16):
  for x in range(16):
   v=(x*7+y*5)%256
   im.putpixel((x,y),v if mode=='L' else (v,120,200-v//2))
 im.save(f'image{index}.jpg',quality=75,subsampling=0 if index==1 else 2,optimize=False)
'''
        (work/'generate.py').write_text(generate)
        run=execute([python,'generate.py'],work,30)
        if run.returncode:raise DatasetError('JPEG test image generation failed')
        run=execute(['g++','-O2',str(source/'c_model/main.cpp'),'-o','oracle'],work,120)
        write_log(evidence/'oracle-build.log',run.stdout)
        if run.returncode:raise DatasetError('JPEG C oracle compilation failed')
        for index in range(3):
            run=execute(['./oracle',f'image{index}.jpg',f'expected{index}.ppm'],work,30)
            write_log(evidence/f'oracle-{index}.log',run.stdout)
            if run.returncode:raise DatasetError('JPEG C oracle failed')
            data=(work/f'image{index}.jpg').read_bytes()
            expected=(work/f'expected{index}.ppm').read_bytes().split(b'\n',3)[-1]
            if len(expected)!=768:raise DatasetError('JPEG C oracle output dimensions changed')
            # Input byte zero occupies the least significant lane.
            # This core's last signal terminates the current byte, rather than
            # the last asserted strobe lane. Send EOI completely, then a separate
            # empty terminating beat; no JPEG byte is discarded.
            words=[int.from_bytes(data[i:i+4],'little') for i in range(0,len(data),4)]+[0]
            stimulus='\n'.join(f"stream[{i}]=32'h{v:08x};" for i,v in enumerate(words))
            checks='\n'.join(f"expected[{i}]=24'h{int.from_bytes(expected[3*i:3*i+3],'big'):06x};" for i in range(256))
            tb=f'''module tb;
reg clk_i=0,rst_i=1;always #5 clk_i=~clk_i;
reg inport_valid_i=0,inport_last_i=0,outport_accept_i=0;
reg [31:0] inport_data_i=0;reg [3:0] inport_strb_i=0;
wire inport_accept_o,outport_valid_o,idle_o;
wire [15:0] outport_width_o,outport_height_o,outport_pixel_x_o,outport_pixel_y_o;
wire [7:0] outport_pixel_r_o,outport_pixel_g_o,outport_pixel_b_o;
jpeg_core #(.SUPPORT_WRITABLE_DHT(0)) dut(.*);
reg [31:0] stream[0:{len(words)-1}];reg [23:0] expected[0:255];reg [255:0] seen=0;
integer idx=0,cycles=0,pixels=0,addr,dr,dg,db;
always @(posedge clk_i) begin
 if(!rst_i && inport_valid_i && inport_accept_o) idx=idx+1;
 if(!rst_i && outport_valid_o && outport_accept_i) begin
  addr=outport_pixel_y_o*16+outport_pixel_x_o;
  if(outport_width_o!==16 || outport_height_o!==16 || addr>255 || seen[addr]) $fatal(1,"pixel coordinates");
  dr=$signed({{1'b0,outport_pixel_r_o}})-$signed({{1'b0,expected[addr][23:16]}});
  dg=$signed({{1'b0,outport_pixel_g_o}})-$signed({{1'b0,expected[addr][15:8]}});
  db=$signed({{1'b0,outport_pixel_b_o}})-$signed({{1'b0,expected[addr][7:0]}});
  if(dr>3 || dr< -3 || dg>3 || dg< -3 || db>3 || db< -3) $fatal(1,"JPEG C model pixel mismatch");
  seen[addr]=1; pixels=pixels+1;
 end
end
initial begin
{stimulus}
{checks}
repeat(5) @(negedge clk_i);rst_i=0;
while(pixels<256 && cycles<100000) begin
 inport_valid_i=idx<{len(words)} && cycles%7!=3;
 inport_data_i=idx<{len(words)} ? stream[idx] : 0;
 inport_last_i=idx=={len(words)-1};
 inport_strb_i=idx=={len(words)-1} ? 4'd0 : 4'hf;
 outport_accept_i=cycles%11!=5 && cycles%11!=6;
 @(negedge clk_i);cycles=cycles+1;
end
if(pixels!=256) $fatal(1,"JPEG timeout");
$display("JPEG PASS");$finish;
end
endmodule
'''
            (work/'testbench.sv').write_text(tb)
            run=execute([str(EDA/'iverilog'),'-g2012','-s','tb','-o','test.vvp',
                         *[str(source/p) for p in recipe['source']['verilog_files']],'testbench.sv'],work,120)
            write_log(evidence/f'compile-{index}.log',run.stdout)
            if run.returncode:raise DatasetError('JPEG test compilation failed')
            run=execute([str(EDA/'vvp'),'test.vvp'],work,120)
            write_log(evidence/f'simulation-{index}.log',run.stdout)
            if run.returncode or 'JPEG PASS' not in run.stdout:raise DatasetError('JPEG pixel comparison failed')
    return {'status':'PASS','seconds':time.monotonic()-started,'oracle':'pinned C model RGB pixels, max absolute error 3',
            'images':3,'pixels':768,'seed':97173,'runtime_inputs':True}


def upstream_test(source, recipe, test, evidence):
    """Run the pinned author's known-answer tests without modifying their oracle."""
    evidence.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    top = Path(test).stem
    with tempfile.TemporaryDirectory(prefix='netx-upstream-test-') as temporary:
        work = Path(temporary)
        argv = [str(EDA/'iverilog'), '-g2012', '-s', top, '-o', 'test.vvp']
        argv += ['-I'+str((source/p).resolve()) for p in recipe['source']['include_dirs']]
        argv += [str((source/p).resolve()) for p in recipe['source']['verilog_files'] + [test]]
        run = execute(argv, work, 120)
        write_log(evidence/'compile.log', run.stdout)
        if run.returncode:
            raise DatasetError('upstream test compilation failed: ' + run.stdout[-800:])
        run = execute([str(EDA/'vvp'), 'test.vvp'], work, 180)
        write_log(evidence/'simulation.log', run.stdout)
        passed = (run.returncode == 0 and
                  re.search(r'All\s+(?:\d+\s+)?test cases completed successfully', run.stdout, re.I)
                  and not re.search(r'\bERROR:|NOT successful|tests? failed', run.stdout, re.I))
    return {'status': 'PASS' if passed else 'FAIL', 'seconds': time.monotonic()-start,
            'oracle': f'pinned upstream known-answer test {test}', 'returncode': run.returncode}


def prepare_open(cache, output, names=CRYPTO, *, prepare_only=False):
    rows = []
    for name in names:
        try:
            source, recipe, test = recipe_for(cache, name)
        except (DatasetError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            row={'status':'source_preparation_error','family':name,'proof':{'status':'NOT_RUN'},'reason':str(exc)}
            write_json(output/(name+'_core')/'evaluator/build.json',row)
            rows.append(row);print(name,row['status'],row['reason'],flush=True)
            continue
        sample = output/recipe['id']
        record = sample/'evaluator/build.json'
        try:
            if not record.exists():
                # Test before an expensive map/proof, retaining only its result/logs.
                evidence = output.parent/'preparation-errors'/recipe['id']
                if name.startswith('picorv32'):
                    functional=processor_test(source,recipe,evidence)
                elif name=='jpeg_decoder':
                    functional=jpeg_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='usb_host':
                    evidence.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(Path(__file__).parent/'rtl/usb_host_tb.sv', evidence/'testbench.sv')
                    with tempfile.TemporaryDirectory(prefix='netx-usb-test-') as directory:
                        work = Path(directory)
                        run = execute([str(EDA/'iverilog'), '-g2012', '-s', 'tb', '-I'+str(source/'src_v'),
                                       '-o', 'test.vvp', *[str(source/f) for f in recipe['source']['verilog_files']],
                                       str((evidence/'testbench.sv').resolve())], work, 60)
                        write_log(evidence/'compile.log', run.stdout)
                        if run.returncode:
                            raise DatasetError('USB host functional test compilation failed')
                        run = execute([str(EDA/'vvp'), 'test.vvp'], work, 60)
                        write_log(evidence/'simulation.log', run.stdout)
                    # Independent USB token CRC5 and data CRC16 known-answer bytes.
                    expected = [0xe1, 1, 0xe8, 0xc3, 0x11, 0x22, 0x33, 0x44, 0x4e, 0x2e,
                                0x69, 1, 0xe8, 0xd2, 0x69, 1, 0xe8]
                    observed = [int(b,16) for b in re.findall(r'^TX ([0-9a-f]+)', run.stdout, re.M)]
                    functional = {'status': 'PASS' if run.returncode == 0 and 'PASS USB' in run.stdout and observed == expected else 'FAIL',
                                  'oracle': 'independent packet CRC vectors, full OUT/IN payload transfer, AXI-Lite register/FIFO reads and missing-response timeout'}
                elif isinstance(test,dict) and test['kind']=='vortex_cp':
                    evidence.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(prefix='netx-vortex-test-') as directory:
                        work = Path(directory)
                        run = execute(['bash', str(source/'configure'), '--xlen=32', '--tooldir='+str(work/'tools'),
                                       '--osversion=ubuntu/focal'], work, 120)
                        write_log(evidence/'configure.log', run.stdout)
                        if run.returncode:
                            raise DatasetError('Vortex configure failed')
                        run = execute(['make', '-C', str(work/'hw/unittest/cp_core'), 'run',
                                       'VERILATOR_PATH='+str(EDA.parent), 'THREADS=8', 'DEBUG=0'], work, 300)
                        write_log(evidence/'simulation.log', run.stdout)
                        functional = {'status': 'PASS' if run.returncode == 0 and 'PASSED' in run.stdout else 'FAIL',
                                      'oracle': 'upstream CP end-to-end command ring, host completion write, MMIO and queue reset tests'}
                elif isinstance(test,dict) and test['kind']=='migen':
                    evidence.mkdir(parents=True, exist_ok=True)
                    script = "import random, unittest; random.seed(97173); suite=unittest.defaultTestLoader.loadTestsFromNames(" + repr(test['tests']) + "); result=unittest.TextTestRunner(verbosity=2).run(suite); raise SystemExit(not result.wasSuccessful())"
                    start = time.monotonic()
                    run = subprocess.run([test['python'], '-u', '-c', script], cwd=source, env=test['env'],
                                         capture_output=True, text=True, timeout=600)
                    write_log(evidence/'simulation.log', run.stdout + run.stderr)
                    functional = {'status': 'PASS' if run.returncode == 0 and re.search(r'Ran [1-9][0-9]* tests', run.stderr) else 'FAIL',
                                  'seed': 97173, 'seconds': time.monotonic()-start,
                                  'oracle': test['oracle']}
                elif isinstance(test,dict) and test['kind']=='rv32':
                    functional=rv32_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='hls':
                    functional=test['validation']
                    shutil.copytree(source/'validation',evidence,dirs_exist_ok=True)
                    shutil.rmtree(source/'validation')
                elif isinstance(test,dict) and test['kind']=='polyphony':
                    functional=test['validation'];evidence.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(source/'hls.log',evidence/'hls.log')
                    shutil.copyfile(source/'test.v',evidence/'test.v')
                elif isinstance(test,dict) and test['kind']=='double_divider':
                    functional=double_divider_test(source,evidence)
                elif isinstance(test,dict) and test['kind']=='bitonic':
                    functional=bitonic_test(source,evidence)
                elif isinstance(test,dict) and test['kind']=='gzip':
                    functional=gzip_test(source,evidence)
                elif isinstance(test,dict) and test['kind']=='cv32_alu':
                    functional=cv32_alu_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='jpegls':
                    functional=jpegls_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='e203_alu':
                    functional=e203_alu_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='cpu8051':
                    functional=cpu8051_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='bextdep':
                    functional=bextdep_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='uart':
                    parts=[interface_test(source,recipe,{'kind':'myhdl','top':t,'files':[]},evidence/t) for t in ('uart_rx','uart_tx')]
                    functional={'status':'PASS' if all(p['status']=='PASS' for p in parts) else 'FAIL','oracle':'upstream independent RX/TX tests; top-level is their direct port wiring','parts':parts}
                elif isinstance(test,dict) and test['kind']=='sudoku':
                    functional=sudoku_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='lzrw1':
                    functional=lzrw1_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='mor1kx_alu':
                    functional=mor1kx_alu_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='ascon':
                    functional=ascon_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='omsp_timer':
                    functional=omsp_timer_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='qflexpress':
                    functional=qflexpress_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='arlet6502':
                    functional=arlet6502_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='tdma_scheduler':
                    functional=tdma_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='koios_reduction':
                    functional=koios_reduction_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='freecores_fpu':
                    functional=freecores_fpu_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='hazard3':
                    functional=hazard3_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='axisrle':
                    functional=axisrle_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='des3':
                    functional=des3_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='zip_pfcache':
                    functional=zip_pfcache_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='spdif':
                    functional=spdif_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='numeric':
                    functional=numeric_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='hardfloat':
                    functional=hardfloat_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='fixed_sqrt':
                    functional=fixed_sqrt_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='ptp_rtc':
                    functional=ptp_rtc_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='lzma':
                    functional=lzma_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='png':
                    functional=png_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='svpwm':
                    functional=svpwm_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='qoi':
                    functional=qoi_test(source,recipe,evidence)
                elif isinstance(test,dict) and test['kind']=='mpeg2':
                    functional=mpeg2_test(source,recipe,evidence)
                elif isinstance(test,dict):
                    functional=interface_test(source,recipe,test,evidence)
                else:
                    functional=upstream_test(source,recipe,test,evidence)
                if functional['status'] != 'PASS':
                    raise DatasetError('upstream functional test failed')
                # A failed source-only attempt leaves empty output directories
                # after its error record has been retained by the caller.
                if sample.is_dir() and not any(p.is_file() or p.is_symlink() for p in sample.rglob('*')):
                    shutil.rmtree(sample)
                build_recovery(recipe, source, output, prepare_only=True)
                row = json.loads(record.read_text())
                row['functional_test'] = functional
                write_json(record, row)
                destination = sample/'evaluator/functional'
                evidence.rename(destination)
            row = json.loads(record.read_text())
            if row['status'] == 'prepared' and not prepare_only:
                row = qualify_prepared(sample, timeout=1800)
        except (DatasetError, OSError, subprocess.TimeoutExpired) as exc:
            row = json.loads(record.read_text()) if record.exists() else {
                'status': 'source_preparation_error', 'family': name, 'proof': {'status': 'NOT_RUN'}}
            row['reason'] = str(exc)
            write_json(record, row)
        rows.append(row)
        print(recipe['id'], row['status'], row.get('reason', ''), flush=True)
    return rows
