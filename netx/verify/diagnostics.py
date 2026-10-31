"""Bounded observations of proof attempts; never an admission decision."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import time

_CURRENT = ContextVar('netx_proof_trace', default=None)
MAX_ATTEMPTS = 64


def emit(kind, **fields):
    trace = _CURRENT.get()
    row = dict(kind=kind, scope=list(trace['scope']) if trace else [], **fields)
    if trace is not None:
        if len(trace['attempts']) < MAX_ATTEMPTS:
            trace['attempts'].append(row)
        else:
            trace['omitted_attempts'] += 1
    return row


@contextmanager
def stage(name, budget_seconds=None):
    trace = _CURRENT.get()
    row = emit('stage', stage=name, status='unknown', budget_seconds=budget_seconds)
    started = time.monotonic()
    if trace is not None:
        trace['scope'].append(name)
    try:
        yield row
    except Exception as exc:
        row.update(status='error', reason=f'{type(exc).__name__}: {exc}'[:500])
        raise
    finally:
        row['seconds'] = time.monotonic() - started
        if trace is not None:
            trace['scope'].pop()


def traced(function):
    """Attach an isolated trace to a returned CecResult, including nested calls."""
    @wraps(function)
    def call(*args, **kwargs):
        trace = {'attempts': [], 'omitted_attempts': 0, 'scope': []}
        token = _CURRENT.set(trace)
        try:
            result = function(*args, **kwargs)
        finally:
            _CURRENT.reset(token)
        result.proof_diagnostics = {
            'attempts': trace['attempts'], 'omitted_attempts': trace['omitted_attempts'],
            'attempt_limit': MAX_ATTEMPTS,
            'scope': 'observed attempts for this check; nested times overlap and must not be summed; backend reports are not the final verdict',
            'budget_scope': 'requested limits apply per backend or stage, not to the sum; preprocessing may use separate limits; the outer worker/case deadline still applies',
        }
        return result
    return call
