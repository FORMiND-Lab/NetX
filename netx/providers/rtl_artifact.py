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
    *,
    deadline_monotonic=None,
    authorized_component_proofs=None,
):
    """Check exactly this independent candidate at every original output.

    Untrusted optional witnesses are not required specifications. Decomposition
    is replayed first when supplied. The verification-only arithmetic fallback
    never extracts/emits an answer or imports saved words/solved labels. A host
    worker enforces the hard deadline across all backend and frontend stages.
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
        "PI proposals or untrusted cut/component definitions; independent complete "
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

    try:
        remaining(abc_timeout)
        # An explicit decomposition keeps its source/component/wiring replay.
        # Without it, try direct polynomial verification before expensive miters.
        if decomposition is None:
            result = arithmetic_check()
            if result is not None:
                return result
        normalization = []
        with tempfile.TemporaryDirectory(prefix="netx-rtl-original-") as directory:
            if original_path.suffix == ".v":
                text, normalization = _primitive_keywords(raw.decode())
                original = lower_text(
                    text,
                    Path(directory) / "original.aig",
                    remaining(abc_timeout),
                    session.base.name,
                    max_source_bytes=128 * 1024 * 1024,
                )
            else:
                original = session.base
            interface = lambda nl: {
                (w.name, w.width, w.is_input) for w in nl.in_words + nl.out_words
            }
            if interface(original) != interface(session.base):
                return unknown(
                    "independent original frontend interface disagrees with bound target"
                )
            attempt = None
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
                # The explicitly selected actual-body backend returns its
                # complete or partial hierarchy evidence. Further legacy
                # fallbacks would consume the caller's remaining deadline
                # and could discard these independently checked obligations.
                proof = attempt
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
                if attempt is not None:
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
            "abc_timeout limits each legacy backend; arithmetic_timeout defaults to abc_timeout and bounds the complete arithmetic attempt; the owned operation deadline bounds total work",
        ],
    }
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
    abc_timeout = _budget(abc_timeout)
    path, source_sha = _bound_rewrite(session, baseline)
    validate_text(verilog)
    artifact_sha = hashlib.sha256(verilog.encode()).hexdigest()
    left = min(abc_timeout,deadline_monotonic-time.monotonic())
    if left<=0:
        raise TimeoutError('rewrite operation deadline')
    with tempfile.TemporaryDirectory(prefix='netx-rewrite-') as directory:
        reference = lower_text(baseline['verilog'],Path(directory)/'baseline.aig',left)
        left = min(abc_timeout,deadline_monotonic-time.monotonic())
        if left<=0:
            raise TimeoutError('rewrite lowering consumed the deadline')
        equivalence = verify_hybrid_public(reference,verilog,{},legal=session.legal,
                                            timeout=left,strict_source=True,reference_rtl=baseline['verilog'])
    status = equivalence['status']
    if (equivalence['artifact_sha256']!=artifact_sha
            or hashlib.sha256(path.read_bytes()).hexdigest()!=source_sha
            or time.monotonic()>=deadline_monotonic):
        status = 'unknown'
    proof = {'status':status,'artifact_sha256':artifact_sha,'method':'transitive-source-rtl-equivalence',
             'outputs':equivalence['outputs'],'rewrite_equivalence':equivalence,
             'baseline':{k:baseline[k] for k in ('evidence_id','revision','artifact_sha256')}}
    return audit_result(session,{
        'status':status,'artifact_status':status,'artifact_proof':proof,'candidate_verilog':verilog,
        'scope':'combinational-all-original-outputs','original_source_sha256':source_sha,
        'legal_domain':dict(session.legal),'outputs_total':len(reference.out_words),
        'proved_outputs':sum(o['status']=='proved' for o in proof['outputs']),
    })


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
