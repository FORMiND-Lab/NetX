"""Generate and verify ECO patches, with diagnostic synthesis measurements.

ICCAD2017 support-weight and ICCAD2021 published patch cost are different
objectives. AIG-node and gate counts here are diagnostic proxies; they are not
paper-comparable scores or the official contest metric. The framework audits
actual exported patches with netx.domain.patch_cost after independent proof.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

from ..verify.cec import YOSYS, ABC, _to_aig


def _patch_module(patch, name: str = "patch") -> str:
    """Standalone structural Verilog for `patch.ops` (support = inputs)."""
    outs = [o for (_k, _i, o) in patch.ops]
    root = outs[-1]                              # last op drives the target
    ins_all = {n for (_k, i, _o) in patch.ops for n in i}
    inputs = [s for s in patch.support] or sorted(ins_all - set(outs))
    known = set(inputs) | set(outs)
    extra = sorted(ins_all - known)              # defensive: dangling refs
    inputs = list(inputs) + extra

    def san(n):                                  # verilog-safe identifier
        return "s_" + re.sub(r"\W", "_", str(n))

    lines = [f"module {name}(" + ", ".join(san(i) for i in inputs)
             + f", {san(root)});"]
    for i in inputs:
        lines.append(f"  input {san(i)};")
    lines.append(f"  output {san(root)};")
    for o in outs:
        if o != root:
            lines.append(f"  wire {san(o)};")
    for k, i, o in patch.ops:
        args = ", ".join(san(x) for x in i)
        lines.append(f"  {k} g_{san(o)}({san(o)}, {args});")
    lines.append("endmodule")
    return "\n".join(lines)


def _abc_stats(aig: str, timeout: float = 60.0) -> dict:
    # resyn2 expanded to primitives (the alias lives in abc.rc, not loaded)
    resyn2 = ("balance; rewrite; refactor; balance; rewrite; rewrite -z; "
              "balance; refactor -z; rewrite -z; balance")
    script = f"strash; {resyn2}; {resyn2}; print_stats"
    r = subprocess.run([ABC, "-c", f"read_aiger {aig}; {script}"],
                       capture_output=True, text=True, timeout=timeout)
    out = r.stdout + r.stderr
    m = re.search(r"and\s*=\s*(\d+)", out)
    lev = re.search(r"lev\s*=\s*(\d+)", out)
    return {"aig_nodes": int(m.group(1)) if m else None,
            "aig_levels": int(lev.group(1)) if lev else None, "raw": out}


def exact_realize(session, target, support, max_patterns=200_000, budget_s=30.0):
    """Build a care-correct patch from SAT-certified cubes over the support.

    Cubes generalize many support assignments while excluding every required
    zero. Final onset UNSAT proves completeness; unknown or exhausted budgets
    return None. The historical max_patterns argument now bounds cube count.
    Whole-design CEC remains required by callers before accepting a patch.
    """
    from .session import Patch
    from .formal_inc import _resynth
    r, id2name = _resynth(session, target)
    name2id = {v: k for k, v in id2name.items()}
    try:
        sup_ids = [name2id[n] for n in support]
    except KeyError:
        return None
    cover = r.exact_cubes(sup_ids,max_cubes=max_patterns,budget_s=budget_s)
    if cover is None:return None
    if not cover:return session._finish(Patch(target,"const","0",const=0))
    if any(all(bit is None for bit in cube) for cube in cover):
        return session._finish(Patch(target,"const","1",const=1))
    cubes=[]
    for bits in cover:
        lits=[(support[j],bit==0) for j,bit in enumerate(bits) if bit is not None]
        desc="&".join(f"{'~' if inv else ''}{nm}" for nm,inv in lits)
        cubes.append((None,desc,lits))
    return session._finish(session._build_sop_patch(target,cubes))


def _realize_verified(session, target, support, abc_timeout, max_patterns=200_000):
    """Realise the target function over `support` and CEC it.  Prefer the exact
    SAT-certified cube cover (correct for internal targets with large don't-care sets and
    rare onsets); fall back to sampling + CEGIS refinement if it exceeds the
    safety cap.  Returns the validated Patch, or None."""
    p = exact_realize(session, target, support, max_patterns)
    if p is not None and session.verify(p, abc_timeout)["ok"]:
        return p
    for _ in range(40):
        p = session._realize(target, support)
        res = session.verify(p, abc_timeout)
        if res["ok"]:
            return p
        if not res.get("cex"):
            return None
        session._add_patterns([res["cex"]])
    return None


def patch_size(session, target: str, support: list, timeout: float = 60.0) -> dict:
    """Realise a CEC-verified patch; report diagnostic sizes and support weight."""
    patch = _realize_verified(session, target, support, timeout)
    resource = sum(session.w(x) for x in support)
    if patch is None:
        return {"target": target, "support": list(support),
                "resource_cost": resource, "error": "patch did not verify"}
    if patch.kind == "const" or not patch.ops:
        return {"target": target, "support": list(support),
                "resource_cost": resource, "patch_gates_raw": 0,
                "aig_nodes": 0, "aig_levels": 0, "kind": patch.kind}
    tmp = tempfile.mkdtemp(prefix="netxpatch_")
    try:
        vp = os.path.join(tmp, "patch.v")
        ap = os.path.join(tmp, "patch.aig")
        open(vp, "w").write(_patch_module(patch))
        _to_aig(vp, ap, "patch", max(120.0, timeout))
        st = _abc_stats(ap, timeout)
    finally:
        pass
    return {"target": target, "support": list(support),
            "resource_cost": resource, "patch_gates_raw": len(patch.ops),
            "aig_nodes": st["aig_nodes"], "aig_levels": st["aig_levels"],
            "kind": patch.kind}
