"""An open plot is not left without its dataset when its handle goes stale.

A retained plot binds the exact SQLite sidecars it was opened with. When a
writer's transaction creates a rollback journal, a later action on the same
run looks the run up under the new sidecar set and finds the plot's handle
stale. That handle must not be pulled from under the open plot: the plot is
retired as a replaced source, once, and the action reports why it stopped.
"""

import sqlite3
from contextlib import closing

import pytest
from PyQt6 import QtCore, QtWidgets
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)

from qplot.windows._database_detail_state import detail_channel
from qplot.windows._database_load_ui import DatabaseLoadUi
from qplot.windows._error_dialog import ErrorDialog
from qplot.windows._plot_refresh_ui import PlotRefreshUi
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    database_artifact_state,
    force_snapshot_fallback,
    wait_for,
)


def _build(path):
    """Write two completed runs, each with two measurements against one gate."""
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    experiment = load_or_create_experiment("plots", "stale handle")
    guids = []
    try:
        for offset in (13, 37):
            measurement = Measurement(exp=experiment)
            measurement.register_custom_parameter("gate")
            measurement.register_custom_parameter("signal", setpoints=("gate",))
            measurement.register_custom_parameter("reference", setpoints=("gate",))
            with measurement.run(write_in_background=False) as saver:
                for value in (-3, -1, 2, 4, 9):
                    saver.add_result(("gate", value), ("signal", offset + value),
                                     ("reference", offset + value * value))
            guids.append(saver.dataset.guid)
    finally:
        experiment.conn.close()
    return guids


def _plot_named(window, guid, parameter):
    matches = [plot for plot in window.windows
               if plot._dataset_key.guid == guid and plot.label.endswith(parameter)]
    assert len(matches) == 1, [plot.label for plot in window.windows]
    return matches[0]


def _loaded(window):
    return not window._database_load_active and not detail_channel(window).active


def _settled(window, count):
    """Every plot has drawn its completed run and stopped polling its source."""
    return len(window.windows) == count and all(
        not plot.worker.running and not plot.monitor.isActive()
        for plot in window.windows
    )


@pytest.fixture
def shared_selection():
    return False


@pytest.fixture
def open_stale_plot(tmp_path, main, monkeypatch, shared_selection):
    """Keep run 2's plots open across a writer's new rollback journal."""
    window, errors = main
    force_snapshot_fallback(monkeypatch)
    path = tmp_path / "plots.db"
    first, second = _build(path)
    assert window.load_file(str(path))
    wait_for(lambda: _loaded(window))
    window.monitor.stop()
    statuses = []
    show_status = window.show_status
    monkeypatch.setattr(window, "show_status",
                        lambda message, *args: (statuses.append(message),
                                                show_status(message, *args)))

    if shared_selection:
        window.plotRunButton.click()
        assert window.run_selection.dataset is not None
    else:
        window.openPlot(second)
    # A plot still polling would itself see the journal below and reload the
    # database before any action could look the run up.
    wait_for(lambda: errors or _settled(window, 2))
    assert not errors

    # The test is QCoDeS's writer here: its open transaction creates the
    # rollback journal. Opening run 1 afterwards accepts the journal as the
    # loaded database's new sidecar, so run 2's open plots now hold the only
    # handle bound to the older sidecar set.
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE writer_activity (x)")
        protected = database_artifact_state(path)
        window.openPlot(first)
        wait_for(lambda: errors or len(window.windows) == 4)
        assert not errors
        assert window._loaded_database_instance.sidecar_identities
        stale = _plot_named(window, second, "signal")
        assert stale._dataset_key.sidecar_identities != (
            window._loaded_database_instance.sidecar_identities
        )
        handles = list(window.dataset_holder.values())
        reloads = []
        load_file = window.load_file

        def record_load(*args, **kwargs):
            reloads.append(kwargs.get("replacement"))
            return load_file(*args, **kwargs)

        monkeypatch.setattr(window, "load_file", record_load)
        yield window, errors, statuses, first, second
        assert reloads == [True]
        assert all(handle.closed and not handle.in_use for handle in handles)
        assert database_artifact_state(path) == protected
    finally:
        with closing(writer):
            writer.execute("ROLLBACK")


def _assert_retired_once(window, errors, first, second):
    """The stale plots close cleanly, the database reloads, and work resumes."""
    assert [title for title, *_ in errors] == ["Run Load Failed"]
    assert "reloading the database" in errors[0][2]
    errors.clear()
    wait_for(lambda: _loaded(window) and window._loaded_database_instance is not None)
    assert not errors
    assert not window.windows
    assert not window.dataset_holder

    # Nothing still refers to a dataset whose handle was taken away.
    window.openPlot(first)
    wait_for(lambda: errors or len(window.windows) == 2)
    target = _plot_named(window, first, "signal")
    assert window.add_trace_to_plot(target, second, "reference") is True
    assert not errors
    assert [key.guid for key in window.dataset_holder].count(second) == 1


def test_adding_a_trace_retires_the_plot_whose_handle_is_stale(open_stale_plot):
    window, errors, _statuses, first, second = open_stale_plot
    target = _plot_named(window, first, "signal")

    added = window.add_trace_to_plot(target, second, "reference")

    _assert_retired_once(window, errors, first, second)
    assert added is False


def test_recovery_closes_a_failed_plot_without_retrying_it(open_stale_plot, monkeypatch):
    window, errors, _statuses, first, second = open_stale_plot
    wait_for(lambda: _settled(window, 4))
    target = _plot_named(window, first, "signal")
    submit = PlotRefreshUi.submit_worker
    attempts = []

    def fail_target(ui, worker):
        if ui.window is target:
            attempts.append(worker)
            raise RuntimeError("Injected plot start failure")
        submit(ui, worker)

    monkeypatch.setattr(PlotRefreshUi, "submit_worker", fail_target)
    target.refresh_plot_data()
    assert target.plot_retry_required
    assert not target.monitor.isActive()
    target.monitor.timeout.emit()
    assert len(attempts) == 1

    # Adding run 2 triggers recovery for the whole database, including the
    # stopped run 1 plot. Only an explicit reopen should start a fresh plot.
    assert window.add_trace_to_plot(target, second, "reference") is False
    _assert_retired_once(window, errors, first, second)
    reopened = _plot_named(window, first, "signal")
    assert reopened is not target
    wait_for(lambda: reopened.worker.result is not None and not reopened.worker.running)
    assert not reopened.plot_retry_required
    assert len(attempts) == 1
    assert not errors


@pytest.mark.parametrize("shared_selection", [False, True])
def test_plotting_the_selected_run_again_retires_its_plot_with_a_stale_handle(
    open_stale_plot, shared_selection,
):
    window, errors, statuses, first, second = open_stale_plot
    assert window.run_selection.guid == second

    window.open_selected_run_all()

    assert "Selected plot windows are already open." not in statuses
    _assert_retired_once(window, errors, first, second)


def test_plot_button_does_not_rebind_an_open_plot(open_stale_plot):
    window, errors, _statuses, first, second = open_stale_plot
    window.plotRunButton.click()
    _assert_retired_once(window, errors, first, second)


@pytest.mark.modal_dialogs
def test_failed_reload_waits_for_run_error_to_close(open_stale_plot, monkeypatch):
    window, errors, _statuses, _first, _second = open_stale_plot
    path = window.fileTextbox.text()
    dialogs = []
    execute = ErrorDialog.exec
    pending = []

    def observe_dialog(dialog):
        dialogs.append((dialog.findChild(QtWidgets.QLabel).text(),
                        QtWidgets.QApplication.activeModalWidget()))

        def respond():
            if pending:
                worker = pending.pop()
                worker.signals.finished.emit(
                    worker.generation, path, None, RuntimeError("Reload failed"),
                )
            dialog.accept()

        QtCore.QTimer.singleShot(0, respond)
        return execute(dialog)

    monkeypatch.setattr(DatabaseLoadUi, "submit_worker", lambda _ui, worker: pending.append(worker))
    monkeypatch.setattr(ErrorDialog, "exec", observe_dialog)
    # Remove the fixture's recorder so the real main window runs both dialogs.
    monkeypatch.delattr(window, "show_error")

    window.open_selected_run_all()

    wait_for(lambda: len(dialogs) >= 2)
    assert dialogs == [("Run Load Failed", None), ("Database Load Failed", None)]
    assert not errors
