"""Plots and raw exports describe the same physical scan in different orders."""

import csv
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
from PyQt6 import QtWidgets

from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.trusted_plot import TrustedPlotDataset
from qplot.windows._database_detail_state import detail_channel
from qplot.windows._heatmap_viewport import AxisRanges
from tests._window_lifecycle import wait_for_exports
from tests.support.windows.differentiation_integration import operation_option
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_csv_precision import (
    _export_from_dialog,
    _open_csv_dialog,
)
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    csv_rows,
    export_real_plot_csv,
    force_snapshot_fallback,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.sql_heatmap import idle, view
from tests.support.workers.measurement_routes import (
    ENCODINGS,
    NAMES,
    assert_grid,
    reference,
    scan,
    write_records,
    write_scan,
)

_SEED = os.environ.get("QPLOT_STRESS_SEED")
_CASES = [("scalar", True), ("row", False)]
if _SEED is not None:
    _CASES = [(encoding, live) for encoding in ENCODINGS for live in (False, True)]


def _published(plot):
    return (plot.display_synchronized and not plot.worker.running
            and not plot._refresh_pending and not plot._refresh_pending_scheduled)


def _check_display(plot, route, expected, *, atol=0):
    assert (plot.axis_param["x"].unit, plot.axis_param["y"].unit,
            plot.display_param.unit) == ("Hz", "mV", "nA")
    assert_grid(route, plot.axis_data, plot.dataGrid, expected, atol=atol)
    for j, y in enumerate(expected.y):
        for i, x in enumerate(expected.x):
            sample = plot.heatmap_sample_at(x, y)
            assert sample[:4] == (i, j, x, y), (route, sample)
            np.testing.assert_allclose(sample[4], expected.values[j, i], rtol=0, atol=atol,
                                       err_msg=f"{route} cursor at x={x}, y={y}")


@pytest.mark.parametrize("encoding,live", _CASES)
def test_measurement_and_plot_exports(tmp_path, main, monkeypatch, encoding, live):
    window, errors = main
    route = f"{encoding}, live={live}, seed={_SEED}"
    points = scan(None if _SEED is None else int(_SEED))
    path = tmp_path / "measurement.db"
    if not live:
        force_snapshot_fallback(monkeypatch)
    run_id, _ = write_scan(path, points, encoding, live=live, shaped=not live)
    protected = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and not detail_channel(window).active)
    window.monitor.stop()
    assert not errors
    assert window.run_selection.run_id == run_id
    window.measurementBox.setText("1")
    window.plotRunButton.click()
    wait_for(lambda: errors or len(window.windows) == 1)
    assert not errors
    plot = window.windows[0]
    wait_for(lambda: _published(plot))
    assert isinstance(plot.ds, TrustedPlotDataset) == live
    plot.spinBox.setValue(0)
    plot.monitor.stop()
    _check_display(plot, route, reference(points))

    previous = plot.worker
    operation_option(plot, "Subtract Row Mean").input.click()
    plot.oper_widget.apply_but.click()
    wait_for(lambda: plot.worker is not previous and _published(plot))
    # One floating-point row mean and subtraction on readings below 1,000 nA.
    tolerance = 2 * np.spacing(1000.)
    expected = reference(points, subtract_row=True)
    _check_display(plot, route, expected, atol=tolerance)

    dialog = _open_csv_dialog(plot)
    dialog.currentExporter.params["separator"] = "comma"
    rows = _export_from_dialog(monkeypatch, plot, dialog, tmp_path / "plot.csv", ",")
    exported = np.array([[float(v) if v else np.nan for v in row] for row in rows[1:]])
    np.testing.assert_array_equal(exported[:, 0], np.tile(expected.x, len(expected.y)))
    np.testing.assert_array_equal(exported[:, 1], np.repeat(expected.y, len(expected.x)))
    np.testing.assert_allclose(exported[:, 2], expected.values.ravel(), rtol=0, atol=tolerance)

    # Raw CSV retains each original visit in acquisition order, even after Apply.
    raw = tmp_path / "raw.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(raw), ""))
    window.exportCsvButton.click()
    wait_for_exports(window)
    assert not errors
    with raw.open(newline="", encoding="utf-8") as stream:
        recorded = [tuple(float(row[name]) for name in NAMES) for row in csv.DictReader(stream)]
    assert recorded == points, route
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


@pytest.mark.parametrize("live", [False, True])
def test_zoom_from_buffered_overview_retains_every_edge(tmp_path, main, monkeypatch, live):
    window, errors = main
    path = tmp_path / "edges.db"
    if not live:
        force_snapshot_fallback(monkeypatch)
    # An interrupted raster ends part way through the last observed row.
    y, x = np.divmod(np.arange(12 * 14 - 4), 14)
    z = 100 * y + x + 10_000 * (x == 0)
    _, guid = write_records(path, [(y, x, z)], "full", live=live, shape=(20, 14))
    protected = trusted_database_artifact_state(path)
    window.config.config["runtime_settings"].update(max_full_heatmap_points=36, max_heatmap_grid_cells=36)
    assert window.load_file(str(path))
    wait_for(lambda: window.run_selection.guid == guid)
    window.monitor.stop()
    window.openPlot(guid=guid, show=True)
    wait_for(lambda: len(window.windows) == 1)
    plot = window.windows[0]
    plot.monitor.stop()
    idle(plot)
    assert isinstance(plot.ds, TrustedPlotDataset) == live
    assert plot.worker.result.loaded_from_sql_heatmap and not plot.worker.result.aggregated_heatmap_source
    assert plot.dataGrid.size <= 36
    assert plot.plot_status.message.startswith(f"Loaded {len(z)} points in ")

    for left, bottom in [(0, 0), (10, 0), (10, 8), (0, 8)]:
        view(plot, AxisRanges((left - .5, left + 3.5), (bottom - .5, bottom + 3.5)))
        plot.vb.sigRangeChangedManually.emit([True, True])
        idle(plot)
        expected = {(a, b): v for a, b, v in zip(x, y, z, strict=True)
                    if left <= a <= left + 3 and bottom <= b <= bottom + 3}
        actual = {(a, b): plot.dataGrid[j, i] for j, b in enumerate(plot.axis_data["y"])
                  for i, a in enumerate(plot.axis_data["x"]) if np.isfinite(plot.dataGrid[j, i])}
        assert actual == expected
        for (a, b), value in expected.items():
            assert plot.heatmap_sample_at(a, b)[2:] == (a, b, value)
        target = tmp_path / f"{left}-{bottom}.csv"
        assert export_real_plot_csv(monkeypatch, plot, target)
        rows = csv_rows(target)
        assert {(float(a), float(b)): float(v) for a, b, v in rows[1:] if v} == expected
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


def test_reduced_hover_uses_physical_edge_before_rounding_centres(tmp_path, main, monkeypatch):
    # Even correctly rounded display centres have a midpoint one float too low.
    window, errors = main
    path = tmp_path / "midpoint.db"
    hi = .027
    midpoint = hi / 2
    prior = np.nextafter(midpoint, 0.)
    x = np.linspace(0, hi, 7)
    x[3] = prior
    z = np.array([0, 0, 0, 120, 0, 0, 0])
    _, guid = write_records(path, [(np.repeat(np.arange(3), 7), np.tile(x, 3), np.tile(z, 3))],
                             "scalar", live=True)
    protected = trusted_database_artifact_state(path)
    window.config.config["runtime_settings"].update(max_full_heatmap_points=20, max_heatmap_grid_cells=2)
    assert window.load_file(str(path))
    wait_for(lambda: window.run_selection.guid == guid)
    window.monitor.stop()
    window.openPlot(guid=guid, show=True)
    wait_for(lambda: len(window.windows) == 1)
    plot = window.windows[0]
    plot.monitor.stop()
    idle(plot)
    assert plot.heatmap_sample_at(prior, 1.)[0] == 0
    assert plot.heatmap_sample_at(midpoint, 1.)[0] == 1
    assert plot.plot_status.message.startswith("Loaded 2 aggregated cells in ")
    np.testing.assert_array_equal(plot.dataGrid, [[30., 0.]])
    target = tmp_path / "midpoint.csv"
    assert export_real_plot_csv(monkeypatch, plot, target)
    np.testing.assert_array_equal(np.array(csv_rows(target)[1:], float)[:, [0, 2]],
                                  np.column_stack((plot.axis_data["x"], [30., 0.])))
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


@pytest.mark.parametrize("action", ["run list", "plot", "cut"])
def test_first_wal_closes_plots_without_claiming_main_replacement(main, tmp_path, monkeypatch, action):
    window, errors = main
    path = tmp_path / "idle.db"
    _, guid = write_scan(path, scan(), "scalar", live=True)
    window.spinBox.setValue(0)
    assert window.load_file(str(path))
    wait_for(lambda: window.run_selection.guid == guid)
    window.openPlot(guid=guid, show=True)
    wait_for(lambda: len(window.windows) == 1)
    plot, = window.windows
    idle(plot)
    before = database_instance(path)
    assert not Path(f"{path}-wal").exists()
    messages = []
    show = window.show_status

    def record(message, timeout=5000):
        messages.append(message)
        show(message, timeout)

    monkeypatch.setattr(window, "show_status", record)
    # A second application can create sidecars simply by reading the same file.
    with closing(sqlite3.connect(path)) as visitor:
        visitor.execute("SELECT count(*) FROM runs").fetchone()
        assert Path(f"{path}-wal").exists() and database_instance(path).identity == before.identity
        if action == "run list":
            window.refreshDatabaseButton.click()
        elif action == "plot":
            plot.refreshWindow(force=True)
        else:
            plot.show_hover_pixel_outline(1, 1)
            plot.openSweep("h")
        wait_for(lambda: not window.windows and window.run_selection.guid == guid
                 and not window._database_load_active)
        assert not errors
        assert not any("replaced" in message.lower() for message in messages)
        assert any("SQLite sidecars changed" in message and "plots closed" in message.lower()
                   and "reloaded" in message.lower() for message in messages)
        assert not window.replacement_warning()
