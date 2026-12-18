"""Explicit, bounded materialization of one selected immutable RTL record.

This copies bytes, not proofs. Only the host chooses the destination directory;
filenames follow the task. No best-of selection or external source paths.
"""
from __future__ import annotations
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys
import time
import uuid
from netx.domain.identity import digest,implementation_id
from netx.application.toolchain import fingerprints


def _deadline(deadline):
    if deadline is not None and (not math.isfinite(deadline) or time.time()>=deadline):
        raise ValueError('artifact export deadline reached')


def _normalize_system_root_prefix(path: Path) -> Path:
    """On macOS, map OS root symlinks (/var, /tmp -> /private/...) before O_NOFOLLOW walk."""
    if sys.platform == 'darwin' and len(path.parts) >= 2 and path.parts[0] == '/' and path.parts[1] in ('var', 'tmp'):
        root_link = Path('/', path.parts[1])
        try:
            target = os.readlink(root_link)
            if target in (f'private/{path.parts[1]}', f'/private/{path.parts[1]}'):
                return Path('/private', path.parts[1], *path.parts[2:])
        except OSError:
            pass
    return path


def _directory(path):
    # Walk the already-existing absolute directory without following links at
    # any level. A renamed directory stays pinned by its FD for all installs.
    path=Path(path).absolute()
    if '..' in path.parts:raise ValueError('destination directory may not contain ..')
    path=_normalize_system_root_prefix(path)
    fd=os.open(path.anchor,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        for part in path.parts[1:]:
            child=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd);fd=child
        return fd
    except BaseException:
        os.close(fd);raise


def _install(directory,files,deadline,clean_hints):
    fd=_directory(directory);pending={}
    try:
        for name in set(files)|({'witnesses.json'} if clean_hints else set()):
            try:mode=os.stat(name,dir_fd=fd,follow_symlinks=False).st_mode
            except FileNotFoundError:continue
            if not stat.S_ISREG(mode):raise ValueError('export slots must be absent or regular files')
        for name,data in files.items():
            temporary='.netx-export-'+uuid.uuid4().hex
            stream=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
            pending[name]=temporary
            with os.fdopen(stream,'wb') as out:out.write(data)
        # No file is installed if the deadline expired during preparation.
        _deadline(deadline)
        # Hints first, RTL last. Any interrupted pair fails the grader's SHA
        # binding; stale hints can never certify new or old mismatching bytes.
        if clean_hints and 'witnesses.json' not in files:
            try:os.unlink('witnesses.json',dir_fd=fd)
            except FileNotFoundError:pass
        for name in sorted(files,key=lambda n:n.endswith('.v')):
            os.replace(pending[name],name,src_dir_fd=fd,dst_dir_fd=fd);del pending[name]
    finally:
        for temporary in pending.values():
            try:os.unlink(temporary,dir_fd=fd)
            except FileNotFoundError:pass
        os.close(fd)


def _rewrite_bridge_strategy(ledger, record, *, max_depth=64, max_raw_bytes=850_000):
    """Build an untrusted transitive bridge strategy from an authenticated check_rewrite chain.

    For short chains whose raw RTLs fit well under 1 MB, emits a plain nested `bridge.verilog`.
    For multi-step chains (e.g. 5..64 incremental rewrites), emits a lossless zlib+base64
    reverse-delta chain anchored to the exported `candidate.v`, fitting 16+ MB of intermediate
    netlists cleanly inside the 1 MB `witnesses.json` envelope!
    """
    chain = []
    cur = record
    total_raw = 0
    seen = {record.get('evidence_id')}
    for _ in range(max_depth):
        if cur.get('operation') != 'check_rewrite':
            break
        base_id = (cur.get('arguments') or {}).get('evidence_id')
        if not isinstance(base_id, str) or base_id in seen:
            break
        seen.add(base_id)
        try:
            base = ledger.evidence(base_id)
        except (KeyError, ValueError):
            break
        if (base.get('session_id') != record.get('session_id')
                or base.get('target_digest') != record.get('target_digest')):
            break
        base_rtl = (base.get('result') or {}).get('candidate_verilog')
        if not isinstance(base_rtl, str) or not base_rtl:
            break
        total_raw += len(base_rtl.encode())
        chain.append((base_rtl, base))
        cur = base
    if not chain:
        return None
    # Ordered root -> ... -> immediate predecessor of record
    ordered = list(reversed(chain))
    root_rtl, root_rec = ordered[0]
    root_strat = None
    if root_rec.get('operation') == 'check_artifact':
        cand_strat = (root_rec.get('arguments') or {}).get('strategy')
        if isinstance(cand_strat, dict) and cand_strat:
            root_strat = cand_strat

    def _hop_strategy(rec):
        arg_strat = (rec.get('arguments') or {}).get('strategy')
        if isinstance(arg_strat, dict) and arg_strat:
            return arg_strat
        rw_eq = ((rec.get('result') or {}).get('artifact_proof') or {}).get('rewrite_equivalence') or {}
        rec_strat = rw_eq.get('recorded_proof_strategy')
        if isinstance(rec_strat, dict) and rec_strat:
            return rec_strat
        return None

    # Single small hop: plain human-readable `bridge.verilog`
    final_strat = _hop_strategy(record)
    final_leg2 = {'leg2_strategy': final_strat} if isinstance(final_strat, dict) and final_strat else {}
    if len(ordered) == 1 and total_raw <= 300_000:
        return {'bridge': {'verilog': root_rtl, **({'strategy': root_strat} if root_strat else {}), **final_leg2}}
    if len(ordered) <= 3 and total_raw <= max_raw_bytes:
        strat = {'bridge': {'verilog': root_rtl, **({'strategy': root_strat} if root_strat else {})}}
        for hop_idx, (rtl, hop_rec) in enumerate(ordered[1:]):
            hop_strat = _hop_strategy(hop_rec)
            if isinstance(hop_strat, dict) and hop_strat:
                strat['bridge']['leg2_strategy'] = hop_strat
            strat = {'bridge': {'verilog': rtl, 'strategy': strat}}
        if final_leg2:
            strat['bridge']['leg2_strategy'] = final_strat
        return strat

    # Multi-step or large rewrite chain: compact lossless reverse-delta chain from final candidate.v
    final_rtl = (record.get('result') or {}).get('candidate_verilog')
    if not isinstance(final_rtl, str) or not final_rtl:
        return None
    from netx.verify.strategy import encode_reverse_delta_chain
    try:
        encoded = encode_reverse_delta_chain([rtl for rtl, _ in ordered], final_rtl)
    except ValueError:
        return None
    if len(encoded['reverse_deltas_b64']) > 900_000:
        return None
    bridge_obj = dict(encoded)
    if root_strat is not None:
        bridge_obj['strategy'] = root_strat
    if final_leg2:
        bridge_obj['leg2_strategy'] = final_strat
    return {'bridge': bridge_obj}


def _hints(record,sha,include_decomposition,ledger=None):
    result=record['result'];hints=result.get('verification_hints')
    if hints is None and record['operation']=='check_artifact':
        arguments=record['arguments']
        hints={'artifact_sha256':sha,'outputs':arguments.get('witnesses',{})}
        if 'decomposition' in arguments:hints['decomposition']=arguments['decomposition']
        if 'strategy' in arguments:hints['strategy']=arguments['strategy']
    elif hints is None and record['operation']=='check_rewrite' and ledger is not None:
        bridge = _rewrite_bridge_strategy(ledger, record)
        if bridge is not None:
            hints={'artifact_sha256':sha,'outputs':{},'strategy':bridge}
    if hints is None:return None
    if (not isinstance(hints,dict) or set(hints)-{'artifact_sha256','outputs','decomposition','strategy'}
            or hints.get('artifact_sha256')!=sha):raise ValueError('verification hint artifact binding mismatch')
    outputs=hints.get('outputs',{})
    if not isinstance(outputs,dict) or len(outputs)>256 or any(
        not isinstance(k,str) or not isinstance(v,str) or not 0<len(v)<=65536 for k,v in outputs.items()):
        raise ValueError('invalid output witness shape')
    value={'artifact_sha256':sha,'outputs':outputs}
    if include_decomposition and 'decomposition' in hints:
        from netx.contracts.decomposition import validate
        value['decomposition']=validate(hints['decomposition'])
    if 'strategy' in hints and hints['strategy'] is not None:
        from netx.contracts.strategy import validate_strategy
        value['strategy']=validate_strategy(hints['strategy'])
    if not outputs and 'decomposition' not in value and 'strategy' not in value:return None
    data=(json.dumps(value,sort_keys=True,ensure_ascii=False)+'\n').encode()
    if len(data)>1_000_000:
        if record['operation']=='check_rewrite':return None
        raise ValueError('verification hints exceed1MB')
    return data


def component_proofs(ledger,session_id,target,arguments,revision):
    """Authenticate local chunk records on the host; caller supplies IDs only."""
    import hashlib
    from netx.verify.component_chunks import CLAIM
    selected=[]
    artifact_sha=hashlib.sha256(arguments['verilog'].encode()).hexdigest()
    proposal_digest=digest(arguments['decomposition'])
    names={e['name'] for e in arguments['decomposition']['entries'] if 'component' in e}
    for key in arguments.get('component_proofs',[]):
        record=ledger.evidence(key);result=record.get('result',{});ident=result.get('identity',{})
        request=record.get('arguments',{})
        count, requested=result.get('count'),request.get('count')
        matching_range=(type(count) is int and type(requested) is int and 0<count<=requested
                        and result.get('start')==request.get('start')
                        and (count==requested and 'requested_count' not in result
                             or count<requested and request.get('allow_prefix') is True
                             and result.get('requested_count')==requested))
        if (record.get('session_id')!=session_id or record.get('revision',revision+1)>revision
                or record.get('target_digest')!=target['target_digest'] or record.get('operation')!='prove_component_chunk'
                or record.get('status')!='observed' or record.get('scope',{}).get('task')!='reverse'
                or not 0<=record.get('seconds',float('inf'))<record.get('budget_seconds',0)
                or record.get('provider')!={'id':'netx-reverse','implementation':target['implementation'],'tools':target['tools']}
                or result.get('status')!='proved' or result.get('complete') is not True
                or not matching_range
                or result.get('claim_kind')!=CLAIM or ident.get('claim_kind')!=CLAIM
                or ident.get('artifact_sha256')!=artifact_sha or ident.get('proposal_digest')!=proposal_digest
                or ident.get('word') not in names or result.get('scope_key')!=digest(ident)
                or result.get('proof_admission') is not False or result.get('overlay_admission') is not False):
            raise ValueError('selected component proof does not match the bound session/artifact/provider/scope')
        selected.append({'evidence_id':key,'result':result})
    return selected


def select_artifact(ledger,session_id,evidence_id,artifact_sha256):
    if not isinstance(artifact_sha256,str) or len(artifact_sha256)!=64 or any(c not in '0123456789abcdef' for c in artifact_sha256):
        raise ValueError('expected a lowercase artifact SHA256')
    revision,target,_=ledger.get(session_id);record=ledger.evidence(evidence_id)
    if digest(target['files'])!=target['target_digest']:raise ValueError('target snapshot integrity failure')
    if target['implementation']!=implementation_id() or target['tool_fingerprints']!=fingerprints():
        raise ValueError('target implementation or toolchain changed; open a fresh session')
    if (record['session_id']!=session_id or record['target_digest']!=target['target_digest'] or
        record['scope']['task']!=target['task'] or record['provider']!={
            'id':'netx-'+target['task'],'implementation':target['implementation'],'tools':target['tools']}):
        raise ValueError('selected evidence does not belong to the bound target/provider')
    if target['task'] != 'reverse':
        raise ValueError(f"unsupported task: {target['task']!r}")
    text=record['result'].get('candidate_verilog')
    if not isinstance(text,str) or not text:raise ValueError('selected evidence has no task RTL artifact')
    data=text.encode()
    from netx.contracts.strategy import MAX_RTL_SOURCE_BYTES
    if len(data)>MAX_RTL_SOURCE_BYTES:raise ValueError(f'artifact exceeds {MAX_RTL_SOURCE_BYTES} bytes')
    if hashlib.sha256(data).hexdigest()!=artifact_sha256:raise ValueError('selected artifact SHA mismatch')
    return revision,target,record,text


def rewrite_input(ledger,session_id,evidence_id,artifact_sha256):
    """Select an authenticated full-interface combinational RTL proof."""
    import base64
    revision,target,record,text=select_artifact(ledger,session_id,evidence_id,artifact_sha256)
    result=record['result']
    proof=result.get('artifact_proof',{})
    source_sha=hashlib.sha256(base64.b64decode(target['files'][target['primary']])).hexdigest()
    total = result.get('outputs_total')
    if (target['task']!='reverse'
            or record['operation'] not in ('check_artifact','check_rewrite','pack_weighted_sum','recover_arithmetic','recover_idioms','recover_portfolio','seq_recover')
            or record['status']!='proved' or result.get('artifact_status')!='proved'
            or result.get('scope') not in ('combinational-all-original-outputs', 'sequential-all-original-outputs')
            or result.get('original_source_sha256')!=source_sha
            or (result.get('scope') == 'combinational-all-original-outputs' and 'legal_domain' not in result)
            or type(total) is not int or total<=0 or result.get('proved_outputs')!=total
            or proof.get('status')!='proved' or proof.get('artifact_sha256')!=artifact_sha256):
        raise ValueError('rewrite requires an authenticated complete original-source artifact proof')
    out={'verilog':text,'artifact_sha256':artifact_sha256,'source_sha256':source_sha,
         'legal_domain':result.get('legal_domain', {}),'evidence_id':record['evidence_id'],
         'revision':record['revision'],'outputs_total':total,
         'proof_input_view':result.get('proof_input_view')}
    if result.get('scope') == 'sequential-all-original-outputs':
        out['certificate'] = proof.get('certificate')
        out['certified_cand_ni_ffs'] = proof.get('certified_cand_ni_ffs')
    return revision,out


def _validate_export_filename(filename: str) -> str:
    if not isinstance(filename, str) or not filename or len(filename) > 128:
        raise ValueError('export filename must be a non-empty basename (<=128 chars)')
    if '/' in filename or '\\' in filename or '..' in filename or filename.startswith('.'):
        raise ValueError('export filename must be a simple basename without path separators or leading dot')
    if not filename.endswith(('.v', '.sv')):
        raise ValueError('export filename must end with .v or .sv')
    return filename


def _record_cost_key(task: str, res: dict) -> tuple[int, ...] | None:
    """Return comparable cost tuple (lower is better) for a proved record."""
    if not isinstance(res, dict) or task != 'reverse':
        return None
    c = (res.get('rtl_cost_audit') or {}).get('candidate_cost')
    return (c,) if isinstance(c, int) else None


def _existing_proved_slot_cost(ledger, session_id: str, task: str, dest_file: Path) -> tuple[bool, tuple[int, ...] | None]:
    """Return (is_proved_in_session, cost_key) if `dest_file` matches a proved record in this session."""
    if not dest_file.is_file() or dest_file.is_symlink():
        return False, None
    try:
        existing_sha = hashlib.sha256(dest_file.read_bytes()).hexdigest()
    except OSError:
        return False, None
    field = 'candidate_verilog'
    offset = 0
    best_cost: tuple[int, ...] | None = None
    found_proved = False
    while True:
        page = ledger.page(session_id, offset, 100)
        items = page.get('items', [])
        if not items:
            break
        for rec in items:
            if rec.get('status') != 'proved':
                continue
            res = rec.get('result') or {}
            text = res.get(field)
            if not isinstance(text, str) or not text:
                continue
            if hashlib.sha256(text.encode()).hexdigest() != existing_sha:
                continue
            found_proved = True
            c = _record_cost_key(task, res)
            if c is not None and (best_cost is None or c < best_cost):
                best_cost = c
        offset += len(items)
        if offset >= page.get('total', 0):
            break
    return found_proved, best_cost


def export_artifact(
    ledger,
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
    _deadline(deadline)
    revision,target,record,text=select_artifact(ledger,session_id,evidence_id,artifact_sha256)
    task=target['task']
    name=_validate_export_filename(filename) if filename is not None else 'candidate.v'
    data=text.encode()
    if protect_proved and not force:
        dest_file = Path(directory).absolute() / name
        existing_proved, existing_cost = _existing_proved_slot_cost(ledger, session_id, task, dest_file)
        new_audit = (record.get('result') or {}).get('rtl_cost_audit') or {}
        if new_audit.get('status') == 'unavailable':
            cost_err = new_audit.get('reason') or 'RTL cost audit unavailable'
            raise ValueError(
                f'refusing to export unscorable RTL to {name} ({cost_err}); '
                f'rewrite without unsupported/recursive syntax so the AST cost scorer accepts it, or pass force=True'
            )
        if existing_proved:
            if record.get('status') != 'proved':
                raise ValueError(
                    f'refusing to overwrite proved {name} with unproved evidence ({record.get("status")}); pass force=True to override'
                )
            new_cost = _record_cost_key(task, record.get('result') or {})
            if existing_cost is not None:
                if new_cost is None:
                    raise ValueError(
                        f'refusing to overwrite cost-measured proved {name} (existing cost={existing_cost}) '
                        f'with unmeasured artifact; pass force=True to override'
                    )
                if new_cost > existing_cost:
                    raise ValueError(
                        f'refusing to overwrite lower-cost proved {name} (existing cost={existing_cost}, new cost={new_cost}); pass force=True to override'
                    )
    files={name:data}
    if task=='reverse':
        if target.get('circuit_kind') == 'sequential':
            cert = ((record.get('result') or {}).get('artifact_proof') or {}).get('certificate')
            if isinstance(cert, dict):
                cert_envelope = {
                    'artifact_sha256': artifact_sha256,
                    'original_source_sha256': (record.get('result') or {}).get('original_source_sha256'),
                    'evidence_id': evidence_id,
                    'certificate': cert,
                }
                files['seq_certificate.json'] = (json.dumps(cert_envelope, indent=2, sort_keys=True) + '\n').encode('utf-8')
        else:
            hints=_hints(record,artifact_sha256,include_decomposition,ledger=ledger)
            if hints is not None:files['witnesses.json']=hints
            if (record['operation']=='recover_portfolio' and record['status']=='proved' and include_decomposition
                    and record['result'].get('portfolio', {}).get('selected_strategy')=='shifted-hierarchy'):
                from .partitioning import partition_jobs

                trials=record['result']['portfolio']['strategy_trials']
                selected=[trial for trial in trials
                          if trial['strategy']=='shifted-hierarchy' and trial['status']=='proved']
                if hints is None or len(selected)!=1:
                    raise ValueError('expected a proved hierarchy with decomposition and one partition plan')
                plan=selected[0]['partition_plan']
                partition_jobs(plan,artifact_sha256,json.loads(hints)['decomposition'])
                plan_bytes=json.dumps(plan,sort_keys=True,ensure_ascii=False).encode()
                if len(plan_bytes)>65536:
                    raise ValueError('partition plan exceeds65536 bytes')
                files['partition_plan.json']=plan_bytes
    _install(directory,files,deadline,task=='reverse' and target.get('circuit_kind')!='sequential')
    return {'status':'observed','proof_admission':False,'session_id':session_id,
            'target_digest':target['target_digest'],'source_evidence_id':evidence_id,
            'source_revision':record['revision'],'observed_session_revision':revision,
            'source_status':record['status'],'source_operation':record['operation'],
            'artifact_sha256':artifact_sha256,'directory':str(Path(directory).absolute()),
            'files':{n:{'bytes':len(b),'sha256':hashlib.sha256(b).hexdigest()} for n,b in files.items()},
            'completed_at':time.time(),'scope':'explicit selected bytes only; no new proof or IR mutation; final file requires independent grading'}
