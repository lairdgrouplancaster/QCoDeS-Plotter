"""Real exclusive-lock errors delivered through Qt to the public main window."""

import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt6 import QtTest, QtWidgets
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot import diagnostics
from qplot.datahandling import database as database_module
from qplot.datahandling.file_identity import logical_database_path
from qplot.datahandling.trusted_live import (
    TrustedLiveBusyTimeoutError,
    TrustedLiveSourceIOError,
    TrustedLiveUnsupportedSourceError,
)
from qplot.datahandling.trusted_live_supervisor import TrustedLiveReaderSupervisor
from qplot.datahandling.trusted_presentation import TRUSTED_PRESENTATION_MAX_ERROR_BYTES
from qplot.testdata import (
    AxisSpecification,
    MeasurementSpecification,
    RunSpecification,
    generate_database,
)
from qplot.windows import _database_actions as database_actions
from qplot.windows import _database_detail_ui as detail_ui
from qplot.windows import _database_refresh_ui as refresh_ui
from qplot.windows import main as main_window
from qplot.windows._database_detail_state import detail_channel
from qplot.windows._error_dialog import ErrorDialog
from qplot.windows._export_tasks import start_export_task
from tests._window_lifecycle import close_main_window
from tests.support.windows.plot_integration import force_snapshot_fallback

pytestmark = pytest.mark.timeout(90)


def _process_until(predicate, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QtWidgets.QApplication.processEvents()
        if predicate():
            return
        QtTest.QTest.qWait(5)
    raise AssertionError("Database worker did not finish within the bounded wait")


def _artifacts(path):
    state = {}
    for suffix in ("", "-wal", "-journal", "-shm"):
        artifact = path.with_name(path.name + suffix)
        state[suffix] = (
            (artifact.read_bytes(), artifact.stat().st_mtime_ns, artifact.stat().st_ino)
            if artifact.exists() else None
        )
    return state


def _create_database(path, name):
    generate_database(
        [
            RunSpecification(
                (
                    MeasurementSpecification(
                        name,
                        name,
                        "V",
                        (
                            AxisSpecification(
                                "V_SD", "Source-drain voltage", "V", 0.0, 1.0, 3
                            ),
                        ),
                    ),
                )
            )
        ],
        path,
    )
    # Only the test-owned writer changes journal mode, before any qPlot read.
    with sqlite3.connect(path) as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    writer.close()


@pytest.fixture
def error_window(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    monkeypatch.setattr(main_window.config, "default_path", str(home))
    monkeypatch.setattr(
        main_window.config, "default_file", str(home / main_window.config.config_file_name),
    )
    diagnostics.configure_logging(log_file=tmp_path / "qplot.log", force=True)
    errors = []
    uncaught = []
    requested_errors = {}
    original_dialog_init = ErrorDialog.__init__

    def record_dialog_init(dialog, title, message, details=None, parent=None):
        original_dialog_init(dialog, title, message, details, parent)
        requested_errors[dialog] = (title, message, details)

    monkeypatch.setattr(ErrorDialog, "__init__", record_dialog_init)

    def dismiss_error(dialog):
        # Exercise real error-dialog construction, replacing only its modal
        # event loop so database failures cannot wait for user input in tests.
        title, message, details = requested_errors[dialog]
        assert dialog.windowTitle() == "Error details"
        labels = [label.text() for label in dialog.findChildren(QtWidgets.QLabel)]
        assert title in labels
        assert message in labels
        text = dialog.findChild(QtWidgets.QPlainTextEdit, "errorDetails")
        assert (text.toPlainText() if text is not None else None) == details
        errors.append((title, message, details or ""))
        return QtWidgets.QDialog.DialogCode.Accepted

    monkeypatch.setattr(ErrorDialog, "exec", dismiss_error)
    monkeypatch.setattr(sys, "excepthook", lambda *args: uncaught.append(args))
    window = main_window.MainWindow()
    window.startupDatabaseTimer.stop()
    window.config.update("user_preference.default_refresh_rate", 0.0)
    window.config.update("user_preference.auto_plot", False)
    window.spinBox.setValue(0.0)
    window._apply_refresh_interval(0.0)
    window.show()
    try:
        yield window, errors, uncaught
    finally:
        close_main_window(window)
        diagnostics._reset_logging_for_tests()
    assert not uncaught


def _wait_published_metadata(window):
    _wait_idle(window)

    def derived_idle():
        bridge = window._trusted_derived_bridge
        coordinator = bridge.coordinator
        return (
            not bridge.background_active()
            and (coordinator is None or (
                not coordinator.active and coordinator.snapshot().pending_count == 0
            ))
        )

    # Initial load completion precedes the progressive metadata that refines
    # RunList. Settle it before taking preservation snapshots, while unlocked.
    _process_until(derived_idle)
    _wait_idle(window)


def _wait_idle(window):
    _process_until(lambda: (
        not window._database_load_active
        and not detail_channel(window).active
        and not detail_channel(window, True).active
        and not window._database_refresh_active
        and window.databaseLoadThreadPool.activeThreadCount() == 0
        and window.databaseDetailThreadPool.activeThreadCount() == 0
        and window.databaseExpensiveDetailThreadPool.activeThreadCount() == 0
        and window.databaseRefreshThreadPool.activeThreadCount() == 0
    ))


@pytest.mark.parametrize("failure", ["other-reader", "queued-tick", "queued-worker"])
def test_failed_trusted_session_pauses_ticks_until_reload(
    tmp_path, error_window, monkeypatch, failure,
):
    window, errors, uncaught = error_window
    path = tmp_path / "reader.db"
    _create_database(path, "signal")
    assert window.load_file(str(path))
    _wait_published_metadata(window)
    reader = window.committed_reader
    assert reader.accepted
    window.spinBox.setValue(90)
    assert window.monitor.isActive()
    before = _artifacts(path)
    dismiss = ErrorDialog.exec

    def nested_ticks(dialog):
        result = dismiss(dialog)
        if len(errors) == 1:
            for _ in range(3):
                window.monitor.timeout.emit()
        return result

    monkeypatch.setattr(ErrorDialog, "exec", nested_ticks)
    entered, release = threading.Event(), threading.Event()

    def fail_reader(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        raise TrustedLiveSourceIOError("private measurement") from OSError("private path")

    with monkeypatch.context() as fault:
        fault.setattr(TrustedLiveReaderSupervisor, "submit_data_version", fail_reader)
        if failure == "queued-tick":
            window.monitor.timeout.emit()
            try:
                assert entered.wait(5)
                window.monitor.timeout.emit()  # Coalesced before the reader fails.
            finally:
                release.set()
            _process_until(lambda: errors)
            _wait_idle(window)
        else:
            failed = reader.submit_refresh()
            assert entered.wait(5)
            if failure == "queued-worker":
                submitted = threading.Event()
                submit = reader.submit_refresh

                def observe(*args, **kwargs):
                    request = submit(*args, **kwargs)
                    submitted.set()
                    return request

                fault.setattr(reader, "submit_refresh", observe)
                window.monitor.timeout.emit()
                assert submitted.wait(5)
            release.set()
            with pytest.raises(TrustedLiveSourceIOError):
                failed.wait(5)
            window.show_error("Plot Error", "A plot worker failed.", "Original error")
            _wait_idle(window)
    assert reader.wait_closed(5)
    generation = window.database_load_generation
    for _ in range(3):
        window.monitor.timeout.emit()
        QtWidgets.QApplication.processEvents()
    assert [entry[0] for entry in errors] == ["Refresh Failed" if failure == "queued-tick" else "Plot Error"]
    assert not window.monitor.isActive()
    assert window.refreshStateLabel.text() == "Auto-refresh: paused"
    assert "Load database" in window.refreshStateLabel.toolTip()
    assert window.config.get("user_preference.default_refresh_rate") == window.spinBox.value() == 90
    assert window.trusted_live and window.committed_reader is reader
    assert window.database_load_generation == generation

    window.refreshMain()
    assert len(errors) == 2 and errors[-1][0] == "Trusted Refresh Unavailable"
    assert "Load database" in errors[-1][2]
    log = (tmp_path / "qplot.log").read_text(encoding="utf-8")
    for diagnostic in (log, errors[-1][2], window.refreshStateLabel.toolTip()):
        assert "TrustedLiveSourceIOError" in diagnostic and "OSError" in diagnostic
        assert "private measurement" not in diagnostic and "private path" not in diagnostic
    assert "Trusted reader failed during refresh" in log
    window.spinBox.setValue(91)
    assert not window.monitor.isActive()
    assert window.load_file(str(path))
    _wait_published_metadata(window)
    assert window.database_load_generation > generation
    assert window.committed_reader is not reader and window.committed_reader.accepted
    assert window.monitor.interval() == 91_000 and window.monitor.isActive()
    assert "TrustedLiveSourceIOError" not in window.refreshStateLabel.toolTip()
    submitted = []
    start = window.databaseRefreshThreadPool.start

    def record_start(worker):
        submitted.append(worker.trusted_service)
        start(worker)

    monkeypatch.setattr(window.databaseRefreshThreadPool, "start", record_start)
    window.monitor.timeout.emit()
    _wait_idle(window)
    assert len(errors) == 2 and not uncaught
    assert _artifacts(path) == before
    window.shutdown_automatic_refresh()
    window.monitor.timeout.emit()
    assert not window.monitor.isActive() and submitted == [window.committed_reader]


@pytest.mark.parametrize("prior_loaded", [False, True], ids=["initial", "switch"])
@pytest.mark.parametrize("boundary", ["create_worker", "connect_worker", "submit_worker"])
def test_load_startup_failure_preserves_view_and_allows_retry(
    tmp_path, error_window, monkeypatch, prior_loaded, boundary,
):
    window, errors, uncaught = error_window
    target = tmp_path / "target.db"
    _create_database(target, "target_signal")
    previous = tmp_path / "previous.db"
    if prior_loaded:
        _create_database(previous, "previous_signal")
        assert window.load_file(str(previous))
        _wait_published_metadata(window)
    before = _artifacts(target)
    previous_before = _artifacts(previous)
    accepted_instance = window._loaded_database_instance
    accepted_runs = window.RunList.all_run_metadata()
    accepted_selection = window.run_selection.guid
    accepted_preview = window.infoBox.preview.database_path
    created_workers = []
    create_worker = window._database_loader.host.create_worker

    def record_worker(*args):
        worker = create_worker(*args)
        created_workers.append(worker)
        return worker

    def fail(*_args):
        raise RuntimeError(f"injected {boundary} failure")

    with monkeypatch.context() as failure:
        failure.setattr(window._database_loader.host, "create_worker", record_worker)
        failure.setattr(window._database_loader.host, boundary, fail)
        assert not window.load_file(str(target))
    _wait_idle(window)
    assert not uncaught
    assert errors == [(
        "Database Load Failed", f"Could not load database {target}.",
        f"injected {boundary} failure",
    )]
    assert window._loaded_database_instance == accepted_instance
    assert window.RunList.all_run_metadata() == accepted_runs
    assert window.run_selection.guid == accepted_selection
    assert window.infoBox.preview.database_path == accepted_preview
    assert window.loadDatabaseButton.isEnabled()
    assert not window.databaseLoadFrame.isVisible()
    assert window._database_load_worker is None
    assert not window._pending_trusted_read_services
    assert _artifacts(target) == before
    assert _artifacts(previous) == previous_before
    for worker in created_workers:
        _process_until(lambda worker=worker: worker.trusted_service.wait_closed(0))
        assert worker.trusted_service.liveness().closed

    errors.clear()
    assert window.load_file(str(target))
    _wait_published_metadata(window)
    assert not errors and not uncaught
    assert window.fileTextbox.text() == str(target)
    assert _artifacts(target) == before


@pytest.mark.parametrize("rollback_fails", [False, True], ids=["restored", "closed"])
def test_failed_publication_keeps_plots_only_if_rollback_succeeds(
    tmp_path, error_window, monkeypatch, rollback_fails,
):
    window, errors, uncaught = error_window
    previous, target = tmp_path / "previous.db", tmp_path / "target.db"
    _create_database(previous, "previous_signal")
    _create_database(target, "target_signal")
    protected = {path: _artifacts(path) for path in (previous, target)}
    assert window.load_file(str(previous))
    _wait_published_metadata(window)
    window.openPlot(window.run_selection.guid)
    _process_until(lambda: window.windows and hasattr(window.windows[0], "axis_data")
                   and not window.windows[0].worker.running)
    plot, = window.windows
    handle = window.dataset_holder[plot._dataset_key]
    service = window._trusted_read_service
    reloads, confirmations, closing = [], [], []
    plot.make_ds.connect(reloads.append)
    plot.closed.connect(lambda _plot: closing.append(service.closing or service.closed))

    def decline(*args, **kwargs):
        confirmations.append(args)
        return False

    monkeypatch.setattr("qplot.windows._plotWin.confirm_action", decline)
    monkeypatch.setattr(main_window, "confirm_action", decline)
    monkeypatch.setattr(main_window, "ask_confirmation_with_dont_ask_again", decline)

    started, release = threading.Event(), threading.Event()
    destination = tmp_path / "plot.csv"

    def write_export(filename, *_args):
        Path(filename).write_bytes(b"x,y\n1,2\n")
        started.set()
        assert release.wait(30)

    add_runs = window.RunList.addRuns
    attempts = 0

    def fail_publication(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1 or rollback_fails:
            raise RuntimeError("Run list insertion failed")
        return add_runs(*args, **kwargs)

    task = start_export_task(plot, title="Plot data", destination=destination, writer=write_export)
    try:
        _process_until(started.is_set)
        stage = Path(task.stage.stage_path)
        with monkeypatch.context() as failure:
            failure.setattr(window.RunList, "addRuns", fail_publication)
            assert window.load_file(str(target))
            _process_until(lambda: errors or uncaught)
        _wait_idle(window)
        assert attempts == 2 and not uncaught and not confirmations and not reloads
        assert window.loadDatabaseButton.isEnabled() and not window.databaseLoadFrame.isVisible()
        assert task.cancelled == rollback_fails
        if rollback_fails:
            assert errors[0][0] == "Database Recovery Failed"
            assert closing == [False]
            assert not window.windows and not window.dataset_holder
            assert window.fileTextbox.text() == ""
            _process_until(lambda: service.wait_closed(0))
        else:
            assert errors[0][0] == "Database Load Failed"
            assert window.windows == [plot] and plot.isVisible()
            assert window.dataset_holder[plot._dataset_key] is handle
            assert window._trusted_read_service is service
            assert window.fileTextbox.text() == str(previous)
    finally:
        release.set()
        _process_until(lambda: task.done)
    assert task.stage.closed and not stage.exists() and not window._export_task_manager.tasks
    if rollback_fails:
        assert not destination.exists()
    else:
        assert destination.read_bytes() == b"x,y\n1,2\n"
    errors.clear()
    assert window.load_file(str(target))
    _wait_published_metadata(window)
    assert not errors and not uncaught
    assert window.fileTextbox.text() == str(target)
    for path, before in protected.items():
        assert _artifacts(path) == before


@pytest.mark.timing
@pytest.mark.parametrize("prior_loaded", [False, True], ids=["initial", "switch"])
def test_public_load_exclusive_lock_reports_error_and_allows_retry(
    tmp_path, error_window, prior_loaded,
):
    window, errors, uncaught = error_window
    target = tmp_path / "locked.db"
    _create_database(target, "target_signal")
    previous = tmp_path / "previous.db"
    if prior_loaded:
        _create_database(previous, "previous_signal")
        assert window.load_file(str(previous))
        _wait_published_metadata(window)
        assert not errors
    prior_instance = window._loaded_database_instance
    prior_runs = window.RunList.all_run_metadata()
    prior_preview = window.infoBox.preview.database_path
    before = _artifacts(target)
    writer = sqlite3.connect(target)
    try:
        writer.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        assert window.load_file(str(target))
        worker = window._database_load_worker
        service = worker.trusted_service
        finished = QtTest.QSignalSpy(worker.signals.finished)
        _process_until(lambda: bool(errors) or bool(uncaught))
        _wait_idle(window)
        assert time.monotonic() - started < 20
        assert not uncaught
        assert len(finished) == 1
        payload = finished[0][-1]
        assert isinstance(payload, str)
        assert len(payload.encode("utf-8")) <= TRUSTED_PRESENTATION_MAX_ERROR_BYTES
        assert "Traceback" not in payload
        assert errors == [(
            "Database Load Failed", f"Could not load database {target}.", payload,
        )]
        assert any(word in payload.lower() for word in ("locked", "timed out", "deadline"))
        assert not window._database_load_active
        assert window._database_load_state is None
        assert window._database_load_worker is None
        assert not window._pending_trusted_read_services
        assert window.RunList.isEnabled() == prior_loaded
        assert window.infoBox.isEnabled() == prior_loaded
        assert window.loadDatabaseButton.isEnabled()
        # The closed flag can precede the control thread's final return.
        # Use the zero-wait join/reap contract while keeping Qt events moving.
        _process_until(lambda: service.wait_closed(0))
        liveness = service.liveness()
        assert not liveness.dispatcher_alive
        assert not liveness.control_alive
        assert not liveness.helper_alive
        assert not liveness.receiver_alive
        assert not liveness.open_supervisor_endpoints
        assert not liveness.unreaped_incarnations
        assert not liveness.resource_cleanup_pending
        assert not liveness.outstanding_requests
        assert window._loaded_database_instance == prior_instance
        assert window.RunList.all_run_metadata() == prior_runs
        assert window.infoBox.preview.database_path == prior_preview
        if prior_loaded:
            window.refreshMain()
            _wait_idle(window)
            assert len(errors) == 1
            assert window.RunList.all_run_metadata() == prior_runs
            assert window.RunList.topLevelItemCount() > 0
            guid = next(iter(prior_runs.values()))["guid"]
            item = window.RunList._item_for_guid(guid)
            window.RunList.setCurrentItem(item)
            item.setSelected(True)
            _process_until(lambda: window.run_selection.guid == guid)
            assert window.run_idBox.text() == str(window.RunList.run_id_for_guid(guid))
            assert len(errors) == 1
        assert _artifacts(target) == before
    finally:
        writer.rollback()
        writer.close()

    assert window.load_file(str(target))
    _wait_idle(window)
    assert len(errors) == 1
    assert window._loaded_database_instance.logical_path == logical_database_path(target)
    assert window.RunList.topLevelItemCount() > 0
    assert _artifacts(target) == before


@pytest.mark.parametrize("prior_loaded", [False, True], ids=["initial", "switch"])
@pytest.mark.parametrize(
    "failure, cloud, cloud_hint",
    [("io", True, True), ("prefetch", True, True),
     ("io", False, False), ("busy", True, False)],
    ids=["cloud-io", "cloud-download-timeout", "local-io", "cloud-locked"],
)
def test_cloud_load_error_details_explain_recovery_and_allow_retry(
    tmp_path, error_window, monkeypatch, prior_loaded, failure, cloud, cloud_hint,
):
    window, errors, uncaught = error_window
    directory = tmp_path / ("OneDrive" if cloud else "local")
    directory.mkdir()
    target = directory / "target.db"
    _create_database(target, "target_signal")
    if prior_loaded:
        previous = tmp_path / "previous.db"
        _create_database(previous, "previous_signal")
        assert window.load_file(str(previous))
        _wait_published_metadata(window)
    prior_instance = window._loaded_database_instance
    prior_runs = window.RunList.all_run_metadata()
    prior_preview = window.infoBox.preview.database_path
    before = _artifacts(target)
    technical_error = {
        "io": TrustedLiveSourceIOError(
            "SQLite could not read the trusted source: disk I/O error"
        ),
        "prefetch": TimeoutError("Timed out waiting for OneDrive to download the database."),
        "busy": TrustedLiveBusyTimeoutError("Database is locked."),
    }[failure]

    def fail_file_access(*args, **kwargs):
        raise technical_error

    with monkeypatch.context() as fault:
        fault.setattr(
            database_module, "database_is_likely_cloud_placeholder",
            lambda _path: failure == "prefetch",
        )
        if failure == "prefetch":
            fault.setattr(
                database_module, "prefetch_database_file_with_timeout",
                fail_file_access,
            )
        else:
            fault.setattr(
                TrustedLiveReaderSupervisor, "open",
                fail_file_access,
            )
        with patch.object(database_module, "database_access_error") as snapshot_probe:
            assert window.load_file(str(target))
            service = window._database_load_worker.trusted_service
            _process_until(lambda: bool(errors) or bool(uncaught))
            _wait_idle(window)
            snapshot_probe.assert_not_called()
    assert not uncaught
    assert len(errors) == 1
    title, message, details = errors[0]
    assert title == "Database Load Failed"
    assert message == f"Could not load database {target}."
    assert str(technical_error) in details
    assert len(details.encode("utf-8")) <= TRUSTED_PRESENTATION_MAX_ERROR_BYTES
    assert "Traceback" not in details
    if cloud_hint:
        assert "Start or restart OneDrive" in details
        assert "auxiliary files" in details
        assert "may not be running" in details
        assert "whole folder as always available" in details
        assert "open the database again in qPlot" in details
    else:
        assert details == str(technical_error)
    assert window._database_load_state is None
    assert window._database_load_worker is None
    assert window.RunList.isEnabled() == prior_loaded
    assert window.infoBox.isEnabled() == prior_loaded
    assert window.loadDatabaseButton.isEnabled()
    _process_until(lambda: service.closed)
    assert window._loaded_database_instance == prior_instance
    assert window.RunList.all_run_metadata() == prior_runs
    assert window.infoBox.preview.database_path == prior_preview
    assert _artifacts(target) == before

    assert window.load_file(str(target))
    _wait_published_metadata(window)
    assert len(errors) == 1
    assert window._loaded_database_instance.logical_path == logical_database_path(target)
    assert window.RunList.topLevelItemCount() > 0
    assert _artifacts(target) == before


@pytest.mark.parametrize("snapshot", [False, True], ids=["trusted", "snapshot"])
def test_refresh_and_detail_workers_present_sanitized_errors(
    tmp_path, error_window, snapshot, monkeypatch,
):
    window, errors, uncaught = error_window
    path = tmp_path / "loaded.db"
    _create_database(path, "signal")
    if snapshot:
        # Select the documented fallback outcome, then exercise its real SQL
        # readers and Qt workers, including both legacy detail paths.
        with patch.object(
            TrustedLiveReaderSupervisor, "open",
            side_effect=TrustedLiveUnsupportedSourceError("snapshot detail test"),
        ):
            assert window.load_file(str(path))
            _wait_idle(window)
    else:
        assert window.load_file(str(path))
        _wait_idle(window)
    _wait_published_metadata(window)
    assert not errors
    assert window._database_access_mode == (
        database_actions.SNAPSHOT_FALLBACK_MODE if snapshot else database_actions.TRUSTED_LIVE_MODE
    )
    worker_types = {}
    for name in (
        "DatabaseRefreshWorker", "DatabaseDetailWorker", "DatabaseExpensiveDetailWorker",
    ):
        owner = refresh_ui if name == "DatabaseRefreshWorker" else detail_ui
        worker_type = worker_types[name] = getattr(owner, name)

        def observed_worker(*args, worker_type=worker_type, **kwargs):
            if snapshot:
                # Immutable snapshot reads do not wait for the writer lock.
                kwargs["deadline"] = time.monotonic() - 1
            worker = worker_type(*args, **kwargs)
            # Observe before submission: an expired deadline can finish before
            # the controller's start method returns on a fast CI runner.
            worker._test_finished_spy = QtTest.QSignalSpy(worker.signals.finished)
            return worker

        monkeypatch.setattr(owner, name, observed_worker)
    runs = window.RunList.all_run_metadata()
    before = _artifacts(path)
    writer = sqlite3.connect(path)
    try:
        writer.execute("BEGIN EXCLUSIVE")
        window.refreshMain()
        refresh = window._database_refresh_worker._test_finished_spy
        _process_until(lambda: bool(errors) or bool(uncaught))
        _wait_idle(window)
        assert not uncaught
        assert errors[0][0] == "Refresh Failed"
        assert isinstance(refresh[0][-1], str)
        assert window._database_refresh_worker is None
        assert not window._database_refresh_pending
        assert window.RunList.all_run_metadata() == runs

        if snapshot:
            statuses = []
            original_show_status = window.show_status
            def record_status(message, timeout=5000):
                statuses.append(message)
                original_show_status(message, timeout)
            monkeypatch.setattr(window, "show_status", record_status)
            window._start_database_detail_load(str(path), runs)
            cheap = detail_channel(window).worker._test_finished_spy
            expensive = detail_channel(window, True).worker._test_finished_spy
            _wait_idle(window)
            assert not uncaught
            assert isinstance(cheap[0][-1], str)
            assert isinstance(expensive[0][-1], str)
            assert any("Run detail loading failed:" in message for message in statuses)
            assert any("Setpoint and size loading failed:" in message for message in statuses)
            assert detail_channel(window).worker is None
            assert detail_channel(window, True).worker is None
        assert window.RunList.all_run_metadata() == runs
        assert _artifacts(path) == before
    finally:
        writer.rollback()
        writer.close()
    for name, worker_type in worker_types.items():
        owner = refresh_ui if name == "DatabaseRefreshWorker" else detail_ui
        monkeypatch.setattr(owner, name, worker_type)
    window.refreshMain()
    window._start_database_detail_load(str(path), runs)
    _wait_idle(window)
    assert len(errors) == 1
    assert _artifacts(path) == before


@pytest.mark.parametrize("delay", ["none", "basic", "shape"])
def test_snapshot_refresh_keeps_completed_grid_after_initial_details(
    tmp_path, error_window, monkeypatch, delay,
):
    window, errors, _ = error_window
    force_snapshot_fallback(monkeypatch)
    captured, release = threading.Event(), threading.Event()
    if delay != "none":
        worker = (detail_ui.DatabaseDetailWorker if delay == "basic"
                  else detail_ui.DatabaseExpensiveDetailWorker)
        emit = worker._emit_batch_ready

        def hold_first_batch(self, batch):
            if not captured.is_set():
                assert batch[1]["result_count"] == 2 and not batch[1]["is_completed"]
                captured.set()
                assert release.wait(30)
            emit(self, batch)

        monkeypatch.setattr(worker, "_emit_batch_ready", hold_first_batch)

    path = tmp_path / "grid.db"
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    with closing(connect(str(path))) as writer:
        experiment = load_or_create_experiment("grid", "sample", conn=writer)
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("x")
        measurement.register_custom_parameter("y")
        measurement.register_custom_parameter("z", setpoints=("x", "y"))
        measurement.set_shapes({"z": (2, 3)})
        try:
            with measurement.run(write_in_background=False) as saver:
                def append(start, stop):
                    for index in range(start, stop):
                        saver.add_result(("x", index // 3), ("y", index % 3), ("z", 10 + index))
                    saver.flush_data_to_database(block=True)

                append(0, 2)
                before = _artifacts(path)
                assert window.load_file(str(path))
                if delay == "none":
                    _wait_idle(window)
                else:
                    _process_until(lambda: captured.is_set() and
                                   not detail_channel(window, delay == "basic").active)
                preview = window.infoBox.preview
                _process_until(lambda: not preview.active and not preview.queue)
                item = window.RunList._item_for_guid(saver.dataset.guid)
                assert item in window.RunList.watching
                if delay != "basic":
                    assert item.run_metadata["read_setpoint_count"] == 2
                assert _artifacts(path) == before
                append(2, 6)
            before = _artifacts(path)
            window.refreshMain()
            _process_until(lambda: not window._database_refresh_active)
            assert item.run_metadata["result_count"] == 6 and item.run_metadata["is_completed"]
        finally:
            release.set()
        _wait_idle(window)
        assert not errors
        assert item not in window.RunList.watching
        assert item.run_metadata["result_count"] == 6
        assert item.run_metadata.get("read_setpoint_count") in (None, 6)
        count = "6 = 2 × 3" if item.run_metadata.get("read_setpoint_count") == 6 else "6 = 2 × 3 planned"
        assert item.text(window.RunList.cols.index("Setpoints")) == count
        assert item.text(window.RunList.cols.index("Status")) == "Completed"
        details = window.infoBox
        assert details.overview.item(details._overview_row("Status"), 1).text() == "Completed"
        row = details._overview_row("Data points")
        if row is not None:
            assert details.overview.item(row, 1).text() == count
        assert _artifacts(path) == before


@pytest.mark.parametrize("boundary", ["create_worker", "connect_worker", "submit_worker"])
def test_refresh_startup_failure_preserves_reader_and_allows_retry(
    tmp_path, error_window, monkeypatch, boundary,
):
    window, errors, uncaught = error_window
    path = tmp_path / "refresh-startup.db"
    _create_database(path, "signal")
    assert window.load_file(str(path))
    _wait_published_metadata(window)
    runs = window.RunList.all_run_metadata()
    service = window._trusted_read_service
    selection = window.run_selection.guid
    before = _artifacts(path)
    host = window._database_refresher.host

    def fail(*_args):
        raise RuntimeError(f"injected {boundary} failure")

    with monkeypatch.context() as failure:
        failure.setattr(host, boundary, fail)
        window.refreshMain()
    assert not window._database_refresh_active
    assert window._database_refresh_worker is None
    assert window._trusted_read_service is service
    assert service.accepted
    assert window.RunList.all_run_metadata() == runs
    assert window.run_selection.guid == selection
    assert _artifacts(path) == before
    assert len(errors) == 1
    assert errors[0][0] == "Refresh Failed"
    assert not uncaught

    window.refreshMain()
    _wait_idle(window)
    assert len(errors) == 1
    assert window._trusted_read_service is service
    assert window.RunList.all_run_metadata() == runs
    assert _artifacts(path) == before
