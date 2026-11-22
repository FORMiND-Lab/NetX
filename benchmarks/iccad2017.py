"""ICCAD 2017 CAD Contest Problem A (resource-aware patch generation) runner and grader.

`run` solves one unit through the ordinary NetX application (task
``eco-weighted``) and writes the contest outputs: ``patch.v`` (module
``patch``) and ``out.v`` (F.v with one ``patch`` instance driving every
target). `grade` checks those files independently of NetX's solver: Yosys
lowers out.v+patch.v and G.v to AIGER and ABC ``cec`` matches outputs by name.
It also recomputes the contest metrics: resource cost (weight sum of the
distinct F signals the patch reads) and patch size (gate count). `compare`
ranks NetX against the organizer's published top-three table with the contest
rules (cost, then patch size, then runtime).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

UNITS = [f'unit{i}' for i in range(1, 21)]
LIMIT = 1800.0
from netx.eco.patch_module import GATES, emit, splice  # noqa: E402  (re-exported)
RANK_SCORES = (10, 7, 5, 4, 3, 2)
YOSYS = os.environ.get('NETX_YOSYS', 'yosys')
ABC = os.environ.get('NETX_ABC', 'yosys-abc')


def weights(unit):
    table = {}
    for line in (Path(unit) / 'weight.txt').read_text().splitlines():
        parts = line.split()
        if len(parts) == 2:
            table[parts[0]] = int(parts[1])
    return table


def targets(unit):
    return sorted(set(re.findall(r'\bt_\d+\b', (Path(unit) / 'F.v').read_text())), key=lambda t: int(t[2:]))


# Public release used for every NetX and Agent run: SHA-256 of F.v, G.v, weight.txt.
REPOSITORY = 'https://github.com/ispras/hdl-benchmarks'
COMMIT = '10c3fb51d0810ce862659211862660dcc270a6af'
FILES = ('F.v', 'G.v', 'weight.txt')
PINNED = {
    'unit1': ('2d916d51127bd7cd183d65a878a12a6b71db895136c1795305038febfb7ae1c7', 'cc6742c9231e299674dc7227482082ee67acce4d616ca48cc4c3b4de908922d7', 'aa464ad78d8d0b9e83962778d5a6c222e3e8a105794824b6d32f2221c10dd474'),
    'unit2': ('5f98f8117b7bc1d222d3a33705e30c374542892d736cf8ad6a80bccbc8379c38', '9577df8ef3dba147e19fc8d645f24e880be5790f60a60bd60f9ebd4a0e8ce07b', '53287b73ed20504f18b599a25e5ab60e87a6feaf9ec97a4cf443241e93ce2599'),
    'unit3': ('29f7ac37930a52a7be225fa4e86918877040f12ad091b53c011a02666bebef84', '1946cd602aae91879d70816905f17fbf4388b83fedc488627f9018b4099a2314', '7952967e5657a5f3228e0deefef36caf96bea7e019235c1edb6c5f746a617f18'),
    'unit4': ('c27d3cc1eb40db3f374e192a4cbd71e11dfd32a330de05cd62edc8ba9f1c0afa', 'e09434d854c976c048adc81608b7131e8acadaf2f3867bcd955e27b989d2073e', 'c8ef3ae17bbf6610283dde8f7dcc576402ffa752aa719993150c4e493ec0a485'),
    'unit5': ('09fa49a5e9f50cdb9c3414993395f3c02b8816b0d4e47a9e26d7c46e9f10aab6', '460f14b77a8674613e6c5dd9defeafdc3826ef85bf403a6c26cfb1c7a84b6967', 'ed7054f9d3c8400690516abfb842591fea63a6cdff422ee36f491a7fa517a181'),
    'unit6': ('865395159da925e25ef8b4ab04db0c435e18f81a0267c52657b83aae34a2015b', 'ff9318b161fcab48047da4b97813e6ca32ff97634bcabe105bfb47dd1157ab7d', '0433a170561a6caacc3649d38c9f3fa6ef51229b2aca1ee081956b913ba58870'),
    'unit7': ('5aff251c8a6a39e9b87a2960c657c8d2a2b0a9bf37279ab4d9f81f3ca0de2af4', '6135f63ed1fded71ddec45504df5f8fd254df284222fa34d8a3b1fd9197abcb0', 'ddbaa29c788e5995eb345551683c77d9d554f82b8e2eca314f695c8492254251'),
    'unit8': ('42ef18c87aecd358cc71141b0c1087bb1390b0b06384d4512ee1957b413c4361', 'fde32aa7ad6004615f3a5ae77e73c48065471ea1fcbe5451e5a1ed56551fa478', 'b0ca4238fa53cece4b9b3dc3b8b322cae82fb247a2a1c03671b09702d3a16d49'),
    'unit9': ('88cdfafa90227ae8566aff651a266d27ef9c74f3119a260b44b82ca1c9f1e03a', '73e203cee82b94d210fee0c8ce172c6d52342a32c28e80fef0a6b01fd9c5ccf4', '36c0df7dfc4ab59644033beabc03412b67f546a13cc684edf2042dfc0f6b461a'),
    'unit10': ('a6ea2bd0295d4d6936db49655d542addbe3875355f831651c81eab515f6df07c', 'fe04de0412c29c561d11f153d7299b07f4a027b7452cd9fa517514d8f305ef81', '4c98c6912fbe81ce7ad31a4c0bf5b9659fcf4046b6d37b5d494d7c0cb7cf02ab'),
    'unit11': ('33311fa22a774c94deb0c2d3ed06f94887c0e20b14f35727b4fc5e0c6e4ffb84', '0f1e216c00b7d8d06f1556f2abfd4a337f5e4d0d65c520cc83b518e25da655c0', '31ec704b402526228dc8d64b8a6aee9997b7368ef643a13c2024fe081c02a95b'),
    'unit12': ('632f959fbca620fe421527f96f9264558d0797a80e1fb15fc2d1f14ac3ece6dc', 'c7343e7ca69700fa1b630391bbe300528de988897871c2dece26e4efc5eac2ba', '3ec5f87b136d80a638eec15e5f32fdd111afaf9810d44a0d7a75104f5e64c715'),
    'unit13': ('be79ed5fa8b36b2f7cc80d1392db46f8b7b34c65bef75f078e535e1b2de50131', '7336f411d9ae62c29db9b6df797605445c96e926e8396964a9ca527d35c065e3', '4d61b2e18130a3cf9eb175cafb85518048bf0c2c2876b99fcc5f02a7799ae44f'),
    'unit14': ('92d814071479310439934a7d7c2133de302eede930d00eb5e1682083aa78a1c9', 'f804733c135548b0216c71019a19974c91569cd39ceedab587c7ee2f4d79a7bf', 'd634b5291bda6469320181f2fae9a8c51c5a83cd16868c6f8aa029558d141f49'),
    'unit15': ('9c518c2eabd9397e5be397911d4719970dbb6f9a71cc1336c731139d6d8ef534', '00f516af69b4cf0dc6920ba02cce822aba1ea60705f04276d227a4619db9dc1e', '224dd5ef98a03347562998264a75328aa59ad0522361c11e6c204b3f4ff79b3c'),
    'unit16': ('e53f35da3c5b538429a6132c6b65c59df8bd7df7b4911a407a77c5430b0e3011', '9966a7ace7d3cbf188d3947b1db50cf6e53686b49a768640535fdaea3fd0f4a7', '09513734aeef5a37aefa5465b4eb339a69ecb39ad1b2ebf218799f9bdaa5d230'),
    'unit17': ('869bb5f4511d4ac2886373337f402d3ab59bd04ad7d8462a0af78c1b497a58a9', 'cd9da59d80b50f226dc6494e1c3ac526106db678ad9f7c5ea3a317d146ed76a2', '975defe9455275c6250800d984085893623f7683c9c92e1d4823366857fbdcd5'),
    'unit18': ('b2bee88fd6d3afea717a72c153f91369a53e7ef5c263cde1ab0e076cf9734701', '2783d5e1ddc8544618e253ae4dbe5676aed5dfc1e53d59d38591026338b96515', '581e294f92ce949384d2a5c007d6396677505a96d42b8cee23b2ff6ce2e962a9'),
    'unit19': ('4f0e1d8b3964e2ea1a615bc64a5de4bd8a0ac6d6578ddbe72d8d390730136f13', 'b2c433d2e6666a57b226b44bb10c6ee5ff52e7e9af9e3dd97e87f991546d5385', '8052d66572ee382300e2eefbe765e4cd9977b9e91372ff01fe43d9edcc4ff8c0'),
    'unit20': ('ccc66c7abd19cca11d22076cd4a4aa2837a600d0e31bad8a4349d26b8251d1f6', 'e66494717623bf94b29ee53918dd2a79b9b870398e210b11a1a31b462f39de63', '231d1e0d435575cfec3557335d9a99aacb54c5b15937bab276b67716883e7107'),
}
FIXTURES = Path(__file__).with_name('iccad17') / 'cases'


def _sha256(path):
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def prepare(source, out=FIXTURES):
    """Copy the pinned units from an hdl-benchmarks checkout (its iccad-2017 directory)."""
    import shutil
    source, out = Path(source), Path(out)
    for unit, digests in PINNED.items():
        for name, digest in zip(FILES, digests):
            if _sha256(source / unit / name) != digest:
                raise ValueError(f'{unit}/{name} differs from the pinned {REPOSITORY} commit')
        (out / unit).mkdir(parents=True, exist_ok=True)
        for name in FILES:
            shutil.copyfile(source / unit / name, out / unit / name)
    return out


def public_case(unit):
    """(directory, provenance row) for a pinned unit, after re-checking its hashes."""
    if unit not in PINNED:
        raise ValueError('unknown ICCAD 2017 unit')
    directory = FIXTURES / unit
    files = {}
    for name, digest in zip(FILES, PINNED[unit]):
        if not (directory / name).is_file():
            raise ValueError('prepare ICCAD 2017 fixtures with python -m benchmarks.iccad2017 prepare')
        if _sha256(directory / name) != digest:
            raise ValueError(f'{unit}/{name} differs from its pinned hash')
        files[name] = {'sha256': digest}
    return directory, {'case': unit, 'repository': REPOSITORY, 'commit': COMMIT, 'files': files}


IDENT = r'(?:\\\S+|[A-Za-z_][A-Za-z0-9_$]*)'


def _strip_comments(text):
    return re.sub(r'//[^\n]*', ' ', re.sub(r'/\*.*?\*/', ' ', text, flags=re.S))


def _tokens(text):
    return re.findall(r'\\\S+|[A-Za-z0-9_$\'.]+|[^\sA-Za-z0-9_$\'.]', text)


def structure(unit, patch_v, out_v):
    """Check the submission's form; returns (support, patch size) or raises ValueError.

    patch.v must be one module `patch` built only from gate primitives.
    out.v must be F.v plus exactly one instance of `patch` whose outputs
    drive every target once, with named port connections to single nets.
    """
    unit = Path(unit)
    body = _strip_comments(patch_v)
    modules = re.findall(r'\bmodule\s+(' + IDENT + r')', body)
    if modules != ['patch']:
        raise ValueError('patch.v must define exactly one module, named patch')
    header = re.match(r'\s*module\s+patch\s*\(([^)]*)\)\s*;(.*)\bendmodule\s*$', body, re.S)
    if not header:
        raise ValueError('patch.v must be a single non-ANSI module patch (...); ... endmodule')
    ports = [x.strip() for x in header.group(1).split(',') if x.strip()]
    direction, gates = {}, 0
    for statement in (s.strip() for s in header.group(2).split(';')):
        if not statement:
            continue
        word = re.match(r'[A-Za-z_][A-Za-z0-9_$]*', statement)
        word = word.group(0) if word else statement[:20]
        if word in ('input', 'output', 'wire'):
            if '[' in statement or '=' in statement:
                raise ValueError('patch.v must use scalar declarations')
            for name in statement[len(word):].split(','):
                name = name.strip()
                if word != 'wire':
                    direction[name] = word
        elif word in GATES:
            gates += 1
        else:
            raise ValueError(f'patch.v may contain only declarations and gate primitives, not {word!r}')
    if set(direction) != set(ports) or len(ports) != len(set(ports)):
        raise ValueError('patch ports must each be declared input or output exactly once')
    f_text = _strip_comments((unit / 'F.v').read_text())
    text = _strip_comments(out_v)
    found = list(re.finditer(r'\bpatch\s+(' + IDENT + r')\s*\((.*?)\)\s*;', text, re.S))
    if len(found) != 1:
        raise ValueError('out.v must contain exactly one instance of patch')
    instance = found[0]
    if _tokens(text[:instance.start()] + text[instance.end():]) != _tokens(f_text):
        raise ValueError('out.v must equal F.v apart from the patch instance')
    connections = {}
    for item in (x.strip() for x in instance.group(2).split(',')):
        m = re.fullmatch(r'\.(' + IDENT + r')\s*\(\s*(' + IDENT + r')\s*\)', item)
        if not m or m.group(1) in connections:
            raise ValueError('patch instance needs one named connection per port to a single net')
        connections[m.group(1)] = m.group(2)
    if set(connections) != set(ports):
        raise ValueError('every patch port must be connected')
    driven = [connections[p] for p in ports if direction[p] == 'output']
    expected = targets(unit)
    if sorted(driven) != sorted(expected):
        raise ValueError('patch outputs must drive each target exactly once and nothing else')
    support = list(dict.fromkeys(connections[p] for p in ports if direction[p] == 'input'))
    if set(support) & set(expected):
        raise ValueError('patch inputs cannot read a target')
    return support, gates


def grade(unit, patch_v, out_v, timeout=600.0):
    """Independent contest grade: form, resource cost, patch size, then whole-design CEC with G."""
    unit = Path(unit)
    try:
        support, gates = structure(unit, patch_v, out_v)
    except ValueError as exc:
        return {'status': 'invalid', 'reason': str(exc)[:1000]}
    table = weights(unit)
    missing = [s for s in support if s not in table]
    cost = sum(table.get(s, 0) for s in support)
    with tempfile.TemporaryDirectory(prefix='netx-iccad17-') as directory:
        root = Path(directory)
        (root / 'patch.v').write_text(patch_v)
        (root / 'out.v').write_text(out_v)
        (root / 'G.v').write_text((unit / 'G.v').read_text())
        lower = lambda files, aig: subprocess.run(
            [YOSYS, '-Q', '-q', '-p', f'read_verilog {files}; hierarchy -check -top top; flatten; proc; '
             f'opt_clean; aigmap; write_aiger -symbols {aig}'],
            cwd=root, capture_output=True, text=True, timeout=timeout)
        a, b = lower('out.v patch.v', 'impl.aig'), lower('G.v', 'gold.aig')
        if a.returncode or b.returncode:
            return {'status': 'invalid', 'reason': (a.stderr + b.stderr)[-1500:]}
        done = subprocess.run([ABC, '-c', 'cec gold.aig impl.aig'], cwd=root, capture_output=True,
                              text=True, timeout=timeout)
    output = done.stdout + done.stderr
    verdict = [line for line in output.splitlines() if 'EQUIVALENT' in line.upper()][-1:] or output.strip().splitlines()[-1:] or ['']
    status = 'equivalent' if 'Networks are equivalent' in output else (
        'not-equivalent' if 'NOT EQUIVALENT' in output.upper() else 'unknown')
    if missing:
        # Nets absent from weight.txt have infinite weight (W:INF): not legal base nodes.
        status = 'illegal-support'
    return {'status': status, 'verdict': verdict[0][:300], 'resource_cost': cost, 'patch_size': gates,
            'support': support, 'unweighted_support': missing}


def run(unit, out, limit=LIMIT, strategy='sequential'):
    from netx.application.service import Investigation
    unit, out = Path(unit).resolve(), Path(out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    app = Investigation(out / 'workspace')
    opened = app.open({'path': str(unit / 'F.v'), 'task': 'eco-weighted', 'golden': str(unit / 'G.v'),
                       'weights': str(unit / 'weight.txt')}, timeout=60)
    left = limit - (time.monotonic() - started) - 60
    # The solver keeps ~3 minutes for its final CEC, the patch minimizer and the grade.
    arguments = {'budget_s': max(1., min(1800., left - 180)), 'strategy': strategy}
    record = app.call({'session_id': opened['session_id'], 'operation': 'solve',
                       'arguments': arguments, 'timeout': max(1., left)})
    if record.get('result', {}).get('omitted'):
        record = app.ledger.evidence(record['evidence_id'])
    seconds = time.monotonic() - started
    report = {'unit': unit.name, 'netx_status': record['status'], 'solver_seconds': round(seconds, 3),
              'evidence_id': record.get('evidence_id'), 'strategy': strategy}
    result = record.get('result', {})
    report['solver'] = {k: result.get(k) for k in ('strategy', 'orders_tried', 'order_costs', 'order',
                                                   'improvement_passes') if k in result}
    if result.get('cec') == 'equiv' and result.get('patches'):
        names = targets(unit)
        patch_v, instance = emit(result['patches'], names)
        out_v = splice((unit / 'F.v').read_text(), instance)
        (out / 'patch.v').write_text(patch_v)
        (out / 'out.v').write_text(out_v)
        report['solver_resource_cost'] = sum(p.get('resource_cost', 0) for p in result['patches'].values())
        report['support_proven_optimal'] = result.get('proven_optimal')
        # The contest times the contestant's program only, so this first,
        # purely evaluative grade is excluded from solver_seconds. The check of
        # the minimized patch decides what is submitted and stays counted.
        g0 = time.monotonic(); report['grade'] = grade(unit, patch_v, out_v); grading = time.monotonic() - g0
        # Same support, fewer gates: keep it only if the independent grade still proves it.
        from netx.eco.patch_minimize import minimize_patch_module
        smaller, report['patch_minimization'] = minimize_patch_module(patch_v)
        if smaller != patch_v and time.monotonic() - started < limit - 30:
            check = grade(unit, smaller, out_v)
            report['patch_minimization']['grade'] = check
            if (check['status'] == 'equivalent' and check['resource_cost'] == report['grade']['resource_cost']
                    and check['patch_size'] < report['grade']['patch_size']):
                patch_v, report['grade'] = smaller, check
                (out / 'patch.v').write_text(patch_v)
        seconds = time.monotonic() - started - grading
        report['solver_seconds'] = round(seconds, 3)
        report['grading_seconds'] = round(grading, 3)
    else:
        report['reason'] = str(result.get('reason') or record.get('reason'))[:1000]
    report['within_limit'] = seconds <= limit
    (out / 'report.json').write_text(json.dumps(report, indent=1))
    return report


def compare(run_dir, official):
    """Rank NetX among the published top three per unit with the contest rules."""
    doc = json.loads(Path(official).read_text())
    rows, total = [], {'netx': 0, **{t: 0 for t in doc['teams']}}
    for k, unit in enumerate(doc['units']):
        path = Path(run_dir) / unit / 'report.json'
        r = json.loads(path.read_text()) if path.exists() else {}
        g = r.get('grade') or {}
        ok = g.get('status') == 'equivalent' and r.get('within_limit')
        entries = [('netx', (g['resource_cost'], g['patch_size'], r['solver_seconds']))] if ok else []
        for team, data in doc['teams'].items():
            if data['cost'][k] is not None:
                entries.append((team, (data['cost'][k], data['patch_size'][k], data['seconds'][k])))
        entries.sort(key=lambda e: e[1])
        scores = {name: (RANK_SCORES[i] if i < len(RANK_SCORES) else 1) for i, (name, _) in enumerate(entries)}
        for name in total:
            total[name] += scores.get(name, 0)
        best = min((e[1][0] for e in entries if e[0] != 'netx'), default=None)
        rows.append({'unit': unit, 'netx_cost': g.get('resource_cost') if ok else None,
                     'netx_patch_size': g.get('patch_size') if ok else None,
                     'netx_seconds': r.get('solver_seconds'), 'netx_valid': bool(ok),
                     'best_top3_cost': best, 'rank_among_top3_and_netx': [e[0] for e in entries],
                     'netx_points': scores.get('netx', 0)})
    return {'scope': 'NetX inserted into the published top-three per-unit table; other teams omitted, so '
                     'points are relative to these four entries, not the official 14-team scores.',
            'points': total, 'rows': rows}


def compare_agents(cohort, official):
    """Rank both arms of a matched Agent cohort with the published top three, per unit.

    `cohort` is a `benchmarks.agent_reverse_cohort --suite eco2017` report. Agent
    runtime is whole-workflow time including model inference, so it only breaks
    ties and is not comparable with the teams' published program runtimes.
    """
    doc = json.loads(Path(official).read_text())
    by_unit = {r['case']: r for r in json.loads(Path(cohort).read_text())['rows']}
    arms = {'netx_agent': 'netx', 'pure_agent': 'pure'}
    total = {**{a: 0 for a in arms}, **{t: 0 for t in doc['teams']}}
    rows = []
    for k, unit in enumerate(doc['units']):
        row = by_unit[unit]
        entries = [(name, (row[arm]['cost'], row[arm]['patch_size'], row[arm]['workflow_seconds']))
                   for name, arm in arms.items() if row[arm]['accepted']]
        for team, data in doc['teams'].items():
            if data['cost'][k] is not None:
                entries.append((team, (data['cost'][k], data['patch_size'][k], data['seconds'][k])))
        entries.sort(key=lambda e: e[1])
        scores = {name: (RANK_SCORES[i] if i < len(RANK_SCORES) else 1) for i, (name, _) in enumerate(entries)}
        for name in total:
            total[name] += scores.get(name, 0)
        rows.append({'unit': unit, 'ranking': [e[0] for e in entries],
                     'best_top3_cost': min((d['cost'][k] for d in doc['teams'].values() if d['cost'][k] is not None),
                                           default=None),
                     **{f'{name}_cost': row[arm]['cost'] for name, arm in arms.items()},
                     **{f'{name}_patch_size': row[arm]['patch_size'] for name, arm in arms.items()},
                     **{f'{name}_points': scores.get(name, 0) for name in arms}})
    return {'scope': 'Both Agent arms inserted into the published top-three table; points are relative '
                     'to these five entries, not the official 14-team scores.',
            'points': total, 'rows': rows}


def regrade(shards, out):
    """Replay the trusted grader on the exact saved files of every Agent trial.

    Writes a parallel shard tree under `out` (plan, summary rows and per-trial
    reports); originals are untouched and each report keeps its
    `original_evaluation`. Only grader-derived fields change.
    """
    import shutil
    out = Path(out)
    for shard in map(Path, shards):
        target = out / shard.name
        target.mkdir(parents=True, exist_ok=False)
        shutil.copyfile(shard / 'plan.json', target / 'plan.json')
        summary = json.loads((shard / 'summary.json').read_text())
        for identifier, report in summary['rows'].items():
            trial = shard / 'trials' / identifier
            unit = identifier.split('-')[2]
            original = report.get('evaluation', {})
            if (trial / 'patch.v').is_file() and (trial / 'out.v').is_file():
                graded = grade(public_case(unit)[0], (trial / 'patch.v').read_text(), (trial / 'out.v').read_text())
                status = {'equivalent': 'proved', 'not-equivalent': 'refuted', 'invalid': 'invalid-artifact',
                          'illegal-support': 'invalid-artifact'}.get(graded['status'], 'unknown')
                evaluation = {**{k: original.get(k) for k in ('artifact_sha256', 'out_sha256')},
                              'status': status, 'proof': graded}
                if status == 'proved':
                    evaluation['cost_audit'] = {'cost': graded['resource_cost'], 'patch_size': graded['patch_size'],
                                                'support': graded['support']}
                grader_states = ('proved', 'refuted', 'invalid-artifact', 'unknown')
                if report.get('policy_violations'):
                    new_status = 'invalid-policy'
                elif status in ('refuted', 'invalid-artifact'):
                    new_status = status
                elif status == 'proved':
                    new_status = 'timeout' if report.get('timed_out') else 'proved'
                else:
                    new_status = 'unknown' if report['status'] in grader_states else report['status']
                report = {**report, 'original_status': report['status'], 'original_evaluation': original,
                          'status': new_status, 'evaluation': evaluation,
                          'cost_audit': evaluation.get('cost_audit', {}),
                          'quality_accepted': new_status == 'proved' and isinstance(
                              evaluation.get('cost_audit', {}).get('cost'), int),
                          'regraded_with': 'benchmarks.iccad2017.grade'}
                summary['rows'][identifier] = report
            (target / 'trials' / identifier).mkdir(parents=True)
            (target / 'trials' / identifier / 'report.json').write_text(json.dumps(report, indent=1))
        (target / 'summary.json').write_text(json.dumps(summary, indent=1))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    g = sub.add_parser('regrade', help='replay the grader on matched Agent shards')
    g.add_argument('shards', nargs='+'); g.add_argument('--out', required=True)
    a = sub.add_parser('compare-agents'); a.add_argument('cohort'); a.add_argument('--out')
    a.add_argument('--official', default=str(Path(__file__).resolve().parents[1]
                                             / 'docs/framework/literature/iccad2017-a-final.json'))
    r = sub.add_parser('run'); r.add_argument('unit'); r.add_argument('--out', required=True)
    r.add_argument('--limit', type=float, default=LIMIT)
    r.add_argument('--strategy', choices=('sequential', 'joint', 'best'), default='sequential')
    c = sub.add_parser('compare'); c.add_argument('run_dir'); c.add_argument('--out')
    c.add_argument('--official', default=str(Path(__file__).resolve().parents[1]
                                             / 'docs/framework/literature/iccad2017-a-final.json'))
    p = sub.add_parser('prepare', help='copy the pinned units for the Agent harness')
    p.add_argument('--source', required=True, help='hdl-benchmarks iccad-2017 directory')
    args = parser.parse_args()
    if args.command == 'prepare':
        print(prepare(args.source))
    elif args.command == 'regrade':
        print(regrade(args.shards, args.out))
    elif args.command == 'compare-agents':
        report = compare_agents(args.cohort, args.official)
        if args.out:
            Path(args.out).write_text(json.dumps(report, indent=1))
        print(json.dumps(report['points']))
    elif args.command == 'run':
        print(json.dumps(run(args.unit, args.out, args.limit, args.strategy), indent=1))
    else:
        report = compare(args.run_dir, args.official)
        if args.out:
            Path(args.out).write_text(json.dumps(report, indent=1))
        print(json.dumps(report['points']))


if __name__ == '__main__':
    main()
