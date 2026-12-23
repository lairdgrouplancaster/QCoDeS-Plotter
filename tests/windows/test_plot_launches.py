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
