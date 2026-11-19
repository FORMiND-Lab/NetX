"""Expression minimization via egglog equality saturation + ILP extraction.

This is the WolFEx "RTL expression minimization" stage (paper Sec. IV-F):
egg-style saturation over add/mul algebra, mux hoisting and 0/1-guard
rules, then a DAG-cost extraction. Because the contest cost counts each
operator occurrence in the emitted Verilog and wires are free, extraction
minimizes the *shared* operator count over all POs jointly: an ILP over
e-nodes (scipy/HiGHS) with acyclicity levels, greedy fallback.
"""

from __future__ import annotations

import json
import random

from .ast import (BITWISE, Add, Cmp, Const, Eq, Expr, Ite, Mod2k, Mul, Ne, Neg, Pow,
                  Shl, Shr, Sub, Var, children, cost, evaluate)
from .share import shared_cost

_CMP = {"<": "ELt", "<=": "ELe", ">": "EGt", ">=": "EGe"}
_CMP_INV = {v: k for k, v in _CMP.items()}

DATATYPE = """
(datatype E
  (ENum i64)
  (EVar String)
  (EAdd E E)
  (ESub E E)
  (EMul E E)
  (ENeg E)
  (EShl E E)
  (EShrK E i64)
  (ELt E E)
  (ELe E E)
  (EGt E E)
  (EGe E E)
  (EEq E E)
  (ENe E E)
  (EIte E E E)
  (EModK E i64)
  (EPowK E i64))
(relation Boolish (E))
(relation IsRoot (String E))
"""

RULES = """
(rewrite (EAdd a b) (EAdd b a))
(rewrite (EMul a b) (EMul b a))
(rewrite (EAdd (EAdd a b) c) (EAdd a (EAdd b c)))
(rewrite (EMul (EMul a b) c) (EMul a (EMul b c)))
(rewrite (EAdd a (ENum 0)) a)
(rewrite (EMul a (ENum 1)) a)
(rewrite (EMul a (ENum 0)) (ENum 0))
(rewrite (ESub a b) (EAdd a (ENeg b)))
(rewrite (EAdd a (ENeg b)) (ESub a b))
(rewrite (ENeg (ENeg a)) a)
(rewrite (ENeg a) (EMul (ENum -1) a))
(rewrite (EMul (ENum -1) a) (ENeg a))
(rewrite (EMul a (EAdd b c)) (EAdd (EMul a b) (EMul a c)))
(rewrite (EAdd (EMul a b) (EMul a c)) (EMul a (EAdd b c)))
(rewrite (EIte c a a) a)
(rewrite (EIte c (EAdd x t) (EAdd y t)) (EAdd (EIte c x y) t))
(rewrite (EAdd (EIte c x y) t) (EIte c (EAdd x t) (EAdd y t)))
(rewrite (EIte c (EMul x t) (EMul y t)) (EMul (EIte c x y) t))
(rewrite (EAdd (ENum a) (ENum b)) (ENum (+ a b)))
(rewrite (EMul (ENum a) (ENum b)) (ENum (* a b)))
(rewrite (ENeg (ENum a)) (ENum (- 0 a)))
(rule ((= e (ELt a b))) ((Boolish e)))
(rule ((= e (ELe a b))) ((Boolish e)))
(rule ((= e (EGt a b))) ((Boolish e)))
(rule ((= e (EGe a b))) ((Boolish e)))
(rule ((= e (EEq a b))) ((Boolish e)))
(rule ((= e (ENe a b))) ((Boolish e)))
(rule ((= e (EIte c a b)) (Boolish a) (Boolish b)) ((Boolish e)))
(rule ((= e (EMul a b)) (Boolish a) (Boolish b)) ((Boolish e)))
(rule ((= e (EMul b x)) (Boolish b)) ((union e (EIte b x (ENum 0)))))
(rule ((= e (EIte b x (ENum 0))) (Boolish b)) ((union e (EMul b x))))
(rule ((= e (EAdd (EMul b x) y)) (Boolish b)) ((union e (EIte b (EAdd x y) y))))
(rule ((= e (EAdd base (EMul guard (ESub selected base)))) (Boolish guard))
      ((union e (EIte guard selected base))))
(rule ((= e (EMul b b)) (Boolish b)) ((union e b)))
(rule ((= e (ESub (ENum 1) b)) (Boolish b)) ((union e (EEq b (ENum 0)))))
(rule ((= e (EIte (EEq b (ENum 0)) x y)) (Boolish b))
      ((union e (EIte b y x))))
(rewrite (EAdd p (EMul p q)) (EMul p (EAdd (ENum 1) q)))
(rewrite (ESub p (EMul p q)) (EMul p (ESub (ENum 1) q)))
(rule ((= e (EMul x (EEq b (ENum 0)))) (Boolish b))
      ((union e (EIte b (ENum 0) x))))
(rewrite (ELt a (EAdd b (ENum k))) (ELt (ESub a b) (ENum k)))
(rewrite (ELt (ESub a b) (ENum k)) (ELt a (EAdd b (ENum k))))
(rewrite (ELe a (EAdd b (ENum k))) (ELe (ESub a b) (ENum k)))
(rewrite (ELe (ESub a b) (ENum k)) (ELe a (EAdd b (ENum k))))
(rewrite (EGt a (EAdd b (ENum k))) (EGt (ESub a b) (ENum k)))
(rewrite (EGt (ESub a b) (ENum k)) (EGt a (EAdd b (ENum k))))
(rewrite (EGe a (EAdd b (ENum k))) (EGe (ESub a b) (ENum k)))
(rewrite (EGe (ESub a b) (ENum k)) (EGe a (EAdd b (ENum k))))
(rewrite (ELt a (ESub b (ENum k))) (ELt (ESub a b) (ENum (- 0 k))))
(rewrite (EGt a (ESub b (ENum k))) (EGt (ESub a b) (ENum (- 0 k))))
(rewrite (ELe a (ESub b (ENum k))) (ELe (ESub a b) (ENum (- 0 k))))
(rewrite (EGe a (ESub b (ENum k))) (EGe (ESub a b) (ENum (- 0 k))))
(rewrite (ESub (ESub a b) c) (ESub a (EAdd b c)))
(rewrite (ESub a (EAdd b c)) (ESub (ESub a b) c))
(rewrite (EAdd a (ESub (ENum k) b)) (ESub (EAdd a (ENum k)) b))
"""


def _esc(s: str) -> str:
    return s.replace('"', '\\"')


def to_sexpr(e: Expr) -> str:
    if isinstance(e, Var):
        return f'(EVar "{_esc(e.name)}")'
    if isinstance(e, Const):
        return f"(ENum {e.val})"
    if isinstance(e, Add):
        return f"(EAdd {to_sexpr(e.a)} {to_sexpr(e.b)})"
    if isinstance(e, Sub):
        return f"(ESub {to_sexpr(e.a)} {to_sexpr(e.b)})"
    if isinstance(e, Mul):
        return f"(EMul {to_sexpr(e.a)} {to_sexpr(e.b)})"
    if isinstance(e, Neg):
        return f"(ENeg {to_sexpr(e.a)})"
    if isinstance(e, Shl):
        return f"(EShl {to_sexpr(e.a)} {to_sexpr(e.b)})"
    if isinstance(e, Shr):
        return f"(EShrK {to_sexpr(e.a)} {e.k})"
    if isinstance(e, Cmp):
        return f"({_CMP[e.op]} {to_sexpr(e.a)} {to_sexpr(e.b)})"
    if isinstance(e, Eq):
        return f"(EEq {to_sexpr(e.a)} {to_sexpr(e.b)})"
    if isinstance(e, Ne):
        return f"(ENe {to_sexpr(e.a)} {to_sexpr(e.b)})"
    if isinstance(e, Ite):
        return f"(EIte {to_sexpr(e.c)} {to_sexpr(e.t)} {to_sexpr(e.f)})"
    if isinstance(e, Mod2k):
        return f"(EModK {to_sexpr(e.a)} {e.k})"
    if isinstance(e, Pow):
        return f"(EPowK {to_sexpr(e.a)} {e.k})"
    if isinstance(e, BITWISE):
        raise ValueError("e-graph optimization does not support bitwise, slice or concatenation nodes")
    raise TypeError(e)


def _node_opcost(op: str, payload) -> float:
    if op in ("EAdd", "ESub", "EMul", "EShl", "EShrK", "ELt", "ELe", "EGt",
              "EGe", "EEq", "ENe", "EIte", "ENeg"):
        return 1.0
    if op == "EPowK":
        return max(0, int(payload) - 1)
    return 0.0   # ENum, EVar, EModK


def _shared_double_scales(exprs):
    """Seed extra forms only when both constant products already occur."""
    seen = set()
    scales = {}
    pending = list(exprs)
    while pending:
        expr = pending.pop()
        if expr in seen:
            continue
        seen.add(expr)
        pending.extend(children(expr))
        if not isinstance(expr, Mul):
            continue
        constant, value = (expr.a, expr.b) if isinstance(expr.a, Const) else (expr.b, expr.a)
        if isinstance(constant, Const) and constant.val > 1 and not isinstance(value, Const):
            scales.setdefault((value, constant.val), expr)
    for (value, factor), small in scales.items():
        large = scales.get((value, 2 * factor))
        if large is not None:
            yield f'(union {to_sexpr(large)} {to_sexpr(Add(small, small))})'


def saturate(exprs: dict[str, Expr], bool_vars: set[str],
             node_cap: int = 30_000, iters: int = 8):
    """Run egglog saturation; returns (classes, roots).

    classes: cid -> list of (op, [child cids], payload)
    roots:   po name -> cid
    """
    from egglog.bindings import EGraph

    eg = EGraph()
    prog = [DATATYPE, RULES]
    for v in sorted(bool_vars):
        prog.append(f'(Boolish (EVar "{_esc(v)}"))')
    for name, e in exprs.items():
        prog.append(f'(IsRoot "{_esc(name)}" {to_sexpr(e)})')
    prog.extend(_shared_double_scales(exprs.values()))
    cmds = eg.parse_program("\n".join(prog))
    eg.run_program(*cmds)
    for _ in range(iters):
        eg.run_program(*eg.parse_program("(run 1)"))
        j = json.loads(eg.serialize([]).to_json())
        if len(j["nodes"]) > node_cap:
            break
    j = json.loads(eg.serialize([]).to_json())

    nodes = j["nodes"]
    node_class = {nid: n["eclass"] for nid, n in nodes.items()}

    def prim_val(nid: str):
        op = nodes[nid]["op"]
        if op.startswith('"'):
            return op[1:-1]
        return int(op)

    classes: dict[str, list] = {}
    roots: dict[str, str] = {}
    for nid, n in nodes.items():
        op = n["op"]
        if op == "IsRoot":
            nm = prim_val(n["children"][0])
            roots[nm] = node_class[n["children"][1]]
            continue
        if op == "Boolish" or nid.startswith("primitive-"):
            continue
        cls = n["eclass"]
        ch = n["children"]
        payload = None
        if op == "EVar":
            payload = prim_val(ch[0])
            ch = []
        elif op == "ENum":
            payload = int(prim_val(ch[0]))
            ch = []
        elif op in ("EShrK", "EModK", "EPowK"):
            payload = int(prim_val(ch[1]))
            ch = ch[:1]
        child_cls = [node_class[c] for c in ch]
        classes.setdefault(cls, []).append((op, child_cls, payload))
    return classes, roots


def _extract_ilp(classes, roots, time_limit: float = 25.0,
                 max_enodes: int = 8000):
    """Min shared-operator-count DAG extraction (ILP with level acyclicity)."""
    import numpy as np
    from scipy.optimize import Bounds, LinearConstraint, milp
    from scipy.sparse import coo_matrix

    cids = sorted(classes)
    cix = {c: i for i, c in enumerate(cids)}
    enodes = []       # (cid, op, child_cids, payload)
    members: dict[str, list[int]] = {}
    for c in cids:
        for op, ch, payload in classes[c]:
            members.setdefault(c, []).append(len(enodes))
            enodes.append((c, op, ch, payload))
    E, C = len(enodes), len(cids)
    if E > max_enodes:
        return None
    M = C + 1

    n_int = E + C     # x vars then L vars
    costv = np.zeros(n_int)
    for i, (_c, op, _ch, payload) in enumerate(enodes):
        costv[i] = _node_opcost(op, payload)

    rr, cc_, vv, lbs, ubs = [], [], [], [], []
    nrow = 0

    def add_row(coefs, lb, ub):
        nonlocal nrow
        for j, v in coefs:
            rr.append(nrow)
            cc_.append(j)
            vv.append(v)
        lbs.append(lb)
        ubs.append(ub)
        nrow += 1

    for _nm, rc in roots.items():
        add_row([(i, 1.0) for i in members.get(rc, [])], 1.0, np.inf)
    banned = []
    for i, (c, _op, ch, _p) in enumerate(enodes):
        if c in set(ch):
            banned.append(i)
            continue
        for ccid in set(ch):
            add_row([(j, 1.0) for j in members[ccid]] + [(i, -1.0)],
                    0.0, np.inf)
            # L_parent - L_child - M*x_i >= 1 - M
            add_row([(E + cix[c], 1.0), (E + cix[ccid], -1.0),
                     (i, -float(M))], 1.0 - M, np.inf)

    A = coo_matrix((vv, (rr, cc_)), shape=(nrow, n_int)).tocsr()
    lb = np.zeros(n_int)
    ub = np.ones(n_int)
    ub[E:] = M
    for i in banned:
        ub[i] = 0.0
    integrality = np.concatenate([np.ones(E), np.zeros(C)])
    cons = LinearConstraint(A, np.array(lbs), np.array(ubs))
    res = milp(c=costv, constraints=[cons],
               bounds=Bounds(lb, ub), integrality=integrality,
               options={"time_limit": time_limit, "presolve": True})
    if res.x is None:
        return None
    chosen = {}
    for i, (c, op, ch, payload) in enumerate(enodes):
        if res.x[i] > 0.5:
            if c not in chosen or costv[i] < chosen[c][3]:
                chosen[c] = (op, ch, payload, costv[i])
    return {c: v[:3] for c, v in chosen.items()}


def _extract_greedy(classes, roots):
    """Bellman tree-cost extraction (fallback)."""
    INF = float("inf")
    best: dict[str, float] = {c: INF for c in classes}
    pick: dict[str, tuple] = {}
    for _ in range(len(classes) + 2):
        changed = False
        for c, nodes in classes.items():
            for op, ch, payload in nodes:
                if any(best.get(cc, INF) == INF for cc in ch):
                    continue
                v = _node_opcost(op, payload) + sum(best[cc] for cc in ch)
                if v < best[c]:
                    best[c] = v
                    pick[c] = (op, ch, payload)
                    changed = True
        if not changed:
            break
    if any(best.get(rc, INF) == INF for rc in roots.values()):
        return None
    return pick


def _rebuild(chosen, cid, memo) -> Expr:
    if cid in memo:
        return memo[cid]
    op, ch, payload = chosen[cid]
    memo[cid] = None  # cycle guard (should not trigger with ILP levels)
    args = [_rebuild(chosen, c, memo) for c in ch]
    if any(a is None for a in args):
        raise ValueError("cyclic extraction")
    if op == "EVar":
        e: Expr = Var(payload)
    elif op == "ENum":
        e = Const(payload)
    elif op == "EAdd":
        e = Add(*args)
    elif op == "ESub":
        e = Sub(*args)
    elif op == "EMul":
        e = Mul(*args)
    elif op == "ENeg":
        e = Neg(*args)
    elif op == "EShl":
        e = Shl(*args)
    elif op == "EShrK":
        e = Shr(args[0], payload)
    elif op in _CMP_INV:
        e = Cmp(_CMP_INV[op], *args)
    elif op == "EEq":
        e = Eq(*args)
    elif op == "ENe":
        e = Ne(*args)
    elif op == "EIte":
        e = Ite(*args)
    elif op == "EModK":
        e = Mod2k(args[0], payload)
    elif op == "EPowK":
        e = Pow(args[0], payload)
    else:
        raise ValueError(op)
    memo[cid] = e
    return e


def _equiv_by_eval(a: Expr, b: Expr, widths: dict[str, int],
                   rng: random.Random, n: int = 256) -> bool:
    from .ast import variables
    names = variables(a) | variables(b)
    for _ in range(n):
        env = {nm: rng.getrandbits(widths.get(nm, 32)) for nm in names}
        if evaluate(a, env) != evaluate(b, env):
            return False
    return True


def egg_minimize(exprs: dict[str, Expr], bool_vars: set[str],
                 widths: dict[str, int],
                 node_cap: int = 15_000, ilp_time: float = 25.0,
                 verbose: bool = False) -> dict[str, Expr]:
    """Jointly minimize the shared cost of the PO expressions.

    Returns possibly-rewritten expressions; falls back to the originals on
    any failure or if the result is not cheaper / not equivalent.
    """
    # the s-expr encoding doesn't carry Mod2k's signed flag; skip saturation
    # rather than silently rewrite a signed truncation to unsigned
    def _has_signed_mod(e: Expr) -> bool:
        if isinstance(e, Mod2k) and e.signed:
            return True
        return any(_has_signed_mod(getattr(e, f)) for f in
                   getattr(e, "__dataclass_fields__", ())
                   if isinstance(getattr(e, f), Expr))
    if any(_has_signed_mod(e) for e in exprs.values()):
        return exprs
    try:
        classes, roots = saturate(exprs, bool_vars, node_cap=node_cap)
        chosen = _extract_ilp(classes, roots, time_limit=ilp_time)
        if chosen is None:
            chosen = _extract_greedy(classes, roots)
        if chosen is None:
            return exprs
        out = {}
        memo: dict = {}
        for nm in exprs:
            out[nm] = _rebuild(chosen, roots[nm], memo)
    except Exception as ex:  # noqa: BLE001 - optimization must never break flow
        if verbose:
            print("    egg_minimize failed:", type(ex).__name__, ex)
        return exprs
    rng = random.Random(7)
    for nm in exprs:
        if not _equiv_by_eval(exprs[nm], out[nm], widths, rng):
            if verbose:
                print(f"    egg_minimize: {nm} failed equivalence, keeping original")
            out[nm] = exprs[nm]
    if shared_cost(out) < shared_cost(exprs):
        return out
    return exprs
