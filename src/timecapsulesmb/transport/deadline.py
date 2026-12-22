"""Transport limits shared by nested synchronous calls in a bounded operation.

The owner supplies its remaining time, so nested reads and retries use its
clock. Context-local scope keeps unrelated commands and Doctor independent.

A limit covers the work it was set for. Finding out why that work failed runs
outside() it, with the timeouts its own steps have: a failure that used up the
time would otherwise be the one nobody can explain. And it stops work, it does
not void it: an answer that came in is used, however late.
"""
from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar


class Expired(Exception):
    """No time remains to start another step of the current phase."""


class _Limit:
    """An owner's remaining time, within the limit it was set in. `uncounted`:
    what was spent outside() it."""

    def __init__(self, remaining: Callable[[], float], outer: _Limit | None) -> None:
        self.owner, self.outer, self.uncounted = remaining, outer, 0.0

    def left(self) -> float:
        own = self.owner() + self.uncounted
        return own if self.outer is None else min(own, self.outer.left())


_limit: ContextVar[_Limit | None] = ContextVar("limit", default=None)


@contextmanager
def limit(remaining: Callable[[], float]) -> Iterator[None]:
    token = _limit.set(_Limit(remaining, _limit.get()))
    try:
        yield
    finally:
        _limit.reset(token)


@contextmanager
def outside() -> Iterator[None]:
    """No limit applies in here, and the innermost is not charged for it."""
    current = _limit.get()
    before = current.owner() if current is not None else 0.0
    token = _limit.set(None)
    try:
        yield
    finally:
        _limit.reset(token)
        if current is not None:
            current.uncounted += before - current.owner()


def bounded() -> bool:
    return _limit.get() is not None


def cap(seconds: float | None) -> float | None:
    current = _limit.get()
    if current is None:
        return seconds
    left = current.left()
    if left <= 0:
        raise Expired
    return left if seconds is None else min(seconds, left)


def sleep(seconds: float, pause: Callable[[float], None] = time.sleep) -> None:
    pause(cap(seconds))
    cap(None)
