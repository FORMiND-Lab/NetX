# Dataset Builder

这个工具用于把本地 RTL 工程转换成可复现的形式验证数据样本。每个样本包含：

- `spec`：保留 `$mul/$add/$sub/...` 等 word-level 算术单元的参考实现。
- `impl`：控制逻辑保持 RTL 结构，只把 recipe 指定的算术 IP 映射成 bit-level 门级网表。
- `miter`：共享输入并比较 spec/impl 全部指定输出的验证顶层，模块名固定为 `top`。
- `BTOR2`：包含输入、状态转移和 `bad` property 的求解器模型。
- `reports`：记录结构、证明结果、求解时间、内存、工具版本和 BTOR2 规模。

## 1. 环境准备

固定工具链为
[OSS CAD Suite 2026-07-29](https://github.com/YosysHQ/oss-cad-suite-build/releases/tag/2026-07-29)。
工作站已经安装了，直接激活环境：

```bash
source "$HOME/.local/opt/oss-cad-suite-2026-07-29/oss-cad-suite/environment"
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

构建器会复制 recipe 中 `source.files` 列出的文件并计算 SHA256，但不会替你判断许可证兼容性。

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

验证 miter 的模块名始终是：

```verilog
module top (...);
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
data/<id>/
```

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
`source.files`，但构建器不校验或解释许可证。Git checkout 会记录
origin、HEAD 和 dirty 状态；普通下载目录记录为非 Git 源码。

### 4.3 `source.verilog_files`

这里仅列传给 `read_verilog` 的文件，并且顺序很重要：

- package/define 文件放在使用者前面。
- 被实例化模块放在顶层前面通常更清晰。
- 所有路径都相对于 `--source-root`。

### 4.4 `source.files`

这里列所有需要复制到样本中的文件：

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

时序 miter 在初始周期约束 reset 有效，从第一次复位状态转移后开始比较输出，并使用 SBY `prove` 做无界证明。

不要用 `setundef` 代替真实寄存器 reset。若状态没有 reset，需要明确设计的初始状态语义，或者增加合理的 formal assumption。

### 4.9 X/Z 与 `undefined_policy`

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

### 4.10 `expected`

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
- miter
- BTOR2
- NOT_RUN 报告

使用临时输出目录便于反复调 recipe，因为构建器不会覆盖已有目录。

### 5.2 完整构建

```bash
python3 -m benchmarks.dataset build \
  benchmarks/dataset/recipes/example.json \
  --source-root /path/to/local/source \
  --output-root data
```

完整构建会执行：

1. 源码复制和哈希记录。
2. spec/impl elaboration。
3. 算术 IP 局部门级映射。
4. 结构审计。
5. miter 和 BTOR2 生成。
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
python3 -m benchmarks.dataset validate data/<sample-id>
```

校验内容包括：

- 必需文件是否存在。
- manifest SHA256 是否一致。
- BTOR2 是否有 `bad`。
- 时序 BTOR2 是否包含 `state/next`。
- proof 和 benchmark 状态。

## 6. 输出目录怎么看

```text
data/<sample-id>/
  manifest.json
  source/
    spec/
    impl/                       # 仅使用独立 --impl-root 时存在
  spec/
    model.v
  impl/
    model.v
    arithmetic_gates.v
    primitive.lib
    primitive_cells.v
  formal/
    miter.sv
    equivalence.sby
    btor_benchmark.sby
    btor_benchmark_selected.sby # 选出 BTOR 引擎后生成
    miter.btor2
  reports/
    build.json
    formal.json
    complexity.json
  logs/
  traces/
```

各文件含义：

- `source/spec/`：本次实际使用并复制的上游文件。
- `spec/model.v`：带 `spec__` 命名空间的 word-level 参考设计。
- `impl/model.v`：未做门级映射的 `impl__` 控制/顶层模块。
- `impl/arithmetic_gates.v`：选定算术 IP 的门级实现。
- `impl/primitive.lib`：ABC 与 DFF 映射使用的 Liberty。
- `impl/primitive_cells.v`：形式验证读取门级网表时使用的功能模型。
- `formal/miter.sv`：共享输入并比较输出的 `top`。
- `formal/miter.btor2`：最终求解器模型。

## 7. 如何阅读报告

### 7.1 `reports/build.json`

主要查看：

- `ports`：顶层端口方向和宽度。
- `same_source`：spec/impl 是否来自同一源码树。
- `structure.spec_word_arithmetic_cells`：spec 中保留的 word-level 算术。
- `structure.impl_arithmetic_cells`：impl 算术网表的 cell。
- `structure.control_cells`：未门级化的控制结构。
- `structure.same_source_control_match`：同源时非算术逻辑是否一致。

期望现象：

```text
spec: $mul/$add/$sub/...
impl: AND2/NAND2/XOR2/.../DFF_*
control: $mux/$pmux/$adff/...
```

### 7.2 `reports/formal.json`

状态含义：

- `PASS`：证明等价，或在给定 BMC 深度没有反例。
- `FAIL`：找到反例。
- `TIMEOUT`：达到时间限制，是有效的复杂度结果。
- `ERROR`：工具或模型错误，需要检查日志。
- `NOT_RUN`：使用了 `--prepare-only`。

`proof` 是正确性结论；`btor_benchmark` 主要用于复杂度测量。时序样本可能出现：

```text
proof: PASS
btor_benchmark: TIMEOUT
```

这表示无界等价已经证明，但指定深度的 BTOR benchmark 在限时内没有完成，不是构建错误。

### 7.3 `reports/complexity.json`

记录：

- BTOR2 文件大小。
- 节点总数。
- 操作符直方图。
- 输入位数。
- 状态位数。
- property 数量。
- 引擎、深度、wall time 和 peak RSS。
- CPU、内存、操作系统和工具版本。

`spec` 保留 word-level 算术，因此最终 miter BTOR2 中仍可能看到 `mul/add/sub`；这不表示 impl 映射失败。应结合 `build.json` 的 `impl_arithmetic_cells` 判断。

## 8. 自定义门库

映射库位于：

```text
benchmarks/dataset/lib/primitive.lib
```

合法组合单元：

```text
BUF NOT AND2 OR2 NAND2 NOR2 XOR2 XNOR2
```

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

综合顺序：

```yosys
techmap
dfflibmap -liberty impl/primitive.lib
abc -liberty impl/primitive.lib
```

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
