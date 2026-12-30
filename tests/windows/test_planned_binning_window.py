"""A real plot window bins a jittered read-back run to its planned grid."""

import sys
from contextlib import contextmanager

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.parameters import ManualParameter

from qplot.tools.heatmap_resolution import resolution_details, resolution_summary
from qplot.windows.main import MainWindow
from tests._window_lifecycle import close_main_window
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    configure_temp_qplot,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.sql_heatmap import idle

SIZE = 100


def _build_jittered_database(path, *, planned):
    """A 100 x 100 scan whose fast coordinate is read back with noise."""
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    experiment = load_or_create_experiment("planned_binning", sample_name="synthetic")
    try:
        gate = ManualParameter("gate", label="Gate voltage", unit="V")
        bias = ManualParameter("bias_readback", label="Bias read-back", unit="mV")
        signal = ManualParameter("signal", label="Signal", unit="nA")
        measurement = Measurement(exp=experiment, name="jittered_readback")
        measurement.register_parameter(gate)
        measurement.register_parameter(bias)
        measurement.register_parameter(signal, setpoints=(gate, bias))
        if planned:
            measurement.set_shapes({"signal": (SIZE, SIZE)})
        setpoints = np.linspace(-1.0, 1.0, SIZE)
        with measurement.run() as datasaver:
            index = 0
            for gate_value in np.linspace(0.0, 3.0, SIZE):
                for bias_value in setpoints:
                    noise = ((((index * 37) % 23) - 11) / 11.0) * 1e-4
                    datasaver.add_result(
                        (gate, float(gate_value)),
                        (bias, float(bias_value + noise)),
                        (signal, float(np.cos(gate_value) + bias_value)),
                    )
                    index += 1
    finally:
        experiment.conn.close()


@contextmanager
def _jittered_plot(tmp_path, monkeypatch, *, planned=True, full_points=None):
    configure_temp_qplot(monkeypatch, tmp_path)
    path = tmp_path / "jittered.db"
    _build_jittered_database(path, planned=planned)
    protected = trusted_database_artifact_state(path)
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: errors.append(args))
    window = MainWindow()
    window.startupDatabaseTimer.stop()
    window.monitor.stop()
    window.config.config["user_preference"].update(confirm_close=False, confirm_close_all=False)
    if full_points is not None:
        window.config.config["runtime_settings"]["max_full_heatmap_points"] = full_points
    monkeypatch.setattr(window, "show_error", lambda *args: errors.append(args))
    try:
        assert window.load_file(str(path))
        wait_for(lambda: not window._database_load_active and window.run_selection.guid is not None)
        window.openPlot(guid=window.run_selection.guid, show=True)
        wait_for(lambda: len(window.windows) == 1)
        plot = window.windows[0]
        plot.monitor.stop()
        # Plotting 10,000 rows can be slow while the suite runs in parallel.
        wait_for(lambda: getattr(plot, "dataGrid", None) is not None, timeout=60)
        idle(plot)
        yield plot
    finally:
        close_main_window(window)
        assert not errors
        assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


@pytest.mark.parametrize("full_points", [None, 4], ids=["in_memory", "bounded_sql"])
def test_jittered_run_plots_a_filled_planned_grid(tmp_path, monkeypatch, full_points):
    with _jittered_plot(tmp_path, monkeypatch, full_points=full_points) as plot:
        grid = np.asarray(plot.dataGrid, dtype=float)
        assert grid.shape == (SIZE, SIZE)
        assert np.isfinite(grid).all()
        bias = plot.axis_data["x" if plot.axis_param["x"].name == "bias_readback" else "y"]
        np.testing.assert_allclose(bias, np.linspace(-1.0, 1.0, SIZE), atol=1e-4)
        report = plot.heatmap_resolution_report
        assert report is not None and report.planned_binned
        assert "inferred groups" in resolution_summary(report)
        assert "inferred groups" in resolution_details(report)
        assert not plot.heatmap_downsample_button.isHidden()
        tooltip = plot.heatmap_downsample_button.toolTip()
        assert "inferred groups" in tooltip and "planned shape" in tooltip
        assert "spatial averaging" not in tooltip
        assert "binned read-back" in plot.plot_status.message


def test_jittered_run_without_a_plan_keeps_its_exact_grid(tmp_path, monkeypatch):
    with _jittered_plot(tmp_path, monkeypatch, planned=False) as plot:
        assert np.asarray(plot.dataGrid).shape[0] * np.asarray(plot.dataGrid).shape[1] > SIZE * SIZE
        assert plot.heatmap_resolution_report is None or not plot.heatmap_resolution_report.planned_binned
        assert "binned read-back" not in plot.plot_status.message


def test_planned_hover_cut_marquee_and_csv_use_the_displayed_grid(tmp_path, monkeypatch):
    from PyQt6 import QtCore
    from pyqtgraph.exporters import CSVExporter

    from tests.support.windows.svg_export_integration import select_exporter

    with _jittered_plot(tmp_path, monkeypatch) as plot:
        x, y = plot.axis_data["x"], plot.axis_data["y"]
        point = QtCore.QPointF(x[40], y[30])
        scene = plot.plot.vb.mapViewToScene(point)
        plot.mouseMoved(scene)
        assert plot.pos_labels["x"].text() == plot.format_cursor_number(x[40])
        assert plot.sweep_pixel_centre("x", 40) == x[40]
        assert plot.sweep_index_at_value("y", y[30]) == 30
        plot.set_marquee_rect(QtCore.QRectF(point, QtCore.QPointF(x[42], y[32])))
        assert "cells" in plot._marquee_stats_text()
        capture = plot._capture_heatmap_csv()
        np.testing.assert_array_equal(capture.x, x)
        np.testing.assert_array_equal(capture.y, y)
        np.testing.assert_array_equal(capture.grid, plot.dataGrid)
        assert "Inferred groups" in plot._capture_heatmap_csv(descriptive=True).headers[2]
        dialog = select_exporter(plot, CSVExporter)
        try:
            assert "inferred groups" in dialog.csv_scope.text()
            assert "inferred groups" in dialog.csv_scope.toolTip()
            assert "Includes spatial averaging" not in dialog.csv_scope.text()
        finally:
            dialog.close()


def test_overlay_csv_keeps_grid_warning_after_source_loses_report(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pyqtgraph.exporters import CSVExporter

    from qplot.windows import _plot_export as export
    from qplot.windows._plot_csv_selection import CsvMeasurement
    from tests.support.windows.svg_export_integration import select_exporter

    with _jittered_plot(tmp_path, monkeypatch) as plot:
        # The retained layer still has its accepted grid. Its hidden source
        # has no accepted report after a failed redraw.
        layer = SimpleNamespace(
            data_grid=plot.dataGrid,
            csv_metadata=export.capture_heatmap_csv_metadata(plot, ("x", "y")),
        )
        chosen = CsvMeasurement("heatmap", "overlay", layer, object(), "Overlay")
        monkeypatch.setattr(export, "selected_csv_measurements", lambda *_a, **_kw: [chosen])
        dialog = select_exporter(plot, CSVExporter)
        try:
            assert "inferred groups" in dialog.csv_scope.text()
            assert "inferred groups" in dialog.csv_scope.toolTip()
        finally:
            dialog.close()
