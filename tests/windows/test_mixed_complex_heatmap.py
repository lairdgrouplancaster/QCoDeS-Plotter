"""A single complex projection applies across variable QCoDeS array records."""

import csv

import numpy as np
from PyQt6.QtCore import QPointF, QRectF

from qplot.windows._export_tasks import owner_export_tasks
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_csv_precision import (
    _export_from_dialog,
    _open_csv_dialog,
)
from tests.support.windows.plot_integration import wait_for


def test_hover_preserves_both_separable_interior_setpoints(tmp_path, monkeypatch):
    # Four steps leave a representable midpoint separate from both centres.
    first, second = 0.7, 0.7 + 4 * np.spacing(0.7)
    x, y = np.meshgrid([0.2, first, second, 1.3], [-1., 3.])
    signal = np.array([[3+4j, 5-12j, 8+15j, 7-24j], [5j, -13j, -17j, 25j]])
    records = [{"x": x, "slow": y, "signal": signal}]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        np.testing.assert_allclose(plot.dataGrid, [[5, 13, 17, 25]] * 2)
        for i, position in ((2, 0.87), (1, 0.6)):
            plot.mouseMoved(plot.vb.mapViewToScene(QPointF(position, -1.)))
            assert plot.pos_labels["z"].text().endswith("i")
            assert plot.heatmap_sample_at(position, -1.) == (i, 0, x[0, i], -1., signal[0, i])


def test_repeated_complex_cells_share_mean_with_statistics_and_plot_csv(tmp_path, monkeypatch):
    records = [{"x": np.array([0, 1, 0, 1]), "slow": np.full(4, y),
                "signal": np.array([1, -1+1j, -3, -1-1j])} for y in range(2)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        np.testing.assert_array_equal(plot.dataGrid, np.ones((2, 2)))
        assert plot.heatmap_sample_at(0., 0.) == (0, 0, 0., 0., -3+0j)
        plot.set_marquee_rect(QRectF(-.5, -.5, 2., 2.))
        assert "Average: 1" in plot._marquee_stats_text()
        dialog = _open_csv_dialog(plot)
        dialog.currentExporter.params["separator"] = "comma"
        grid = _export_from_dialog(monkeypatch, plot, dialog, tmp_path / "grid.csv", ",")
        np.testing.assert_array_equal([float(row[2]) for row in grid[1:]], np.ones(4))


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
        task, = owner_export_tasks(window)
        wait_for(lambda: task.done)
        assert task.error is None and not task.cancelled
        with target.open(newline="", encoding="utf-8") as source:
            raw = [(float(r["x"]), float(r["slow"]), complex(r["signal"])) for r in csv.DictReader(source)]
        assert raw == list(zip(x.ravel(), y.ravel(), signal.ravel(), strict=True))


def test_unseparable_complex_centres_cannot_select_a_neighbour(tmp_path, monkeypatch):
    x, y = np.meshgrid([0.2, 0.7, 7 * 0.1, 1.3], [-1., 3.])
    values = np.array([[3+4j, 5-12j, 8+15j, 7-24j], [5j, -13j, -17j, 25j]])
    with array_plot(tmp_path, monkeypatch, [{"x": x, "slow": y, "signal": values}], heatmap=True) as (_, plot):
        assert "display precision" in plot.plot_state_overlay.detail_label.text()
        assert plot.heatmap_sample_at(0.7, -1.) is None
        assert not plot.image.isVisible() and not plot.heatmap_mesh.isVisible()
