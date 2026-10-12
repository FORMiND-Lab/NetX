# 用户已知最好 cost 与当前结果的差距

参考值来自 2026-09-23 用户提供的完整 30 例表，作为独立评价目标保存；不注入恢复或化简算法，不当作已证明的理论下界。当前数值来自已冻结的 `simplification-egraph-v1`，本次没有重新恢复、优化或证明电路。

**参考总 cost：499；当前总 cost：1035。13 例相同，1 例更低，16 例更高。**

test07 的当前候选 cost 为 6，其父候选已有全设计等价证明；相对用户表中的 8 更低。参考值保持原样，不用当前结果覆盖。

| 电路 | 用户参考 cost | 当前 cost | 差值 | 当前网表证明 | 搜索记录 |
|---|---:|---:|---:|---|---|
| test01 | 2 | 2 | +0 | equivalent | 当前图内最优 |
| test02 | 2 | 2 | +0 | equivalent | 当前图内最优 |
| test03 | 3 | 3 | +0 | equivalent | 当前图内最优 |
| test04 | 6 | 7 | +1 | unproved | 当前图内最优 |
| test05 | 6 | 6 | +0 | equivalent | 当前图内最优 |
| test06 | 3 | 3 | +0 | equivalent | 当前图内最优 |
| test07 | 8 | 6 | -2 | equivalent | 当前图内最优 |
| test08 | 4 | 4 | +0 | equivalent | 当前图内最优 |
| test09 | 3 | 3 | +0 | unproved | 当前图内最优 |
| test10 | 4 | 4 | +0 | unproved | 当前图内最优 |
| test11 | 2 | 3 | +1 | equivalent | 当前图内最优 |
| test12 | 23 | 23 | +0 | equivalent | 当前图内最优 |
| test13 | 15 | 23 | +8 | equivalent | 当前图内最优 |
| test14 | 2 | 2 | +0 | equivalent | 当前图内最优 |
| test15 | 9 | 23 | +14 | equivalent | 联合求解 unknown |
| test16 | 5 | 7 | +2 | equivalent | 当前图内最优 |
| test17 | 7 | 11 | +4 | equivalent | 当前图内最优 |
| test18 | 6 | 18 | +12 | equivalent | 当前图内最优 |
| test19 | 50 | 133 | +83 | equivalent | 联合提取节点超限 |
| test20 | 18 | 24 | +6 | equivalent | 当前图内最优 |
| test21 | 31 | 45 | +14 | equivalent | 联合提取节点超限 |
| test22 | 25 | 25 | +0 | unproved | 当前图内最优 |
| test23 | 3 | 6 | +3 | equivalent | 当前图内最优 |
| test24 | 89 | 91 | +2 | equivalent | 联合求解 unknown |
| test25 | 19 | 19 | +0 | equivalent | 当前图内最优 |
| test26 | 46 | 47 | +1 | unproved | 当前图内最优 |
| test27 | 48 | 373 | +325 | unproved | e-graph 超时 |
| test28 | 27 | 27 | +0 | equivalent | 当前图内最优 |
| test29 | 15 | 71 | +56 | equivalent | 联合提取节点超限 |
| test30 | 18 | 24 | +6 | equivalent | 当前图内最优 |

“当前图内最优”只覆盖当时进入 e-graph 的表达式及其提取约束，不涵盖所有等价 RTL。例如 test18 为 18，而用户报告已有 cost 6 的结果；若两者功能及计分口径一致，差距要求扩展可生成的等价形式，不能仅靠增加提取时间解决。

最大的正差距来自 test27（+325）、test19（+83）和 test29（+56）。其中 test27 当前仍未证明与原网表等价；较低 cost 的目标本身不能证明其正确性。

实现边界：最多 6 轮饱和、8192 个图表项、联合优化最多 1500 个候选节点及 1.5 秒；e-graph 子进程另有最多 4 秒及 2 GiB 地址空间限制，可能因总预算更早结束。这些数值是当前实现选择，可调整；规则与表达式覆盖范围同样限制结果。

后续评价应同时统计逐例目标差距、正确性状态、优化时间与具体停止原因。优先改善通用关系化简与联合提取，避免只增加超时或以总 cost 的少量下降代替逐例达标。
