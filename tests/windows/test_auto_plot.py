"""Auto-plot owns requests across refresh and selection, but not sessions."""

from types import SimpleNamespace

import pytest
from PyQt6 import QtCore

from qplot.windows import _auto_plot
from qplot.windows._auto_plot import (
    cancel_auto_plot,
    enqueue_auto_plot,
    update_auto_plot,
)
from qplot.windows._dataset_handle import DatasetKey
from qplot.windows._plot_launches import PlotLaunches
from tests.support.windows.run_selection import seed_run_selection


class Request:
    done = False
    cancelled = False
    error = None

    def cancel(self):
        self.cancelled = True

    def wait(self, timeout):
        assert timeout == 0 and self.done
        if self.error:
            raise self.error
        return self.dataset


class Service:
    closing = closed = False

    def __init__(self):
        self.requests = []

    def submit_plot_dataset(self, guid):
        request = Request()
        request.dataset = SimpleNamespace(guid=guid)
        self.requests.append(request)
        return request


class Window(QtCore.QObject):
    trusted_live = True
    database_load_generation = 0
    auto_plot_queue = None
    shutdown_started = False

    def run_action_allowed(self, *, notify):
        return not self.staging

    def __init__(self):
        super().__init__()
        self.plot_launches = PlotLaunches(self, lambda: None)
        self.staging = False
        self.committed_reader = Service()
        self.checked = True
        self.current = True
        self.metadata = {}
        self.RunList = SimpleNamespace(
            metadata_for_guid=lambda guid: next(
                (row for row in self.metadata.values() if row["guid"] == guid), {},
            ),
            metadata_for_id=lambda run_id: self.metadata.get(run_id, {}),
        )
        self.autoPlotBox = SimpleNamespace(isChecked=lambda: self.checked)
        self.opened = []
        self.statuses = []

    def active_trusted_service_for_instance(self):
        return self.committed_reader

    def _current_dataset_key(self, guid):
        return DatasetKey("synthetic.db", guid)

    def plot_source_current(self, key):
        return self.current

    def openPlot(self, key):
        assert self.plot_launches.dataset(self._current_dataset_key(key)).guid == key
        self.opened.append(key)

    def show_status(self, *args):
        self.statuses.append(args)


@pytest.fixture
def window():
    window = Window()
    yield window
    cancel_auto_plot(window)


def finish_one(window, queue, *, error=None):
    queue.poll()
    request = window.committed_reader.requests[-1]
    request.error = error
    request.done = True
    queue.poll()


def test_batch_exceeds_manual_request_cap_and_survives_refresh_selection(window):
    guids = [f"guid-{index}" for index in range(40)]
    enqueue_auto_plot(window, guids)
    queue = window.auto_plot_queue
    assert any(timer.isActive() for timer in queue.findChildren(QtCore.QTimer))
    for index, guid in enumerate(guids):
        queue.poll()
        assert len(window.committed_reader.requests) == index + 1
        seed_run_selection(window, run_id=index)
        update_auto_plot(window, {index: {"guid": guid}})
        enqueue_auto_plot(window, guids)
        window.committed_reader.requests[-1].done = True
        queue.poll()
    assert window.opened == guids
    enqueue_auto_plot(window, guids)  # Replay, even after a plot was closed.
    queue.poll()
    assert not queue.pending
    assert not any(timer.isActive() for timer in queue.findChildren(QtCore.QTimer))
    assert all(window.plot_launches.dataset(DatasetKey("synthetic.db", guid)) is None for guid in guids)


@pytest.mark.parametrize("invalidate", ["disable", "shutdown", "service", "identity", "close"])
def test_cancellation_discards_pending_and_completed_unpublished_work(window, invalidate):
    enqueue_auto_plot(window, ["one", "two"])
    queue = window.auto_plot_queue
    queue.poll()
    request = window.committed_reader.requests[-1]
    request.done = True  # Completion racing with cancellation cannot publish.
    if invalidate == "disable":
        window.checked = False
    elif invalidate == "shutdown":
        window.shutdown_started = True
    elif invalidate == "service":
        window.committed_reader = Service()
    elif invalidate == "identity":
        window.current = False
    else:
        cancel_auto_plot(window)
    queue.poll()
    assert request.cancelled
    assert not queue.pending
    assert not any(timer.isActive() for timer in queue.findChildren(QtCore.QTimer))
    assert not window.opened


def test_description_retries_are_bounded_and_rearm_only_on_metadata_change(window, monkeypatch):
    now = [0]
    monkeypatch.setattr(_auto_plot, "monotonic", lambda: now[0])
    window.metadata = {1: {"guid": "late", "is_completed": False}}
    enqueue_auto_plot(window, ["late", "ready"])
    queue = window.auto_plot_queue
    finish_one(window, queue, error=ValueError("No description yet"))
    finish_one(window, queue)  # The waiting run does not block others.
    assert window.opened == ["ready"]
    for _ in _auto_plot.RETRY_DELAYS:
        now[0] += 31
        finish_one(window, queue, error=ValueError("No description yet"))
    queue.poll()
    assert queue.waiting_for_metadata
    assert len(window.statuses) == 1
    count = len(window.committed_reader.requests)
    for _ in range(20):
        now[0] += 100
        enqueue_auto_plot(window, ["late"])
        update_auto_plot(window, window.metadata)
        queue.poll()
    assert len(window.committed_reader.requests) == count
    window.metadata[1]["measure_parameters"] = ["signal"]
    update_auto_plot(window, window.metadata)
    finish_one(window, queue)
    assert window.opened == ["ready", "late"]


def test_metadata_change_during_failed_request_is_not_lost(window, monkeypatch):
    monkeypatch.setattr(_auto_plot, "RETRY_DELAYS", ())
    window.metadata = {1: {"guid": "late"}}
    enqueue_auto_plot(window, ["late"])
    queue = window.auto_plot_queue
    queue.poll()
    window.metadata[1]["is_completed"] = True
    update_auto_plot(window, window.metadata)
    window.committed_reader.requests[-1].error = ValueError("older metadata")
    window.committed_reader.requests[-1].done = True
    queue.poll()
    finish_one(window, queue)
    assert window.opened == ["late"]


def test_staged_database_switch_waits_for_commit_or_rollback(window):
    enqueue_auto_plot(window, ["one"])
    queue = window.auto_plot_queue
    queue.poll()
    request = window.committed_reader.requests[-1]
    request.done = True
    old_service = window.committed_reader
    window.staging = True
    window.committed_reader = Service()
    queue.poll()
    assert not request.cancelled and not window.opened
    window.committed_reader = old_service
    window.staging = False
    queue.poll()
    assert window.opened == ["one"]


def test_stale_callback_does_not_cancel_a_new_auto_plot_session(window):
    enqueue_auto_plot(window, ["one"])
    old_queue = window.auto_plot_queue
    cancel_auto_plot(window)
    enqueue_auto_plot(window, ["two"])
    new_queue = window.auto_plot_queue
    old_queue.poll()
    assert window.auto_plot_queue is new_queue
    finish_one(window, new_queue)
    assert window.opened == ["two"]


@pytest.mark.parametrize("retire", ["disable", "close-all", "switch"])
def test_snapshot_batch_stops_after_nested_retirement(monkeypatch, retire):
    class SnapshotWindow(Window):
        trusted_live = False

    window = SnapshotWindow()

    def open_plot(guid):
        window.opened.append(guid)
        if retire == "disable":
            window.checked = False
        elif retire == "close-all":
            window.plot_launches.cancel()
        else:
            window.database_load_generation += 1

    monkeypatch.setattr(window, "openPlot", open_plot)
    enqueue_auto_plot(window, ["one", "two"])
    assert window.opened == ["one"]
