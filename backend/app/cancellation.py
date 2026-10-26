"""Cooperative cancellation for code that runs inside a job but cannot see the job's context,
such as the SP-API client waiting for a shared rate-limit slot.

The job runner binds the run's check (stop requested, watchdog timeout, lock lost - see
LockHeartbeat.check) while the job function runs. Long waits call check() so the wait ends
with that exception instead of sleeping on. Outside a job nothing is bound and check() is a no-op.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_current: ContextVar[Callable[[], None] | None] = ContextVar("fba_cancellation_check",
                                                             default=None)


def active() -> bool:
    return _current.get() is not None


def check() -> None:
    """Raise if the surrounding job must stop; no-op outside a job."""
    fn = _current.get()
    if fn is not None:
        fn()


@contextmanager
def bound(fn: Callable[[], None]) -> Iterator[None]:
    token = _current.set(fn)
    try:
        yield
    finally:
        _current.reset(token)
