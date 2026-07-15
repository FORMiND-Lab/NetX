"""Reference numbers from the WolFEx paper (ICCAD'23), Tables II/III.

Column alignment reconstructed from the PDF text dump; treat as approximate
where marked. W-f = fast setting, W-d = default (best-quality) setting.
None = not reported / unsolved.
"""

# test name -> (W-f cost, W-d cost, W-f time seconds)
WOLFEX_PAPER = {
    "test01": (2, 2, 1.52), "test02": (2, 2, 1.85), "test03": (3, 3, 3.28),
    "test04": (6, 6, 48.28), "test05": (6, 6, 45.47), "test06": (3, 3, 46.78),
    "test07": (10, 8, 47.20), "test08": (4, 4, 68.77), "test09": (3, 3, 152.95),
    "test10": (4, 4, 39.89), "test11": (2, 2, 22.07), "test12": (23, 23, 385.16),
    "test13": (17, 17, 423.41), "test14": (2, 2, 27.83), "test15": (9, 9, 471.63),
    "test16": (5, 5, 62.36), "test17": (9, 7, 62.60), "test18": (8, 7, 4.66),
    "test19": (50, 50, 8.18), "test20": (18, 18, 162.80),
    "test21": (49, 49, 42.97), "test22": (25, 25, 2442.03),
    "test23": (3, 3, 22.73), "test24": (None, None, None),
    "test25": (20, 20, 15.81), "test26": (None, None, None),
    "test27": (None, None, None), "test28": (None, None, None),
    "test29": (115, 69, 1004.93), "test30": (19, 18, 445.20),
}

# gate-level netlist cost (upper bound / fallback), from Table III
GATE_COST = {
    "test01": 35, "test02": 58, "test03": 313, "test04": 7416, "test05": 1290,
    "test06": 4959, "test07": 2845, "test08": 2696, "test09": 7250,
    "test10": 2658, "test11": 1795, "test12": 11127, "test13": 931,
    "test14": 66, "test15": 3468, "test16": 721, "test17": 938, "test18": 94,
    "test19": 1981, "test20": 4836, "test21": 1620, "test22": 9184,
    "test23": 299, "test25": 215, "test29": 688, "test30": 14371,
}
