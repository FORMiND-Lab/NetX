"""Read-only source arithmetic recovery/checking behind the shared application."""

from __future__ import annotations
from functools import lru_cache
import hashlib
import copy
import math
from pathlib import Path
import subprocess
import tempfile
import time
from netx.api.session import Session
from netx.circuit.netlist import Word
from netx.api.exprparse import parse_expr
from netx.expr import ast
from netx.expr.simplify import simplify
from netx.domain.identity import digest
from netx.poly.adders import ArithmeticLimit, recover_polynomials
from netx.poly.extract import ExtractFail, WordVars, poly_extract
from netx.poly.poly import Poly
from netx.providers.rtl_cost import audit_result
from netx.verify import affine_rtl, polynomial_rtl
from netx.verify.decomposition import original_bridge
from netx.verify.rtl_text import lower_text, validate_text
from netx.verify.source_patch import _primitive_keywords


def _public(name):
    return "\\" + name.lstrip("\\") + " "


def _span(width):
    return f"[{width-1}:0] " if width > 1 else ""


def _cofactor_expression(poly, base, max_terms, selectors, remaining):
    from netx.expr.share import shared_cost

    if len(poly) > 4096 or not 1 <= len(poly.variables() & selectors.keys()) <= 6:
        return None
    widths = {word.name: word.width for word in base.in_words}
    visited = 0
    retained_terms = 0

    def key(value):
        return tuple(sorted((tuple(sorted(monomial)), c) for monomial, c in value.t.items()))

    @lru_cache(maxsize=None)
    def best(terms):
        nonlocal visited, retained_terms
        remaining()
        visited += 1
        retained_terms += len(terms)
        if visited > 2048 or retained_terms > 200000:
            raise ArithmeticLimit("cofactor synthesis work limit")
        value = Poly({frozenset(bits): c for bits, c in terms}, poly.mod_bits)
        support = value.variables() & selectors.keys()
        if not support:
            expr, signed = _extract(value, base, max_terms)
            return ast.substitute(expr, {v: ast.Mod2k(ast.Var(v), widths[v], True)
                                         for v in signed if widths[v] > 1})

        best_cost = math.inf
        for bit in sorted(support):
            remaining()
            select = selectors[bit]
            low, high = value.assign({bit: 0}), value.assign({bit: 1})
            common = Poly({m: c for m, c in low.t.items() if high.t.get(m) == c}, poly.mod_bits)
            neg_high = high.scale(-1)
            opposite = Poly({m: c for m, c in low.t.items() if neg_high.t.get(m) == c
                             and high.t.get(m) != c}, poly.mod_bits)
            choices = [ast.Ite(select, best(key(high)), best(key(low)))]
            # Factor coefficients preserved across the split or flipped by it.
            if len(common):
                residual = ast.Ite(select, best(key(high - common)), best(key(low - common)))
                choices.append(ast.Add(best(key(common)), residual))
            if len(opposite):
                phase = best(key(opposite))
                signed = ast.Ite(select, ast.Neg(phase), phase)
                for fixed in (Poly({}, poly.mod_bits), common):
                    lo = best(key(low - opposite - fixed))
                    hi = best(key(high + opposite - fixed))
                    route = lo if lo == hi else ast.Ite(select, hi, lo)
                    choices.append(simplify(ast.Add(best(key(fixed)), ast.Add(route, signed))))
            for candidate in choices:
                cost = shared_cost({"output": candidate})
                if cost < best_cost:
                    result, best_cost = candidate, cost
        return result

    try:
        return best(key(poly))
    finally:
        best.cache_clear()


def _verified_compact_emission(base, expressions, polys, source_polys, original_text, root,
                               max_terms, timeout):
    from netx.expr.share import (
        compact_priority_arithmetic, factor_scaled_addends, lower_guarded_products, shared_cost,
    )

    selectors = {word.bits[0]: ast.Var(word.name) for word in base.in_words if word.width == 1}
    if timeout <= 0:
        return None
    deadline = time.monotonic() + timeout
    original = {name: expr for name, (expr, _) in expressions.items()}
    bit_inputs = {gate.name for gate in selectors.values()}
    selected = None

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise ArithmeticLimit("compact emission budget")
        return left

    def candidate_forms():
        gated = {name: lower_guarded_products(expr, bit_inputs) for name, expr in original.items()}
        factored = {name: factor_scaled_addends(expr) for name, expr in gated.items()}
        if factored != gated:
            yield ({name: (expr, expressions[name][1]) for name, expr in factored.items()},
                   "shared constant factors")
        if gated != original and shared_cost(gated) < shared_cost(original):
            yield ({name: (expr, expressions[name][1]) for name, expr in gated.items()},
                   "Boolean-gated products")
        if not selectors:
            return
        compact = dict(expressions)
        for name, expr in original.items():
            if shared_cost({name: expr}) >= 32:
                candidate = _cofactor_expression(polys[name], base, max_terms, selectors, remaining)
                if candidate is not None and shared_cost({name: candidate}) < shared_cost({name: expr}):
                    compact[name] = (candidate, set())
        if compact != expressions:
            yield compact, "Boolean cofactor decomposition"
            optimized = {name: (compact_priority_arithmetic(expr, remaining), signed)
                         for name, (expr, signed) in compact.items()}
            if optimized != compact:
                yield optimized, "priority mux arithmetic"

    try:
        from exp.rtl_cost import source_cost

        original_cost = source_cost(original_text, top="top")["cost"]
        for forms, method in candidate_forms():
            text = _emit(base, forms)
            cost = source_cost(text, top="top")["cost"]
            if cost >= original_cost:
                continue
            lower_text(text, root / "compact-candidate.aig", remaining())
            actual, cells = polynomial_rtl.actual_outputs(text, base.in_words, base.out_words,
                                                           remaining(), max_terms)
            if time.monotonic() < deadline and actual == source_polys:
                selected, original_cost = (text, cells, method, forms), cost
    except (ArithmeticLimit, ExtractFail, affine_rtl.Unsupported, KeyError, ValueError, TypeError,
            RuntimeError, ImportError, OSError, subprocess.SubprocessError):
        pass
    return selected


def _emit(base, expressions):
    """Use safe internal names; preserve original public names and bit order."""
    widths = {w.name: w.width for w in base.in_words}
    inputs = [
        Word("arithmetic_input_" + str(i), list(w.bits), True) for i, w in enumerate(base.in_words)
    ]
    outputs = {}
    bindings = []
    names = {w.name: ast.Var(n.name) for w, n in zip(base.in_words, inputs)}
    for i, w in enumerate(base.out_words):
        expr, signed = expressions[w.name]
        explicit = ast.substitute(
            expr,
            {
                n: ast.Mod2k(ast.Var(n), widths[n], True)
                for n in ast.variables(expr) & signed
                if widths[n] > 1
            },
        )
        name = "arithmetic_output_" + str(i)
        outputs[name] = (ast.substitute(explicit, names), w.width, False)
        bindings.append((w.name, name))
    ports = base.in_words + base.out_words
    body = ast.expr_to_verilog("arithmetic_generated", inputs, outputs, set())
    lines = [body, "module top(" + ", ".join(_public(name) for name in base.formal_port_names()) + ");"]
    lines += [
        ("input " if w.is_input else "output ") + _span(w.width) + _public(w.name) + ";"
        for w in ports
    ]
    bindings = [(w.name, n.name) for w, n in zip(base.in_words, inputs)] + bindings
    lines += [
        "arithmetic_generated impl("
        + ", ".join("." + n + "(" + _public(raw) + ")" for raw, n in bindings)
        + ");",
        "endmodule",
    ]
    return "\n".join(lines) + "\n"


def _source_boundary(base, text):
    """Alpha-rename public ports through real Verilog wiring before AIGER.

    This prevents literal escaped brackets from becoming inferred AIG buses.
    The canonical comparison gets exactly the same fresh, bijective names;
    source graph bit identities and the user-facing interface stay unchanged.
    """
    ports = base.in_words + base.out_words
    names = {w.name: "certificate_port_" + str(i) for i, w in enumerate(ports)}
    module = "arithmetic_source_boundary"
    while module == base.name.lstrip("\\"):
        module += "x"
    lines = [text, "module " + module + "(" + ", ".join(names[w.name] for w in ports) + ");"]
    lines += [
        ("input " if w.is_input else "output ") + _span(w.width) + names[w.name] + ";"
        for w in ports
    ]
    lines += [
        _public(base.name)
        + "impl("
        + ", ".join("." + _public(w.name) + "(" + names[w.name] + ")" for w in ports)
        + ");",
        "endmodule",
    ]
    canonical = copy.copy(base)
    canonical.in_words = [Word(names[w.name], list(w.bits), True) for w in base.in_words]
    canonical.out_words = [Word(names[w.name], list(w.bits), False) for w in base.out_words]
    mapping = [
        {
            "original": w.name,
            "boundary": names[w.name],
            "width": w.width,
            "direction": "input" if w.is_input else "output",
        }
        for w in ports
    ]
    return "\n".join(lines), module, canonical, mapping


def _extract(poly, base, max_terms):
    # Bound the intermediate word power families used by the existing extractor.
    for w in base.in_words:
        bits = set(w.bits)
        degree = max((len(k & bits) for k in poly.t), default=0)
        terms = sum(math.comb(w.width, i) for i in range(degree + 1))
        if terms > max_terms or terms * max(1, w.width) > 4000000:
            raise ArithmeticLimit("word expression extraction family limit")
    words = [WordVars(w.name, list(w.bits)) for w in base.in_words]
    expression = simplify(poly_extract(poly, words))
    return expression, {w.name for w in words if w.signed}


def recover_arithmetic(
    session,
    outputs=None,
    verilog=None,
    budget_s=120.0,
    max_terms=200000,
    max_queries=16384,
    cut_cap=24,
    conflicts=1000,
    polynomial_backend="sparse",
    *,
    deadline_monotonic=None,
):
    """Recover or check all original combinational outputs with fresh proofs.

    Optional outputs are required specifications, not ignored hints. Optional
    verilog is the actual artifact to check; otherwise emit the checked source
    expressions. Saved word/solved labels never supply facts or expressions.
    No result changes the IR. The application worker owns the hard deadline.
    """
    if session.states or session.focus_spec:
        return {
            "status": "unsupported",
            "reason": "arithmetic artifact certification requires the original combinational view",
        }
    if (
        not isinstance(budget_s, (int, float))
        or isinstance(budget_s, bool)
        or not math.isfinite(budget_s)
        or not 0 < budget_s <= 1800
    ):
        raise ValueError("budget_s must be in (0, 1800]")
    if type(polynomial_backend) is not str or polynomial_backend not in ("sparse", "weighted"):
        raise ValueError("invalid polynomial backend")
    started = time.monotonic()
    deadline = started + budget_s
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise ArithmeticLimit("arithmetic deadline")
        return left

    path = Path(session.path)
    if path.suffix != ".v":
        return {
            "status": "unsupported",
            "reason": "source arithmetic artifact certification currently requires structural Verilog",
        }
    raw = path.read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    result = {
        "status": "unknown",
        "artifact_status": "unknown",
        "scope": "combinational-all-original-outputs",
        "legal_domain": dict(session.legal),
        "original_source_sha256": source_sha,
        "representation": "source-arithmetic-with-bit-graph-certificate",
        "polynomial_backend": polynomial_backend,
        "staged": False,
        "proof_admission": "artifact only; no word or solved-state admission",
        "limitations": [
            "Bounded exact polynomial method; unsupported shapes and exhausted budgets remain unknown.",
            "Input-view identities cannot be reused as independent-cut identities in another view.",
        ],
    }
    proof = {
        "status": "unknown",
        "method": "source-certified-adder-polynomial",
        "original_source_sha256": source_sha,
        "outputs": [],
    }
    result["artifact_proof"] = proof
    try:
        # Reparse immutable source instead of trusting a restored graph/overlay.
        fresh = Session(str(path), session.seed)
        fresh.fold_path = None
        base = fresh.base
        if fresh.states:
            raise ValueError("original source is not combinational")
        widths = {w.name: w.width for w in base.in_words}
        expected = {w.name for w in base.out_words}
        result["outputs_total"] = len(expected)
        result["proved_outputs"] = 0
        if outputs is not None:
            if not isinstance(outputs, dict) or set(outputs) != expected:
                raise ValueError("outputs must specify every original output exactly once")
            for entry in outputs.values():
                if (
                    not isinstance(entry, dict)
                    or set(entry) - {"expr", "signed"}
                    or not isinstance(entry.get("expr"), str)
                ):
                    raise ValueError("invalid arithmetic output specification")
                signed = entry.get("signed", [])
                if (
                    not isinstance(signed, list)
                    or any(not isinstance(n, str) for n in signed)
                    or len(set(signed)) != len(signed)
                    or set(signed) - widths.keys()
                ):
                    raise ValueError("signed inputs must be distinct original input names")
        if verilog is not None:
            validate_text(verilog)
            result["candidate_verilog"] = verilog
        with tempfile.TemporaryDirectory(prefix="netx-arithmetic-") as directory:
            root = Path(directory)
            normalized, changes = _primitive_keywords(raw.decode())
            boundary, module, bridge_base, mapping = _source_boundary(base, normalized)
            # A provided artifact must be independently closed and interpretable
            # before spending the source-recovery budget. This local cache is
            # bound to the immutable supplied text; it is never a proof label.
            actual, cells = None, None
            if verilog is not None:
                proof["artifact_sha256"] = hashlib.sha256(verilog.encode()).hexdigest()
                lower_text(verilog, root / "candidate.aig", remaining())
                actual, cells = polynomial_rtl.actual_outputs(
                    verilog, base.in_words, base.out_words, remaining(), max_terms
                )
            original = lower_text(
                boundary,
                root / "raw-original.aig",
                remaining(),
                module,
                max_source_bytes=128 * 1024 * 1024,
            )
            proof["original_public_port_binding"] = mapping
            proof["primitive_keyword_normalizations"] = changes
            # Finish the heavyweight source frontend before allocating the
            # polynomial stores. The original-source relation is independent
            # of the candidate and is still checked by the same named CEC.
            bridge = original_bridge(bridge_base, original, root, remaining(), direct_aig=True)
            proof["original_bridge"] = bridge
            if bridge["status"] != "proved":
                raise ValueError("independent original-source bridge did not prove")
            del bridge_base, original, boundary, normalized
            polys, observations = recover_polynomials(
                base,
                deadline=deadline,
                max_terms=max_terms,
                max_queries=max_queries,
                cut_cap=cut_cap,
                conflicts=conflicts,
                seed=72913 + session.seed,
                backend=polynomial_backend,
            )
            proof["source_recovery"] = observations
            if any(poly is None for poly in polys.values()):
                raise ArithmeticLimit(
                    "one or more original output polynomials exceed method bounds"
                )
            source_polys = {
                n: polynomial_rtl.from_native(poly, base.in_words) for n, poly in polys.items()
            }
            expressions = {}
            if outputs is not None or verilog is None:
                for w in base.out_words:
                    remaining()
                    if outputs is None:
                        expr, signed = _extract(polys[w.name], base, max_terms)
                    else:
                        expr = parse_expr(outputs[w.name]["expr"], widths)
                        signed = set(outputs[w.name].get("signed", []))
                    if ast.variables(expr) - widths.keys():
                        raise ValueError("output expressions must use original primary inputs only")
                    spec = polynomial_rtl.specification(expr, widths, w.width, signed, max_terms)
                    if spec != source_polys[w.name]:
                        raise ValueError(
                            "requested/extracted expression does not match source polynomial: "
                            + w.name
                        )
                    expressions[w.name] = (expr, signed)
            text = verilog if verilog is not None else _emit(base, expressions)
            validate_text(text)
            result["candidate_verilog"] = text
            artifact_sha = hashlib.sha256(text.encode()).hexdigest()
            proof["artifact_sha256"] = artifact_sha
            # Generated artifacts still require the independent closed guard.
            # Provided artifacts were checked above against these same ports.
            if actual is None:
                lower_text(text, root / "candidate.aig", remaining())
                actual, cells = polynomial_rtl.actual_outputs(
                    text, base.in_words, base.out_words, remaining(), max_terms
                )
            proof["actual_rtl_cells"] = cells
            for w in base.out_words:
                equal = actual[w.name] == source_polys[w.name]
                row = {
                    "po": w.name,
                    "width": w.width,
                    "status": "proved" if equal else "unknown",
                    "method": "independent-actual-yosys-boolean-polynomial-identity",
                    "source_polynomial_digest": digest(
                        sorted((sorted(k), v) for k, v in polys[w.name].t.items())
                    ),
                    "actual_terms": len(actual[w.name]),
                }
                if w.name in expressions:
                    expr, signed = expressions[w.name]
                    row.update(expression=ast.to_string(expr), signed_inputs=sorted(signed))
                proof["outputs"].append(row)
            if not all(r["status"] == "proved" for r in proof["outputs"]):
                raise ValueError(
                    "actual RTL polynomial differs from original; no equivalence established"
                )
            hint_forms = [expressions]
            if verilog is None and outputs is None:
                compact = _verified_compact_emission(
                    base, expressions, polys, source_polys, text, root, max_terms,
                    min(5., remaining() / 2)
                )
                if compact is not None:
                    text, proof["actual_rtl_cells"], method, compact_expressions = compact
                    hint_forms.insert(0, compact_expressions)
                    result["candidate_verilog"] = text
                    artifact_sha = hashlib.sha256(text.encode()).hexdigest()
                    proof["artifact_sha256"] = artifact_sha
                    proof["emission"] = "verified " + method
            if hashlib.sha256(path.read_bytes()).hexdigest() != source_sha:
                raise ValueError("original source changed during arithmetic proof")
            remaining()
            proof["status"] = result["status"] = result["artifact_status"] = "proved"
            result["proved_outputs"] = len(proof["outputs"])
            for form in hint_forms:
                if not form:
                    continue
                try:
                    hints = {}
                    for w in base.out_words:
                        expr, signed = form[w.name]
                        expanded = ast.substitute(
                            expr,
                            {
                                v: ast.Mod2k(ast.Var(v), widths[v], True)
                                for v in ast.variables(expr) & signed
                                if widths[v] > 1
                            },
                        )
                        spelling = ast.to_string(expanded)
                        parsed = parse_expr(spelling, widths)
                        if (
                            ast.variables(parsed) - widths.keys()
                            or polynomial_rtl.specification(
                                parsed, widths, w.width, set(), max_terms
                            )
                            != source_polys[w.name]
                        ):
                            raise ValueError(
                                "expression spelling does not preserve original input identities"
                            )
                        hints[w.name] = spelling
                    result["verification_hints"] = {
                        "artifact_sha256": artifact_sha,
                        "outputs": hints,
                    }
                    result.pop("verification_hints_unavailable", None)
                    break
                except (ValueError, KeyError, TypeError, RecursionError) as exc:
                    result["verification_hints_unavailable"] = str(exc)[:500]

    except (
        ArithmeticLimit,
        ExtractFail,
        affine_rtl.Unsupported,
        KeyError,
        ValueError,
        TypeError,
        RecursionError,
        OSError,
        UnicodeError,
        subprocess.SubprocessError,
    ) as exc:
        result["reason"] = f"{type(exc).__name__}: {exc}"[:1500]
    result["arithmetic_seconds"] = time.monotonic() - started
    return audit_result(session, result)
