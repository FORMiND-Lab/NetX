# ICCAD 2022：e-graph 语义化简测量

冻结代码 `93d43896797979f139fc341b1d91e9cdb5be304b`。在原 `recovery-v5-llm` 的同一批 30 份候选上，按相同的 15 秒逐例预算，分别执行 rewrite 与 egraph 两种后处理。LLM 恢复和原网表等价验证没有重跑。

| 方法 | 总 cost | cost 降低例数 | 总后处理耗时(s) |
|---|---:|---:|---:|
| 原导出 RTL | 1204 | — | — |
| rewrite | 1051 | 18 | 9.51 |
| egraph（含定向预处理） | 1035 | 19 | 31.36 |

总 cost 相比原始候选下降 14.04%。egraph 的单例后处理耗时中位数为 0.34s，最大 8.77s；计时包含搜索、验收证据读取、证书重放和保存输出，不包含此前的恢复与原网表验证。

30 例均完成与父候选的恒等式重放。原网表状态保持 24 例已证明、6 例未证明；后者由显式 `--accept-timeout` 接受。29 例完成 e-graph 搜索，test27 达到原生搜索预算，保留已验证的定向化简结果。任何 TO 都没有被升级成等价证明。

| 电路 | 原 cost | rewrite | egraph | 父候选验收 | egraph 总耗时(s) |
|---|---:|---:|---:|---|---:|
| test01 | 3 | 2 | 2 | proved | 0.272 |
| test02 | 3 | 2 | 2 | proved | 0.265 |
| test03 | 4 | 3 | 3 | proved | 0.278 |
| test04 | 12 | 7 | 7 | accepted_timeout | 0.344 |
| test05 | 6 | 6 | 6 | proved | 0.288 |
| test06 | 3 | 3 | 3 | proved | 0.266 |
| test07 | 7 | 6 | 6 | proved | 0.294 |
| test08 | 4 | 4 | 4 | proved | 0.268 |
| test09 | 3 | 3 | 3 | accepted_timeout | 0.260 |
| test10 | 7 | 5 | 4 | accepted_timeout | 0.289 |
| test11 | 4 | 3 | 3 | proved | 0.266 |
| test12 | 23 | 23 | 23 | proved | 0.506 |
| test13 | 23 | 23 | 23 | proved | 0.341 |
| test14 | 2 | 2 | 2 | proved | 0.258 |
| test15 | 28 | 23 | 23 | proved | 2.149 |
| test16 | 7 | 7 | 7 | proved | 0.273 |
| test17 | 12 | 11 | 11 | proved | 0.307 |
| test18 | 25 | 20 | 18 | proved | 1.127 |
| test19 | 217 | 133 | 133 | proved | 2.171 |
| test20 | 24 | 24 | 24 | proved | 0.640 |
| test21 | 62 | 55 | 45 | proved | 2.859 |
| test22 | 25 | 25 | 25 | accepted_timeout | 0.549 |
| test23 | 11 | 6 | 6 | proved | 0.640 |
| test24 | 93 | 93 | 91 | proved | 3.388 |
| test25 | 21 | 19 | 19 | proved | 0.336 |
| test26 | 49 | 47 | 47 | accepted_timeout | 1.616 |
| test27 | 397 | 373 | 373 | accepted_timeout | 8.772 |
| test28 | 30 | 28 | 27 | proved | 0.489 |
| test29 | 75 | 71 | 71 | proved | 1.202 |
| test30 | 24 | 24 | 24 | proved | 0.643 |

每例的原始候选、前后 RTL、优化记录及证书在 `results/ir/simplification-egraph-v1/testNN/`。总表 CSV/JSON 附带导出与父候选哈希，CSV 也保留 WolFEx 论文 fast/default cost。全部 60 份后处理输出（两种引擎各 30 份）通过源码 cost 与独立 DAG cost 复核、导出重建哈希检查和 Yosys 语法检查。

测试：462 passed，3 skipped。规则与限制参见 `docs/research/semantic-simplification.md`。原生依赖为 egglog 14.0.0，Z3 5.1.0.0，SymPy 1.14.0。有限 e-graph 中的最优不代表全局最低 RTL cost；尚有进一步优化空间。

复现：

```bash
.venv/bin/python -m netx.experiment simplify \
  --comparison results/ir/recovery-comparison/comparison.json \
  --run recovery-v5-llm \
  --manifest results/ir/iccad2022-prepared/evaluator/manifest.json \
  --output results/ir/simplification-egraph-v1 \
  --simplifier egraph --timeout 15 --accept-timeout
```

输出目录要求为空；更换目录重跑不会覆盖原始证据。rewrite 对照只替换 `--simplifier` 及输出目录。
