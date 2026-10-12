"""One authoritative, evidence-linked summary for a hard-circuit pilot."""

import json
from pathlib import Path
import re


def episode_outcome(episode: dict | None, evaluation: dict | None) -> str:
    if not episode:
        return "未运行"
    if episode.get("protocol_valid") is False or not episode.get("inputs_unchanged"):
        return "协议无效"
    termination = episode["termination"]
    if termination.startswith("provider_http_") or termination in {"infrastructure_error", "transport_error"}:
        return "基础设施错误"
    if evaluation:
        status = evaluation.get("formal", {}).get("status")
        if evaluation.get("success"):
            return "等价且抽象"
        if status == "equiv":
            return "抽象审核待定" if evaluation["abstraction"]["status"] == "review_required" else "等价但未通过抽象"
        if status == "different":
            return "存在反例"
        if status == "unknown":
            return "验证超时" if evaluation["formal"].get("timed_out") else "验证未决"
        return "候选/验证错误"
    return "恢复超时" if termination == "recovery_timeout" else "无完整候选"


def usage(episode: dict) -> str:
    return (f"{episode.get('input_tokens', '未知')}/{episode.get('output_tokens', '未知')}"
            + ("（不完整）" if not episode.get("usage_complete") else ""))


def write_report(run: Path) -> Path:
    rows = []
    all_attempts, selected_paths = [], {}
    for path in sorted((run / "dataset").glob("*/evaluator/build.json")):
        record = json.loads(path.read_text())
        sample = path.parents[1]
        attempts = []
        for episode_path in sorted((run / "recovery").glob(f"round*/{sample.name}/episode.json")):
            episode = json.loads(episode_path.read_text())
            evaluation_path = episode_path.parent / "evaluation/result.json"
            evaluation = json.loads(evaluation_path.read_text()) if evaluation_path.exists() else None
            attempts.append((episode_path, episode, evaluation, episode_outcome(episode, evaluation)))
        attempts.sort(key=lambda x: x[1].get("started_utc", ""))
        all_attempts += attempts
        if attempts:
            # Choose the first uninterrupted trial, never the best outcome.
            chosen = next((a for a in attempts if a[3] not in {"基础设施错误", "协议无效"}), attempts[-1])
            selected_paths[sample.name], episode, evaluation, outcome = chosen
        else:
            episode, evaluation, outcome = None, None, "未运行"
        rows.append((sample, record, episode, evaluation, outcome))
    families = {r[1]["family"] for r in rows}
    unique = {r[1]["input_sha256"] for r in rows if r[1].get("input_sha256")}
    qualified = sum(r[1]["status"] == "qualified" for r in rows)
    qualified_families = {r[1]["family"] for r in rows if r[1]["status"] == "qualified"}
    accepted = sum(r[4] == "等价且抽象" for r in rows)
    attempted = len(all_attempts)
    infrastructure = sum(a[3] == "基础设施错误" for a in all_attempts)
    usable = sum(r[2] is not None and r[4] not in {"基础设施错误", "协议无效"} for r in rows)
    real_families = {r[1]["family"] for r in rows if r[1]["origin"] == "real"}
    qualified_real = sum(r[1]["status"] == "qualified" and r[1]["origin"] == "real" for r in rows)
    lines = ["# 困难时序电路试点", "", "研究日期：2026-10-15。", "",
             "假设：在同一恢复预算下，功能耦合、控制竞争和跨周期依赖可能增加功能抽象恢复的难度。最小试验为六个母设计各两个版本；阶段二、三须等待重复及跨模型证据。", "",
             f"本轮登记 **{len(families)} 个母设计、{len(rows)} 个样本、{len(unique)} 份唯一输入**，其中真实母设计 {len(real_families)} 个、构造母设计 {len(families)-len(real_families)} 个。金标准及行为检查合格 **{qualified}/{len(rows)}**，覆盖 {len(qualified_families)} 个母设计，其中真实样本 {qualified_real} 个、构造样本 {qualified-qualified_real} 个。合格子集的来源比例须单独报告，不能沿用候选集的三分之二。", "",
             f"严格隔离后的已结束尝试 **{attempted}** 次，其中基础设施错误 **{infrastructure}** 次，可用于恢复结果分析 **{usable}** 次；等价且经抽象审核接受 **{accepted}** 次。" + ("没有有效试验分母，恢复成功率未定义。" if not usable else ""), "",
             "## 数据验收", "",
             "| 样本 | 来源/轴 | 门数 | 状态位 | 金标准/验收 | 总构建秒数 | 金标准证明秒数 |",
             "|---|---|---:|---:|---|---:|---:|"]
    for sample, record, episode, evaluation, outcome in rows:
        metrics = record.get("metrics", {})
        link = sample.relative_to(run).as_posix()
        lines.append(f"| [{sample.name}]({link}/evaluator/build.json) | {record['origin']}/{record['axis']} | {metrics.get('gates', '—')} | {metrics.get('state_bits', '—')} | {record['status']} | {record.get('seconds', 0):.1f} | {record.get('proof', {}).get('seconds', 0):.1f} |")
    lines += ["", "## 模型试点", "",
              "默认恢复预算每例 1800 秒，独立终验 600 秒；实际预算与模型见 episode。输入构建与金标准证明不占恢复预算。仅使用 shell、Yosys/ABC、仿真和公开网表检查器，没有 NetX 恢复操作。", "",
              "主表每例取首次未被基础设施中断的尝试，不择优挑选结果。`round2`、`round3` 为补跑；已有完整结果不重复执行。补跑将尚未返回模型输出的 502/503/504 最多重试两次，等待计入原墙钟预算；错误正文脱敏保存，用量缺口仍标为不完整。`round3` 显式直连同一个配置 API，不继承系统 HTTP 代理；这不改变文件或网络隔离。旧中断记录全部保留，不能据后续成功推断旧 503 的根因。输入 tokens 为每次请求计数之和，包含缓存部分，不等于独立输入大小或货币费用。", "",
              "| 样本 | 模型结果 | 停止原因 | 恢复秒数 | 独立终验秒数 | 已知输入/输出 tokens |",
              "|---|---|---|---:|---:|---:|"]
    for sample, record, episode, evaluation, outcome in rows:
        if record["status"] != "qualified" and not episode:
            continue
        label = f"[{sample.name}]({selected_paths[sample.name].relative_to(run).as_posix()})" if episode else sample.name
        result_label = outcome
        if evaluation:
            result_path = selected_paths[sample.name].parent / "evaluation/result.json"
            result_label = f"[{outcome}]({result_path.relative_to(run).as_posix()})"
        seconds = f"{episode['recovery_seconds']:.1f}" if episode else "—"
        final_seconds = f"{evaluation['seconds']:.1f}" if evaluation and "seconds" in evaluation else "—"
        lines.append(f"| {label} | {result_label} | {episode['termination'] if episode else '—'} | {seconds} | {final_seconds} | {usage(episode) if episode else '—'} |")
    lines += ["", "### 逐母设计初步比较", "",
              "这里只比较首次有效尝试的恢复墙钟时间；包括模型分析和在线工具工作，不包括独立终验。证明器和工具限制也会增加在线成本，不能将全部耗时差异归因于功能恢复难度。比值仅在两版都成功时列出，不把超时当成准确完成时间。", "",
              "| 母设计 | 对照版 | 挑战版 | 挑战/对照恢复时间 |", "|---|---|---|---:|"]
    for family in sorted(families):
        pair = {r[1].get("variant"): r for r in rows if r[1]["family"] == family}
        if set(pair) != {"control", "challenge"}:
            continue
        labels = []
        for variant in ("control", "challenge"):
            _, record, episode, _, outcome = pair[variant]
            labels.append(f"{outcome} / {episode['recovery_seconds']/60:.2f} 分钟" if episode
                          else "金标准未决" if record["status"] != "qualified" else "未运行")
        ratio = (f"{pair['challenge'][2]['recovery_seconds']/pair['control'][2]['recovery_seconds']:.2f}"
                 if all(r[4] == "等价且抽象" for r in pair.values()) else "—")
        lines.append(f"| {family} | {labels[0]} | {labels[1]} | {ratio} |")
    if qualified and usable == qualified:
        lines += ["", f"本轮已完成全部 {qualified} 个合格输入的单次有效尝试，其中 {accepted} 个通过等价与抽象双重验收。"
                  + ("这些输入在当前强模型与 30 分钟预算下没有形成恢复失败型难例；时间差异仍可作为后续成本实验的候选信号。" if accepted == qualified else "未成功样本仍须区分功能错误、抽象不足与证明器未决，不能统一称为困难电路。")
                  + "一次配对不足以确认难度轴的因果作用，也不足以触发大规模扩充。"]
    if infrastructure:
        lines += ["", "调用链错误触发停止后，该批次不再启动其余样本。记录中的 503 来自配置的上游 HTTP 端点；早期 Ibex 中断未保存错误正文，后续 SPI 中断已记录的五次 503 正文均为空，无法据此确定故障根因。未提交候选时不做独立终验；中断时已有候选的检查仅保留为诊断。错误前消耗的时间和已知 tokens 保留，基础设施中断不能作为恢复失败或难度证据。"]
    previous = [a for a in all_attempts if a[0] not in selected_paths.values()]
    if previous:
        lines += ["", "补跑前的中断记录仍保留，不从成本和基础设施计数中删除：", ""]
        for path, episode, _, outcome in previous:
            lines.append(f"- [{path.parent.name}]({path.relative_to(run).as_posix()})：{outcome}，{episode['termination']}，{episode['recovery_seconds']:.1f} 秒，已知输入/输出 tokens {usage(episode)}。")
    configurations = sorted({(r[2].get("model", "unknown"), r[2].get("effort", "unknown"), r[2].get("budget_seconds", 0))
                             for r in rows if r[2]})
    if configurations:
        lines += ["", "实际模型配置：" + "；".join(f"`{m}` / `{e}` / {s} 秒" for m, e, s in configurations) + "。"]
    alternate_proofs = [r for r in rows if r[3] and r[3].get("formal_attempts")]
    if alternate_proofs:
        lines += ["", "### 独立终验的证明器差异", "",
                  "下列候选的默认 SMT 归纳检查迟迟未决，评测端在原 600 秒终验预算内，对公开输入和同一候选补做 ABC/PDR 检查或独立重放模型提供的状态断言。重放前核对规范化逻辑、端口、状态位与初值一致；需要时从评测端电路重新生成证明模型。同时核对唯一初始复位假设及全部输出比较，新增关系只能是待证明断言。SPI 的占用上界和有效队列条目关系也是断言，不是输入限制。没有向恢复模型提供参考 RTL 或额外提示。完整证明通过后终止冗余 SMT 进程；各次结果和日志保留在 `formal_attempts` 与相应证明目录。因此不能把 SMT 等待误算为模型恢复失败。表中终验墙钟时间包含人工触发及进程收尾，不用于精确比较证明器性能。", "",
                  "| 样本 | 独立核验方法 | 求解秒数 | 在终验第几秒完成证明 |", "|---|---|---:|---:|"]
        for sample, _, _, evaluation, _ in alternate_proofs:
            completed = evaluation["formal_attempts"][-1]["completed_after_seconds"]
            proof_path = selected_paths[sample.name].parent / "evaluation" / evaluation["formal_attempts"][-1]["result_path"]
            lines.append(f"| [{sample.name}]({proof_path.relative_to(run).as_posix()}) | {evaluation['formal']['engine']} | {evaluation['formal']['seconds']:.2f} | {completed:.1f} |")
    excluded = sorted((run / "recovery/invalid-protocol").glob("*/episode.json"))
    probes = sorted((run / "recovery").glob("transport*-probe/episode.json"))
    if excluded or probes:
        lines += ["", "### 排除尝试与传输探测", "",
                  f"另外保留 {len(excluded)} 次协议无效尝试、{len(probes)} 次传输探测，均不计入上述模型试点或成功率。早期绑定挂载可能暴露母设计名称；虽然没有观察到读取挂载元数据，仍按协议无效排除。现已使用无语义临时路径、管道标准输出以及真实命名空间回归测试。", "",
                  "| 记录 | 类别 | 停止原因 | 秒数 | 已知输入/输出 tokens |",
                  "|---|---|---|---:|---:|"]
        for path in excluded + probes:
            episode = json.loads(path.read_text())
            label = path.parent.relative_to(run).as_posix()
            category = "协议无效" if path in excluded else "传输探测"
            lines.append(f"| [{label}]({label}/episode.json) | {category} | {episode['termination']} | {episode['recovery_seconds']:.1f} | {usage(episode)} |")
        lines += ["", "短传输探测成功只表示该次请求链路可用。早期诊断阶段在较长试验再次收到 503 后停止；本轮补跑采用前述有限重试与显式直连策略，始终使用同一模型。"]
    diagnosis = run / "recovery/transport-diagnosis"
    comparison = diagnosis / "codex-request.json"
    if comparison.exists():
        lines += ["", "### 用户质疑后的调用链对照", "",
                  "追加检查使用不含电路数据的短请求，不能算作恢复试验。前两条路径重放相同的真实 Codex 请求；第三条运行独立的隔离 CLI 短请求。最初不带 Codex 会话头的手写请求在两条宿主路径均得到 `400/session_required`，已记录并排除出有效路径对照。", "",
                  "| 路径 | HTTP 状态 | 回复 |", "|---|---:|---|"]
        for row in json.loads(comparison.read_text())["results"]:
            lines.append(f"| {row['route']} | {row.get('http_status', '未知')} | {row.get('text', '—')} |")
        isolated = diagnosis / "isolated/requests.jsonl"
        if isolated.exists():
            for row in map(json.loads, isolated.read_text().splitlines()):
                lines.append(f"| 严格隔离 + 本地转发 | {row.get('http_status', '未知')} | {row.get('status', '—')} |")
        lines += ["", "[宿主路径对照](recovery/transport-diagnosis/codex-request.json) 与 [隔离请求记录](recovery/transport-diagnosis/isolated/requests.jsonl) 表明这些短请求的路径均可用。早期实验客户端继承了系统代理；后续显式直连的两次 SPI 完整运行均未发生重试。该观察不能确立系统代理或严格隔离与历史 503 的因果关系。首个 503 即终止且缺少错误正文属于早期策略的局限，已在补跑前调整。"]
    lines += ["", "## 如何解释这些结果", "",
              "- `qualified` 只表示数据金标准和已配置的行为检查通过，不是模型恢复成功。state-cut、仿真与 cover 均不替代完整时序证明。",
              "- 门级复制不能成功；静态抽象筛查通过后仍须按冻结的逐族清单提供具体代码证据。正式接受记录绑定候选、输入、单元模型、契约和 recipe。",
              "- 主表的模型结果链接指向独立终验与语义审核后的 `evaluation/result.json`。episode 中内嵌的自动检查结果可能尚未包含补充证明与人工审核，不能替代最终记录。",
              "- 所有样本属于开发集。上游血缘与生成模板是后续留出划分单位；匿名化不构成消除训练记忆的证明。",
              "- 本轮还不能据单次尝试认定某一难度轴的因果效应或 NetX 收益。没有满足重复、跨母设计及跨模型条件前，不扩充至 24 个母设计。", "",
              "## 配对定义与准备阶段发现", "",
              "- Ibex：闭合真实乘除单元的加法器与中间寄存器反馈，比较有限资源共享。",
              "- DMA：一位 FSM 的重编码没有产生新输入；采用对齐/非对齐传输的真实参数梯度。它是不同功能配置，不宣称两个参考逐拍等价。",
              "- SPI：保留命令队列、字节通路及 core；显式声明 FSM 后比较 one-hot/binary 编码。",
              "- AES：保留 cipher core、密钥扩展和控制；采用 LUT/Canright S-box 表示对照。此对照不能单独归因于跨边界共享，完整配对等价未经证明时不作为等价变体结论。",
              "- 构造：阈值终止和包重放分别改变参考功能。独立 Python 事务模型与有限轨迹检查覆盖暂停、取消、反压、饱和、提前结束和重放。", "",
              "实现变体与功能梯度分别计数：Ibex、SPI、AES 各有两个实现配置；DMA 两个功能配置；两个构造母设计各有两个生成配置。母设计数量不随变体数量增加。", ""]
    for family in ("ibex", "spi"):
        pair = [r[1] for r in rows if r[1]["family"] == family]
        if (len(pair) == 2 and all(r["status"] == "qualified" for r in pair)
                and pair[0].get("reference_sha256") == pair[1].get("reference_sha256")
                and pair[0].get("contract_sha256") == pair[1].get("contract_sha256")
                and pair[0].get("input_sha256") != pair[1].get("input_sha256")):
            lines.append(f"- {family} 两版本参考与公开契约哈希相同，各自完整金标准证明均通过，故配对等价由共同参考传递成立；两份输入哈希不同。")
    sbox = run / "pair-checks/aes-sbox/result.json"
    if sbox.exists():
        result = json.loads(sbox.read_text())
        lines.append(f"- [AES S-box 局部配对检查](pair-checks/aes-sbox/result.json)：{result['status']}，覆盖全部输入字节及二进制操作编码；不等于完整 AES 时序配对证明。")
    lines += ["", "## 可达性与指标范围", "",
              "共享指标只统计外部输出端口的组合锥，遇 FF Q 停止；不能把它当成功能边界的真值。cover 给出从复位可达的存在性轨迹，不证明所有困难机制均已覆盖。下列步数仅对应当前冻结目标，不是电路的最大或最小必要恢复轨迹长度。", "",
              "| 样本 | 共享/输出锥门数 | 已达 cover 步数 | 构造功能测试 |",
              "|---|---:|---|---|"]
    for sample, record, _, _, _ in rows:
        metrics = record.get("metrics", {})
        log = sample / "evaluator/coverage/proof/engine_0/logfile.txt"
        steps = re.findall(r"Reached cover statement in step (\d+)", log.read_text()) if log.exists() else []
        functional = record.get("functional_test", {})
        tested = f"{functional['status']} / {functional['cycles']} cycles" if functional else "—"
        lines.append(f"| {sample.name} | {metrics.get('shared_output_cone_gates', '—')}/{metrics.get('output_cone_gates', '—')} | {', '.join(steps) or '—'} | {tested} |")
    lines += ["",
              "## 证据与复现", "",
              "每个样本的 `evaluator/build.json` 记录构建 revision、输入/源码哈希、固定上游版本、参数、工具、规模及证明；`agent/` 是唯一恢复输入。`evaluator/gold-proof/` 保存参考证明，`coverage/` 保存可达性轨迹，构造样本的 `functional/` 保存独立功能测试。", "",
              "本轮原始构建使用四个工作线程，参考验收预算 1800 秒，cover 深度 64、预算 60 秒。下方普通重建入口串行执行，故原始构建墙钟时间仅作运行记录，不能据此比较电路难度。", "",
              "模型请求及工具过程位于 `recovery/round*/<sample>/`，正式候选与独立判定位于该目录的 `evaluation/`。以 `evaluation/result.json` 为准，不以 episode 内嵌的较早审核副本代替。未知用量不补零，恢复时间与独立终验时间分开。", "",
              "构建记录中的 revision：" + "、".join(f"`{v}`" for v in sorted({r[1].get('git_revision', 'unknown') for r in rows})) + "。", ""]
    dirty = [r[0].name for r in rows if r[1].get("tracked_changes")]
    if dirty:
        lines += ["以下构建如实记录 `tracked_changes=true`：" + "、".join(dirty) + "。未回写成干净运行；复现时须固定已提交代码重新构建核对。源码哈希、实际 Yosys 脚本和工具版本均保留。", ""]
    reproduced = {r[1]["reproduced_at_revision"] for r in rows if r[1].get("reproduced_at_revision")}
    if reproduced:
        lines += ["上述构造样本随后在 " + "、".join(f"`{v}`" for v in sorted(reproduced))
                  + " 重新构建并证明；逐项核对网表、单元模型、契约、参考 RTL 和源码哈希一致。重建仅用于复现核验，不增加样本或模型尝试数。", ""]
    rechecks = {r[1]["functional_recheck_revision"] for r in rows if r[1].get("functional_recheck_revision")}
    if rechecks:
        lines += ["构造功能测试在 " + "、".join(f"`{v}`" for v in sorted(rechecks))
                  + " 重新运行：提前结束事件改为在实际完成周期计数，取消的计划事务不再视为完成见证。原金标准证明与输入未变。", ""]
    if (run / "validation.log").exists():
        lines += ["[维护测试记录](validation.log) 保存验证命令、代码版本及结果。超时清理回归覆盖求解器另建进程组的情形；本轮发现的 AES 超时遗留进程已清理，原未决证明不据预算外计算改写。", ""]
    sources = {}
    for sample, record, _, _, _ in rows:
        recipe = sample / "evaluator/recipe.json"
        if recipe.exists() and record["origin"] == "real":
            project = json.loads(recipe.read_text())["project"]
            sources[project["upstream_url"]] = project["revision"]
    if sources:
        lines += ["固定上游快照：", ""]
        lines += [f"- `{repo}` @ `{revision}`" for repo, revision in sorted(sources.items())]
        lines.append("")
    lines += [
              "```bash", "source /opt/oss-cad-suite/environment",
              ".venv/bin/python -m benchmarks.dataset hard-pilot --source-cache /tmp/netx-hard-sources --output-root results/hard-sequential-reproduce/dataset",
              ".venv/bin/python -m exp preflight --output results/hard-sequential-reproduce/recovery/isolation.json",
              "# 仅在金标准合格、模型服务恢复后运行；每例一次，串行停止于服务错误：",
              ".venv/bin/python -m exp recover results/hard-sequential-reproduce/dataset/ibex_control --output results/hard-sequential-reproduce/recovery/round1 --workers 1",
              ".venv/bin/python -m exp report results/hard-sequential-20261015", "```", "",
              "阶段一的数据构建、验证接口和隔离基线已实现；模型完成情况见主表。阶段二的重复/另一模型家族以及阶段三扩充尚未执行。尚未获得重复、跨母设计证据；未决金标准证明仍需解决，不能通过删除路径、降低输出比较范围或用简单样本替换来凑数。", ""]
    for sample, record, _, _, _ in rows:
        if record.get("reason"):
            lines += [f"- {sample.name}：{record['reason'][-500:].replace(chr(10), ' ')}"]
    path = run / "report.zh.md"
    path.write_text("\n".join(lines) + "\n")
    return path
