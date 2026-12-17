from __future__ import annotations
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid
from netx.contracts.models import OpenTarget,Call
from netx.domain.identity import digest,implementation_id
from .ledger import Ledger,Conflict
from .registry import describe_operations, operations, validate
from .process import run
from .toolchain import ensure_tool_path, fingerprints
from .presentation import field_text, result_field


def status_of(operation,result):
    status=result.get('status')
    if status in ('error','unsupported'):return status
    if status in ('refuted','cex') or result.get('cec')=='cex':return 'refuted'
    if status in ('presumed','undecided','unknown','unsolved'):return 'unknown'
    if status=='candidate':return 'candidate'
    if result.get('cec')=='equiv':return 'proved'
    if operation in ('check','commit','replace','recover','verify_ir','finalize','check_artifact','check_rewrite','pack_weighted_sum','recover_arithmetic','recover_idioms','recover_portfolio','seq_recover') and status in ('equiv','verified','proved'):return 'proved'
    if operation == 'seq_check_cone' and status in ('equiv', 'verified', 'proved'):return 'observed'
    if result.get('error'):return 'error'
    if result.get('ok') is False:return 'unknown'
    if operation in ('extract','interpolate','fit_linear','fit_comparator','search','search_predicate','decompile','probe_affine','locate','egraph','simplify_expr','try_expr'):
        return 'candidate'
    return 'observed'


def tool_versions():
    result={}
    for tool,item in fingerprints().items():
        path=item['path']
        if path and tool in ('yosys','yosys-abc','sby'):
            try:
                args=[path,'-V'] if tool=='yosys' else [path,'--version'] if tool=='sby' else [path,'-c','version']
                r=subprocess.run(args,capture_output=True,text=True,timeout=5)
                item['available']=r.returncode==0
                item['version' if r.returncode==0 else 'diagnostic']=(r.stdout+r.stderr)[-1000:]
            except (OSError,subprocess.SubprocessError) as exc:item['diagnostic']=str(exc)
        result[tool]=item
    return result


class Investigation:
    def __init__(self,root=None):
        ensure_tool_path()
        self.ledger=Ledger(root or os.environ.get('NETX_WORKSPACE','.netx'))
        self._cancel_event=None
        self._shared_verify_cache=None

    def _materialize_target(self, target):
        """Materialize immutable target snapshot files once under ledger cache."""
        cache_base = self._shared_verify_cache.parent if self._shared_verify_cache is not None else (self.ledger.root / '_cache')
        dest = cache_base / 'targets' / target['target_digest']
        marker = dest / '.manifest.json'
        expected = {name: hashlib.sha256(base64.b64decode(b64)).hexdigest()
                    for name, b64 in target['files'].items()}
        if marker.is_file():
            try:
                if json.loads(marker.read_text()) == expected and all(
                    (dest / name).is_file() and hashlib.sha256((dest / name).read_bytes()).hexdigest() == sha
                    for name, sha in expected.items()
                ):
                    return dest
            except (OSError, ValueError):
                pass
        dest.mkdir(parents=True, exist_ok=True)
        for name, b64 in target['files'].items():
            tmp = dest / f'.{name}.{uuid.uuid4().hex}.tmp'
            tmp.write_bytes(base64.b64decode(b64))
            os.replace(tmp, dest / name)
        tmp_m = dest / f'.manifest.{uuid.uuid4().hex}.tmp'
        tmp_m.write_text(json.dumps(expected, sort_keys=True))
        os.replace(tmp_m, marker)
        return dest

    def record_unknown(self,session_id,request,expected_session_revision=None):
        return self._unknown_mutation(session_id,request,False,expected_session_revision)

    def update_unknown(self,session_id,request,expected_session_revision=None):
        return self._unknown_mutation(session_id,request,True,expected_session_revision)

    def _unknown_mutation(self,session_id,request,update,expected_session_revision):
        metadata={'schema_version':1,'provider':{'id':'netx-unknown-registry','implementation':implementation_id(),'tools':{}},
                  'seconds':0.0,'budget_seconds':None,
                  'limitations':['Analyst registry intent is not a circuit proof.',
                                 'Verified resolution links a matching scoped proof; it does not certify arbitrary question prose or admit a replacement.']}
        return self.ledger.mutate_unknown(session_id,request,update,metadata,expected_session_revision)

    def open(self,request,timeout=60.0):
        spec=OpenTarget.model_validate(request)
        path=Path(spec.path).expanduser().resolve(strict=True)
        files={}
        def add(name,p):
            data=Path(p).read_bytes()
            if len(data)>128*1024*1024:raise ValueError('input exceeds 128 MiB')
            files[name]=base64.b64encode(data).decode('ascii')
        if spec.task!='reverse':raise ValueError(f'unsupported task: {spec.task!r}')
        if path.suffix.lower() not in ('.v','.sv','.aig','.aag'):raise ValueError('expected structural .v/.sv or combinational AIGER')
        primary='netlist'+path.suffix.lower()
        add(primary,path)
        if spec.structural_view:
            if path.suffix.lower() not in ('.aig','.aag'):raise ValueError('structural_view applies to AIGER targets')
            from netx.circuit.structural_view import aiger_structural_view
            words=path.with_suffix('.words')
            text,receipt=aiger_structural_view(path,words.read_text() if words.is_file() else None,timeout=max(1.,timeout))
            files['source'+path.suffix.lower()]=files.pop(primary)
            primary='netlist.v'
            files[primary]=base64.b64encode(text.encode()).decode('ascii')
            files['structural_view.json']=base64.b64encode(json.dumps(receipt,sort_keys=True).encode()).decode('ascii')
        eff_cells_p = Path(spec.cells_path).expanduser().resolve(strict=True) if spec.cells_path else (path.with_name('cells.v') if path.with_name('cells.v').is_file() else None)
        eff_contract_p = path.with_name('contract.json') if path.with_name('contract.json').is_file() else None
        if eff_cells_p is not None:
            add('cells.v', eff_cells_p)
        if eff_contract_p is not None:
            add('contract.json', eff_contract_p)
        if path.with_suffix('.words').is_file() and not spec.structural_view:add('netlist.words',path.with_suffix('.words'))
        from netx.providers.sequential import detect_circuit_kind

        det = detect_circuit_kind(
            path,
            cells_path=eff_cells_p,
            contract_path=eff_contract_p,
            top=spec.top,
            clock=spec.clock,
            reset=spec.reset,
            reset_active=spec.reset_active,
            timeout=min(60.0, max(10.0, float(timeout))),
        )
        circuit_kind = det['circuit_kind']
        target={'task':spec.task,'circuit_kind':circuit_kind,'seed':spec.seed,'primary':primary,'files':files,
                'target_digest':digest(files),'implementation':implementation_id(),'tools':tool_versions(),
                'tool_fingerprints':fingerprints()}
        if circuit_kind == 'sequential':
            target['seq_meta'] = det['meta']
        session_id=uuid.uuid4().hex
        self.ledger.create(session_id,target)
        return self.call({'session_id':session_id,'operation':'overview','timeout':float(timeout)})

    def operations(self, session_id, operation=None, summary=False, include_legacy=True):
        _,target,_=self.ledger.get(session_id)
        ckind = target.get('circuit_kind', 'combinational')
        return describe_operations(operations(target['task'], circuit_kind=ckind), operation, summary, include_legacy=include_legacy)

    def _find_reusable_artifact_proof(self, session_id, target, state, arguments):
        """Return a sound same-session proved artifact result for an identical full `check_artifact`."""
        if (
            target.get('task') != 'reverse'
            or state.get('focus')
            or arguments.get('sim_only')
            or arguments.get('strategy') is not None
            or arguments.get('witnesses')
            or arguments.get('decomposition') is not None
            or arguments.get('component_proofs')
        ):
            return None
        verilog = arguments.get('verilog')
        if not isinstance(verilog, str) or not verilog:
            return None
        artifact_sha = hashlib.sha256(verilog.encode()).hexdigest()
        source_sha = hashlib.sha256(base64.b64decode(target['files'][target['primary']])).hexdigest()
        expected_legal = {}
        if 'contract.json' in target['files']:
            try:
                contract = json.loads(base64.b64decode(target['files']['contract.json']).decode())
                expected_legal = {
                    c['port']: c['values']
                    for c in (contract.get('input_constraints') or [])
                }
            except (OSError, ValueError, KeyError, TypeError):
                return None
        expected_provider = {
            'id': 'netx-reverse',
            'implementation': target['implementation'],
            'tools': target['tools'],
        }
        ckind = target.get('circuit_kind', 'combinational')
        expected_scope = 'sequential-all-original-outputs' if ckind == 'sequential' else 'combinational-all-original-outputs'
        eligible_ops = {
            'check_artifact', 'check_rewrite', 'pack_weighted_sum',
            'recover_arithmetic', 'recover_idioms', 'recover_portfolio', 'recover', 'seq_recover',
        }
        # Scan same-session immutable evidence newest-first; each record is re-hashed by `ledger.evidence`.
        with self.ledger.connect() as c:
            ids = [
                row[0]
                for row in c.execute(
                    'SELECT id FROM evidence WHERE session_id=? ORDER BY revision DESC LIMIT 256',
                    (session_id,),
                ).fetchall()
            ]
        for ev_id in ids:
            rec = self.ledger.evidence(ev_id)
            if (
                rec.get('session_id') != session_id
                or rec.get('target_digest') != target['target_digest']
                or rec.get('scope', {}).get('task') != 'reverse'
                or rec.get('provider') != expected_provider
                or rec.get('operation') not in eligible_ops
                or rec.get('status') != 'proved'
            ):
                continue
            res = rec.get('result') or {}
            proof = res.get('artifact_proof') or {}
            total = res.get('outputs_total')
            if (
                res.get('artifact_status') != 'proved'
                or res.get('scope') != expected_scope
                or res.get('original_source_sha256') != source_sha
                or (ckind != 'sequential' and res.get('legal_domain') != expected_legal)
                or type(total) is not int
                or total <= 0
                or res.get('proved_outputs') != total
                or proof.get('status') != 'proved'
                or proof.get('artifact_sha256') != artifact_sha
                or res.get('candidate_verilog') != verilog
            ):
                continue
            reused_proof = dict(
                proof,
                proof_reuse={
                    'evidence_id': ev_id,
                    'operation': rec['operation'],
                    'artifact_sha256': artifact_sha,
                    'scope': 'identical target/provider/legal_domain/artifact_sha256',
                },
            )
            reused = {
                'status': 'proved',
                'artifact_status': 'proved',
                'candidate_verilog': verilog,
                'original_source_sha256': source_sha,
                'scope': expected_scope,
                'legal_domain': expected_legal,
                'outputs_total': total,
                'proved_outputs': total,
                'artifact_proof': reused_proof,
                'proof_reuse': reused_proof['proof_reuse'],
            }
            if ckind == 'sequential':
                reused['circuit_kind'] = 'sequential'
            for keep_key in ('rtl_cost_audit', 'proof_input_view', 'quality_accepted', 'quality_warning'):
                if keep_key in res:
                    reused[keep_key] = res[keep_key]
            # Preserve exportable verification hints (including rewrite bridge chain when reusing check_rewrite)
            if 'verification_hints' in res and res['verification_hints'] is not None:
                reused['verification_hints'] = res['verification_hints']
            elif rec['operation'] == 'check_rewrite':
                from .artifacts import _rewrite_bridge_strategy

                bridge = _rewrite_bridge_strategy(self.ledger, rec)
                if bridge is not None:
                    reused['verification_hints'] = {
                        'artifact_sha256': artifact_sha,
                        'outputs': {},
                        'strategy': bridge,
                    }
            return reused
        return None

    def call(self,request,*,cancel_event=None):
        call=Call.model_validate(request)
        effective_cancel=cancel_event if cancel_event is not None else self._cancel_event
        rev,target,state=self.ledger.get(call.session_id)
        if call.expected_revision is not None and rev!=call.expected_revision:raise Conflict('stale expected_revision')
        if target['implementation']!=implementation_id():
            raise ValueError('implementation changed; open a fresh session to avoid stale proofs')
        if target['tool_fingerprints']!=fingerprints():
            raise ValueError('configured toolchain changed; open a fresh session')
        if digest(target['files'])!=target['target_digest']:raise ValueError('target snapshot integrity failure')
        ckind = target.get('circuit_kind', 'combinational')
        validate(target['task'],call.operation,call.arguments,circuit_kind=ckind)
        selected_artifact=None
        component_proofs=[]
        if call.operation=='check_artifact' and call.arguments.get('component_proofs'):
            from .artifacts import component_proofs as select_components
            if call.arguments.get('decomposition_backend','expressions') not in ('actual','actual_partition','actual_refined') or 'decomposition' not in call.arguments:
                raise ValueError('component proofs require explicit actual decomposition')
            component_proofs=select_components(self.ledger,call.session_id,target,call.arguments,rev)
        if call.operation in ('check_rewrite','pack_weighted_sum'):
            from .artifacts import rewrite_input
            selected_revision,selected_artifact=rewrite_input(self.ledger,call.session_id,
                call.arguments['evidence_id'],call.arguments['artifact_sha256'])
            if selected_revision!=rev:raise Conflict('session changed while selecting the baseline artifact')
        started=time.monotonic()
        reused_artifact = (
            self._find_reusable_artifact_proof(call.session_id, target, state, call.arguments)
            if call.operation == 'check_artifact' and call.timeout >= 0.05
            else None
        )
        check_proofs=[]
        if target['task']=='reverse' and call.operation=='commit':
            for proof in self.ledger.proved_checks(call.session_id):
                if (proof['target_digest']!=target['target_digest'] or
                        proof['provider']['implementation']!=target['implementation'] or
                        proof['provider']['tools']!=target['tools']):
                    raise ValueError('proof provenance disagrees with current target/provider')
                check_proofs.append({'proof_key':proof['result']['proof_key'],
                                     'evidence_id':proof['evidence_id'],
                                     'method':proof['result'].get('method')})
        assembled_at=None
        if reused_artifact is not None:
            answer = {'result': reused_artifact}
        else:
            with tempfile.TemporaryDirectory(prefix='call-',dir=self.ledger.root) as directory:
                if call.operation=='recover_portfolio' and ckind != 'sequential':
                    from .reverse_portfolio import result_for_session

                    isolated = Investigation(directory)
                    isolated._cancel_event = effective_cancel
                    isolated._shared_verify_cache = self._shared_verify_cache or (self.ledger.root / '_cache' / 'verify')
                    session_id = uuid.uuid4().hex
                    isolated.ledger.create(session_id, target)
                    original = base64.b64decode(target['files'][target['primary']])
                    margin = min(1.5, max(0.05, call.timeout * 0.04))
                    result = result_for_session(isolated, session_id, target, hashlib.sha256(original).hexdigest(),
                        deadline=started+call.timeout-margin, proof_timeout=call.arguments.get('abc_timeout',60.),
                        source_size=len(original))
                    assembled_at = time.monotonic()
                    answer = {'cancelled': True, 'reason': 'request cancelled by client; state not applied'} if (effective_cancel is not None and effective_cancel.is_set()) else {'result':result}
                else:
                    target_dir = self._materialize_target(target)
                    verify_cache = self._shared_verify_cache or (self.ledger.root / '_cache' / 'verify')
                    verify_cache.mkdir(parents=True, exist_ok=True)
                    light_target = {k: v for k, v in target.items() if k != 'files'}
                    light_target['file_names'] = sorted(target['files'])
                    answer=run({'target':light_target,'target_dir':str(target_dir),'verify_cache_dir':str(verify_cache),
                                'state':state,'operation':call.operation,'arguments':call.arguments,
                                'check_proofs':check_proofs,'selected_artifact':selected_artifact,
                                'component_proofs':component_proofs},directory,call.timeout,cancel_event=effective_cancel)
        if answer.get('cancelled'):
            raise RuntimeError(answer.get('reason') or 'request cancelled by client')
        if call.operation=='recover_portfolio' and ckind != 'sequential' and (assembled_at if assembled_at is not None else time.monotonic())-started>=call.timeout:
            finished = answer['result']
            answer = {'timeout':True, 'reason':'portfolio result assembly exceeded the deadline',
                      'result':{'status':'unknown', 'portfolio':finished.get('portfolio', {})}}
        if (call.operation in ('prove_component_chunk','check_rewrite','pack_weighted_sum') or component_proofs) and time.monotonic()-started>=call.timeout:
            # Include response decoding and temporary-directory cleanup in this
            # new proof path's admission deadline, not just solver runtime.
            late=dict(answer.get('result',{}),status='unknown',complete=False)
            reason='late complete component proof response'
            if call.operation in ('check_rewrite','pack_weighted_sum'):
                reason='late complete rewrite proof response'
                late.update(artifact_status='unknown',artifact_proof=dict(late.get('artifact_proof',{}),status='unknown'))
            answer={'timeout':True,'reason':reason,'result':late}
        result=answer.get('result',{})
        if answer.get('timeout'):status='unknown'
        elif answer.get('error'):status='error'
        else:status=status_of(call.operation,result)
        evidence={'schema_version':1,'target_digest':target['target_digest'],
                  'provider':{'id':f"netx-{target['task']}",'implementation':target['implementation'],'tools':target['tools']},
                  'operation':call.operation,'arguments':call.arguments,'status':status,
                  'scope':{'task':target['task'],'input_revision':rev,'state_digest':digest(state),
                           'semantic_model':'two-state; proof scope is the requested operation'},
                  'result':result,'reason':answer.get('reason') or result.get('reason'),
                  'seconds':round(time.monotonic()-started,4),'budget_seconds':call.timeout,
                  'limitations':['candidate/observed/unknown are not equivalence proofs']}
        new_state=answer.get('state',state) if status!='error' else state
        if target['task']=='reverse' and new_state and call.operation!='recover_portfolio':
            links={k:v for k,v in new_state.get('proof_links',{}).items() if k in new_state.get('entries',{})}
            if call.operation=='replace' and status=='proved':
                links[result['word']]={'session_id':call.session_id,'revision':rev+1}
            new_state['proof_links']=links
        readonly_rebase = call.expected_revision is None
        record=self.ledger.commit(
            call.session_id, rev, new_state, evidence,
            allow_readonly_rebase=readonly_rebase, base_state_hash=digest(state),
        )
        return self.compact(record)

    def batch(self, request, *, cancel_event=None):
        """Run a bounded explicit sequence; completed prefixes remain committed.

        This is scheduling, not a combined proof or an all-or-nothing transaction.
        All schemas are preflighted; each call retains its normal worker, proof,
        evidence and optimistic revision boundaries. No result interpolation.
        """
        from netx.contracts.models import BatchCall
        spec = BatchCall.model_validate(request)
        started = time.monotonic()
        deadline = started + spec.timeout
        revision, target, _ = self.ledger.get(spec.session_id)
        if spec.expected_revision is not None and revision != spec.expected_revision:
            raise Conflict('stale expected_revision')
        ckind = target.get('circuit_kind', 'combinational')
        for item in spec.calls:
            validate(target['task'], item.operation, item.arguments, circuit_kind=ckind)
        result = {'execution_status': 'completed', 'planned': len(spec.calls),
                  'completed': 0, 'records': [], 'next_index': None,
                  'input_revision': revision, 'last_committed_revision': revision,
                  'scope': 'ordered calls; separate per-call evidence; no batch equivalence claim'}
        for index, item in enumerate(spec.calls):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError('request cancelled by client')
            left = deadline - time.monotonic()
            if left <= 0:
                result.update(execution_status='deadline', next_index=index)
                break
            try:
                call_req = {'session_id': spec.session_id,
                            'operation': item.operation, 'arguments': item.arguments,
                            'timeout': min(item.timeout, left), 'expected_revision': revision}
                record = self.call(call_req, cancel_event=cancel_event) if cancel_event is not None else self.call(call_req)
            except Exception as exc:
                result.update(execution_status='stopped', next_index=index,
                              reason=f'{type(exc).__name__}: {exc}'[:1500])
                break
            result['records'].append(record)
            result['completed'] += 1
            revision = record['revision']
            result['last_committed_revision'] = revision
            if record['status'] in ('unknown', 'error', 'unsupported', 'refuted'):
                result.update(execution_status='stopped',
                              next_index=index + 1 if index + 1 < len(spec.calls) else None,
                              stopped_at=index, reason='inspect non-success evidence before continuing')
                break
        result['seconds'] = time.monotonic() - started
        return result

    @staticmethod
    def _compact_warnings_and_cost(source, omitted):
        if 'quality_accepted' in source:
            omitted['quality_accepted'] = source['quality_accepted']
        for wkey in ('quality_warning', 'budget_warning'):
            val = source.get(wkey)
            if isinstance(val, str) and val:
                omitted[wkey] = val[:4096]
        sem_warn = source.get('semantic_warning')
        if isinstance(sem_warn, str) and sem_warn:
            omitted['semantic_warning'] = (
                sem_warn if len(sem_warn) <= 2048
                else sem_warn[:1980].rstrip() + ' ... (truncated; inspect_evidence for full list)'
            )
        lut_outs = source.get('lookup_table_outputs')
        if isinstance(lut_outs, list) and lut_outs:
            omitted['lookup_table_output_count'] = len(lut_outs)
            if len(json.dumps(lut_outs)) <= 4096:
                omitted['lookup_table_outputs'] = lut_outs
        audit = source.get('rtl_cost_audit')
        if isinstance(audit, dict):
            if 'rtl_cost_audit' not in omitted and len(json.dumps(audit)) <= 8192:
                omitted['rtl_cost_audit'] = audit
            for k in (
                'candidate_cost',
                'original_gate_count',
                'max_allowed_cost',
                'reduction_pct',
                'passes_reduction_threshold',
                'optimization_hint',
            ):
                if audit.get(k) is not None:
                    omitted[k] = audit[k]

    @staticmethod
    def compact(record):
        text=json.dumps(record['result'])
        if len(text)>128_000:
            omitted={'omitted':True,'bytes':len(text),'keys':list(record['result']),
                     'hint':'read evidence/result fields with evidence API'}
            if record.get('operation') in ('check_artifact', 'check_rewrite'):
                source = record['result']
                for key in ('circuit_kind', 'artifact_status', 'sim_only', 'proof_admission', 'sim_patterns_tested',
                            'outputs_total', 'proved_outputs', 'original_source_sha256',
                            'rtl_cost_audit', 'quality_accepted', 'quality_warning', 'budget_warning',
                            'note', 'fault_localization', 'timeout_telemetry', 'refactor_control',
                            'engine', 'cosim_passed', 'cex_summary', 'detail', 'sim_diff_trace'):
                    if key in source and len(json.dumps(source[key])) <= 16384:
                        omitted[key] = source[key]
                Investigation._compact_warnings_and_cost(source, omitted)
                sha = source.get('artifact_proof', {}).get('artifact_sha256')
                if sha is not None:
                    omitted['artifact_sha256'] = sha
            if record.get('operation') in ('recover_portfolio', 'seq_recover'):
                source=record['result']
                omitted.update({k:source[k] for k in ('circuit_kind','artifact_status','proof_input_view','original_source_sha256',
                                                      'outputs_total','proved_outputs','abstraction','control_profile',
                                                      'analysis_dir','analysis_files','cone_count','cones_preview',
                                                      'wordlift_summary','arch_summary','next_step')
                                if k in source and len(json.dumps(source[k])) <= 16384})
                if isinstance(source.get('dossier_summary'), str) and source['dossier_summary']:
                    omitted['dossier_summary'] = source['dossier_summary'][:8000]
                if isinstance(source.get('reason'), str) and source['reason']:
                    omitted['reason'] = source['reason'][:4096]
                for name, value in (
                    ('artifact_sha256', source.get('artifact_proof',{}).get('artifact_sha256')),
                    ('selected_strategy', source.get('portfolio',{}).get('selected_strategy')),
                    ('candidate_cost', source.get('rtl_cost_audit',{}).get('candidate_cost')),
                ):
                    if value is not None:omitted[name]=value
                Investigation._compact_warnings_and_cost(source, omitted)
            if record.get('operation')=='prove_component_chunk':
                fields=('status','complete','start','count','requested_count','planned','bdd_calls',
                        'native_bdd_calls','native_bdd_proofs','identical_cofactors_reused','reason')
                omitted.update({k:record['result'][k] for k in fields if k in record['result']})
            if record.get('operation') == 'pack_weighted_sum':
                source = record['result']
                proof = source.get('artifact_proof', {})
                omitted.update(artifact_status=source.get('artifact_status'),
                               artifact_sha256=proof.get('artifact_sha256'),
                               original_source_sha256=source.get('original_source_sha256'),
                               digit_certificate=proof.get('digit_certificate'),
                               baseline_cost=source.get('baseline_cost'),
                               candidate_cost=source.get('rtl_cost_audit', {}).get('candidate_cost'))
            if record.get('operation') == 'recover_idioms':
                source = record['result']
                for key in ('status', 'artifact_status', 'original_source_sha256',
                            'outputs_total', 'proved_outputs', 'idioms_recovered_count',
                            'residual_output_count', 'abstraction', 'proposal_seconds'):
                    if key in source:
                        omitted[key] = source[key]
                if isinstance(source.get('reason'), str) and source['reason']:
                    omitted['reason'] = source['reason'][:4096]
                sha = source.get('artifact_proof', {}).get('artifact_sha256')
                if sha is not None:
                    omitted['artifact_sha256'] = sha
                Investigation._compact_warnings_and_cost(source, omitted)
                if 'idiom_skeleton_verilog' in source:
                    omitted['idiom_skeleton_bytes'] = len(source['idiom_skeleton_verilog'].encode('utf-8'))
            if record.get('operation') == 'recover_arithmetic':
                source = record['result']
                for key in ('artifact_status', 'original_source_sha256', 'outputs_total', 'proved_outputs'):
                    if key in source:
                        omitted[key] = source[key]
                if isinstance(source.get('reason'), str) and source['reason']:
                    omitted['reason'] = source['reason'][:4096]
                sha = source.get('artifact_proof', {}).get('artifact_sha256')
                if sha is not None:
                    omitted['artifact_sha256'] = sha
                Investigation._compact_warnings_and_cost(source, omitted)
            record=dict(record,result=omitted)
        return record

    def evidence(self,evidence_id,field=None,offset=0,limit=100000):
        if offset<0 or not 1<=limit<=100000:raise ValueError('invalid evidence range')
        record=self.ledger.evidence(evidence_id)
        if field:
            value=result_field(record['result'],field)
            text=field_text(value)
            return {'evidence_id':evidence_id,'field':field,'text':text[offset:offset+limit],
                    'total':len(text),'next_offset':offset+limit if offset+limit<len(text) else None}
        return self.compact(record)

    def export_artifact(
        self,
        session_id,
        evidence_id,
        artifact_sha256,
        directory,
        *,
        deadline=None,
        include_decomposition=True,
        filename=None,
        protect_proved=False,
        force=False,
    ):
        from .artifacts import export_artifact
        return export_artifact(
            self.ledger,
            session_id,
            evidence_id,
            artifact_sha256,
            directory,
            deadline=deadline,
            include_decomposition=include_decomposition,
            filename=filename,
            protect_proved=protect_proved,
            force=force,
        )

    def export(self,session_id,path):
        bundle=self.ledger.bundle(session_id)
        path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
        # Explicit export destination, exclusive creation; never silently replace a report.
        with path.open('x') as f:json.dump(bundle,f,indent=2)
        return {'path':str(path.resolve()),'bundle_digest':digest(bundle),'records':len(bundle['records'])}
