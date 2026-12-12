"""A single complex projection applies across variable QCoDeS array records."""

import csv

import numpy as np
from PyQt6.QtCore import QRectF

from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_csv_precision import (
    _export_from_dialog,
    _open_csv_dialog,
)
from tests.support.windows.plot_integration import wait_for


def test_variable_arrays_keep_magnitude_readouts_statistics_and_exports(tmp_path, monkeypatch):
    x, y = np.meshgrid([1., 3., 5.], [-2., 0., 2.])
    signal = np.array([[-5., -7., 2.], [4., -8., -11.], [3+4j, 5-12j, -8-15j]])
    magnitude = np.array([[5., 7., 2.], [4., 8., 11.], [5., 13., 17.]])
    records = [
        {"x": x[:2], "slow": y[:2], "signal": signal[:2].real.copy()},
        {"x": x[2:], "slow": y[2:], "signal": signal[2:]},
    ]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (window, plot):
        assert plot.worker.result.loaded_from_sql_heatmap
        assert plot.display_param.label == "Magnitude of signal"
        np.testing.assert_array_equal(plot.dataGrid, magnitude)
        for j, i in np.ndindex(signal.shape):
            assert plot.heatmap_sample_at(x[j, i], y[j, i]) == (i, j, x[j, i], y[j, i], signal[j, i])
        plot.set_marquee_rect(QRectF(.5, -2.5, 5., 1.))
        assert "Average: 4.67" in plot._marquee_stats_text()

        dialog = _open_csv_dialog(plot)
        dialog.currentExporter.params["separator"] = "comma"
        grid = _export_from_dialog(monkeypatch, plot, dialog, tmp_path / "grid.csv", ",")
        np.testing.assert_array_equal([float(row[2]) for row in grid[1:]], magnitude.ravel())

        target = tmp_path / "raw.csv"
        monkeypatch.setattr(window, "_choose_csv_export_filename", lambda *_a, **_kw: str(target))
        window._export_measurement_csv(plot._dataset_key, ["signal"])
        task, = window._export_tasks
        wait_for(lambda: task.done)
        assert task.error is None and not task.cancelled
        with target.open(newline="", encoding="utf-8") as source:
            raw = [(float(r["x"]), float(r["slow"]), complex(r["signal"])) for r in csv.DictReader(source)]
        assert raw == list(zip(x.ravel(), y.ravel(), signal.ravel(), strict=True))
