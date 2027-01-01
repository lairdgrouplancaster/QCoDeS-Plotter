"""Cursor precision is validated, persisted, and used for every readout."""

from types import SimpleNamespace

import pyqtgraph as pg
import pytest
from jsonschema import ValidationError
from PyQt6 import QtCore, sip
from PyQt6 import QtWidgets as qtw

from qplot.configuration.config import config
from qplot.windows._plotWin import plotWidget
from qplot.windows._preferences import CURSOR_SIGNIFICANT_FIGURES_KEY, PreferencesDialog
from qplot.windows._window_controls import main_window_for
from qplot.windows.plot2d import plot2d
from tests.support.windows.complex_plots import complex_window as complex_window
from tests.support.windows.complex_plots import open_plot
from tests.support.windows.native_transform_labels import (
    no_callback_errors as no_callback_errors,
)
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.plot_overlay_integration import loaded_plot as loaded_plot


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "default_path", str(tmp_path))
    monkeypatch.setattr(config, "default_file", str(tmp_path / "config.json"))
    return config()


def test_preference_persists_and_restores_default(cfg, monkeypatch):
    dialog = PreferencesDialog(cfg)
    try:
        assert dialog.cursorSignificantFiguresSpin.value() == 6
        dialog.cursorSignificantFiguresSpin.setValue(9)
        assert dialog.apply_preferences()
        assert config().get(CURSOR_SIGNIFICANT_FIGURES_KEY) == 9
        monkeypatch.setattr("qplot.windows._preferences.confirm_action", lambda *args, **kwargs: True)
        dialog.tabs.setCurrentIndex(1)
        assert dialog.restore_defaults()
        assert dialog.cursorSignificantFiguresSpin.value() == 6
        assert dialog.apply_preferences()
        assert config().get(CURSOR_SIGNIFICANT_FIGURES_KEY) == 6
    finally:
        dialog.close()


@pytest.mark.parametrize("value", [0, 18, 6.5, "6", True])
def test_invalid_precision_is_rejected(cfg, value):
    with pytest.raises(ValidationError):
        cfg.update(CURSOR_SIGNIFICANT_FIGURES_KEY, value)
    assert config().get(CURSOR_SIGNIFICANT_FIGURES_KEY) == 6


@pytest.mark.parametrize("heatmap", [False, True])
@pytest.mark.parametrize("figures, expected", [(6, " 1.23457e+00"), (3, " 1.23e+00"), (1, " 1e+00")])
def test_free_and_heatmap_readouts(cfg, heatmap, figures, expected):
    cfg.update(CURSOR_SIGNIFICANT_FIGURES_KEY, figures)
    point = QtCore.QPointF(1.23456789, 1.23456789)
    host = SimpleNamespace(
        config=cfg,
        plot=SimpleNamespace(
            sceneBoundingRect=lambda: QtCore.QRectF(0, 0, 10, 10),
            vb=SimpleNamespace(mapSceneToView=lambda pos: pos),
        ),
        pos_labels={axis: qtw.QLabel() for axis in ("x", "y", "z") if heatmap or axis != "z"},
        view_to_data=lambda axis, value: value,
        _set_cursor_index_label=lambda text: None,
        _nearest_1d_array_index=lambda value: None,
        _clear_cursor_highlight=lambda: None,
        _highlight_cursor_heatmap=lambda: None,
        heatmap_scene_sample=lambda view, pos: (0, 0, pos.x(), pos.y(), pos.x()),
        formatNum=plotWidget.formatNum,
    )
    host.format_cursor_number = lambda value: plotWidget.format_cursor_number(host, value)
    plotWidget.mouseMoved(host, point)
    assert host.pos_labels["x"].text() == expected
    assert host.pos_labels["y"].text() == expected
    if heatmap:
        assert host.pos_labels["z"].text() == expected


@pytest.mark.parametrize("snapped", [False, True])
def test_existing_plot_updates_when_precision_is_applied(loaded_plot, snapped):
    window = loaded_plot
    window.show()
    window.snap_to_trace_action.setChecked(snapped)
    window.line.setData(x=[1.23456789, 2.0], y=[1.23456789, 2.0])
    owner = window.line.getViewBox()
    owner.setRange(xRange=(1, 3), yRange=(1, 3), padding=0)
    qtw.QApplication.processEvents()
    point = owner.mapViewToScene(QtCore.QPointF(1.23456789, 1.23456789))
    window.mouseMoved(point)
    assert window.pos_labels["x"].text() == " 1.23457e+00"
    window.config.update(CURSOR_SIGNIFICANT_FIGURES_KEY, 3)
    window.apply_current_settings()
    assert window.pos_labels["x"].text() == " 1.23e+00"
    assert window.pos_labels["y"].text() == " 1.23e+00"


@pytest.mark.parametrize("snapped", [False, True])
@pytest.mark.parametrize("origin", ["main", "plot"])
def test_modal_preferences_reformat_retained_coordinates_without_hover(
    loaded_plot, no_callback_errors, snapped, origin,
):
    plot = loaded_plot
    plot.resize(900, 600)
    plot.show()
    plot.snap_to_trace_action.setChecked(snapped)
    plot.line.setData(x=[1.23456789, 2.0], y=[1.23456789, 2.0])
    view = plot.line.getViewBox()
    view.setRange(xRange=(1, 3), yRange=(1, 3), padding=0)
    qtw.QApplication.processEvents()
    plot.plot.scene().sigMouseMoved.emit(view.mapViewToScene(QtCore.QPointF(1.23456789, 1.23456789)))
    assert plot.pos_labels["x"].text() == " 1.23457e+00"
    assert plot._hover_highlight.active_item is (plot.line if snapped else None)
    qtw.QApplication.sendEvent(plot.widget.viewport(), QtCore.QEvent(QtCore.QEvent.Type.Leave))
    owner = main_window_for(plot) if origin == "main" else plot

    for figures, expected in ((3, " 1.23e+00"), (9, " 1.23456789e+00")):
        def apply_and_close(figures=figures):
            dialog = qtw.QApplication.activeModalWidget()
            try:
                dialog.cursorSignificantFiguresSpin.setValue(figures)
                dialog.apply_button.click()
            finally:
                dialog.reject()

        QtCore.QTimer.singleShot(0, apply_and_close)
        owner.show_preferences_dialog()
        qtw.QApplication.processEvents()
        assert config().get(CURSOR_SIGNIFICANT_FIGURES_KEY) == figures
        for role in ("x", "y"):
            assert plot.pos_labels[role].text() == expected
        assert plot._hover_highlight.active_item is None
        assert plot.snap_marker is None or plot.snap_marker.scene() is None


def test_complex_slice_reformats_depth_and_value_but_leaves_cleared_fields_empty(
    complex_window, no_callback_errors,
):
    main, guid, params, _values = complex_window
    plot = open_plot(main, guid, params["S12"])
    plot.mouseMoved(plot.vb.mapViewToScene(QtCore.QPointF(5., 1.)))
    qtw.QApplication.sendEvent(plot.widget.viewport(), QtCore.QEvent(QtCore.QEvent.Type.Leave))
    main.config.update(CURSOR_SIGNIFICANT_FIGURES_KEY, 3)
    main.apply_current_settings()
    assert plot.pos_labels["depth"].text().strip() == "0.00e+00"
    assert plot.pos_labels["z"].text() == "7.00e+00 + 4.00e+00i"
    assert "0.00e+00, 7.00e+00 + 4.00e+00i" in plot.cursor_readout.toolTip()
    plot._reset_heatmap_hover()
    assert plot.pos_labels["z"].text() == ""
    main.config.update(CURSOR_SIGNIFICANT_FIGURES_KEY, 5)
    main.apply_current_settings()
    assert plot.pos_labels["z"].text() == ""
    assert plot.pos_labels["depth"].text().strip() == "0.0000e+00"


@pytest.mark.parametrize("window_type", [plotWidget, plot2d])
@pytest.mark.parametrize("point_count", [101, 10_000_000])
def test_coordinate_fields_have_equal_stable_fixed_widths(cfg, no_callback_errors, window_type, point_count):
    window = window_type.__new__(window_type)
    qtw.QMainWindow.__init__(window)
    widget = pg.PlotWidget()
    window.widget = widget
    window.setCentralWidget(widget)
    window.plot = widget.getPlotItem()
    window.config = cfg
    window.axis_data = {"x": range(point_count)}
    if window_type is plot2d:
        window.dataGrid = SimpleNamespace(shape=(12, point_count))
    window._install_plot_control_view_range_preserver = lambda: None
    window._init_heatmap_downsample_warning_button = lambda: None
    try:
        plotWidget.initLabels(window)
        window.resize(1200, 400)
        window.show()
        for figures in (1, 6, 17):
            cfg.update(CURSOR_SIGNIFICANT_FIGURES_KEY, figures)
            window.apply_cursor_label_widths()
            labels = [window.pos_labels[axis] for axis in ("x", "y", "z")
                      if axis in window.pos_labels]
            qtw.QApplication.processEvents()
            widths = {label.minimumWidth() for label in labels}
            assert len(widths) == 1
            index_label = window.pos_labels["index"]
            assert index_label.minimumWidth() == index_label.maximumWidth()
            largest_index = f"[{point_count - 1},11]" if window_type is plot2d else f"[{point_count - 1}]"
            # Fit the largest index without the old blanket seven-digit padding.
            metrics = index_label.fontMetrics()
            assert metrics.horizontalAdvance(largest_index) <= index_label.width()
            if point_count == 101:
                old_capacity = "[9999999,9999999]" if window_type is plot2d else "[9999999]"
                assert index_label.width() < metrics.horizontalAdvance(old_capacity)
            assert index_label.alignment() & QtCore.Qt.AlignmentFlag.AlignLeft
            positions = None
            for index, value in zip(
                ("[0,0]" if window_type is plot2d else "[0]", largest_index, ""),
                (0.0, -1.23456789e-98, 1.7976931348623157e98),
                strict=True,
            ):
                window._set_cursor_index_label(index)
                assert index_label.text() == index
                assert index_label.fontMetrics().horizontalAdvance(index_label.text()) <= index_label.width()
                for axis, label in window.pos_labels.items():
                    if axis in ("x", "y", "z"):
                        label.setText(window.format_cursor_number(value))
                qtw.QApplication.processEvents()
                assert all(label.fontMetrics().horizontalAdvance(label.text()) <= label.width()
                           for label in labels)
                current = [label.geometry().x() for label in labels]
                if positions is not None:
                    assert current == positions
                positions = current
            for value in (-1.23456789e-308, 1.7976931348623157e308):
                for label in labels:
                    label.setText(window.format_cursor_number(value))
                qtw.QApplication.processEvents()
                assert all(label.fontMetrics().horizontalAdvance(label.text()) <= label.width()
                           for label in labels)
    finally:
        window.hide()
        sip.delete(window)


def test_coordinate_baseline_tracks_run_description(loaded_plot, no_callback_errors):
    plot = loaded_plot
    plot.resize(1200, 400)
    plot.show()
    trace = plot.trace_label
    toolbar = plot.toolbarCo_ord

    def baseline(label):
        metrics = label.fontMetrics()
        y = (label.height() - metrics.height()) // 2 + metrics.ascent()
        return label.mapTo(toolbar, QtCore.QPoint(0, y)).y()

    # Leave space for both fonts even when the offscreen style uses identical metrics.
    for height in (36, 48):
        trace.setMinimumHeight(height)
        # The trace grows immediately. Qt posts the toolbar layout that
        # resizes its sibling readout for a later event-loop iteration.
        wait_for(lambda: plot.cursor_readout.height() >= trace.minimumHeight())
        for label in plot.pos_labels.values():
            assert abs(baseline(label) - baseline(trace)) <= 1


def test_index_space_includes_overlays_and_grows_with_live_data(loaded_plot, no_callback_errors):
    window = loaded_plot
    window.show()
    # A retained overlay may be much longer than the primary trace. Its full
    # sample count must reserve space even while the cursor is on the primary.
    samples = range(10_001)
    overlay = pg.PlotDataItem(list(samples))
    overlay.from_win = window
    window.lines["long_overlay"] = overlay
    try:
        positions = []
        for index in ("[0]", "[10000]", "[1]", ""):
            window._set_cursor_index_label(index)
            qtw.QApplication.processEvents()
            positions.append(window.pos_labels["x"].x())
        assert len(set(positions)) == 1
        label = window.pos_labels["index"]
        width = label.width()
        assert label.fontMetrics().horizontalAdvance("[10000]") <= width
        overlay.setData(list(range(100_001)))
        window.trace_updated.emit()
        qtw.QApplication.processEvents()
        assert label.width() > width
        assert label.fontMetrics().horizontalAdvance("[100000]") <= label.width()
    finally:
        del window.lines["long_overlay"]


def test_cleared_coordinates_retire_current_readout_tooltip(loaded_plot):
    plot = loaded_plot
    plot.pos_labels["x"].setText(" 3.00000e-01")
    assert "3.00000e-01" in plot.cursor_readout.toolTip()
    plot.plot.ctrl.subtractMeanCheck.click()
    assert not plot.pos_labels["x"].text()
    assert "Current:" not in plot.cursor_readout.toolTip()


@pytest.mark.parametrize("source", ["S11", "S21", "cut", "S12"])
def test_compact_cursor_shows_complete_numbers_or_ellipsis(complex_window, source):
    main, guid, params, _ = complex_window
    plot = open_plot(main, guid, params["S21" if source == "cut" else source])
    if source == "cut":
        plot.show_hover_pixel_outline(1, 1)
        plot.openSweep("h")
        wait_for(lambda: len(main.windows) == 2)
        plot = main.windows[-1]
        wait_for(lambda: plot.worker is not None and not plot.worker.running)
    for description in ("G vs V", "Differential conductance vs Electrostatic gate voltage"):
        plot.trace_label.setText(f"Run 12345: {description}")
        for width in (428, 601, 802, 1200):
            plot.resize(width, 480)
            for key, field in plot.pos_labels.items():
                field.setText("[2]" if key == "index" else "-5.20000e-01")
            for _ in range(3):
                qtw.QApplication.processEvents()
            for field in plot.pos_labels.values():
                if field.isHidden():
                    continue
                visible = field.visibleRegion().boundingRect().width()
                assert visible >= field.fontMetrics().horizontalAdvance("…")
                assert visible == field.width()
                if field.text() != "[2]":
                    painted = field.display_text()
                    assert painted in ("-5.20000e-01", "…")
                    assert field.fontMetrics().horizontalAdvance(painted) <= visible
                    if width == 1200:
                        assert painted == field.text()
            assert plot.trace_label.display_text().startswith("Run 12345")
            assert "-5.20000e-01" in plot.cursor_readout.toolTip()
