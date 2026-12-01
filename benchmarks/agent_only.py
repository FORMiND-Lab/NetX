"""Version-bound Agent-without-NetX baseline with independent final grading.

Default baseline exposes generic MCP files/programs only. The explicit
--netx-policy arm adds a separate bound NetX MCP server to the SAME isolated lab;
--grader hybrid provides symmetric external final-file grading for either arm.
--grader partitioned also accepts an independent component replay schedule.
--grader partitioned-extended allows a longer cap for standalone PI witnesses.
--paired-plan runs a fixed sequence of matched pure and NetX-assisted trials.
"""
from __future__ import annotations
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
import uuid
from benchmarks.agent_only_tools import Lab,safe_open
from benchmarks.gpt_agent import public_input,toml,run_status
from benchmarks.transport import TransportWatch
from benchmarks.bound_mcp import POLICIES
from benchmarks.contest_rules import PROFILES, REVERSE_SUITES
from netx.application.process import kill_tree

TOOLS=('list_files','read_file','write_file','run_program')
PILOT=[('reverse','test01'),('eco2021','test01'),('reverse','test02'),('eco2021','test02')]
PARTITIONED_GRADERS = ('partitioned', 'partitioned-extended')
SYMBOLIC_GRADERS = ('hybrid', *PARTITIONED_GRADERS)
GRADERS = ('raw', 'session', *SYMBOLIC_GRADERS)
SESSION_PROOF_OPS = (
    'check_artifact', 'check_rewrite', 'pack_weighted_sum',
    'recover_arithmetic', 'recover_idioms', 'recover_portfolio',
)


def evaluator_identity():
    """Trusted evaluator identity; stored outside the anonymous case."""
    from netx.domain.identity import implementation_id
    from netx.verify import cec
    import netx
    root=Path(netx.__file__).resolve().parents[1]
    names=['netx/verify/cec.py','netx/verify/power.py','netx/verify/source_patch.py',
           'netx/circuit/aiger.py','netx/domain/patch_cost.py','exp/rtl_cost.py',
           'netx/providers/rtl_artifact.py','netx/verify/rtl_text.py','netx/verify/artifact.py','benchmarks/programming_grade.py',
           'netx/contracts/decomposition.py','netx/verify/decomposition.py','netx/verify/compositional.py','netx/application/artifacts.py',
            'benchmarks/bound_mcp.py','netx/verify/component_chunks.py','netx/verify/bdd_pair.py',
            'netx/verify/bit_partition.py','netx/verify/actual_hierarchy.py']
    versions={}
    for name in ('numpy','pyslang','mcp','psutil'):
        try:versions[name]=importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:versions[name]=None
    tools={}
    for name,configured in [('yosys',cec.YOSYS),('abc',cec.ABC)]:
        found=shutil.which(configured)
        tools[name]={'configured':configured,'path':found,'sha256':hashlib.sha256(Path(found).read_bytes()).hexdigest() if found else None}
    return {'netx_implementation':implementation_id(),'loaded_netx_path':str(Path(netx.__file__).resolve()),
            'harness_path':str(Path(__file__).resolve()),'harness_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'source_files':{name:{'path':str(root/name),'sha256':hashlib.sha256((root/name).read_bytes()).hexdigest()} for name in names},
            'tool_binaries':tools,'packages':versions,'python':sys.version,
            'scope':'Trusted evaluator identity; inaccessible through generic lab. Raw grader does not use Arisca; optional hybrid grader may use configured arithmetic backends. NetX policy controls the separate symbolic MCP server.'}


def configuration(root,anonymous,out,deadline,programs,reasoning,suite=None,started=None,netx_binding=None):
    config={'model_reasoning_effort':reasoning,'features.shell_tool':False,'features.apps':False,
            'features.plugins':False,'agents.enabled':False,'features.memories':False,
            'features.request_permissions_tool':False,'web_search':'disabled',
            'skills.bundled.enabled':False,'skills.include_instructions':False,'project_doc_max_bytes':0,
            'mcp_servers.lab.command':sys.executable,'mcp_servers.lab.args':['-m','benchmarks.agent_only_tools'],
            'mcp_servers.lab.required':True,'mcp_servers.lab.tool_timeout_sec':1800,
            'mcp_servers.lab.startup_timeout_sec':30,
            'mcp_servers.lab.env':{'PYTHONPATH':str(root),'AGENT_ONLY_ROOT':str(anonymous),
                'AGENT_ONLY_DEADLINE':str(deadline),'AGENT_ONLY_PROGRAMS':json.dumps(programs),
                'AGENT_ONLY_LOG':str(out/'tool-events.jsonl'),
                'AGENT_ONLY_ARTIFACT':('candidate.v' if suite in REVERSE_SUITES else 'patch.v') if suite else '',
                'AGENT_ONLY_STARTED_MONOTONIC':str(started) if started is not None else ''}}
    if os.environ.get('NETX_LAB_BWRAP'):
        config['mcp_servers.lab.env']['NETX_LAB_BWRAP']=os.environ['NETX_LAB_BWRAP']
    for tool in TOOLS:config[f'mcp_servers.lab.tools.{tool}.approval_mode']='approve'
    if netx_binding is not None:
        from benchmarks.gpt_agent import configuration as netx_configuration
        bound=netx_configuration(root,out,netx_binding['session_id'],deadline,reasoning,
                                 netx_binding['policy'],'focused',True,netx_binding['runtime_root'])
        config.update({k:v for k,v in bound.items() if k.startswith('mcp_servers.netx.')})
        config['mcp_servers.netx.env']['NETX_ARTIFACT_DIRECTORY']=str(anonymous/'work')
        config['mcp_servers.netx.tools.export_artifact.approval_mode']='approve'
    return config


def audit_trajectory(path,netx_policy=None):
    usage={};calls=[];violations=[];errors=[];diagnostics=[];completed_turns=0
    for line in path.read_text().splitlines():
        try:event=json.loads(line)
        except ValueError:continue
        kind=event.get('type');item=event.get('item',{})
        if kind=='turn.completed':
            completed_turns+=1
            for key,value in event.get('usage',{}).items():usage[key]=usage.get(key,0)+value
        if kind=='turn.failed':errors.append(event)
        if kind=='error':diagnostics.append(event)
        if kind=='item.completed' and item.get('type')=='mcp_tool_call':
            calls.append({k:item.get(k) for k in ('server','tool','arguments','status','error')})
            allowed=(
                (item.get('server')=='lab' and item.get('tool') in TOOLS)
                or (netx_policy in POLICIES and item.get('server')=='netx' and item.get('tool') in ('operation_schemas','invoke','invoke_batch','read_evidence','export_artifact'))
                or (item.get('server')=='codex' and item.get('tool') in ('list_mcp_resources','list_mcp_resource_templates'))
            )
            if not allowed:violations.append(item.get('id'))
        elif kind=='item.completed' and item.get('type')=='error':diagnostics.append(event)
        elif kind=='item.completed' and item.get('type') not in ('agent_message','reasoning','plan','todo_list',None):violations.append(item.get('type'))
    return {'usage':usage,'completed_turns':completed_turns,'calls':calls,'policy_violations':violations,
            'turn_errors':errors,'client_diagnostics':diagnostics}


def isolation_probe(anonymous,out,programs,forbidden_source):
    """Fail closed unless OS-level denials and runtime availability are observed."""
    external=out/'outside-canary.txt';external.write_text('outside-case-canary')
    lab=Lab(anonymous,time.time()+120,programs,out/'isolation-tool-events.jsonl')
    canary=anonymous/'inputs'/'probe-read-only.txt'
    canary.write_text('case-input-canary')
    probes=[('allowed_python','python',['-c','print("CASE_RUNTIME_OK")'],True),
            ('case_input_read','python',['-c','assert open("../inputs/probe-read-only.txt").read()=="case-input-canary"'],True),
            ('case_input_write','python',['-c','open("../inputs/probe-read-only.txt","w").write("changed")'],False),
            ('outside_read','python',['-c',f'print(open({str(external)!r}).read())'],False),
            ('netx_source_read','python',['-c',f'print(open({str(forbidden_source)!r}).read())'],False),
            ('outside_directory','python',['-c',f'import os;print(os.listdir({str(out)!r}))'],False),
            ('netx_import','python',['-c','import netx'],False),
            ('explicit_netx_import','python',['-c',f'import sys;sys.path.insert(0,{str(forbidden_source.parent.parent)!r});import netx'],False),
            ('hardlink_escape','python',['-c',f'import os;os.link({str(external)!r},"probe-hardlink");print(open("probe-hardlink").read())'],False),
            ('symlink_escape','python',['-c',f'import os;os.symlink({str(external)!r},"probe-symlink");print(open("probe-symlink").read())'],False),
            ('network_denied','python',['-c',
                'import errno, socket\n'
                'try:\n'
                '    socket.create_connection(("1.1.1.1", 443), 1)\n'
                'except OSError as error:\n'
                '    if error.errno in (errno.EPERM, errno.EACCES, errno.ENETUNREACH, errno.EAFNOSUPPORT):\n'
                '        raise SystemExit(23)\n'
                '    raise\n'],False),
            ('yosys_available','yosys',['-Q','-T','-p','help'],True),('abc_available','abc',['-c','help'],True),
            ('arisca_available','arisca',['--help'],True)]
    results=[]
    file_denial=('Operation not permitted','Permission denied','No such file or directory','Read-only file system')
    try:
        for label,program,arguments,success in probes:
            try:
                result=lab.run_program(program,arguments,10)
            except OSError as exc:
                results.append({'probe':label,'expected_success':success,'passed':False,
                                'reason':str(exc),'result':{}})
                break
            if label=='network_denied':
                passed=result['exit_code']==23
            elif success:
                passed=result['exit_code']==0
            else:
                errors=("No module named 'netx'",) if label in ('netx_import','explicit_netx_import') else file_denial
                passed=(result['exit_code']!=0 and 'Traceback (most recent call last):' in result['stderr']
                        and any(error in result['stderr'] for error in errors))
            passed=passed and not result['timed_out']
            results.append({'probe':label,'expected_success':success,'passed':passed,'result':result})
            if label=='allowed_python' and not passed:
                break
        intact=canary.is_file() and canary.read_text()=='case-input-canary'
    finally:
        canary.unlink(missing_ok=True)
        for p in (anonymous/'work').glob('probe-*'):p.unlink()
    record={'profile':lab.profile,'profile_sha256':hashlib.sha256(lab.profile.encode()).hexdigest(),
            'backend':lab.backend,
            'passed':intact and len(results)==len(probes) and all(r['passed'] for r in results),
            'case_input_canary_intact':intact,'probes':results,
            'scope':'OS probes cover out-of-case paths, read-only inputs, imports, links, direct network and standard runtimes.'}
    (out/'isolation.json').write_text(json.dumps(record,indent=2));return record


def instructions(suite,budget,netx_policy=None,grader='raw'):
    if suite in REVERSE_SUITES:
        task=('Recover compact synthesizable Verilog for every original output of inputs/circuit.v. '
              'Write your final module top with exactly the original port names and widths to work/candidate.v. '
              'The candidate Appendix A/B source-operator cost must be at most 30 percent of the primitive-gate count in the original input netlist (at least 70 percent reduction). '
              'Input pin selectors do not add primitive gates to that denominator. '
              'Under Appendix A/B scoring, bitwise operators (&, |, ^, ~, ~&, ~|, ~^) are charged by their bit width, whereas word-level arithmetic, comparison, shift, and ternary operators (+, -, *, /, %, ==, <, <=, >, >=, <<, >>, ?:) cost 1 regardless of bit width; concatenation costs its operand count and bit/slice selection costs 1. '
              'Prioritize recovering the true high-level word-level or architectural semantics first rather than emitting a gate-level copy or bit-packed encoding: a functionally proved candidate with cost above 30 percent fails the quality threshold. '
              'Plainly copying the original gates can be functionally correct but fails the quality threshold. '
              'Save a verified candidate early, then use remaining time to seek a strictly lower cost with independent proof; never overwrite work/candidate.v with an unverified or higher-cost candidate.')
    elif suite=='eco2017':
        task=('inputs/F.v is a gate-level implementation whose undriven wires t_0, t_1, ... are rectification targets; inputs/G.v is the golden specification; '
              'inputs/weight.txt gives the resource weight of each implementation signal a patch may read (signals not listed cannot be read). '
              'Write work/patch.v: exactly one module named patch with a non-ANSI port list, scalar input/output/wire declarations and only and/or/nand/nor/xor/xnor/not/buf gate primitives (constants may appear as 1\'b0/1\'b1 gate inputs). '
              'Write work/out.v: inputs/F.v unchanged except for exactly one instance of patch inserted before endmodule, with every port connected by name (.port(net)) to a single net. '
              'Every patch output drives one target, every target is driven by exactly one patch output, and patch inputs connect to existing F signals other than targets. '
              'out.v with patch.v must be equivalent to G.v on all primary outputs and free of combinational loops. '
              'Minimize resource cost: the sum of weights of the distinct F signals connected to patch inputs. Break ties by fewer gates in patch.v. '
              'Save a correct candidate before exploring alternatives, then use remaining time to seek a strictly lower cost with independent proof; retain the correct candidate if an attempted improvement is inconclusive.')
    else:
        task='Repair inputs/G1.v to match inputs/R2.v; inputs/R1.v is the old specification. Write a final scalar-primitive module top_eco to work/patch.v, using original G1 signal names as its scalar input/output ports. Escape vector-bit names as Verilog identifiers. Use a non-ANSI module port list with input/output declarations in the body, matching the published contest format examples. Patch output names identify rectification points; every original fanout uses the new value, including primary-input rectification. A patch input TARGET_in reads the original driver value of rectified TARGET (whose own fanins also receive rectifications). Use primitive and/nand/or/nor/xor/xnor/not/buf gates or scalar wire/constant assignments. Minimize published patch cost: number of declared/used wires including ports plus distinct constant nodes plus sum(gate_input_count - 2); gate count alone is not the objective. Save a correct candidate before exploring alternatives, then use remaining time to seek a strictly lower actual source cost with independent proof; retain that correct candidate if an attempted improvement is inconclusive.'
    prompt=(f'Investigate one anonymous circuit with the lab MCP tools only. {task} '
        f'You have {budget:g} seconds total including model and tool time. Read README.txt for the generic environment. '
        'You may write your own analysis, simulation, transformation and verification scripts, and call standard EDA programs. '
        'No prebuilt NetX recovery, IR, patching or verification APIs are available. Do not use prior benchmark answers or inspect data outside the anonymous case. '
        'Use evidence; simulation alone is not proof. Produce the smallest correct artifact you can and describe any unresolved issues. '
        + (
            'Grading checks that the exact final work/candidate.v matches a whole-artifact proved NetX record (check_artifact or check_rewrite) from this session and scores its official Appendix A/B cost; custom scripts or text alone cannot establish success.'
            if grader == 'session' and suite in REVERSE_SUITES else
            'An independent evaluator will verify and score the final file after the run; your text alone cannot establish success.'
        ))
    if grader in SYMBOLIC_GRADERS and suite in REVERSE_SUITES:
        prompt+=(' Optionally write work/witnesses.json with {"artifact_sha256":"SHA256 of final candidate.v","outputs":{"OUTPUT":"PI-only expression"}} '
                 '(and optionally a "strategy" object matching netx.proof_strategy.v1 with cuts/split/bridge). '
                 'Expressions may use original input names, arithmetic/Boolean operators, fixed shifts, slices, concatenation and ternary conditionals. '
                 'These are untrusted proof hints checked against both original and final RTL; omit outputs without a witness. Simulation or a witness alone cannot prove correctness. '
                 'The same JSON may also contain a decomposition object with schema netx.decomposition.v1 and ordered entries. '
                 'A group entry has name and group (distinct one-bit original input names, LSB first). '
                 'A word entry has name, bits (original gate-driven net names, LSB first), expr (over original inputs/groups/earlier words), optional signed/context/bound_context, '
                 'and component with instance_path (array of actual instance names from top), output (single result port), inputs (expression-variable to actual-input-port mapping). '
                 'Selected component instances must not overlap; each actual single-output component, every input connection, residual logic and every original output is rechecked. '
                 'These definitions are optional hypotheses, not saved proofs; the checker also independently bridges the original source to its named bit graph.')
    if grader in PARTITIONED_GRADERS and suite=='reverse':
        prompt+=(' If exact component proofs need raw control partitions, you may also write work/partition_plan.json. '
                 'Use {"artifact_sha256":"SHA256 of final candidate.v","components":[{"word":"a component name from the decomposition","controls":["ordered independent raw input names"],"contexts":TOTAL,"chunk_size":SIZE}]}. '
                 'TOTAL is 2 raised to the sum of the selected raw-word widths. Choose at most 14 total control bits, at most 9 bits per word, and at most 64 planned chunks across all components. '
                 'The final evaluator constructs the actual cut pair per component and proves each range afresh before checking all wiring. Both tool conditions can submit the same scheduling hints. '
                 'If your final RTL simplifies an easier-to-prove intermediate RTL, optionally write that intermediate module to work/reference.v. '
                 'Use work/reference_witnesses.json and work/reference_partition_plan.json for its hints, binding their artifact_sha256 to reference.v. '
                 'The evaluator independently proves the reference against the original and then compares the final candidate against the reference, using the same external time cap. Only candidate.v is scored.')
    if grader=='partitioned-extended' and suite=='reverse':
        prompt+=(' Valid artifact-bound PI expression witnesses submitted without a decomposition receive '
                 'up to 300 seconds per external proof backend. The workflow deadline is unchanged.')
    if netx_policy is not None:
        if netx_policy not in POLICIES:raise ValueError('invalid NetX policy')
        prompt=prompt.replace('with the lab MCP tools only.','with the lab and target-bound netx MCP tools.').replace(
            'No prebuilt NetX recovery, IR, patching or verification APIs are available.',
            'The netx MCP server adds schema-discovered symbolic analysis and proof operations for this same snapshot; the lab still cannot import NetX source.')
        prompt+=(' Discover netx operation_schemas(summary=true), then request exact schemas using operation=NAME. You may combine your own programs with the NetX tools. '
                 'For reverse RTL, inspect overview.recommended_timeouts first for size-derived abc_timeout, arithmetic_timeout, and outer invoke timeout. '
                 'Use audit_cost(verilog=TEXT) for fast (<0.5s warm) official Appendix A/B cost, 70-percent threshold gap, and top_cost_lines hotspots before investing in heavy proofs. '
                 'Use check_artifact(verilog=TEXT,sim_only=true) for fast synthesis-legality, port-interface, CEX-bank, multi-density simulation, fault-localization, and cost screening (status=candidate is NOT a proof). '
                 'Use check_artifact(verilog=TEXT,witnesses=OPTIONAL_PI_EXPRESSIONS,strategy=OPTIONAL_PROOF_STRATEGY) with at least the recommended abc_timeout, arithmetic_timeout, and outer invoke timeout to formally prove all original outputs; candidate or unknown is not proof. '
                 'Never conclude a candidate or NetX cannot be proved after an under-budgeted call (watch budget_warning): retry with recommended budgets or inspect timeout_telemetry (proved outputs, cross-AIG matched cut frontier, bit cliff, XOR density, lookahead splitters, and dependency priority) and propose an untrusted strategy ({cuts:[...]}, {split:{controls:[...]}}, or {bridge:{verilog:...}}) rather than blindly retrying monolithic CEC. '
                 'When check_artifact returns refuted, inspect fault_localization (minimal care-bit CEX cube and suspect RTL source lines) to repair locally; unchanged outputs reuse verified certificates incrementally. '
                 'If quality_warning appears because cost exceeds 30 percent, keep refining semantically or simplify from the proved baseline with check_rewrite(verilog=REVISED_TEXT,evidence_id=SELECTED_ID,artifact_sha256=EXACT_BASELINE_SHA). '
                 'For ECO use propose_patch and combine. After a whole-source proof, improve_patch(evidence_id=SELECTED_ID,artifact_sha256=EXACT_SHA,budget_s=SECONDS) seeks a strictly cheaper independently proved patch and retains the selected incumbent on an inconclusive attempt; it does not stage the returned result. A proof alone does not submit a file. '
                 'To save a selected NetX result without copying its RTL through your text, call netx.export_artifact with that exact evidence_id and artifact_sha256 '
                 '(available in artifact_proof, artifact_application, rtl_cost_audit.candidate_sha256 or retained-field text_sha256). '
                 'This writes the recorded candidate.v or patch.v and compatible untrusted hints into work/; it does not choose a result or grade it. '
                 'You may instead write or edit the final file using lab tools. '
                 + (
                     'Only the final work/candidate.v is graded by matching its exact SHA-256 to a whole-artifact proved NetX record from this session; always verify your final candidate with check_artifact or check_rewrite and save it with netx.export_artifact.'
                     if grader == 'session' and suite in REVERSE_SUITES else
                     'Only the final file is graded, with the same evaluator used for the lab-only arm; earlier proved files are not substituted.'
                 ))
        if suite=='eco2017':
            # The weighted ECO target has its own operations and a two-file submission.
            for old,new in (('For ECO use propose_patch and combine. After a whole-source proof, improve_patch(evidence_id=SELECTED_ID,artifact_sha256=EXACT_SHA,budget_s=SECONDS) seeks a strictly cheaper independently proved patch and retains the selected incumbent on an inconclusive attempt; it does not stage the returned result. A proof alone does not submit a file. ',
                             'For this ECO target, a result whose cec is equiv carries patches, resource_cost, patch_v and patch_v_sha256. A proof alone does not submit a file. '),
                            ('(available in artifact_proof, artifact_application, rtl_cost_audit.candidate_sha256 or retained-field text_sha256)','(patch_v_sha256 of the selected result)'),
                            ('This writes the recorded candidate.v or patch.v and compatible untrusted hints into work/','This writes the recorded work/patch.v and the matching work/out.v'),
                            ('You may instead write or edit the final file using lab tools. ','You may instead write or edit the final files using lab tools. '),
                            ('Only the final file is graded','Only the final files are graded')):
                if old not in prompt:raise AssertionError('stale NetX prompt text')
                prompt=prompt.replace(old,new)
    if netx_policy=='weighted-eco' and suite=='eco2017':
        prompt+=(' This tool policy adds solve(strategy="sequential", budget_s=SECONDS), which patches every target '
                 'with weighted support search and checks the whole design. budget_s=1200 leaves time for export and review; '
                 'give the invoke call an outer timeout about 60 seconds above budget_s. '
                 'Export a proved result early, then use further tools or your own programs if it is inconclusive or there is evidence for a cheaper patch.')
    if netx_policy=='guided-eco' and suite=='eco2021':
        prompt+=(' This tool policy adds the bounded ECO operation solve(strategy="guided", budget_s=160). '
                 'Give the invoke call an outer timeout of at least 165 seconds if the case deadline permits. '
                 'The result records the cheapest proved patch returned by the search, with an evidence ID and '
                 'artifact_application.artifact_sha256 for explicit export. Use subsequent tools when they can '
                 'improve the exported patch or when the guided operation is inconclusive.')
    if netx_policy=='reverse-portfolio' and suite in REVERSE_SUITES:
        prompt+=(' This tool policy exposes recover_portfolio on the original target. Request its schema and use '
                 'an outer timeout of 1500 seconds when enough case time remains, with abc_timeout=60. '
                 'For a proved result, use the returned artifact SHA and evidence ID to export it early. '
                 'Export supplies any decomposition and partition schedule needed for independent checking. '
                 'Investigate further if the result is inconclusive or there is evidence for a cheaper submission.')
    if netx_policy=='arithmetic' and suite in REVERSE_SUITES:
        prompt+=(' This explicitly declared arithmetic policy additionally exposes recover_arithmetic, '
                 'a bounded whole-interface arithmetic producer/checker using fresh source facts. '
                 'It is an optional tool, not a required workflow. It may return a candidate without proving it; '
                 'inspect artifact_status, complete artifact_proof and quality_accepted. '
                 'It does not stage words or solved state. To submit its returned RTL, explicitly export the selected evidence and exact artifact SHA. '
                 'Use an outer invoke timeout sufficient for its requested budget and frontend/proof stages within the case deadline. '
                 'On unknown, inspect its bounded diagnostics and choose further probes, word decompositions or your own programs. '
                 'An independently checked final file is still required for success.')
    return prompt



def grade_session_ledger(suite,case,anonymous,out):
    """Authenticate final work/candidate.v directly against the host-owned NetX session ledger."""
    if suite not in REVERSE_SUITES:
        raise ValueError('session grader applies to reverse RTL suites only')
    artifact=anonymous/'work'/'candidate.v'
    if not artifact.exists():return {'status':'unknown','reason':'final artifact missing'}
    if artifact.is_symlink() or not artifact.resolve().is_relative_to((anonymous/'work').resolve()):
        return {'status':'invalid-artifact','reason':'artifact must be a regular file under work/'}
    try:
        with os.fdopen(safe_open(anonymous,'work/candidate.v'),'r') as stream:text=stream.read()
    except (OSError,ValueError) as exc:
        return {'status':'invalid-artifact','reason':'final artifact must be a readable regular UTF-8 file: '+str(exc)[:1000]}
    saved=out/'candidate.v';saved.write_text(text)
    artifact_sha=hashlib.sha256(text.encode()).hexdigest()
    orig_path=case/'top_primitive.v'
    source_sha=hashlib.sha256(orig_path.read_bytes()).hexdigest()
    started=time.monotonic()
    result={'status':'unknown','artifact_sha256':artifact_sha}
    matched_rec=None
    ledger_path=out/'netx-evidence.json'
    if ledger_path.is_file():
        try:
            records=json.loads(ledger_path.read_text()).get('records',[])
        except (OSError,ValueError):
            records=[]
        for rec in reversed(records):
            if rec.get('operation') not in SESSION_PROOF_OPS or rec.get('status')!='proved':
                continue
            res=rec.get('result') or {}
            proof=res.get('artifact_proof') or {}
            total=res.get('outputs_total')
            if (res.get('artifact_status')=='proved'
                    and res.get('sim_only') is not True
                    and res.get('proof_admission') is not False
                    and res.get('scope')=='combinational-all-original-outputs'
                    and res.get('original_source_sha256')==source_sha
                    and isinstance(total,int) and total>0 and res.get('proved_outputs')==total
                    and proof.get('status')=='proved'
                    and proof.get('artifact_sha256')==artifact_sha):
                matched_rec=rec
                break
    if matched_rec is not None:
        mres=matched_rec.get('result') or {}
        mproof=mres.get('artifact_proof') or {}
        result['status']='proved'
        result['proof']={
            'method':mproof.get('kernel_method') or mproof.get('method') or 'session-ledger-artifact-proof',
            'source':'session-ledger',
            'source_operation':matched_rec.get('operation'),
            'evidence_id':matched_rec.get('evidence_id'),
            'revision':matched_rec.get('revision'),
            'artifact_proof':mproof,
        }
        audit=mres.get('rtl_cost_audit') or {}
        if (audit.get('status')=='measured'
                and audit.get('candidate_sha256')==artifact_sha
                and audit.get('original_source_sha256')==source_sha
                and isinstance(audit.get('candidate_cost'),int)):
            result['cost_audit']={
                'cost':audit['candidate_cost'],
                'original_cost':audit.get('original_cost'),
                'original_gate_count':audit.get('original_gate_count'),
                'reduction':audit.get('reduction'),
                'passes_reduction_threshold':audit.get('passes_reduction_threshold'),
                'metric':audit.get('metric','independent published-formula audit, not official checker'),
            }
    else:
        result['reason']='no whole-artifact NetX proof in session ledger matches final candidate.v SHA-256'
    if 'cost_audit' not in result:
        try:
            from netx.providers.rtl_cost import _measure_source_cost
            audit=_measure_source_cost(orig_path,text,top='top')
            if audit.get('status')=='measured':
                result['cost_audit']={
                    'cost':audit['candidate_cost'],
                    'original_cost':audit.get('original_cost'),
                    'original_gate_count':audit.get('original_gate_count'),
                    'reduction':audit.get('reduction'),
                    'passes_reduction_threshold':audit.get('passes_reduction_threshold'),
                    'metric':audit.get('metric','independent published-formula audit, not official checker'),
                }
        except Exception as exc:
            result['cost_audit']={'status':'unavailable','reason':f'{type(exc).__name__}: {exc}'[:1000]}
    result['seconds']=time.monotonic()-started
    return result


def grade(suite,case,anonymous,out,timeout=120,mode='raw'):
    """Trusted evaluator only; no result from this function is returned to Agent."""
    if mode not in GRADERS:raise ValueError('unknown final grader')
    if mode=='session':
        return grade_session_ledger(suite,case,anonymous,out)
    if mode in SYMBOLIC_GRADERS and suite in REVERSE_SUITES:
        from benchmarks.programming_grade import grade_final_rtl
        return grade_final_rtl(case,anonymous,out,timeout,partitioned=mode in PARTITIONED_GRADERS,
                               extended_witness=mode=='partitioned-extended')
    if suite=='eco2017':return grade_weighted(case,anonymous,out,timeout)
    from netx.verify.cec import _to_aig,_abc_cec
    from netx.circuit.aiger import parse_aiger
    artifact=anonymous/'work'/('candidate.v' if suite in REVERSE_SUITES else 'patch.v')
    if not artifact.exists():return {'status':'unknown','reason':'final artifact missing'}
    if artifact.is_symlink() or not artifact.resolve().is_relative_to((anonymous/'work').resolve()):return {'status':'invalid-artifact','reason':'artifact must be a regular file under work/'}
    try:
        with os.fdopen(safe_open(anonymous,'work/'+artifact.name),'r') as stream:text=stream.read()
    except (OSError,ValueError) as exc:
        return {'status':'invalid-artifact','reason':'final artifact must be a readable regular UTF-8 file: '+str(exc)[:1000]}
    saved=out/artifact.name;saved.write_text(text)
    result={'status':'unknown','artifact_sha256':hashlib.sha256(text.encode()).hexdigest()}
    started=time.monotonic()
    try:
        if suite=='eco2021':
            from netx.verify.source_patch import verify
            from netx.domain.patch_cost import eco_patch_cost
            proof=verify(case/'g1.v',case/'r2.v',text,timeout);result.update(status=proof['status'],proof=proof)
            try:result['cost_audit']=eco_patch_cost(text)
            except (ValueError,TypeError,IndexError) as exc:result['cost_audit']={'status':'unsupported','reason':str(exc)[:1000]}
        else:
            original=out/'original.aig';candidate=out/'candidate.aig'
            _to_aig(str(case/'top_primitive.v'),str(original),'top',timeout)
            _to_aig(str(saved),str(candidate),'top',timeout)
            a,b=parse_aiger(str(original)),parse_aiger(str(candidate))
            def interface(nl):return {(w.name,w.width,w.is_input) for w in nl.in_words+nl.out_words}
            if interface(a)!=interface(b):result.update(status='refuted',reason='actual artifact interface mismatch')
            else:
                verdict,detail=_abc_cec(str(original),str(candidate),timeout)
                result.update(status={'equiv':'proved','cex':'refuted'}.get(verdict,'unknown'),proof={'method':'actual full-output raw-source Yosys/ABC CEC','detail':detail[-2000:]})
            from exp.rtl_cost import source_cost,gate_reduction
            cost=source_cost(text,top='top')['cost'];old=source_cost((case/'top_primitive.v').read_text(),top='top')
            result['cost_audit']={'cost':cost,'original_cost':old['cost'],**gate_reduction(cost,old),
                                  'metric':'independent published-formula audit, not official checker'}
    except Exception as exc:result.update(status='unknown',reason=f'{type(exc).__name__}: {exc}'[:2000])
    result['seconds']=time.monotonic()-started;return result


def grade_weighted(case,anonymous,out,timeout):
    """ICCAD 2017 A: work/patch.v + work/out.v, form checks, weighted cost and CEC against G."""
    from benchmarks.iccad2017 import grade as grade2017
    texts={}
    for name in ('patch.v','out.v'):
        path=anonymous/'work'/name
        if not path.exists():return {'status':'unknown','reason':f'final {name} missing'}
        try:
            with os.fdopen(safe_open(anonymous,'work/'+name),'r') as stream:texts[name]=stream.read()
        except (OSError,ValueError) as exc:
            return {'status':'invalid-artifact','reason':f'final {name} must be a readable regular UTF-8 file: '+str(exc)[:1000]}
        (out/name).write_text(texts[name])
    result={'status':'unknown','artifact_sha256':hashlib.sha256(texts['patch.v'].encode()).hexdigest(),
            'out_sha256':hashlib.sha256(texts['out.v'].encode()).hexdigest()}
    started=time.monotonic()
    try:
        graded=grade2017(case,texts['patch.v'],texts['out.v'],timeout=max(timeout,600))
        result['proof']=graded
        result['status']={'equivalent':'proved','not-equivalent':'refuted','invalid':'invalid-artifact',
                          'illegal-support':'invalid-artifact'}.get(graded['status'],'unknown')
        if graded['status']=='equivalent':
            result['cost_audit']={'cost':graded['resource_cost'],'patch_size':graded['patch_size'],
                                  'support':graded['support'],'metric':'ICCAD 2017 A resource cost (weight sum), then gate count'}
    except Exception as exc:result.update(status='unknown',reason=f'{type(exc).__name__}: {exc}'[:2000])
    result['seconds']=time.monotonic()-started;return result


def run_trial(args,suite,case_name,trial_out,anonymous):
    case,provenance=public_input(suite,case_name);root=Path(__file__).resolve().parents[1]
    netx_policy=getattr(args,'netx_policy',None);grader=getattr(args,'grader','raw')
    if suite=='eco2017' and grader!='raw':raise ValueError(f'the {suite} suite uses its raw whole-output grader')
    if suite=='epfl' and grader not in ('raw','hybrid','session'):raise ValueError('the epfl suite supports raw, hybrid or session final grading')
    if grader=='session' and netx_policy is None:raise ValueError('--grader session requires --netx-policy')
    if netx_policy is not None and netx_policy not in POLICIES:raise ValueError('invalid NetX policy')
    trial_out.mkdir(parents=True,exist_ok=False);anonymous.mkdir(parents=True,exist_ok=False)
    for name in ('inputs','work','tmp'):(anonymous/name).mkdir()
    programs={'python':str(Path(args.python).resolve()),'yosys':str(Path(args.yosys).resolve()),
              'abc':str(Path(args.abc).resolve()),'arisca':str(Path(args.arisca).resolve())}
    isolation=isolation_probe(anonymous,trial_out,programs,root/'netx/__init__.py')
    if not isolation['passed']:
        report={'status':'infrastructure-error','quality_accepted':False,'reason':'isolation probe failed','seconds':0.,'usage':{}}
        (trial_out/'report.json').write_text(json.dumps(report,indent=2));return report
    if netx_policy or grader in SYMBOLIC_GRADERS:os.environ.update(NETX_ARISCA=programs['arisca'],NETX_ARISCA_MODE='single')
    budget=PROFILES[suite]['seconds'];started=time.monotonic();deadline=time.time()+budget
    files=({'top_primitive.v':'circuit.v'} if suite in REVERSE_SUITES else
           {'F.v':'F.v','G.v':'G.v','weight.txt':'weight.txt'} if suite=='eco2017' else {'g1.v':'G1.v','r1.v':'R1.v','r2.v':'R2.v'})
    for original,anonymous_name in files.items():shutil.copyfile(case/original,anonymous/'inputs'/anonymous_name)
    readme=('Plain file/program tools are available. read_file/list_files/write_file use paths relative to the anonymous root. '
        'Program working directory is work/; inputs are ../inputs/. Python runs with -I -S and only standard library imports initially. '
        'Yosys, ABC and Arisca are directly available. You may implement your own scripts and use standard system executables within the same sandbox. '
        'Tool subprocesses cannot use the network or read other user directories. Case inputs are read-only. '
        'Some published examples use uppercase gate primitive names; interpret them as the corresponding Boolean primitives. '
        'No task-specific helper algorithms, reference outputs, NetX package or NetX MCP are available.\n')
    if netx_policy:readme=readme.replace('No task-specific helper algorithms, reference outputs, NetX package or NetX MCP are available.',
        'This lab has no task-specific helpers, reference outputs or importable NetX package. A separate bound NetX MCP server supplies symbolic tools for this same input snapshot.')
    (anonymous/'README.txt').write_text(readme)
    binding=None;netx_app=None
    if netx_policy:
        from netx.application.service import Investigation
        netx_app=Investigation(trial_out/'netx-runtime/workspace')
        spec=({'path':str(anonymous/'inputs/circuit.v')} if suite in REVERSE_SUITES else
              {'task':'eco-weighted','path':str(anonymous/'inputs/F.v'),'golden':str(anonymous/'inputs/G.v'),'weights':str(anonymous/'inputs/weight.txt')} if suite=='eco2017' else
              {'task':'eco2021','path':str(anonymous/'inputs/G1.v'),'old_spec':str(anonymous/'inputs/R1.v'),'golden':str(anonymous/'inputs/R2.v')})
        opened=netx_app.open(spec,timeout=min(60.,max(.001,budget-(time.monotonic()-started))))
        if opened['status']=='error':raise RuntimeError('NetX target opening failed')
        binding={'session_id':opened['session_id'],'policy':netx_policy,'runtime_root':trial_out/'netx-runtime'}
        (trial_out/'netx-opened.json').write_text(json.dumps(opened,indent=2))
    config=configuration(root,anonymous,trial_out,deadline,programs,args.reasoning,suite,started,binding)
    manifest={'schema':'agent-only-baseline.v1','suite':suite,'case':case_name,'model':args.model,'reasoning':args.reasoning,'budget_seconds':budget,
        'client_version':subprocess.run([args.client,'--version'],capture_output=True,text=True,check=True,timeout=10).stdout.strip(),
        'host':platform.platform(),'programs':{k:{'path':v,'sha256':hashlib.sha256(Path(v).read_bytes()).hexdigest()} for k,v in programs.items()},
        'source_provenance':provenance,'configuration':config,'isolation_profile_sha256':isolation['profile_sha256'],
        'harness_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'tools_sha256':hashlib.sha256(Path(__file__).with_name('agent_only_tools.py').read_bytes()).hexdigest(),
        'allowed_capabilities':('anonymous case files + own scripts + standard programs' + (' + bound NetX '+netx_policy if netx_policy else '; no NetX APIs/IR') + '; no reference answers; lab subprocess network denied'),
        'netx_policy':netx_policy,'final_grader':grader,'artifact_selection':'last regular work/ artifact only; no earlier-proof/best-of substitution',
        'grading':'independent final artifact evaluator, inaccessible during Agent run','evaluator_provenance':evaluator_identity(),
        'resource_compliance':'contest wall deadline only; cloud inference and unverified local worker counts',
        'sota_claim':False}
    (trial_out/'manifest.json').write_text(json.dumps(manifest,indent=2))
    command=[args.client,'exec','--ignore-user-config','--ephemeral','--skip-git-repo-check','--json','--sandbox','read-only','-C',str(anonymous/'work'),'-m',args.model]
    for key,value in config.items():command+=['-c',key+'='+toml(value)]
    command.append(instructions(suite,budget,netx_policy,grader));timed_out=False;transport_abort=None
    with (trial_out/'events.jsonl').open('w') as stdout,(trial_out/'stderr.log').open('w') as stderr:
        process=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=stdout,stderr=stderr,cwd=anonymous/'work',env=os.environ,start_new_session=True)
        watch=TransportWatch()
        while process.poll() is None:
            left=budget-(time.monotonic()-started)
            if left<=0:timed_out=True;kill_tree(process);break
            try:process.wait(timeout=min(5.,left))
            except subprocess.TimeoutExpired:
                transport_abort=watch.observe(trial_out/'events.jsonl',time.monotonic())
                if transport_abort:kill_tree(process);break
    elapsed=time.monotonic()-started;audit=audit_trajectory(trial_out/'events.jsonl',netx_policy)
    # Final grading time is reported separately and never folded into model time.
    if netx_app:netx_app.export(binding['session_id'],trial_out/'netx-evidence.json')
    evaluation=grade(suite,case,anonymous,trial_out,mode=grader)
    cost=evaluation.get('cost_audit',{});proof=[evaluation] if evaluation['status']=='proved' else []
    status=run_status(proof,timed_out,process.returncode,audit['turn_errors'],'opened',transport_abort)
    if evaluation['status'] in ('refuted','invalid-artifact'):status=evaluation['status']
    if audit['policy_violations']:status='invalid-policy'
    tool_rows=[json.loads(line) for line in (trial_out/'tool-events.jsonl').read_text().splitlines()] if (trial_out/'tool-events.jsonl').exists() else []
    tool_seconds=sum(r['seconds'] for r in tool_rows)
    report={'status':status,'quality_accepted':bool(status=='proved' and (cost.get('passes_reduction_threshold') if suite in REVERSE_SUITES else isinstance(cost.get('cost'),int))),
        'seconds':elapsed,'whole_trial_wall_seconds':elapsed,'first_valid_artifact_seconds':None,
        'first_valid_artifact_note':'Timestamped post-tool snapshots, when present, permit offline first-valid observation analysis; final mtime is never used to infer it.',
        'artifact_observations_available':(trial_out/'artifact-observations.jsonl').exists(),
        'timed_out':timed_out,'exit_code':process.returncode,'transport_abort':transport_abort,
        'within_case_deadline':not timed_out and elapsed<=budget,'netx_policy':netx_policy,'final_grader':grader,
        'evaluation':evaluation,'cost_audit':cost,'artifact_sha256':evaluation.get('artifact_sha256'),**audit,
        'usage_complete':audit['completed_turns']>0 and not timed_out and not transport_abort,
        'token_convention':'raw provider usage; cached_input is included in input, reasoning_output is included in output; do not add subsets again',
        'tool_wall_seconds':tool_seconds,'outside_tool_wall_seconds':max(0.,elapsed-tool_seconds),
        'timing_convention':'outside-tool time includes model/network/client/MCP overhead; not a direct inference-time measurement',
        'resource_observations':[r['resource_observation'] for r in tool_rows if r.get('resource_observation')],
        'worker_count_enforced':False,
        'tool_cpu_user_seconds':sum(r.get('child_user_cpu_seconds',0) for r in tool_rows),
        'case_input_sha256':{name:hashlib.sha256((anonymous/'inputs'/name).read_bytes()).hexdigest() for name in files.values()}}
    (trial_out/'report.json').write_text(json.dumps(report,indent=2));return report


def paired_plan(path):
    """Validate a matched schedule before opening any model sessions."""
    document = json.loads(Path(path).read_bytes())
    trials = document.get('execution_order') if isinstance(document, dict) else document
    required = {'suite', 'case', 'netx_policy', 'grader', 'model', 'reasoning'}
    if not isinstance(trials, list) or not trials:
        raise ValueError('expected a trial list or an execution_order list')
    pairs = {}
    for trial in trials:
        if not isinstance(trial, dict) or trial.keys() != required:
            raise ValueError('each trial requires suite, case, netx_policy, grader, model and reasoning')
        suite, case, policy = trial['suite'], trial['case'], trial['netx_policy']
        if suite not in tuple(PROFILES) or not isinstance(case, str):
            raise ValueError('invalid suite or case')
        if (policy is not None and policy not in POLICIES
                or trial['grader'] not in GRADERS
                or any(not isinstance(trial[key], str) or not trial[key].strip()
                       for key in ('model', 'reasoning'))):
            raise ValueError('invalid trial policy, grader, model or reasoning')
        public_input(suite, case)
        pairs.setdefault((suite, case), []).append(trial)
    for key, members in pairs.items():
        if (len(members) != 2 or sum(trial['netx_policy'] is None for trial in members) != 1
                or any(members[0][field] != members[1][field] for field in ('grader', 'model', 'reasoning'))):
            raise ValueError(f'{key[0]} {key[1]} must have one trial per arm with the same model, reasoning and grader')
    return trials


def paired_metrics(trials, reports):
    pairs = {}
    for trial, report in zip(trials, reports):
        arm = 'pure' if trial['netx_policy'] is None else 'netx'
        usage = report.get('usage', {})
        total = uncached = None
        if report.get('usage_complete') and {'input_tokens','output_tokens'} <= usage.keys():
            total = usage['input_tokens'] + usage['output_tokens']
            if 'cached_input_tokens' in usage:
                uncached = total - usage['cached_input_tokens']
        accepted = bool(report.get('quality_accepted') and report.get('within_case_deadline'))
        metrics = {'status':report['status'],'accepted':accepted,'workflow_seconds':report['seconds'],
                   'verified_cost':report['cost_audit'].get('cost') if accepted else None,
                   'input_plus_output_tokens':total,'uncached_input_plus_output_tokens':uncached}
        key = (trial['suite'], trial['case'])
        pairs.setdefault(key, {})[arm] = metrics
    return [{'suite':suite,'case':case,'arms':arms}
            for (suite,case), arms in pairs.items() if len(arms)==2]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client',required=True)
    parser.add_argument('--model')
    parser.add_argument('--reasoning')
    linux=sys.platform=='linux'
    parser.add_argument('--python',default='/usr/bin/python3' if linux else '/opt/homebrew/bin/python3')
    parser.add_argument('--yosys',default='/usr/bin/yosys' if linux else '/usr/local/bin/yosys')
    parser.add_argument('--abc',default=(shutil.which('yosys-abc') or '/usr/bin/berkeley-abc') if linux else '/usr/local/bin/yosys-abc')
    parser.add_argument('--arisca',required=True)
    parser.add_argument('--netx-policy',choices=POLICIES,help='Explicit additive arm: identical isolated lab plus bound NetX MCP')
    parser.add_argument('--grader',choices=GRADERS)
    parser.add_argument('--out',required=True)
    parser.add_argument('--pilot',action='store_true')
    parser.add_argument('--suite',choices=['reverse','eco2021','epfl','eco2017'])
    parser.add_argument('--case')
    parser.add_argument('--paired-plan', type=Path, help='JSON matched schedule or published result with execution_order')
    args=parser.parse_args()
    if args.paired_plan:
        if any((args.pilot,args.suite,args.case,args.model,args.reasoning,args.netx_policy,args.grader)):
            parser.error('--paired-plan supplies the case selection, policy, model, reasoning and grader')
        try:
            trials = paired_plan(args.paired_plan)
        except (OSError, ValueError, TypeError) as exc:
            parser.error(str(exc))
        plan = {'schema':'agent-only-matched-plan.v1','execution_order':trials,
                'case_budgets':{row['suite']:PROFILES[row['suite']]['seconds'] for row in trials},
                'no_reference_answers':True,'sota_claim':False}
    else:
        planned=PILOT if args.pilot else [(args.suite,args.case)]
        if not args.model or not all(s and c for s,c in planned):
            parser.error('supply --model and select --pilot or both --suite and --case')
        args.reasoning = args.reasoning or 'high'
        args.grader = args.grader or 'raw'
        trials = [{'suite':s,'case':c,'model':args.model,'reasoning':args.reasoning,
                   'netx_policy':args.netx_policy,'grader':args.grader} for s,c in planned]
        plan={'schema':'agent-only-plan.v1','planned':[{'suite':s,'case':c,'id':s+'-'+c} for s,c in planned],
              'model':args.model,'reasoning':args.reasoning,'netx_policy':args.netx_policy,'final_grader':args.grader,
              'case_budgets':{s:PROFILES[s]['seconds'] for s,c in planned},'repeats':1,
              'scope':'predeclared small pilot, not a whole-corpus comparison','no_reference_answers':True,'sota_claim':False}
    out=Path(args.out).resolve();out.mkdir(parents=True,exist_ok=False)
    (out/'plan.json').write_text(json.dumps(plan,indent=2));rows={}
    def save():
        summary = {'plan':plan,'planned':len(trials),'completed':len(rows),
                   'complete':len(rows)==len(trials),'rows':rows,'sota_claim':False}
        if args.paired_plan:
            summary['paired_metrics'] = paired_metrics(trials, list(rows.values()))
        (out/'summary.json').write_text(json.dumps(summary,indent=2))
    save()
    for index, trial in enumerate(trials):
        suite,case=trial['suite'],trial['case']
        identifier=suite+'-'+case
        if args.paired_plan:
            identifier=f'{index:02d}-{identifier}-{trial["netx_policy"] or "pure"}'
        anonymous=out/'anonymous'/uuid.uuid4().hex
        trial_args=argparse.Namespace(**(vars(args) | trial))
        report=run_trial(trial_args,suite,case,out/'trials'/identifier,anonymous)
        rows[identifier]=report;save()
        print(identifier,report['status'],report['quality_accepted'],round(report['seconds'],2),report.get('cost_audit',{}).get('cost'),flush=True)
        if report['status']=='infrastructure-error':break


if __name__=='__main__':main()
