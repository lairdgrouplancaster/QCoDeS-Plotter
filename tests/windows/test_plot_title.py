"""Plot identities remain usable when windows close or replace their source."""

from types import SimpleNamespace

from PyQt6 import QtWidgets as qtw

from qplot.windows import _window_controls
from qplot.windows._plot_title import assign_plot_title, inherit_plot_title
from tests.support.windows.mixed_plot_drops import _added, _drop
from tests.support.windows.mixed_plot_drops import mixed_plot as mixed_plot


def test_reused_settings_title_tracks_a_dropped_measurement(mixed_plot):
    _main, plot, runs = mixed_plot
    dialog = plot.open_plot_appearance_dialog()
    original = plot.windowTitle()
    assert dialog.windowTitle() == f"{original} — Plot settings"
    dialog.reject()
    added = runs["heatmap" if plot.operation_kind == "plot1d" else "line"]
    _drop(plot, added)
    _added(plot, added)
    assert plot.windowTitle() != original
    reopened = plot.open_plot_appearance_dialog()
    assert reopened.windowTitle() == f"{plot.windowTitle()} — Plot settings"


def test_shared_title_counts_runs_by_database_and_lists_every_source(qapplication, monkeypatch):
    class Plot(qtw.QMainWindow):
        def __init__(self, database, run, label, parent=None):
            super().__init__(parent)
            self._plot_source_info = (database, run, label)

    main = qtw.QMainWindow()
    window = Plot("first/data.db", 42, "conductance", main)
    main.windows = [window]
    monkeypatch.setattr(_window_controls, "main_window_for", lambda _window: main)
    try:
        item = SimpleNamespace(from_win=Plot("first/data.db", 42, "current", window))
        window.line = object()
        window.lines = {"primary": window.line, "second": item}
        number = assign_plot_title(window)
        prefix = f"Plot {number} — "
        assert window.windowTitle() == prefix + "Run 42, conductance + current"
        item.from_win = Plot("first/data.db", 47, "conductance", window)
        assign_plot_title(window)
        assert window.windowTitle() == prefix + "conductance, runs 42 and 47"
        item.from_win = Plot("second/data.db", 42, "conductance", window)
        assign_plot_title(window)
        assert window.windowTitle() == prefix + "2 measurements from 2 runs"
        menu = qtw.QMenu(window)
        _window_controls.populate_available_window_actions(window, menu)
        assert menu.actions()[-1].toolTip().splitlines() == [
            "first/data.db — Run 42, conductance",
            "second/data.db — Run 42, conductance",
        ]
        # The title counts entries, whereas refresh visits a source just once.
        window.lines["third"] = SimpleNamespace(from_win=item.from_win)
        assign_plot_title(window)
        assert window.windowTitle() == prefix + "3 measurements from 2 runs"
    finally:
        main.deleteLater()


def test_visible_numbers_are_stable_and_hidden_sources_do_not_consume_them(qapplication):
    hidden, first, second, third = [qtw.QMainWindow() for _ in range(4)]
    hidden.visible = False
    try:
        assert assign_plot_title(hidden) is None
        first_number = assign_plot_title(first)
        second_number = assign_plot_title(second)
        assert second_number == first_number + 1
        assert first.windowTitle() == f"Plot {first_number}"
        first.close()
        assert assign_plot_title(second) == second_number
        assert second.windowTitle() == f"Plot {second_number}"
        assert assign_plot_title(third) == second_number + 1
        assert hidden.windowTitle() == ""
    finally:
        for window in (hidden, first, second, third):
            window.deleteLater()


def test_replacing_a_primary_source_preserves_the_window_identity(qapplication):
    source, replacement, next_window = [qtw.QMainWindow() for _ in range(3)]
    try:
        original_number = assign_plot_title(source)
        replacement_number = assign_plot_title(replacement)
        inherit_plot_title(source, replacement)
        source.close()
        assert replacement.windowTitle() == f"Plot {original_number}"
        assert assign_plot_title(replacement) == original_number
        assert assign_plot_title(next_window) > replacement_number
    finally:
        for window in (source, replacement, next_window):
            window.deleteLater()
