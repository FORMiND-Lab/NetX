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
    'unit-cost-pi': ('propose_pi_sharing', {**PI_SHARING_OPTIONS, 'max_cost': 1}, 8., 'unit_cost_pi_stage'),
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


# Probe the smallest supported import library before searching broader
# word/data proposals, then retain the usual cost-two search if needed.
_GUIDED = ('unit-cost-pi', 'paired-pi', 'word-rewire', 'control-phase', 'shared-pi', 'frontier',
           'shared-material', 'binary-material', 'unary-boundaries', 'shared-imports', 'bitwise')
_RETURN_RESERVE = .30


def guided(run, source_hashes, *, budget_s, deadline_monotonic, certify_unit=False):
    """Try bounded tactics and retain the cheapest fully verified artifact."""
    if not math.isfinite(budget_s) or not .001 <= budget_s <= 1800.:
        raise ValueError('guided budget_s must be between .001 and 1800 seconds')
    started = time.monotonic()
    deadline = min(started + budget_s, deadline_monotonic) - _RETURN_RESERVE
    attempts = []
    best = None
    best_cost = float('inf')
    first_verified = None
    unit_attempted = False
    optimal = False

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
        nonlocal best, best_cost, first_verified, unit_attempted, optimal
        patch = result.get('patch_v')
        cost = result.get('patch_cost_audit', {}).get('cost')
        proof = result.get('artifact_application', {})
        raw = proof.get('raw_source', {})
        if result.get('cec') != 'equiv':
            return False
        checksum = sha256(patch.encode()).hexdigest() if isinstance(patch, str) else None
        if (type(cost) is not int or checksum is None or proof.get('status') != 'proved'
                or raw.get('status') != 'proved' or raw.get('source_sha256') != source_hashes
                or proof.get('artifact_sha256') != checksum or raw.get('artifact_sha256') != checksum
                or time.monotonic() >= deadline):
            attempts[-1].update(status='unknown', reason='proof bytes, source scope or timing failed admission')
            return False
        if first_verified is None:
            first_verified = time.monotonic() - started
        if cost < best_cost:
            best = dict(result, selected_tactic=tactic)
            best_cost = cost
        attempts[-1].update(status='proved', cost=cost, artifact_sha256=checksum)
        if certify_unit and best_cost == 2 and not unit_attempted:
            left = deadline - time.monotonic()
            if left > 1.:
                unit_attempted = True
                limit = min(8., left * .5)
                bound = observe('unit-cost-bound', '_eco_unit_cost_bound',
                                {'budget_s': limit * .95}, limit)
                if (bound.get('status') == 'excluded' and bound.get('excluded_max_cost') == 1
                        and bound.get('source_sha256') == source_hashes
                        and time.monotonic() < deadline):
                    best['optimality'] = bound
                    optimal = True
        return True

    def propose(tactic, slot, *, retry=False):
        operation, options, _, _ = ECO_PROPOSALS[tactic]
        if operation == 'propose_shared_material' and best is not None:
            if best_cost <= 1:
                return False
            maximum_cost = options['max_cost']
            cost_cap = min(maximum_cost, best_cost - 1)
            if cost_cap < maximum_cost:
                # Keep a unit-cost refinement short once a valid fallback
                # exists. Other tightened searches keep a proportional slice.
                slot *= cost_cap / maximum_cost
                if cost_cap == 1:
                    slot = min(slot, ECO_PROPOSALS['unit-cost-pi'][2])
                options = dict(options, max_cost=cost_cap)
        if slot < 1.:
            return False
        stage_deadline = time.monotonic() + slot
        # Bound discovery separately so verification gets its own wall-clock slice.
        proposal = observe(tactic, operation, dict(options, budget_s=slot * .52), slot * .66)
        discovery = attempts[-1]
        if operation == 'propose_shared_material':
            discovery['search_cost_cap'] = options['max_cost']
        if retry:
            discovery['retry'] = True
        if proposal.get('status') != 'candidate':
            return 'deadline' in (discovery['reason'] or '')
        candidates = sorted(proposal.get('candidates', []),
                            key=lambda c: (c.get('parsed_graph_check', {}).get('status') != 'proved',
                                           c.get('cost', float('inf'))))
        for candidate in candidates[:3]:
            text = candidate.get('patch_v')
            if not isinstance(text, str):
                continue
            remaining = min(stage_deadline, deadline) - time.monotonic()
            if remaining < .3:
                break
            response = observe(tactic, 'combine', {'abc_timeout': min(15., remaining * .5)}, remaining, text)
            if accept(tactic, response):
                break
        return False

    material_timed_out = False
    for i, tactic in enumerate(_GUIDED):
        available = deadline - time.monotonic()
        if available < .3 or best_cost <= 1 or optimal:
            break
        share = available / (len(_GUIDED) - i)
        if tactic in ('frontier', 'bitwise'):
            if tactic == 'bitwise' and best is not None:
                continue
            limit = min(share, 120.)
            if limit < .3:
                continue
            response = observe(tactic, 'solve', {'strategy': tactic, 'budget_s': limit / 3}, limit)
            accept(tactic, response)
            continue
        _, _, maximum, _ = ECO_PROPOSALS[tactic]
        slot = min(share, maximum)
        if slot >= 1.:
            timed_out = propose(tactic, slot)
            if tactic == 'shared-material':
                material_timed_out = timed_out
                material_slot = slot

    # Spend unused time on the incomplete sparse search if a broad copy
    # remains the best answer. A larger repeat uses the same bounded library.
    if not optimal and material_timed_out and (best is None or best['selected_tactic'] in ('frontier', 'bitwise')):
        retry_slot = min(deadline - time.monotonic(), ECO_PROPOSALS['shared-material'][2])
        if retry_slot >= 2 * material_slot:
            propose('shared-material', retry_slot, retry=True)

    result = best or {'status': 'unknown', 'reason': 'bounded ECO tactics produced no fully verified patch'}
    return dict(result, strategy='guided', first_verified_seconds=first_verified, tactic_attempts=attempts)
