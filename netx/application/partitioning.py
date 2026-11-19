"""Plan and verify an artifact through authenticated actual-component chunks."""
from __future__ import annotations

import time

from netx.contracts.decomposition import MAX_COMPONENT_CONTEXTS

COMPOSITION_RESERVE_SECONDS = 600.
MAX_PARTITION_PROOF_CALLS = 128


def partition_jobs(plan, digest, decomposition):
    """Validate an untrusted schedule bound to the exact artifact."""
    if (not isinstance(plan,dict) or set(plan)!={'artifact_sha256','components'}
            or plan['artifact_sha256']!=digest):
        raise ValueError('invalid partition plan or artifact SHA mismatch')
    specs = plan['components']
    if not isinstance(specs,list) or not 1<=len(specs)<=16:
        raise ValueError('partition plan requires 1..16 component specifications')
    available = {entry['name'] for entry in decomposition['entries'] if 'component' in entry}
    jobs = []
    seen = set()
    for spec in specs:
        if not isinstance(spec,dict) or set(spec)!={'word','controls','contexts','chunk_size'}:
            raise ValueError('invalid partition component specification')
        word, controls = spec['word'], spec['controls']
        contexts, size = spec['contexts'], spec['chunk_size']
        if (not isinstance(word,str) or word not in available or word in seen
                or not isinstance(controls,list) or not 1<=len(controls)<=14
                or any(not isinstance(name,str) or not 1<=len(name)<=4096 for name in controls)
                or len(set(controls))!=len(controls)):
            raise ValueError('invalid or duplicate partition word or controls')
        if (type(contexts) is not int or not 2<=contexts<=MAX_COMPONENT_CONTEXTS
                or contexts & (contexts-1) or type(size) is not int or not 1<=size<=contexts):
            raise ValueError('partition contexts must be a supported power of two and chunk_size must fit')
        if len(jobs) + (contexts+size-1)//size > 64:
            raise ValueError('partition plan exceeds 64 chunks')
        seen.add(word)
        jobs.extend({'word':word,'controls':controls,'start':start,'count':min(size,contexts-start),
                     'contexts':contexts} for start in range(0,contexts,size))
    return jobs


def prove_partitioned_artifact(app, sid, arguments, jobs, deadline):
    """Prove scheduled ranges and compose their authenticated evidence."""
    attempts, evidence_ids = [], []
    for job in jobs:
        start, count = job['start'], job['count']
        while count:
            if len(attempts)==MAX_PARTITION_PROOF_CALLS:
                return None, attempts, 'partition proof call limit exhausted'
            cap = min(1800., deadline-time.monotonic()-COMPOSITION_RESERVE_SECONDS)
            if cap<1:
                return None, attempts, 'partition budget exhausted before composition reserve'
            scope = {'word':job['word'],'controls':job['controls'],'start':start,'count':count}
            options = dict(scope, verilog=arguments['verilog'], decomposition=arguments['decomposition'],
                           budget_s=cap-.25, allow_prefix=True)
            receipt = app.call({'session_id':sid,'operation':'prove_component_chunk',
                                'arguments':options,'timeout':cap})
            if receipt.get('result',{}).get('omitted'):
                receipt = app.ledger.evidence(receipt['evidence_id'])
            result = receipt['result']
            attempt = {**scope,'evidence_id':receipt['evidence_id'],'seconds':receipt['seconds'],
                       'status':result.get('status',receipt['status']),'reason':receipt.get('reason')}
            attempts.append(attempt)
            proved = result.get('count')
            if not (receipt['status']=='observed' and result.get('status')=='proved'
                    and result.get('complete') is True and result.get('planned')==job['contexts']
                    and result.get('start')==start and type(proved) is int and 0<proved<=count
                    and (proved==count or result.get('requested_count')==count)):
                return None, attempts, 'inconclusive or incomplete independent chunk'
            attempt['proved_count'] = proved
            evidence_ids.append(receipt['evidence_id'])
            start += proved
            count -= proved
    cap = min(1800., deadline-time.monotonic())
    if cap<1:
        return None, attempts, 'partition budget exhausted before composition'
    options = dict(arguments, decomposition_backend='actual_refined', component_proofs=evidence_ids,
                   abc_timeout=cap-.25, arithmetic_timeout=0.)
    receipt = app.call({'session_id':sid,'operation':'check_artifact',
                        'arguments':options,'timeout':cap})
    attempts.append({'operation':'check_artifact','status':receipt['status'],
                     'evidence_id':receipt['evidence_id'],'seconds':receipt['seconds']})
    return receipt, attempts, receipt.get('reason')
