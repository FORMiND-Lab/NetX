"""Verify caller-supplied RTL without admitting assertions into the word IR."""

from __future__ import annotations
import hashlib
import math
from pathlib import Path
import tempfile
import time
from netx.expr.parse import parse_expr
from netx.domain.identity import digest
from netx.expr.ast import variables
from netx.providers.rtl_cost import audit_result
from netx.verify.artifact import verify_hybrid_public
from netx.verify.rtl_text import lower_text, validate_text
from netx.verify.source_patch import _primitive_keywords


def _budget(value, *, allow_zero=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < (0 if allow_zero else 0.001)
        or value > 1800
    ):
        raise ValueError("invalid artifact backend budget")
    return float(value)


def check_artifact(
    session,
    verilog,
    witnesses=None,
    abc_timeout=30.0,
    decomposition=None,
    arithmetic_timeout=None,
    polynomial_backend="sparse",
    decomposition_backend="expressions",
    strategy=None,
    *,
    deadline_monotonic=None,
    authorized_component_proofs=None,
):
    """Check exactly this independent candidate at every original output.

    Untrusted optional witnesses, decomposition, or declarative `strategy`
    (cuts / split / bridge) are independently certified. Immutable original
    lowering is content-addressed cached; refuted artifacts receive fast
    multi-CEX selector-guarded fault localization; timed-out/unknown proofs
    retain partial proved output certificates and emit bounded white-box
    timeout telemetry.
    """
    if session.focus_spec or session.states:
        return {
            "status": "unsupported",
            "reason": "external RTL check requires the original combinational view",
        }
    if type(polynomial_backend) is not str or polynomial_backend not in ("sparse", "weighted"):
        raise ValueError("invalid polynomial backend")
    if type(decomposition_backend) is not str or decomposition_backend not in ("expressions", "actual", "actual_partition", "actual_refined"):
        raise ValueError("invalid decomposition backend")
    if decomposition_backend in ("actual", "actual_partition", "actual_refined") and decomposition is None:
        raise ValueError("actual decomposition backend requires explicit decomposition")
    if authorized_component_proofs and (decomposition_backend=='expressions' or decomposition is None):
        raise ValueError('component proofs require explicit actual decomposition')
    if strategy is not None:
        from netx.verify.strategy import validate_strategy
        validate_strategy(strategy)
    abc_timeout = _budget(abc_timeout)
    arithmetic_timeout = _budget(
        abc_timeout if arithmetic_timeout is None else arithmetic_timeout, allow_zero=True
    )
    validate_text(verilog)
    original_path = Path(session.path)
    if original_path.suffix not in (".v", ".aig", ".aag"):
        return {"status": "unsupported", "reason": "unsupported original source format"}
    raw = original_path.read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    artifact_sha = hashlib.sha256(verilog.encode()).hexdigest()
    witnesses = {} if witnesses is None else witnesses
    expected = {w.name for w in session.base.out_words}
    if not isinstance(witnesses, dict) or set(witnesses) - expected:
        raise ValueError("witness keys must be original output names")
    widths = {w.name: w.width for w in session.base.in_words}
    expressions = {}
    for name, text in witnesses.items():
        if not isinstance(text, str) or not 0 < len(text) <= 65536:
            raise ValueError("witness must contain1..65536 characters")
        expr = parse_expr(text, widths)
        if variables(expr) - widths.keys():
            raise ValueError("witnesses may use original primary inputs only")
        expressions[name] = expr

    arithmetic_attempt = None
    witness_policy = (
        "PI proposals or untrusted cut/component/strategy definitions; independent complete "
        "artifact proof may bypass unused witnesses; no saved overlay assertions"
    )

    def remaining(requested):
        if deadline_monotonic is None:
            return requested
        left = deadline_monotonic - time.monotonic()
        if left <= 0:
            raise TimeoutError("owned artifact operation deadline")
        return min(requested, left)

    def stable():
        return hashlib.sha256(original_path.read_bytes()).hexdigest() == source_sha

    def unknown(reason):
        proof = {
            "status": "unknown",
            "method": "independent-source-artifact-check",
            "artifact_sha256": artifact_sha,
            "reason": reason,
            "outputs": [
                {"po": w.name, "width": w.width, "status": "unknown"}
                for w in session.base.out_words
            ],
        }
        if arithmetic_attempt is not None:
            proof["arithmetic_attempt"] = arithmetic_attempt
        return audit_result(
            session,
            {
                "status": "unknown",
                "artifact_status": "unknown",
                "reason": reason,
                "artifact_proof": proof,
                "candidate_verilog": verilog,
                "original_source_sha256": source_sha,
                "scope": "combinational-all-original-outputs",
                "legal_domain": dict(session.legal),
                "witness_policy": witness_policy,
            },
        )

    def arithmetic_check():
        nonlocal arithmetic_attempt
        if arithmetic_timeout == 0 or original_path.suffix != ".v":
            arithmetic_attempt = {
                "status": "skipped",
                "method": "source-certified-adder-polynomial",
                "reason": (
                    "arithmetic_timeout=0"
                    if arithmetic_timeout == 0
                    else "requires structural Verilog"
                ),
            }
            return None
        from netx.providers.arithmetic import recover_arithmetic

        result = recover_arithmetic(
            session,
            verilog=verilog,
            budget_s=remaining(arithmetic_timeout),
            polynomial_backend=polynomial_backend,
            deadline_monotonic=deadline_monotonic,
        )
        # Keep observations, not a second copy of the full caller artifact/cost.
        arithmetic_attempt = {
            k: v
            for k, v in result.items()
            if k not in ("candidate_verilog", "rtl_cost_audit", "verification_hints")
        }
        if (
            result.get("status") == result.get("artifact_status") == "proved"
            and result.get("artifact_proof", {}).get("status") == "proved"
        ):
            if result.get("original_source_sha256") != source_sha or not stable():
                return unknown("original source changed during artifact check")
            proof = result["artifact_proof"]
            if (
                result.get("candidate_verilog") != verilog
                or proof.get("artifact_sha256") != artifact_sha
            ):
                return unknown("arithmetic artifact identity mismatch")
            result.update(
                scope="combinational-all-original-outputs",
                legal_domain=dict(session.legal),
                witness_policy=witness_policy,
                witnesses_used=False,
                original_frontend="independent closed Yosys source boundary and canonical bridge",
                original_primitive_case_normalization=proof.get(
                    "primitive_keyword_normalizations", []
                ),
            )
            # No output expressions/hints are recovered in provided-text mode.
            return result
        if not stable():
            return unknown("original source changed during artifact check")
        return None

    from netx.circuit.aiger import parse_aiger
    from netx.verify.cache import VerifyStore, load_cached_original_aig, store_cached_original_aig
    from netx.verify.kernel import (
        adaptive_cec_prove,
        auto_poly_sca_prove,
        eps_prove_pair,
        multi_density_sim_refute,
    )
    from netx.verify.localize import localize_candidate_fault
    from netx.verify.telemetry import collect_timeout_telemetry

    store = VerifyStore()
    fault_loc = None
    timeout_tel = None

    try:
        remaining(abc_timeout)
        # For small/medium structural targets with no explicit strategy/decomposition,
        # keep the existing polynomial fast-path; skip slow Python cut enumeration on
        # huge (>25k gates) targets where L1/L2 Arisca handles arithmetic cleanly.
        if decomposition is None and strategy is None and len(session.base.gates) <= 25000:
            result = arithmetic_check()
            if result is not None:
                return result
        normalization = []
        with tempfile.TemporaryDirectory(prefix="netx-rtl-original-") as directory:
            orig_aig_path = Path(directory) / "original.aig"
            cand_aig_path = Path(directory) / "candidate.aig"
            if original_path.suffix == ".v":
                text, normalization = _primitive_keywords(raw.decode())
                norm_sha = hashlib.sha256(text.encode()).hexdigest()
                if load_cached_original_aig(source_sha, session.base.name, norm_sha, orig_aig_path):
                    original = parse_aiger(str(orig_aig_path))
                else:
                    # First-time lowering of huge targets (e.g. 421k-gate hyp) gets enough
                    # headroom within the outer deadline, then is cached for all later calls.
                    orig_budget = remaining(max(abc_timeout, 120.0))
                    original = lower_text(
                        text,
                        orig_aig_path,
                        orig_budget,
                        session.base.name,
                        max_source_bytes=128 * 1024 * 1024,
                    )
                    store_cached_original_aig(source_sha, session.base.name, norm_sha, orig_aig_path)
            else:
                original = session.base
                orig_aig_path = None
            interface = lambda nl: {
                (w.name, w.width, w.is_input) for w in nl.in_words + nl.out_words
            }
            if interface(original) != interface(session.base):
                return unknown(
                    "independent original frontend interface disagrees with bound target"
                )

            attempt = None
            proof = None
            if decomposition is not None:
                if decomposition_backend in ("actual", "actual_partition", "actual_refined"):
                    from netx.verify.actual_hierarchy import verify as verify_decomposition
                else:
                    from netx.verify.decomposition import verify as verify_decomposition

                attempt = verify_decomposition(
                    session, verilog, decomposition, original, remaining(abc_timeout),
                    **(dict(component_proofs=authorized_component_proofs or [],original_source_sha256=source_sha,
                            partition=decomposition_backend in ('actual_partition','actual_refined'),
                            refinement_depth=2 if decomposition_backend=='actual_refined' else 0)
                       if decomposition_backend in ('actual','actual_partition','actual_refined') else {})
                )
            if attempt is not None and (
                attempt["status"] in ("proved", "refuted")
                or decomposition_backend in ("actual", "actual_partition", "actual_refined")
            ):
                proof = attempt
            elif strategy is not None or not expressions:
                # Unified Minimal-Kernel Path (used for explicit `strategy` OR clean candidate.v
                # checks without legacy PI expression witnesses).
                try:
                    candidate = lower_text(verilog, cand_aig_path, remaining(max(abc_timeout, 30.0)))
                except (OSError, ValueError, TimeoutError, Exception) as exc:
                    proof = {
                        "status": "unknown",
                        "method": "unified-combinational-kernel",
                        "artifact_sha256": artifact_sha,
                        "reason": f"artifact synthesis: {exc}",
                        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in original.out_words],
                    }
                    candidate = None

                if candidate is not None and interface(candidate) != interface(original):
                    proof = {
                        "status": "refuted",
                        "method": "unified-combinational-kernel",
                        "artifact_sha256": artifact_sha,
                        "reason": "emitted artifact interface mismatch",
                        "outputs": [{"po": w.name, "width": w.width, "status": "refuted"} for w in original.out_words],
                    }
                elif candidate is not None:
                    # Pillar 3 Stage 0: Millisecond CEX bank replay + multi-density simulation filter!
                    cex_bank = store.load_cex_bank(source_sha, session.legal)
                    sim = multi_density_sim_refute(
                        original, candidate, legal=session.legal, cex_bank=cex_bank, n_random=256, max_cexs=4
                    )
                    if sim["status"] == "cex":
                        for rec in sim["cexs"]:
                            store.add_cex(source_sha, rec["inputs"], session.legal)
                        failing_set = set(sim["cexs"][0]["failing_outputs"])
                        proof = {
                            "status": "refuted",
                            "method": "cex-bank-replay" if sim["cexs"][0].get("from_cex_bank") else "multi-density-simulation",
                            "artifact_sha256": artifact_sha,
                            "counterexample": sim["cexs"][0]["inputs"],
                            "outputs": [
                                {"po": w.name, "width": w.width, "status": "refuted" if w.name in failing_set else "unknown"}
                                for w in original.out_words
                            ],
                        }
                        # Fast selector-guarded multi-CEX fault localization (Jose'11 + Safarpour'07)
                        loc_budget = min(2.5, max(0.3, (deadline_monotonic - time.monotonic()) * 0.4) if deadline_monotonic else 2.5)
                        fault_loc = localize_candidate_fault(original, candidate, verilog, sim["cexs"], loc_budget)
                    elif strategy is not None:
                        from netx.verify.strategy import execute_strategy
                        # Reserve 2.5s for white-box timeout telemetry when budget allows
                        outer_left = remaining(abc_timeout)
                        strat_budget = max(0.5, outer_left - (2.5 if outer_left > 8.0 else 0.0))
                        proof = execute_strategy(
                            original, candidate, verilog, orig_aig_path, cand_aig_path,
                            strategy, strat_budget, legal=session.legal, store=store,
                        )
                        proof["artifact_sha256"] = artifact_sha
                        if proof["status"] == "refuted" and proof.get("counterexample"):
                            store.add_cex(source_sha, proof["counterexample"], session.legal)
                            loc_budget = min(2.5, max(0.3, (deadline_monotonic - time.monotonic()) * 0.5) if deadline_monotonic else 2.5)
                            fault_loc = localize_candidate_fault(
                                original, candidate, verilog, [{"inputs": proof["counterexample"]}], loc_budget
                            )
                        elif proof["status"] == "unknown":
                            unp = [o["po"] for o in proof.get("outputs", []) if o.get("status") != "proved"]
                            tel_budget = min(5.5, max(0.5, (deadline_monotonic - time.monotonic()) - 0.2) if deadline_monotonic else 5.5)
                            if tel_budget >= 0.5:
                                timeout_tel = collect_timeout_telemetry(
                                    original, candidate, verilog, unp, tel_budget,
                                    legal=session.legal, cut_dependency_graph=proof.get("dependency_graph"),
                                    orig_source_sha=source_sha,
                                )
                    else:
                        # Unified L1 (EPS) -> L2 (Auto-Poly + &dc2-SCA) -> L3 (Adaptive CEC + Cache)
                        outer_left = remaining(abc_timeout)
                        reserve_tel = 5.0 if outer_left > 25.0 else (2.5 if outer_left > 8.0 else 0.0)
                        work_deadline = time.monotonic() + max(0.5, outer_left - reserve_tel)
                        # L1: Complete-domain SIMD EPS when total legal patterns <= 2^24 (e.g. 24-bit `sin`)
                        eps = eps_prove_pair(original, candidate, max(0.1, work_deadline - time.monotonic()), legal=session.legal)
                        if eps["status"] == "proved":
                            proof = {
                                "status": "proved",
                                "method": "public-hybrid-output-certificates",
                                "kernel_method": eps["method"],
                                "artifact_sha256": artifact_sha,
                                "coverage_digest": eps.get("coverage_digest"),
                                "covered_patterns": eps["covered_patterns"],
                                "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": eps["method"]} for w in original.out_words],
                            }
                        elif eps["status"] == "refuted":
                            store.add_cex(source_sha, eps["counterexample"], session.legal)
                            fset = set(eps.get("failing_outputs") or [])
                            proof = {
                                "status": "refuted",
                                "method": eps["method"],
                                "artifact_sha256": artifact_sha,
                                "counterexample": eps["counterexample"],
                                "outputs": [{"po": w.name, "width": w.width, "status": "refuted" if w.name in fset else "unknown"} for w in original.out_words],
                            }
                            loc_budget = min(2.5, max(0.3, (deadline_monotonic - time.monotonic()) * 0.5) if deadline_monotonic else 2.5)
                            fault_loc = localize_candidate_fault(
                                original, candidate, verilog, [{"inputs": eps["counterexample"]}], loc_budget
                            )

                        # L2: Automatic Polynomial-RTL + &dc2-Normalized SCA (proves multiplier/square/polynomials!)
                        sca_diag = None
                        if proof is None and not session.legal and (work_deadline - time.monotonic()) > 1.0:
                            sca_budget = min((work_deadline - time.monotonic()) * 0.80, max(15.0, abc_timeout * 0.80))
                            auto_sca = auto_poly_sca_prove(original, verilog, sca_budget)
                            if auto_sca is not None:
                                sca_diag = {k: v for k, v in auto_sca.items() if k != "outputs"}
                                if auto_sca["status"] == "proved":
                                    proof = dict(
                                        auto_sca,
                                        method="public-hybrid-output-certificates",
                                        kernel_method=auto_sca.get("method", "auto-polynomial-sca"),
                                        artifact_sha256=artifact_sha,
                                    )

                        # L3: Adaptive Multi-Engine CEC + Automatic Word-Frontier Compositional Portfolio
                        if proof is None:
                            cec_left = max(0.2, work_deadline - time.monotonic())
                            from netx.verify.cut_utils import has_multi_word_candidates
                            from netx.verify.kernel import effective_verify_workers
                            from netx.verify.word_frontier import auto_word_frontier_cec
                            workers = effective_verify_workers(2)
                            use_wfront = (
                                not session.legal
                                and len(original.gates) >= 1000
                                and cec_left >= 20.0
                                and has_multi_word_candidates(verilog, min_wires=4, min_width=4)
                            )
                            if not use_wfront:
                                proof = adaptive_cec_prove(
                                    original, candidate, orig_aig_path, cand_aig_path, cec_left,
                                    legal=session.legal, store=store, deadline_monotonic=work_deadline,
                                )
                            elif workers <= 1:
                                # Strict single-core sequential scheduling (zero competing ABC/Yosys processes):
                                # brief monolithic probe (catches easy proofs with zero Yosys overhead), then
                                # sequential word-frontier CEC, then hand any leftover budget back to monolithic CEC.
                                probe_budget = min(cec_left * 0.15, 6.0)
                                mono_res = adaptive_cec_prove(
                                    original, candidate, orig_aig_path, cand_aig_path, probe_budget,
                                    legal=session.legal, store=store,
                                    deadline_monotonic=min(work_deadline, time.monotonic() + probe_budget),
                                )
                                if mono_res.get("status") in ("proved", "refuted"):
                                    proof = mono_res
                                else:
                                    rem_wf = work_deadline - time.monotonic()
                                    wf_budget = max(0.0, min(rem_wf * 0.85, rem_wf - 5.0)) if rem_wf >= 6.0 else 0.0
                                    wf_res = (
                                        auto_word_frontier_cec(
                                            original, verilog, wf_budget,
                                            legal=session.legal, store=store,
                                            deadline_monotonic=min(work_deadline, time.monotonic() + wf_budget),
                                            max_workers=1,
                                        )
                                        if wf_budget >= 5.0 else {"status": "unknown"}
                                    )
                                    if wf_res.get("status") in ("proved", "refuted"):
                                        proof = wf_res
                                    else:
                                        rem_tail = work_deadline - time.monotonic()
                                        proof = (
                                            adaptive_cec_prove(
                                                original, candidate, orig_aig_path, cand_aig_path, rem_tail,
                                                legal=session.legal, store=store, deadline_monotonic=work_deadline,
                                            )
                                            if rem_tail >= 1.0 else mono_res
                                        )
                            else:
                                from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as cf_wait
                                import threading
                                cancel_ev = threading.Event()

                                def _run_mono():
                                    return adaptive_cec_prove(
                                        original, candidate, orig_aig_path, cand_aig_path, cec_left,
                                        legal=session.legal, store=store,
                                        deadline_monotonic=work_deadline, cancel_event=cancel_ev,
                                    )

                                def _run_wfront():
                                    # Wait 1.5s before spawning Yosys so easy monolithic proofs incur zero overhead
                                    if cancel_ev.wait(1.5):
                                        return {"status": "unknown", "method": "auto-word-frontier-cec", "reason": "cancelled"}
                                    rem_wf = work_deadline - time.monotonic()
                                    if rem_wf < 5.0:
                                        return {"status": "unknown", "method": "auto-word-frontier-cec", "reason": "deadline"}
                                    return auto_word_frontier_cec(
                                        original, verilog, rem_wf,
                                        legal=session.legal, store=None,
                                        deadline_monotonic=work_deadline, cancel_event=cancel_ev,
                                    )

                                with ThreadPoolExecutor(max_workers=2) as pool:
                                    fut_mono = pool.submit(_run_mono)
                                    fut_wf = pool.submit(_run_wfront)
                                    pending = {fut_mono, fut_wf}
                                    mono_res = None
                                    wf_res = None
                                    winner = None
                                    while pending:
                                        done, pending = cf_wait(pending, return_when=FIRST_COMPLETED)
                                        for f in done:
                                            res = f.result()
                                            if f is fut_mono:
                                                mono_res = res
                                            else:
                                                wf_res = res
                                            if winner is None and res.get("status") in ("proved", "refuted"):
                                                winner = res
                                                cancel_ev.set()
                                if winner is not None:
                                    proof = winner
                                    if winner is wf_res and winner.get("status") == "proved" and store is not None and store._db_path is not None:
                                        from netx.verify.cache import canonical_cone_digest
                                        c_outs = {w.name: w for w in candidate.out_words}
                                        for w in original.out_words:
                                            o_sha = canonical_cone_digest(original, w.bits)
                                            c_sha = canonical_cone_digest(candidate, c_outs[w.name].bits)
                                            store.put_proved_cert(store.cert_key(o_sha, c_sha, {}, scope="po"), "auto-word-frontier-cec")
                                else:
                                    proof = mono_res if mono_res is not None else wf_res
                            proof["artifact_sha256"] = artifact_sha
                            if proof["status"] == "proved":
                                proof["kernel_method"] = proof.get("method", "adaptive-cec")
                                proof["method"] = "public-hybrid-output-certificates"
                            if proof["status"] == "refuted" and proof.get("counterexample"):
                                store.add_cex(source_sha, proof["counterexample"], session.legal)
                                loc_budget = min(2.5, max(0.3, (deadline_monotonic - time.monotonic()) * 0.5) if deadline_monotonic else 2.5)
                                fault_loc = localize_candidate_fault(
                                    original, candidate, verilog, [{"inputs": proof["counterexample"]}], loc_budget
                                )
                            elif proof["status"] == "unknown":
                                unp = [o["po"] for o in proof.get("outputs", []) if o.get("status") != "proved"]
                                tel_budget = min(5.5, max(0.5, (deadline_monotonic - time.monotonic()) - 0.2) if deadline_monotonic else 5.5)
                                if tel_budget >= 0.5:
                                    timeout_tel = collect_timeout_telemetry(
                                        original, candidate, verilog, unp, tel_budget,
                                        legal=session.legal, sca_diagnostic=sca_diag,
                                        orig_source_sha=source_sha,
                                    )
            else:
                if decomposition is not None:
                    result = arithmetic_check()
                    if result is not None:
                        result["artifact_proof"]["decomposition_attempt"] = attempt
                        return result
                proof = verify_hybrid_public(
                    original,
                    verilog,
                    expressions,
                    legal=session.legal,
                    timeout=remaining(abc_timeout),
                    strict_source=True,
                    canonical_original=session.base if original_path.suffix == ".v" else None,
                )
            if attempt is not None and proof is not attempt:
                proof["decomposition_attempt"] = attempt
            if arithmetic_attempt is not None:
                proof["arithmetic_attempt"] = arithmetic_attempt
        if not stable():
            return unknown("original source changed during artifact check")
        remaining(abc_timeout)
    except TimeoutError as exc:
        return unknown(str(exc))
    out = {
        "status": proof["status"],
        "artifact_status": proof["status"],
        "artifact_proof": proof,
        "candidate_verilog": verilog,
        "scope": "combinational-all-original-outputs",
        "original_source_sha256": source_sha,
        "original_frontend": (
            "independent closed Yosys RTL lowering"
            if original_path.suffix == ".v"
            else "bound combinational AIGER"
        ),
        "original_primitive_case_normalization": normalization,
        "legal_domain": dict(session.legal),
        "outputs_total": len(original.out_words),
        "proved_outputs": sum(o["status"] == "proved" for o in proof["outputs"]),
        "witness_policy": witness_policy,
        "limitations": [
            "two-state combinational RTL, one closed compilation unit; no preprocessor directives, external file tasks, state or black boxes",
            "abc_timeout limits each backend; strategy/witnesses/cuts are untrusted proposals independently certified; unknown/timeout never establishes equivalence",
        ],
    }
    if fault_loc is not None:
        out["fault_localization"] = fault_loc
    if timeout_tel is not None:
        out["timeout_telemetry"] = timeout_tel
    if strategy is not None and proof["status"] == "proved":
        out["verification_hints"] = {"artifact_sha256": artifact_sha, "outputs": dict(witnesses), "strategy": strategy}
    return audit_result(session, out)


def _bound_rewrite(session, baseline):
    if session.focus_spec or session.states or digest(dict(session.legal))!=digest(baseline['legal_domain']):
        raise ValueError('rewrite requires the same original combinational view and input domain')
    path = Path(session.path)
    source_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    baseline_sha = hashlib.sha256(baseline['verilog'].encode()).hexdigest()
    if source_sha!=baseline['source_sha256'] or baseline_sha!=baseline['artifact_sha256']:
        raise ValueError('rewrite source or baseline hash mismatch')
    return path, source_sha


def check_rewrite(session, baseline, verilog, abc_timeout=30., *, deadline_monotonic):
    """Verify an exact revised artifact starting from a host-validated proof."""
    from netx.verify.cache import VerifyStore
    from netx.verify.kernel import adaptive_cec_prove, multi_density_sim_refute
    from netx.verify.localize import localize_candidate_fault
    from netx.verify.strategy import _bitwuzla_rtl_equiv
    from netx.verify.telemetry import collect_timeout_telemetry

    abc_timeout = _budget(abc_timeout)
    path, source_sha = _bound_rewrite(session, baseline)
    validate_text(verilog)
    artifact_sha = hashlib.sha256(verilog.encode()).hexdigest()
    left = min(abc_timeout, deadline_monotonic - time.monotonic())
    if left <= 0:
        raise TimeoutError('rewrite operation deadline')
    store = VerifyStore()
    fault_loc = None
    timeout_tel = None
    with tempfile.TemporaryDirectory(prefix='netx-rewrite-') as directory:
        ref_aig = Path(directory) / 'baseline.aig'
        cand_aig = Path(directory) / 'candidate.aig'
        reference = lower_text(baseline['verilog'], ref_aig, left)
        left = min(abc_timeout, deadline_monotonic - time.monotonic())
        if left <= 0:
            raise TimeoutError('rewrite lowering consumed the deadline')
        # Fast-path polynomial-pair equivalence on compact RTLs (skip on large gate-level netlists)
        from netx.verify.polynomial_pair import matching_outputs
        can_poly_pair = not session.legal and len(baseline['verilog']) <= 64_000 and len(verilog) <= 64_000
        matched = matching_outputs(baseline['verilog'], verilog, reference.in_words, reference.out_words, min(left / 4, 5.0)) if can_poly_pair else {}
        if len(matched) == len(reference.out_words):
            equivalence = {
                'status': 'proved',
                'method': 'public-hybrid-output-certificates',
                'artifact_sha256': artifact_sha,
                'outputs': [{'po': w.name, 'width': w.width, 'status': 'proved', 'method': 'typed-rtl-polynomial-computed-bits', **matched[w.name]} for w in reference.out_words],
            }
        else:
            candidate = lower_text(verilog, cand_aig, max(0.5, min(left, deadline_monotonic - time.monotonic())))
            iface = lambda nl: {(w.name, w.width, w.is_input) for w in nl.in_words + nl.out_words}
            if iface(candidate) != iface(reference):
                equivalence = {'status': 'refuted', 'artifact_sha256': artifact_sha, 'reason': 'emitted artifact interface mismatch',
                               'outputs': [{'po': w.name, 'width': w.width, 'status': 'refuted'} for w in reference.out_words]}
            else:
                sim = multi_density_sim_refute(reference, candidate, legal=session.legal, cex_bank=store.load_cex_bank(source_sha, session.legal), n_random=256, max_cexs=4)
                if sim['status'] == 'cex':
                    for rec in sim['cexs']:
                        store.add_cex(source_sha, rec['inputs'], session.legal)
                    fset = set(sim['cexs'][0]['failing_outputs'])
                    equivalence = {
                        'status': 'refuted', 'method': 'rewrite-simulation', 'artifact_sha256': artifact_sha,
                        'counterexample': sim['cexs'][0]['inputs'],
                        'outputs': [{'po': w.name, 'width': w.width, 'status': 'refuted' if w.name in fset else 'unknown'} for w in reference.out_words],
                    }
                    fault_loc = localize_candidate_fault(reference, candidate, verilog, sim['cexs'], min(2.0, max(0.3, (deadline_monotonic - time.monotonic()) * 0.4)))
                else:
                    equivalence = None
                    rem_now = min(abc_timeout, deadline_monotonic - time.monotonic())
                    if not session.legal and rem_now > 2.0 and len(reference.gates) <= 50000:
                        bw = _bitwuzla_rtl_equiv(baseline['verilog'], verilog, reference.in_words, reference.out_words, min(rem_now * 0.35, 10.0))
                        if bw['status'] == 'proved':
                            equivalence = {
                                'status': 'proved', 'method': bw['method'], 'artifact_sha256': artifact_sha,
                                'outputs': [{'po': w.name, 'width': w.width, 'status': 'proved', 'method': bw['method']} for w in reference.out_words],
                            }
                    if equivalence is None:
                        rem_now = max(0.2, min(abc_timeout, deadline_monotonic - time.monotonic()) - (2.0 if (deadline_monotonic - time.monotonic()) > 6.0 else 0.0))
                        equivalence = adaptive_cec_prove(reference, candidate, ref_aig, cand_aig, rem_now, legal=session.legal, store=store, deadline_monotonic=deadline_monotonic)
                        equivalence['artifact_sha256'] = artifact_sha
                        if equivalence['status'] == 'refuted' and equivalence.get('counterexample'):
                            store.add_cex(source_sha, equivalence['counterexample'], session.legal)
                            fault_loc = localize_candidate_fault(reference, candidate, verilog, [{'inputs': equivalence['counterexample']}], min(2.0, max(0.3, (deadline_monotonic - time.monotonic()) * 0.5)))
                        elif equivalence['status'] == 'unknown' and (deadline_monotonic - time.monotonic()) > 0.6:
                            unp = [o['po'] for o in equivalence.get('outputs', []) if o.get('status') != 'proved']
                            timeout_tel = collect_timeout_telemetry(reference, candidate, verilog, unp, min(5.0, deadline_monotonic - time.monotonic() - 0.2), legal=session.legal)
    status = equivalence['status']
    if (equivalence['artifact_sha256']!=artifact_sha
            or hashlib.sha256(path.read_bytes()).hexdigest()!=source_sha
            or time.monotonic()>=deadline_monotonic):
        status = 'unknown'
    proof = {'status':status,'artifact_sha256':artifact_sha,'method':'transitive-source-rtl-equivalence',
             'outputs':equivalence['outputs'],'rewrite_equivalence':equivalence,
             'baseline':{k:baseline[k] for k in ('evidence_id','revision','artifact_sha256')}}
    payload = {
        'status':status,'artifact_status':status,'artifact_proof':proof,'candidate_verilog':verilog,
        'scope':'combinational-all-original-outputs','original_source_sha256':source_sha,
        'legal_domain':dict(session.legal),'outputs_total':len(reference.out_words),
        'proved_outputs':sum(o['status']=='proved' for o in proof['outputs']),
    }
    if fault_loc is not None:
        payload['fault_localization'] = fault_loc
    if timeout_tel is not None:
        payload['timeout_telemetry'] = timeout_tel
    return audit_result(session, payload)


def pack_weighted_sum(session, baseline, module=None, signal=None, *, lanes=None, group_sizes=None,
                      order_trials=1, deadline_monotonic):
    """Admit a local universal digit identity by transitivity with a host proof."""
    try:
        from exp.rtl_cost import source_cost
        from netx.verify.weighted_packing import pack
        from netx.verify.weighted_partitions import pack_best, pack_grouped
    except ImportError:
        return {'status': 'unsupported', 'reason': 'weighted packing requires netx[scoring]'}
    lanes = None if lanes is None else int(lanes)
    order_trials = int(order_trials)
    path, source_sha = _bound_rewrite(session, baseline)
    words = session.base.out_words
    if len(words) != baseline['outputs_total']:
        raise ValueError('authenticated baseline has a different output count')
    try:
        if module is None and signal is None:
            if lanes is not None or group_sizes is not None or order_trials != 1:
                raise ValueError('layout options require both module and signal')
            candidate, certificate = pack_best(baseline['verilog'], deadline=deadline_monotonic)
        elif module is None or signal is None:
            raise ValueError('module and signal must be provided together')
        elif group_sizes is None:
            candidate, certificate = pack(baseline['verilog'], module, signal, lanes=lanes,
                                          order_trials=order_trials, deadline=deadline_monotonic)
        else:
            if lanes is not None:
                raise ValueError('lanes and group_sizes are mutually exclusive')
            candidate, certificate = pack_grouped(baseline['verilog'], module, signal,
                                                  group_sizes=group_sizes, order_trials=order_trials,
                                                  deadline=deadline_monotonic)
        original_cost = source_cost(baseline['verilog'], top='top')['cost']
        candidate_cost = source_cost(candidate, top='top')['cost']
    except (ValueError, TimeoutError) as exc:
        return {'status': 'unknown', 'reason': str(exc)[:400]}
    if candidate_cost >= original_cost:
        return {'status': 'unknown', 'reason': 'the selected digit product did not lower source RTL cost',
                'baseline_cost': original_cost, 'candidate_cost': candidate_cost}
    if time.monotonic() >= deadline_monotonic or hashlib.sha256(path.read_bytes()).hexdigest() != source_sha:
        return {'status': 'unknown', 'reason': 'weighted packing deadline or original source mismatch'}
    proof = {
        'status': 'proved',
        'artifact_sha256': hashlib.sha256(candidate.encode()).hexdigest(),
        'method': 'transitive-unsigned-packed-weighted-sum',
        'outputs': [{'name': word.name, 'status': 'proved'} for word in words],
        'baseline': {key: baseline[key] for key in ('evidence_id', 'revision', 'artifact_sha256')},
        'digit_certificate': certificate,
    }
    result = {
        'status': 'proved', 'artifact_status': 'proved', 'candidate_verilog': candidate,
        'artifact_proof': proof, 'scope': 'combinational-all-original-outputs',
        'original_source_sha256': source_sha, 'legal_domain': dict(session.legal),
        'outputs_total': len(words), 'proved_outputs': len(words), 'baseline_cost': original_cost,
    }
    if baseline.get('proof_input_view') is not None:
        result['proof_input_view'] = baseline['proof_input_view']
    return audit_result(session, result)
