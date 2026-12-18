"""Generation fences, guarded startup and quiet cleanup for background work.

GUI controllers that own background workers share one mechanism. Starting or
invalidating work advances a generation; each job captures that token, and a
job's startup steps and callbacks proceed only while it is still current.
What a controller does when work is superseded or fails, and how it retries,
coalesces or checks sources, remains that controller's policy.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Generic, Protocol, TypeVar

from qplot.diagnostics import log_exception

T = TypeVar("T")


class Cancellable(Protocol):
    def cancel(self) -> None: ...


class WorkFence:
    """A forward-only generation: advancing it fences every earlier token."""

    __slots__ = ("_generation",)

    def __init__(self) -> None:
        self._generation = 0

    @property
    def generation(self) -> int:
        return self._generation

    def advance(self) -> int:
        self._generation += 1
        return self._generation

    def current(self, token: int) -> bool:
        return token == self._generation


def run_startup(
    steps: Iterable[Callable[[], object]],
    *,
    current: Callable[[], bool],
    abandon: Callable[[], None],
    failed: Callable[[Exception], None],
) -> bool:
    """Run startup steps in order while the work remains current.

    Currency is checked only between steps: the owner has just installed the
    work before the first step, and after the last step (normally submission)
    the work belongs to its pool. Work superseded between two steps is
    abandoned once. A step that raises abandons the work once and reports
    ``failed`` only if the work was still current when the step raised. An
    exception from ``abandon`` propagates. Return whether every step ran.
    """
    try:
        for index, step in enumerate(steps):
            if index and not current():
                break
            step()
        else:
            return True
    except Exception as error:
        still_current = current()
        abandon()
        if still_current:
            failed(error)
        return False
    abandon()
    return False


def quietly(action: Callable[[], object], context: str, logger_name: str) -> None:
    """Run cleanup or feedback, logging rather than propagating its failure."""
    try:
        action()
    except Exception as error:
        log_exception(context, error, logger_name)


def cancel_quietly(worker: Cancellable | None, context: str, logger_name: str) -> None:
    if worker is not None:
        quietly(lambda: worker.cancel(), context, logger_name)


class DeferredCompletion(Generic[T]):
    """Hold the first completion received during startup or publication."""

    __slots__ = ("_held",)

    def __init__(self) -> None:
        self._held: tuple[T] | None = None

    @property
    def held(self) -> bool:
        return self._held is not None

    def hold(self, completion: T) -> None:
        if self._held is None:
            self._held = (completion,)

    def clear(self) -> None:
        self._held = None

    def release(self, deliver: Callable[[T], None]) -> None:
        """Deliver a held completion exactly once."""
        held, self._held = self._held, None
        if held is not None:
            deliver(held[0])
