"""Numeric limits shared by ECO proposal kernels and their public schemas."""

_NPN_CUTS = {
    'cut_cap': (2, 32),
    'beam': (1, 16),
    'depth': (1, 32),
    'max_pairs': (1, 20_000),
    'donor_cap': (0, 32),
}
_JOINT_SEARCH = {
    'max_targets': (1, 256),
    'max_cost': (1, 128),
    'max_iterations': (1, 512),
}
_CONFLICTS = (1, 1_000_000)
_SEED_CHECKS = (0, 32)
_MIN_BUDGET = (0.01, 1800)

PROPOSAL_LIMITS = {
    'propose_npn': {
        **_NPN_CUTS,
        'max_candidates': (1, 16),
        'budget_s': (0.001, 1800),
    },
    'propose_npn_joint': {
        **_NPN_CUTS,
        **_JOINT_SEARCH,
        'budget_s': _MIN_BUDGET,
    },
    'propose_cut_joint': {
        **_NPN_CUTS,
        **_JOINT_SEARCH,
        'max_candidates': (1, 8),
        'conflicts': _CONFLICTS,
        'budget_s': _MIN_BUDGET,
    },
    'propose_care_joint': {
        **_JOINT_SEARCH,
        'target_cap': (1, 1024),
        'support_cap': (1, 1024),
        'patterns': (128, 1024),
        'max_candidates': (1, 8),
        'conflicts': _CONFLICTS,
        'seed_checks': _SEED_CHECKS,
        'budget_s': _MIN_BUDGET,
    },
    'propose_pi_functions': {
        'pi_cap': (2, 128),
        'pair_cap': (1, 4096),
        'source_cap': (8, 512),
        'selector_cap': (1, 32),
        'function_cap': (8, 512),
        'completion_cap': (1, 256),
        'max_candidates': (1, 16),
        'patterns': (128, 4096),
        'max_refinements': (0, 16),
        'conflicts': _CONFLICTS,
        'max_leaves': (1, 3),
        'budget_s': _MIN_BUDGET,
    },
    'propose_pi_sharing': {
        'target_cap': (1, 512),
        'source_cap': (1, 256),
        'max_cost': (1, 2),
        'max_iterations': (1, 512),
        'conflicts': _CONFLICTS,
        'seed_checks': _SEED_CHECKS,
        'budget_s': _MIN_BUDGET,
    },
    'propose_shared_material': {
        'target_cap': (1, 512),
        'max_repairs': (1, 512),
        'source_cap': (1, 512),
        'source_slots': (1, 4),
        'gate_slots': (0, 3),
        'max_cost': (1, 8),
        'max_iterations': (1, 512),
        'conflicts': _CONFLICTS,
        'seed_checks': _SEED_CHECKS,
        'budget_s': _MIN_BUDGET,
    },
    'propose_word_rewire': {
        'max_profiles': (1, 512),
        'support_cap': (8, 256),
        'beam': (1, 16),
        'max_candidates': (1, 16),
        'patterns': (128, 4096),
        'max_refinements': (0, 4),
        'conflicts': _CONFLICTS,
        'budget_s': _MIN_BUDGET,
    },
    'propose_control_phase': {
        'max_targets': (1, 32),
        'max_iterations': (1, 512),
        'max_candidates': (1, 16),
        'conflicts': _CONFLICTS,
        'budget_s': _MIN_BUDGET,
    },
}


def validate_limits(operation, arguments):
    for name, (minimum, maximum) in PROPOSAL_LIMITS[operation].items():
        key = 'patterns_count' if name == 'patterns' else name
        value = arguments[key]
        types = (int, float) if name == 'budget_s' else (int,)
        if type(value) not in types or not minimum <= value <= maximum:
            raise ValueError(f'{name} must be in [{minimum}, {maximum}]')
