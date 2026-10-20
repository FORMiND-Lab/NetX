"""Adjudicate existing episode evidence and export the minimal hard dataset."""
import csv
import hashlib
import json
import os
from pathlib import Path
import shutil

from benchmarks.dataset.builder import DatasetError, sha256
from benchmarks.dataset.recovery import recovery_input

HARD_SECONDS = 1800
PROTOCOL = "wall-clock-1800-blind-reference-screen-v5"
# v4 adds falsification lanes, a cached reference model and a shared public
# checker; v5 keeps uninitialized flops whose D is constant (opt_dff -keepdc).
# Decisions only reuse recorded verdicts, so earlier runs keep their labels.
DECIDED_PROTOCOLS = {"wall-clock-1800-blind-reference-screen-v3",
                     "wall-clock-1800-blind-reference-screen-v4", PROTOCOL}


def reference_feedback_run(episode, row):
    if row.get('protocol') == 'wall-clock-1800-live-reference-screen-v2':
        return True
    prompt = Path(episode)/'prompt.txt'
    text = prompt.read_text() if prompt.is_file() else ''
    return 'submit.py --status' in text or 'Previous checks:' in text


def current_protocol(row):
    return (row.get('budget_seconds') == HARD_SECONDS and row.get('protocol') in DECIDED_PROTOCOLS
            and row.get('deadline_disclosed') is False)


def recovery_running(episode, row):
    """Resolve unfinished records against the owning CLI, without editing them."""
    processes = ([Path('/proc')/str(row['runner_pid'])] if row.get('runner_pid') else Path('/proc').iterdir())
    for process in processes:
        try:
            args = (process/'cmdline').read_bytes().decode().split('\0')
            if 'recover' not in args or '--output' not in args or 'exp' not in args:
                continue
            output = Path(args[args.index('--output')+1])
            if not output.is_absolute():
                output = (process/'cwd').resolve()/output
            if Path(episode).resolve().is_relative_to(output.resolve()):
                return True
        except (OSError, ValueError, IndexError, UnicodeError):
            continue
    return False


def decision(sample, episode):
    row = json.loads((episode/'episode.json').read_text())
    if reference_feedback_run(episode, row):
        return {'status': 'invalid', 'reason': 'reference verification feedback was exposed to recovery'}
    try:
        recovery_input(sample)
    except DatasetError as exc:
        return {'status': 'excluded', 'reason': str(exc)}
    if not current_protocol(row):
        return {'status': 'historical', 'reason': 'no retrospective reconstruction of answer readiness'}
    if row.get('confirmed_code_bug'):
        return {'status': 'excluded', 'reason': row['confirmed_code_bug']}
    for item in row.get('candidates', []):
        result_path = episode/'evaluation'/item['sha256']/'result.json'
        if not result_path.is_file():
            continue
        formal = json.loads(result_path.read_text()).get('formal', {})
        reason = formal.get('reason', '')
        # memory_map leaves undefined read-mux inputs for non-power-of-two
        # arrays, including correctly guarded reads. The old check -assert
        # ran before representing these inputs as undefined values.
        if (formal.get('error_kind') == 'invalid_design' and '$memory' in reason
                and '$rdmux[' in reason and 'is used but has no driver' in reason):
            return {'status':'excluded', 'reason':'confirmed checker bug: mapped RAM read holes rejected before undefined-value handling; requires a fresh run'}
    if (row.get('model')!='gpt-6-astra' or row.get('effort')!='high' or row.get('tools')!='generic'
            or row.get('protocol_valid') is False):
        return {'status': 'excluded', 'reason': 'outside the configured recovery protocol'}
    unfinished = 'ended_utc' not in row
    if not unfinished and not row.get('model_calls'):
        return {'status': 'not_run', 'reason': 'no model request was made'}
    if row.get('inputs_unchanged') is False or (not unfinished and not row.get('inputs_unchanged')):
        return {'status': 'excluded', 'reason': 'recovery input changed'}
    for name, digest in row['input_hashes'].items():
        if sha256(sample/'agent'/name)!=digest:
            raise DatasetError('episode input does not match prepared input')
    accepted=[]
    from .reference_check import screening_verdict
    for item in row['candidates']:
        digest=item['sha256']
        if sha256(episode/'candidates'/(digest+'.sv'))!=digest:
            raise DatasetError('submitted candidate changed')
        result_path=episode/'evaluation'/digest/'result.json'
        if not result_path.is_file():
            continue
        result=json.loads(result_path.read_text())
        if result.get('candidate_sha256')!=digest or result.get('reference_sha256')!=sha256(sample/'evaluator/reference.v'):
            raise DatasetError('evaluation belongs to different inputs')
        mode=screening_verdict(result.get('formal',{}))
        if (result.get('success') and mode!='not_passed'
                and result.get('abstraction',{}).get('status')=='accepted'):
            ready=item.get('answer_ready_seconds')
            start=item.get('verification_started_seconds')
            end=item.get('verification_ended_seconds')
            audit_end=item.get('abstraction_ended_seconds')
            if None in (ready,start,end,audit_end) or not item['submitted_seconds']<=start<=end<=ready or audit_end>ready:
                return {'status':'excluded','reason':'confirmed timing-record bug: invalid answer readiness'}
            accepted.append((ready,item['submitted_seconds'],digest,mode))
    first=min(accepted,default=None)
    timing=({'first_qualified_seconds':first[0], 'first_accepted_seconds':first[1],
             'accepted_sha256':first[2], 'validation_mode':first[3]} if first else {})
    if first and first[0]<=HARD_SECONDS:
        if unfinished:
            # A persisted live acceptance has its original timestamps even
            # when the host later exits before writing the final episode row.
            if row.get('feedback_policy') != 'submission-sha256-only':
                return {'status':'interrupted','reason':'unfinished record lacks the blind-submission contract'}
            return {'status':'easy','reason':'reassessed from recorded live answer readiness; host record unfinished',**timing}
        return {'status':'easy',**timing}
    if unfinished:
        if recovery_running(episode, row):
            return {'status':'running'}
        return {'status':'interrupted','reason':'recovery process exited without final timing; requires a fresh run'}
    review_service_failure=any(c.get('evaluation',{}).get('service_error') for c in row['candidates'])
    for item in row['candidates']:
        result_path=episode/'evaluation'/item['sha256']/'result.json'
        if result_path.is_file():
            review_service_failure |= bool(json.loads(result_path.read_text()).get('abstraction',{}).get('service_error'))
    if row.get('api_failures') or row.get('termination')=='api_retries_exhausted' or review_service_failure:
        return {'status':'service_failure','reason':'service error prevented a timely answer; requires a fresh run',**timing}
    reason=('answer became ready after the wall deadline' if first else
            'no qualified, validated answer by the wall deadline')
    return {'status':'hard','reason':reason,**timing}


def publish(sample, episode, destination):
    verdict = decision(sample, episode)
    if verdict['status'] != 'hard':
        raise DatasetError('not publishable: ' + str(verdict))
    recipe = json.loads((sample / 'evaluator/recipe.json').read_text())
    contract = json.loads((sample / 'agent/contract.json').read_text())
    source = {'dataset': recipe['project']['name'], 'module': recipe['source'].get('original_module', recipe['source']['top'])}
    table = destination / 'sources.csv'
    rows = []
    if table.exists():
        with table.open(newline='') as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames != ['circuit', 'dataset', 'module']:
                raise DatasetError('sources.csv must have exactly circuit,dataset,module')
            rows = list(reader)
    if sum((r['dataset'], r['module']) == (source['dataset'], source['module']) for r in rows) >= 2:
        raise DatasetError('at most two samples per mother design')
    netlist = (sample / 'agent/netlist.v').read_text()
    for old in destination.glob('*/*/netlist.v'):
        # Strip only the public contract header added by this exporter.
        if old.read_text().split('// END CONTRACT\n', 1)[-1] == netlist:
            raise DatasetError('duplicate netlist')
    cells = destination / 'cells.v'
    if cells.exists() and sha256(cells) != sha256(sample / 'agent/cells.v'):
        raise DatasetError('incompatible shared cell library')
    number = max([int(r['circuit'].split('/h')[-1]) for r in rows], default=0) + 1
    relative = ('SEC' if contract['clock'] else 'LEC') + f'/h{number:04d}'
    target = destination / relative
    target.mkdir(parents=True, exist_ok=False)
    header = '// NETX CONTRACT ' + json.dumps(contract, separators=(',', ':')) + '\n// END CONTRACT\n'
    (target / 'netlist.v').write_text(header + netlist)
    shutil.copyfile(sample / 'evaluator/reference.v', target / 'rtl.v')
    if not cells.exists():
        shutil.copyfile(sample / 'agent/cells.v', cells)
    with table.open('a', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['circuit', 'dataset', 'module'])
        if not rows:
            writer.writeheader()
        writer.writerow({'circuit': relative, **source})
    return target


def prune_invalid_exports(destination, ineligible, eligible):
    """Withdraw only owned exports whose recorded runs are now excluded."""
    from .storage import verification_lock
    table = destination/'sources.csv'
    if not table.is_file():
        return set()
    removed = set()
    with verification_lock(destination, wait=True):
        with table.open(newline='') as stream:
            rows = list(csv.DictReader(stream))
        for row in rows:
            target = destination/row['circuit']
            netlist = target/'netlist.v'
            digest = hashlib.sha256(netlist.read_text().split('// END CONTRACT\n',1)[-1].encode()).hexdigest()
            if digest not in ineligible-eligible:
                continue
            if {p.name for p in target.iterdir()} != {'netlist.v','rtl.v'}:
                raise DatasetError('refusing to remove an export with unrecognized files')
            netlist.unlink()
            (target/'rtl.v').unlink()
            target.rmdir()
            removed.add(row['circuit'])
        if removed:
            temporary = table.with_suffix('.tmp')
            with temporary.open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=['circuit','dataset','module'])
                writer.writeheader()
                writer.writerows(row for row in rows if row['circuit'] not in removed)
            temporary.replace(table)
    return removed


def write_results(run, output=None, *, prune_invalid=False):
    """One row per actual flow; internal retries never reset its clock."""
    from .rtl_cost import file_cost
    from .reference_check import screening_verdict
    run=Path(run)
    output=Path(output) if output else run/'results.csv'
    data=Path(__file__).resolve().parents[1]/'data/benchmarks/hard'
    published={hashlib.sha256(p.read_text().split('// END CONTRACT\n',1)[-1].encode()).hexdigest():
               str(p.parent.relative_to(data)) for p in data.glob('*/*/netlist.v')}
    costs={}
    def cost(path):
        key=str(path)
        if key not in costs:
            try:
                costs[key]=file_cost(path)['cost']
            except (ValueError,TypeError,OSError):
                costs[key]=''
        return costs[key]
    records=[]
    ineligible, eligible = set(), set()
    for path in (run/'recovery').rglob('episode.json'):
        try:
            trial=json.loads(path.read_text())
        except (OSError,ValueError):
            continue
        if reference_feedback_run(path.parent, trial) or trial.get('protocol_valid') is False:
            continue
        if trial.get('tools')!='generic':
            continue
        sample=Path(trial['sample_path']) if trial.get('sample_path') else run/'dataset'/trial['sample']
        if not (sample/'evaluator/build.json').is_file():
            continue
        build=json.loads((sample/'evaluator/build.json').read_text())
        verdict=decision(sample,path.parent)
        if verdict['status']=='excluded':
            ineligible.add(build.get('input_sha256'))
        elif verdict['status']=='hard':
            eligible.add(build.get('input_sha256'))
        note=verdict['status']
        if verdict.get('reason'):
            note+=': '+verdict['reason']
        note+='; episode='+str(path.parent.relative_to(run))
        if not current_protocol(trial):
            note+='; historical protocol='+str(trial.get('protocol',trial.get('budget_seconds')))
        actual=trial.get('answer_ready_seconds',trial.get('flow_ended_seconds',trial.get('seconds','')))
        if actual=='' and 'recovery_seconds' in trial:
            actual=trial['recovery_seconds']
            note+='; model time only; full workflow timing unavailable'
        record={'circuit':published.get(build.get('input_sha256'),sample.name),
                'recovery_seconds':round(actual,3) if isinstance(actual,(int,float)) else '',
                'submit_seconds':round(verdict['first_accepted_seconds'],3) if 'first_accepted_seconds' in verdict else '',
                'cost':'','original_cost':cost(sample/'evaluator/reference.v'),'notes':note}
        if current_protocol(trial):
            if trial.get('model_ended_seconds') is not None:
                record['notes']+=f"; model_end={trial['model_ended_seconds']:.3f}s"
            if 'answer_ready_seconds' in trial:
                record['notes']+=f"; answer_ready={trial['answer_ready_seconds']:.3f}s"
            for attempt in trial.get('attempts',[]):
                start,end=attempt['started_seconds'],attempt.get('ended_seconds')
                if end is not None:
                    record['notes']+=(f"; attempt{attempt['index']}={start:.3f}..{end:.3f}s "
                                      f"({attempt.get('termination')}; {end-start:.3f}s)")
                    if attempt.get('stop_reason'):
                        record['notes']+='; API='+attempt['stop_reason']
            if trial.get('usage_complete') is False:
                record['notes']+='; token usage incomplete'
        selected=verdict.get('accepted_sha256')
        if not selected and trial.get('candidates'):
            selected=trial['candidates'][-1]['sha256']
        if selected:
            candidate=path.parent/'candidates'/(selected+'.sv')
            record['cost']=cost(candidate)
            evaluation=path.parent/'evaluation'/selected/'result.json'
            result=json.loads(evaluation.read_text()) if evaluation.is_file() else {}
            formal=result.get('formal',{})
            mode=screening_verdict(formal)
            label=('正式等价' if mode=='proved_equivalent' else
                   '300秒无反例、未证明等价' if mode=='no_counterexample_300s_unproved' else
                   '已被反例否定' if formal.get('status')=='different' else
                   '检查错误/候选解析失败' if formal.get('status')=='error' else
                   '验证未通过' if formal else '未验证')
            record['notes']+='; '+label
            if formal.get('timed_out'):
                record['notes']+='; 验证超时'+('（求解尚未开始）' if not formal.get('proof_started') else '')
            abstraction=result.get('abstraction',{})
            if abstraction:
                record['notes']+='; 功能抽象='+abstraction.get('status','unknown')
                if any(word in str(abstraction.get('reason','')).lower() for word in ('timed out','timeout')):
                    record['notes']+='（超时）'
            if not verdict.get('accepted_sha256'):
                record['notes']+='; 未合格候选cost'
        records.append((sample.name,trial.get('started_utc',''),record))
    if prune_invalid:
        removed = prune_invalid_exports(data, ineligible, eligible)
        for name, _, record in records:
            if record['circuit'] in removed:
                record['circuit'] = name
    output.parent.mkdir(parents=True,exist_ok=True)
    temporary=output.with_name(f'.{output.name}.{os.getpid()}.tmp')
    with temporary.open('w',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=['circuit','recovery_seconds','submit_seconds','cost','original_cost','notes'])
        writer.writeheader()
        writer.writerows(row for _,_,row in sorted(records,key=lambda x:(x[0],x[1])))
    temporary.replace(output)
    return output
