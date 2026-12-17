from __future__ import annotations
from jsonschema import Draft202012Validator
from netx.api.ops import op_schemas
from netx.api.session import MAX_PROOF_TIMEOUT
from netx.contracts.decomposition import MAX_COMPONENT_CONTEXTS, SCHEMA as DECOMPOSITION_SCHEMA
from netx.contracts.strategy import MAX_RTL_SOURCE_BYTES, STRATEGY_SCHEMA


def _sequential_operations():
    seq_strategy_schema = {
        'type': 'object',
        'properties': {
            'state_map': {'type': 'object'},
            'state_map_path': {'type': 'string', 'minLength': 1, 'maxLength': 4096},
        },
        'additionalProperties': False,
    }
    return {
        'overview': {
            'description': 'Inspect sequential target ports, clock/reset contract, gate/FF counts, and recommended timeouts.',
            'schema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
        },
        'audit_cost': {
            'description': (
                'Fast read-only Sequential RTL Cost audit (Route B: SeqRTLCost = C_ops + C_state vs OrigCost = N_comb + N_ffs). '
                'Returns exact candidate_cost, c_ops, c_state, bit_glue_pct, max_allowed_cost (<=30%), reduction_pct, '
                'passes_reduction_threshold, top_cost_lines, and quality_warning when above 30%.'
            ),
            'schema': {
                'type': 'object',
                'properties': {
                    'verilog': {'type': 'string', 'minLength': 1, 'maxLength': MAX_RTL_SOURCE_BYTES},
                },
                'required': ['verilog'],
                'additionalProperties': False,
            },
        },
        'recover_portfolio': {
            'description': (
                'Run 0-token sequential structural analysis (register grouping, cone folding, dossier.md, arch_map.json) '
                'and word-level pre-lifting (prelift.v + prelift_state_map.json), certifying prelift.v as an anchored baseline when feasible.'
            ),
            'schema': {
                'type': 'object',
                'properties': {
                    'abc_timeout': {'type': 'number', 'minimum': 0.001, 'maximum': MAX_PROOF_TIMEOUT},
                    'certify_baseline': {'type': 'boolean', 'default': True},
                },
                'additionalProperties': False,
            },
        },
        'seq_recover': {
            'description': 'Alias for sequential structural analysis + word-level pre-lifting + optional baseline certification.',
            'schema': {
                'type': 'object',
                'properties': {
                    'certify_baseline': {'type': 'boolean', 'default': True},
                },
                'additionalProperties': False,
            },
        },
        'check_artifact': {
            'description': (
                'Verify candidate sequential RTL against the original netlist after 1 reset cycle via NetX LCF sequential kernel '
                '(5,000-cycle co-sim + 1-step bijection ABC CEC + Dual-Rail X-Barrier NI + Arisca mul-cut + word-level Bitwuzla + rIC3 + ABC dprove/pdr) '
                'and Route B SeqRTLCost audit. Set sim_only=True for fast syntax/port/1200-cycle co-sim screening (never proved). '
                'Optional strategy accepts {state_map: {...}} or {state_map_path: "..."}.'
            ),
            'schema': {
                'type': 'object',
                'properties': {
                    'verilog': {'type': 'string', 'minLength': 1, 'maxLength': MAX_RTL_SOURCE_BYTES},
                    'sim_only': {'type': 'boolean', 'default': False},
                    'strategy': seq_strategy_schema,
                    'abc_timeout': {'type': 'number', 'minimum': 0.001, 'maximum': MAX_PROOF_TIMEOUT},
                    'arithmetic_timeout': {'type': 'number', 'minimum': 0, 'maximum': MAX_PROOF_TIMEOUT},
                },
                'required': ['verilog'],
                'additionalProperties': False,
            },
        },
        'check_rewrite': {
            'description': (
                'Verify revised sequential RTL against an already-proved same-session baseline via LCF SEQ_TRANS '
                '(with sound Reset-NI propagation from parent certificate) or deterministic control-flow refactoring (refactor_control=True).'
            ),
            'schema': {
                'type': 'object',
                'properties': {
                    'evidence_id': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
                    'artifact_sha256': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
                    'verilog': {'type': 'string', 'minLength': 1, 'maxLength': MAX_RTL_SOURCE_BYTES},
                    'refactor_control': {'type': 'boolean', 'default': False},
                    'strategy': seq_strategy_schema,
                    'abc_timeout': {'type': 'number', 'minimum': 0.001, 'maximum': MAX_PROOF_TIMEOUT},
                },
                'required': ['evidence_id', 'artifact_sha256'],
                'additionalProperties': False,
            },
        },
        'seq_cone': {
            'description': 'List extracted sequential cones (omit cone_id) or inspect one cone port interface and folded equations.',
            'schema': {
                'type': 'object',
                'properties': {
                    'cone_id': {'type': 'string', 'minLength': 1, 'maxLength': 256},
                },
                'additionalProperties': False,
            },
        },
        'seq_check_cone': {
            'description': 'Fast (~0.1s) local combinational ABC CEC + Yosys SAT counterexample check against one extracted sequential cone (local probe only; not a whole-design proof).',
            'schema': {
                'type': 'object',
                'properties': {
                    'cone_id': {'type': 'string', 'minLength': 1, 'maxLength': 256},
                    'verilog': {'type': 'string', 'minLength': 1, 'maxLength': MAX_RTL_SOURCE_BYTES},
                },
                'required': ['cone_id', 'verilog'],
                'additionalProperties': False,
            },
        },
        'seq_table': {
            'description': 'Exhaustively extract truth table / hex LUT for a small sequential cone (<=14 input bits).',
            'schema': {
                'type': 'object',
                'properties': {
                    'cone_id': {'type': 'string', 'minLength': 1, 'maxLength': 256},
                    'max_inputs': {'type': 'integer', 'minimum': 1, 'maximum': 14, 'default': 8},
                },
                'required': ['cone_id'],
                'additionalProperties': False,
            },
        },
        'seq_sim_diff': {
            'description': 'Cycle-accurate Icarus Verilog co-simulation returning stimulus and gold-vs-cand trace history up to the first mismatch.',
            'schema': {
                'type': 'object',
                'properties': {
                    'verilog': {'type': 'string', 'minLength': 1, 'maxLength': MAX_RTL_SOURCE_BYTES},
                    'cycles': {'type': 'integer', 'minimum': 1, 'maximum': 20000, 'default': 400},
                    'seed': {'type': 'integer', 'default': 1},
                    'history': {'type': 'integer', 'minimum': 0, 'maximum': 200, 'default': 16},
                },
                'required': ['verilog'],
                'additionalProperties': False,
            },
        },
        'seq_step_diff': {
            'description': 'Run 1-step bijection next-state and PO divergence diagnostic pinpointing exact mismatched registers.',
            'schema': {
                'type': 'object',
                'properties': {
                    'verilog': {'type': 'string', 'minLength': 1, 'maxLength': MAX_RTL_SOURCE_BYTES},
                    'state_map': {'type': 'object'},
                    'state_map_path': {'type': 'string', 'minLength': 1, 'maxLength': 4096},
                },
                'required': ['verilog'],
                'additionalProperties': False,
            },
        },
    }


def operations(task, circuit_kind='combinational'):
    if task != 'reverse':
        raise ValueError(f'unsupported task: {task!r}')
    if circuit_kind == 'sequential':
        return _sequential_operations()
    specs = {s['name']:{'description':s['description'],'schema':dict(s['input_schema'],additionalProperties=False)} for s in op_schemas()}
    # Export and filesystem writes have application-owned alternatives.
    for name in ('state_map','check_candidate'):
        specs.pop(name,None)
    for name in ('inspect_ir','export_ir'):
        specs[name]={'description':'Inspect/lower the mixed bit/word overlay. Step-view semantics are explicit.',
                     'schema':{'type':'object','properties':{},'additionalProperties':False}}
    specs['inspect_ir']['schema']['properties']={'offset':{'type':'integer','minimum':0},'limit':{'type':'integer','minimum':1,'maximum':500}}
    specs['verify_ir']={'description':'CEC of the emitted hybrid design against every original output bit; step-view scope is explicit.',
                        'schema':{'type':'object','properties':{'abc_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT}},'additionalProperties':False}}
    specs['finalize']={'description':'Prove actual emitted RTL at the original interface. Auto uses complete expressions or a proved mixed overlay with residual gates; rtl_cost_audit measures actual source RTL against the original when the scoring extra is available. quality_accepted requires proof and at least 70 percent cost reduction; shared expression/gate estimates are not this metric.',
                       'schema':{'type':'object','properties':{'mode':{'enum':['auto','expressions','mixed']},'abc_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT}},'additionalProperties':False}}
    specs['audit_cost'] = {
        'description': (
            'Fast (<0.5s warm; first cold call parses and caches original source cost via pyslang) read-only '
            'source-RTL operator cost audit — bypasses Session and Yosys/ABC. '
            'Returns exact candidate_cost, original_gate_count, max_allowed_cost (<=30% of original gates), '
            'remaining_cost_to_cut, reduction_pct, passes_reduction_threshold, candidate_cost_by_operator, '
            'top_cost_lines (line-level cost hotspots), and quality_warning when above the 30% cap. '
            'Does not check functional equivalence or synthesis legality.'
        ),
        'schema': {
            'type': 'object',
            'properties': {
                'verilog': {'type': 'string', 'minLength': 1, 'maxLength': MAX_RTL_SOURCE_BYTES},
            },
            'required': ['verilog'],
            'additionalProperties': False,
        },
    }
    specs['check_artifact']={'description':'Check independent closed combinational RTL text at every original public output with built-in fast multi-density simulation, automatic exact complete-domain SIMD evaluation (for <=24 total input bits, with no custom simulator needed), automatic polynomial SCA, incremental per-output caching, fast multi-CEX fault localization on refutation, and bounded white-box timeout telemetry on unknown/timeout. Set sim_only=True for fast synthesis-legality, port-interface, CEX-bank, multi-density simulation, fault-localization, and source-RTL operator cost screening without running heavy formal proof engines (returns status=candidate, never proved, or refuted; note Yosys lowering of huge multi-ten-thousand-line candidates still takes Yosys time). For formal proof (sim_only=False), consult overview.recommended_timeouts for size-derived abc_timeout, arithmetic_timeout, and outer invoke timeout; unknown with under-budgeted timeouts returns budget_warning and does NOT mean the candidate is unprovable. Optional untrusted `strategy` supports three orthogonal, independently certified tactics: (1) `cuts`: ordered list of internal candidate wire cuts `{candidate_signal, original_nets?, inputs?, spec?, invariant?, signed?}` (omitting `original_nets` auto-locates simulation-equivalent original nets; `spec` accepts PI/cut arithmetic expressions or `popcount(word)` proved via &dc2-normalized SCA; optional `invariant` specifies a Boolean Verilog Assume-Guarantee predicate formally proved on the cut and used to guard downstream stages/residual against unreachable free-cut counterexamples; timed-out cuts run Assume-and-Continue and report counterfactual Proof Quality Q_P priority); (2) `split`: batched single-process exhaustive control-word/bit cofactor partition `{controls, max_cases?}`; (3) `bridge`: transitive intermediate RTL `{verilog, strategy?}` proved via unified kernel + word-level Bitwuzla SMT. PI-only `witnesses` and legacy `decomposition` remain supported. Immutable original lowering and proved output/cut certificates are cached across calls. On refutation, `fault_localization` reports single-bit sensitivity hints and selector-guarded UNSAT-core MCS suspect RTL lines. On timeout/unknown, `timeout_telemetry` reports proved output counts, cross-AIG matched cut frontier, bit cliff, XOR density, lookahead splitters, and concrete next-step recommendations.',
                             'schema':{'type':'object','properties':{'verilog':{'type':'string','minLength':1,'maxLength':MAX_RTL_SOURCE_BYTES},
                                       'sim_only':{'type':'boolean','default':False,
                                          'description':'Screen candidate synthesis legality, port interface, CEX bank, multi-density simulation, fault localization, and source-RTL operator cost without formal proof engines. Returns candidate (never proved) or refuted.'},
                                       'witnesses':{'type':'object','maxProperties':256,'additionalProperties':{'type':'string','minLength':1,'maxLength':65536}},
                                       'strategy':STRATEGY_SCHEMA,
                                       'decomposition':DECOMPOSITION_SCHEMA,
                                       'component_proofs':{'type':'array','minItems':1,'maxItems':4096,'uniqueItems':True,
                                                           'items':{'type':'string','pattern':'^[0-9a-f]{64}$'}},
                                       'decomposition_backend':{'enum':['expressions','actual','actual_partition','actual_refined']},
                                       'arithmetic_timeout':{'type':'number','minimum':0,'maximum':MAX_PROOF_TIMEOUT},
                                       'polynomial_backend':{'enum':['sparse','weighted']},
                                       'abc_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT,
                                          'description':'Backend/strategy proof budget; in actual hierarchy modes this is the shared budget.'}},'required':['verilog'],'additionalProperties':False}}
    specs['prove_component_chunk']={'description':'Prove an explicit raw-control interval of one actual component versus the original independent free-cut graph. Identical residual graphs may reuse a proof from an earlier assignment in this interval, while every raw assignment is recorded. Large intervals can return unknown at the time or trace size limit. Fresh source/candidate elaboration and physical bindings; every remaining input is universal. Local fact only: host status observed, no whole-artifact or expression/IR admission. Supply returned immutable evidence IDs through check_artifact.component_proofs with an explicit actual backend; full raw coverage, original bridge and universal component-input/public-output wiring remain mandatory.',
        'schema':{'type':'object','properties':{
            'verilog':{'type':'string','minLength':1,'maxLength':MAX_RTL_SOURCE_BYTES},
            'decomposition':DECOMPOSITION_SCHEMA,
            'word':{'type':'string','minLength':1,'maxLength':4096},
            'controls':{'type':'array','minItems':1,'maxItems':14,'uniqueItems':True,'items':{'type':'string','minLength':1,'maxLength':4096}},
            'start':{'type':'integer','minimum':0,'maximum':MAX_COMPONENT_CONTEXTS-1},
            'count':{'type':'integer','minimum':1,'maximum':MAX_COMPONENT_CONTEXTS},
            'allow_prefix':{'type':'boolean','description':'Allow a shorter exact proved interval starting at start. Read result.count for actual coverage. result.requested_count records the original larger count.'},
            'budget_s':{'type':'number','minimum':0.001,'maximum':1800}},
            'required':['verilog','decomposition','word','controls','start','count'],'additionalProperties':False}}
    specs['check_artifact']['description']+=' component_proofs accepts only same-session host-authenticated local chunk evidence IDs. Actual graphs and scopes are reconstructed, all raw controls must be covered exactly once, and the complete raw-source bridge plus universal wiring are rechecked. A component with no supplied chunks may reuse a complete local proof when both actual graphs match under an exact word bijection. Incomplete supplied coverage remains unknown.'
    specs['propose_shifted_hierarchy']={
        'description':'Read-only search for a word-level shifted multiply-add hierarchy in the original gate-level target. Returns sampled candidate Verilog, a physical decomposition, and an artifact-bound schedule for prove_component_chunk. The schedule can group identical actual component pairs. Complete admission requires check_artifact with the actual_refined backend and all scheduled chunks, and independently checks any proposed sharing.',
        'schema':{'type':'object','properties':{},'additionalProperties':False}}
    specs['check_rewrite'] = {
        'description':'Verify revised RTL against exact same-session evidence from check_artifact, check_rewrite, recover_arithmetic or recover_portfolio. Runs word-level PolynomialRTL, multi-solver BV-SMT (bitwuzla/boolector/z3/cvc5), and word-level frontier sweeping BEFORE AIG bit-blasting, plus full strategy support (`cuts`, `split`, `bridge`, `proof`, `contract`) and isolated LCF Python `proof_script` certification for cross-algorithmic rewrites. Checks every named output in the same input domain and links the original-source proof by transitivity. The result includes the new source RTL cost.',
        'schema':{'type':'object','properties':{
            'evidence_id':{'type':'string','pattern':'^[0-9a-f]{64}$'},
            'artifact_sha256':{'type':'string','pattern':'^[0-9a-f]{64}$','description':'SHA-256 of the already proved baseline RTL.'},
            'verilog':{'type':'string','minLength':1,'maxLength':MAX_RTL_SOURCE_BYTES},
            'refactor_control':{'type':'boolean','description':'When true, deterministically lift flat concatenated muxes and shared-guard `?:`/`&&`/`||` chains in the baseline (or supplied) RTL into structured latch-free `always @* if/else` blocks and formally verify equivalence by transitivity.'},
            'strategy':STRATEGY_SCHEMA,
            'proof_script':{'type':'string','minLength':1,'maxLength':262144,'description':'Untrusted Python tactic script executed in an isolated child process against NetX trusted LCF kernel (`k.bv`, `k.eval`, `k.math`, `k.signals`, `k.ports`).'},
            'abc_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT}},
            'required':['evidence_id','artifact_sha256'],'additionalProperties':False}}
    specs['pack_weighted_sum'] = {
        'description': (
            'Pack constant products of unsigned input words in an initialized module wire. '
            'Uses an authenticated same-session whole-artifact proof. Requires netx[scoring]. '
            'Select a parameter-free module and its accumulator signal. Omit lanes for the largest '
            'eligible consecutive window up to ten terms. Alternatively group_sizes partitions all '
            'eligible positive terms, including products of two-input unsigned sums, across up to three '
            'products. Optional order_trials measures lowered AIG size across bounded layouts. '
            'Omit both module and signal to discover an accumulator and choose a proved lower source cost. '
            'Returns a proved, strictly cheaper artifact.'
        ),
        'schema': {'type': 'object', 'properties': {
            'evidence_id': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
            'artifact_sha256': {'type': 'string', 'pattern': '^[0-9a-f]{64}$'},
            'module': {'type': 'string', 'maxLength': 256, 'pattern': '^[A-Za-z_][A-Za-z0-9_$]*$'},
            'signal': {'type': 'string', 'maxLength': 256, 'pattern': '^[A-Za-z_][A-Za-z0-9_$]*$'},
            'lanes': {'type': 'integer', 'minimum': 4, 'maximum': 10},
            'group_sizes': {'type': 'array', 'minItems': 1, 'maxItems': 3,
                            'items': {'type': 'integer', 'minimum': 4, 'maximum': 16},
                            'description': 'Cover all eligible positive terms, at most 16 total. Exclusive with lanes.'},
            'order_trials': {'type': 'integer', 'minimum': 1, 'maximum': 32, 'default': 1},
        }, 'required': ['evidence_id', 'artifact_sha256'], 'additionalProperties': False},
    }
    specs['recover_idioms']={'description':'General RTL idiom recovery for any combinational netlist: variable shifts/rotations, decoders, priority/leading-zero encoders, popcount and thresholds, reductions, N-way min/max with index, multiplexers, fixed/round-robin grants, and exhaustive lookup tables for outputs with at most 12 support bits. Each output word is matched by simulation over its support input words; unmatched outputs keep their original gate cones, so the emitted module is always complete with the original ports. The status comes only from the independent whole-artifact check (same as check_artifact). abstraction reports complete or partial; idiom_outputs names the idiom per output.',
                              'schema':{'type':'object','properties':{'abc_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT},
                                        'budget_s':{'type':'number','minimum':0.001,'maximum':1800}},'additionalProperties':False}}
    specs['recover_arithmetic']={'description':'Explicit bounded arithmetic recovery or checking of ALL original combinational outputs. Fresh exact cut/SAT identities, Boolean polynomials, independently interpreted actual RTL and raw-source bridge; saved word/solved labels ignored. Optional outputs are REQUIRED specifications (expr and optional signed input names), not ignored witnesses. Optional verilog is the actual closed candidate to check; otherwise emit checked expressions. Read-only: no word/solved-state admission. polynomial_backend selects sparse (default) or exact weighted moment DAGs. With weighted, max_terms bounds final materialized PI polynomials; intermediate stores are bounded by500000 nodes,500000000 total and10000000 per-stage work, plus deadline. Allow a sufficient outer timeout for frontend and all proof stages; unknown does not establish incorrectness.',
        'schema':{'type':'object','properties':{
            'outputs':{'type':'object','minProperties':1,'maxProperties':256,'additionalProperties':{
                'type':'object','properties':{'expr':{'type':'string','minLength':1,'maxLength':65536},
                    'signed':{'type':'array','maxItems':256,'uniqueItems':True,'items':{'type':'string','minLength':1,'maxLength':4096}}},
                'required':['expr'],'additionalProperties':False}},
            'verilog':{'type':'string','minLength':1,'maxLength':MAX_RTL_SOURCE_BYTES},
            'budget_s':{'type':'number','minimum':0.001,'maximum':1800},
            'max_terms':{'type':'integer','minimum':1,'maximum':1000000},
            'polynomial_backend':{'enum':['sparse','weighted']},
            'max_queries':{'type':'integer','minimum':0,'maximum':65536},
            'cut_cap':{'type':'integer','minimum':2,'maximum':64},
            'conflicts':{'type':'integer','minimum':1,'maximum':1000000}},'additionalProperties':False}}
    specs['recover_portfolio']={
        'description':'Run bounded original-source RTL recovery with exact artifact admission. Uses arithmetic '
                      'and, when the remaining budget permits, hierarchy proofs. Returns one artifact and a tactic '
                      'trace with private receipt hashes. Existing word overlays and focus are left untouched. '
                      'abc_timeout defaults to 60 seconds per backend. Supply an outer timeout for the whole workflow.',
        'schema':{'type':'object','properties':{
            'abc_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT}},
            'additionalProperties':False}}
    specs['recover']={'description':'Bounded fixed recovery baseline; unproved candidates stay unproved. Agents can instead compose atomic operations.',
                      'schema':{'type':'object','properties':{
                          'flow':{'enum':['netx','wolfex']},
                          'abc_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT},
                          'shifted_proof_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT,
                              'description':'Optional backend limit for the NetX right-shifted polynomial witness only. Defaults to abc_timeout.'},
                          'egraph':{'type':'boolean'}},'additionalProperties':False}}
    return specs


LEGACY_REVERSE_OPS = frozenset({
    'rewrite',
    'extract',
    'interpolate',
    'fit_linear',
    'fit_comparator',
    'search_predicate',
    'search',
    'probe_shifted_quadratic',
    'probe_affine',
    'propose_shifted_hierarchy',
    'group',
    'alias_candidates',
    'decompile',
    'try_expr',
    'pack_weighted_sum',
    'recover',
})


def describe_operations(specs, operation=None, summary=False, include_legacy=True):
    if operation is not None:
        if operation not in specs:
            raise ValueError(f'operation {operation!r} is unavailable for this target')
        specs = {operation: specs[operation]}
    elif not include_legacy:
        specs = {name: spec for name, spec in specs.items() if name not in LEGACY_REVERSE_OPS}
    if summary:
        return {name: {'description': spec['description'].splitlines()[0].split('. ', 1)[0]} for name, spec in specs.items()}
    return specs


def validate(task, operation, arguments, circuit_kind='combinational'):
    specs = operations(task, circuit_kind=circuit_kind)
    if operation not in specs:
        raise ValueError(f'unknown operation {operation!r}; inspect operations for {task} ({circuit_kind})')
    Draft202012Validator(specs[operation]['schema']).validate(arguments)
