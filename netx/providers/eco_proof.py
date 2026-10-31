"""Actual scalar ECO artifact proof, shared across synthesis and improvement."""
from pathlib import Path


def prove(case,text,timeout=30.):
    from netx.eco.patch_artifact import verify
    from netx.verify.source_patch import verify as verify_source
    try:
        proof=verify(case,text,timeout)
        if proof['status']=='proved':
            raw=verify_source(Path(case.dir)/'g1.v',Path(case.dir)/'r2.v',text,timeout)
            proof=dict(proof,status=raw['status'],raw_source=raw,
                       method='parsed-graph CEC + independent raw-source Yosys CEC')
        return proof
    except Exception as exc:return {'status':'unknown','reason':f'{type(exc).__name__}: {exc}'[:1500]}
