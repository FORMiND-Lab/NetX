# Dataset Builder

## 完整时序恢复试点

`mode: "sequential-recovery"` 是独立于下文部分算术映射的构建模式。
它展开完整 DUT，保留时序状态，并输出 `agent/` 与 `evaluator/` 两个目录。
只有 `agent/{netlist.v,cells.v,contract.json}` 可以交给恢复模型。
当前限定单个直接上升沿时钟、显式外部复位和完整输出比较；不把状态切割结果计为时序恢复。

```bash
source /opt/oss-cad-suite/environment
.venv/bin/python -m benchmarks.dataset hard-pilot \
  --source-cache /tmp/netx-hard-sources \
  --output-root results/hard-sequential/dataset
```

来源固定在 `hard_cases.py` 中的上游 commit；每次新的采集进程重新核对下载的固定快照，
同一进程复用已经取得的源码。源码缓存按版本隔离，实际构建文件及 include 的 SHA256
保存在样本的 `evaluator/build.json`。该文件也保存 Git revision、工具版本、种子、
结构规模、证明状态与耗时。样本目录存在时拒绝重建，避免覆盖证据。

试点包含四个真实母设计（闭合 ALU/中间寄存器的 Ibex、AXI DMA、带命令队列的
OpenTitan SPI、非掩码 OpenTitan AES）和两个构造母设计，每个两种配置。
Ibex 使用最多四次资源共享合并；SPI 使用显式 FSM 重编码。
DMA 的两个状态寄存器只有一位，默认重编码不能产生差异，因此改用
`ENABLE_UNALIGNED` 的功能梯度，分别保留参考定义。
AES 使用 LUT/Canright S-box 的等价实现候选，它是表示对照，不能单独证明跨边界共享的收益。
构造样本分别增加阈值提前终止和包重放。所有样本均为开发数据，不宣称未见设计泛化。

每个 `recovery` recipe 必须声明 `family/origin/axis/variant/pair_kind/abstraction`。
`source.frontend` 可选 `verilog` 或 `slang`，支持整数参数及 slang 的限定枚举参数。
恢复模式不需要 `arithmetic` 配置；省略 `formal.compare_outputs` 表示比较全部输出，
不允许省略某些输出。默认初始复位一次，随后允许重复复位和任意输入。

`--prepare-only` 只生成输入，不授予 `qualified` 状态。之后可独立检查一次：

```bash
.venv/bin/python -m benchmarks.dataset qualify-recovery \
  results/hard-sequential/dataset/ibex_control --timeout 1800
.venv/bin/python -m benchmarks.dataset validate results/hard-sequential/dataset/ibex_control
.venv/bin/python -m benchmarks.dataset check-recovery \
  results/hard-sequential/dataset/ibex_control candidate.sv --output results/candidate-check
```

金标准检查把参考 RTL 的组合未定义值作为独立任意值，要求对所有选择证明一致；
不把它们统一清零。明确的寄存器初值经 FF `INIT` 参数保留，内部名称和位分组会移除。
综合得到的寄存器对应只作为待证明的不变式，不能作为内部状态相等的假设。
参考与网表的证明是可选诊断，不作为恢复队列的前置条件。候选终验直接比较恢复 RTL 与参考 RTL，
默认使用 Bitwuzla；可把参考到网表、网表到候选的寄存器对应拼接为待证明提示。
参考 RTL 和这些评测材料始终不提供给恢复模型。

恢复成功需要时序证明与功能抽象两关。静态筛查能拒绝门级复制，但通过筛查只得到
`review_required`；还须针对冻结的逐族清单记录具体源代码证据。
`review_candidate` 将审核绑定到候选、网表、单元模型、契约与 recipe 的哈希。
改变任一材料使旧审核失效；缺少证明、验证超时或未知均不能登记成功。
功能测试和 cover 轨迹只证明所测行为或可达性，不替代等价证明。

模型试点入口为 `python -m exp recover`，使用现有 `agent` 可选依赖中的 HTTP 客户端。
先运行 `python -m exp preflight --output results/hard-sequential/recovery/isolation.json`。
恢复进程在独立文件系统与网络命名空间内运行，只能通过本地 Unix 通道访问模型代理。
预检失败时整批在模型请求前停止。工具链中的同名 `bwrap` 可能是占位脚本，入口优先
使用用户安装并经过预检的真实 Bubblewrap。宿主恢复截止为 2400 秒，不在提示词中透露。
常规终验只做候选 RTL 与参考 RTL 的验证，默认累计预算 300 秒。
输入变更、已知构建错误和未完成抽象审核都不能升级成恢复成功。

扩展数据规模必须先通过试点；不因目录中有十二个名字就声称有十二个有效难例。
按母设计和唯一输入分别计数，证明瓶颈、恢复失败和基础设施错误分开报告。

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

## 10. 完整 DUT 的困难网表校准

`hard-calibration` 使用 `hard_cases.py` 中固定的六个母设计和构建参数，
先做综合和独立功能测试，默认不做参考 RTL 到网表的形式证明。
`--prove-netlist` 可显式启用该诊断；它不属于模型恢复时间。
准备材料及失败证据保存在 `results/`。
HLS 的运行时输入不会替换成测试向量常量。NW 需要固定 Bambu 2024.10，
通过 `NETX_BAMBU` 指定可执行文件；JPEG 当前因错误退出路径的综合语义不完整而排除。

```bash
python -m benchmarks.dataset hard-calibration \
  --source-cache /tmp/netx-hard-sources \
  --output-root results/hard-netlists-20261016/dataset --families idma
python -m exp recover results/hard-netlists-20261016/dataset/idma_0 \
  --output results/hard-netlists-20261016/recovery/blind-1800 \
  --generic-tools --seconds 1800 --final-seconds 300 --workers 1
python -m exp clean results/hard-netlists-20261016
```

困难筛选固定 GPT-6 Astra / high，通过 Codex 使用 shell、Python、Yosys/ABC、
仿真器和统一等价检查器，不提供 NetX。允许自行编写分析脚本和调整通用工具。
1800 秒停止模型继续恢复；提示词和工具反馈不含总时限、剩余时间或临近截止的提示。
候选提交后立即排入参考 RTL 验证，同时按既有逐类清单独立审核功能抽象。
提交仅返回 sha256；宿主验证和审核结果只保存在评测端，不能查询或回传给恢复模型。
模型正常结束后不根据宿主结论发起续跑；API 中断后的续跑也不包含宿主结论。
记录恢复开始、提交、验证开始/结束和答案实际就绪的宿主时间；并行耗时不重复相加。
网表构建及输入准备不计时，不用“提交时间＋事后验证耗时”回填答案就绪时间。
不先运行网表对候选的终验，不串联两套终验。`check-recovery` 使用同一参考 RTL 验证入口。
验证通过为明确等价，或检查实际运行满 300 秒且无反例；后者注明“300秒无反例、未证明等价”。
报错、解析失败、未真正启动证明和不足 300 秒的未决结果均不算验证通过。
1800 秒没有就绪的合格答案即判困难；已开始的检查可完成，但迟到答案不改变分类。
确认的实验/检查器代码 bug 排除并重跑。服务错误导致未按时完成的记服务故障，不判困难，
从干净输入重新跑一次；两次流程分别保留时钟和失败耗时，仍失败则继续其他已有样本。
流程内 API 重试不重置时钟，且只基于服务错误触发。正常截止的用量不完整不等于服务故障。
曾开放宿主 status/验证反馈的旧提示词运行全部作废，不进入结果表或困难数据。
结果表每行保留一次实际流程及各重试区间；`recovery_seconds` 是实际就绪/结束耗时，
`submit_seconds` 是对应候选的原始提交时刻。未合格候选的 cost 明确标注。
实验目录总留存上限为 50 GiB；空间检查只在新例启动前执行，不中断正在进行的恢复或验证。

`publish-hard` 只导出已判定困难的样本到 `data/benchmarks/hard/`：一个三列
`sources.csv`、共用 `cells.v`、每例两个 RTL 文件。参考与来源表不会挂载给恢复模型。
日志保留上限为 1 MiB，模型流记录 128 MiB；模型流超过上限后继续消费输出，只停止
追加记录，并在现有 episode 中标明截断。存储上限不得中断单次恢复或验证流程。
每例结束后清理，下一例启动前检查留存结果 2 GiB 上限及可用空间；超限只阻止新例启动。
恢复退出后先清理图转储、仿真二进制和其他可重建中间文件，
再留存候选、脚本、寄存器对应、反例和判定，避免把整个临时工作区复制到结果目录。
公共在线检查器每次检查结束后也清理独立证明目录；输入文件位于该目录时跳过清理。

目标约 30 个独立母设计，首轮最多 120 个候选；每批约 10 个母设计覆盖至少 5 个方向。
用按时通过、真实检查超时和逐门复制的对照检查入口，再推进实际恢复批次。
