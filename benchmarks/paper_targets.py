"""Accurate reference costs from WolFEx (Ho et al., ICCAD'23) Table II,
transcribed via `pdftotext -layout` of the paper.

Per case: (orig, ct_best, w_f, w_d, ops) where
  orig    = cost of the original (ground-truth) word-level expression,
  ct_best = lowest cost among the contest-winning teams,
  w_f/w_d = WolFEx fast / default (best-quality) settings,
  ops     = operator multiset of the W-d solution (the budget hint).
None marks an "N/A"/"-" cell in the table.  The true minimum target for a
case is min of the available {orig, ct_best, w_d}.
"""

# (orig, ct_best, w_f, w_d, ops)
TABLE_II = {
    "test01": (None, None, 2, 2, None),
    "test02": (None, None, 2, 2, None),
    "test03": (None, None, 3, 3, None),
    "test04": (None, None, 6, 6, None),
    "test05": (None, None, 6, 6, None),
    "test06": (None, None, 3, 3, None),
    "test07": (None, None, 10, 8, None),
    "test08": (None, None, 4, 4, None),
    "test09": (None, None, 3, 3, None),
    "test10": (6, 4, 4, 4, "A:3,S:1,M:2"),
    "test11": (None, None, 2, 2, None),
    "test12": (23, 23, 23, 23, "A:11,M:12"),
    "test13": (15, 18, 17, 17, "S:4,C:6,LT:5"),
    "test14": (2, 2, 2, 2, "S:1,LT:1"),
    "test15": (9, 12, 9, 9, "A:4,M:2,C:3"),
    "test16": (5, 5, 5, 5, "S:1,LT:1,LE:1,EQ:2"),
    "test17": (7, 7, 9, 7, "A:1,S:2,LT:4"),
    "test18": (6, 12, 8, 7, "A:3,S:1,LT:2"),
    "test19": (91, 91, 50, 50, "A:45,M:2,BS:1,C:43"),
    "test20": (18, 18, 18, 18, "A:6,M:6,C:6"),
    "test21": (45, 55, 49, 49, "A:37,S:2,C:4,SF:2"),
    "test22": (25, 25, 25, 25, "A:12,M:13"),
    "test23": (3, 4, 3, 3, "A:2,C:1"),
    "test24": (93, None, None, None, "A:60,S:1,M:28,SF:3,BS:1"),
    "test25": (21, 90, 20, 20, "S:1,GE:10,LE:10"),
    "test26": (46, None, None, None, "A:13,S:7,M:12,C:2,BS:12"),
    "test27": (48, None, None, None, "A:18,S:5,C:25"),
    "test28": (27, None, None, None, "A:9,M:12,LT:6"),
    "test29": (17, 53, 115, 69, "A:8,S:1,M:1,C:7"),
    "test30": (18, 18, 19, 18, "A:6,M:6,C:6"),
}


def target_min(case: str):
    """Smallest available reference cost (the value to beat/match)."""
    row = TABLE_II.get(case)
    if row is None:
        return None
    orig, ct_best, _wf, w_d, _ops = row
    avail = [x for x in (orig, ct_best, w_d) if x is not None]
    return min(avail) if avail else None
