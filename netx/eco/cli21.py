"""Agent-drivable ICCAD-2021 functional-ECO flow (atomic ops over a pickled
Case2021 + accumulated rectifications), the same NetX+agent form as netx.eco.cli.

    python -m netx.eco.cli21 -s DIR load <g1.v> <r2.v> [r1.v]
    python -m netx.eco.cli21 -s DIR <op> '<json-args>'

The orchestration (which bits/wires to rectify, in what granularity) is the
agent-replaceable strategy; the ops below are its building blocks:

  overview                      differing PO bits, candidate internal targets
  rectify   {bit? , g1_bit?}    rectify one differing bit; report support + size
  rectify_all                   rectify every differing bit (default strategy)
  combine                       splice all rectifications, joint-CEC vs R2,
                                report joint patch size, write patch.v
  solve                         rectify_all + combine
  status                        rectifications so far
"""

from __future__ import annotations
from pathlib import Path

import argparse
import json
import os
import pickle
import sys

from .iccad21 import (Case2021, _differing_bits, _forward_reachable, solve_bit,
                      emit_full, emit_patch_multi, emit_patched_full,
                      _joint_patch_aig)


def _state(d):
    return os.path.join(d, "eco21.pkl")


class _St:
    def __init__(self, case_dir):
        self.case_dir = case_dir
        self.bits = None            # [(word, idx, g1_net, r2_net)]
        self.patches = {}           # g1_net -> solve_bit result (patch-only)


def _case(st):
    return Case2021(st.case_dir)


def _bits(st, case):
    if st.bits is None:
        st.bits = _differing_bits(case)
    return st.bits


def overview(st) -> dict:
    case = _case(st)
    bits = _bits(st, case)
    cone = case.candidate_targets([nm for (nm, _i, _g, _r) in bits])
    return {"case": case.name, "n_pi": len(case.g1.pis),
            "g1_gates": len(case.g1.gates),
            "differing_bits": [f"{nm}[{i}]" for (nm, i, _g, _r) in bits],
            "n_candidate_internal_targets": len(cone),
            "note": "rectify each differing bit (function of existing G1 wires); "
                    "patch size = the whole top_eco optimized jointly"}


def _forbid(st, case):
    return _forward_reachable(case.g1, {g for (_n, _i, g, _r) in _bits(st, case)})


def rectify(st, bit: int = None, g1_bit: int = None, budget_s: float = 60.0) -> dict:
    case = _case(st)
    bits = _bits(st, case)
    if g1_bit is None:
        nm, i, g1_bit, r2_bit = bits[bit]
    else:
        nm, i, _g, r2_bit = next(b for b in bits if b[2] == g1_bit)
    r = solve_bit(case, g1_bit, r2_bit, budget_s, forbid_nets=_forbid(st, case))
    if r is None:
        return {"bit": f"{nm}[{i}]", "ok": False, "reason": "no valid patch"}
    st.patches[g1_bit] = {"g1_bit": g1_bit, "patch": r["patch"],
                          "support": r["support"], "n_support": r["n_support"]}
    return {"bit": f"{nm}[{i}]", "ok": True, "n_support": r["n_support"],
            "proven_optimal_support": r["proven_optimal_support"]}


def rectify_all(st, budget_s: float = 60.0) -> dict:
    case = _case(st)
    done, failed = [], []
    for (nm, i, g1_bit, r2_bit) in _bits(st, case):
        r = rectify(st, g1_bit=g1_bit, budget_s=budget_s)
        (done if r["ok"] else failed).append(f"{nm}[{i}]")
    return {"rectified": len(done), "failed": failed}


def combine(st, abc_timeout: float = 180.0) -> dict:
    import tempfile
    from ..verify.cec import _to_aig, _abc_cec
    case = _case(st)
    patches = list(st.patches.values())
    if not patches:
        return {"ok": False, "reason": "nothing rectified yet"}
    tmp = tempfile.mkdtemp(prefix="netx21c_")
    gp = os.path.join(tmp, "patched.v"); rp = os.path.join(tmp, "r2.v")
    open(gp, "w").write(emit_patched_full(case, patches))
    open(rp, "w").write(emit_full(case.r2))
    ga, ra = os.path.join(tmp, "pg.aig"), os.path.join(tmp, "pr.aig")
    _to_aig(gp, ga, "top", abc_timeout); _to_aig(rp, ra, "top", abc_timeout)
    cec, _ = _abc_cec(ga, ra, abc_timeout)
    patch_v = emit_patch_multi(case, patches)
    aig = _joint_patch_aig(patch_v, tmp)
    outp = os.path.join(st.case_dir, "patch.v")
    if cec == "equiv":
        open(outp, "w").write(patch_v)
    return {"ok": cec == "equiv", "cec": cec, "n_targets": len(patches),
            "patch_aig": aig, "patch_v": outp if cec == "equiv" else None,
            "patched_verilog": Path(gp).read_text() if cec == "equiv" else None}


def solve(st, budget_s: float = 60.0) -> dict:
    rectify_all(st, budget_s)
    return combine(st)


def status(st) -> dict:
    return {"case_dir": st.case_dir,
            "rectified_bits": len(st.patches),
            "differing_bits": (len(st.bits) if st.bits is not None else None)}


def targets(st, offset: int = 0, limit: int = 50) -> dict:
    """Page through original-G1 gate outputs that can be rectification points."""
    if offset<0 or not 1<=limit<=500:raise ValueError('invalid target page')
    case=_case(st);bits=_bits(st,case)
    ids=case.candidate_targets(list(dict.fromkeys(n for n,_i,_g,_r in bits)))
    drivers=case.g1.driver_map()
    return {'total':len(ids),'targets':[{'g1_bit':n,'name':case.g1.net_names[n],
            'gate':drivers[n].kind,'fanin':[case.g1.net_names.get(b,str(b)) for b in drivers[n].ins],
            'is_output':n in case.g1.pos} for n in ids[offset:offset+limit]],
            'next_offset':offset+limit if offset+limit<len(ids) else None}


def rectify_target(st, g1_bit: int, budget_s: float = 60.0) -> dict:
    """Try one internal rectification point against all R2 outputs. A successful
    trial replaces pending bit patches; call combine to validate the exported
    patch on the original G1. This is a bounded single-target tactic."""
    from .iccad21 import solve_target
    case=_case(st)
    if g1_bit not in case.g1.driver_map():raise ValueError('choose a gate output from targets')
    result=solve_target(case,g1_bit,budget_s)
    if result is None:return {'ok':False,'reason':'no verified single-target repair found'}
    patch=result['patch']
    st.patches={g1_bit:{'g1_bit':g1_bit,'patch':patch,'support':result['support'],'n_support':result['n_support']}}
    return {'ok':True,'g1_bit':g1_bit,'name':result['target'],'n_support':result['n_support'],
            'proven_optimal_support':result['proven_optimal_support'],'next':'combine for actual exported patch validation'}


_OPS = {"targets":targets,"rectify_target":rectify_target,"overview": overview, "rectify": rectify, "rectify_all": rectify_all,
        "combine": combine, "solve": solve, "status": status}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netx.eco.cli21")
    ap.add_argument("-s", "--session", default=".eco21-session")
    ap.add_argument("op")
    ap.add_argument("args", nargs="*")
    ns = ap.parse_args(argv)
    if ns.op == "load":
        os.makedirs(ns.session, exist_ok=True)
        case_dir = os.path.dirname(os.path.abspath(ns.args[0]))
        st = _St(case_dir)
        with open(_state(ns.session), "wb") as f:
            pickle.dump(st, f)
        print(json.dumps(overview(st), indent=1))
        return 0
    with open(_state(ns.session), "rb") as f:
        st = pickle.load(f)
    fn = _OPS.get(ns.op)
    if fn is None:
        print(json.dumps({"error": f"unknown op {ns.op}; {sorted(_OPS)}"}))
        return 1
    kw = json.loads(ns.args[0]) if ns.args else {}
    try:
        out = fn(st, **kw)
    except Exception as e:      # noqa: BLE001
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 1
    with open(_state(ns.session), "wb") as f:
        pickle.dump(st, f)
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
