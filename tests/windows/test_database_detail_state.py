from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest
from PyQt6 import QtCore

from qplot.windows._database_actions import DatabaseActionsMixin
from qplot.windows._widgets.treeWidgets import RunList
from qplot.windows.main import MainWindow
from tests._database_load_fakes import IdleShutdown, seed_load
from tests._window_lifecycle import close_main_window
from tests.support.windows.plot_integration import configure_temp_qplot


class DetailWindow(DatabaseActionsMixin, IdleShutdown, QtCore.QObject):
    def __init__(self, path, run_list, submit):
        super().__init__()
        seed_load(self)
        self.fileTextbox = SimpleNamespace(text=lambda: path)
        self.RunList = run_list
        self.databaseDetailThreadPool = SimpleNamespace(start=submit)
        self.databaseExpensiveDetailThreadPool = SimpleNamespace(start=submit)

    def apply_database_detail_batch(self, runs):
        self.RunList.updateRuns(runs)

    def show_status(self, *_args):
        pass


def test_shutdown_invalidates_both_channels_before_late_callbacks(tmp_path, monkeypatch):
    configure_temp_qplot(monkeypatch, tmp_path)
    window = MainWindow()
    window.startupDatabaseTimer.stop()
    workers = []
    messages = []
    details = window.database_details
    try:
        monkeypatch.setattr(window.databaseDetailThreadPool, "start", workers.append)
        monkeypatch.setattr(window.databaseExpensiveDetailThreadPool, "start", workers.append)
        monkeypatch.setattr(window, "show_status", lambda message, timeout=5000: messages.append(message))
        assert details.start_all(str(tmp_path / "selected.db"), [1], None)
        assert len(workers) == 2
        basic, expensive = workers
        assert details.active
    finally:
        close_main_window(window)

    assert details.channel().generation > basic.generation
    assert details.channel(True).generation > expensive.generation
    assert not details.active
    assert details.protected_database_instances() == ()
    details.status(basic.generation, "late basic", expensive=False)
    details.status(expensive.generation, "late expensive", expensive=True)
    assert "late basic" not in messages and "late expensive" not in messages


def test_detail_status_is_a_frozen_snapshot_of_one_generation():
    workers = []
    window = DetailWindow("selected.db", RunList(), workers.append)
    details = window.database_details
    try:
        assert details.start("selected.db", [1], None, expensive=False)
        initial = details.channel()
        assert initial.active
        with pytest.raises(FrozenInstanceError):
            initial.generation = 0
        details.cancel()
        assert not details.channel().active
        assert details.channel().generation == initial.generation + 1
        assert initial.active
    finally:
        details.cancel()
        window.RunList.deleteLater()


@pytest.mark.parametrize("error", [None, RuntimeError("Metadata unavailable")])
def test_metadata_loading_tracks_independent_snapshot_stages(tmp_path, error):
    run_list = RunList()
    run_list.addRuns({1: {"guid": "pending"}})
    item = run_list.topLevelItem(0)
    path = str(tmp_path / "snapshot.db")
    workers = []
    window = DetailWindow(path, run_list, workers.append)

    def text(column):
        return item.text(run_list.cols.index(column))

    try:
        assert window.database_details.start_all(path, [1], None)
        basic, expensive = workers
        assert text("Status") == text("Size") == "Loading…"
        assert text("Setpoints") == "Pending"

        basic.signals.batch_ready.emit(
            basic.generation, path, {1: {"guid": "pending", "is_completed": True}},
        )
        assert text("Status") == "Completed"
        assert text("Duration") == "Unknown"
        assert text("Setpoints") == "Pending"
        assert text("Size") == "Loading…"
        basic.signals.finished.emit(basic.generation, path, None)
        assert text("Size") == "Loading…"

        expensive.signals.batch_ready.emit(
            expensive.generation, path, {1: {"guid": "pending", "setpoint_count": 12}},
        )
        assert text("Setpoints") == "12"
        assert text("Size") == "Loading…"
        expensive.signals.finished.emit(expensive.generation, path, error)
        assert text("Size") == "Unknown"
        assert not item.loading_columns

        assert window.database_details.start(path, [1], None, expensive=True)
        expensive.signals.finished.emit(expensive.generation, path, error)
        assert text("Size") == "Loading…"  # Old completion cannot clear a newer load.
        window.database_details.cancel()
        assert text("Size") == "Unknown"
        assert not item.loading_columns
    finally:
        window.database_details.cancel()
        run_list.deleteLater()


@pytest.mark.parametrize("expensive", [False, True])
@pytest.mark.parametrize("failure", ["construction", "submission"])
def test_snapshot_startup_failure_clears_real_run_list_and_allows_retry(monkeypatch, expensive, failure):
    from qplot.windows import _database_detail_ui as detail_ui

    run_list = RunList()
    run_list.addRuns({1: {"guid": "pending"}})
    item = run_list.topLevelItem(0)
    window = DetailWindow("selected.db", run_list, lambda worker: None)

    def start(stage):
        window.database_details.start("selected.db", [1], None, expensive=stage)

    def fail(*_args, **_kwargs):
        raise RuntimeError("Startup failed")

    try:
        start(not expensive)
        with monkeypatch.context() as patch:
            if failure == "construction":
                patch.setattr(detail_ui, "DatabaseExpensiveDetailWorker" if expensive else "DatabaseDetailWorker", fail)
            else:
                pool = window.databaseExpensiveDetailThreadPool if expensive else window.databaseDetailThreadPool
                patch.setattr(pool, "start", fail)
            start(expensive)
        assert not window.database_details.channel(expensive).active
        assert len(window.database_details.protected_database_instances()) == 1
        assert window.database_details.channel(not expensive).active
        failed_column, other_column = ("Size", "Status") if expensive else ("Status", "Size")
        assert item.text(run_list.cols.index(failed_column)) == "Unknown"
        assert item.text(run_list.cols.index(other_column)) == "Loading…"
        start(expensive)
        assert item.text(run_list.cols.index(failed_column)) == "Loading…"
        assert window.database_details.channel(expensive).active
        window.database_details.cancel()
        assert not item.loading_columns
    finally:
        window.database_details.cancel()
        run_list.deleteLater()
