from __future__ import annotations
import inspect
from jsonschema import Draft202012Validator
from netx.api.ops import op_schemas
from netx.api.session import MAX_PROOF_TIMEOUT
from netx.contracts.decomposition import MAX_COMPONENT_CONTEXTS, SCHEMA as DECOMPOSITION_SCHEMA
from netx.contracts.strategy import STRATEGY_SCHEMA
from netx.eco.search_limits import PROPOSAL_LIMITS


def function_schema(fn, skip=1):
    props, required = {}, []
    for name, p in list(inspect.signature(fn).parameters.items())[skip:]:
        types = {'stimuli':'array','g1_bits':'array','support': 'array', 'forbid': 'array', 'cheapest': 'boolean','include_inputs':'boolean','symbolic_seeds':'boolean','fair_roots':'boolean','new_refs':'boolean','path_clauses':'boolean','unary_fallback':'boolean','complements':'boolean','raw_only':'boolean','unary_boundaries':'boolean','cascade':'boolean','source_bits':'array','target_bits':'array','source_slots':'integer','gate_slots':'integer',
                 'patterns':'integer','offset':'integer','limit':'integer','top':'integer','bit':'integer','g1_bit':'integer','max_patterns':'integer',
                 'max_cost':'integer','max_repairs':'integer','support_cap':'integer','max_iterations':'integer','logic_pool':'integer','pool_cap':'integer','max_targets':'integer','budget_s':'number','abc_timeout':'number',
                 'cut_cap':'integer','beam':'integer','depth':'integer','max_candidates':'integer','max_pairs':'integer','donor_cap':'integer','conflicts':'integer','max_profiles':'integer','max_refinements':'integer','target_cap':'integer','seed_checks':'integer','pi_cap':'integer','pair_cap':'integer','source_cap':'integer','selector_cap':'integer','function_cap':'integer','completion_cap':'integer','max_leaves':'integer'}
        field = {'type':types.get(name,'string')}
        if name=='pair_mode':field={'enum':['all','partial']}
        if field.get('type')=='array': field['items']={'type':'integer' if name in ('g1_bits','source_bits','target_bits') else 'string'}
        if name in ('source_bits','target_bits'):field.update(items={'type':'integer','minimum':0},uniqueItems=True,maxItems=512,minItems=0 if name=='source_bits' else 1)
        if name=='stimuli':field.update(items={'type':'object','additionalProperties':{'type':'integer','minimum':0}},minItems=1,maxItems=256)
        if field.get('type')=='number': field.update(minimum=0.001,maximum=1800)
        props[name] = field
        if p.default is inspect.Parameter.empty: required.append(name)
    return {'type':'object','properties':props,'required':required,'additionalProperties':False}


def operations(task):
    if task == 'reverse':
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
                'Appendix A/B source-RTL cost audit — bypasses Session and Yosys/ABC. '
                'Returns exact candidate_cost, original_gate_count, max_allowed_cost (<=30% of original gates), '
                'remaining_cost_to_cut, reduction_pct, passes_reduction_threshold, candidate_cost_by_operator, '
                'top_cost_lines (official line-level hotspots), and quality_warning when above the 30% cap. '
                'Does not check functional equivalence or synthesis legality.'
            ),
            'schema': {
                'type': 'object',
                'properties': {
                    'verilog': {'type': 'string', 'minLength': 1, 'maxLength': 2000000},
                },
                'required': ['verilog'],
                'additionalProperties': False,
            },
        }
        specs['check_artifact']={'description':'Check independent closed combinational RTL text at every original public output with built-in fast multi-density simulation, automatic exact complete-domain SIMD evaluation (for <=24 total input bits, with no custom simulator needed), automatic polynomial SCA, incremental per-output caching, fast multi-CEX fault localization on refutation, and bounded white-box timeout telemetry on unknown/timeout. Set sim_only=True for fast synthesis-legality, port-interface, CEX-bank, multi-density simulation, fault-localization, and Appendix A/B cost screening without running heavy formal proof engines (returns status=candidate, never proved, or refuted; note Yosys lowering of huge multi-ten-thousand-line candidates still takes Yosys time). For formal proof (sim_only=False), consult overview.recommended_timeouts for size-derived abc_timeout, arithmetic_timeout, and outer invoke timeout; unknown with under-budgeted timeouts returns budget_warning and does NOT mean the candidate is unprovable. Optional untrusted `strategy` supports three orthogonal, independently certified tactics: (1) `cuts`: ordered list of internal candidate wire cuts `{candidate_signal, original_nets?, inputs?, spec?, invariant?, signed?}` (omitting `original_nets` auto-locates simulation-equivalent original nets; `spec` accepts PI/cut arithmetic expressions or `popcount(word)` proved via &dc2-normalized SCA; optional `invariant` specifies a Boolean Verilog Assume-Guarantee predicate formally proved on the cut and used to guard downstream stages/residual against unreachable free-cut counterexamples; timed-out cuts run Assume-and-Continue and report counterfactual Proof Quality Q_P priority); (2) `split`: batched single-process exhaustive control-word/bit cofactor partition `{controls, max_cases?}`; (3) `bridge`: transitive intermediate RTL `{verilog, strategy?}` proved via unified kernel + word-level Bitwuzla SMT. PI-only `witnesses` and legacy `decomposition` remain supported. Immutable original lowering and proved output/cut certificates are cached across calls. On refutation, `fault_localization` reports single-bit sensitivity hints and selector-guarded UNSAT-core MCS suspect RTL lines. On timeout/unknown, `timeout_telemetry` reports proved output counts, cross-AIG matched cut frontier, bit cliff, XOR density, lookahead splitters, and concrete next-step recommendations.',
                                 'schema':{'type':'object','properties':{'verilog':{'type':'string','minLength':1,'maxLength':2000000},
                                           'sim_only':{'type':'boolean','default':False,
                                              'description':'Screen candidate synthesis legality, port interface, CEX bank, multi-density simulation, fault localization, and official Appendix A/B cost without formal proof engines. Returns candidate (never proved) or refuted.'},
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
                'verilog':{'type':'string','minLength':1,'maxLength':2000000},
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
            'description':'Verify revised RTL against exact same-session evidence from check_artifact, check_rewrite, recover_arithmetic or recover_portfolio. The baseline must already have a complete original-source proof. Check every named output in the same input domain and link the original-source proof by transitivity. The result includes the new source RTL cost.',
            'schema':{'type':'object','properties':{
                'evidence_id':{'type':'string','pattern':'^[0-9a-f]{64}$'},
                'artifact_sha256':{'type':'string','pattern':'^[0-9a-f]{64}$','description':'SHA-256 of the already proved baseline RTL.'},
                'verilog':{'type':'string','minLength':1,'maxLength':2000000},
                'abc_timeout':{'type':'number','minimum':0.001,'maximum':MAX_PROOF_TIMEOUT}},
                'required':['evidence_id','artifact_sha256','verilog'],'additionalProperties':False}}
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
                'verilog':{'type':'string','minLength':1,'maxLength':2000000},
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
    if task == 'eco-weighted':
        from netx.eco import joint_cli as api
        names = ['overview','candidates','feasible','validate','greedy_support','min_support','probe_synthesizable','synthesize']
        specs = {name:{'description':inspect.getdoc(getattr(api,name)) or name,'schema':function_schema(getattr(api,name))} for name in names}
        specs['solve']={'description':('Patch every target and check the whole design by CEC. sequential (default) '
                                       'patches one target at a time with later targets free, using golden-cone '
                                       'transplants cut at proved-equal signals and weighted SAT support search, over '
                                       'several target orders. joint searches one shared support. best runs both on '
                                       'half the budget each and keeps the cheaper proved patch.'),
                        'schema':{'type':'object','properties':{'budget_s':{'type':'number','minimum':0.001,'maximum':1800},
                                                               'strategy':{'enum':['sequential','joint','best']}},
                                  'additionalProperties':False}}
        from netx.eco import sequential
        specs['rectify_sequential']={'description':inspect.getdoc(sequential.rectify),
                                     'schema':{'type':'object','properties':{
                                         'order':{'type':'array','items':{'type':'string'}},
                                         'budget_s':{'type':'number','minimum':0.001,'maximum':1800},
                                         'use_golden':{'type':'boolean'},'improve':{'type':'boolean'}},
                                         'additionalProperties':False}}
        return specs
    from netx.eco import cli21 as api
    specs = {name:{'description':inspect.getdoc(fn) or name,'schema':function_schema(fn)} for name,fn in api._OPS.items()}
    for name, limits in PROPOSAL_LIMITS.items():
        params = inspect.signature(api._OPS[name]).parameters
        fields = specs[name]['schema']['properties']
        for field, (minimum, maximum) in limits.items():
            fields[field].update(minimum=minimum, maximum=maximum, default=params[field].default)
    specs['solve']['description'] = (
        'Search for a functional ECO patch. Bitwise and frontier are fixed single strategies. '
        'Guided runs bounded structural and symbolic tactics from the original G1/R2, retains the cheapest '
        'patch proved by graph and raw-source whole-output checks, and reports each attempt. '
        'Guided leaves staged edits untouched and accepts a budget of up to 1800 seconds.')
    strategy = specs['solve']['schema']['properties']['strategy']
    strategy['enum'] = ['bitwise','frontier','guided']
    rectify = specs['rectify']['schema']
    rectify['anyOf'] = [{'required': ['bit']}, {'required': ['g1_bit']}]
    rectify['properties']['bit']['description'] = 'The rectify_index from overview. Negative positions count from the end.'
    rectify['properties']['g1_bit'].update(minimum=0, description='The original G1 net ID from overview. Takes precedence over bit.')
    specs['prove_eco_bound'] = {
        'description': (
            'Prove a lower bound on ECO patch material using every original named site in the raw G1/R2 snapshots. '
            'Omit imports to check all normalized old-driver partitions. Supply imports=1 for the 0/1 group, '
            'or imports>=2 for that exact count. Only all groups excluded establish a global lower bound. '
            'Optional samples give an ordered bank of complete unsigned original input-word assignments. '
            'The default CEGIS solver may extend this bank with symbolic counterexamples. '
            'Kissat404 and Cadical300 replay the fixed bank under the call deadline. A satisfiable fixed bank '
            'returns unknown for that partition. Read-only; no patch is admitted.'
        ),
        'schema': {'type': 'object', 'properties': {
            'max_cost': {'type': 'integer', 'minimum': 1, 'maximum': 6},
            'imports': {'type': 'integer', 'minimum': 1, 'maximum': 6},
            'solver': {'enum': ['cegis', 'Kissat404', 'Cadical300'], 'default': 'cegis'},
            'samples': {'type': 'array', 'minItems': 1, 'maxItems': 256, 'uniqueItems': True,
                        'items': {'type': 'object', 'additionalProperties': {'type': 'integer', 'minimum': 0}}},
        }, 'required': ['max_cost'], 'additionalProperties': False},
    }
    specs['improve_patch']={'description':'Explicitly improve one selected proved original-G1/R2 patch. Supply its immutable evidence_id and exact artifact SHA. Reuses that authenticated whole-artifact proof; derives a strict cheaper bound from actual source cost. Optional component_resynthesis (default false), with optional component_targets of1..8 incumbent output names, uses typed old/new driver references and full-output care conditions to re-synthesize up to8 existing roots while retaining arbitrary total targets, with exact whole-patch shared cost. Optional source_sharing (default false) specializes strict cost1/2 improvement: globally shared old-driver copies/complements/constants may move or add up to sharing_pool_cap original points together, independent of the8-target limit; it tries incumbent imports, two fanin levels, then a bounded global source pool. This has its own disclosed target/source caps and no global optimality claim. Incumbent-cone resubstitution also retains arbitrary total targets, followed by bounded selected-point/automatic Boolean-library searches with up to8 joint targets; every lower-cost candidate needs fresh graph and raw-source all-output proof. Unknown/timeout/refuted attempts retain baseline bytes/proof, no state staging and no global optimum claim. Export the explicitly selected result to submit it.',
        'schema':{'type':'object','properties':{
            'evidence_id':{'type':'string','pattern':'^[0-9a-f]{64}$'},
            'artifact_sha256':{'type':'string','pattern':'^[0-9a-f]{64}$'},
            'pool_cap':{'type':'integer','minimum':1,'maximum':128},
            'support_cap':{'type':'integer','minimum':1,'maximum':16},
            'max_targets':{'type':'integer','minimum':1,'maximum':8},
            'max_iterations':{'type':'integer','minimum':1,'maximum':256},
            'family':{'enum':['unary','binary']},
            'local_resubstitution':{'type':'boolean'},
            'observability_dont_cares':{'type':'boolean','default':False,
                'description':'Allow local replacements to differ at a patch node when every public output is insensitive to that difference. Requires local_resubstitution. Each chosen artifact still receives fresh graph and raw-source proof.'},
            'component_resynthesis':{'type':'boolean'},
            'source_sharing':{'type':'boolean'},
            'sharing_pool_cap':{'type':'integer','minimum':1,'maximum':512},
            'shared_material':{'type':'boolean','default':False,
                'description':'Run shared old-source and two-input Boolean resynthesis around the authenticated incumbent cuts and imports. Uses pool_cap and searches strictly below the measured incumbent cost, up to 8.'},
            'relocate_cuts':{'type':'boolean','default':False,
                'description':'Replace selected incumbent cuts with one original site driven by a constant, signed old wire, or binary function of old wires. Checks every public output. Uses pool_cap sites per subset and max_iterations SAT queries. Uses at most min(max_targets, 3) drops, with combinations drawn from up to eight ranked cuts.'},
            'component_targets':{'type':'array','minItems':1,'maxItems':8,'uniqueItems':True,'items':{'type':'string','minLength':1,'maxLength':4096}},
            'budget_s':{'type':'number','minimum':0.001,'maximum':1800},
            'abc_timeout':{'type':'number','minimum':0.001,'maximum':1800}},
            'required':['evidence_id','artifact_sha256'],'additionalProperties':False}}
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


def validate(task, operation, arguments):
    specs = operations(task)
    if operation not in specs:
        raise ValueError(f'unknown operation {operation!r}; inspect operations for {task}')
    Draft202012Validator(specs[operation]['schema']).validate(arguments)
    if operation == 'prove_eco_bound':
        max_cost, imports = arguments['max_cost'], arguments.get('imports', 1)
        if type(max_cost) is not int or type(imports) is not int:
            raise ValueError('material cost and import count must be integers')
        if imports > max_cost:
            raise ValueError('imports cannot exceed max_cost')
