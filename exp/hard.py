"""Adjudicate existing episode evidence and export the minimal hard dataset."""
import csv
import hashlib
import json
from pathlib import Path
import re
import shutil

from benchmarks.dataset.builder import DatasetError, sha256
from benchmarks.dataset.recovery import validate_recovery

HARD_SECONDS = 1800


def decision(sample, episode):
    build = validate_recovery(sample)
    row = json.loads((episode / 'episode.json').read_text())
    if build['status'] != 'qualified':
        return {'status': 'excluded', 'reason': 'gold not proved'}
    if (row.get('model') != 'gpt-6-astra' or row.get('effort') != 'high' or row.get('tools') != 'generic'
            or row.get('budget_seconds', 0) != HARD_SECONDS or not row.get('inputs_unchanged') or row.get('protocol_valid') is False
            or not row.get('service_healthy', row.get('usage_complete')) or not row.get('model_calls')
            or row.get('termination') not in {'completed', 'recovery_timeout'}):
        return {'status': 'excluded', 'reason': 'invalid protocol or service/infrastructure failure'}
    for name, digest in row['input_hashes'].items():
        if sha256(sample / 'agent' / name) != digest:
            raise DatasetError('episode input does not match prepared input')
    accepted, unresolved = [], []
    for item in row['candidates']:
        digest, when = item['sha256'], item['submitted_seconds']
        if sha256(episode / 'candidates' / (digest + '.sv')) != digest:
            raise DatasetError('submitted candidate changed')
        result_path = episode / 'evaluation' / digest / 'result.json'
        if not result_path.exists():
            unresolved.append(when)
            continue
        result = json.loads(result_path.read_text())
        if (result['candidate_sha256'] != digest or result['input_sha256'] != row['input_hashes']['netlist.v']
                or sha256(result_path.parent / 'candidate.sv') != digest):
            raise DatasetError('evaluation belongs to different inputs')
        for key, path in [('cells_sha256', 'agent/cells.v'), ('contract_sha256', 'agent/contract.json'),
                          ('recipe_sha256', 'evaluator/recipe.json')]:
            if result[key] != sha256(sample / path):
                raise DatasetError('evaluation contract changed')
        formal, abstraction = result['formal'], result['abstraction']
        if result.get('success') and formal['status'] == 'equiv' and result.get('review', {}).get('candidate_sha256') == digest:
            accepted.append(when)
        elif abstraction['status'] == 'rejected' or formal['status'] == 'different':
            continue
        elif formal['status'] == 'error' and formal.get('error_kind') == 'invalid_design':
            continue
        else:
            unresolved.append(when)
    first = min(accepted, default=None)
    if first is not None and first <= HARD_SECONDS:
        return {'status': 'easy', 'first_accepted_seconds': first}
    if any(t <= HARD_SECONDS for t in unresolved):
        return {'status': 'unresolved', 'reason': 'early candidate correctness or abstraction not settled',
                'first_accepted_seconds': first}
    if row['recovery_seconds'] < HARD_SECONDS:
        return {'status': 'excluded', 'reason': 'recovery ended before the difficulty threshold'}
    return {'status': 'hard', 'first_accepted_seconds': first}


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


def write_results(run, output=None):
    """One compact table from existing build and episode evidence."""
    from .rtl_cost import file_cost
    run = Path(run)
    output = Path(output) if output else run/'results.csv'
    published = {}
    data = Path(__file__).resolve().parents[1]/'data/benchmarks/hard'
    for path in data.glob('*/*/netlist.v'):
        body = path.read_text().split('// END CONTRACT\n', 1)[-1]
        published[hashlib.sha256(body.encode()).hexdigest()] = str(path.parent.relative_to(data))
    episodes = {}
    for path in (run/'recovery').rglob('episode.json'):
        row = json.loads(path.read_text())
        if row.get('tools') == 'generic' and row.get('budget_seconds', 0) >= HARD_SECONDS:
            episodes.setdefault(row['sample'], []).append((path.parent, row))
    rows = []
    for path in sorted((run/'dataset').glob('*/evaluator/build.json')):
        sample = path.parent.parent
        build = json.loads(path.read_text())
        row = {'circuit': published.get(build.get('input_sha256'), sample.name),
               'recovery_seconds': '', 'submit_seconds': '',
               'cost': '', 'original_cost': '', 'notes': build['status']}
        reason=build.get('reason') or build.get('proof',{}).get('reason')
        if reason and build['status'] not in {'qualified','prepared','building'}:
            row['notes']+=': '+re.sub(r'\s+',' ',str(reason))[:160]
        reference = path.parent/'reference.v'
        if reference.exists():
            try:
                row['original_cost'] = file_cost(reference)['cost']
            except (ValueError, TypeError) as exc:
                row['notes'] += '; original cost: ' + str(exc).splitlines()[0][:120]
        trials = sorted(episodes.get(sample.name, []), key=lambda item: item[1].get('started_utc', ''))
        historical = [(p,r) for p,r in trials if r.get('budget_seconds') != HARD_SECONDS]
        current = [(p,r) for p,r in trials if r.get('budget_seconds') == HARD_SECONDS]
        if current:
            trials = current
        valid = [(p,r) for p,r in trials if r.get('termination') in {'completed','recovery_timeout'}
                 and r.get('service_healthy', False) and r.get('protocol_valid') is not False]
        failed_times=[round(r.get('recovery_seconds',0),3) for _,r in trials
                      if r.get('termination') and not r.get('service_healthy',False)]
        if valid:
            episode, trial = valid[0]
            verdict = decision(sample, episode)
            row['notes'] = verdict['status'] + (': '+verdict['reason'] if verdict.get('reason') else '')
            if trial.get('budget_seconds') != HARD_SECONDS:
                row['notes'] += f"; historical {trial.get('budget_seconds')}s budget, outside current cohort"
            row['recovery_seconds'] = round(trial['recovery_seconds'],3)
            if verdict.get('first_accepted_seconds') is not None:
                row['submit_seconds'] = round(verdict['first_accepted_seconds'],3)
                row['notes'] += '; submit time is the earliest verified upper bound'
            accepted=[]
            for candidate in trial.get('candidates',[]):
                evaluation=episode/'evaluation'/candidate['sha256']/'result.json'
                if evaluation.is_file() and json.loads(evaluation.read_text()).get('success'):
                    accepted.append(candidate)
            selected=(min(accepted,key=lambda c:c['submitted_seconds'])['sha256'] if accepted else
                      trial['candidates'][-1]['sha256'] if trial.get('candidates') else None)
            if accepted and row['submit_seconds']=='':
                row['submit_seconds']=round(min(c['submitted_seconds'] for c in accepted),3)
                row['notes']+='; verified submission upper bound'
            if selected:
                try:
                    row['cost'] = file_cost(episode/'candidates'/(selected+'.sv'))['cost']
                    result_path=episode/'evaluation'/selected/'result.json'
                    evaluated=json.loads(result_path.read_text()) if result_path.exists() else {}
                    if not evaluated.get('success'):
                        row['notes'] += '; cost is for an unaccepted candidate (unresolved or rejected)'
                        if evaluated.get('abstraction',{}).get('status')=='rejected':
                            row['notes'] += '; abstraction rejected: '+evaluated['abstraction'].get('reason','')[:150]
                except (ValueError, TypeError) as exc:
                    row['notes'] += '; cost: '+str(exc).splitlines()[0][:120]
        elif trials:
            row['notes'] = trials[-1][1].get('termination', 'running')
            if failed_times:row['recovery_seconds']=round(sum(failed_times),3)
        if failed_times:
            row['notes'] += '; API failed attempt seconds: '+', '.join(map(str,failed_times))
        if current:
            for directory, old in historical:
                detail = f"; historical {old.get('budget_seconds')}s: recovery={old.get('recovery_seconds',0):.3f}s"
                accepted_old=[]
                for item in old.get('candidates',[]):
                    evaluation=directory/'evaluation'/item['sha256']/'result.json'
                    if evaluation.is_file() and json.loads(evaluation.read_text()).get('success'):
                        accepted_old.append(item)
                if accepted_old:
                    first=min(accepted_old,key=lambda c:c['submitted_seconds'])
                    detail+=f", submit={first['submitted_seconds']:.3f}s"
                    try:
                        detail+=f", cost={file_cost(directory/'candidates'/(first['sha256']+'.sv'))['cost']}"
                    except (ValueError,TypeError):
                        detail+=", cost=unavailable"
                row['notes']+=detail+' (outside current cohort)'

        rows.append(row)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['circuit','recovery_seconds','submit_seconds',
                                'cost','original_cost','notes'])
        writer.writeheader()
        writer.writerows(rows)
    return output
