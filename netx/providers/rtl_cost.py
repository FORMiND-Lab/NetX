"""Expose actual source-RTL cost separately from semantic proof/AST heuristics."""
from pathlib import Path
import hashlib
import math


def _quality_warning(audit):
    """Build an explicit warning when a candidate exceeds the 30% cost cap (fails >=70% reduction)."""
    cand_cost = audit.get('candidate_cost')
    max_allowed = audit.get('max_allowed_cost')
    orig_gates = audit.get('original_gate_count')
    if not isinstance(cand_cost, int) or not isinstance(max_allowed, int) or not isinstance(orig_gates, int) or orig_gates <= 0:
        return None
    if audit.get('passes_reduction_threshold'):
        return None
    pct = round(100.0 * (1.0 - cand_cost / orig_gates), 2)
    excess = max(0, cand_cost - max_allowed)
    top_lines = audit.get('top_cost_lines') or []
    line_hint = ''
    if top_lines:
        locs = ', '.join(f"L{h['line']}({h['cost']})" for h in top_lines[:4])
        line_hint = f' Highest-cost lines: {locs}.'
    return (
        f'QUALITY THRESHOLD FAILED: candidate_cost={cand_cost} ({pct}% reduction) exceeds '
        f'max_allowed_cost={max_allowed} (<=30% of {orig_gates} original gates; must cut at least '
        f'{excess} more operators). A proved gate-level or partial rewrite below 70% reduction FAILS '
        f'grading — lift the true high-level word/architectural semantics or iteratively simplify '
        f'from a proved baseline with check_rewrite.{line_hint}'
    )


def _measure_source_cost(original_path, verilog, *, top='top', top_n_hotspots=8):
    from exp.rtl_cost import cost_hotspots, gate_reduction, source_cost
    from netx.verify.cache import load_cached_source_cost, store_cached_source_cost

    audit = {
        'status': 'unavailable',
        'metric': 'independent published-formula source RTL audit, not official checker',
        'candidate_sha256': hashlib.sha256(verilog.encode()).hexdigest(),
        'candidate_cost': None,
        'original_cost': None,
        'reduction': None,
        'original_gate_count': None,
        'max_allowed_cost': None,
        'remaining_cost_to_cut': None,
        'reduction_denominator': 'input-primitive-gate-count',
        'required_reduction': 0.7,
        'passes_reduction_threshold': None,
    }
    candidate = source_cost(verilog, top=top)
    audit.update(
        status='partial',
        parser=candidate['parser'],
        candidate_cost=candidate['cost'],
        candidate_cost_by_operator=candidate['cost_by_operator'],
        top_cost_lines=cost_hotspots(candidate, text=verilog, top_n=top_n_hotspots),
        modules=candidate.get('modules', []),
    )
    path = Path(original_path)
    if path.suffix.lower() not in ('.v', '.sv'):
        raise ValueError('original input is not source RTL')
    original_bytes = path.read_bytes()
    orig_sha = hashlib.sha256(original_bytes).hexdigest()
    audit['original_source_sha256'] = orig_sha
    parser_ver = candidate.get('parser', 'unknown')
    original = load_cached_source_cost(orig_sha, parser_ver)
    if original is None:
        original = source_cost(original_bytes.decode())
        store_cached_source_cost(orig_sha, parser_ver, original)
    audit.update(
        original_cost=original['cost'],
        original_top=original['top'],
        original_cost_by_operator=original['cost_by_operator'],
    )
    red = gate_reduction(candidate['cost'], original)
    orig_gates = red['original_gate_count']
    max_allowed = (3 * orig_gates) // 10
    audit.update(
        status='measured',
        max_allowed_cost=max_allowed,
        remaining_cost_to_cut=max(0, candidate['cost'] - max_allowed),
        reduction_pct=round(red['reduction'] * 100.0, 2),
        **red,
    )
    return audit


def audit_source_cost(original_path, verilog, *, top='top'):
    """Fast standalone Appendix A/B source-RTL cost audit (no Yosys/ABC/Session parse)."""
    from netx.contracts.strategy import validate_rtl_text

    validate_rtl_text(verilog)
    try:
        audit = _measure_source_cost(original_path, verilog, top=top, top_n_hotspots=10)
    except (ImportError, OSError, UnicodeError, ValueError, TypeError, RuntimeError) as exc:
        return {
            'status': 'error',
            'reason': f'{type(exc).__name__}: {exc}'[:1000],
            'candidate_sha256': hashlib.sha256(verilog.encode()).hexdigest(),
            'scope': 'source-cost-only; does not check functional equivalence or synthesis legality',
        }
    out = {
        'status': 'observed',
        'proof_admission': False,
        'scope': 'source-cost-only (official Appendix A/B pyslang formula); does not check functional equivalence or synthesis legality',
        'rtl_cost_audit': audit,
        'candidate_cost': audit.get('candidate_cost'),
        'original_gate_count': audit.get('original_gate_count'),
        'max_allowed_cost': audit.get('max_allowed_cost'),
        'remaining_cost_to_cut': audit.get('remaining_cost_to_cut'),
        'reduction_pct': audit.get('reduction_pct'),
        'passes_reduction_threshold': audit.get('passes_reduction_threshold'),
        'top_cost_lines': audit.get('top_cost_lines', []),
    }
    warn = _quality_warning(audit)
    if warn is not None:
        out['quality_warning'] = warn
    return out


def audit_result_for_path(original_path, result):
    """Annotate a returned artifact against `original_path`; scoring failure never erases proof.

    The optional scorer implements the published ICCAD 2022 formula, not the
    official executable. Its reduction denominator is the original primitive
    gate count. Original source cost remains a separate descriptive metric.
    """
    text = result.get('candidate_verilog')
    if not isinstance(text, str):
        return result
    audit = {
        'status': 'unavailable',
        'metric': 'independent published-formula source RTL audit, not official checker',
        'candidate_sha256': hashlib.sha256(text.encode()).hexdigest(),
        'candidate_cost': None,
        'original_cost': None,
        'reduction': None,
        'original_gate_count': None,
        'max_allowed_cost': None,
        'remaining_cost_to_cut': None,
        'reduction_denominator': 'input-primitive-gate-count',
        'required_reduction': 0.7,
        'passes_reduction_threshold': None,
    }
    result['rtl_cost_audit'] = audit
    proved = result.get('status') == 'proved' and result.get('artifact_status') == 'proved'
    result['quality_accepted'] = None if proved else False
    try:
        measured = _measure_source_cost(original_path, text, top='top', top_n_hotspots=8)
        audit.update(measured)
        result['quality_accepted'] = proved and bool(audit.get('passes_reduction_threshold'))
        should_warn = proved or (result.get('sim_only') is True and result.get('status') == 'candidate')
        if should_warn and audit.get('passes_reduction_threshold') is False:
            warn = _quality_warning(audit)
            if warn is not None:
                result['quality_warning'] = warn
    except (ImportError, OSError, UnicodeError, ValueError, TypeError, RuntimeError) as exc:
        audit['reason'] = f'{type(exc).__name__}: {exc}'[:1000]
    return result


def audit_result(session, result):
    """Annotate a returned artifact; scoring failure never erases its proof."""
    return audit_result_for_path(session.path, result)
