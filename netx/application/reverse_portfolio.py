"""Bounded original-source recovery shared by the application and evaluation."""
from __future__ import annotations

import hashlib
import time

from .partitioning import COMPOSITION_RESERVE_SECONDS, partition_jobs, prove_partitioned_artifact

WEIGHTED_FALLBACK_SECONDS = 95.
LARGE_WEIGHTED_FALLBACK_SECONDS = 360.
LARGE_WEIGHTED_SOURCE_BYTES = 8 * 1024 * 1024
HUGE_BOUNDED_PROBE_SOURCE_BYTES = 4 * 1024 * 1024
HUGE_BOUNDED_PROBE_SECONDS = 25.
WEIGHTED_REFINEMENT_MIN_COST = 32
SPECIALIZED_WEIGHTED_REFINEMENT_SECONDS = 20.
SHIFTED_PROOF_SECONDS = 300.
EARLY_HIERARCHY_HEADROOM_SECONDS = 1800.
IDIOM_SECONDS = 120.


def shifted_hierarchy_trial(app, sid, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= COMPOSITION_RESERVE_SECONDS:
        return None, None
    proposal = app.call(dict(session_id=sid, operation='propose_shifted_hierarchy',
                             arguments={}, timeout=min(12., remaining/4)))
    if proposal.get('result',{}).get('omitted'):
        proposal = app.ledger.evidence(proposal['evidence_id'])
    stage = {'strategy':'shifted-hierarchy','status':proposal['status'],
             'proposal_evidence_id':proposal['evidence_id']}
    if proposal['status'] != 'candidate':
        return None, stage
    try:
        result = proposal['result']
        artifact = result['candidate_verilog']
        artifact_sha = hashlib.sha256(artifact.encode()).hexdigest()
        decomposition = result['decomposition']
        jobs = partition_jobs(result['partition_plan'], artifact_sha, decomposition)
        verified, attempts, reason = prove_partitioned_artifact(
            app, sid, {'verilog':artifact,'decomposition':decomposition}, jobs, deadline)
    except (KeyError, TypeError, ValueError) as exc:
        return None, dict(stage,status='unknown',reason=str(exc))
    stage.update(status=verified['status'] if verified else 'unknown', reason=reason, attempts=attempts,
                 artifact_sha256=artifact_sha, partition_count=len(jobs))
    if verified and verified.get('result',{}).get('omitted'):
        verified = app.ledger.evidence(verified['evidence_id'])
    if verified and verified['status'] == 'proved':
        proof = verified['result'].get('artifact_proof',{})
        if (proof.get('status') == 'proved' and proof.get('artifact_sha256') == artifact_sha
                and artifact == verified['result'].get('candidate_verilog')):
            return verified, dict(stage,evidence_id=verified['evidence_id'],partition_plan=result['partition_plan'])
        stage.update(status='unknown',reason='verified artifact identity did not match proposal')
    return None, stage


def run_portfolio(app, sid, *, deadline, remaining, proof_timeout, source_size):
    """Choose one complete result using the fixed arithmetic/hierarchy/idiom policy."""
    weighted_cap = (LARGE_WEIGHTED_FALLBACK_SECONDS
                    if source_size is not None and source_size >= LARGE_WEIGHTED_SOURCE_BYTES
                    else WEIGHTED_FALLBACK_SECONDS)
    bounded = remaining <= 120.0
    huge_bounded_probe = (
        bounded
        and source_size is not None
        and source_size >= HUGE_BOUNDED_PROBE_SOURCE_BYTES
    )
    if huge_bounded_probe:
        # On interactive bounded probes over huge (>~50k gate / >=4 MiB) gate-level netlists,
        # keep a fast bounded initial recovery probe and avoid redundant full-file Python
        # re-parses in `weighted` / `idioms` fallback stages when initial recovery is unknown.
        reserved = 0.0
        idiom_reserved = 0.0
        initial_budget = min(max(0.5, remaining), HUGE_BOUNDED_PROBE_SECONDS)
    else:
        frac = 5.0 if bounded else 4.0
        reserved = min(weighted_cap, remaining / frac)
        idiom_reserved = (min(IDIOM_SECONDS, remaining / frac) if remaining >= 12.0 else 0.0) if bounded else 0.0
        initial_budget = max(0.5, remaining - reserved - idiom_reserved)
    div = 2.5 if bounded else 4.0
    effective = min(proof_timeout, initial_budget / div)
    shifted = min(
        max(proof_timeout, SHIFTED_PROOF_SECONDS),
        (initial_budget * 0.55) if bounded else (initial_budget / div),
    )
    budget = {
        'requested_backend_seconds': proof_timeout,
        'effective_backend_seconds': effective,
        'operation_deadline_seconds': initial_budget,
        'shifted_backend_seconds': shifted,
        'weighted_operation_reservation_seconds': reserved,
        'idiom_operation_reservation_seconds': idiom_reserved,
    }
    args = {'flow':'netx', 'abc_timeout':effective, 'egraph':False, 'shifted_proof_timeout':shifted}
    result = app.call(dict(session_id=sid, operation='recover', arguments=args, timeout=initial_budget))
    if result.get('result', {}).get('omitted'):
        result = app.ledger.evidence(result['evidence_id'])
    selected = 'netx'
    trials = [{
        'strategy': selected,
        'status': result['status'],
        'evidence_id': result['evidence_id'],
        'operation_budget_seconds': initial_budget,
        **({'seconds': result['seconds']} if result.get('seconds') is not None else {}),
        **({'reason': result.get('reason') or result.get('result', {}).get('reason')}
           if (result.get('reason') or result.get('result', {}).get('reason')) else {}),
    }]
    hierarchy = None
    hierarchy_deadline = deadline - reserved - idiom_reserved
    if (result['status'] != 'proved'
            and source_size is not None and source_size < LARGE_WEIGHTED_SOURCE_BYTES
            and hierarchy_deadline - time.monotonic()
            >= COMPOSITION_RESERVE_SECONDS + EARLY_HIERARCHY_HEADROOM_SECONDS):
        # A recovered hierarchy has a finite, source-bound proof schedule.
        # Preserve the full weighted fallback window if that schedule fails.
        verified, hierarchy = shifted_hierarchy_trial(app, sid, hierarchy_deadline)
        if hierarchy is not None:
            trials.append(hierarchy)
        if verified is not None:
            return verified, {'proof_budget':budget, 'strategy_trials':trials,
                              'selected_strategy':'shifted-hierarchy'}
    rem_before_weighted = max(0.0, deadline - time.monotonic())
    # Keep weighted bounded by `reserved` and protect `idiom_reserved` so idioms always gets its turn.
    weighted_avail = max(0.0, rem_before_weighted - (idiom_reserved if result['status'] != 'proved' else 0.5))
    left = min(reserved, weighted_avail)
    incumbent = result['result']
    method = incumbent.get('recovery_method')
    modular = method == 'modular-quadratic'
    old_cost = incumbent.get('rtl_cost_audit', {}).get('candidate_cost')
    refine = type(old_cost) is int and old_cost >= WEIGHTED_REFINEMENT_MIN_COST
    if (result['status'] != 'proved' or modular or refine) and left >= .5:
        if result['status'] == incumbent.get('artifact_status') == 'proved' and method in (
                'weighted-accumulator', 'priority-affine'):
            # These providers already recover arithmetic at the word boundaries.
            # Keep a refinement attempt after their complete artifact proof.
            left = min(left, SPECIALIZED_WEIGHTED_REFINEMENT_SECONDS)
        weighted_budget = min(weighted_cap-5., .95*left)
        candidate = app.call(dict(session_id=sid, operation='recover_arithmetic',
            arguments={'polynomial_backend':'weighted', 'budget_s':weighted_budget}, timeout=left))
        if candidate.get('result', {}).get('omitted'):
            candidate = app.ledger.evidence(candidate['evidence_id'])
        payload = candidate['result']
        trials.append({'strategy':'weighted', 'status':candidate['status'],
                       'evidence_id':candidate['evidence_id'], 'operation_budget_seconds':left,
                       'arithmetic_budget_seconds':weighted_budget,
                       **({'seconds': candidate['seconds']} if candidate.get('seconds') is not None else {}),
                       'reason':candidate.get('reason') or payload.get('reason')})
        if candidate['status'] == payload.get('artifact_status') == 'proved' and payload.get('candidate_verilog'):
            new_cost = payload.get('rtl_cost_audit', {}).get('candidate_cost')
            cheaper = type(old_cost) is int and type(new_cost) is int and new_cost < old_cost
            if result['status'] != 'proved' or cheaper:
                selected, result = 'weighted', candidate
    if result['status'] != 'proved' and not huge_bounded_probe and source_size is not None and hierarchy is None:
        hier_dl = deadline - idiom_reserved
        if hier_dl - time.monotonic() > COMPOSITION_RESERVE_SECONDS:
            verified, hierarchy = shifted_hierarchy_trial(app, sid, hier_dl)
            if hierarchy is not None:
                trials.append(hierarchy)
            if verified is not None:
                selected, result = 'shifted-hierarchy', verified
    left = min(IDIOM_SECONDS, deadline - time.monotonic())
    if result['status'] != 'proved' and not huge_bounded_probe and left >= 1.:
        # Last stage: general control/datapath idioms with the same complete
        # artifact proof. Earlier strategies and their budgets are unchanged.
        idioms = app.call(dict(session_id=sid, operation='recover_idioms',
                               arguments={'abc_timeout': max(.001, min(effective, left / 2)), 'budget_s': left},
                               timeout=left))
        if idioms.get('result', {}).get('omitted'):
            idioms = app.ledger.evidence(idioms['evidence_id'])
        payload = idioms['result']
        trials.append({'strategy': 'idioms', 'status': idioms['status'], 'evidence_id': idioms['evidence_id'],
                       'operation_budget_seconds': left,
                       **({'seconds': idioms['seconds']} if idioms.get('seconds') is not None else {}),
                       **({'reason': idioms.get('reason') or payload.get('reason')}
                          if (idioms.get('reason') or payload.get('reason')) else {}),
                       'abstraction': payload.get('abstraction'),
                       'residual_outputs': len(payload.get('residual_outputs') or [])})
        if idioms['status'] == payload.get('artifact_status') == 'proved':
            selected, result = 'idioms', idioms
    return result, {'proof_budget':budget, 'strategy_trials':trials, 'selected_strategy':selected}


def result_for_session(app, sid, target, source_sha, *, deadline, proof_timeout, source_size):
    """Publish one artifact proof with receipt digests from the private investigation."""
    remaining = deadline-time.monotonic()
    if remaining < .01:
        return {'status':'unknown', 'reason':'portfolio deadline before recovery'}
    receipt, trace = run_portfolio(app, sid, deadline=deadline, remaining=remaining,
                                   proof_timeout=proof_timeout, source_size=source_size)
    # Only the parent record is addressable after this investigation is disposed.
    # Retain each receipt digest without advertising it as a parent evidence ID.
    def summarize(row):
        return {key.replace('evidence_id','receipt_sha256'):value for key,value in row.items() if key!='attempts'}

    trace['strategy_trials'] = [
        dict(summarize(trial), attempts=[summarize(row) for row in trial['attempts']])
        if 'attempts' in trial else summarize(trial) for trial in trace['strategy_trials']
    ]
    payload = receipt['result']
    if receipt['status'] != 'proved':
        parts = []
        for tr in trace.get('strategy_trials', ()):
            sname = tr.get('strategy', '?')
            sreason = tr.get('reason')
            sbudget = tr.get('operation_budget_seconds')
            if isinstance(sreason, str) and 'wall-clock deadline exceeded' in sreason and isinstance(sbudget, (int, float)):
                parts.append(f'{sname}: stage budget {sbudget:.1f}s exceeded')
            elif sreason:
                parts.append(f'{sname}: {sreason}')
            else:
                parts.append(f'{sname}: {tr.get("status", "unknown")}')
        summary_reason = (
            f'portfolio did not prove a complete artifact ({"; ".join(parts)})'
            if parts else (receipt.get('reason') or payload.get('reason') or 'portfolio did not prove a complete artifact')
        )
        return dict(payload, status=receipt['status'], portfolio=trace, reason=summary_reason)
    artifact = payload.get('candidate_verilog')
    proof = payload.get('artifact_proof', {})
    checksum = hashlib.sha256(artifact.encode()).hexdigest() if isinstance(artifact, str) and artifact else None
    if (checksum is None or payload.get('artifact_status') != 'proved' or proof.get('status') != 'proved'
            or proof.get('artifact_sha256') != checksum
            or payload.get('original_source_sha256', source_sha) != source_sha
            or proof.get('original_source_sha256', source_sha) != source_sha
            or receipt.get('session_id') != sid or receipt.get('target_digest') != target['target_digest']
            or receipt.get('scope', {}).get('task') != 'reverse'):
        return {'status':'unknown', 'portfolio':trace, 'reason':'selected artifact proof did not match the source or RTL'}
    proof_view = ('cell-library step view' if 'cells.v' in target['files']
                  else 'original input/output interface')
    result = dict(payload, status='proved', original_source_sha256=source_sha,
                  proof_input_view=proof_view, portfolio=trace)
    if receipt['operation'] == 'check_artifact' and 'verification_hints' not in result:
        result['verification_hints'] = {
            'artifact_sha256':checksum, 'outputs':receipt['arguments'].get('witnesses', {}),
            'decomposition':receipt['arguments']['decomposition'],
        }
    return result
