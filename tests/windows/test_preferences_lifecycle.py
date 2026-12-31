"""Disposable modal dialogs release their Qt ownership after dismissal."""

import pytest
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw

from qplot.tools.heatmap_resolution import HeatmapResolutionReport
from qplot.windows._heatmap_resolution_ui import HeatmapResolutionUi
from qplot.windows._plot_feedback import PlotWindowFeedbackMixin
from qplot.windows._plotWin import plotWidget
from qplot.windows._preferences import PreferencesDialog
from qplot.windows.main import MainWindow
from tests._window_lifecycle import close_main_window
from tests.support.windows.plot_integration import configure_temp_qplot


class DialogOwner(PlotWindowFeedbackMixin, qtw.QMainWindow):
    """Qt owner for production modal factories that need no measurement data."""

    show_preferences_dialog = plotWidget.show_preferences_dialog
    open_custom_plot_area_size_dialog = plotWidget.open_custom_plot_area_size_dialog

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.visible = True
        self.widget = qtw.QWidget(self)
        self.resolution_ui = HeatmapResolutionUi(self)
        self.resolution_ui.sync(HeatmapResolutionReport(sampled=True))
        self.resize_requests = []

    def show_heatmap_downsample_dialog(self):
        self.resolution_ui.show()

    def _current_plot_area_size(self):
        return QtCore.QSize(640, 480)

    def resize_plot_area(self, width, height):
        self.resize_requests.append((width, height))

    def apply_current_settings(self):
        pass


@pytest.fixture
def dialog_owners(tmp_path, monkeypatch, qapplication):
    configure_temp_qplot(monkeypatch, tmp_path)
    main = MainWindow()
    main.startupDatabaseTimer.stop()
    main.monitor.stop()
    plot = DialogOwner(main.config)
    try:
        yield main, plot
    finally:
        plot.hide()
        plot.deleteLater()
        close_main_window(main)


@pytest.mark.parametrize("page_label", ["Performance", "Processing"])
@pytest.mark.parametrize("metadata, control", [
    ({"source_aggregated": True, "source_row_count": 25, "full_resolution_point_limit": 10},
     "maxFullHeatmapPointsSpin"),
    ({"grid_binned": True, "grid_cell_limit_reached": True}, "maxHeatmapGridCellsSpin"),
    ({"grid_binned": True}, None),
])
def test_adjust_heatmap_limits_focuses_the_displayed_reports_setting(
        dialog_owners, qapplication, monkeypatch, page_label, metadata, control):
    _, plot = dialog_owners
    ui = plot.resolution_ui
    ui.show()
    ui.sync(HeatmapResolutionReport.from_metadata(metadata))
    observed = []
    original_exec = PreferencesDialog.exec
    select_page = PreferencesDialog.select_page

    def rename_and_select(dialog, *args):
        tabs = dialog.tabs
        index = next(i for i in range(tabs.count()) if tabs.tabText(i) == "Performance")
        tabs.setTabText(index, page_label)
        select_page(dialog, *args)

    def inspect_preferences(dialog):
        def inspect_and_close():
            page = dialog.tabs.currentWidget()
            target = getattr(dialog, control) if control else dialog.tabs.tabBar()
            observed.append((dialog.tabs.tabText(dialog.tabs.currentIndex()), dialog.focusWidget() is target,
                             page.verticalScrollBar().value(), dialog.apply_button.isEnabled()))
            dialog.reject()

        QtCore.QTimer.singleShot(0, inspect_and_close)
        return original_exec(dialog)

    monkeypatch.setattr(PreferencesDialog, "select_page", rename_and_select)
    monkeypatch.setattr(PreferencesDialog, "exec", inspect_preferences)
    plot.findChild(qtw.QPushButton, "openHeatmapLimitPreferencesButton").click()
    qapplication.processEvents()
    assert observed == [(page_label, True, 0, False)]


# The error-dialog cases answer and destroy real dialogs.
@pytest.mark.parametrize("factory", [
    "main_preferences", "plot_preferences",
    pytest.param("main_error", marks=pytest.mark.modal_dialogs),
    pytest.param("plot_error", marks=pytest.mark.modal_dialogs),
    "plot_size", "heatmap_downsample",
])
@pytest.mark.parametrize("accepted", [False, True])
def test_disposable_dialog_is_destroyed_after_return(dialog_owners, qapplication, factory, accepted):
    main, plot = dialog_owners
    owner = main if factory.startswith("main_") else plot
    destroyed = []
    for iteration in range(2):
        def dismiss():
            dialog = owner.resolution_ui._dialog if factory == "heatmap_downsample" else qapplication.activeModalWidget()
            assert isinstance(dialog, qtw.QDialog)
            dialog.destroyed.connect(lambda: destroyed.append(True))
            if accepted and isinstance(dialog, PreferencesDialog):
                dialog.themeCombo.setCurrentIndex(dialog.themeCombo.findData("dark"))
                assert dialog.apply_preferences()
            dialog.accept() if accepted else dialog.reject()

        if factory != "heatmap_downsample":
            QtCore.QTimer.singleShot(0, dismiss)
        if factory.endswith("preferences"):
            owner.show_preferences_dialog()
        elif factory.endswith("error"):
            owner.show_error("Lifecycle test", "Dismiss this temporary diagnostic.", "Details")
        elif factory == "plot_size":
            owner.open_custom_plot_area_size_dialog()
        elif factory == "heatmap_downsample":
            owner.show_heatmap_downsample_dialog()
            assert not owner.resolution_ui._dialog.isModal()
            owner.show_heatmap_downsample_dialog()
            assert len(owner.findChildren(qtw.QDialog)) == 1
            dismiss()
        qapplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        qapplication.processEvents()
        assert len(destroyed) == iteration + 1, f"{factory} retained its dismissed dialog"
        assert owner.findChildren(qtw.QDialog) == []
    if factory == "plot_size" and accepted:
        assert plot.resize_requests == [(640, 480), (640, 480)]
    if factory.endswith("preferences") and accepted:
        assert main.config.get("user_preference.theme") == "dark"


@pytest.mark.parametrize("factory", ["main_preferences", "plot_preferences"])
def test_disposable_dialog_is_destroyed_if_exec_raises(dialog_owners, qapplication, monkeypatch, factory):
    main, plot = dialog_owners
    owner = main if factory.startswith("main_") else plot
    destroyed = []

    def fail_exec(dialog):
        dialog.destroyed.connect(lambda: destroyed.append(True))
        raise RuntimeError("Modal event loop failed")

    monkeypatch.setattr(qtw.QDialog, "exec", fail_exec)
    with pytest.raises(RuntimeError, match="Modal event loop failed"):
        owner.show_preferences_dialog()
    qapplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    qapplication.processEvents()
    assert destroyed == [True]
    assert owner.findChildren(qtw.QDialog) == []


def test_repeat_only_report_updates_open_warning_and_tooltip(dialog_owners):
    _, plot = dialog_owners
    ui = plot.resolution_ui
    ui.show()
    dialog = plot.findChild(qtw.QDialog)
    assert "reduced" in dialog.windowTitle()
    ui.sync(HeatmapResolutionReport(aggregated=True, repeated_site_cells=1, occupied_cells=2))
    assert "repeated" in ui.button.toolTip().lower()
    assert "downsample" not in ui.button.toolTip().lower()
    assert "reduced" not in dialog.windowTitle().lower()
    ui.sync(HeatmapResolutionReport(binned=True, spatial_mean=True))
    assert "spatial averaging" in ui.button.toolTip().lower()
    assert "reduced" in dialog.windowTitle()
    dialog.close()
