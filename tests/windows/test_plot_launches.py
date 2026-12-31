"""Plot launch ownership across nested Qt events and failed cleanup."""

from types import SimpleNamespace

import pytest
from PyQt6 import QtCore

from qplot.windows._dataset_handle import DatasetKey
from qplot.windows._plot_launches import PlotLaunches


def test_nested_preparation_obeys_original_source_and_close_all(tmp_path):
    path = tmp_path / "identity.db"
    path.write_bytes(b"inert file")
    accepted = DatasetKey(str(path), "run")
    launches = PlotLaunches(QtCore.QObject(), lambda: None)
    outer, inner = object(), object()
    with launches.prepared(accepted, outer):
        with launches.prepared(accepted, inner):
            assert launches.dataset(accepted) is inner
        assert launches.dataset(accepted) is outer
        # A different accepted sidecar baseline cannot supply the same key.
        other = DatasetKey(str(path), "run", sidecar_identities=frozenset({(1, 2)}))
        assert other == accepted
        with launches.prepared(other, inner):
            assert launches.dataset(accepted) is None
        assert launches.dataset(accepted) is outer
        with launches.prepared(accepted, inner):
            launches.cancel()
        assert launches.dataset(accepted) is None
    assert launches.dataset(accepted) is None


def test_failed_source_check_or_cleanup_does_not_strand_other_requests():
    launches = PlotLaunches(QtCore.QObject(), lambda: None)
    cancelled = []
    failures = []

    def request(guid):
        def cancel():
            cancelled.append(guid)
            if guid == "fault":
                raise RuntimeError("cleanup failure")
        return SimpleNamespace(cancel=cancel, done=False)

    def unavailable():
        raise RuntimeError("source unavailable")

    for guid in ("fault", "ok", "unavailable"):
        launches.submit(
            SimpleNamespace(submit_plot_dataset=request), DatasetKey("absent.db", guid),
            current=unavailable if guid == "unavailable" else lambda: True,
            paused=lambda: False, resume=lambda: None, failed=failures.append,
        )
    assert launches.pending == 2
    assert [str(error) for error in failures] == ["source unavailable"]
    assert cancelled == ["unavailable"]
    launches.cancel()
    assert launches.pending == 0
    assert cancelled == ["unavailable", "fault", "ok"]


@pytest.mark.parametrize("during", ["submit", "wait"])
@pytest.mark.parametrize("retired", [False, True])
def test_only_current_metadata_failures_reach_the_window(during, retired):
    parent = QtCore.QObject()
    launches = PlotLaunches(parent, lambda: None)
    failures = []
    current = True

    def interrupt():
        nonlocal current
        current = not retired
        raise RuntimeError("metadata failed")

    def submit(guid):
        if during == "submit":
            interrupt()
        return SimpleNamespace(cancel=lambda: None, done=True, wait=lambda timeout: interrupt())

    launches.submit(
        SimpleNamespace(submit_plot_dataset=submit), DatasetKey("absent.db", "guid"),
        current=lambda: current, paused=lambda: False, resume=lambda: pytest.fail("unexpected publication"),
        failed=failures.append,
    )
    if during == "wait":
        timer, = parent.findChildren(QtCore.QTimer)
        timer.timeout.emit()
        assert not timer.isActive()
    assert launches.pending == 0
    assert [str(error) for error in failures] == ([] if retired else ["metadata failed"])


@pytest.mark.parametrize("fail", [False, True])
def test_close_all_inside_final_source_check_cannot_publish_retired_metadata(fail):
    parent = QtCore.QObject()
    launches = PlotLaunches(parent, lambda: None)
    results = []
    key = DatasetKey("absent.db", "guid")
    ready = SimpleNamespace(done=True, wait=lambda timeout: object(), cancel=lambda: None)

    def current():
        if not launches.pending:
            # The request has just left the queue. A nested Close All still
            # owns this launch, even if the selected source remains current.
            launches.cancel()
            if fail:
                raise RuntimeError("source closed")
        return True

    launches.submit(
        SimpleNamespace(submit_plot_dataset=lambda guid: ready), key,
        current=current, paused=lambda: False,
        resume=lambda: results.append("opened"), failed=results.append,
    )
    timer, = parent.findChildren(QtCore.QTimer)
    timer.timeout.emit()
    timer.timeout.emit()
    assert not timer.isActive()
    assert launches.pending == 0
    assert launches.generation == 1
    assert results == []


@pytest.mark.parametrize("raise_after_delete", [False, True])
def test_close_during_request_check_cancels_once_and_leaves_nested_launch_pending(qapplication, raise_after_delete):
    parent = QtCore.QObject()
    launches = PlotLaunches(parent, lambda: None)
    results = []
    cancellations = []

    def start(guid, current):
        request = SimpleNamespace(
            done=True, wait=lambda timeout: object(), cancel=lambda: cancellations.append(guid),
        )
        launches.submit(
            SimpleNamespace(submit_plot_dataset=lambda guid: request), DatasetKey("absent.db", guid),
            current=current, paused=lambda: False,
            resume=lambda: results.append(guid), failed=results.append,
        )

    def replace():
        launches.cancel()
        start("new", lambda: True)
        if raise_after_delete:
            qapplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            raise RuntimeError("the old timer has already been destroyed")
        return False

    start("old", replace)
    assert cancellations == ["old"]
    assert launches.pending == 1
    for timer in parent.findChildren(QtCore.QTimer):
        timer.timeout.emit()
    assert results == ["new"]
    assert launches.pending == 0


def test_cancel_during_failure_check_suppresses_old_error():
    launches = PlotLaunches(QtCore.QObject(), lambda: None)
    failures = []

    def submit(guid):
        raise RuntimeError("submission failed")

    def current():
        launches.cancel()
        raise RuntimeError("selection retired")

    launches.submit(
        SimpleNamespace(submit_plot_dataset=submit), DatasetKey("absent.db", "guid"),
        current=current, paused=lambda: False, resume=lambda: pytest.fail("unexpected result"),
        failed=failures.append,
    )
    assert launches.generation == 1
    assert not launches.pending
    assert failures == []
