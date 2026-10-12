# IR 实验入口

统一使用项目 Python 环境。以下命令均从 NetX 根目录运行；`run` 会产生模型调用，其他子命令不调用 LLM。原始数据、参考实现和评测清单只供评测进程使用。

## 准备与清点

```bash
.venv/bin/python -m exp inventory --output results/inventory.json
.venv/bin/python -m exp prepare --output results/ir-inputs
.venv/bin/python -m exp prepare --suite cex --output results/ir-cex-inputs
```

`prepare` 使用冻结的六类 smoke 源文件生成匿名实现和接口，输出 `results/ir-inputs/evaluator/manifest.json`。它拒绝覆盖非空目录。`inventory` 只登记现有来源、家族、哈希和划分；标记为未准备的真实设计仍需完成 implementation 单边整理，不能直接把含参考设计的验证工程交给恢复 agent。

`--suite cex` 生成三个开发用边界样例：稀有 guard、中间宽度溢出、低位相同但高位符号不同。其 RTL、边界期望及易混淆假设保留在 evaluator；agent 只见匿名实现与接口。这些样例用于检验 CEX 消融，不属于未见测试集。

## 运行协议试验

```bash
.venv/bin/python -m exp run \
  --manifest results/ir-inputs/evaluator/manifest.json \
  --output results/ir-runs \
  --jobs 2 --budget 300 --proof-timeout 300
```

默认六例 × 四种表示 × 一次会话，共 24 个 episode。每个 episode 启动全新的 `codex exec --json --ephemeral` 进程，使用单独空上下文目录和必需的 NetX STDIO MCP。模型、reasoning、provider 和工具版本取自当前配置并记录；认证仍使用当前 Codex 配置，不复制到实验产物。可显式设置 `--model`、`--reasoning`。

默认条件为 `--feedback structured --policy fixed`。消融条件通过 `--feedback plain|none` 选择；动态动作调度通过 `--policy adaptive` 选择。它们均计入 fingerprint，不自动增加 episode 数。`fixed` 提示采用固定工具顺序；`adaptive` 提示模型先尝试 `derive(method='arithmetic')`，随后根据证据自行选择动作。`derive(method='auto')` 另提供可审计的规则回退策略。

批量消融使用 `--feedback-modes none plain structured`，与样例、IR、重复次数做笛卡尔组合，再以固定种子打乱整个矩阵。`--max-episodes` 必须覆盖全部条件，避免把某个反馈模式固定在更早或更晚的运行时段；该选项优先于单个 `--feedback`。

三种模式都返回检查状态和证明范围。`none` 隐藏 CEX 输入，不保留其回放样例；`plain` 返回 CEX 并用于后续样例筛选；`structured` 还把 CEX 送入各 IR 的关系状态更新。因而这里消融的是反例内容及结构化传播，`none` 仍能知道某个候选被反驳。完整等价证据在三种模式下都会保留。

当前 `structured` 的 `check`/`evidence` 还返回 `ir_feedback`，把真实发生的 promoted/refuted/invalidated 状态迁移按 IR 分开记录，每类最多 16 项并附总数及截断标记；同一内容保存在检查工件和事件日志中。delta 绑定候选哈希，明确 `regrouped:false`、`responsibility_localized:false`。目前 CEX 并未自动改变位分组，也未判定哪个内部运算负有责任。Relation IR 对局部或置换位映射返回 ignored，验证器仍保留其真实局部证明范围。

先验收单例、单种表示可使用：

```bash
.venv/bin/python -m exp run \
  --manifest results/ir-inputs/evaluator/manifest.json \
  --output results/ir-pilot \
  --cases s01 --irs word --max-episodes 1 --jobs 1
```

重复比较必须显式扩展额度，例如 `--repeats 3 --max-episodes 72`。完整选择矩阵超过 `--max-episodes` 时直接报错，不截断部分实验条件。默认至多两个进程并发，避免在线验证器在线程间共享 Z3 状态。

父进程监控整个在线时间，覆盖 Codex 启动、网表读取、IR 构建、LLM 和工具调用；到期终止整组进程。随后，独立评测进程对预算内提交的完整、无 guard 候选进行隐藏筛选。所有筛选通过候选按提交顺序共享每个 episode 的最终证明时间预算：每次分配「剩余预算 / 尚待检查候选数」，unknown 后继续后续候选，首次证明成功后停止。隐藏测试与最终证明结果不反馈给恢复 agent。`screen_candidate_seconds` 记录最早通过隐藏筛选候选的提交时间，`proven_candidate_seconds` 单列最终被证明候选的提交时间；证明未决不抹去前者。

在线检查和独立评测共用验证组合：无 guard 的形式检查先给 Z3 最多 2 秒，unknown 时依次尝试精确算术基、字级引理组合及 Yosys/ABC。两个算术阶段各取当时剩余预算的一半，最多 60 秒；总预算包含编译。guard 保持原来的条件 Z3 检查。反例必须映回完整输入并回放，局部证明保持原 scope。字级切分的抽象反例不能作为原设计的反例；只有所有引理及完整剩余逻辑均获证才接受组合证明。

字级组合仍未决时，还会穷尽至多 4 位的小控制输入域，每个分支都必须完整
获证；相同的分支仅在网表、端口、候选和常数指纹完全一致时复用证明。此阶段
使用当时余下预算的 80%，最多 120 秒，之后才回退 ABC。在线单次 `check`
上限为 55 秒，最终证明沿用独立预算。

可选环境变量 `NETX_AMULET` 指向自行编译的 AMulet 2.2 可执行文件。它只接受
两个独立、等宽输入字的完整乘积，在每次调用中检查 AIGER 输入和输出位序，
并生成证书、约束及规格文件到 `results/ir/verification/`。只接受明确成功状态，
工具超时或拒绝仍是 unknown。运行配置记录可执行文件哈希，运行中更换该
文件会使 episode 无效。未设置时跳过此可选后端。开发使用的源码版本与构建
记录保存在 `docs/research/measurements/iccad2022/amulet-build.json`；编译需要 GMP
开发头文件和库，未对系统环境进行全局安装。

`derive` 返回 episode 内稳定的 `ref_id`，通过 `propose(refs={输出名: ref_id})` 提交。大表达式保存在服务器工件中，工具仅返回摘要；小表达式仍可内联。引用绑定输出位映射、宽度及 guard，低位引用不能直接冒充完整输出。`full_candidate` 和符号 variants 是从原始整数语法重建的全宽假设，需要独立验证。

## 证据、断点与汇总

每个 episode 保留：

- `episode.json`：输入与代码哈希、配置、版本、prompt、fingerprint、启动和退出状态。
- `state.json`、`hypotheses/`、`checks/`、`events.jsonl`：NetX 候选、在线检查、CEX 和工具事件。
- `agent.events.jsonl`、`agent.stderr.log`：增量记录可观察客户端事件和错误日志；reasoning 内容不保存。
- `evaluation.json`：完整候选资格、隐藏筛选、最终证明、时长与 token 数。

只读 sandbox 本身不提供信息隔离。Code Mode host 保持开启以路由 MCP 工具；它本身不开放 shell 或文件权限。全局审批策略保持 `never`；NetX server 默认审批模式为 `prompt`，仅用户已明确授权的七个 allowlist 工具逐项设置 `approval_mode="approve"`，不扩大到其他服务器或工具。`auto` 只是默认判定，不表示预先批准。Runner 同时禁用当前 CLI 存在的 shell、网络浏览、其他 MCP、插件、app、memory 和子 agent 等能力，并审计客户端工具事件与服务器事件。调用非 NetX 工具、缺少 `open` 证据或发现代码发生变化的 episode 标记为 invalid，不能计入成功恢复。首次正式批次仍应通过 MCP 工具目录验收；本入口不会把工具启动失败当作盲测成功。

```bash
.venv/bin/python -m exp run \
  --manifest results/ir-inputs/evaluator/manifest.json \
  --output results/ir-runs --resume

.venv/bin/python -m exp report results/ir-runs
```

`--resume` 只复用 fingerprint 完全匹配且评测完成的结果。输入、代码、模型、reasoning、版本、prompt、budget、反馈或调度条件改变都会生成新 fingerprint。不覆盖已有的不匹配或未完成证据；需要重新执行这类 episode 时使用新的输出目录。

`report` 生成 `report.json` 和 `report.md`。筛选率和证明率以所有已尝试 episode 为分母，包括 invalid、timeout 和无候选；另外报告 valid-only 证明率。不同研究条件不会混在同一组统计。timeout 与 proven 可同时出现：候选在在线预算内提交、进程随后到期，独立评测仍可能证明该候选。缺失的 token 用量标记为未知；已知总和只表示下界。报告同时记录展开后的表达式运算数、不同子表达式和门数之比，以及候选提交和 CEX 使用情况。功能等价不自动表示得到简洁语义，不能把门级转写记成压缩成功。

可单独重做某个已结束 episode 的评测：

```bash
.venv/bin/python -m exp evaluate /absolute/path/to/episode --proof-timeout 300
```

该操作只更新评测产物，保持在线候选与 CEX 不变。不同最终证明预算的结果不通过原配置的 resume 检查。

## 传统语义恢复基线

### ICCAD 2022 与论文数据对照

ICCAD 2022 的逐例计时采用 `all30` 的全部 30 个 implementation。
用统一入口 `prepare-cases` 将 inventory 中
`provenance.dataset == "iccad2022"` 的案例准备到独立目录；恢复进程仅
接收匿名实现。`run --cases` 必须显式传入准备后 manifest 的全部 30 个
case ID，不能依赖默认的前六例选择。

```bash
.venv/bin/python -m exp prepare-cases --inventory results/inventory.json \
  --cases CASE_ID_1 CASE_ID_2 --output results/ir-prepared --timeout 60
```

本轮冻结的条件为 `--irs relation --policy adaptive --feedback structured
--budget 300 --proof-timeout 300 --jobs 2 --max-episodes 30`，每题一次。
实际完整调用保存在运行目录的 `invocation.json`，输入、模型和代码指纹
保存在 `matrix.json`。WolFEx 采用作者论文 Table II 的 W-f 数据，不运行
本地 WolFEx 或用单组件符号基线替代。原表及来源说明位于
`docs/research/measurements/iccad2022/wolfex-table2.csv` 和同目录的
`wolfex-source.json`。

汇总已有实验不调用模型或验证器：

```bash
.venv/bin/python exp/legacy/report_iccad2022.py \
  results/ir/iccad2022-bb9b38d --require-complete
```

默认输出在运行目录的 `comparison/`，包括全部 30 行 CSV、JSON、Markdown
和首次评测完成时间。去掉 `--require-complete` 可查看进度，未开始或未结束
的题目仍占一行。可加 `--plot` 导出 PNG/PDF；该选项另需 matplotlib，
不属于恢复进程的依赖。总用时包括准备、完整在线会话和最终独立评测，
候选提交时间另列；论文超时保留为 TO，不填成测得的完成时间。

现有导出 RTL 的 ICCAD 2022 cost 通过统一入口计算：

```bash
.venv/bin/python -m exp cost \
  --comparison results/ir/recovery-comparison/comparison.json \
  --run recovery-v5-llm \
  --manifest results/ir/iccad2022-prepared/evaluator/manifest.json \
  --wolfex docs/research/measurements/iccad2022/wolfex-table2.csv \
  --output results/ir/recovery-v5-cost
```

计数器支持 NetX 显式位宽导出的语法，按 2022-05-12 修订规则统计源代码
中的运算，保留共享定义、按位运算的位宽权重以及零移位。输出逐例
CSV/JSON/Markdown 和逐赋值审计，校验候选 RTL 与原始输入网表的哈希。
cost 降幅的分母为原始 primitive 实例数；证明状态保持原样，不运行恢复
或等价验证，也不把 cost 门槛通过当作正确性通过。

新 `run` 默认在验收后使用固定 WolFEx 独立复现后端进行化简（`--simplifier wolfex`），预算由 `--simplify-timeout`
控制，设为 0 可关闭。`--accept-timeout` 显式允许已抽样通过且无已知 CEX
的完整 TO 候选进入化简，仍保留未证明状态。已有冻结结果可用 `simplify`
子命令处理，详见 [语义化简流程](semantic-simplification.md)。

Agent 的提示词、运行控制和 MCP 会话集中在 `netx/agent/`，MCP 启动命令为
`netx-mcp` 或 `python -m netx.agent.mcp`。化简、计分和原生后端组件集中在
`netx/simplify/`，批量报告放在 `exp/reports/`。旧自研实现保留在
`netx/simplify/experimental/`，需显式选择 `--simplifier egraph` 或 `--simplifier rewrite`。

### 本地多项式组件

```bash
.venv/bin/python -m exp symbolic \
  --manifest results/ir-inputs/evaluator/manifest.json \
  --case-id s01 --timeout 60 --proof-timeout 300 \
  --output results/symbolic-s01.json
```

`symbolic` 按 4/8/10/16/32/…/W 位的固定计划调用现有多项式组件，从保留的整数语法生成全宽候选及最多 8 个符号解释。全宽采样、在线检查和 CEX 回放计入恢复时间；最终证明使用独立预算。只有完整宽度重写因时间限制退出时才扩大时间重试，term/memory/grammar 限制分别记录。该组合包含低位推断，但并非完整 WolFEx 复现，不能泛化为所有符号方法。

`--timeout` 控制恢复阶段总预算，上限为 86400 秒；该上限仅用于已冻结、确有时间瓶颈证据的难例。证明超时、规则未覆盖、项数上限均不构成“传统语义恢复耗时 24 小时”的证据。

实验目录中保留候选、CEX、配置和必要日志。可以删除已确认可再生成的输入构建中间文件；不要在清理时删除用于复现的证据。正式结论需要重复会话和独立测试集，24 个 smoke episode 仅验收协议。

## 证明组合诊断

```bash
.venv/bin/python -m exp proof-bridge \
  --output results/ir/proof-bridge --widths 8 16 32 --timeout 30
```

此诊断不调用 LLM，预先冻结两种消去电路结构及结构式 F、简式 G。
每个位宽分别比较直接证明 G、先证 F 再独立证 G、先证 F 再重算模环
等式证据 F=G。每条路径有 30 秒总预算，包含读取、检查和证明；归一化
预处理成本单列。仅 G 被完整证明才记成功。证据模块只支持同位宽
`var/const/add/sub/mul/neg`，不支持的宽度、截断或扩展会被拒绝。
这项结果只评价证明策略，不能记为从未知网表恢复语义的速度。

接口依据：OpenAI 官方 [非交互模式](https://developers.openai.com/codex/noninteractive)、[MCP 配置](https://developers.openai.com/codex/mcp) 和 [配置参考](https://developers.openai.com/codex/config-reference)，以及运行时记录的本机 CLI 版本。
