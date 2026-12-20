"""The selected run survives the loss of its cached dataset handle.

A retained plot handle whose SQLite sidecars no longer match the current
source is discarded. When that handle held the selected run's dataset, the
selection loses the dataset but still names the run the table and Run field
show, so run actions keep working on it.
"""

import sqlite3
from contextlib import closing

import pytest
from PyQt6 import QtWidgets
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)

from qplot.windows._database_detail_state import detail_channel
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    database_artifact_state,
    force_snapshot_fallback,
    wait_for,
)


def _build(path):
    """Write two completed runs, each with two measurements against one gate."""
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    experiment = load_or_create_experiment("selection", "stale handle")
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


@pytest.fixture
def stale_handle_window(tmp_path, main, monkeypatch):
    """Select run 2 whose only dataset handle predates a writer's new journal."""
    window, errors = main
    force_snapshot_fallback(monkeypatch)
    path = tmp_path / "selection.db"
    first, second = _build(path)
    window.config.config["runtime_settings"]["del_grace_period"] = 300
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and not detail_channel(window).active)
    window.monitor.stop()
    selection = window.run_selection
    assert (selection.run_id, selection.guid) == (2, second)

    # Plotting from the Run field leaves the selected run's dataset in the
    # selection, shared with the plot's handle. Closing the plot keeps that
    # handle for the grace period.
    window.measurementBox.setText("1")
    window.plotRunButton.click()
    wait_for(lambda: errors or len(window.windows) == 1)
    assert not errors
    _plot_named(window, second, "signal").close()
    wait_for(lambda: not window.windows)
    assert selection.dataset is not None
    assert [key.guid for key in window.dataset_holder] == [second]

    # The test is QCoDeS's writer here: its open transaction creates the
    # rollback journal, which qPlot accepts as a new sidecar. Run 1's plot
    # opens after that, so only the retained handle predates the journal.
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE writer_activity (x)")
        protected = database_artifact_state(path)
        window.refreshDatabaseButton.click()
        wait_for(lambda: window._loaded_database_instance is not None
                 and window._loaded_database_instance.sidecar_identities)
        window.openPlot(first)
        wait_for(lambda: errors or len(window.windows) == 2)
        assert not errors
        target = _plot_named(window, first, "signal")
        assert (selection.run_id, selection.guid) == (2, second)
        assert selection.dataset is not None
        assert [key.guid for key in window.dataset_holder].count(second) == 1
        yield window, errors, target, second
        assert database_artifact_state(path) == protected
    finally:
        with closing(writer):
            writer.execute("ROLLBACK")


def test_discarding_the_selected_runs_handle_keeps_the_run_selected(stale_handle_window):
    window, errors, target, guid = stale_handle_window
    selection = window.run_selection

    # Adding the selected run's other measurement to run 1's plot looks up
    # the run under the new sidecar set and discards the old handle.
    assert window.add_trace_to_plot(target, guid, "reference") is not False
    assert not errors
    assert selection.dataset is None

    assert window.run_idBox.text() == "2"
    assert [item.text(0) for item in window.RunList.selectedItems()] == ["2"]
    assert (selection.run_id, selection.guid) == (2, guid)


def test_run_actions_still_target_the_selected_run_after_its_handle_is_discarded(
    stale_handle_window, monkeypatch,
):
    window, errors, target, guid = stale_handle_window
    statuses = []
    show_status = window.show_status
    monkeypatch.setattr(window, "show_status",
                        lambda message, *args: (statuses.append(message),
                                                show_status(message, *args)))
    suggested = []
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                        lambda _parent, _title, name, *_args, **_kwargs:
                        (suggested.append(name), ("", ""))[1])

    window.add_trace_to_plot(target, guid, "reference")
    window.exportCsvButton.click()
    wait_for(lambda: suggested or statuses)

    assert "Select or enter a Run ID before exporting." not in statuses
    assert [name.replace("\\", "/").rsplit("/", 1)[-1] for name in suggested] == [
        "run_2_signal.csv",
    ]
    assert not errors


def test_plot_opens_the_selected_run_after_its_handle_is_discarded(
    stale_handle_window, monkeypatch,
):
    window, errors, target, guid = stale_handle_window
    selection = window.run_selection
    window.add_trace_to_plot(target, guid, "reference")
    assert selection.dataset is None
    statuses = []
    show_status = window.show_status
    monkeypatch.setattr(window, "show_status",
                        lambda message, *args: (statuses.append(message),
                                                show_status(message, *args)))

    def run_2_plots():
        return [plot for plot in window.windows
                if plot._dataset_key.guid == guid and plot.label.endswith("signal")]

    window.plotRunButton.click()
    wait_for(lambda: errors or "Enter a Run ID before plotting or exporting." in statuses
             or (run_2_plots() and not run_2_plots()[0].worker.running))

    assert "Enter a Run ID before plotting or exporting." not in statuses
    assert not errors
    assert len(run_2_plots()) == 1
    assert (selection.run_id, selection.guid) == (2, guid)
    assert selection.dataset is not None
    assert (selection.dataset.run_id, selection.dataset.guid) == (2, guid)
    assert selection.dataset.conn.execute("SELECT 1").fetchone() == (1,)
