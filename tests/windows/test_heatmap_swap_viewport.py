"""A detail read must apply the displayed viewport to the matching parameters."""

import numpy as np
import pytest

from qplot.windows._heatmap_viewport import AxisRanges
from qplot.windows._plot_refresh_ui import PlotRefreshUi
from tests.support.windows.differentiation_integration import held_load
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_integration import csv_rows, export_real_plot_csv
from tests.support.windows.sql_heatmap import idle, sql_heatmap, view


def _navigate(plot, bounds):
    view(plot, AxisRanges(*(bounds[plot.axis_param[axis].name] for axis in "xy")))
    plot.vb.sigRangeChangedManually.emit([True, True])
    idle(plot)


def _interrupt_swap(plot, monkeypatch, route):
    original = plot.axis_param.copy()
    if route == "error":
        errors = []

        def fail(_ui, worker):
            worker.emitter.errorOccurred.emit(RuntimeError("database is locked"))
            worker.emitter.finished.emit(False)

        with monkeypatch.context() as fault:
            fault.setattr(plot, "show_error", lambda *args: errors.append(args))
            fault.setattr(PlotRefreshUi, "submit_worker", fail)
            assert plot.set_plot_axes_swapped(True)
            idle(plot)
        assert len(errors) == 1 and "database is locked" in errors[0][-1]
    else:
        with held_load(plot, monkeypatch, False):
            assert plot.set_plot_axes_swapped(True)
            if route == "cancel":
                plot.worker.cancel()
        idle(plot)
    if route != "success":
        assert plot.plot_update_failed and plot.axis_param == original
        assert plot.axis_options["x"] == original["y"].name


def _check_sql_grid(plot, axes, bounds, path, monkeypatch):
    assert not plot.plot_update_failed
    assert [plot.axis_param[axis].name for axis in "xy"] == ["gate", "bias"]
    assert [plot.plot.getAxis(side).labelText for side in ("bottom", "left")] == [
        "Gate voltage", "Bias voltage",
    ]
    limits = plot.vb.viewRange()
    np.testing.assert_allclose(limits, [bounds["gate"], bounds["bias"]])
    gate, bias = (a[(a >= lo) & (a <= hi)] for a, (lo, hi) in zip(axes, limits, strict=True))
    np.testing.assert_allclose(plot.axis_data["x"], gate)
    np.testing.assert_allclose(plot.axis_data["y"], bias)
    grid = np.cos(gate[None, :] * 2) + np.sin(bias[:, None] * 3)
    np.testing.assert_allclose(plot.dataGrid, grid)
    assert plot.worker.result.loaded_point_count == grid.size
    assert plot.heatmap_resolution_report is None
    assert export_real_plot_csv(monkeypatch, plot, path)
    header, *rows = csv_rows(path)
    assert header == ["gate", "bias", "conductance"]
    expected = [(g, b, np.cos(2 * g) + np.sin(3 * b)) for g in gate for b in bias]
    np.testing.assert_allclose(sorted(tuple(map(float, row)) for row in rows), expected)


@pytest.mark.parametrize("route", ["error", "cancel", "success"])
@pytest.mark.parametrize("offset", [0., 10.], ids=["overlap", "disjoint"])
def test_detail_after_swap_uses_physical_ranges(tmp_path, monkeypatch, route, offset):
    axes = np.linspace(-1., 1., 41), np.linspace(offset, offset + 2, 31)
    edges = {"gate": (-1.025, 1.025), "bias": (offset - 1/30, offset + 2 + 1/30)}
    with sql_heatmap(tmp_path, monkeypatch, show=True, axes=axes) as (_, plot):
        _interrupt_swap(plot, monkeypatch, route)
        if route == "success":
            np.testing.assert_allclose(plot.vb.viewRange(), [edges["gate"], edges["bias"]])
        zoom = {"gate": (0.2, 0.9), "bias": (offset + 0.5, offset + 1.6)}
        requests = []
        submit = PlotRefreshUi.submit_worker

        def observe(ui, worker):
            requests.append((worker.heatmap_axis_ranges, worker.heatmap_full_axis_ranges))
            submit(ui, worker)

        with monkeypatch.context() as record:
            record.setattr(PlotRefreshUi, "submit_worker", observe)
            _navigate(plot, zoom)
        _check_sql_grid(plot, axes, zoom, tmp_path / "zoom.csv", monkeypatch)
        assert requests == [({"x": zoom["gate"], "y": zoom["bias"]},
                             {"x": (-1., 1.), "y": (offset, offset + 2)})]
        pan = {"gate": (0.1, 0.8), "bias": (offset + 0.6, offset + 1.7)}
        _navigate(plot, pan)
        _check_sql_grid(plot, axes, pan, tmp_path / "pan.csv", monkeypatch)
        plot.vb.autoRange_triggered.emit()
        idle(plot)
        _check_sql_grid(plot, axes, edges, tmp_path / "reset.csv", monkeypatch)


def test_interrupted_swap_reduces_only_the_visible_measurements(tmp_path, monkeypatch):
    axes = np.linspace(-1., 1., 41), np.linspace(0., 2., 31)
    with sql_heatmap(tmp_path, monkeypatch, show=True, axes=axes, grid_cells=1) as (_, plot):
        _interrupt_swap(plot, monkeypatch, "cancel")
        bounds = {"gate": (0.2, 0.9), "bias": (0.5, 1.6)}
        _navigate(plot, bounds)
        np.testing.assert_allclose(plot.vb.viewRange(), [bounds["gate"], bounds["bias"]])
        report = plot.heatmap_resolution_report
        assert report.x_range == bounds["gate"] and report.y_range == bounds["bias"]
        assert report.displayed.cells == 1 and report.aggregated_rows == 238
        expected = np.mean([np.cos(2 * g) + np.sin(3 * b) for g in axes[0] for b in axes[1]
                            if 0.2 <= g <= 0.9 and 0.5 <= b <= 1.6])
        np.testing.assert_allclose(plot.dataGrid, [[expected]])
        path = tmp_path / "reduced.csv"
        assert export_real_plot_csv(monkeypatch, plot, path)
        header, cell = csv_rows(path)
        assert header == ["gate", "bias", "conductance"]
        np.testing.assert_allclose(np.array(cell, float), [plot.axis_data["x"][0], plot.axis_data["y"][0], expected])


def test_cached_zoom_after_cancelled_swap_keeps_original_samples(tmp_path, monkeypatch):
    x = np.arange(2000, dtype=float)
    records = [{"x": x, "slow": x + 5000., "signal": 2 * x + 3}]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        idle(plot)
        assert plot.heatmap_resolution_report.reduced
        _interrupt_swap(plot, monkeypatch, "cancel")
        for start in (100, 220):
            bounds = {"x": (start, start + 3), "slow": (start + 5000, start + 5003)}
            if start == 100:
                # An explicit retry must also preserve a manual zoom on the retained map.
                view(plot, AxisRanges(bounds["x"], bounds["slow"]))
                plot.refresh_plot_data()
                idle(plot)
            else:
                _navigate(plot, bounds)
            assert not plot.worker.read_data and not plot.worker.result.loaded_from_sql_heatmap
            assert plot.heatmap_resolution_report is None
            assert plot.axis_param["x"].name == "slow"
            np.testing.assert_array_equal(plot.axis_data["x"], x[start:start+4] + 5000.)
            np.testing.assert_array_equal(plot.axis_data["y"], x[start:start+4])
            np.testing.assert_array_equal(plot.dataGrid.diagonal(), 2 * x[start:start+4] + 3)
            plot.vb.autoRange_triggered.emit()
            idle(plot)
            assert plot.heatmap_resolution_report.reduced
