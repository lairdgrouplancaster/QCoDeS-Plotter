"""Plots and raw exports describe the same physical scan in different orders."""

import csv
import os

import numpy as np
import pytest
from PyQt6 import QtWidgets

from qplot.datahandling.trusted_plot import TrustedPlotDataset
from qplot.windows._database_detail_state import detail_channel
from tests._window_lifecycle import wait_for_exports
from tests.support.windows.differentiation_integration import operation_option
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_csv_precision import (
    _export_from_dialog,
    _open_csv_dialog,
)
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    force_snapshot_fallback,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.workers.measurement_routes import (
    ENCODINGS,
    NAMES,
    assert_grid,
    reference,
    scan,
    write_scan,
)

_SEED = os.environ.get("QPLOT_STRESS_SEED")
_CASES = [("scalar", True), ("row", False)]
if _SEED is not None:
    _CASES = [(encoding, live) for encoding in ENCODINGS for live in (False, True)]


def _published(plot):
    return (plot._qplot_display_synchronized and not plot.worker.running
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
