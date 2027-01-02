"""Fail-closed adapter for replay recipes that need the test's real secured dispatcher."""
from contextlib import contextmanager
from contextvars import ContextVar

_checked = ContextVar("replay_checked_dispatch", default=None)


@contextmanager
def use_checked_dispatch(callback):
    token = _checked.set(callback)
    try:
        yield
    finally:
        _checked.reset(token)


def dispatch(command, db):
    callback = _checked.get()
    if callback is None:
        raise RuntimeError("Replay recipe requires an authorized checked dispatcher")
    return callback(command, db)
