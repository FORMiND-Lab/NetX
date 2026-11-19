"""Bounded original-source ECO tactics shared by the benchmark and the application."""
from hashlib import sha256
import math
import time


MATERIAL_OPTIONS = {
    'source_cap':512,'target_cap':512,'source_slots':2,'gate_slots':0,
    'max_cost':2,'max_repairs':4,'max_iterations':300,'conflicts':200000,
}
EXTENDED_MATERIAL_OPTIONS = {
    'source_cap':512,'target_cap':512,'max_cost':4,'max_iterations':350,'conflicts':100000,
}
UNARY_BOUNDARY_OPTIONS = {
    'source_cap':128,'target_cap':128,'source_slots':4,'gate_slots':3,'max_cost':7,
    'max_repairs':3,'max_iterations':512,'conflicts':120000,'unary_boundaries':True,
}
PI_SHARING_OPTIONS = {
    'source_cap':128,'target_cap':512,'max_cost':2,'max_iterations':256,'conflicts':200000,
}
PI_FUNCTION_OPTIONS = {
    'pi_cap':64,'pair_cap':512,'source_cap':256,'selector_cap':16,
    'patterns':256,'max_leaves':3,'max_refinements':4,
}
WORD_REWIRE_OPTIONS = {
    'max_profiles':512,'support_cap':256,'beam':12,'max_candidates':8,
    'patterns':1024,'max_refinements':4,'conflicts':100000,
}
ECO_PROPOSALS = {
    'shared-pi': ('propose_pi_sharing', PI_SHARING_OPTIONS, 45., 'pi_sharing_stage'),
    'paired-pi': ('propose_pi_functions', PI_FUNCTION_OPTIONS, 75., 'paired_pi_stage'),
    'word-rewire': ('propose_word_rewire', WORD_REWIRE_OPTIONS, 60., 'word_rewire_stage'),
    'control-phase': ('propose_control_phase', {}, 45., 'control_phase_stage'),
    'shared-material': ('propose_shared_material', MATERIAL_OPTIONS, 100., 'material_stage'),
    'shared-imports': ('propose_shared_material',
                       {**EXTENDED_MATERIAL_OPTIONS,'source_slots':4,'gate_slots':0,'max_repairs':8},
                       100., 'shared_imports_stage'),
    'binary-material': ('propose_shared_material',
                        {**EXTENDED_MATERIAL_OPTIONS,'source_slots':2,'gate_slots':1,'max_repairs':2},
                        100., 'binary_material_stage'),
    'unary-boundaries': ('propose_shared_material',UNARY_BOUNDARY_OPTIONS,30.,'unary_boundary_stage'),
}


# Start with word/data proposals and reserve the unstructured search for a
# case whose bounded proposals have produced no verified patch.
_GUIDED = ('paired-pi', 'word-rewire', 'control-phase', 'shared-pi', 'frontier',
           'shared-material', 'shared-imports', 'binary-material', 'unary-boundaries', 'bitwise')
_MATERIAL_REFINEMENT = {'shared-imports', 'binary-material', 'unary-boundaries'}
_RETURN_RESERVE = .30


def guided(run, source_hashes, *, budget_s, deadline_monotonic):
    """Try bounded tactics and retain the cheapest fully verified artifact."""
    if not math.isfinite(budget_s) or not .001 <= budget_s <= 1800.:
        raise ValueError('guided budget_s must be between .001 and 1800 seconds')
    started = time.monotonic()
    deadline = min(started + budget_s, deadline_monotonic) - _RETURN_RESERVE
    attempts = []
    best = None
    best_cost = float('inf')
    first_verified = None

    def observe(tactic, operation, arguments, limit, candidate=None):
        began = time.monotonic()
        answer = run(operation, arguments, limit, candidate)
        response = answer.get('result', {})
        stage = {'tactic': tactic, 'operation': operation, 'seconds': time.monotonic() - began,
                 'budget_seconds': limit, 'status': response.get('status',
                    'unknown' if answer.get('timeout') else 'error' if answer.get('error') else 'observed'),
                 'reason': answer.get('reason') or response.get('reason')}
        cost = response.get('patch_cost_audit', {}).get('cost')
        if type(cost) is int:
            stage['cost'] = cost
        if candidate is not None:
            stage['candidate_sha256'] = sha256(candidate.encode()).hexdigest()
        attempts.append(stage)
        return response

    def accept(tactic, result):
        nonlocal best, best_cost, first_verified
        patch = result.get('patch_v')
        cost = result.get('patch_cost_audit', {}).get('cost')
        proof = result.get('artifact_application', {})
        raw = proof.get('raw_source', {})
        if (result.get('cec') != 'equiv' or type(cost) is not int or not isinstance(patch, str)
                or proof.get('status') != 'proved' or raw.get('status') != 'proved'
                or raw.get('source_sha256') != source_hashes or time.monotonic() >= deadline):
            return False
        checksum = sha256(patch.encode()).hexdigest()
        if proof.get('artifact_sha256') != checksum or raw.get('artifact_sha256') != checksum:
            return False
        if first_verified is None:
            first_verified = time.monotonic() - started
        if cost < best_cost:
            best = dict(result, selected_tactic=tactic)
            best_cost = cost
        attempts[-1].update(status='proved', cost=cost, artifact_sha256=checksum)
        return True

    for i, tactic in enumerate(_GUIDED):
        now = time.monotonic()
        available = deadline - now
        if available < .3 or best_cost <= 1:
            break
        if tactic in ('frontier', 'bitwise'):
            if tactic == 'bitwise' and best is not None:
                continue
            limit = min(available / (len(_GUIDED) - i), 120.)
            if limit < .3:
                continue
            response = observe(tactic, 'solve', {'strategy': tactic, 'budget_s': limit / 3}, limit)
            accept(tactic, response)
            continue
        operation, options, maximum, _ = ECO_PROPOSALS[tactic]
        if tactic in _MATERIAL_REFINEMENT and best_cost <= options['max_cost']:
            continue
        # Each discovery call has a separate owned wall-clock slice. Leave
        # the remainder of the slot for graph and independent source proof.
        slot = min(available / (len(_GUIDED) - i), maximum)
        if slot < 1.:
            continue
        stage_deadline = now + slot
        proposal = observe(tactic, operation, dict(options, budget_s=slot * .52), slot * .66)
        if proposal.get('status') != 'candidate':
            continue
        for candidate in sorted(proposal.get('candidates', []), key=lambda c: c.get('cost', float('inf')))[:3]:
            text = candidate.get('patch_v')
            if not isinstance(text, str):
                continue
            remaining = min(stage_deadline, deadline) - time.monotonic()
            if remaining < .3:
                break
            response = observe(tactic, 'combine', {'abc_timeout': min(15., remaining * .5)}, remaining, text)
            if accept(tactic, response):
                break

    result = best or {'status': 'unknown', 'reason': 'bounded ECO tactics produced no fully verified patch'}
    return dict(result, strategy='guided', first_verified_seconds=first_verified, tactic_attempts=attempts)
