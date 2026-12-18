"""Generation fences, guarded startup and quiet cleanup shared by controllers."""

import pytest

from qplot.windows import _fenced_work as fenced_work
from qplot.windows._fenced_work import (
    DeferredCompletion,
    WorkFence,
    cancel_quietly,
    quietly,
    run_startup,
)

pytestmark = pytest.mark.pure


class Worker:
    def __init__(self, error=None):
        self.cancelled = 0
        self.error = error

    def cancel(self):
        self.cancelled += 1
        if self.error is not None:
            raise self.error


def test_advancing_the_fence_rejects_a_stale_token():
    fence = WorkFence()
    token = fence.advance()
    assert fence.current(token)
    assert fence.advance() == token + 1
    assert not fence.current(token)
    assert fence.current(fence.generation)


def _startup(fence, token, calls, steps):
    worker = Worker()

    def abandon():
        calls.append("abandon")
        worker.cancel()

    started = run_startup(
        steps,
        current=lambda: fence.current(token),
        abandon=abandon,
        failed=lambda error: calls.append(("failed", str(error))),
    )
    return started, worker


def test_completed_startup_runs_every_step_without_abandoning():
    fence = WorkFence()
    token = fence.advance()
    calls = []
    started, worker = _startup(fence, token, calls, [
        lambda: calls.append("create"), lambda: calls.append("submit"),
    ])
    assert started
    assert calls == ["create", "submit"]
    assert worker.cancelled == 0


def test_superseded_startup_stops_and_cancels_exactly_once():
    fence = WorkFence()
    token = fence.advance()
    calls = []

    def create():
        calls.append("create")
        fence.advance()

    started, worker = _startup(fence, token, calls, [
        create, lambda: calls.append("connect"), lambda: calls.append("submit"),
    ])
    assert not started
    assert calls == ["create", "abandon"]
    assert worker.cancelled == 1


def test_nested_invalidation_during_a_host_callback_fences_later_steps():
    fence = WorkFence()
    token = fence.advance()
    calls = []

    def connect():
        calls.append("connect")
        # A nested event replaces this work and then starts another job.
        fence.advance()
        nested_token = fence.advance()
        assert fence.current(nested_token)

    started, worker = _startup(fence, token, calls, [
        lambda: calls.append("create"), connect, lambda: calls.append("submit"),
    ])
    assert not started
    assert calls == ["create", "connect", "abandon"]
    assert worker.cancelled == 1


def test_startup_failure_reports_only_while_current():
    fence = WorkFence()
    token = fence.advance()
    calls = []

    def fail():
        raise RuntimeError("submission failed")

    started, worker = _startup(fence, token, calls, [lambda: calls.append("create"), fail])
    assert not started
    assert calls == ["create", "abandon", ("failed", "submission failed")]
    assert worker.cancelled == 1


def test_superseded_startup_failure_abandons_without_reporting():
    fence = WorkFence()
    token = fence.advance()
    calls = []

    def fail():
        fence.advance()
        raise RuntimeError("stale failure")

    started, worker = _startup(fence, token, calls, [fail])
    assert not started
    assert calls == ["abandon"]
    assert worker.cancelled == 1


def test_currency_is_observed_before_abandoning_a_failed_startup():
    fence = WorkFence()
    token = fence.advance()
    calls = []

    def fail():
        raise RuntimeError("connection failed")

    run_startup(
        [fail],
        current=lambda: fence.current(token),
        # Abandoning may itself invalidate the work, as an owner's reset does.
        abandon=fence.advance,
        failed=lambda error: calls.append(str(error)),
    )
    assert calls == ["connection failed"]


def test_cleanup_failures_are_logged_instead_of_raised(monkeypatch):
    logged = []
    monkeypatch.setattr(
        fenced_work, "log_exception",
        lambda context, error, name: logged.append((context, type(error), name)),
    )
    failing = Worker(RuntimeError("cancel failed"))
    cancel_quietly(failing, "Worker cancellation failed", "qplot.tests.fenced")
    cancel_quietly(None, "Worker cancellation failed", "qplot.tests.fenced")
    quietly(lambda: 1 / 0, "Feedback failed", "qplot.tests.fenced")
    quietly(lambda: None, "Unused", "qplot.tests.fenced")
    assert failing.cancelled == 1
    assert logged == [
        ("Worker cancellation failed", RuntimeError, "qplot.tests.fenced"),
        ("Feedback failed", ZeroDivisionError, "qplot.tests.fenced"),
    ]


def test_deferred_completion_is_delivered_once_after_publication():
    deferred = DeferredCompletion()
    delivered = []
    publishing = True

    def finish(result):
        if publishing:
            deferred.hold(result)
            return
        delivered.append(result)

    finish("first")
    finish("duplicate")
    assert deferred.held
    assert delivered == []
    publishing = False
    deferred.release(finish)
    deferred.release(finish)
    assert delivered == ["first"]
    assert not deferred.held


def test_deferred_completion_keeps_none_and_can_be_discarded():
    deferred = DeferredCompletion()
    delivered = []
    deferred.hold(None)
    deferred.release(delivered.append)
    assert delivered == [None]
    deferred.hold("discarded")
    deferred.clear()
    deferred.release(delivered.append)
    assert delivered == [None]


def test_fence_generation_cannot_be_assigned():
    fence = WorkFence()
    fence.advance()
    with pytest.raises(AttributeError):
        fence.generation = 0
    assert fence.generation == 1


def test_work_superseded_during_the_last_step_belongs_to_its_pool():
    fence = WorkFence()
    token = fence.advance()
    calls = []

    def submit():
        calls.append("submit")
        fence.advance()

    started, worker = _startup(fence, token, calls, [lambda: calls.append("create"), submit])
    assert started
    assert calls == ["create", "submit"]
    assert worker.cancelled == 0


def test_first_step_runs_without_a_currency_check():
    fence = WorkFence()
    token = fence.advance()
    fence.advance()
    calls = []
    started, worker = _startup(fence, token, calls, [
        lambda: calls.append("status"), lambda: calls.append("create"),
    ])
    assert not started
    assert calls == ["status", "abandon"]
    assert worker.cancelled == 1


def test_completion_held_during_delivery_is_kept_for_the_next_release():
    deferred = DeferredCompletion()
    delivered = []

    def deliver(result):
        delivered.append(result)
        if result == "first":
            deferred.hold("nested")

    deferred.hold("first")
    deferred.release(deliver)
    assert delivered == ["first"]
    assert deferred.held
    deferred.release(deliver)
    assert delivered == ["first", "nested"]
    assert not deferred.held


@pytest.mark.parametrize("path", ["superseded", "failed"])
def test_abandon_failure_propagates_without_retry(path):
    fence = WorkFence()
    token = fence.advance()
    abandoned = []
    reported = []

    def step():
        if path == "superseded":
            fence.advance()
        else:
            raise RuntimeError("step failed")

    def abandon():
        abandoned.append(True)
        raise ValueError("abandon failed")

    with pytest.raises(ValueError, match="abandon failed"):
        run_startup(
            [step, lambda: reported.append("next")],
            current=lambda: fence.current(token),
            abandon=abandon,
            failed=reported.append,
        )
    assert abandoned == [True]
    assert reported == []
