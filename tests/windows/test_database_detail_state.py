from types import SimpleNamespace

import pytest
from PyQt6 import QtCore

from qplot.windows._database_actions import DatabaseActionsMixin
from qplot.windows._database_detail_state import (
    DetailLoadChannel,
    detail_channel,
    detail_controller,
)
from qplot.windows._fenced_work import WorkFence
from qplot.windows._shutdown_coordinator import ShutdownCoordinator
from qplot.windows._widgets.treeWidgets import RunList
from tests._database_load_fakes import IdleShutdown, seed_load
from tests.support.fences import advance_to
from tests.support.windows.run_selection import run_selection


class DetailWindow(DatabaseActionsMixin, IdleShutdown, QtCore.QObject):
    def __init__(self, path, run_list, submit):
        super().__init__()
        seed_load(self)
        self.fileTextbox = SimpleNamespace(text=lambda: path)
        self.RunList = run_list
        self.databaseLoadThreadPool = SimpleNamespace(start=submit)

    def apply_database_detail_batch(self, runs):
        self.RunList.updateRuns(runs)

    def show_status(self, *_args):
        pass


def test_shutdown_invalidates_both_channels_before_late_callbacks():
    window = SimpleNamespace(
        show_status=lambda *_args: (_ for _ in ()).throw(AssertionError("late status")),
    )
    seed_load(window, generation=1)
    run_selection(window)
    basic = detail_channel(window)
    expensive = detail_channel(window, True)
    advance_to(basic.fence, 3)
    advance_to(expensive.fence, 7)
    basic.active = expensive.active = True
    basic.worker = expensive.worker = object()

    ShutdownCoordinator._invalidate_database_publications(SimpleNamespace(window=window))

    assert (basic.generation, expensive.generation) == (4, 8)
    assert not basic.active and not expensive.active
    assert basic.worker is None and expensive.worker is None
    DatabaseActionsMixin.database_detail_status(window, 3, "late basic")
    DatabaseActionsMixin.database_expensive_detail_status(window, 7, "late expensive")


def test_detail_channel_fence_cannot_be_replaced():
    channel = DetailLoadChannel()
    channel.invalidate()

    with pytest.raises(AttributeError):
        channel.fence = WorkFence()  # type: ignore[misc]
    with pytest.raises(TypeError):
        DetailLoadChannel(_fence=WorkFence())  # type: ignore[call-arg]
    assert channel.generation == 1


@pytest.mark.parametrize("error", [None, RuntimeError("Metadata unavailable")])
def test_metadata_loading_tracks_independent_snapshot_stages(tmp_path, monkeypatch, error):
    run_list = RunList()
    run_list.addRuns({1: {"guid": "pending"}})
    item = run_list._item_for_guid("pending")
    path = str(tmp_path / "snapshot.db")
    workers = []
    window = DetailWindow(path, run_list, workers.append)

    def text(column):
        return item.text(run_list.cols.index(column))

    try:
        for expensive in (False, True):
            detail_controller(window).start(
                path, [1], None, {}, expensive=expensive,
            )
        assert len(workers) == 2
        assert text("Status") == text("Size") == "Loading…"
        assert text("Setpoints") == "Pending"

        detail_controller(window).publish(
            1, path, {1: {"guid": "pending", "is_completed": True}}, expensive=False,
        )
        assert text("Status") == "Completed"
        assert text("Duration") == "Unknown"
        assert text("Setpoints") == "Pending"
        assert text("Size") == "Loading…"
        detail_controller(window).finish(1, path, None, expensive=False)
        assert text("Size") == "Loading…"

        detail_controller(window).publish(
            1, path, {1: {"guid": "pending", "setpoint_count": 12}}, expensive=True,
        )
        assert text("Setpoints") == "12"
        assert text("Size") == "Loading…"
        detail_controller(window).finish(1, path, error, expensive=True)
        assert text("Size") == "Unknown"
        assert not item.loading_columns

        detail_controller(window).start(
            path, [1], None, {}, expensive=True,
        )
        detail_controller(window).finish(1, path, error, expensive=True)
        assert text("Size") == "Loading…"  # Old completion cannot clear a newer load.
        detail_controller(window).cancel()
        assert text("Size") == "Unknown"
        assert not item.loading_columns
    finally:
        detail_controller(window).cancel()
        run_list.deleteLater()


@pytest.mark.parametrize("expensive", [False, True])
@pytest.mark.parametrize("failure", ["construction", "submission"])
def test_snapshot_startup_failure_clears_real_run_list_and_allows_retry(monkeypatch, expensive, failure):
    from qplot.windows import _database_detail_ui as detail_ui

    run_list = RunList()
    run_list.addRuns({1: {"guid": "pending"}})
    item = run_list._item_for_guid("pending")
    window = DetailWindow("selected.db", run_list, lambda worker: None)

    def start(stage):
        detail_controller(window).start("selected.db", [1], None, {}, expensive=stage)

    def fail(*_args, **_kwargs):
        raise RuntimeError("Startup failed")

    try:
        start(not expensive)
        with monkeypatch.context() as patch:
            if failure == "construction":
                patch.setattr(detail_ui, "DatabaseExpensiveDetailWorker" if expensive else "DatabaseDetailWorker", fail)
            else:
                patch.setattr(window.databaseLoadThreadPool, "start", fail)
            start(expensive)
        assert not detail_channel(window, expensive).active
        assert detail_channel(window, expensive).worker is None
        assert detail_channel(window, not expensive).active
        failed_column, other_column = ("Size", "Status") if expensive else ("Status", "Size")
        assert item.text(run_list.cols.index(failed_column)) == "Unknown"
        assert item.text(run_list.cols.index(other_column)) == "Loading…"
        start(expensive)
        assert item.text(run_list.cols.index(failed_column)) == "Loading…"
        assert detail_channel(window, expensive).active
        detail_controller(window).cancel()
        assert not item.loading_columns
    finally:
        detail_controller(window).cancel()
        run_list.deleteLater()
