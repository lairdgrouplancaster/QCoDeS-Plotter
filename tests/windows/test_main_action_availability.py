"""Main commands follow the committed source, run target and loading lifecycle."""

import sys
from contextlib import closing

import pytest
from PyQt6 import QtTest, QtWidgets
from qcodes.dataset import initialise_or_create_database_at, load_or_create_experiment
from qcodes.dataset.sqlite.database import connect

from qplot.configuration.config import config
from qplot.diagnostics import configure_logging
from qplot.windows._commands import shortcut_help_html
from qplot.windows._signal_blocking import blocked_signals
from qplot.windows.main import MainWindow
from tests._window_lifecycle import close_main_window
from tests.support.windows.pending_close_all_publication import (
    _protected_artifacts,
    _record_run,
)
from tests.support.windows.plot_integration import configure_temp_qplot, wait_for

DATABASE_CONTROLS = (
    "copyDatabasePathButton", "databaseInfoButton", "openDatabaseFolderButton",
    "openDatabaseFolderAction", "closeDatabaseAction", "exportDatabaseAction", "autoPlotBox",
)
REFRESH_CONTROLS = ("refreshDatabaseButton", "refreshAction", "spinBox", "refreshIntervalLabel")
RUN_CONTROLS = ("run_idBox", "measurementBox", "plotRunButton", "exportCsvButton")
SELECTION_ACTIONS = ("exportSelectedRunsAction", "exportSelectedDatabaseAction",
                     "plotSelectedRunAction", "plotTableSelectionAction")


@pytest.fixture
def window(tmp_path, monkeypatch, qapplication):
    configure_temp_qplot(monkeypatch, tmp_path)
    configure_logging(tmp_path / "qplot.log", force=True)
    config().update_many({"updates.check_on_launch": False,
                         "user_preference.confirm_close": False,
                         "user_preference.confirm_close_all": False,
                         "user_preference.default_refresh_rate": 0})
    monkeypatch.setattr(MainWindow, "load_startup_database", lambda self: False)
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *error: errors.append(error))
    window = MainWindow()
    window.startupDatabaseTimer.stop()
    monkeypatch.setattr(window, "show_error", lambda *error: errors.append(error))
    try:
        yield window
    finally:
        close_main_window(window)
        assert not errors


def assert_no_database_actions(window):
    for name in DATABASE_CONTROLS + REFRESH_CONTROLS + RUN_CONTROLS + SELECTION_ACTIONS + (
        "plotEnteredRunAction", "closeAllPlotsButton", "closeAllPlotsAction",
        "RunList", "infoBox", "runIdLabel", "measurementLabel",
    ):
        assert not getattr(window, name).isEnabled(), name
    assert all(not action.isEnabled() for action in window.open_param_actions)


def test_empty_window_keeps_one_load_button_and_useful_help(window):
    assert_no_database_actions(window)
    assert window.refreshAction.text() == "&Refresh runs and live plots"
    assert [shortcut.toString() for shortcut in window.refreshAction.shortcuts()] == ["F5", "R"]
    assert window.loadDatabaseButton.isEnabled()
    assert window.fileTextbox.isEnabled() and window.fileTextbox.acceptDrops()
    assert window.emptyStateHelpButton.isEnabled() and window.emptyStateHelpButton.isVisible()
    assert "Load database" in window.emptyStateDetail.text()
    buttons = window.emptyStateFrame.findChildren(QtWidgets.QToolButton)
    assert not any("load" in button.text().lower() for button in buttons)
    assert not hasattr(window, "emptyStateLoadButton")
    assert window.refreshStateLabel.text() == "Auto-refresh: unavailable"


def test_measurement_shortcuts_match_menu_help_and_launch_indices(window, monkeypatch):
    from PyQt6.QtGui import QKeySequence

    actions = window.open_param_actions
    expected = [QKeySequence(f"Ctrl+{number}") for number in range(1, 10)]
    assert [action.shortcut() for action in actions] == expected
    calls = []
    monkeypatch.setattr(window, "open_param_by_index", calls.append)
    for action in actions:
        action.setEnabled(True)
        action.trigger()
    assert calls == list(range(9))
    native = QKeySequence.SequenceFormat.NativeText
    help_text = shortcut_help_html()
    assert f"{expected[0].toString(native)} to {expected[-1].toString(native)}" in help_text
    assert "Plot measurements 1 to 9 in the selected run" in help_text

    # The tenth measurement remains available on the menu without a shortcut.
    run_list = window.RunList
    names = [f"m{n}" for n in range(1, 11)]
    run_list.addRuns({1: {"guid": "test-run", "measure_parameters": names}})
    item = run_list.topLevelItem(0)
    captured = []

    def read_menu(menu, *_args):
        captured.extend((action.text(), action.shortcut()) for action in menu.actions()[1:])

    monkeypatch.setattr(QtWidgets.QMenu, "exec", read_menu)
    # Only exercise menu construction. Selecting a synthetic row must not open a reader.
    with blocked_signals(run_list):
        run_list.prepareMenu(run_list.visualItemRect(item).center())
    assert captured == list(zip([f"  - {name}" for name in names], [*expected, QKeySequence()], strict=True))


def test_commands_follow_first_measurement_selection_reload_and_close(window, tmp_path, monkeypatch):
    database = (tmp_path / "availability.db").resolve()
    initialise_or_create_database_at(str(database), journal_mode="WAL")
    with closing(connect(str(database))) as writer:
        experiment = load_or_create_experiment("availability", "controls", conn=writer)
        original = _protected_artifacts(database)
        assert window.load_file(str(database))
        wait_for(lambda: not window._database_load_active)
        assert window.RunList.topLevelItemCount() == 0
        assert window.RunList.isEnabled()
        assert not window.infoBox.isEnabled()
        assert window.refreshStateLabel.text() == "Auto-refresh: off"
        for name in DATABASE_CONTROLS + REFRESH_CONTROLS:
            assert getattr(window, name).isEnabled(), name
        for name in RUN_CONTROLS + SELECTION_ACTIONS:
            assert not getattr(window, name).isEnabled(), name
        assert _protected_artifacts(database) == original

        guids = [_record_run(writer, experiment, database, offset) for offset in (11., 31.)]
        original = _protected_artifacts(database)
        window.refreshMain()
        wait_for(lambda: not window._database_refresh_active and window.RunList.topLevelItemCount() == 2)
        window.RunList.setCurrentItem(window.RunList._item_for_guid(guids[0]))
        assert window.infoBox.isEnabled()
        for name in RUN_CONTROLS + SELECTION_ACTIONS:
            assert getattr(window, name).isEnabled(), name

        window.run_idBox.setFocus()
        window.run_idBox.selectAll()
        QtTest.QTest.keyClicks(window.run_idBox, "999")
        assert not window.plotRunButton.isEnabled()
        assert not window.exportCsvButton.isEnabled()
        assert not window.exportSelectedRunsAction.isEnabled()
        window.run_idBox.selectAll()
        QtTest.QTest.keyClicks(window.run_idBox, "1")
        assert window.plotRunButton.isEnabled() and window.exportCsvButton.isEnabled()
        window.measurementBox.setText("invalid")
        assert not window.plotRunButton.isEnabled() and not window.exportCsvButton.isEnabled()
        window.measurementBox.setText("*")

        window.RunList.selectAll()
        assert not window.infoBox.isEnabled()
        assert window.exportSelectedRunsAction.isEnabled()
        assert window.exportSelectedDatabaseAction.isEnabled()
        assert not window.plotRunButton.isEnabled()
        assert not window.plotSelectedRunAction.isEnabled()

        # Hold the reload before its worker starts, then exercise cancellation.
        queued = []
        monkeypatch.setattr(window.databaseLoadThreadPool, "start", queued.append)
        assert window.load_file(str(database), force=True)
        assert queued and window._database_load_active
        window.measurementBox.setText("2")
        window.menuBar().actions()[0].menu().aboutToShow.emit()
        for name in REFRESH_CONTROLS + RUN_CONTROLS + SELECTION_ACTIONS:
            assert not getattr(window, name).isEnabled(), name
        # Already queued signals can fire after controls become unavailable.
        # No launch or export may slip through on the still-visible source.
        submissions = []
        with monkeypatch.context() as disabled:
            disabled.setattr(window.committed_reader, "submit_plot_dataset", submissions.append)
            disabled.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                             lambda *args, **kwargs: pytest.fail("unexpected file chooser"))
            window.openPlot(guids[0])
            window.open_run_preview_plot(guids[0], "signal")
            window.export_run_preview_csv(guids[0], "signal")
            window.refresh_all()
        assert not submissions
        assert not window.plot_launches.pending
        assert not window.windows
        window.cancel_database_load()
        assert not window._database_load_active
        assert window.refreshDatabaseButton.isEnabled()
        assert window.exportSelectedRunsAction.isEnabled()

        # Closing a source must not submit the focused field's pending edit.
        window.run_idBox.setFocus()
        window.run_idBox.selectAll()
        QtTest.QTest.keyClicks(window.run_idBox, "1")
        window.close_database()
        assert_no_database_actions(window)
        assert _protected_artifacts(database) == original


@pytest.mark.parametrize("action", ["single", "multi", "typed", "close"])
def test_staging_guards_the_committed_view_and_table_selection(window, tmp_path, monkeypatch, action):
    from tests.support.datahandling.trusted_plot import make_run

    first = tmp_path / "accepted.db"
    second = tmp_path / "staged.db"
    make_run(first, dimensions=1)
    make_run(first, dimensions=1)
    make_run(second, dimensions=1)
    assert window.load_file(str(first))
    wait_for(lambda: window.run_selection.run_id == 2)
    table = window.RunList
    table.setCurrentItem(table.item_for_run_id(1))
    if action == "multi":
        table.selectAll()
    if action == "typed":
        window.run_idBox.selectAll()
        QtTest.QTest.keyClicks(window.run_idBox, "2")
    selected = set(table.selected_run_ids())
    current = table.currentItem()
    current_guid = current.guid if current is not None else None
    target = window.run_idBox.text()
    commands = [getattr(window, name) for name in SELECTION_ACTIONS] + [window.infoBox]
    enabled = [command.isEnabled() for command in commands]
    original_add = table.addRuns
    interrupted = []

    def interrupt(runs, **kwargs):
        if not interrupted:
            interrupted.append(True)
            if action == "close":
                window.close_database(status=False)
                raise RuntimeError("old staging failed after close")
            window.cancel_database_load()
        return original_add(runs, **kwargs)

    monkeypatch.setattr(table, "addRuns", interrupt)
    assert window.load_file(str(second))
    wait_for(lambda: interrupted)
    if action == "close":
        assert window.committed_reader is None
        assert not window.fileTextbox.text()
        assert not table.topLevelItemCount()
        return
    assert window.fileTextbox.text() == str(first)
    assert set(table.selected_run_ids()) == selected
    current = table.currentItem()
    assert (current.guid if current is not None else None) == current_guid
    assert window.run_idBox.text() == target
    assert [command.isEnabled() for command in commands] == enabled
