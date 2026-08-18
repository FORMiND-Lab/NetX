# Dataset Builder

这个工具用于把本地 RTL 工程转换成可复现的形式验证数据样本。每个样本包含：

- `spec`：保留 `$mul/$add/$sub/...` 等 word-level 算术单元的参考实现。
- `impl`：控制逻辑保持 RTL 结构，只把 recipe 指定的算术 IP 映射成 bit-level 门级网表。
- `dut`：共享输入并比较 spec/impl 全部指定输出的验证顶层，模块名固定为 `dut`。
- `formal`：同时提供 SystemVerilog、BTOR2 和 AIGER 三种验证模型。
- `meta.json`：只记录源码链接、顶层模块名和算术 IP 名称。

## 1. 环境准备

固定工具链为
[OSS CAD Suite 2026-07-29](https://github.com/YosysHQ/oss-cad-suite-build/releases/tag/2026-07-29)。
工作站已经安装了，直接激活环境：

```bash
source /opt/oss-cad-suite/environment
```

## 2. 如何挑选电路

### 2.1 推荐的数据来源

优先选择模块边界清楚、能够离线构建的开源 RTL，例如：

- CPU：OR1200、Ibex、Rocket、CVA6、OpenTitan OTBN。
- 浮点/DSP：CVFPU/FPnew、Berkeley HardFloat。
- GPU/加速器：带独立 ALU、FMA、MAC、向量乘法模块的开源设计。
- 验证 benchmark：HWMCC、Yosys/SBY tests、常用开源 IP regression。

选择源码时应记录：

- 上游 URL。
- commit/tag。
- 许可证。
- 依赖项目及其许可证。
- 实际参与构建的文件。

构建器会临时复制 recipe 中 `source.files` 列出的文件用于构建，但不会替你判断许可证兼容性。

### 2.2 一个合适的 DUT 应具备什么

推荐选择“控制逻辑 + 独立算术 IP”的结构：

```text
dut_top
├── 控制、选择、握手、寄存器
└── arithmetic_ip
    ├── $mul/$add/$sub/shift
    └── 可选的内部流水寄存器
```

比较理想的条件：

1. 顶层模块可以由 Yosys 独立 elaboration。
2. 算术逻辑位于一个或几个清晰的 module 内。
3. spec 中确实能看到 `$mul/$add/$sub/...`。
4. 没有未提供的 blackbox、RAM macro 或加密 IP。
5. 顶层输出和 reset 语义明确。
6. 电路规模适中，适合当前求解时间预算。

以下情况需要额外处理：

- SystemVerilog package、interface、type parameter 不被 Yosys 直接支持：先用 sv2v 或上游脚本生成可读 RTL。
- 算术逻辑散落在顶层：当前工具按模块边界选择，建议先增加 wrapper 或进行可追溯的 adapter/elaboration。
- 算术模块含子模块：使用 `arithmetic.include_submodules: true`。
- 同一参数化模块存在多个不同实例：需要拆分样本或提供唯一的 wrapper，避免算术模块选择产生歧义。
- RAM、模拟单元、厂商 primitive：先提供可验证模型，或者换一个边界更干净的 DUT。

### 2.3 先用 Yosys 检查模块结构

写 recipe 前可以先检查 RTL：

```bash
yosys -p '
  read_verilog -sv -I/path/to/include file1.sv file2.sv;
  hierarchy -check -top your_top;
  proc;
  opt_clean;
  stat
'
```

重点确认：

- `your_top` 存在。
- 没有缺失模块或 blackbox。
- 预期算术模块从顶层可达。
- `stat` 中存在 `$mul/$add/$sub/$shiftx/...`。
- 是否出现 `$dff/$adff` 等状态单元。

## 3. 如何确定顶层和算术 IP

### 3.1 顶层模块

`source.top` 是上游 DUT 的顶层，不要求它本身叫 `top`。构建器会生成：

```text
spec__<source.top>
impl__<source.top>
```

形式验证 DUT 的模块名始终是：

```verilog
module dut (...);
```

### 3.2 算术模块

`arithmetic.modules` 填写源码中的稳定模块名，例如：

```json
"arithmetic": {
  "modules": ["or1200_gmultp2_32x32"],
  "sequential": true,
  "mapping": "primitive-v1"
}
```

构建流程不是从源码文件中正则截取文本，而是：

1. Yosys 从 `source.top` elaboration 可达模块。
2. 找到 `arithmetic.modules` 指定的模块。
3. spec 保留这些模块的 word-level 算术。
4. impl 只选择这些模块执行 `techmap + dfflibmap + ABC`。
5. 未选择的父级控制模块不做门级展开。

对于 Yosys 生成的参数化模块，例如：

```text
$paramod$<hash>\fpnew_fma_multi_0710F
```

recipe 仍然填写稳定名称：

```json
"modules": ["fpnew_fma_multi_0710F"]
```

构建器会在 elaboration 后解析唯一的 `$paramod` 实例，不需要把哈希写进 recipe。

### 3.3 层次化算术 IP

如果 FMA 内还实例化 classifier、LZC、rounding 等 helper：

```json
"arithmetic": {
  "modules": ["fpnew_fma_multi_0710F"],
  "include_submodules": true,
  "sequential": false,
  "mapping": "primitive-v1"
}
```

此时构建器会递归选择算术根模块可达的全部子模块。最终仍保留模块层次，但每个算术模块内部只能出现：

- 自定义 primitive library 中的门。
- 自定义 primitive library 中的 DFF。
- 同一算术层次内的子模块实例。

## 4. Recipe 编写方法

Recipe 使用 JSON。下面是一份可修改的模板：

```json
{
  "schema_version": 1,
  "id": "project_block_config",
  "project": {
    "name": "Project Name",
    "upstream_url": "https://example.com/project"
  },
  "source": {
    "top": "dut_top",
    "verilog_files": [
      "rtl/dut_top.sv",
      "rtl/arithmetic_ip.sv"
    ],
    "files": [
      "rtl/dut_top.sv",
      "rtl/arithmetic_ip.sv",
      "rtl/defines.svh",
      "LICENSE"
    ],
    "include_dirs": [
      "rtl"
    ],
    "defines": [
      "ENABLE_MULTIPLIER"
    ],
    "configuration": {
      "description": "自由格式、用于记录本样本配置"
    }
  },
  "arithmetic": {
    "modules": [
      "arithmetic_ip"
    ],
    "include_submodules": false,
    "sequential": false,
    "mapping": "primitive-v1"
  },
  "formal": {
    "clock": null,
    "reset": null,
    "reset_active": 1,
    "compare_outputs": [
      "result",
      "valid_o"
    ],
    "undefined_policy": "preserve",
    "expected": "equivalent",
    "proof_timeout_seconds": 300,
    "btor_depth": 20,
    "btor_timeout_seconds": 300
  }
}
```

### 4.1 `id`

`id` 会成为输出目录名：

```text
data/LEC/<id>/
data/SEC/<id>/
```

`formal.clock` 为空时归入 `LEC`，存在时归入 `SEC`。

只允许小写字母、数字和下划线。建议包含项目、模块和配置：

```text
or1200_mult_mac
cvfpu_fma_multi_fp16_fp32_dataset
ibex_alu_rv32m
```

输出目录已存在时构建器拒绝覆盖，避免破坏已有数据。

### 4.2 `project`

必填字段：

- `name`：项目名称。
- `upstream_url`：上游地址。

Recipe 不包含 `license` 字段。许可证或 NOTICE 文件仍可按需加入
`source.files`，但构建器不校验或解释许可证。

### 4.3 `source.verilog_files`

这里仅列传给 `read_verilog` 的文件，并且顺序很重要：

- package/define 文件放在使用者前面。
- 被实例化模块放在顶层前面通常更清晰。
- 所有路径都相对于 `--source-root`。

### 4.4 `source.files`

这里列所有需要临时复制并参与构建的文件：

- 实际参与构建的 RTL。
- include/define/package。
- wrapper 或 adapter。
- LICENSE/NOTICE。
- 能解释 elaboration 配置的 metadata。

`verilog_files` 中的每个文件必须同时出现在 `files` 中。

### 4.5 `include_dirs` 和 `defines`

示例：

```json
"include_dirs": ["rtl", "include"],
"defines": ["ENABLE_MUL", "SYNTHESIS"]
```

不要在 define 字符串中放空格。需要传值时使用：

```json
"defines": ["DATA_WIDTH=32"]
```

### 4.6 `arithmetic.sequential`

算术 IP 是纯组合逻辑时：

```json
"sequential": false
```

如果算术 IP 内部含 `$dff/$adff` 等状态，必须显式写：

```json
"sequential": true
```

否则结构审计会失败。设置为 `true` 后，IP 内部 DFF 会通过同一
`primitive.lib` 映射成 `DFF_P/DFF_N/DFF_PP0/...`。

### 4.7 `formal.compare_outputs`

应列出所有需要保证一致的顶层输出。通常建议覆盖全部功能输出，包括：

- 数据结果。
- valid/ready/stall。
- exception/status。
- 写使能。
- sideband 输出。

如果故意不比较某个输出，应在 recipe 或数据说明中记录原因。

### 4.8 时钟和复位

纯组合 DUT：

```json
"clock": null,
"reset": null
```

构建器使用 `mode bmc, depth 1`。因为没有状态，一帧检查已经穷尽所有输入组合，是完整组合等价证明。

时序 DUT，例如高有效 reset：

```json
"clock": "clk",
"reset": "rst",
"reset_active": 1
```

低有效 reset：

```json
"clock": "clk_i",
"reset": "rst_ni",
"reset_active": 0
```

时序 DUT 在初始周期约束 reset 有效，从第一次复位状态转移后开始比较输出，并使用 SBY `prove` 做无界证明。

不要用 `setundef` 代替真实寄存器 reset。若状态没有 reset，需要明确设计的初始状态语义，或者增加合理的 formal assumption。

### 4.9 弹性流水线延迟对齐

当 impl 比 spec 多一个 ready/valid 流水级时，可以在 spec 输出端加入一个
1-entry 弹性对齐器：

```json
"elastic_output_alignment": {
  "ready_input": "out_ready",
  "ready_output": "in_ready",
  "valid_output": "out_valid",
  "data_outputs": ["out_data"]
}
```

构建器只在 formal miter 内给 spec 增加这个状态，不修改参考 RTL。spec 的
`ready_input` 由对齐器反压，impl 仍连接外部 ready；比较点变为 spec 对齐后的
ready/valid/data 与 impl 原始输出。这样两边可以在任意 backpressure 下逐拍比较，
而不是假设 ready 恒为 1 或只比较无停顿轨迹。

启用该选项时必须提供 clock/reset，且 `compare_outputs` 必须恰好包含配置中的
ready、valid 和全部 data 输出。

### 4.10 X/Z 与 `undefined_policy`

默认策略：

```json
"undefined_policy": "preserve"
```

适用于没有有意 `DONT_CARE` 的普通 RTL。

如果源码对未启用格式、非法 opcode 或不关心路径显式赋 `'x`，并且希望形成确定的二值 benchmark，可以使用：

```json
"undefined_policy": "zero"
```

该策略会在 spec 和 impl 的相同阶段应用 `setundef -zero`，并在最终 SBY/BTOR elaboration 后再次清理。必须在数据说明中记录这一语义选择。

判断 X 的来源：

- 未初始化寄存器：优先修正 clock/reset/初始状态约束。
- 源码显式 `DONT_CARE`：可以考虑 `undefined_policy: zero`。
- 未连接输出或缺失模块：应修复 RTL/recipe，不应直接清零掩盖问题。

### 4.11 `expected`

可选值：

- `equivalent`：预期证明 PASS。
- `different`：预期找到反例。
- `unknown`：用于探索性样本。

baseline 数据通常使用：

```json
"expected": "equivalent"
```

以后通过 `--impl-root` 测试 LLM 修改控制逻辑时，可以根据 mutation 目标改为 `different` 或保持 `equivalent`。

### 4.11 timeout 和 BTOR 深度

```json
"proof_timeout_seconds": 300,
"btor_depth": 20,
"btor_timeout_seconds": 300
```

- `proof_timeout_seconds`：完整等价证明时间限制。
- `btor_depth`：BTOR BMC 展开深度。
- `btor_timeout_seconds`：BTOR 求解基准时间限制。

组合电路通常使用 `btor_depth: 1`。时序电路可从 10、20、50 等深度开始。

## 5. 构建命令

### 5.1 先做静态准备

第一次写 recipe 时建议先执行：

```bash
python3 -m benchmarks.dataset build \
  benchmarks/dataset/recipes/example.json \
  --source-root /path/to/local/source \
  --output-root /tmp/dataset-check \
  --prepare-only
```

`--prepare-only` 仍需要 Yosys 和 ABC，但不需要 SBY/BTOR solver。它会生成：

- spec
- impl
- DUT 的 SV、BTOR2 和 AIGER 模型
- proof 状态为 `NOT_RUN` 的 `meta.json`

使用临时输出目录便于反复调 recipe，因为构建器不会覆盖已有目录。

### 5.2 完整构建

```bash
python3 -m benchmarks.dataset build \
  benchmarks/dataset/recipes/example.json \
  --source-root /path/to/local/source \
  --output-root data
```

完整构建会执行：

1. 临时复制构建所需源码。
2. spec/impl elaboration。
3. 算术 IP 局部门级映射。
4. 结构审计。
5. DUT 的 SV、BTOR2 和 AIGER 模型生成。
6. 等价证明。
7. BTOR 引擎 benchmark。
8. 获胜 BTOR 引擎单独复跑，记录可比较时间。

### 5.3 使用独立 impl 源码

如果控制逻辑已由 LLM 或人工修改：

```bash
python3 -m benchmarks.dataset build \
  recipe.json \
  --source-root /path/to/spec-source \
  --impl-root /path/to/modified-impl-source \
  --output-root data
```

两个源码树必须满足同一个 recipe 的相对文件布局。构建器不会调用 LLM，只负责比较和验证。

### 5.4 校验已有样本

```bash
python3 -m benchmarks.dataset validate data/SEC/<sample-id>
```

校验内容包括：

- 必需文件是否存在。
- `meta.json` 是否只包含 `source/module/ip`。
- 根目录共享库是否与构建器自带版本一致。
- BTOR2 是否有 `bad`。
- AIGER 文件头是否合法。
- 时序 BTOR2 是否包含 `state/next`。

## 6. 输出目录怎么看

```text
<output-root>/
  LEC/
    <sample-id>/
      spec/
        model.v
      impl/
        model.v
        netlist.v
      formal/
        dut.sv
        dut.btor2
        dut.aig
      meta.json
  SEC/
    <sample-id>/
      spec/
      impl/
      formal/
      meta.json
  lib/
    primitive.lib
    primitive_cell.v
```

各文件含义：

- `spec/model.v`：带 `spec__` 命名空间的 word-level 参考设计。
- `impl/model.v`：未做门级映射的 `impl__` 控制/顶层模块。
- `impl/netlist.v`：经过逻辑优化和技术映射的算术 IP 网表。
- `lib/primitive.lib`：所有样本共用的 ABC/DFF Liberty。
- `lib/primitive_cell.v`：所有样本共用的 primitive 功能模型。
- `formal/dut.sv`：共享输入并比较输出的形式验证顶层 `dut`。
- `formal/dut.btor2`：位向量求解器模型。
- `formal/dut.aig`：AIGER 求解器模型。
- `meta.json`：源码链接、顶层模块名和算术 IP 名称。

源码副本、Yosys/SBY 配置、日志和中间报告只在构建期间使用，成功结束后不会进入最终样本。

## 7. `meta.json`

元数据固定为三个字段：

```json
{
  "source": "https://github.com/openrisc/or1200",
  "module": "or1200_mult_mac",
  "ip": [
    "or1200_gmultp2_32x32"
  ]
}
```

- `source`：recipe 中的上游源码链接。
- `module`：被验证的顶层模块名称。
- `ip`：被逻辑优化并映射成 `impl/netlist.v` 的算术 IP 名称。

## 8. 自定义门库

映射库位于：

```text
benchmarks/dataset/lib/primitive.lib
```

Liberty 提供并允许映射使用的组合单元：

```text
BUF NOT AND2 OR2 NAND2 NOR2 XOR2 XNOR2
```

不强制使用 NAND/NOT 基底。NAND/NOT 虽然功能完备，但这种限制较为人工，而且形式求解器转成 AIG/CNF 后经常能消除额外反相器和冗余门，门数增大不等于验证难度按比例增加。

常量直接使用：

```verilog
1'b0
1'b1
```

不使用 `ZERO/ONE` cell。

Liberty 中同时定义：

- `DFF_P`、`DFF_N`
- `DFF_PP0/PP1`
- `DFF_PN0/PN1`
- `DFF_NP0/NP1`
- `DFF_NN0/NN1`

每个输出根目录只保存一份共享库：

```text
<output-root>/lib/primitive.lib
<output-root>/lib/primitive_cell.v
```

算术模块先执行保持模块边界的逻辑优化，再做技术映射。乘法器结构可以通过
recipe 的 `arithmetic.multiplier_architecture` 或 CLI 覆盖项选择：

```json
"arithmetic": {
  "modules": ["my_multiplier"],
  "sequential": false,
  "multiplier_architecture": "wallace"
}
```

支持的值：

- `array`：保留 `$mul`，交给 Yosys `alumacc`/默认 techmap 展开；
- `booth`：Yosys radix-4 Booth，也是兼容旧 recipe 的默认值；
- `booth-lowpower`：Yosys `booth -lowpower`；
- `wallace`：NetX 生成部分积并逐层执行 3:2 Wallace 压缩；
- `dadda`：NetX 按 Dadda 列高序列执行 3:2/2:2 压缩。

命令行可以覆盖 recipe：

```bash
python3 -m benchmarks.dataset build RECIPE.json \
  --source-root SOURCE \
  --output-root OUTPUT \
  --multiplier-architecture dadda \
  --prepare-only
```

选择结果和生成器统计写入 `impl/multiplier.json`。Yosys 当前没有名为 Wallace
或 Dadda 的内置 pass；`maccmap` 会产生 carry-save 加法树，但不提供这两种压缩
调度的选择，因此这两个选项使用 `benchmarks.dataset.multiplier` 中的专用生成器。

默认 Booth 流程如下：

```yosys
opt_expr -fine
opt_muxtree
opt_reduce
share
wreduce
opt -nosdff -nodffe
fsm -expand
memory_map
booth
alumacc
opt -full
opt_clean
techmap
opt -full
dfflibmap -liberty ../../lib/primitive.lib
abc -liberty ../../lib/primitive.lib -script \
  "+strash;balance;rewrite;rewrite,-z;balance;refactor;\
   refactor,-z;balance;rewrite,-z;balance;dc2;dch;map"
```

其中 `fsm -expand` 重构 IP 内部状态机；当选择 `booth` 时，`booth` 将乘法器
改写为 radix-4 Booth 结构。ABC 使用一轮 resyn2 风格的
`balance/rewrite/refactor/dc2/dch` 组合，在完整 primitive 组合门库中重新选取结构。
这些变换只作用于 `arithmetic.modules` 选中的模块，外围控制逻辑和时钟周期边界
保持不变；流程不使用 retiming。

这里有意只执行一轮。重复执行相同 rewrite 流程通常会收敛；是否更难取决于 miter 经 AIG/CNF 归一化后的剩余结构，不能由命令轮数或门数直接保证。最终仍应使用 rIC3 实测筛选困难样本。

## 9. 已提供的示例

### 9.1 OR1200 multiplier/MAC

Recipe：

```text
benchmarks/dataset/recipes/or1200_mult_mac.json
```

本地源码示例：

```text
data/or1200-master
```

构建：

```bash
python3 -m benchmarks.dataset build \
  benchmarks/dataset/recipes/or1200_mult_mac.json \
  --source-root data/or1200-master \
  --output-root data
```

特点：

- 顶层：`or1200_mult_mac`
- 算术 IP：`or1200_gmultp2_32x32`
- 算术 IP 含流水状态，因此 `sequential: true`
- reset：高有效 `rst`
- 无界 proof
- BTOR 默认深度 20

### 9.2 CVFPU FP16/FP32 FMA

Recipe：

```text
benchmarks/dataset/recipes/cvfpu_fma_multi_fp16_fp32.json
```

构建：

```bash
python3 -m benchmarks.dataset build \
  benchmarks/dataset/recipes/cvfpu_fma_multi_fp16_fp32.json \
  --source-root data/cvfpu_fma_multi_fp16_fp32 \
  --output-root data
```

特点：

- 使用本地保留的 sv2v-elaborated `rtl/top.v`，builder 本身不运行 sv2v。
- 顶层：`top`
- 算术根模块：`fpnew_fma_multi_0710F`
- 递归包含 classifier、LZC、FMA-LZA 和 rounding。
- `NumPipeRegs=0`，纯组合、0 state bit。
- 源码含有意 `DONT_CARE`，使用 `undefined_policy: zero`。
- 组合 proof 使用一帧穷尽检查。

### 9.3 NVDLA 乘法流水线的等延迟 retiming

Booth、Wallace 和 Dadda recipe：

```text
benchmarks/dataset/recipes/nvdla_cdp_mul_int_pipe_retimed_sec.json
benchmarks/dataset/recipes/nvdla_cdp_mul_int_pipe_wallace_retimed_sec.json
benchmarks/dataset/recipes/nvdla_cdp_mul_int_pipe_dadda_retimed_sec.json
```

实现变体：

```text
benchmarks/dataset/impl_variants/nvdla_cdp_mul_int_pipe_retimed
```

构建：

```bash
python3 -m benchmarks.dataset build \
  benchmarks/dataset/recipes/nvdla_cdp_mul_int_pipe_wallace_retimed_sec.json \
  --source-root \
    data/A-dataset/datasets/sec/nvdla/nvdla_cdp_mul_int_pipe_sec/source/spec \
  --impl-root \
    benchmarks/dataset/impl_variants/nvdla_cdp_mul_int_pipe_retimed \
  --output-root data/dataset_new
```

参考算术模块在乘法器输出端保存低 8 bit 结果；实现变体将寄存器移动到乘法器
两个输入端，并可同时将乘法器替换为 Booth、Wallace 或 Dadda。`mul_rdy`、
`mul_unit_vld` 和 `mul_unit_lsb` 的逐拍行为及外部延迟保持不变，外围
ready/valid 控制 RTL 逐字相同。因为最终只观察乘积低 8 bit，`wreduce` 会将
门级实现中的输入状态缩减为两个 8-bit 寄存器。

### 9.4 NVDLA Wallace/Dadda 两周期弹性乘法器

Recipe：

```text
benchmarks/dataset/recipes/nvdla_cdp_mul_int_pipe_wallace_2stage_sec.json
benchmarks/dataset/recipes/nvdla_cdp_mul_int_pipe_dadda_2stage_sec.json
```

实现变体：

```text
benchmarks/dataset/impl_variants/nvdla_cdp_mul_int_pipe_2stage
```

第一级保存乘法操作数，第二级保存 Wallace/Dadda 结果。两个流水级都支持
ready/valid backpressure。formal miter 在原单级 spec 后增加一个弹性输出级，
然后逐拍比较 ready、valid 和 data，因此证明覆盖任意 stall 序列。
