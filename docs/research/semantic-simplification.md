# 恢复后的语义化简

当前默认是固定的 WolFEx 独立复现后端：`--simplifier wolfex`。复用已有本地实现的 Rust egg 0.9.5、固定改写规则和 CBC 联合 DAG 提取，不继续扩展自研优化流程。研究重点是 IR 和 CEX 如何帮助 LLM 更快提出更好的 RTL 模板。

这份实现来自本地独立复现，并非论文作者源码。源码、锁定依赖、许可证及来源哈希均在 `netx/simplify/native/`；它不代表完整复现 WolFEx 恢复器，也不保证与论文的未公开规则或时限完全相同。

## 目录与入口

MCP 可复用的化简组件放在 `netx/simplify/`：`pipeline.py` 负责验收和证据，`wolfex.py` 负责类型转换与恒等检查，`native/` 保存固定优化器，`cost.py` 负责表达式导出的计分。旧自研规则、egglog、SMT 提取器与局部证明路径保留在 `experimental/`。批量处理与评测报告移至 `exp/reports/simplify.py` 和 `exp/reports/cost.py`。

首次使用需构建后端，参数指向本机 Rust 工具链与安装 CBC 的前缀目录：

```bash
.venv/bin/python -m exp build-simplifier \
  --cargo /path/to/bin/cargo --cbc-prefix /path/to/cbc-prefix
```

产物、日志与构建清单放在 `results/ir/wolfex-opt-build/`。清单记录源码、可执行文件、实际动态库的哈希及 Rust 版本。可通过 `NETX_WOLFEX_OPT` 指定另一可执行文件；实验仍记录实际文件及依赖身份。后端不可用时明确记录 `unavailable` 并保留原候选，不自动换用其他优化器。

`run` 默认启用 `--simplifier wolfex --simplify-timeout 10`，设 `--simplify-timeout 0` 可关闭。所有实验仍通过 `python -m exp` 运行。

## 类型与证据

流程为：恢复完整候选 → 验收原网表等价性 → 固定后端化简 → 检查并重放与父候选的恒等关系 → 导出。

默认只接收完整且已证明等价的候选。显式传入 `--accept-timeout` 时，也接收独立抽样通过、没有已知 CEX、全设计验证因时间限制返回 unknown 的候选，验收状态为 `accepted_timeout`，原网表等价状态仍为 `unproved`。模拟一致本身不能触发该策略。

后端输入只有类型化表达式及接口，不包括网表参考答案、标签或目标 cost。只有同位宽加、减、乘、取负和 mux 数据分支可在同一模环投影内部表达为整数运算；扩展、切片、比较、移位和位操作保留明确类型边界。所有输出一起提取，最终重新计算实际完整 RTL 的 ICCAD cost。

后端结果只是候选。完整位向量恒等式必须得到 UNSAT，且导出 cost 不增加，才能被采用；保存的证书绑定接口和父子表达式哈希，并独立重放。超时、unknown、错误或 cost 回退均保留父表达式。被拒绝提案的检查结果与最终采用表达式的恒等关系分别记录，避免混淆。

化简产生的证明仅建立与父候选的等价关系，不能补足父候选对网表尚未完成的证明。`compact_wiring` 导出保留显式中间位宽，只省略低位投影的零移位。固定规则和有限搜索得到的是已验证可行结果，不是全局最低 cost 的证明。

## 对冻结候选运行

```bash
.venv/bin/python -m exp simplify \
  --comparison results/ir/recovery-comparison/comparison.json \
  --run recovery-v5-llm \
  --manifest results/ir/iccad2022-prepared/evaluator/manifest.json \
  --output results/ir/simplification-wolfex-v1 \
  --simplifier wolfex --timeout 15 --accept-timeout
```

这不重新运行 LLM 恢复或原网表证明。候选、原始 RTL 与冻结 job 的哈希均需匹配。每例保存 `parent.json`、`before.v`、`after.v`、`expressions.json`、`optimization.json` 和 `result.json`，包括原生请求、输出顺序、响应、日志、实现身份、提案检查、采用结果和重放记录。临时请求文件由明确的 disposable 清单管理。

新实验指纹包括优化器源码、二进制及实际动态库身份；若运行期间优化器身份改变，化简阶段跳过并记录原因，已有恢复证据仍保留。恢复时间、原网表验证时间和化简时间分别记录。

## 历史测量

[先前自研 egraph 的 30 例测量](measurements/iccad2022/simplification-v1.md)为总 cost 1204 → 1035，19 例改善，证明状态为 24 已证明 / 6 未证明。rewrite 消融总 cost 为 1051。这些是历史实验结果，不是当前 WolFEx 适配器的测量。

复现旧实验需显式指定 `--simplifier egraph` 或 `--simplifier rewrite`。这两者继续使用已有的局部恒等式与变换链重放；不作为当前优化器研究路线。

[用户提供的逐例最好 cost](measurements/iccad2022/simplification-target-gap.md)总计 499。该表仅用于评价，既不是已证明下界，也不能输入恢复 worker。
