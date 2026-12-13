"""Verify caller-supplied RTL without admitting assertions into the word IR."""

from __future__ import annotations
import hashlib
import math
from pathlib import Path
import re
import subprocess
import tempfile
import time
from netx.api.session import recommended_timeouts_for_gates
from netx.contracts.strategy import validate_strategy
from netx.expr.parse import parse_expr
from netx.domain.identity import digest
from netx.expr.ast import variables
from netx.providers.rtl_cost import audit_result, audit_result_for_path
from netx.verify.artifact import verify_hybrid_public
from netx.verify.rtl_text import _primitive_keywords, lower_primitive_original_text, lower_text, validate_text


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


def _port_interface(nl):
    return {(w.name, w.width, w.is_input) for w in nl.in_words + nl.out_words}


def _load_original_netlist(original_path, raw, source_sha, base, orig_aig_path, remaining, abc_timeout):
    """Load/lower the immutable original target netlist with tool-stamped AIG caching."""
    from netx.circuit.aiger import parse_aiger
    from netx.verify.cache import load_cached_original_aig, store_cached_original_aig

    if original_path.suffix != ".v":
        return base, None, []
    text, normalization = _primitive_keywords(raw.decode())
    norm_sha = hashlib.sha256(text.encode()).hexdigest()
    if load_cached_original_aig(source_sha, base.name, norm_sha, orig_aig_path):
        return parse_aiger(str(orig_aig_path)), orig_aig_path, normalization
    orig_budget = remaining(max(abc_timeout, 120.0))
    original = None
    if len(text) >= 50_000:
        original = lower_primitive_original_text(
            text,
            orig_aig_path,
            orig_budget,
            base.name,
            max_source_bytes=128 * 1024 * 1024,
        )
    if original is None:
        original = lower_text(
            text,
            orig_aig_path,
            remaining(max(abc_timeout, 120.0)),
            base.name,
            max_source_bytes=128 * 1024 * 1024,
        )
    store_cached_original_aig(source_sha, base.name, norm_sha, orig_aig_path)
    return original, orig_aig_path, normalization


def _run_cec_portfolio(
    original,
    candidate,
    verilog,
    orig_aig_path,
    cand_aig_path,
    cec_left,
    work_deadline,
    legal,
    store,
):
    """Run monolithic adaptive CEC optionally paired with word-frontier CEC and OpenMP SIMD EPS."""
    from netx.verify.cache import canonical_cone_digest
    from netx.verify.cut_utils import has_multi_word_candidates
    from netx.verify.kernel import adaptive_cec_prove, effective_verify_workers
    from netx.verify.omp_eps import OMP_EPS_MAX_BITS, omp_eps_prove_pair
    from netx.verify.sat_sweep import sat_sweep_prove
    from netx.verify.word_frontier import auto_word_frontier_cec

    if not legal and len(original.gates) >= 2_000 and cec_left >= 6.0:
        sw_budget = min(cec_left * 0.15, 10.0)
        sw_res = sat_sweep_prove(
            original, candidate, sw_budget, legal=legal,
            deadline_monotonic=min(work_deadline, time.monotonic() + sw_budget),
        )
        if sw_res.get("status") in ("proved", "refuted"):
            return sw_res
        cec_left = max(0.1, work_deadline - time.monotonic())

    workers = effective_verify_workers(2)
    total_pi_bits = sum(w.width for w in original.in_words)
    use_omp_eps = (
        not legal
        and 25 <= total_pi_bits <= OMP_EPS_MAX_BITS
        and cec_left >= 8.0
    )
    use_wfront = (
        not legal
        and not use_omp_eps
        and len(original.gates) >= 1000
        and cec_left >= 15.0
        and has_multi_word_candidates(verilog, min_wires=1, min_width=4)
    )

    def _format_omp_result(omp_res: dict) -> dict:
        if omp_res.get("status") == "proved":
            return dict(
                omp_res,
                outputs=[
                    {"po": w.name, "width": w.width, "status": "proved", "method": omp_res["method"]}
                    for w in original.out_words
                ],
            )
        if omp_res.get("status") == "refuted":
            fset = set(omp_res.get("failing_outputs") or [])
            return dict(
                omp_res,
                outputs=[
                    {"po": w.name, "width": w.width, "status": "refuted" if w.name in fset else "unknown"}
                    for w in original.out_words
                ],
            )
        return omp_res

    if not use_wfront and not use_omp_eps:
        return adaptive_cec_prove(
            original, candidate, orig_aig_path, cand_aig_path, cec_left,
            legal=legal, store=store, deadline_monotonic=work_deadline,
            cand_verilog=verilog,
        )
    if workers <= 1:
        probe_budget = min(cec_left * 0.12, 6.0)
        mono_res = adaptive_cec_prove(
            original, candidate, orig_aig_path, cand_aig_path, probe_budget,
            legal=legal, store=store,
            deadline_monotonic=min(work_deadline, time.monotonic() + probe_budget),
            cand_verilog=verilog,
        )
        if mono_res.get("status") in ("proved", "refuted"):
            return mono_res
        if use_wfront:
            rem_wf = work_deadline - time.monotonic()
            wf_budget = max(0.0, min(rem_wf * 0.35, 30.0, rem_wf - 5.0)) if rem_wf >= 8.0 else 0.0
            wf_res = (
                auto_word_frontier_cec(
                    original, verilog, wf_budget,
                    legal=legal, store=store,
                    deadline_monotonic=min(work_deadline, time.monotonic() + wf_budget),
                    max_workers=1,
                )
                if wf_budget >= 5.0 else {"status": "unknown"}
            )
            if wf_res.get("status") in ("proved", "refuted"):
                return wf_res
        if use_omp_eps:
            rem_omp = work_deadline - time.monotonic()
            if rem_omp >= 6.0:
                omp_res = _format_omp_result(omp_eps_prove_pair(original, candidate, rem_omp))
                if omp_res.get("status") in ("proved", "refuted"):
                    return omp_res
        rem_tail = work_deadline - time.monotonic()
        if rem_tail >= 1.0:
            return adaptive_cec_prove(
                original, candidate, orig_aig_path, cand_aig_path, rem_tail,
                legal=legal, store=store, deadline_monotonic=work_deadline,
                cand_verilog=verilog,
            )
        return mono_res

    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as cf_wait
    import threading

    cancel_ev = threading.Event()

    def _run_mono():
        return adaptive_cec_prove(
            original, candidate, orig_aig_path, cand_aig_path, cec_left,
            legal=legal, store=store,
            deadline_monotonic=work_deadline, cancel_event=cancel_ev,
            cand_verilog=verilog,
        )

    def _run_wfront():
        if cancel_ev.wait(1.5):
            return {"status": "unknown", "method": "auto-word-frontier-cec", "reason": "cancelled"}
        rem_wf = work_deadline - time.monotonic()
        if rem_wf < 5.0:
            return {"status": "unknown", "method": "auto-word-frontier-cec", "reason": "deadline"}
        return auto_word_frontier_cec(
            original, verilog, rem_wf,
            legal=legal, store=None,
            deadline_monotonic=work_deadline, cancel_event=cancel_ev,
        )

    def _run_omp_eps():
        # Give fast ABC CEC a brief head start before launching multi-threaded OpenMP exhaustive miter.
        if cancel_ev.wait(0.5):
            return {"status": "unknown", "method": "omp-simd-exhaustive-aig-miter", "reason": "cancelled"}
        rem_omp = work_deadline - time.monotonic()
        if rem_omp < 5.0:
            return {"status": "unknown", "method": "omp-simd-exhaustive-aig-miter", "reason": "deadline"}
        return _format_omp_result(
            omp_eps_prove_pair(original, candidate, rem_omp, cancel_event=cancel_ev)
        )

    n_arms = 1 + int(use_wfront) + int(use_omp_eps)
    pool = ThreadPoolExecutor(max_workers=n_arms)
    fut_mono = pool.submit(_run_mono)
    fut_wf = pool.submit(_run_wfront) if use_wfront else None
    fut_omp = pool.submit(_run_omp_eps) if use_omp_eps else None
    pending = {f for f in (fut_mono, fut_wf, fut_omp) if f is not None}
    mono_res = None
    wf_res = None
    omp_res = None
    winner = None
    first_err = None
    try:
        while pending:
            wait_to = None
            if winner is not None:
                wait_to = min(1.5, max(0.1, work_deadline - time.monotonic()))
            done, pending = cf_wait(pending, timeout=wait_to, return_when=FIRST_COMPLETED)
            if not done and winner is not None:
                break
            for f in done:
                try:
                    res = f.result()
                except Exception as exc:
                    if winner is None and first_err is None:
                        first_err = exc
                    res = {"status": "unknown", "method": "portfolio-worker-error", "reason": str(exc)[:300]}
                if f is fut_mono:
                    mono_res = res
                elif f is fut_wf:
                    wf_res = res
                else:
                    omp_res = res
                if winner is None and res.get("status") in ("proved", "refuted"):
                    winner = res
                    cancel_ev.set()
    finally:
        cancel_ev.set()
        pool.shutdown(wait=False, cancel_futures=True)

    if winner is not None:
        if (
            winner in (wf_res, omp_res)
            and winner.get("status") == "proved"
            and store is not None
            and store._db_path is not None
        ):
            c_outs = {w.name: w for w in candidate.out_words}
            w_method = str(winner.get("method", "portfolio-cec"))
            for w in original.out_words:
                o_sha = canonical_cone_digest(original, w.bits)
                c_sha = canonical_cone_digest(candidate, c_outs[w.name].bits)
                store.put_proved_cert(store.cert_key(o_sha, c_sha, {}, scope="po"), w_method)
        return winner
    if mono_res is not None:
        return mono_res
    if wf_res is not None:
        return wf_res
    if omp_res is not None:
        return omp_res
    if first_err is not None:
        raise first_err
    return {
        "status": "unknown",
        "method": "adaptive-cec",
        "reason": "portfolio returned no result",
        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in original.out_words],
    }


def _collect_optional_diagnostics(
    proof,
    original,
    candidate,
    verilog,
    *,
    cex_records=None,
    legal=None,
    source_sha=None,
    sca_diag=None,
    deadline_monotonic=None,
):
    """Run strictly bounded optional diagnostics on leftover headroom; NEVER alters verdict."""
    if candidate is None or proof is None:
        return None, None
    status = proof.get("status")
    if status not in ("refuted", "unknown"):
        return None, None

    if deadline_monotonic is not None:
        headroom = deadline_monotonic - time.monotonic() - 0.35
    else:
        headroom = 5.5
    if headroom < 0.35:
        return None, None

    try:
        if status == "refuted":
            records = cex_records
            if not records and proof.get("counterexample"):
                records = [{"inputs": proof["counterexample"]}]
            if not records:
                return None, None
            from netx.verify.localize import localize_candidate_fault

            return localize_candidate_fault(original, candidate, verilog, records, min(2.5, headroom)), None

        from netx.verify.telemetry import collect_timeout_telemetry

        unp = [o["po"] for o in proof.get("outputs", []) if o.get("status") != "proved"]
        tel = collect_timeout_telemetry(
            original, candidate, verilog, unp, min(5.5, headroom),
            legal=legal,
            cut_dependency_graph=proof.get("dependency_graph"),
            sca_diagnostic=sca_diag,
            orig_source_sha=source_sha,
        )
        return None, tel
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError, NotImplementedError, RuntimeError):
        return None, None


def _budget_warning(n_gates, abc_timeout, arithmetic_timeout, *, total_pi_bits=0, hit_deadline=False):
    """Warn when an unknown/timeout result used budgets below size-derived minimums."""
    rec = recommended_timeouts_for_gates(n_gates, total_pi_bits)
    abc_low = abc_timeout < rec["min_recommended_abc_timeout"]
    arith_low = 0 < arithmetic_timeout < rec["min_recommended_arithmetic_timeout"]
    if not (abc_low or arith_low or hit_deadline):
        return None
    issues = []
    if abc_low:
        issues.append(
            f"abc_timeout={abc_timeout:g}s < recommended minimum {rec['min_recommended_abc_timeout']}s"
        )
    if arith_low:
        issues.append(
            f"arithmetic_timeout={arithmetic_timeout:g}s < recommended minimum {rec['min_recommended_arithmetic_timeout']}s"
        )
    if hit_deadline and not issues:
        issues.append("outer invoke timeout expired before backend proof finished")
    return (
        f"UNDER-BUDGETED PROOF ({'; '.join(issues)} for {n_gates} gates): "
        f"status=unknown does NOT mean the candidate is wrong or unprovable. "
        f"Retry with abc_timeout>={rec['abc_timeout']}, arithmetic_timeout>={rec['arithmetic_timeout']}, "
        f"and outer invoke timeout>={rec['outer_timeout']} (add ~{rec['cold_first_call_extra_s']}s on a cold first call), "
        f"or inspect timeout_telemetry to add strategy cuts/split/bridge."
    )


def _single_module_name(text: str) -> str | None:
    """Return the sole top module name from structural Verilog, or None if ambiguous."""
    cleaned = re.sub(r"//[^\n]*", "", text)
    cleaned = re.sub(r"/\*.*?\*/", "", cleaned, flags=re.S)
    mods = re.findall(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)\b", cleaned)
    return mods[0] if len(mods) == 1 else None


def _run_sim_only_screen(
    original,
    original_path: Path,
    source_sha: str,
    verilog: str,
    *,
    legal: dict,
    orig_frontend: str,
    normalization: list,
    abc_timeout: float,
    deadline_monotonic=None,
    skipped_formal_hints: bool = False,
):
    """Frontend legality + interface + CEX bank + multi-density simulation + localization + cost audit.

    NEVER emits `proved` or admits any proof; returns `candidate` (0 CEX), `refuted` (CEX/interface
    mismatch), or `unknown` (candidate synthesis error/timeout).
    """
    from netx.verify.cache import VerifyStore
    from netx.verify.kernel import multi_density_sim_refute

    artifact_sha = hashlib.sha256(verilog.encode()).hexdigest()

    def remaining(requested):
        if deadline_monotonic is None:
            return requested
        left = deadline_monotonic - time.monotonic()
        if left <= 0:
            raise TimeoutError("owned artifact operation deadline")
        return min(requested, left)

    def stable():
        return hashlib.sha256(original_path.read_bytes()).hexdigest() == source_sha

    store = VerifyStore()
    fault_loc = None
    candidate = None
    diag_cex_records = None
    sim_patterns = 0
    note_extra = (
        " Formal witnesses/strategy/decomposition were skipped because sim_only=True."
        if skipped_formal_hints
        else ""
    )

    try:
        with tempfile.TemporaryDirectory(prefix="netx-rtl-sim-") as directory:
            cand_aig_path = Path(directory) / "candidate.aig"
            try:
                candidate = lower_text(
                    verilog, cand_aig_path, remaining(max(abc_timeout, 30.0))
                )
            except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
                proof = {
                    "status": "unknown",
                    "method": "sim-only-screen",
                    "artifact_sha256": artifact_sha,
                    "reason": f"artifact synthesis: {exc}",
                    "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in original.out_words],
                }
                return audit_result_for_path(
                    original_path,
                    {
                        "status": "unknown",
                        "artifact_status": "unknown",
                        "sim_only": True,
                        "proof_admission": False,
                        "reason": proof["reason"],
                        "artifact_proof": proof,
                        "candidate_verilog": verilog,
                        "original_source_sha256": source_sha,
                        "original_frontend": orig_frontend,
                        "original_primitive_case_normalization": normalization,
                        "scope": "combinational-sim-only-screen",
                        "legal_domain": dict(legal),
                        "outputs_total": len(original.out_words),
                        "proved_outputs": 0,
                    },
                )

            if _port_interface(candidate) != _port_interface(original):
                proof = {
                    "status": "refuted",
                    "method": "sim-only-screen",
                    "artifact_sha256": artifact_sha,
                    "reason": "emitted artifact interface mismatch",
                    "outputs": [{"po": w.name, "width": w.width, "status": "refuted"} for w in original.out_words],
                }
                status = "refuted"
                artifact_status = "refuted"
            else:
                cex_bank = store.load_cex_bank(source_sha, legal)
                sim = multi_density_sim_refute(
                    original, candidate, legal=legal, cex_bank=cex_bank, n_random=256, max_cexs=4
                )
                sim_patterns = int(sim.get("patterns_tested", 0))
                if sim["status"] == "cex":
                    for rec in sim["cexs"]:
                        store.add_cex(source_sha, rec["inputs"], legal)
                    failing_set = set(sim["cexs"][0]["failing_outputs"])
                    proof = {
                        "status": "refuted",
                        "method": "cex-bank-replay" if sim["cexs"][0].get("from_cex_bank") else "multi-density-simulation",
                        "artifact_sha256": artifact_sha,
                        "patterns_tested": sim_patterns,
                        "counterexample": sim["cexs"][0]["inputs"],
                        "outputs": [
                            {"po": w.name, "width": w.width, "status": "refuted" if w.name in failing_set else "unknown"}
                            for w in original.out_words
                        ],
                    }
                    diag_cex_records = sim["cexs"]
                    status = "refuted"
                    artifact_status = "refuted"
                else:
                    proof = {
                        "status": "unverified",
                        "method": "sim-only-screen",
                        "artifact_sha256": artifact_sha,
                        "patterns_tested": sim_patterns,
                        "outputs": [
                            {"po": w.name, "width": w.width, "status": "unverified"}
                            for w in original.out_words
                        ],
                    }
                    status = "candidate"
                    artifact_status = "unverified"

            if not stable():
                return audit_result_for_path(
                    original_path,
                    {
                        "status": "unknown",
                        "artifact_status": "unknown",
                        "sim_only": True,
                        "proof_admission": False,
                        "reason": "original source changed during artifact check",
                        "candidate_verilog": verilog,
                        "original_source_sha256": source_sha,
                        "scope": "combinational-sim-only-screen",
                        "legal_domain": dict(legal),
                    },
                )

            if status == "refuted" and diag_cex_records:
                fault_loc, _ = _collect_optional_diagnostics(
                    proof, original, candidate, verilog,
                    cex_records=diag_cex_records,
                    legal=legal,
                    source_sha=source_sha,
                    deadline_monotonic=deadline_monotonic,
                )
    except TimeoutError as exc:
        return audit_result_for_path(
            original_path,
            {
                "status": "unknown",
                "artifact_status": "unknown",
                "sim_only": True,
                "proof_admission": False,
                "reason": str(exc),
                "candidate_verilog": verilog,
                "original_source_sha256": source_sha,
                "scope": "combinational-sim-only-screen",
                "legal_domain": dict(legal),
            },
        )

    out = {
        "status": status,
        "artifact_status": artifact_status,
        "sim_only": True,
        "proof_admission": False,
        "sim_patterns_tested": sim_patterns,
        "artifact_proof": proof,
        "candidate_verilog": verilog,
        "scope": "combinational-sim-only-screen",
        "original_source_sha256": source_sha,
        "original_frontend": orig_frontend,
        "original_primitive_case_normalization": normalization,
        "legal_domain": dict(legal),
        "outputs_total": len(original.out_words),
        "proved_outputs": 0,
        "note": (
            f"SIMULATION SCREEN ONLY (sim_only=True, {sim_patterns} patterns + CEX bank): "
            f"{'0 counterexamples found — NOT a formal equivalence proof. Run check_artifact(..., sim_only=False) with recommended timeouts to prove.' if status == 'candidate' else 'counterexample found; inspect fault_localization to fix locally.'}"
            f"{note_extra}"
        ),
        "limitations": [
            "sim_only=True checks candidate synthesis legality, port interface, CEX bank, multi-density simulation, fault localization, and source cost only",
            "sim_only=True NEVER establishes formal equivalence; status=candidate requires a full check_artifact(..., sim_only=False) proof",
        ],
    }
    if fault_loc is not None:
        out["fault_localization"] = fault_loc
    return audit_result_for_path(original_path, out)


def check_artifact_sim_only_cached(
    original_path,
    verilog,
    *,
    abc_timeout=30.0,
    deadline_monotonic=None,
    skipped_formal_hints=False,
):
    """Fast `check_artifact(..., sim_only=True)` using the cached binary original AIG without `Session` parse.

    Returns None when the original AIG is not cached or the target uses cell/contract step views,
    so the worker can cleanly fall back to `restore(...)` + `check_artifact(..., sim_only=True)`.
    """
    from netx.circuit.aiger import parse_aiger
    from netx.verify.cache import load_cached_original_aig

    orig_path = Path(original_path)
    if orig_path.suffix != ".v":
        return None
    if orig_path.with_name("cells.v").is_file() or orig_path.with_name("contract.json").is_file():
        return None
    abc_timeout = _budget(abc_timeout)
    validate_text(verilog)
    raw = orig_path.read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    text, normalization = _primitive_keywords(raw.decode())
    top_name = _single_module_name(text)
    if not top_name:
        return None
    norm_sha = hashlib.sha256(text.encode()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="netx-orig-aig-cache-") as directory:
        orig_aig_path = Path(directory) / "original.aig"
        if not load_cached_original_aig(source_sha, top_name, norm_sha, orig_aig_path):
            return None
        original = parse_aiger(str(orig_aig_path))
    return _run_sim_only_screen(
        original,
        orig_path,
        source_sha,
        verilog,
        legal={},
        orig_frontend="cached binary original AIG (sim_only fast path)",
        normalization=normalization,
        abc_timeout=abc_timeout,
        deadline_monotonic=deadline_monotonic,
        skipped_formal_hints=skipped_formal_hints,
    )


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
    sim_only=False,
    *,
    deadline_monotonic=None,
    authorized_component_proofs=None,
):
    """Check exactly this independent candidate at every original output.

    Set `sim_only=True` for fast candidate synthesis-legality, interface,
    CEX-bank, multi-density simulation, fault localization, and source-RTL operator
    cost screening without running heavy formal proof engines (returns
    `candidate` on 0 CEX — never `proved` — or `refuted`).

    Untrusted optional witnesses, decomposition, or declarative `strategy`
    (cuts / split / bridge) are independently certified. Immutable original
    lowering is content-addressed cached; refuted artifacts receive fast
    multi-CEX selector-guarded fault localization; timed-out/unknown proofs
    retain partial proved output certificates, bounded white-box timeout
    telemetry, and budget warnings when timeouts are below size-derived minimums.
    """
    if session.focus_spec or session.states:
        return {
            "status": "unsupported",
            "reason": "external RTL check requires the original combinational view",
        }
    if type(sim_only) is not bool:
        raise ValueError("invalid sim_only flag")
    if type(polynomial_backend) is not str or polynomial_backend not in ("sparse", "weighted"):
        raise ValueError("invalid polynomial backend")
    if type(decomposition_backend) is not str or decomposition_backend not in ("expressions", "actual", "actual_partition", "actual_refined"):
        raise ValueError("invalid decomposition backend")
    if decomposition_backend in ("actual", "actual_partition", "actual_refined") and decomposition is None:
        raise ValueError("actual decomposition backend requires explicit decomposition")
    if authorized_component_proofs and (decomposition_backend=='expressions' or decomposition is None):
        raise ValueError('component proofs require explicit actual decomposition')
    if strategy is not None:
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

    if sim_only:
        from netx.circuit.aiger import parse_aiger
        from netx.verify.cache import load_cached_original_aig

        original = session.base
        normalization = []
        orig_frontend = "bound structural netlist (sim_only cold screen)"
        if original_path.suffix == ".v":
            text, normalization = _primitive_keywords(raw.decode())
            norm_sha = hashlib.sha256(text.encode()).hexdigest()
            with tempfile.TemporaryDirectory(prefix="netx-orig-aig-cache-") as directory:
                orig_aig_path = Path(directory) / "original.aig"
                if load_cached_original_aig(source_sha, session.base.name, norm_sha, orig_aig_path):
                    original = parse_aiger(str(orig_aig_path))
                    orig_frontend = "cached binary original AIG (sim_only screen)"
        return _run_sim_only_screen(
            original,
            original_path,
            source_sha,
            verilog,
            legal=session.legal,
            orig_frontend=orig_frontend,
            normalization=normalization,
            abc_timeout=abc_timeout,
            deadline_monotonic=deadline_monotonic,
            skipped_formal_hints=bool(witnesses or strategy is not None or decomposition is not None),
        )

    witnesses = {} if witnesses is None else witnesses
    expected = {w.name for w in session.base.out_words}
    if not isinstance(witnesses, dict) or set(witnesses) - expected:
        raise ValueError("witness keys must be original output names")
    widths = {w.name: w.width for w in session.base.in_words}
    expressions = {}
    for name, text in witnesses.items():
        if not isinstance(text, str) or not 0 < len(text) <= 65536:
            raise ValueError("witness must contain1..65536 characters")
        try:
            expr = parse_expr(text, widths)
            used_vars = variables(expr)
        except RecursionError as exc:
            raise ValueError("witness expression exceeds nesting limit") from exc
        if used_vars - widths.keys():
            raise ValueError("witnesses may use original primary inputs only")
        expressions[name] = expr

    arithmetic_attempt = None
    witness_policy = (
        "PI proposals or untrusted cut/component/strategy definitions; independent complete "
        "artifact proof may bypass unused witnesses; no saved overlay assertions"
    )
    base_n_gates = len(session.base.gates)
    base_pi_bits = sum(w.width for w in session.base.in_words)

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
        payload = {
            "status": "unknown",
            "artifact_status": "unknown",
            "reason": reason,
            "artifact_proof": proof,
            "candidate_verilog": verilog,
            "original_source_sha256": source_sha,
            "scope": "combinational-all-original-outputs",
            "legal_domain": dict(session.legal),
            "witness_policy": witness_policy,
        }
        bwarn = _budget_warning(
            base_n_gates, abc_timeout, arithmetic_timeout,
            total_pi_bits=base_pi_bits,
            hit_deadline=("deadline" in str(reason).lower()),
        )
        if bwarn is not None:
            payload["budget_warning"] = bwarn
        return audit_result(session, payload)

    def arithmetic_check(*, backend_override: str | None = None):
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
            polynomial_backend=backend_override or polynomial_backend,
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

    from netx.verify.cache import VerifyStore
    from netx.verify.kernel import (
        auto_poly_sca_prove,
        eps_prove_pair,
        multi_density_sim_refute,
    )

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
        diag_cex_records = None
        sca_diag = None
        candidate = None
        with tempfile.TemporaryDirectory(prefix="netx-rtl-original-") as directory:
            orig_aig_path = Path(directory) / "original.aig"
            cand_aig_path = Path(directory) / "candidate.aig"
            original, orig_aig_path, normalization = _load_original_netlist(
                original_path, raw, source_sha, session.base, orig_aig_path, remaining, abc_timeout
            )
            if _port_interface(original) != _port_interface(session.base):
                return unknown(
                    "independent original frontend interface disagrees with bound target"
                )

            def _run_unified_kernel(*, use_strategy=None):
                nonlocal candidate, diag_cex_records, sca_diag
                skip_cand_aig = (
                    isinstance(use_strategy, dict)
                    and isinstance(use_strategy.get("bridge"), dict)
                    and isinstance(use_strategy["bridge"].get("leg2_strategy"), dict)
                    and (
                        "contract" in use_strategy["bridge"]["leg2_strategy"]
                        or "proof" in use_strategy["bridge"]["leg2_strategy"]
                    )
                )
                if candidate is None and not skip_cand_aig:
                    try:
                        candidate = lower_text(
                            verilog, cand_aig_path, remaining(max(abc_timeout, 30.0))
                        )
                    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
                        candidate = None
                        return {
                            "status": "unknown",
                            "method": "unified-combinational-kernel",
                            "artifact_sha256": artifact_sha,
                            "reason": f"artifact synthesis: {exc}",
                            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in original.out_words],
                        }
                if candidate is not None and _port_interface(candidate) != _port_interface(original):
                    return {
                        "status": "refuted",
                        "method": "unified-combinational-kernel",
                        "artifact_sha256": artifact_sha,
                        "reason": "emitted artifact interface mismatch",
                        "outputs": [{"po": w.name, "width": w.width, "status": "refuted"} for w in original.out_words],
                    }
                # L0: Millisecond CEX bank replay + multi-density simulation filter
                if candidate is not None:
                    cex_bank = store.load_cex_bank(source_sha, session.legal)
                    sim = multi_density_sim_refute(
                        original, candidate, legal=session.legal, cex_bank=cex_bank, n_random=256, max_cexs=4
                    )
                    if sim["status"] == "cex":
                        for rec in sim["cexs"]:
                            store.add_cex(source_sha, rec["inputs"], session.legal)
                        failing_set = set(sim["cexs"][0]["failing_outputs"])
                        diag_cex_records = sim["cexs"]
                        return {
                            "status": "refuted",
                            "method": "cex-bank-replay" if sim["cexs"][0].get("from_cex_bank") else "multi-density-simulation",
                            "artifact_sha256": artifact_sha,
                            "counterexample": sim["cexs"][0]["inputs"],
                            "outputs": [
                                {"po": w.name, "width": w.width, "status": "refuted" if w.name in failing_set else "unknown"}
                                for w in original.out_words
                            ],
                        }
                if use_strategy is not None:
                    from netx.circuit.netlist import Netlist
                    from netx.verify.cec import _abc_cec
                    from netx.verify.omp_eps import OMP_EPS_MAX_BITS, omp_eps_prove_pair
                    from netx.verify.sca import write_named_aig
                    from netx.verify.strategy import execute_strategy

                    outer_left = remaining(abc_timeout)
                    strat_budget = max(0.5, outer_left - (2.5 if outer_left > 8.0 else 0.0))
                    total_pi_bits = sum(w.width for w in original.in_words)

                    def _wrap_omp_strat_result(omp_r: dict) -> dict:
                        if omp_r.get("status") == "proved":
                            return {
                                "status": "proved",
                                "method": "public-hybrid-output-certificates",
                                "kernel_method": omp_r["method"],
                                "artifact_sha256": artifact_sha,
                                "planned_patterns": omp_r.get("planned_patterns"),
                                "covered_patterns": omp_r.get("covered_patterns"),
                                "outputs": [
                                    {"po": w.name, "width": w.width, "status": "proved", "method": omp_r["method"]}
                                    for w in original.out_words
                                ],
                                "seconds": omp_r.get("seconds"),
                            }
                        if omp_r.get("status") == "refuted":
                            if omp_r.get("counterexample"):
                                store.add_cex(source_sha, omp_r["counterexample"], session.legal)
                            fset = set(omp_r.get("failing_outputs") or [])
                            return {
                                "status": "refuted",
                                "method": omp_r["method"],
                                "artifact_sha256": artifact_sha,
                                "counterexample": omp_r.get("counterexample"),
                                "outputs": [
                                    {"po": w.name, "width": w.width, "status": "refuted" if w.name in fset else "unknown"}
                                    for w in original.out_words
                                ],
                                "seconds": omp_r.get("seconds"),
                            }
                        return omp_r

                    # On large unconstrained <=32-PI circuits (e.g. 32-bit math/LUT pipelines),
                    # partition-pruned OpenMP SIMD exhaustive simulation closes all 2^I inputs in ~10s,
                    # avoiding multi-minute cut timeouts or 1024-case split blowups.
                    omp_tried_whole = False
                    omp_whole_reason: str | None = None
                    if (
                        not session.legal
                        and 25 <= total_pi_bits <= OMP_EPS_MAX_BITS
                        and len(original.gates) >= 5000
                        and strat_budget >= 15.0
                        and "bridge" not in use_strategy
                    ):
                        omp_tried_whole = True
                        omp_fast = omp_eps_prove_pair(
                            original, candidate, min(strat_budget * 0.40, 30.0), workdir=Path(directory)
                        )
                        if omp_fast.get("status") in ("proved", "refuted"):
                            return _wrap_omp_strat_result(omp_fast)
                        if omp_fast.get("reason") and "toolchain unavailable" in str(omp_fast["reason"]).lower():
                            omp_whole_reason = str(omp_fast["reason"])
                        outer_left = remaining(abc_timeout)
                        strat_budget = max(0.5, outer_left - (2.5 if outer_left > 8.0 else 0.0))

                    strat_orig = original
                    # Preserve original `.v` internal wire names (e.g. `w_5157`) for explicit `original_nets`
                    # cuts after formally bridging `session.base` to the independent Yosys `orig_aig_path`.
                    def _needs_orig_names(st_obj) -> bool:
                        if not isinstance(st_obj, dict):
                            return False
                        if any(isinstance(c, dict) and c.get("original_nets") for c in (st_obj.get("cuts") or [])):
                            return True
                        br = st_obj.get("bridge")
                        return isinstance(br, dict) and _needs_orig_names(br.get("strategy"))

                    if (
                        original_path.suffix == ".v"
                        and orig_aig_path is not None
                        and _needs_orig_names(use_strategy)
                        and strat_budget > 2.0
                    ):
                        try:
                            b = session.base
                            base_aig = Path(directory) / "base_named.aig"
                            write_named_aig(b, b.in_words, b.out_words, base_aig)
                            br_st, _ = _abc_cec(str(orig_aig_path), str(base_aig), min(10.0, strat_budget * 0.25))
                            if br_st == "equiv":
                                strat_orig = Netlist(
                                    b.name, b.n_nets, dict(b.net_names), list(b.gates),
                                    list(b.pis), list(b.pos), list(b.in_words), list(b.out_words),
                                    b.const0, b.const1,
                                )
                        except (OSError, ValueError, RuntimeError):
                            strat_orig = original
                    res = execute_strategy(
                        strat_orig, candidate, verilog, orig_aig_path, cand_aig_path,
                        use_strategy, strat_budget, legal=session.legal, store=store,
                        skip_whole_omp=omp_tried_whole,
                    )
                    res["artifact_sha256"] = artifact_sha
                    if res["status"] == "unknown" and omp_whole_reason and "omp_eps_reason" not in res:
                        res["omp_eps_reason"] = omp_whole_reason
                    if res["status"] == "refuted" and res.get("counterexample"):
                        store.add_cex(source_sha, res["counterexample"], session.legal)
                    if (
                        res["status"] == "unknown"
                        and not session.legal
                        and not omp_tried_whole
                        and "bridge" not in use_strategy
                        and len(original.gates) >= 5000
                        and 25 <= total_pi_bits <= OMP_EPS_MAX_BITS
                    ):
                        rem_omp = remaining(abc_timeout) - 1.0
                        if rem_omp >= 4.0:
                            omp_fb = omp_eps_prove_pair(
                                original, candidate, rem_omp, workdir=Path(directory)
                            )
                            if omp_fb.get("status") in ("proved", "refuted"):
                                return _wrap_omp_strat_result(omp_fb)
                    return res

                # Unified L1 (EPS) -> L2 (Auto-Poly + &dc2-SCA) -> L3 (Adaptive CEC + Portfolio)
                outer_left = remaining(abc_timeout)
                reserve_tel = 5.0 if outer_left > 25.0 else (2.5 if outer_left > 8.0 else 0.0)
                work_deadline = time.monotonic() + max(0.5, outer_left - reserve_tel)

                eps = eps_prove_pair(original, candidate, max(0.1, work_deadline - time.monotonic()), legal=session.legal)
                if eps["status"] == "proved":
                    return {
                        "status": "proved",
                        "method": "public-hybrid-output-certificates",
                        "kernel_method": eps["method"],
                        "artifact_sha256": artifact_sha,
                        "coverage_digest": eps.get("coverage_digest"),
                        "covered_patterns": eps["covered_patterns"],
                        "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": eps["method"]} for w in original.out_words],
                    }
                if eps["status"] == "refuted":
                    store.add_cex(source_sha, eps["counterexample"], session.legal)
                    fset = set(eps.get("failing_outputs") or [])
                    return {
                        "status": "refuted",
                        "method": eps["method"],
                        "artifact_sha256": artifact_sha,
                        "counterexample": eps["counterexample"],
                        "outputs": [{"po": w.name, "width": w.width, "status": "refuted" if w.name in fset else "unknown"} for w in original.out_words],
                    }

                if not session.legal and (work_deadline - time.monotonic()) > 1.0:
                    # On huge (>25k gate) structural pure-polynomial targets (e.g. wide multipliers),
                    # give Arisca enough budget to finish `&dc2` + algebraic extraction before falling
                    # back to certified-adder-boolean-polynomial (`sparse`) or flat CEC.
                    sca_cap = (
                        min(max(45.0, abc_timeout * 0.55), 90.0)
                        if base_n_gates > 25000
                        else max(15.0, abc_timeout * 0.80)
                    )
                    sca_budget = min((work_deadline - time.monotonic()) * 0.80, sca_cap)
                    auto_sca = auto_poly_sca_prove(original, verilog, sca_budget, cand=candidate)
                    if auto_sca is not None:
                        sca_diag = {k: v for k, v in auto_sca.items() if k != "outputs"}
                        if auto_sca["status"] == "proved":
                            return dict(
                                auto_sca,
                                method="public-hybrid-output-certificates",
                                kernel_method=auto_sca.get("method", "auto-polynomial-sca"),
                                artifact_sha256=artifact_sha,
                            )
                        # On large (>25k gates) pure polynomial RTL targets where Arisca timed out,
                        # fall back to certified-adder-boolean-polynomial (`sparse` then `weighted`) before raw CEC!
                        if (
                            arithmetic_attempt is None
                            and arithmetic_timeout > 0
                            and original_path.suffix == ".v"
                            and (work_deadline - time.monotonic()) > 5.0
                        ):
                            from netx.sat.engine import SatSolver
                            if SatSolver.supports_conflict_budget():
                                arith_res = arithmetic_check(backend_override="sparse")
                                if arith_res is not None:
                                    ap = dict(arith_res["artifact_proof"])
                                    ap["artifact_sha256"] = artifact_sha
                                    return ap

                cec_left = max(0.2, work_deadline - time.monotonic())
                res = _run_cec_portfolio(
                    original, candidate, verilog, orig_aig_path, cand_aig_path,
                    cec_left, work_deadline, session.legal, store,
                )
                res["artifact_sha256"] = artifact_sha
                if res["status"] == "proved":
                    res["kernel_method"] = res.get("method", "adaptive-cec")
                    res["method"] = "public-hybrid-output-certificates"
                elif res["status"] == "refuted" and res.get("counterexample"):
                    store.add_cex(source_sha, res["counterexample"], session.legal)
                return res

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
                proof = _run_unified_kernel(use_strategy=strategy)
            else:
                if decomposition is not None:
                    result = arithmetic_check()
                    if result is not None:
                        result["artifact_proof"]["decomposition_attempt"] = attempt
                        return result
                try:
                    proof = verify_hybrid_public(
                        original,
                        verilog,
                        expressions,
                        legal=session.legal,
                        timeout=remaining(abc_timeout),
                        strict_source=True,
                        canonical_original=session.base if original_path.suffix == ".v" else None,
                    )
                except RecursionError:
                    proof = {
                        "status": "unknown",
                        "method": "public-hybrid-output-certificates",
                        "artifact_sha256": artifact_sha,
                        "reason": "witness expression exceeded nesting limit",
                        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in original.out_words],
                    }
                # Untrusted PI witnesses must never prevent a valid candidate from being proved
                # by the unified kernel when budget remains.
                if proof["status"] == "unknown" and decomposition is None:
                    try:
                        rem_fb = remaining(abc_timeout)
                    except TimeoutError:
                        rem_fb = 0.0
                    if rem_fb > 1.0:
                        fb = _run_unified_kernel(use_strategy=None)
                        if fb["status"] in ("proved", "refuted"):
                            fb["witness_attempt"] = proof
                            proof = fb
            if attempt is not None and proof is not attempt:
                proof["decomposition_attempt"] = attempt
            if arithmetic_attempt is not None:
                proof["arithmetic_attempt"] = arithmetic_attempt

            # Lock verdict against original stability and proof deadline BEFORE optional diagnostics!
            if not stable():
                return unknown("original source changed during artifact check")
            if proof["status"] == "proved":
                remaining(abc_timeout)
            elif proof["status"] == "unknown" and deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                raise TimeoutError("owned artifact operation deadline")

            # Optional diagnostics consume strictly remaining headroom and NEVER downgrade a locked verdict.
            if candidate is not None and proof["status"] in ("refuted", "unknown"):
                fault_loc, timeout_tel = _collect_optional_diagnostics(
                    proof, original, candidate, verilog,
                    cex_records=diag_cex_records,
                    legal=session.legal,
                    source_sha=source_sha,
                    sca_diag=sca_diag,
                    deadline_monotonic=deadline_monotonic,
                )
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
    if proof["status"] == "unknown":
        bwarn = _budget_warning(
            base_n_gates, abc_timeout, arithmetic_timeout,
            total_pi_bits=base_pi_bits,
            hit_deadline=False,
        )
        if bwarn is not None:
            out["budget_warning"] = bwarn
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


def check_rewrite(session, baseline, verilog=None, abc_timeout=30., strategy=None, *, proof_script=None, refactor_control=False, deadline_monotonic):
    """Verify an exact revised artifact starting from a host-validated proof.

    Engine hierarchy (word-level BEFORE bit-blasting, plus full strategy & LCF support):
      - `proof_script`: process-isolated LCF Python tactic script driving NetX's trusted
        word-level kernel (`bv`/`eval`/`math`) over real Yosys RTLIL; emits pure static
        `strategy.proof` trace for `witnesses.json` replay (ZERO AIG bit-blasting).
      - `strategy.proof` / `strategy.contract`: declarative word-level proof over Yosys
        RTLIL + Z3 (`QF_BV`/`QF_NRA`), ZERO AIG bit-blasting.
      - Default (no strategy) & word-level precheck:
          1. Word-level `PolynomialRTL` (`matching_outputs`, NO bit-blasting)
          2. Word-level multi-solver BV-SMT (`bitwuzla`/`boolector`/`z3`/`cvc5`, NO bit-blasting)
          3. Automatic word-level frontier sweeping (`word_frontier_rtl_equiv`, NO bit-blasting)
          4. Bit-level L0 sim -> L1 EPS -> L2 `auto_poly_sca_prove` -> L3 full `_run_cec_portfolio`
      - `strategy` (`cuts` / `split` / `bridge`): fast word-level frontier precheck then full `execute_strategy` engine!
    """
    from netx.verify.bridge import bitwuzla_rtl_equiv
    from netx.verify.cache import VerifyStore
    from netx.verify.kernel import auto_poly_sca_prove, eps_prove_pair, multi_density_sim_refute
    from netx.verify.lcf_runner import execute_lcf_proof_script
    from netx.verify.polynomial_pair import matching_outputs
    from netx.verify.lemma_kernel import execute_lemma_proof
    from netx.verify.strategy import execute_strategy
    from netx.verify.word_frontier_smt import word_frontier_rtl_equiv
    from netx.verify.word_smt import execute_contract_strategy

    abc_timeout = _budget(abc_timeout)
    path, source_sha = _bound_rewrite(session, baseline)
    refactor_meta = None
    if refactor_control:
        if strategy is not None or proof_script is not None:
            raise ValueError("refactor_control=True cannot be combined with strategy or proof_script")
        from netx.verify.control_refactor import try_refactor_control_rtl

        source_rtl = baseline['verilog'] if verilog is None else verilog
        validate_text(source_rtl)
        ref_res = try_refactor_control_rtl(source_rtl, top='top')
        if ref_res is None:
            return {
                'status': 'unknown',
                'artifact_status': 'unverified',
                'reason': 'control-flow refactoring produced no operator-cost reduction on this RTL',
            }
        verilog, before_cost, after_cost = ref_res
        refactor_meta = {'before_cost': before_cost, 'after_cost': after_cost}
    if not isinstance(verilog, str) or not verilog:
        raise ValueError("verilog is required unless refactor_control=True")
    validate_text(verilog)
    if strategy is not None and proof_script is not None:
        raise ValueError("pass either strategy or proof_script, not both")
    if strategy is not None:
        validate_strategy(strategy)
    artifact_sha = hashlib.sha256(verilog.encode()).hexdigest()
    left = min(abc_timeout, deadline_monotonic - time.monotonic())
    if left <= 0:
        raise TimeoutError('rewrite operation deadline')

    store = VerifyStore()
    fault_loc = None
    timeout_tel = None
    reference = None
    candidate = None
    diag_cex_records = None
    in_words = session.base.in_words
    out_words = session.base.out_words
    equivalence = None

    # Route A: Explicit word-level proof (isolated LCF Python `proof_script`, `strategy.proof`, or `strategy.contract`) — ZERO AIG bit-blasting!
    if proof_script is not None:
        equivalence = execute_lcf_proof_script(
            baseline['verilog'], verilog, proof_script, left, legal=session.legal
        )
        equivalence['artifact_sha256'] = artifact_sha
    elif strategy is not None and "proof" in strategy:
        equivalence = execute_lemma_proof(
            baseline['verilog'], verilog, strategy["proof"], left, legal=session.legal
        )
        equivalence['artifact_sha256'] = artifact_sha
    elif strategy is not None and "contract" in strategy:
        equivalence = execute_contract_strategy(
            baseline['verilog'], verilog, strategy["contract"], left, legal=session.legal
        )
        equivalence['artifact_sha256'] = artifact_sha

    # Route B: Default word-level fast tiers BEFORE any AIG bit-blasting!
    from netx.verify.omp_eps import OMP_EPS_MAX_BITS as _RW_OMP_MAX_BITS

    can_word_fast = len(baseline['verilog']) <= 128_000 and len(verilog) <= 128_000
    total_pi_bits_rw = sum(w.width for w in in_words)
    fast_omp_eligible = not session.legal and 25 <= total_pi_bits_rw <= _RW_OMP_MAX_BITS
    if equivalence is None and strategy is None:
        if can_word_fast and not session.legal:
            matched = matching_outputs(
                baseline['verilog'], verilog, in_words, out_words, min(left * 0.25, 5.0)
            )
            if len(matched) == len(out_words):
                equivalence = {
                    'status': 'proved',
                    'method': 'public-hybrid-output-certificates',
                    'artifact_sha256': artifact_sha,
                    'outputs': [
                        {'po': w.name, 'width': w.width, 'status': 'proved',
                         'method': 'typed-rtl-polynomial-computed-bits', **matched[w.name]}
                        for w in out_words
                    ],
                }
        if equivalence is None and can_word_fast:
            rem_smt = min(abc_timeout, deadline_monotonic - time.monotonic())
            if rem_smt > 1.0:
                bw_cap = min(rem_smt * 0.15, 3.0) if fast_omp_eligible else min(rem_smt * 0.35, 15.0)
                bw = bitwuzla_rtl_equiv(
                    baseline['verilog'], verilog, in_words, out_words,
                    bw_cap, legal=session.legal,
                )
                if bw['status'] == 'proved':
                    equivalence = {
                        'status': 'proved', 'method': bw['method'], 'artifact_sha256': artifact_sha,
                        'outputs': [{'po': w.name, 'width': w.width, 'status': 'proved', 'method': bw['method']} for w in out_words],
                    }
                elif bw['status'] == 'refuted':
                    equivalence = {
                        'status': 'refuted', 'method': bw.get('method', 'word-smt'),
                        'artifact_sha256': artifact_sha,
                        'reason': bw.get('reason'),
                        'outputs': [{'po': w.name, 'width': w.width, 'status': 'refuted'} for w in out_words],
                    }
        if equivalence is None and can_word_fast and not fast_omp_eligible:
            rem_wf = min(abc_timeout, deadline_monotonic - time.monotonic())
            if rem_wf > 2.0:
                wf = word_frontier_rtl_equiv(
                    baseline['verilog'], verilog, min(rem_wf * 0.35, 18.0), legal=session.legal,
                )
                if wf['status'] == 'proved':
                    equivalence = dict(wf, artifact_sha256=artifact_sha)
                elif wf['status'] == 'refuted':
                    if wf.get('counterexample'):
                        store.add_cex(source_sha, wf['counterexample'], session.legal)
                    equivalence = dict(wf, artifact_sha256=artifact_sha)
    elif equivalence is None and strategy is not None and can_word_fast and "bridge" not in strategy:
        # Even when caller provided cut/split hints, try a quick word-level frontier precheck
        # BEFORE spending minutes lowering two huge behavioral RTLs to gate-level AIGs!
        rem_wf = min(abc_timeout, deadline_monotonic - time.monotonic())
        if rem_wf > 4.0:
            wf = word_frontier_rtl_equiv(
                baseline['verilog'], verilog, min(rem_wf * 0.20, 12.0), legal=session.legal,
            )
            if wf['status'] == 'proved':
                equivalence = dict(wf, artifact_sha256=artifact_sha)
            elif wf['status'] == 'refuted':
                if wf.get('counterexample'):
                    store.add_cex(source_sha, wf['counterexample'], session.legal)
                equivalence = dict(wf, artifact_sha256=artifact_sha)

    # Route C: Bit-level lowering + strategy (`cuts`/`split`/`bridge`) or full CEC/SCA/frontier portfolio
    if equivalence is None:
        skip_cand_aig = (
            isinstance(strategy, dict)
            and isinstance(strategy.get("bridge"), dict)
            and isinstance(strategy["bridge"].get("leg2_strategy"), dict)
            and (
                "contract" in strategy["bridge"]["leg2_strategy"]
                or "proof" in strategy["bridge"]["leg2_strategy"]
            )
        )
        with tempfile.TemporaryDirectory(prefix='netx-rewrite-') as directory:
            ref_aig = Path(directory) / 'baseline.aig'
            cand_aig = Path(directory) / 'candidate.aig'
            rem_lo = min(abc_timeout, deadline_monotonic - time.monotonic())
            if rem_lo <= 0.1:
                raise TimeoutError('rewrite lowering consumed the deadline')
            try:
                reference = lower_text(baseline['verilog'], ref_aig, rem_lo)
            except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
                equivalence = {
                    'status': 'unknown', 'method': 'rewrite-lowering', 'artifact_sha256': artifact_sha,
                    'reason': f'baseline lowering failed: {exc}'[:400],
                    'outputs': [{'po': w.name, 'width': w.width, 'status': 'unknown'} for w in out_words],
                }
            if equivalence is None and not skip_cand_aig:
                rem_lo = min(abc_timeout, deadline_monotonic - time.monotonic())
                if rem_lo <= 0.1:
                    raise TimeoutError('rewrite lowering consumed the deadline')
                try:
                    candidate = lower_text(verilog, cand_aig, rem_lo)
                except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
                    equivalence = {
                        'status': 'unknown', 'method': 'rewrite-lowering', 'artifact_sha256': artifact_sha,
                        'reason': (
                            f'candidate lowering failed ({exc}); for wide dividers/multipliers or '
                            'cross-algorithmic rewrites use strategy.proof (word-level bv/eval/math lemma kernel)'
                        )[:500],
                        'outputs': [{'po': w.name, 'width': w.width, 'status': 'unknown'} for w in out_words],
                    }
            if equivalence is None and candidate is not None and _port_interface(candidate) != _port_interface(reference):
                equivalence = {
                    'status': 'refuted', 'artifact_sha256': artifact_sha,
                    'reason': 'emitted artifact interface mismatch',
                    'outputs': [{'po': w.name, 'width': w.width, 'status': 'refuted'} for w in reference.out_words],
                }
            if equivalence is None and candidate is not None:
                sim = multi_density_sim_refute(
                    reference, candidate, legal=session.legal,
                    cex_bank=store.load_cex_bank(source_sha, session.legal), n_random=256, max_cexs=4,
                )
                if sim['status'] == 'cex':
                    for rec in sim['cexs']:
                        store.add_cex(source_sha, rec['inputs'], session.legal)
                    fset = set(sim['cexs'][0]['failing_outputs'])
                    equivalence = {
                        'status': 'refuted', 'method': 'rewrite-simulation', 'artifact_sha256': artifact_sha,
                        'counterexample': sim['cexs'][0]['inputs'],
                        'outputs': [
                            {'po': w.name, 'width': w.width, 'status': 'refuted' if w.name in fset else 'unknown'}
                            for w in reference.out_words
                        ],
                    }
                    diag_cex_records = sim['cexs']

            if equivalence is None and strategy is not None:
                rem_st = max(0.2, min(abc_timeout, deadline_monotonic - time.monotonic()) - (2.0 if (deadline_monotonic - time.monotonic()) > 6.0 else 0.0))
                equivalence = execute_strategy(
                    reference, candidate, verilog, ref_aig, cand_aig if candidate is not None else None,
                    strategy, rem_st, legal=session.legal, store=store,
                )
                equivalence['artifact_sha256'] = artifact_sha
                if equivalence['status'] == 'refuted' and equivalence.get('counterexample'):
                    store.add_cex(source_sha, equivalence['counterexample'], session.legal)

            if equivalence is None:
                rem_now = min(abc_timeout, deadline_monotonic - time.monotonic())
                if rem_now > 0.5:
                    eps_rw = eps_prove_pair(
                        reference, candidate, min(rem_now * 0.45, 15.0), legal=session.legal,
                    )
                    if eps_rw["status"] == "proved":
                        equivalence = {
                            'status': 'proved', 'method': eps_rw['method'], 'artifact_sha256': artifact_sha,
                            'coverage_digest': eps_rw.get('coverage_digest'),
                            'covered_patterns': eps_rw['covered_patterns'],
                            'outputs': [{'po': w.name, 'width': w.width, 'status': 'proved', 'method': eps_rw['method']} for w in reference.out_words],
                        }
                    elif eps_rw["status"] == "refuted":
                        store.add_cex(source_sha, eps_rw['counterexample'], session.legal)
                        fset = set(eps_rw.get('failing_outputs') or [])
                        equivalence = {
                            'status': 'refuted', 'method': eps_rw['method'], 'artifact_sha256': artifact_sha,
                            'counterexample': eps_rw['counterexample'],
                            'outputs': [{'po': w.name, 'width': w.width, 'status': 'refuted' if w.name in fset else 'unknown'} for w in reference.out_words],
                        }
                if equivalence is None and not session.legal:
                    rem_sca = min(abc_timeout, deadline_monotonic - time.monotonic())
                    if rem_sca > 2.0:
                        auto_sca = auto_poly_sca_prove(reference, verilog, min(rem_sca * 0.35, 20.0), cand=candidate)
                        if auto_sca is not None and auto_sca.get('status') == 'proved':
                            equivalence = dict(
                                auto_sca,
                                method=auto_sca.get('method', 'auto-polynomial-sca'),
                                artifact_sha256=artifact_sha,
                            )
                if equivalence is None:
                    rem_tail = deadline_monotonic - time.monotonic()
                    work_dl = time.monotonic() + max(0.2, min(abc_timeout, rem_tail) - (2.0 if rem_tail > 6.0 else 0.0))
                    cec_left = max(0.2, work_dl - time.monotonic())
                    equivalence = _run_cec_portfolio(
                        reference, candidate, verilog, ref_aig, cand_aig,
                        cec_left, work_dl, session.legal, store,
                    )
                    equivalence['artifact_sha256'] = artifact_sha
                    if equivalence['status'] == 'refuted' and equivalence.get('counterexample'):
                        store.add_cex(source_sha, equivalence['counterexample'], session.legal)

    status = equivalence['status']
    if (equivalence['artifact_sha256'] != artifact_sha
            or hashlib.sha256(path.read_bytes()).hexdigest() != source_sha
            or (status == 'proved' and time.monotonic() >= deadline_monotonic)):
        status = 'unknown'
    if reference is not None and candidate is not None and status in ('refuted', 'unknown'):
        fault_loc, timeout_tel = _collect_optional_diagnostics(
            equivalence, reference, candidate, verilog,
            cex_records=diag_cex_records,
            legal=session.legal,
            source_sha=source_sha,
            deadline_monotonic=deadline_monotonic,
        )
    proof = {'status':status,'artifact_sha256':artifact_sha,'method':'transitive-source-rtl-equivalence',
             'outputs':equivalence['outputs'],'rewrite_equivalence':equivalence,
             'baseline':{k:baseline[k] for k in ('evidence_id','revision','artifact_sha256')}}
    payload = {
        'status':status,'artifact_status':status,'artifact_proof':proof,'candidate_verilog':verilog,
        'scope':'combinational-all-original-outputs','original_source_sha256':source_sha,
        'legal_domain':dict(session.legal),'outputs_total':len(out_words),
        'proved_outputs':sum(o['status']=='proved' for o in proof['outputs']),
    }
    if fault_loc is not None:
        payload['fault_localization'] = fault_loc
    if timeout_tel is not None:
        payload['timeout_telemetry'] = timeout_tel
    if refactor_meta is not None:
        payload['refactor_control'] = refactor_meta
    return audit_result(session, payload)


def pack_weighted_sum(session, baseline, module=None, signal=None, *, lanes=None, group_sizes=None,
                      order_trials=1, deadline_monotonic):
    """Admit a local universal digit identity by transitivity with a host proof."""
    try:
        from netx.providers.rtl_cost import source_cost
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
