# 困难时序电路试点

研究日期：2026-10-15。

假设：在同一恢复预算下，功能耦合、控制竞争和跨周期依赖可能增加功能抽象恢复的难度。最小试验为六个母设计各两个版本；阶段二、三须等待重复及跨模型证据。

本轮登记 **6 个母设计、12 个样本、12 份唯一输入**，其中真实母设计 4 个、构造母设计 2 个。金标准及行为检查合格 **8/12**，覆盖 4 个母设计，其中真实样本 4 个、构造样本 4 个。合格子集的来源比例须单独报告，不能沿用候选集的三分之二。

严格隔离后的已结束尝试 **10** 次，其中基础设施错误 **2** 次，可用于恢复结果分析 **8** 次；等价且经抽象审核接受 **8** 次。

## 数据验收

| 样本 | 来源/轴 | 门数 | 状态位 | 金标准/验收 | 总构建秒数 | 金标准证明秒数 |
|---|---|---:|---:|---|---:|---:|
| [accumulator_challenge](dataset/accumulator_challenge/evaluator/build.json) | constructed/state | 565 | 76 | qualified | 3.0 | 1.1 |
| [accumulator_control](dataset/accumulator_control/evaluator/build.json) | constructed/state | 429 | 60 | qualified | 2.8 | 0.8 |
| [aes_challenge](dataset/aes_challenge/evaluator/build.json) | real/boundary | 19774 | 700 | proof_timeout | 1812.9 | 1793.2 |
| [aes_control](dataset/aes_control/evaluator/build.json) | real/boundary | 38474 | 700 | proof_timeout | 1817.6 | 1785.6 |
| [dma_challenge](dataset/dma_challenge/evaluator/build.json) | real/control | 8567 | 1457 | proof_timeout | 1803.5 | 1795.9 |
| [dma_control](dataset/dma_control/evaluator/build.json) | real/control | 8439 | 1452 | proof_timeout | 1803.5 | 1795.9 |
| [ibex_challenge](dataset/ibex_challenge/evaluator/build.json) | real/boundary | 3660 | 140 | qualified | 9.0 | 5.9 |
| [ibex_control](dataset/ibex_control/evaluator/build.json) | real/boundary | 3599 | 140 | qualified | 9.0 | 5.9 |
| [packet_challenge](dataset/packet_challenge/evaluator/build.json) | constructed/state | 382 | 57 | qualified | 1.9 | 1.1 |
| [packet_control](dataset/packet_control/evaluator/build.json) | constructed/state | 377 | 57 | qualified | 1.9 | 1.0 |
| [spi_challenge](dataset/spi_challenge/evaluator/build.json) | real/control | 3108 | 470 | qualified | 302.3 | 298.3 |
| [spi_control](dataset/spi_control/evaluator/build.json) | real/control | 3073 | 475 | qualified | 253.1 | 249.1 |

## 模型试点

默认恢复预算每例 1800 秒，独立终验 600 秒；实际预算与模型见 episode。输入构建与金标准证明不占恢复预算。仅使用 shell、Yosys/ABC、仿真和公开网表检查器，没有 NetX 恢复操作。

主表每例取首次未被基础设施中断的尝试，不择优挑选结果。`round2`、`round3` 为补跑；已有完整结果不重复执行。补跑将尚未返回模型输出的 502/503/504 最多重试两次，等待计入原墙钟预算；错误正文脱敏保存，用量缺口仍标为不完整。`round3` 显式直连同一个配置 API，不继承系统 HTTP 代理；这不改变文件或网络隔离。旧中断记录全部保留，不能据后续成功推断旧 503 的根因。输入 tokens 为每次请求计数之和，包含缓存部分，不等于独立输入大小或货币费用。

| 样本 | 模型结果 | 停止原因 | 恢复秒数 | 独立终验秒数 | 已知输入/输出 tokens |
|---|---|---|---:|---:|---:|
| [accumulator_challenge](recovery/round2/accumulator_challenge/episode.json) | [等价且抽象](recovery/round2/accumulator_challenge/evaluation/result.json) | completed | 153.2 | 1.4 | 274814/6370 |
| [accumulator_control](recovery/round1/accumulator_control/episode.json) | [等价且抽象](recovery/round1/accumulator_control/evaluation/result.json) | completed | 108.6 | 1.1 | 192711/4143 |
| [ibex_challenge](recovery/round2/ibex_challenge/episode.json) | [等价且抽象](recovery/round2/ibex_challenge/evaluation/result.json) | completed | 774.7 | 132.8 | 3146156/29862 |
| [ibex_control](recovery/round2/ibex_control/episode.json) | [等价且抽象](recovery/round2/ibex_control/evaluation/result.json) | completed | 451.8 | 161.7 | 1873714/18194 |
| [packet_challenge](recovery/round2/packet_challenge/episode.json) | [等价且抽象](recovery/round2/packet_challenge/evaluation/result.json) | completed | 185.6 | 91.3 | 451397/7117 |
| [packet_control](recovery/round2/packet_control/episode.json) | [等价且抽象](recovery/round2/packet_control/evaluation/result.json) | completed | 218.3 | 283.6 | 623353/8391 |
| [spi_challenge](recovery/round3/spi_challenge/episode.json) | [等价且抽象](recovery/round3/spi_challenge/evaluation/result.json) | completed | 1153.1 | 180.9 | 5811297/43891 |
| [spi_control](recovery/round3/spi_control/episode.json) | [等价且抽象](recovery/round3/spi_control/evaluation/result.json) | completed | 1312.9 | 353.9 | 8057279/48611 |

### 逐母设计初步比较

这里只比较首次有效尝试的恢复墙钟时间；包括模型分析和在线工具工作，不包括独立终验。证明器和工具限制也会增加在线成本，不能将全部耗时差异归因于功能恢复难度。比值仅在两版都成功时列出，不把超时当成准确完成时间。

| 母设计 | 对照版 | 挑战版 | 挑战/对照恢复时间 |
|---|---|---|---:|
| accumulator | 等价且抽象 / 1.81 分钟 | 等价且抽象 / 2.55 分钟 | 1.41 |
| aes | 金标准未决 | 金标准未决 | — |
| dma | 金标准未决 | 金标准未决 | — |
| ibex | 等价且抽象 / 7.53 分钟 | 等价且抽象 / 12.91 分钟 | 1.71 |
| packet | 等价且抽象 / 3.64 分钟 | 等价且抽象 / 3.09 分钟 | 0.85 |
| spi | 等价且抽象 / 21.88 分钟 | 等价且抽象 / 19.22 分钟 | 0.88 |

本轮已完成全部 8 个合格输入的单次有效尝试，其中 8 个通过等价与抽象双重验收。这些输入在当前强模型与 30 分钟预算下没有形成恢复失败型难例；时间差异仍可作为后续成本实验的候选信号。一次配对不足以确认难度轴的因果作用，也不足以触发大规模扩充。

调用链错误触发停止后，该批次不再启动其余样本。记录中的 503 来自配置的上游 HTTP 端点；早期 Ibex 中断未保存错误正文，后续 SPI 中断已记录的五次 503 正文均为空，无法据此确定故障根因。未提交候选时不做独立终验；中断时已有候选的检查仅保留为诊断。错误前消耗的时间和已知 tokens 保留，基础设施中断不能作为恢复失败或难度证据。

补跑前的中断记录仍保留，不从成本和基础设施计数中删除：

- [ibex_control](recovery/round1/ibex_control/episode.json)：基础设施错误，provider_http_503，262.6 秒，已知输入/输出 tokens 952128/10177（不完整）。
- [spi_control](recovery/round2/spi_control/episode.json)：基础设施错误，provider_http_503，707.0 秒，已知输入/输出 tokens 4085787/24373（不完整）。

实际模型配置：`gpt-6-astra` / `high` / 1800 秒。

### 独立终验的证明器差异

下列候选的默认 SMT 归纳检查迟迟未决，评测端在原 600 秒终验预算内，对公开输入和同一候选补做 ABC/PDR 检查或独立重放模型提供的状态断言。重放前核对规范化逻辑、端口、状态位与初值一致；需要时从评测端电路重新生成证明模型。同时核对唯一初始复位假设及全部输出比较，新增关系只能是待证明断言。SPI 的占用上界和有效队列条目关系也是断言，不是输入限制。没有向恢复模型提供参考 RTL 或额外提示。完整证明通过后终止冗余 SMT 进程；各次结果和日志保留在 `formal_attempts` 与相应证明目录。因此不能把 SMT 等待误算为模型恢复失败。表中终验墙钟时间包含人工触发及进程收尾，不用于精确比较证明器性能。

| 样本 | 独立核验方法 | 求解秒数 | 在终验第几秒完成证明 |
|---|---|---:|---:|
| [ibex_challenge](recovery/round2/ibex_challenge/evaluation/formal-replay/result.json) | smtbmc z3; independently replayed model state map | 22.54 | 119.8 |
| [ibex_control](recovery/round2/ibex_control/evaluation/formal-replay/result.json) | smtbmc z3; independently replayed model invariants | 16.67 | 139.0 |
| [packet_challenge](recovery/round2/packet_challenge/evaluation/formal-pdr/result.json) | abc pdr | 1.37 | 67.8 |
| [packet_control](recovery/round2/packet_control/evaluation/formal-pdr/result.json) | abc pdr | 1.34 | 193.0 |
| [spi_challenge](recovery/round3/spi_challenge/evaluation/formal-replay/result.json) | smtbmc z3; independently rebuilt queue and packing invariant proof | 26.14 | 132.6 |
| [spi_control](recovery/round3/spi_control/evaluation/formal-replay/result.json) | smtbmc z3; independently rebuilt occupied-slot invariant proof | 25.62 | 294.9 |

### 排除尝试与传输探测

另外保留 4 次协议无效尝试、2 次传输探测，均不计入上述模型试点或成功率。早期绑定挂载可能暴露母设计名称；虽然没有观察到读取挂载元数据，仍按协议无效排除。现已使用无语义临时路径、管道标准输出以及真实命名空间回归测试。

| 记录 | 类别 | 停止原因 | 秒数 | 已知输入/输出 tokens |
|---|---|---|---:|---:|
| [recovery/invalid-protocol/ibex_challenge](recovery/invalid-protocol/ibex_challenge/episode.json) | 协议无效 | provider_http_503 | 167.8 | 489449/5751（不完整） |
| [recovery/invalid-protocol/ibex_control](recovery/invalid-protocol/ibex_control/episode.json) | 协议无效 | provider_http_503 | 339.1 | 1090176/14388（不完整） |
| [recovery/invalid-protocol/spi_challenge](recovery/invalid-protocol/spi_challenge/episode.json) | 协议无效 | provider_http_503 | 83.9 | 145478/2423（不完整） |
| [recovery/invalid-protocol/spi_control](recovery/invalid-protocol/spi_control/episode.json) | 协议无效 | provider_http_503 | 84.7 | 91957/2812（不完整） |
| [recovery/transport-idle-probe](recovery/transport-idle-probe/episode.json) | 传输探测 | completed | 12.9 | 19873/79 |
| [recovery/transport-probe](recovery/transport-probe/episode.json) | 传输探测 | provider_http_503 | 18.8 | 9888/56（不完整） |

短传输探测成功只表示该次请求链路可用。早期诊断阶段在较长试验再次收到 503 后停止；本轮补跑采用前述有限重试与显式直连策略，始终使用同一模型。

### 用户质疑后的调用链对照

追加检查使用不含电路数据的短请求，不能算作恢复试验。前两条路径重放相同的真实 Codex 请求；第三条运行独立的隔离 CLI 短请求。最初不带 Codex 会话头的手写请求在两条宿主路径均得到 `400/session_required`，已记录并排除出有效路径对照。

| 路径 | HTTP 状态 | 回复 |
|---|---:|---|
| environment_proxy | 200 | READY |
| host_direct | 200 | READY |
| 严格隔离 + 本地转发 | 200 | completed |

[宿主路径对照](recovery/transport-diagnosis/codex-request.json) 与 [隔离请求记录](recovery/transport-diagnosis/isolated/requests.jsonl) 表明这些短请求的路径均可用。早期实验客户端继承了系统代理；后续显式直连的两次 SPI 完整运行均未发生重试。该观察不能确立系统代理或严格隔离与历史 503 的因果关系。首个 503 即终止且缺少错误正文属于早期策略的局限，已在补跑前调整。

## 如何解释这些结果

- `qualified` 只表示数据金标准和已配置的行为检查通过，不是模型恢复成功。state-cut、仿真与 cover 均不替代完整时序证明。
- 门级复制不能成功；静态抽象筛查通过后仍须按冻结的逐族清单提供具体代码证据。正式接受记录绑定候选、输入、单元模型、契约和 recipe。
- 主表的模型结果链接指向独立终验与语义审核后的 `evaluation/result.json`。episode 中内嵌的自动检查结果可能尚未包含补充证明与人工审核，不能替代最终记录。
- 所有样本属于开发集。上游血缘与生成模板是后续留出划分单位；匿名化不构成消除训练记忆的证明。
- 本轮还不能据单次尝试认定某一难度轴的因果效应或 NetX 收益。没有满足重复、跨母设计及跨模型条件前，不扩充至 24 个母设计。

## 配对定义与准备阶段发现

- Ibex：闭合真实乘除单元的加法器与中间寄存器反馈，比较有限资源共享。
- DMA：一位 FSM 的重编码没有产生新输入；采用对齐/非对齐传输的真实参数梯度。它是不同功能配置，不宣称两个参考逐拍等价。
- SPI：保留命令队列、字节通路及 core；显式声明 FSM 后比较 one-hot/binary 编码。
- AES：保留 cipher core、密钥扩展和控制；采用 LUT/Canright S-box 表示对照。此对照不能单独归因于跨边界共享，完整配对等价未经证明时不作为等价变体结论。
- 构造：阈值终止和包重放分别改变参考功能。独立 Python 事务模型与有限轨迹检查覆盖暂停、取消、反压、饱和、提前结束和重放。

实现变体与功能梯度分别计数：Ibex、SPI、AES 各有两个实现配置；DMA 两个功能配置；两个构造母设计各有两个生成配置。母设计数量不随变体数量增加。

- ibex 两版本参考与公开契约哈希相同，各自完整金标准证明均通过，故配对等价由共同参考传递成立；两份输入哈希不同。
- spi 两版本参考与公开契约哈希相同，各自完整金标准证明均通过，故配对等价由共同参考传递成立；两份输入哈希不同。
- [AES S-box 局部配对检查](pair-checks/aes-sbox/result.json)：equiv，覆盖全部输入字节及二进制操作编码；不等于完整 AES 时序配对证明。

## 可达性与指标范围

共享指标只统计外部输出端口的组合锥，遇 FF Q 停止；不能把它当成功能边界的真值。cover 给出从复位可达的存在性轨迹，不证明所有困难机制均已覆盖。下列步数仅对应当前冻结目标，不是电路的最大或最小必要恢复轨迹长度。

| 样本 | 共享/输出锥门数 | 已达 cover 步数 | 构造功能测试 |
|---|---:|---|---|
| accumulator_challenge | 0/1 | 3, 4, 5 | PASS / 768 cycles |
| accumulator_control | 0/1 | 3, 4, 5 | PASS / 768 cycles |
| aes_challenge | 195/7494 | 13 | — |
| aes_control | 194/24013 | 13 | — |
| dma_challenge | 0/0 | 7 | — |
| dma_control | 0/0 | 7 | — |
| ibex_challenge | 5/845 | 3 | — |
| ibex_control | 1/797 | 3 | — |
| packet_challenge | 1/84 | 4, 4 | PASS / 768 cycles |
| packet_control | 1/83 | 4, 4 | PASS / 768 cycles |
| spi_challenge | 640/721 | 2, 5 | — |
| spi_control | 618/695 | 2, 5 | — |

## 证据与复现

每个样本的 `evaluator/build.json` 记录构建 revision、输入/源码哈希、固定上游版本、参数、工具、规模及证明；`agent/` 是唯一恢复输入。`evaluator/gold-proof/` 保存参考证明，`coverage/` 保存可达性轨迹，构造样本的 `functional/` 保存独立功能测试。

本轮原始构建使用四个工作线程，参考验收预算 1800 秒，cover 深度 64、预算 60 秒。下方普通重建入口串行执行，故原始构建墙钟时间仅作运行记录，不能据此比较电路难度。

模型请求及工具过程位于 `recovery/round*/<sample>/`，正式候选与独立判定位于该目录的 `evaluation/`。以 `evaluation/result.json` 为准，不以 episode 内嵌的较早审核副本代替。未知用量不补零，恢复时间与独立终验时间分开。

构建记录中的 revision：`3758e1c94ded095a2af26145b4c514daa8929883`、`db367275a36ec8e1e5899e46c1c366e5e4d0cd58`。

以下构建如实记录 `tracked_changes=true`：accumulator_challenge、accumulator_control、packet_challenge、packet_control。未回写成干净运行；复现时须固定已提交代码重新构建核对。源码哈希、实际 Yosys 脚本和工具版本均保留。

上述构造样本随后在 `79d6865fedbd5a2d06b73a9728950bc6eb45dd0f` 重新构建并证明；逐项核对网表、单元模型、契约、参考 RTL 和源码哈希一致。重建仅用于复现核验，不增加样本或模型尝试数。

构造功能测试在 `79d6865fedbd5a2d06b73a9728950bc6eb45dd0f` 重新运行：提前结束事件改为在实际完成周期计数，取消的计划事务不再视为完成见证。原金标准证明与输入未变。

[维护测试记录](validation.log) 保存验证命令、代码版本及结果。超时清理回归覆盖求解器另建进程组的情形；本轮发现的 AES 超时遗留进程已清理，原未决证明不据预算外计算改写。

固定上游快照：

- `https://github.com/alexforencich/verilog-axi` @ `516bd5dadc3365b7f9e225d2af8fe0b8d804fe53`
- `https://github.com/lowRISC/ibex` @ `5939dabcc41c9568d1df762c563925071f4daec0`
- `https://github.com/lowRISC/opentitan` @ `cfcefae2db13015b6178c40044d9f1c93070bb8c`

```bash
source /opt/oss-cad-suite/environment
.venv/bin/python -m benchmarks.dataset hard-pilot --source-cache /tmp/netx-hard-sources --output-root results/hard-sequential-reproduce/dataset
.venv/bin/python -m exp preflight --output results/hard-sequential-reproduce/recovery/isolation.json
# 仅在金标准合格、模型服务恢复后运行；每例一次，串行停止于服务错误：
.venv/bin/python -m exp recover results/hard-sequential-reproduce/dataset/ibex_control --output results/hard-sequential-reproduce/recovery/round1 --workers 1
.venv/bin/python -m exp report results/hard-sequential-20261015
```

阶段一的数据构建、验证接口和隔离基线已实现；模型完成情况见主表。阶段二的重复/另一模型家族以及阶段三扩充尚未执行。尚未获得重复、跨母设计证据；未决金标准证明仍需解决，不能通过删除路径、降低输出比较范围或用简单样本替换来凑数。

