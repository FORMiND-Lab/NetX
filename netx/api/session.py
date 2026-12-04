"""Stateful workspace over one netlist, driven by atomic operations.

A Session owns: the parsed netlist, a persistent counterexample-enriched
sample bank, truncated-rewrite polynomial cache, and the pool of committed
(solved) PO expressions.  Every public method is an atomic operation with
JSON-serializable arguments and results; expressions cross the boundary as
text (netx.expr.parse syntax).

Nothing here decides *strategy* — ordering, Shannon splitting, signed-view
enumeration, refinement loops all belong to the caller (the agent).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
import random
import time

import numpy as np

from ..circuit.netlist import Netlist, Word
from ..circuit.sim import pack_word_values, sim_words, simulate, unpack_word_values
from ..expr import ast
from ..expr.ast import Expr, cost, evaluate, to_string, variables
from ..expr.parse import parse_expr
from ..expr.simplify import simplify
from ..expr.share import shared_cost
from ..poly.extract import ExtractFail, WordVars, poly_extract
from ..poly.rewrite import RewriteBlowup, backward_rewrite
from ..regress.interp import word_interpolate
from ..regress.lcf import lcf_comparator, lcf_ctrl_quadratic, lcf_fit
from ..regress.sr import SRProblem, _search_predicate, symbolic_regression
from ..verify.cec import check_expr, check_expr_bound, signed_env

BANK0 = 96
MAX_PROOF_TIMEOUT = 1800.0


class OpError(ValueError):
    """Raised for caller mistakes (unknown PO, bad expression, ...)."""


def _some(names, limit=12) -> str:
    """A short listing; step views have thousands of state words."""
    names = sorted(names)
    head = ", ".join(names[:limit])
    return f"[{head}{', ...' if len(names) > limit else ''}] ({len(names)} total)"


def recommended_timeouts_for_gates(n_gates: int, total_pi_bits: int = 0) -> dict:
    """Size-derived recommended proof budgets covering both `abc_timeout` and `arithmetic_timeout`."""
    if n_gates <= 5_000:
        abc_s, arith_s, outer_s, cold_s = 45, 30, 120, 15
        min_abc, min_arith = 20, 15
    elif n_gates <= 50_000:
        abc_s, arith_s, outer_s, cold_s = 120, 60, 240, 30
        min_abc, min_arith = 45, 30
    elif n_gates <= 200_000:
        abc_s, arith_s, outer_s, cold_s = 180, 90, 360, 60
        min_abc, min_arith = 60, 45
    else:
        abc_s, arith_s, outer_s, cold_s = 300, 120, 480, 120
        min_abc, min_arith = 120, 60
    return {
        "abc_timeout": abc_s,
        "arithmetic_timeout": arith_s,
        "outer_timeout": outer_s,
        "cold_first_call_extra_s": cold_s,
        "min_recommended_abc_timeout": min_abc,
        "min_recommended_arithmetic_timeout": min_arith,
        "note": (
            f"For {n_gates} gates, use abc_timeout>={abc_s}, arithmetic_timeout>={arith_s}, and "
            f"outer invoke timeout>={outer_s} (first cold check_artifact may spend ~{cold_s}s lowering "
            f"and caching the original AIG). Use audit_cost (<0.5s warm) for exact cost and "
            f"check_artifact(..., sim_only=True) for fast frontend+simulation screening."
        ),
    }


class Session:
    def __init__(self, path: str, seed: int = 0, *, load_overlay: bool = True):
        from ..flow.runner import load_netlist
        self.path = path
        self.seed = seed
        self.rng = random.Random(seed)
        self.states: list[dict] = []
        self.contract: dict = {}
        cells = Path(path).with_name("cells.v")
        if path.endswith(".v") and cells.is_file():
            # A cell-library netlist (the recovery input): its arbitrary-state
            # step view, with state bits as inputs and `<q>.next` outputs.
            from ..circuit.stepview import load_step_view, read_contract
            self.contract = read_contract(Path(path))
            base, self.states = load_step_view(Path(path), cells, self.contract)
        else:
            base = load_netlist(path)
        self.base = base
        self.words: dict[str, Word] = {}      # defined words over base nets
        # Forward recovery: register groups and proved replacements, in the
        # order they were made (the `words` of fold.json beside the netlist).
        self.entries: dict[str, dict] = {}
        self.fold_path = (Path(path).with_name("fold.json")
                          if load_overlay and path.endswith(".v") and cells.is_file() else None)
        self.focus_spec: dict = {}
        self.legal = {c["port"]: c["values"] for c in self.contract.get("input_constraints") or []}
        self.stats = {"abc_cec": 0, "sim_batches": 0, "fit_calls": 0,
                      "rewrites": 0}
        self.t0 = time.time()
        self._view(base)
        if self.fold_path and self.fold_path.is_file():
            # Loaded without proof: a later local check treats these words as
            # free cuts, and the host re-proves every entry in order.
            for name, spec in json.loads(self.fold_path.read_text())["words"].items():
                self._enter(name, spec)

    def original_proof_view(self) -> Session:
        """Reopen the original combinational source without saved word annotations."""
        if self.states or self.focus_spec:
            raise OpError("requires original combinational source")
        fresh = Session(self.path, self.seed, load_overlay=False)
        if fresh.states:
            raise OpError("requires original combinational source")
        fresh.proof_links = {}
        return fresh

    def _view(self, nl) -> None:
        """Make `nl` the netlist every op works on; facts are per view."""
        self.nl = nl
        self._verdicts = {}
        self.widths = {w.name: w.width for w in self.nl.in_words}
        self.bank: list[dict[str, int]] = [self._draw(self.rng) for _ in range(BANK0)]
        # po name -> {"expr": Expr, "signed": [in words], "signed_out": bool,
        #             "status": "verified"|"presumed"}
        self.solved: dict[str, dict] = {}
        self.polys: dict[tuple[str, int], object] = {}

    def _draw(self, rng, small_bits: int | None = None) -> dict[str, int]:
        """One random input assignment; constrained ports draw legal values."""
        return {nm: rng.choice(self.legal[nm]) if nm in self.legal
                else rng.getrandbits(min(w, small_bits) if small_bits else w)
                for nm, w in self.widths.items()}

    # ------------------------------------------------------------------ util
    def _po(self, name: str) -> Word:
        for w in self.nl.out_words:
            if w.name == name:
                return w
        raise OpError(f"unknown PO {name!r}; POs: {_some(w.name for w in self.nl.out_words)}")

    def _bound(self) -> dict[str, Word]:
        """Groups and replacements usable as variables in the base view."""
        return {n: self.words[n] for n in self.entries} if self.nl is self.base else {}

    def _parse(self, s: str, widths: dict[str, int] | None = None) -> Expr:
        if widths is None:
            widths = self.widths | {w.name: w.width for w in self.nl.out_words} | \
                {n: w.width for n, w in self._bound().items()}
        try:
            return parse_expr(s, widths)
        except ValueError as e:
            raise OpError(f"bad expression {s!r}: {e}") from e

    def _check_vars(self, e: Expr, po: str) -> None:
        known = set(self.widths) | set(self.solved) | set(self._bound())
        bad = variables(e) - known
        if bad:
            raise OpError(f"unknown variables {_some(bad)}; usable: input "
                          f"words {_some(self.widths)} and committed POs "
                          f"{_some(self.solved)}")
        if po in variables(e):
            raise OpError(f"expression for {po} may not reference itself")

    def _pi_expr(self, e: Expr) -> Expr:
        from ..flow.wolfex import _substitute_po_vars
        return _substitute_po_vars(
            e, {n: d["expr"] for n, d in self.solved.items()})

    def _support(self, po: Word) -> list[Word]:
        sup = self.nl.support_pis(po.bits)
        return [w for w in self.nl.in_words if sup & set(w.bits)]

    def _fixed_norm(self, fixed: dict | None) -> dict[str, int]:
        fixed = dict(fixed or {})
        for nm, v in fixed.items():
            if nm not in self.widths:
                if "[" in str(nm):
                    extra = " (bit-selects/slices like 'w[i]' are not input word names; pass full input words or group 1-bit inputs with `group()` first)"
                elif nm in self.words:
                    extra = f" (note: {nm!r} is a `define` alias, not a primary input word; pass original input words or group 1-bit inputs with `group()`)"
                else:
                    extra = ""
                raise OpError(f"fixed: unknown input word {nm!r}; usable input words: {_some(self.widths)}{extra}")
            fixed[nm] = int(v) & ((1 << self.widths[nm]) - 1)
        return fixed

    def _sim_po(self, po: Word, envs: list[dict[str, int]]) -> list[int]:
        self.stats["sim_batches"] += 1
        ins = {nm: [e[nm] for e in envs] for nm in self.widths}
        mask = (1 << po.width) - 1
        return [v & mask for v in sim_words(self.nl, ins)[po.name]]

    def _full_envs(self, fixed: dict[str, int], n: int,
                   small_bits: int | None = None,
                   seed=None) -> list[dict[str, int]]:
        rng = random.Random(seed) if seed is not None else self.rng
        envs = []
        base = self.bank if small_bits is None else []
        for b in base[:n]:
            envs.append(dict(b, **fixed))
        while len(envs) < n:
            e = self._draw(rng, small_bits)
            e.update(fixed)
            envs.append(e)
        return envs

    def _viewed(self, env: dict[str, int], signed: set[str],
                use_solved: bool, exclude: set[str]) -> dict[str, int]:
        """Signed-adjusted env, extended with committed PO word values."""
        v = signed_env(env, self.widths, signed)
        if not use_solved:
            return v
        for n, d in self.solved.items():
            if n in exclude or (self._deps(n) & exclude):
                continue
            w = self._po(n)
            val = evaluate(self._pi_expr(d["expr"]), v) & ((1 << w.width) - 1)
            if w.width > 1 and d["signed_out"] and val >> (w.width - 1):
                val -= 1 << w.width
            v[n] = val
        return v

    def _deps(self, name: str) -> set[str]:
        seen: set[str] = set()
        stack = [name]
        while stack:
            n = stack.pop()
            if n not in self.solved:
                continue
            for v in variables(self.solved[n]["expr"]) - set(self.widths):
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
        return seen

    @staticmethod
    def _expr_out(e: Expr) -> dict:
        return {"expr": to_string(e), "cost": cost(e),
                "vars": sorted(variables(e))}

    # ------------------------------------------------------------- inspect
    def _topology_summary(self) -> tuple[dict[str, int], int]:
        from collections import Counter
        hist = Counter(g.kind for g in self.nl.gates)
        lvl: dict[int, int] = {p: 0 for p in self.nl.pis}
        if self.nl.const0 is not None:
            lvl[self.nl.const0] = 0
        if self.nl.const1 is not None:
            lvl[self.nl.const1] = 0
        max_d = 0
        for g in self.nl.topo_gates():
            d = 1 + max((lvl.get(i, 0) for i in g.ins), default=0)
            lvl[g.out] = d
            if d > max_d:
                max_d = d
        return dict(sorted(hist.items())), max_d

    def overview(self) -> dict:
        """Netlist summary: input/output words, cone sizes, solve status.

        Large views (step views list every state bit as a word) report counts
        and the port words only; use `state`, `define`, `cone` and `focus`.
        """
        gate_hist, max_depth = self._topology_summary()
        if len(self.nl.out_words) > 64:
            states = {t["q"] for t in self.states}
            ports = [w for w in self.nl.in_words + self.nl.out_words if w.name.removesuffix(".next") not in states]
            total_pi_bits = sum(w.width for w in self.nl.in_words)
            return {"case": self.nl.name, "path": self.path, "gates": len(self.nl.gates),
                    "primitive_gates": max(0, len(self.nl.gates) - self.nl.assign_buffers),
                    "assign_buffers": self.nl.assign_buffers,
                    "gate_histogram": gate_hist, "max_depth": max_depth,
                    "in_words": len(self.nl.in_words), "out_words": len(self.nl.out_words),
                    "state_bits": len(self.states), "defined_words": sorted(self.words),
                    "focus": self.focus_spec or None,
                    "recommended_timeouts": recommended_timeouts_for_gates(len(self.nl.gates), total_pi_bits),
                    "verification_guidance": (
                        f"Total primary input width is {total_pi_bits} bits (<=24): try bounded recover_rtl(mode='portfolio') first; handwritten candidates verify exhaustively via check_rtl."
                        if (not self.states and total_pi_bits <= 24)
                        else "Start with bounded recover_rtl(mode='portfolio', timeout=60); if proved and <=30% cost, export directly via export_artifact (or simplify via check_rtl_rewrite). For handwritten RTL, call check_rtl directly (it already runs CEX replay, simulation, and cost audit first)."
                    ),
                    "ports": [{"name": w.name, "width": w.width, "input": w.is_input} for w in ports]} | self._entry_summary()
        outs = []
        for w in self.nl.out_words:
            nets, gates = self.nl.fanin_cone(w.bits)
            outs.append({
                "name": w.name, "width": w.width, "cone_gates": len(gates),
                "support": [x.name for x in self._support(w)],
                "solved": w.name in self.solved})
        total_pi_bits = sum(w.width for w in self.nl.in_words)
        verify_hint = (
            f"Total primary input width is {total_pi_bits} bits (<=24): try bounded recover_rtl(mode='portfolio') first; handwritten candidates verify exhaustively via check_rtl."
            if (not self.states and total_pi_bits <= 24)
            else "Start with bounded recover_rtl(mode='portfolio', timeout=60); if proved and <=30% cost, export directly via export_artifact (or simplify via check_rtl_rewrite). For handwritten RTL, call check_rtl directly (it already runs CEX replay, simulation, and cost audit first)."
        )
        return {"case": self.nl.name, "path": self.path,
                "gates": len(self.nl.gates),
                "primitive_gates": max(0, len(self.nl.gates) - self.nl.assign_buffers),
                "assign_buffers": self.nl.assign_buffers,
                "gate_histogram": gate_hist,
                "max_depth": max_depth,
                "in_words": [{"name": w.name, "width": w.width}
                             for w in self.nl.in_words],
                "out_words": outs, "state_bits": len(self.states),
                "defined_words": sorted(self.words), "focus": self.focus_spec or None,
                "recommended_timeouts": recommended_timeouts_for_gates(len(self.nl.gates), total_pi_bits),
                "verification_guidance": verify_hint} | self._entry_summary()

    def _entry_summary(self) -> dict:
        if not self.entries:
            return {}
        return {"groups": sum("group" in e for e in self.entries.values()),
                "replacements": sum("bits" in e for e in self.entries.values()),
                "gates_needed": self._gates_needed()}

    # ------------------------------------------------------ sequential views
    def _net(self, name: str) -> int:
        """A base net by name: a wire, `port[i]`, a state bit or `<q>.next`."""
        ids = getattr(self, "_net_ids", None)
        if ids is None:
            ids = {n: i for i, n in self.base.net_names.items()}
            for w in self.base.in_words + self.base.out_words:
                for i, b in enumerate(w.bits):
                    ids.setdefault(w.name if w.width == 1 else f"{w.name}[{i}]", b)
            self._net_ids = ids
        if name not in ids:
            raise OpError(f"unknown net {name!r}")
        return ids[name]

    def _word(self, name: str) -> Word:
        if name in self.words:
            return self.words[name]
        for w in self.base.in_words + self.base.out_words:
            if w.name == name:
                return w
        raise OpError(f"unknown word {name!r}; define it first or use a port, state bit or `<q>.next`")

    def state(self, offset: int = 0, limit: int = 50) -> dict:
        """State bits in checker order (the index of named_state_map.json)."""
        return {"total": len(self.states), "states": self.states[offset:offset + limit]}

    def define(self, name: str, bits: list[str]) -> dict:
        """Name an ordered word (LSB first) over any nets of the base view.

        Bits are wire names, `port[i]`, state bits (their Q net) or `<q>.next`.
        A defined word can be a cut or a target of `focus`.
        """
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in self.base.net_names.values():
            raise OpError("word names must be identifiers that do not shadow a net")
        if name in self.entries:
            raise OpError(f"{name!r} is a group or replacement")
        nets = [self._net(b) for b in bits]
        if not nets or len(set(nets)) != len(nets):
            raise OpError("a word needs distinct bits")
        self.words[name] = Word(name, nets, True)
        return {"word": name, "width": len(nets)}

    # ------------------------------------------------------ forward recovery
    def _new_name(self, name: str) -> None:
        ports = {w.name for w in self.base.in_words + self.base.out_words}
        if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name in self.base.net_names.values()
                or name in ports or name in self.entries):
            raise OpError(f"{name!r} must be a new identifier: not a net, port, state word, group or replacement")

    def _enter(self, name: str, spec: dict) -> None:
        """Register a group or replacement as a current word (no proof)."""
        self._new_name(name)
        if "group" in spec:
            inputs = {w.name: w for w in self.base.in_words}
            nets = [inputs[m].bits[0] for m in spec["group"]]
        else:
            nets = [self._net(b) for b in spec["bits"]]
        self.words[name] = Word(name, nets, True)
        self.entries[name] = spec

    def _save(self) -> None:
        if self.fold_path:
            temporary = self.fold_path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"words": self.entries}, indent=1) + "\n")
            temporary.replace(self.fold_path)

    def _current_words(self) -> list[Word]:
        """Input words not in a group, then groups and replacements in order."""
        grouped = {m for e in self.entries.values() for m in e.get("group", [])}
        return [w for w in self.base.in_words if w.name not in grouped] + [self.words[n] for n in self.entries]

    def _replaced_nets(self) -> set[int]:
        return {b for n, e in self.entries.items() if "bits" in e for b in self.words[n].bits}

    def _gates_needed(self) -> int:
        """Gates the design still needs once replaced nets are word-level."""
        return len(self.base.fanin_cone(self.base.pos, self._replaced_nets())[1])

    def _block(self, target: Word, expanded=frozenset(), uses=frozenset()):
        """The block of `target`: its logic stopped at the current words,
        which become the free inputs of the view. The logic of `expanded`
        replacements is included instead of cut; `uses` adds current words
        that an expression reads although the logic does not."""
        entries = [self.words[n] for n in self.entries if n not in expanded]
        seen, _ = self.base.fanin_cone(target.bits, {b for w in entries for b in w.bits})
        cuts = [w for w in entries if set(w.bits) & seen]
        named = {w.name for w in cuts}
        cuts += [w for w in self._current_words() if w.name in uses and w.name not in named]
        return self.base.cut([target], cuts, name=self.base.name)

    def _widened(self, target: Word, e: Expr, signed: set[str], expanded: set[str]):
        """The block of `target` through the logic of the `expanded`
        replacements, and `e` with each expanded word replaced by its
        definition (its expression modulo its width, through the other
        expanded words). Signedness is made explicit, so the check has no
        signed words."""
        widths = {w.name: w.width for w in self._current_words()}
        # An earlier expression may read an input bit that was grouped later.
        members = {m: ast.Slice(ast.Var(g), i, i) for g, entry in self.entries.items()
                   for i, m in enumerate(entry.get("group", []))}

        def explicit(x, marked):
            return ast.substitute(x, {v: ast.Mod2k(ast.Var(v), widths[v], True)
                                      for v in variables(x) & set(marked) if widths[v] > 1})
        memo: dict[str, Expr] = {}

        def define(n):
            if n not in memo:
                inner = self._parse(self.entries[n]["expr"], widths | dict.fromkeys(members, 1))
                inner = ast.substitute(explicit(inner, self.entries[n].get("signed", [])), members)
                memo[n] = ast.Mod2k(ast.substitute(inner, {v: define(v) for v in variables(inner) & expanded}),
                                    widths[n], False)
            return memo[n]
        wide = explicit(e, signed)
        wide = ast.substitute(wide, {v: define(v) for v in variables(wide) & expanded})
        return self._block(target, expanded, variables(wide)), wide

    def _values(self, assignment: dict[str, int], names: list[str]) -> dict[str, int]:
        """The current words `names` in the design when the input words and
        groups in `assignment` take its values (other inputs 0)."""
        current = {w.name: w for w in self._current_words()}
        bit = {b: (v >> i) & 1 for n, v in assignment.items() for i, b in enumerate(current[n].bits)}
        words = [Word(n, current[n].bits, False) for n in names]
        base = self.base
        probe = Netlist(base.name, base.n_nets, base.net_names, base.gates, base.pis,
                        [b for w in words for b in w.bits], base.in_words, words, base.const0, base.const1)
        out = sim_words(probe, {w.name: [sum(bit.get(b, 0) << i for i, b in enumerate(w.bits))] for w in base.in_words})
        return {n: out[n][0] for n in names}

    def group(self, name: str, words: list[str]) -> dict:
        """Make one register word from 1-bit input words (state bits or 1-bit
        ports), LSB first; a single word just names that bit. It becomes a
        current word in place of its members: frontier and replace see it
        whole, and expressions use it, not them."""
        self._new_name(name)
        inputs = {w.name: w for w in self.base.in_words}
        grouped = {m for e in self.entries.values() for m in e.get("group", [])}
        bad = [m for m in words if m not in inputs or inputs[m].width != 1 or m in grouped]
        if not words or len(set(words)) != len(words) or bad:
            raise OpError(f"a group needs distinct ungrouped 1-bit input words; not usable: {_some(bad)}")
        self._enter(name, {"group": list(words)})
        self._save()
        return {"word": name, "width": len(words)}

    def retract(self, names: list[str]) -> dict:
        """Undo groups or replacements: remove `names` and every later entry
        whose expression uses a removed word, directly or through another
        removed one. The other entries stay proved: each held for every value
        of the words that bounded it, so also once a removed word's nets are
        driven by their own logic again."""
        unknown = [n for n in names if n not in self.entries]
        if not names or unknown:
            raise OpError(f"not a group or replacement: {_some(unknown)}")
        widths = {w.name: w.width for w in self.base.in_words} | {n: self.words[n].width for n in self.entries}
        removed = set(names)
        for n, e in self.entries.items():
            # Entries are in proof order, so one pass covers chains of uses.
            if n not in removed and "bits" in e and variables(self._parse(e["expr"], widths)) & removed:
                removed.add(n)
        order = [n for n in self.entries if n in removed]
        for n in order:
            del self.entries[n], self.words[n]
        # A context word that is no longer a cut is part of the block anyway.
        for e in self.entries.values():
            for field in ('context','bound_context'):
                if removed & set(e.get(field, [])):
                    e[field] = [c for c in e[field] if c not in removed]
                    if not e[field]:
                        del e[field]
        self._save()
        return {"removed": order, "gates_needed": self._gates_needed()}

    def replace(self, name: str, bits: list[str], expr: str, signed: list[str] | None = None,
                abc_timeout: float = 60.0) -> dict:
        """Replace a block by a word: prove that the nets `bits` (LSB first)
        equal `expr` for every value of the current words that bound their
        logic (input words, groups and earlier replacements), then make `name`
        a current word. `expr` may use current inputs, groups and earlier
        replacements. Every referenced word is included in the free-cut test;
        dependencies always point to earlier entries. Earlier words may also be referenced through
        their actual original nets. If a free-cut proof fails, a bound proof
        can independently certify original-node aliases and exhaust a small
        normalized region; bound_context records the required earlier words.
        Export replays these proofs instead of trusting saved labels.
        When the block has a counterexample, it is
        checked again through the logic of the replacements among its
        bounding words, level by level, so an expression that holds only
        because of how earlier replacements relate the bounding words is
        accepted, with `context` naming the replacements whose logic the
        proof used. A counterexample therefore occurs in the design: its
        bounding-word values are computed from input and state words. The
        proof enumerates every input when the block's words have at most 2^24
        values, uses SCA (Arisca, AMulet2) when the expression is a
        polynomial, and ABC otherwise, SCA and ABC each within `abc_timeout`
        seconds (at most 1800 per backend); the enclosing worker/case deadline
        may stop the call sooner. `proof` names the method. Only `equiv` replaces;
        `undecided` found neither a proof nor a counterexample."""
        if isinstance(abc_timeout, bool) or not isinstance(abc_timeout, (int, float)) or not 0 < abc_timeout <= MAX_PROOF_TIMEOUT:
            raise OpError(f"abc_timeout must be in (0, {MAX_PROOF_TIMEOUT:g}]")
        return self._replace(name, bits, expr, signed, abc_timeout)

    def _replace(self, name, bits, expr, signed, abc_timeout, context=None, bound_context=None) -> dict:
        """`context` None searches for the replacements to widen through, as
        replace does; a list checks through exactly those (R1 replays the
        recorded context)."""
        self._new_name(name)
        nets = [self._net(b) for b in bits]
        if not nets or len(set(nets)) != len(nets):
            raise OpError("replace needs distinct nets")
        driver = self.base.driver_map()
        inputs = {b: (w.name, i) for w in self.base.in_words for i, b in enumerate(w.bits)}
        owner = {b: n for n, e in self.entries.items() if "bits" in e for b in self.words[n].bits}
        problems = []
        for bit, n in zip(bits, nets):
            if n in inputs:
                problems.append(f"{bit} is bit {inputs[n][1]} of input word {inputs[n][0]}")
            elif n in owner:
                problems.append(f"{bit} is already replaced by {owner[n]}")
            elif n not in driver:
                problems.append(f"{bit} has no driving gate (a constant)")
        if problems:
            more = f"; ... ({len(problems)} bits)" if len(problems) > 6 else ""
            raise OpError(
                "replace needs gate-driven nets that are neither inputs nor replaced: "
                + "; ".join(problems[:6]) + more
                + " (omit constant/input/already-replaced bits, or test a full candidate module directly with check_artifact)"
            )
        target = Word(name, nets, False)
        available = {w.name:w.width for w in self._current_words()}
        e = self._parse(expr, available)
        if variables(e)-set(available):
            raise OpError(f"{_some(variables(e)-set(available))} are not current input/group/replacement words")
        try:
            view = self._block(target, uses=variables(e))
        except ValueError as exc:
            raise OpError(str(exc)) from exc
        bounding = {w.name: w.width for w in view.in_words}
        signed_v = set(signed or []) & set(bounding)
        replacements = lambda v: {w.name for w in v.in_words if "bits" in self.entries.get(w.name, {})}

        def check(v, x, marked):
            self.stats["abc_cec"] += 1
            legal = {k: values for k, values in self.legal.items() if k in {w.name for w in v.in_words}}
            return check_expr(v, v.out_words[0], x, signed_inputs=marked, rng=self.rng,
                              abc_timeout=float(abc_timeout), legal=legal)
        expanded = set() if context is None else {c for c in context if "bits" in self.entries.get(c, {})}
        wide, wide_e = self._widened(target, e, signed_v, expanded) if expanded else (view, e)
        used_bound = sorted(variables(e) & self.entries.keys())
        required_bindings = replacements(view) | set(used_bound)
        binding = None
        bound_attempt = None

        def check_bound():
            self.stats["abc_cec"] += 1
            return check_expr_bound(self.base,target,e,[self.words[n] for n in used_bound],
                                    signed_inputs=signed_v,rng=self.rng,
                                    abc_timeout=float(abc_timeout),legal=self.legal)

        if bound_context is not None:
            if (not isinstance(bound_context,list) or not bound_context or
                    any(not isinstance(n,str) for n in bound_context) or
                    len(set(bound_context))!=len(bound_context) or
                    set(bound_context)!=required_bindings or not used_bound or expanded):
                raise OpError('bound_context must exactly identify the earlier bound words and cannot mix with expanded context')
            binding = set(bound_context)
            res = check_bound()  # Recompute every alias/region proof; no saved labels.
        else:
            res = check(wide, wide_e, set() if expanded else signed_v)
            if context is None and res.status != 'equiv' and used_bound:
                attempt = check_bound()
                if attempt.status == 'equiv':
                    res = attempt
                    binding = required_bindings
                else:
                    bound_attempt = {'status':attempt.status,'method':attempt.detail,
                                     'proof_diagnostics':getattr(attempt,'proof_diagnostics',None)}
        # A counterexample may give the bounding words values they never take
        # together; widening ends at input and state words, where it is real.
        while context is None and binding is None and res.status == "cex" and replacements(wide) - expanded:
            expanded |= replacements(wide)
            try:
                wide, wide_e = self._widened(target, e, signed_v, expanded)
            except ValueError as exc:
                raise OpError(str(exc)) from exc
            res = check(wide, wide_e, set())
        if context is None and binding is None and res.status == "equiv" and len(expanded) > 1 and res.detail != "abc":
            # Keep only the definitions the proof needs; enumeration and SCA
            # decide quickly, so each smaller context is tried once.
            for word in sorted(expanded):
                fewer = expanded - {word}
                if not fewer:
                    continue  # the block alone has a counterexample
                smaller, smaller_e = self._widened(target, e, signed_v, fewer)
                attempt = check(smaller, smaller_e, set())
                if attempt.status == "equiv":
                    expanded, wide, res = fewer, smaller, attempt
        # No counterexample within the ABC budget is not a proof: undecided.
        out = {"word": name, "status": "undecided" if res.status == "presumed" else res.status, "width": len(nets),
               "inputs": sorted(bounding), "block_gates": len(view.gates)}
        if getattr(res, 'proof_diagnostics', None):
            out['proof_diagnostics'] = dict(res.proof_diagnostics,
                view_scope='selected final bound view; intermediate widening/context-reduction checks are not included')
        if expanded:
            out |= {"context": sorted(expanded), "context_gates": len(wide.gates)}
        if binding is not None:
            out['bound_context'] = sorted(binding)
            out['proof_binding_scope'] = 'original physical word nets; earlier definitions and alias certificates must be reproved on export'
        if bound_attempt is not None:
            out['bound_attempt'] = bound_attempt
        if res.status == "equiv":
            self._enter(name, {"bits": list(bits), "expr": expr} | ({"signed": sorted(signed_v)} if signed_v else {}) |
                        ({"context": sorted(expanded)} if expanded else {}) |
                        ({"bound_context": sorted(binding)} if binding is not None else {}))
            self._save()
            return out | {"proof": res.detail, "gates_needed": self._gates_needed()}
        if res.cex is not None:
            # Bounded by input words and groups only, the counterexample is
            # one the design produces; report it at the bounding words.
            out["cex"] = self._values(res.cex, sorted(bounding)) if binding is not None else (res.cex if replacements(wide) else self._values(res.cex, sorted(bounding)))
        return out

    def alias_candidates(self, word: str, offset: int = 0, limit: int = 32) -> dict:
        """Propose original output-cone nets equal to bits of an earlier replacement.

        Deterministic raw-input sampling proposes positive and inverted aliases;
        it establishes no identity. The returned replace_arguments describe one
        bounded batch. Choose its name and call replace to prove it before use.
        Page again after admission: replaced nets disappear from the candidate
        list. Finalize must reprove all definitions and actual output wiring.
        """
        from netx.verify.bound_aliases import _discover, MAX_BOUND_BITS
        from netx.expr import ast
        if (type(offset) is not int or offset < 0 or type(limit) is not int
                or not 1 <= limit <= 32):
            raise OpError('alias candidate offset must be nonnegative and limit in 1..32')
        if word not in self.entries or 'bits' not in self.entries[word]:
            raise OpError('alias candidates require an earlier replacement word')
        bound = self.words[word]
        if not 1 <= bound.width <= MAX_BOUND_BITS:
            raise OpError(f'alias candidate word width must be in 1..{MAX_BOUND_BITS}')
        target = Word('__alias_search_outputs__', list(self.base.pos), False)
        try:
            rows = _discover(self.base, target, [bound])
        except (ValueError, KeyError) as exc:
            raise OpError(str(exc)) from exc
        replaced = self._replaced_nets()
        rows = [r for r in rows if r['net'] not in replaced]
        page = rows[offset:offset+limit]
        proposal = None
        if page:
            parts = [(ast.Slice(ast.Var(word), r['bit'], r['bit']), 1)
                     for r in reversed(page)]
            packed = ast.Concat(tuple(parts))
            mask = sum(1 << i for i, r in enumerate(page) if r['inverted'])
            # Share all bit inversions as one exact packed-word operation.
            expression = ast.BitXor(packed, ast.Const(mask)) if mask else packed
            proposal = {'bits': [self.base.net_names[r['net']] for r in page],
                        'expr': ast.to_string(expression)}
        return {'status': 'candidate', 'word': word, 'aliases': page,
                'total_candidates': len(rows), 'offset': offset,
                'next_offset': offset+limit if offset+limit < len(rows) else None,
                'replace_arguments': proposal,
                'scope': '1024 deterministic raw-input samples; no equivalence or cost-reduction claim',
                'admission': 'Supply a fresh name to replace; only a proved result admits these nets. Re-page from offset 0 after admission.'}

    def locate(self, expr: str, width: int, signed: list[str] | None = None, patterns: int = 2048,
               limit: int = 3) -> dict:
        """Find the nets that carry each bit of `expr`, an expression over the
        current words: random simulation with the current words free, as
        replace checks them. For bit i it lists unreplaced named nets equal to
        that bit on every pattern, or to its complement (`inverted`), most
        read first. `direct` / `complement` give one net per bit, preferring
        the earliest same-polarity source along buffer/inverter chains so
        the cut also separates sibling fanouts. Current word boundaries
        are never crossed. Simulation only: prove a match with replace."""
        if not 0 < width <= 4096 or not 64 <= patterns <= 1 << 16:
            raise OpError("width must be in 1..4096 and patterns in 64..65536")
        current = {w.name: w for w in self._current_words()}
        widths = {n: w.width for n, w in current.items()}
        e = self._parse(expr, widths)
        if variables(e) - set(widths):
            bad = variables(e) - set(widths)
            alias_note = (
                " (note: `define` aliases are not current cut words; reference input/group/replaced words directly "
                "or verify a full candidate Verilog module directly with `check_artifact`)"
                if bad & set(self.words) else ""
            )
            raise OpError(f"unknown variables {_some(bad)}; usable current words: {_some(widths)}{alias_note}")
        lanes, index, values = self._signatures(current, (patterns + 63) // 64)
        env = {n: unpack_word_values(current[n], values, lanes * 64) for n in variables(e)}
        signed_v = set(signed or []) & set(env)
        mask = (1 << width) - 1
        results = [evaluate(e, signed_env({n: env[n][p] for n in env}, widths, signed_v)) & mask
                   for p in range(lanes * 64)]
        bits = pack_word_values(Word("expr", list(range(width)), False), results, lanes)
        ones = np.full(lanes, np.uint64(0xFFFFFFFFFFFFFFFF))
        names, rows, all_matches, constant = self.base.net_names, [], [], []
        available = {n for nets in index.values() for n in nets}
        driver = self.base.driver_map()

        def cut_source(net):
            # Selecting a high-fanout copy leaves its source and sibling
            # copies in the residual graph. Move upstream only through
            # exact BUF/NOT identities, preserving the requested polarity.
            best, inverted = net, False
            while net in driver and driver[net].kind in ("buf", "not") and len(driver[net].ins) == 1:
                gate = driver[net]
                source = gate.ins[0]
                if source not in available:
                    break  # PI, existing word, or excluded/dead logic.
                inverted ^= gate.kind == "not"
                net = source
                if not inverted:
                    best = net
            return names[best]

        for i in range(width):
            if not bits[i].any() or (bits[i] == ones).all():
                constant.append(i)
            found = [(n, False) for n in index.get(bits[i].tobytes(), [])] + \
                    [(n, True) for n in index.get((bits[i] ^ ones).tobytes(), [])]
            found.sort(key=lambda m: (-self._fanout[m[0]], names[m[0]]))
            all_matches.append(found)
            rows.append([{"net": names[n], "inverted": inv, "fanout": self._fanout[n]} for n, inv in found[:limit]])

        def pick(inverted):
            # The display limit must not discard a complete opposite-polarity
            # candidate; source selection uses all matched live nets.
            choice = [next((cut_source(n) for n, inv in row if inv == inverted), None) for row in all_matches]
            return None if None in choice else choice
        return {"width": width, "patterns": lanes * 64, "bits": [{"bit": i, "matches": r} for i, r in enumerate(rows)],
                "missing": [i for i, r in enumerate(all_matches) if not r], "constant": constant,
                "direct": pick(False), "complement": pick(True),
                "cut_selection": "upstream same-polarity BUF/NOT source within current word boundaries"}

    def _signatures(self, current: dict[str, Word], lanes: int):
        """Random values of the current words, and the unreplaced named nets
        indexed by their simulated values (cached per entry state)."""
        key = (json.dumps(self.entries), lanes)
        if getattr(self, "_signature_key", None) == key:
            return self._signature_cache
        replaced = self._replaced_nets()
        free = Netlist(name=self.base.name, n_nets=self.base.n_nets, net_names=self.base.net_names,
                       gates=[g for g in self.base.gates if g.out not in replaced],
                       const0=self.base.const0, const1=self.base.const1)
        # Simulation follows the outputs' cones; logic that feeds only
        # replaced nets is no longer part of the design and is not indexed.
        free.pos = list(self.base.pos)
        generator = np.random.default_rng(self.seed)
        leaves = {}
        for w in current.values():
            if w.name in self.legal:
                choice = [self.legal[w.name][k] for k in generator.integers(len(self.legal[w.name]), size=lanes * 64)]
                leaves.update(pack_word_values(w, choice, lanes))
            else:
                leaves.update({b: generator.integers(0, 1 << 64, size=lanes, dtype=np.uint64) for b in w.bits})
        values = simulate(free, leaves, lanes)
        if not hasattr(self, "_fanout"):
            self._fanout = {}
            for g in self.base.gates:
                for i in g.ins:
                    self._fanout[i] = self._fanout.get(i, 0) + 1
        index: dict[bytes, list[int]] = {}
        driven = {g.out for g in free.gates}
        for n, name in self.base.net_names.items():
            if n in driven and n in values and self._net(name) == n:
                self._fanout.setdefault(n, 0)
                index.setdefault(values[n].tobytes(), []).append(n)
        self._signature_key, self._signature_cache = key, (lanes, index, values)
        return self._signature_cache

    def frontier(self, limit: int = 20, max_gates: int = 400) -> dict:
        """Candidate blocks for the next replacements, from the netlist alone.

        Unreplaced nets whose logic, stopped at the current words, has at most
        `max_gates` gates are grouped by the set of current words that bound
        them. A block's outputs are its nets read outside it (or output bits),
        ordered LSB first by the highest bit of a multi-bit bounding word they
        reach; outputs sharing a position split into several candidate words
        (`split`). `inputs` are the bounding words `replace` uses, so
        focus([word], inputs) gives the fitters the same view.
        """
        current = self._current_words()
        position, offset, start = {}, [], 0
        for k, w in enumerate(current):
            offset.append(start)
            for i, b in enumerate(w.bits):
                position[b] = (k, start + i)
            start += w.width
        order = self.base.topo_gates()
        index = {g.out: i for i, g in enumerate(order)}
        cone_gates, cone_words, cone_bits = {}, {}, {}
        readers: dict[int, list[int]] = {}
        for g in order:
            for i in g.ins:
                readers.setdefault(i, []).append(g.out)
            if g.out in position:
                continue
            gates, words, reached = 1 << index[g.out], 0, 0
            for i in g.ins:
                if i in position:
                    words |= 1 << position[i][0]
                    reached |= 1 << position[i][1]
                elif i in cone_gates:
                    gates |= cone_gates[i]
                    words |= cone_words[i]
                    reached |= cone_bits[i]
            cone_gates[g.out], cone_words[g.out], cone_bits[g.out] = gates, words, reached
        needed, needed_gates = self.base.fanin_cone(self.base.pos, self._replaced_nets())
        small = {n for n, gates in cone_gates.items() if gates.bit_count() <= max_gates and n in needed}
        outputs = set(self.base.pos)
        blocks: dict[int, list[int]] = {}
        for n in small:
            if n in outputs or any(r not in position and (r not in small or cone_words[r] != cone_words[n])
                                   for r in readers.get(n, [])):
                blocks.setdefault(cone_words[n], []).append(n)
        names = self.base.net_names
        unnamed, candidates = 0, []
        for mask, nets in blocks.items():
            inputs = [k for k in range(len(current)) if mask >> k & 1]
            multi = [k for k in inputs if current[k].width > 1]

            def column(n):
                return max([((cone_bits[n] >> offset[k]) & ((1 << current[k].width) - 1)).bit_length() - 1
                            for k in multi] or [-1])
            named = [n for n in nets if n in names and self._net(names[n]) == n]
            unnamed += len(nets) - len(named)
            columns: dict[int, list[int]] = {}
            for n in sorted(named, key=lambda n: (cone_gates[n].bit_count(), n)):
                columns.setdefault(column(n), []).append(n)
            depth = max((len(v) for v in columns.values()), default=0)
            for j in range(depth):
                bits = [columns[c][j] for c in sorted(columns) if len(columns[c]) > j]
                gates = 0
                for b in bits:
                    gates |= cone_gates[b]
                candidates.append({"bits": [names[b] for b in bits], "width": len(bits),
                                   "inputs": [current[k].name for k in inputs], "gates": gates.bit_count(),
                                   "split": depth > 1})
        candidates.sort(key=lambda c: (c["width"] == 1, c["gates"]))
        return {"candidates": candidates[:limit], "total": len(candidates), "unnamed_outputs": unnamed,
                "current_words": len(current), "gates_needed": len(needed_gates)}

    def cone(self, word: str, depth: int = 4, max_terms: int = 400) -> dict:
        """Bit expressions of a word's fanin, stopping at inputs, defined
        words and `depth` two-input gates (inverters are free); deeper
        logic shows as the net name it drives."""
        target = self._word(word)
        driver = self.base.driver_map()
        labels = {}
        for w in list(self.words.values()) + self.base.in_words:
            for i, b in enumerate(w.bits):
                labels.setdefault(b, w.name if w.width == 1 else f"{w.name}[{i}]")
        names = self.base.net_names
        budget = [max_terms]

        def show(net: int, d: int) -> str:
            if net == self.base.const0:
                return "0"
            if net == self.base.const1:
                return "1"
            if net in labels and d < depth:
                return labels[net]
            g = driver.get(net)
            if g is None or d == 0 or budget[0] <= 0:
                return labels.get(net) or names.get(net, f"#{net}")
            budget[0] -= 1
            args = [show(i, d if g.kind in ("not", "buf") else d - 1) for i in g.ins]
            op = {"and": " & ", "or": " | ", "xor": " ^ "}.get(g.kind)
            if g.kind == "not":
                return f"~{args[0]}"
            if g.kind == "buf":
                return args[0]
            if op:
                return "(" + op.join(args) + ")"
            inner = {"nand": " & ", "nor": " | ", "xnor": " ^ "}[g.kind]
            return "~(" + inner.join(args) + ")"

        bits = []
        for i, b in enumerate(target.bits):
            bits.append({"bit": i, "expr": show(b, depth)})
            if budget[0] <= 0:
                break
        own = {b for b in target.bits if labels.get(b, "").split("[")[0] == word}
        support = sorted({labels[b] for b in self.base.fanin_cone(target.bits, set(labels) - own)[0]
                          if b in labels and b not in own})
        return {"word": word, "width": target.width, "bits": bits, "complete": len(bits) == target.width,
                "support": support[:200], "support_total": len(support)}

    def focus(self, targets: list[str] | None = None, cuts: list[str] | None = None) -> dict:
        """Work on the cone of `targets` with `cuts` as free inputs.

        Every op then runs on this view. A check here holds for all values of
        the cut words, a sound over-approximation of the reachable ones; a
        counterexample may therefore be unreachable in the full design.
        Without targets the base view returns. Commits belong to one view.
        """
        if not targets:
            self.focus_spec = {}
            self._view(self.base)
            return {"focus": None, "gates": len(self.nl.gates)}
        try:
            view = self.base.cut([self._word(t) for t in targets], [self._word(c) for c in cuts or []],
                                 name=self.base.name)
        except ValueError as exc:
            raise OpError(str(exc)) from exc
        self.focus_spec = {"targets": list(targets), "cuts": list(cuts or [])}
        self._view(view)
        return {"focus": self.focus_spec, "gates": len(view.gates),
                "inputs": [{"name": w.name, "width": w.width} for w in view.in_words][:100],
                "inputs_total": len(view.in_words)}

    def state_map(self, assign: dict, path: str | None = None) -> dict:
        """named_state_map.json for the checker from state bits or defined
        words to candidate register names (`reg` or `reg[i]`, LSB first for
        words). Every state bit must be assigned; writes `path` if given."""
        index = {t["q"]: t["index"] for t in self.states}
        names = {self._net(n): n for n in index}
        mapping = {}
        for key, target in assign.items():
            if key in index:
                mapping[str(index[key])] = target
                continue
            word = self._word(key)
            for i, b in enumerate(word.bits):
                if b not in names:
                    raise OpError(f"{key}[{i}] is not a state bit")
                mapping[str(index[names[b]])] = f"{target}[{i}]"
        missing = len(self.states) - len(mapping)
        if missing:
            raise OpError(f"{missing} of {len(self.states)} state bits are unassigned")
        if path:
            Path(path).write_text(json.dumps(mapping, indent=1))
        return {"assigned": len(mapping), "path": path}

    def check_candidate(self, candidate: str = "candidate.sv", timeout: float = 60,
                        state_map: str | None = None) -> dict:
        """The same reset-based screen as /runtime/check.py against this
        netlist, without submitting. Unknown or timeout is not a proof."""
        from ..verify.sequential import screen_rtl
        if not 0 < timeout <= 300:
            raise OpError("timeout must be in (0, 300]")
        cells = Path(self.path).with_name("cells.v")
        result = screen_rtl(Path(self.path), Path(candidate), contract=self.contract, timeout=timeout,
                            original_top="original", cells=cells if cells.is_file() else None,
                            named_state_map=json.loads(Path(state_map).read_text()) if state_map else None,
                            original_cache=Path("/tmp/netx-check-cache"), bijection_seconds=timeout / 2)
        last = (result.get("attempts") or [{}])[-1]
        return {k: result.get(k) for k in ("status", "reason", "seconds", "timed_out", "scope")} | {
            "bmc_steps": last.get("bmc", {}).get("steps_checked"),
            "falsification": {k: {f: v.get(f) for f in ("status", "cycles_checked", "steps_checked", "cycle", "port")}
                              for k, v in (last.get("falsification") or {}).items()}}

    # ------------------------------------------------------------ simulate
    def simulate(self, po: str, n: int = 8, fixed: dict | None = None,
                 small_bits: int | None = None, seed: int | None = None,
                 signed: list[str] | None = None,
                 vectors: list[dict] | None = None) -> dict:
        """Sample the PO on random inputs (optionally with some input words
        fixed, or drawn small).  Returns support-word inputs and the raw and
        signed readings of the output.  `vectors` instead evaluates exactly
        the given input assignments (unlisted words default to 0, then
        `fixed` applies on top) — the directed-probe mode."""
        w = self._po(po)
        fixed = self._fixed_norm(fixed)
        if vectors is not None:
            if not vectors or len(vectors) > 256:
                raise OpError("vectors: give 1..256 assignments")
            envs = []
            for v in vectors:
                v = self._fixed_norm(v)
                e = {nm: 0 for nm in self.widths}
                e.update(v)
                e.update(fixed)
                envs.append(e)
        else:
            n = max(1, min(int(n), 256))
            envs = self._full_envs(fixed, n, small_bits, seed)
        outs = self._sim_po(w, envs)
        sup = [x.name for x in self._support(w)]
        signed = set(signed or [])
        rows = []
        for e, o in zip(envs, outs):
            v = signed_env(e, self.widths, signed)
            row = {"in": {nm: v[nm] for nm in sup}, "out": o}
            if w.width > 1 and o >> (w.width - 1):
                row["out_signed"] = o - (1 << w.width)
            rows.append(row)
        return {"po": po, "samples": rows}

    def sim_signature(self, po: str, fixed: dict | None = None,
                      n: int = 48) -> dict:
        """Output signature on the shared sample bank under a partial input
        assignment — two Shannon cofactors with equal signatures are (very
        likely) the same function; a constant signature names the constant."""
        w = self._po(po)
        fixed = self._fixed_norm(fixed)
        envs = [dict(b, **fixed) for b in self.bank[:n]]
        outs = self._sim_po(w, envs)
        const = outs[0] if all(o == outs[0] for o in outs) else None
        h = hashlib.sha1(repr(outs).encode()).hexdigest()[:16]
        return {"po": po, "signature": h, "constant": const}

    # ------------------------------------------- polynomial rewriting ops
    def rewrite(self, po: str, k: int = 8, budget: int = 150_000) -> dict:
        """Truncated backward polynomial rewriting of the low k bits of the
        PO (mod 2^k).  Stores the polynomial for extract(); reports size."""
        w = self._po(po)
        k = min(int(k), w.width)
        self.stats["rewrites"] += 1
        try:
            P = backward_rewrite(self.nl, w.bits[:k], mod_bits=k,
                                 max_terms=int(budget))
        except RewriteBlowup as e:
            return {"ok": False, "error": f"blowup: {e}",
                    "hint": "try smaller k, or use fits/search instead"}
        self.polys[(po, k)] = P
        return {"ok": True, "po": po, "k": k, "n_terms": len(P.t),
                "exact": k == w.width}

    def extract(self, po: str, k: int, fixed: dict | None = None,
                names: list[str] | None = None) -> dict:
        """Word-level expression from a stored rewrite polynomial (run
        rewrite() first).  `fixed` cofactors control words inside the
        polynomial; `names` restricts the candidate word set."""
        P = self.polys.get((po, k))
        if P is None:
            raise OpError(f"no stored polynomial for ({po}, k={k}); "
                          f"call rewrite first")
        fixed = self._fixed_norm(fixed)
        assign = {}
        for nm, val in fixed.items():
            w = next(w for w in self.nl.in_words if w.name == nm)
            for i, b in enumerate(w.bits):
                assign[b] = (val >> i) & 1
        Pc = P.assign(assign) if assign else P
        words = [WordVars(w.name, w.bits) for w in self.nl.in_words
                 if (names is None or w.name in names) and w.name not in fixed]
        try:
            e = poly_extract(Pc, words)
        except ExtractFail as ex:
            return {"ok": False, "error": f"extract failed: {ex}"}
        e = simplify(e)
        sg = sorted(w.name for w in words if w.signed)
        out = {"ok": True, **self._expr_out(e), "signed_views": sg}
        if k < self._po(po).width:
            out["note"] = (f"fits only mod 2^{k}; constants above bit {k-1} "
                           f"are unconstrained — verify with check()")
        return out

    # ------------------------------------------------------------- fitting
    def interpolate(self, po: str, names: list[str] | None = None,
                    fixed: dict | None = None,
                    signed: list[str] | None = None) -> dict:
        """Exact sparse polynomial interpolation of the PO as a word function
        of `names` (small-magnitude sampling; deterministic).  Unlisted,
        unfixed input words get fresh random values, so success implies the
        function ignores them."""
        w = self._po(po)
        fixed = self._fixed_norm(fixed)
        names = names or [x.name for x in self._support(w)
                          if x.name not in fixed]
        for nm in names:
            if nm not in self.widths:
                raise OpError(f"names: unknown input word {nm!r}")
        mod = 1 << w.width if w.width > 1 else None
        rng = random.Random(f"{self.seed}:{po}:interp")

        def fun(envs: list[dict[str, int]]) -> list[int]:
            full = []
            for e in envs:
                f = {nm: e.get(nm, rng.getrandbits(self.widths[nm]))
                     for nm in self.widths}
                f.update(fixed)
                full.append(f)
            return self._sim_po(w, full)

        self.stats["fit_calls"] += 1
        e = word_interpolate(fun, names, self.widths, mod, rng,
                             signed_views=set(signed or []))
        if e is None:
            return {"ok": False, "error": "no sparse polynomial fit",
                    "hint": "not polynomial in these words (mux/compare "
                            "inside?), or the PO is too narrow for wrap-free "
                            "sampling — try fit_linear (solves mod 2^width), "
                            "fixing 1-bit controls, search(), or signed "
                            "views"}
        return {"ok": True, **self._expr_out(simplify(e))}

    def fit_linear(self, po: str, fixed: dict | None = None,
                   signed: list[str] | None = None,
                   ctrl_deg: int = 0) -> dict:
        """Linear/quadratic coefficient fitting over the support words on
        small-magnitude samples (exact over Z).  ctrl_deg>0 additionally
        tries per-lane 1-bit control guards (sel ? a*b : ...)."""
        w = self._po(po)
        if w.width == 1:
            raise OpError("fit_linear needs a multi-bit PO; use "
                          "fit_comparator or search_predicate for 1-bit")
        fixed = self._fixed_norm(fixed)
        signed_v = set(signed or [])
        sup = [x.name for x in self._support(w) if x.name not in fixed]
        mod = 1 << w.width
        rng = random.Random(f"{self.seed}:{po}:lcf")
        multi = [nm for nm in sup if self.widths[nm] > 1]
        ctrls = [nm for nm in sup if self.widths[nm] == 1]
        n = 1 + len(sup) + len(sup) * (len(sup) + 1) // 2 + 8
        base = 1 + len(multi) + len(multi) * (len(multi) + 1) // 2
        n_cq = base * (1 + len(ctrls) + (len(ctrls) * (len(ctrls) - 1) // 2
                                         if ctrl_deg >= 2 else 0)) + 24

        def small_raw(nm: str) -> int:
            wd = self.widths[nm]
            v = rng.getrandbits(min(wd, 6))
            if nm in signed_v and wd > 1 and rng.random() < 0.5:
                return (-v) % (1 << wd)
            return v

        pats = [dict({nm: small_raw(nm) for nm in self.widths}, **fixed)
                for _ in range(max(2 * n, (3 * n_cq) // 2))]
        outs = self._sim_po(w, pats)
        samples = [({nm: signed_env(p, self.widths, signed_v)[nm]
                     for nm in sup}, t) for p, t in zip(pats, outs)]
        self.stats["fit_calls"] += 1
        e = lcf_fit(samples, sup, mod)
        if e is None and ctrl_deg and ctrls:
            e = lcf_ctrl_quadratic(samples, multi, ctrls, mod,
                                   ctrl_deg=min(ctrl_deg, 2))
        if e is None:
            return {"ok": False, "error": "no linear/quadratic fit",
                    "hint": "wrong signed view, or non-polynomial structure; "
                            "try signed=[...], ctrl_deg=1/2, or search()"}
        return {"ok": True, **self._expr_out(simplify(e))}

    def fit_comparator(self, po: str, fixed: dict | None = None,
                       signed: list[str] | None = None) -> dict:
        """Comparator boundary search for a 1-bit PO: finds linear-form
        thresholds (a·x + c >= 0 style) by exact binary search."""
        w = self._po(po)
        if w.width != 1:
            raise OpError("fit_comparator is for 1-bit POs")
        fixed = self._fixed_norm(fixed)
        sup = [x.name for x in self._support(w) if x.name not in fixed]
        rng = random.Random(f"{self.seed}:{po}:cmp")
        ctx = {nm: rng.getrandbits(wd) for nm, wd in self.widths.items()}

        def batch_fn(envs: list[dict[str, int]]) -> list[int]:
            fulls = []
            for e in envs:
                full = {nm: e.get(nm, ctx[nm]) for nm in self.widths}
                full.update(fixed)
                fulls.append(full)
            return self._sim_po(w, fulls)

        self.stats["fit_calls"] += 1
        e = lcf_comparator(self.nl, w, sup, self.widths,
                           lambda env: batch_fn([env])[0], rng,
                           signed_views=set(signed or []), batch_fn=batch_fn)
        if e is None:
            return {"ok": False, "error": "no comparator boundary found",
                    "hint": "try signed views or search_predicate"}
        return {"ok": True, **self._expr_out(simplify(e))}

    # ------------------------------------------------------------- search
    def _samples_viewed(self, w: Word, fixed: dict[str, int],
                        signed: set[str], use_solved: bool,
                        n: int) -> list[tuple[dict[str, int], int]]:
        envs = [dict(b, **fixed) for b in self.bank[:n]]
        outs = self._sim_po(w, envs)
        excl = {w.name} | {n2 for n2 in self.solved
                           if w.name in self._deps(n2)}
        return [(self._viewed(e, signed, use_solved, excl), y)
                for e, y in zip(envs, outs)]

    def search_predicate(self, po: str, fixed: dict | None = None,
                         signed: list[str] | None = None,
                         timeout: float = 10.0,
                         use_solved: bool = True) -> dict:
        """Fast predicate search for a 1-bit PO over support words and
        committed PO words (comparisons, equalities, mod tests)."""
        w = self._po(po)
        if w.width != 1:
            raise OpError("search_predicate is for 1-bit POs")
        fixed = self._fixed_norm(fixed)
        signed_v = set(signed or [])
        samples = self._samples_viewed(w, fixed, signed_v, use_solved,
                                       len(self.bank))
        sup = [x.name for x in self._support(w) if x.name not in fixed]
        cands = sup + [n for n in self.solved
                       if use_solved and n in samples[0][0]
                       and self._po(n).width > 1]
        hints = tuple(sorted({self.widths.get(nm) or self._po(nm).width
                              for nm in cands} - {1}))
        prob = SRProblem(cands, samples, None, hints)
        self.stats["fit_calls"] += 1
        e = _search_predicate(prob, time.time() + float(timeout))
        if e is None:
            return {"ok": False, "error": "no predicate found",
                    "hint": "try fit_comparator (exact thresholds), other "
                            "signed views, or commit more POs first"}
        return {"ok": True, **self._expr_out(simplify(e))}

    def search(self, po: str, fixed: dict | None = None,
               signed: list[str] | None = None, timeout: float = 30.0,
               use_solved: bool = True) -> dict:
        """Full symbolic-regression search (arith skeletons, affine/shift
        fits, nested 1-bit mux splits, small-word value splits, predicates)
        against bank samples.  No refinement — verify with check() and, on a
        cex, simply call again (the cex lands in the bank)."""
        w = self._po(po)
        fixed = self._fixed_norm(fixed)
        signed_v = set(signed or [])
        samples = self._samples_viewed(w, fixed, signed_v, use_solved,
                                       len(self.bank))
        sup = [x.name for x in self._support(w) if x.name not in fixed]
        pool = sup + [n for n in self.solved
                      if use_solved and n in samples[0][0]]
        one_bit = [nm for nm in pool if
                   (self.widths.get(nm) or self._po(nm).width) == 1]
        small = [(nm, wd) for nm in pool
                 if 2 <= (wd := self.widths.get(nm) or self._po(nm).width) <= 3]
        mod = (1 << w.width) if w.width > 1 else None
        hints = tuple(sorted({self.widths.get(nm) or self._po(nm).width
                              for nm in pool} - {1}))
        prob = SRProblem(pool, samples, mod, hints)
        self.stats["fit_calls"] += 1
        started = time.monotonic()
        e = symbolic_regression(prob, one_bit_vars=one_bit,
                                timeout=float(timeout), small_vars=small)
        if e is None:
            if time.monotonic() - started >= max(0.0, float(timeout) - 0.1):
                return {"ok": False, "error": "search timed out",
                        "hint": "raise timeout, fix controls to shrink the "
                                "space, or decompose via sim_signature splits"}
            return {"ok": False, "error": "no matching expression found in bounded template search",
                    "hint": "fix controls, inspect internal structural/support boundaries, "
                            "or decompose into intermediate sub-blocks"}
        return {"ok": True, **self._expr_out(simplify(e))}

    # ------------------------------------------------------------- verify
    def try_expr(self, po: str, expr: str, n: int = 512,
                 signed: list[str] | None = None,
                 fixed: dict | None = None) -> dict:
        """Cheap simulation check of a candidate (mod 2^width of the PO).
        Much faster than check(); use it to screen guesses.  May reference
        committed PO names as variables."""
        w = self._po(po)
        e = self._parse(expr)
        self._check_vars(e, po)
        fixed = self._fixed_norm(fixed)
        signed_v = set(signed or [])
        e_pi = self._pi_expr(e)
        envs = self._full_envs(fixed, max(32, min(int(n), 4096)))
        # include small-magnitude probes: wrap bugs hide in random data
        rng = random.Random(f"{self.seed}:{po}:try")
        for _ in range(len(envs) // 4):
            p = {nm: rng.getrandbits(min(wd, 5))
                 for nm, wd in self.widths.items()}
            p.update(fixed)
            envs.append(p)
        outs = self._sim_po(w, envs)
        mask = (1 << w.width) - 1
        bad = 0
        first = None
        sup = [x.name for x in self._support(w)]
        for p, want in zip(envs, outs):
            v = signed_env(p, self.widths, signed_v)
            got = evaluate(e_pi, v) & mask
            if got != want:
                bad += 1
                if first is None:
                    first = {"in": {nm: v[nm] for nm in sup},
                             "want": want, "got": got}
        out = {"po": po, "n": len(envs), "mismatches": bad,
               "cost": cost(e)}
        if first:
            out["first_cex"] = first
        return out

    def _proof_key(self, po, expr, signed):
        """Proofs are scoped to the exact function, view, assumptions and bindings."""
        scope = {"po": po, "bits": self._po(po).bits, "expr": to_string(expr),
                 "signed": sorted(signed), "widths": self.widths,
                 "focus": self.focus_spec, "legal": self.legal,
                 "entries": self.entries, "entry_order": list(self.entries),
                 "solved": {n: {**d, "expr": to_string(d["expr"])} for n, d in self.solved.items()}}
        return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()

    def check(self, po: str, expr: str,
              signed: list[str] | None = None,
              abc_timeout: float = 30.0) -> dict:
        """Full CEC (simulation, arithmetic and yosys/abc) against the PO.
        proof_diagnostics records observed attempts, reasons and times; these
        are not verdicts. Unknown may reflect a timeout or unsupported shape,
        not a wrong candidate. abc_timeout is a per-backend/stage limit; outer
        call and case deadlines still apply. Inspect diagnostics before choosing
        a larger budget or a different decomposition. Nested times overlap.
        Finite control partitioning can enumerate input words up to 5 bits
        when their combined width is 5..10 bits. It requires complete proof
        coverage and may skip small budgets. An eligible partition first tries
        direct CEC within at most 2 seconds, charged to the same stage budget;
        inconclusive probes fall through. Diagnostics state the scheduling
        threshold, which is not a guarantee that the proof will finish.
        In the base view the expression may use groups and replacements; they
        are bound to their nets, so the verdict is exact. On a counterexample,
        it is added to the sample bank so later fits and searches see it."""
        w = self._po(po)
        e = self._parse(expr)
        self._check_vars(e, po)
        signed_v = set(signed or []) & set(self.widths)
        self.stats["abc_cec"] += 1
        bound = [self._bound()[n] for n in sorted(variables(e) & set(self._bound()))]
        if bound:
            res = check_expr_bound(self.nl, w, self._pi_expr(e), bound, signed_inputs=signed_v, rng=self.rng,
                                   abc_timeout=float(abc_timeout), legal=self.legal)
        else:
            res = check_expr(self.nl, w, self._pi_expr(e),
                             signed_inputs=signed_v, rng=self.rng,
                             abc_timeout=float(abc_timeout), legal=self.legal)
        if res.status in ("equiv", "presumed"):
            verdicts = getattr(self, "_verdicts", None)
            if verdicts is None:
                verdicts = self._verdicts = {}
            verdicts[self._proof_key(po, e, signed_v)] = \
                "verified" if res.status == "equiv" else "presumed"
        out = {"po": po, "status": res.status, "cost": cost(e), "method": res.detail}
        if getattr(res, 'proof_diagnostics', None):
            out['proof_diagnostics'] = res.proof_diagnostics
        if res.cex is not None:
            out["cex"] = res.cex
            if self.focus_spec.get("cuts"):
                out["may_be_unreachable"] = True
            self.bank.append(res.cex)
            for _ in range(4):          # jittered neighbors of the cex
                p = dict(res.cex)
                for nm in self.widths:
                    if self.rng.random() < 0.3:
                        p[nm] = (p[nm] + self.rng.randint(-2, 2)) \
                            % (1 << self.widths[nm])
                self.bank.append(p)
        return out

    def commit(self, po: str, expr: str,
               signed: list[str] | None = None,
               status: str = "", abc_timeout: float = 30.0) -> dict:
        """Verify (unless `status` carries a prior check verdict for this
        exact expression) and register the PO as solved.  Committed POs
        become variables for later fits/searches and share cost."""
        w = self._po(po)
        e_raw = self._parse(expr)
        e = simplify(e_raw)
        self._check_vars(e, po)
        signed_v = set(signed or []) & set(self.widths)
        # `status` is only a shortcut: it is honored iff this session's own
        # check() recorded a passing verdict for this exact (po, expr)
        verdicts = getattr(self, "_verdicts", {})
        recorded = verdicts.get(self._proof_key(po, e_raw, signed_v)) or \
            verdicts.get(self._proof_key(po, e, signed_v))
        if status in ("verified", "presumed", "equiv") and recorded:
            status = recorded
        else:
            res = self.check(po, to_string(e), sorted(signed_v),
                             abc_timeout)
            if res["status"] not in ("equiv", "presumed"):
                return {"ok": False, "error": "candidate not equivalent",
                        **res}
            status = "verified" if res["status"] == "equiv" else "presumed"
        signed_out = self._reports_signed(e, signed_v)
        self.solved[po] = {"expr": e, "signed": sorted(signed_v),
                           "signed_out": signed_out, "status": status}
        return {"ok": True, "po": po, "status": status, "cost": cost(e),
                "signed_out": signed_out,
                "shared_cost": self._shared_cost()}

    def uncommit(self, po: str) -> dict:
        """Drop a committed PO (e.g. to retry for a cheaper form)."""
        dropped = self.solved.pop(po, None)
        users = [n for n in self.solved
                 if po in variables(self.solved[n]["expr"])]
        if users:
            # keep the pool sound: inline the dropped expr into users
            for n in users:
                from ..flow.wolfex import _substitute_po_vars
                self.solved[n]["expr"] = _substitute_po_vars(
                    self.solved[n]["expr"], {po: dropped["expr"]})
        return {"ok": dropped is not None, "inlined_into": users}

    def _reports_signed(self, e: Expr, signed_v: set[str]) -> bool:
        e_pi = self._pi_expr(e)
        all_signed = signed_v | {nm for n, d in self.solved.items()
                                 for nm in d["signed"]}
        for _ in range(64):
            p = {nm: self.rng.getrandbits(wd)
                 for nm, wd in self.widths.items()}
            if evaluate(e_pi, signed_env(p, self.widths, all_signed)) < 0:
                return True
        return False

    def _shared_cost(self) -> int:
        if not self.solved:
            return 0
        return shared_cost({n: d["expr"] for n, d in self.solved.items()})

    # ------------------------------------------------------- e-graph et al
    def simplify_expr(self, expr: str) -> dict:
        """Rule-based algebraic simplification (constant folding, factoring,
        mux/compare identities); returns the expression and its cost."""
        e = self._parse(expr)
        return self._expr_out(simplify(e))

    def egraph(self, exprs: dict | None = None) -> dict:
        """Equality-saturation minimization (egglog + shared-cost ILP
        extraction).  Default: jointly minimize all committed POs and update
        them.  With `exprs` ({name: expr_text}): minimize those, no state
        change."""
        from ..expr.eggopt import egg_minimize
        po_widths = {w.name: w.width for w in self.nl.out_words}
        widths_all = dict(self.widths) | po_widths
        bools = {n for n, wd in widths_all.items() if wd == 1}
        if exprs is not None:
            parsed = {n: self._parse(s) for n, s in exprs.items()}
            new = egg_minimize(parsed, bools, widths_all)
            return {"before": shared_cost(parsed), "after": shared_cost(new),
                    "exprs": {n: self._expr_out(e) for n, e in new.items()}}
        if not self.solved:
            raise OpError("nothing committed yet")
        cur = {n: d["expr"] for n, d in self.solved.items()}
        new = egg_minimize(cur, bools, widths_all)
        for n, e in new.items():
            self.solved[n]["expr"] = e
        return {"before": shared_cost(cur), "after": self._shared_cost(),
                "exprs": {n: self._expr_out(e) for n, e in new.items()}}

    # ------------------------------------------------------------- status
    def status(self) -> dict:
        """Solve progress: per-PO expression/cost/status, shared total cost
        (an expression heuristic, not emitted RTL cost), op-usage stats, elapsed time."""
        pos = []
        for w in self.nl.out_words:
            d = self.solved.get(w.name)
            pos.append({"po": w.name, "width": w.width,
                        "solved": d is not None,
                        **({"expr": to_string(d["expr"]),
                            "cost": cost(d["expr"]),
                            "status": d["status"],
                            "signed": d["signed"],
                            "signed_out": d["signed_out"]} if d else {})})
        return {"case": self.nl.name, "pos": pos,
                "all_solved": all(p["solved"] for p in pos),
                "shared_cost": self._shared_cost(),
                "cost_metric": "expression heuristic; use finalize.rtl_cost_audit for emitted RTL cost",
                "bank_size": len(self.bank),
                "stats": dict(self.stats),
                "elapsed_s": round(time.time() - self.t0, 1)}
