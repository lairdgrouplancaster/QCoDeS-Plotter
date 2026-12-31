"""Faults and nested callbacks must leave one explicit plot owner."""

import os
from itertools import permutations
from types import SimpleNamespace

import pytest

from qplot.windows._plot_refresh_controller import (
    PlotRefreshController,
    PlotRefreshRequest,
)


class Worker:
    def __init__(self):
        self.running = True
        self.cancelled = 0
        self.on_cancel = lambda: None

    def is_cancelled(self):
        return self.cancelled > 0

    def cancel(self):
        self.cancelled += 1
        self.on_cancel()


class Host:
    def __init__(self):
        self.hooks = {}
        self.workers = []
        self.registered = set()
        self.connections = []
        self.submitted = []
        self.publications = []
        self.failures = []
        self.settlements = []
        self.notifications = 0
        self.callbacks = []
        self.refreshes = []
        self.messages = []
        self.errors = []
        self.allowed = True
        self.required = True

    @property
    def has_pending_workers(self):
        return bool(self.registered)

    def step(self, name):
        self.hooks.get(name, lambda: None)()

    def create_worker(self, request):
        self.step("create")
        worker = Worker()
        self.workers.append(worker)
        return worker

    def prepare_worker(self, worker):
        self.step("prepare")

    def connect_worker(self, session):
        self.connections.append(session)
        self.registered.add(session.worker)
        self.step("connect")

    def show_loading(self, session, request):
        self.step("loading")

    def submit_worker(self, worker):
        self.step("submit")
        self.submitted.append(worker)

    def release_worker(self, worker):
        worker.running = False
        self.registered.discard(worker)
        self.step("release")

    def can_refresh(self):
        self.step("allowed")
        return self.allowed

    def refresh_required(self):
        self.step("required")
        return self.required

    def refresh(self, force):
        self.refreshes.append(force)

    def schedule(self, callback):
        self.callbacks.append(callback)

    def publish(self, worker, finished):
        self.publications.append((worker, finished))
        self.step("publish")

    def failed(self, error, *, startup):
        self.failures.append((error, startup))
        self.step("failed")

    def settled(self, session):
        self.settlements.append(session)
        self.step("settled")

    def end_wait(self, session):
        self.notifications += 1

    def status(self, worker, message):
        self.messages.append((worker, message))

    def error(self, worker, error):
        self.errors.append((worker, error))


@pytest.fixture
def job():
    host = Host()
    controller = PlotRefreshController(host)
    return SimpleNamespace(host=host, controller=controller, start=lambda: controller.start(PlotRefreshRequest(())))


def fail():
    raise RuntimeError("injected fault")


def test_request_keeps_the_admitted_viewport_through_nested_callbacks(job):
    bounds = {"x": (1., 4.)}
    request = PlotRefreshRequest((), heatmap_axis_ranges=bounds)
    job.host.hooks["create"] = bounds.clear
    assert job.controller.start(request)
    assert request.heatmap_axis_ranges == {"x": (1., 4.)}
    accepted = job.controller.request
    assert accepted is request
    with pytest.raises(TypeError):
        accepted.heatmap_axis_ranges["x"] = (3., 8.)
    job.controller.finish(job.host.connections[-1], True)
    assert job.controller.request is accepted


@pytest.mark.parametrize("during_callback", ["cancel", "replace", "stop_read"])
def test_only_a_current_publication_can_start_a_refinement(job, during_callback):
    controller = job.controller
    assert job.start()
    worker = controller.worker
    generation = controller.generation
    observations = []

    def observe():
        observations.append(controller.can_refine(worker, generation))

    def interrupt():
        observe()
        if during_callback == "cancel":
            controller.cancel()
        elif during_callback == "replace":
            job.start()
        else:
            controller.request_cancel(worker)
        observe()

    observe()
    job.host.hooks["publish"] = interrupt
    controller.finish(job.host.connections[-1], True)
    observe()
    assert observations == [False, True, False, False]
    assert not job.host.failures


def test_stale_source_warning_requires_a_current_display_commit(job):
    controller = job.controller
    assert job.start()
    failed = job.host.connections[-1]
    controller.finish(failed, False)
    assert controller.update_failed and controller.allows_refresh(automatic=True)
    assert job.start()
    skipped = job.host.connections[-1]
    controller.finish(skipped, True)  # Worker finished, display skipped.
    assert controller.update_failed
    assert job.start()
    controller.record_display_outcome(skipped.worker, committed=True)
    assert controller.update_failed
    current = job.host.connections[-1]
    job.host.hooks["publish"] = lambda: controller.record_display_outcome(current.worker, committed=True)
    controller.finish(current, True)
    assert not controller.update_failed


@pytest.mark.parametrize("stage", ["create", "prepare", "connect", "loading", "submit"])
def test_failed_start_retires_registration_and_allows_retry(job, stage):
    job.host.hooks[stage] = fail
    assert not job.start()
    failed = job.host.settlements[-1]
    assert not job.controller.busy
    assert not job.host.registered
    assert len(job.host.failures) == 1
    if failed.worker is not None:
        assert failed.worker.cancelled == 1
        assert not failed.worker.running
    job.host.hooks.clear()
    assert job.start()
    current = job.host.connections[-1]
    job.controller.finish(failed, True)
    job.controller.status(failed, "late status")
    job.controller.error(failed, RuntimeError("late error"))
    assert job.controller.owns(current)
    assert job.controller.busy
    assert job.host.publications == job.host.messages == job.host.errors == []
    assert job.host.registered == {current.worker}


@pytest.mark.parametrize("stage", ["create", "prepare", "connect", "loading", "submit"])
def test_failed_start_stays_stopped_until_the_next_start(job, stage):
    # The window's monitor reads this state while the failure settles.
    observed = []
    job.host.hooks[stage] = fail
    job.host.hooks["settled"] = lambda: observed.append(job.controller.retry_required)
    assert not job.controller.retry_required
    assert not job.start()
    assert job.controller.retry_required
    assert observed == [True]
    job.host.hooks.clear()
    assert job.start()
    assert not job.controller.retry_required


@pytest.mark.parametrize("stage", ["create", "prepare", "connect", "loading"])
def test_cancellation_during_startup_never_submits(job, stage):
    job.host.hooks[stage] = job.controller.cancel
    assert not job.start()
    assert not job.host.submitted
    assert not job.host.registered
    assert not job.controller.busy
    assert job.host.workers[0].cancelled == 1


@pytest.mark.parametrize("stage", ["create", "prepare", "connect", "loading", "submit"])
def test_reentrant_start_cannot_be_cleared_by_outer_start(job, stage):
    def replace():
        job.host.hooks.pop(stage)
        assert job.start()

    job.host.hooks[stage] = replace
    assert not job.start()
    current = job.host.connections[-1]
    assert job.controller.accepts(current)
    assert current.worker.cancelled == 0
    assert current.worker in job.host.registered
    assert not job.host.failures


@pytest.mark.parametrize("fail_start", [False, True])
def test_synchronous_settlement_blocks_retirement_until_start_returns(job, fail_start):
    observed = []
    job.host.hooks["submit"] = fail if fail_start else lambda: job.controller.finish(job.host.connections[-1], True)
    job.host.hooks["settled"] = lambda: observed.append(job.controller.blocks_retirement)
    assert job.start() is not fail_start
    assert observed == [True]
    assert not job.controller.blocks_retirement


def test_synchronous_completion_waits_until_submission_returns(job):
    def complete():
        job.controller.finish(job.host.connections[-1], True)
        assert not job.host.publications

    job.host.hooks["submit"] = complete
    assert job.start()
    assert job.host.publications == [(job.controller.worker, True)]
    assert not job.controller.busy
    assert not job.host.registered


def test_submission_failure_overrides_early_completion(job):
    def complete_then_fail():
        job.controller.finish(job.host.connections[-1], True)
        fail()

    job.host.hooks["submit"] = complete_then_fail
    assert not job.start()
    assert not job.host.publications
    assert not job.controller.busy
    assert len(job.host.failures) == 1


def test_duplicate_completion_and_late_messages_do_not_republish(job):
    assert job.start()
    session = job.host.connections[-1]
    job.host.hooks["publish"] = lambda: job.controller.finish(session, True)
    job.controller.finish(session, True)
    job.controller.finish(session, True)
    job.controller.status(session, "late")
    job.controller.error(session, RuntimeError("late"))
    assert job.host.publications == [(session.worker, True)]
    assert len(job.host.settlements) == 1
    assert job.host.messages == job.host.errors == []


_ORDERS = list(permutations(range(4 if "QPLOT_STRESS_SEED" in os.environ else 2)))


@pytest.mark.parametrize("order", _ORDERS, ids=lambda order: "-".join(map(str, order)))
def test_superseded_completion_cannot_replace_a_newer_presentation(job, order):
    sessions = []
    for _ in order:
        assert job.start()
        sessions.append(job.host.connections[-1])
    current = sessions[-1]
    assert all(previous.worker.cancelled == 1 for previous in sessions[:-1])
    published = False
    for index in order:
        job.controller.finish(sessions[index], True)
        published |= sessions[index] is current
        assert job.host.publications == ([(current.worker, True)] if published else []), order
        assert job.controller.busy == (not published), order
    assert job.host.settlements == [current]
    assert not job.host.registered
    assert job.controller.owns(current)


def test_queued_refresh_waits_through_concrete_rendering(job):
    assert job.start()
    session = job.host.connections[-1]
    job.controller.queue(force=True)

    def publish():
        session.worker.running = False
        job.controller.run_pending()
        assert job.controller.busy
        assert not job.host.refreshes

    job.host.hooks["publish"] = publish
    job.controller.finish(session, True)
    assert len(job.host.callbacks) == 1
    job.host.callbacks.pop()()
    assert job.host.refreshes == [True]


@pytest.mark.parametrize("stage", ["publish", "settled"])
def test_old_finalisation_does_not_clear_replacement(job, stage):
    assert job.start()
    old = job.host.connections[-1]
    job.host.hooks[stage] = job.start
    job.controller.finish(old, True)
    assert not job.controller.owns(old)
    assert job.controller.busy
    assert job.controller.worker.running
    assert job.controller.worker.cancelled == 0
    assert job.host.registered == {job.controller.worker}
    assert job.host.notifications == 0
    del job.host.hooks[stage]
    job.controller.finish(job.host.connections[-1], True)
    assert job.host.notifications == 1


def test_publication_failure_releases_worker_and_preserves_retry(job):
    assert job.start()
    job.controller.queue(force=True)
    job.host.hooks["publish"] = fail
    job.controller.finish(job.host.connections[-1], True)
    assert job.host.failures[0][1] is False
    assert job.controller.retry_required
    assert not job.controller.busy
    assert not job.host.registered
    job.host.callbacks.pop()()
    assert job.host.refreshes == [True]


@pytest.mark.parametrize("stage", ["create", "publish"])
@pytest.mark.parametrize("force", [False, True])
def test_automatic_retry_cannot_displace_failed_job_or_pending_force(job, stage, force):
    controller = job.controller
    controller.queue(force=force)
    controller.queue()
    job.host.hooks[stage] = fail
    if job.start():
        controller.finish(job.host.connections[-1], True)
    assert controller.retry_required
    failed = job.host.settlements[-1]
    job.host.hooks.clear()
    workers = list(job.host.workers)
    assert not controller.start(PlotRefreshRequest((), automatic=True))
    assert controller.owns(failed) and controller.generation == failed.generation
    assert job.host.workers == workers
    for callback in job.host.callbacks:
        callback()
    assert job.host.refreshes == ([True] if force else [])
    assert controller.pending is None
    assert controller.retry_required
    assert job.start()
    assert not controller.retry_required


def test_cancel_fences_callbacks_before_worker_cancellation(job):
    assert job.start()
    session = job.host.connections[-1]
    session.worker.on_cancel = lambda: job.controller.finish(session, True)
    job.controller.queue(force=True)
    job.controller.schedule_pending()
    callback = job.host.callbacks.pop()
    job.controller.cancel()
    assert not job.controller.busy
    assert job.controller.pending is None
    assert job.host.publications == []
    callback()
    assert job.host.refreshes == []


def test_old_queued_callback_cannot_consume_new_request(job):
    job.controller.queue(force=True)
    job.controller.schedule_pending()
    old = job.host.callbacks.pop()
    job.controller.cancel()
    job.controller.queue(force=True)
    job.controller.schedule_pending()
    new = job.host.callbacks.pop()
    old()
    assert job.host.refreshes == []
    new()
    assert job.host.refreshes == [True]


@pytest.mark.parametrize("force", [False, True])
def test_coalescing_preserves_force_but_drops_completed_automatic_work(job, force):
    job.controller.queue(force=force)
    job.controller.queue()
    job.host.required = False
    job.controller.run_pending()
    assert job.host.refreshes == ([True] if force else [])


@pytest.mark.parametrize("stage", ["allowed", "required"])
def test_nested_cancellation_cannot_revive_queued_refresh(job, stage):
    job.controller.queue()
    job.host.hooks[stage] = job.controller.cancel
    job.controller.run_pending()
    assert not job.host.refreshes


def test_cancel_failure_still_invalidates_and_allows_retry(job):
    assert job.start()
    job.controller.worker.on_cancel = fail
    job.controller.cancel()
    assert not job.controller.busy
    assert job.start()


def test_cleanup_failure_does_not_leave_active_job(job):
    assert job.start()
    job.host.hooks["release"] = fail
    job.controller.finish(job.host.connections[-1], True)
    assert not job.controller.busy
    assert len(job.host.settlements) == 1


def test_changed_source_rejects_completion_without_publishing(job):
    assert job.start()
    job.host.allowed = False
    job.controller.finish(job.host.connections[-1], True)
    assert not job.host.publications
    assert not job.host.registered
    assert not job.controller.busy


def test_forgetting_cancelled_worker_does_not_discard_reentrant_replacement(job):
    assert job.start()
    previous = job.host.connections[-1]
    previous.worker.on_cancel = job.start
    job.controller.forget_worker()
    assert not job.controller.owns(previous)
    assert job.controller.busy


def test_queued_request_yields_without_reposting_while_worker_is_busy(job):
    assert job.start()
    job.controller.queue(force=True)
    job.controller.schedule_pending()
    job.host.callbacks.pop()()
    assert job.host.refreshes == job.host.callbacks == []
    assert job.controller.pending is True
    job.controller.finish(job.host.connections[-1], True)
    job.host.callbacks.pop()()
    assert job.host.refreshes == [True]


def test_cancellation_is_idempotent_for_worker_and_waiters(job):
    assert job.start()
    worker = job.controller.worker
    job.controller.cancel()
    job.controller.cancel()
    assert worker.cancelled == 1
    assert job.host.notifications == 1


@pytest.mark.parametrize("stage", ["failed", "settled"])
def test_feedback_failure_does_not_escape_startup_or_prevent_retry(job, stage):
    job.host.hooks.update(create=fail, **{stage: fail})
    assert not job.start()
    assert not job.controller.busy
    job.host.hooks.clear()
    assert job.start()


def test_cancelled_read_cannot_release_a_pending_refresh_before_its_callback(job):
    assert job.start()
    previous = job.host.connections[-1]
    job.controller.queue(force=True)
    # A cancelled reader can finish on its own thread before the Qt callback.
    previous.worker.running = False
    job.controller.run_pending()
    assert job.controller.busy
    assert job.host.refreshes == []
    job.controller.finish(previous, False)
    job.host.callbacks.pop()()
    assert job.host.refreshes == [True]


@pytest.mark.parametrize("cancel", [False, True])
def test_obsolete_completion_retires_the_worker_exactly_once(job, cancel):
    assert job.start()
    old = job.host.connections[-1]
    releases = []
    job.host.hooks["release"] = lambda: releases.append(True)
    if cancel:
        job.controller.cancel()
    assert job.start()
    job.controller.finish(old, False)
    job.controller.finish(old, False)
    assert not old.worker.running
    assert releases == [True]
    assert job.controller.busy
    assert job.host.registered == {job.controller.worker}


def test_cancel_after_early_completion_still_retires_the_submitted_worker(job):
    def complete_then_cancel():
        job.controller.finish(job.host.connections[-1], True)
        job.controller.cancel()

    job.host.hooks["submit"] = complete_then_cancel
    assert not job.start()
    assert not job.host.publications
    assert not job.controller.busy
    assert not job.host.registered
    assert not job.controller.worker.running
    assert job.host.notifications == 1


def test_submission_error_inside_publication_cannot_abandon_accepted_result(job):
    assert job.start()
    session = job.host.connections[-1]
    job.host.hooks["publish"] = lambda: job.controller.submission_failed(session, RuntimeError())
    job.controller.finish(session, True)
    assert job.host.publications == [(session.worker, True)]
    assert job.host.settlements == [session]
    assert not job.host.failures
    assert not job.controller.retry_required


def test_cancellation_blocks_retirement_until_startup_or_registered_work_finishes(job):
    observed = []

    def cancel_during_creation():
        job.controller.cancel()
        observed.append(job.controller.blocks_retirement)

    job.host.hooks["create"] = cancel_during_creation
    assert not job.start()
    assert observed == [True]
    assert not job.controller.blocks_retirement
    job.host.hooks.clear()
    assert job.start()
    submitted = job.host.connections[-1]
    job.controller.cancel()
    assert not job.controller.busy
    assert job.controller.blocks_retirement
    job.controller.finish(submitted, False)
    assert not job.controller.blocks_retirement


@pytest.mark.parametrize("stage", ["release", "failed", "publish"])
@pytest.mark.parametrize("forget", [False, True])
def test_cancellation_during_completion_releases_waiter_once(job, stage, forget):
    assert job.start()
    session = job.host.connections[-1]
    job.host.hooks[stage] = job.controller.forget_worker if forget else job.controller.cancel
    if stage == "failed":
        job.controller.submission_failed(session, RuntimeError("pool rejected worker"))
    else:
        job.controller.finish(session, True)
    assert job.host.notifications == 1
    assert not job.host.settlements
    assert not job.controller.busy
    assert not job.host.registered


def test_nested_replacement_and_close_release_only_the_replacement_waiter(job):
    assert job.start()

    def replace_then_close():
        assert job.start()
        job.controller.forget_worker()

    job.host.hooks["settled"] = replace_then_close
    job.controller.finish(job.host.connections[-1], True)
    assert job.host.notifications == 1
    assert job.controller.request is None and job.controller.worker is None
