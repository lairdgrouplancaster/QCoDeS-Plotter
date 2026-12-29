"""Exact acquired values must not silently merge in heatmap renderers."""

import csv
from decimal import Decimal

import numpy as np
import pytest
from PyQt6 import QtCore
from pyqtgraph.exporters import CSVExporter

from qplot.windows._display_precision import float_display_loses_distinctions
from qplot.windows._plot2d_layers import HeatmapLayer
from tests.support.windows.differentiation_integration import (
    apply_operations,
    operation_option,
)
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_integration import wait_for


@pytest.mark.parametrize("values,loses", [
    (np.array([2**63 + 1, 2**63 + 2], dtype=np.uint64), True),
    (np.array([-(2**63) + 1, -(2**63) + 2], dtype=np.int64), True),
    (np.array([2**63 + 1, 2**63 + 1], dtype=np.uint64), False),
    (np.array([2**63, 2**63 + 4096], dtype=np.uint64), False),
    (np.array([2**52, 2**52 + 1], dtype=np.int64), False),
    (np.array([Decimal(2**52), Decimal(2**52) + Decimal('.5')]), True),
    (np.array([np.nan, 1., 2.]), False),
    (np.array([1., 2., 3.]), False),
])
def test_display_precision_checks_distinct_values(values, loses):
    assert float_display_loses_distinctions(values) is loses


@pytest.mark.parametrize("nonuniform,planned", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("dtype,base", [(np.uint64, 2**63), (np.int64, 2**62)])
def test_exact_heatmap_rejects_collapsed_colors_and_recovers_after_subtraction(
    tmp_path, monkeypatch, nonuniform, planned, dtype, base
):
    x = np.array([0., 1., 3., 7.]) if nonuniform else np.arange(4.)
    count = 3 if planned else 2
    values = np.array([[base + 11 + 8 * row + column for column in range(4)]
                       for row in range(count)], dtype=dtype)
    records = [{"x": x + (.01 * row if planned else 0.), "slow": np.full(4, row), "signal": values[row]}
               for row in range(count)]
    shape = (count, 4) if planned else None
    with array_plot(tmp_path, monkeypatch, records, heatmap=True, shape=shape) as (main, plot):
        np.testing.assert_array_equal(plot.dataGrid, values)
        assert plot._heatmap_color_range_rejected
        assert not plot.image.isVisible()
        assert not plot.heatmap_mesh.isVisible()
        assert "display precision" in plot.plot_state_overlay.title_label.text()
        assert plot.display_synchronized
        destination = tmp_path / "exact.csv"
        assert plot._write_heatmap_csv_stage(str(destination), CSVExporter(plot.plot))
        with destination.open(newline="") as handle:
            rows = list(csv.reader(handle))
        assert [int(row[2]) for row in rows[1:]] == values.ravel().tolist()

        plot.z_index = [0, 0]
        plot.openSweep("h")
        cut = main.windows[-1]
        wait_for(lambda: not cut.worker.running)
        np.testing.assert_array_equal(cut.line.getOriginalDataset()[1], values[0])

        layer = HeatmapLayer(plot, plot)
        try:
            assert layer.geometry is None
            assert not layer.image.isVisible() and not layer.heatmap_mesh.isVisible()
            assert "display precision" in layer.compatibility_error
            np.testing.assert_array_equal(layer.data_grid, values)
            operation_option(plot, "Subtract Row Mean").input.setChecked(True)
            apply_operations(plot)
            assert not plot._heatmap_color_range_rejected
            assert plot.image.isVisible() != nonuniform
            assert plot.heatmap_mesh.isVisible() == nonuniform
            assert layer.geometry is not None
            assert layer.compatibility_error is None
            expected = np.tile([-1.5, -.5, .5, 1.5], (count, 1))
            np.testing.assert_array_equal(plot.dataGrid, expected)
            np.testing.assert_array_equal(layer.data_grid, expected)
        finally:
            layer.disconnect_source_updates()
            layer.remove_renderers()


@pytest.mark.parametrize("dtype", [np.int64, np.float64])
def test_ordinary_heatmap_values_still_render(tmp_path, monkeypatch, dtype):
    values = np.arange(8, dtype=dtype).reshape(2, 4)
    records = [{"x": np.arange(4.), "slow": np.full(4, row), "signal": values[row]}
               for row in range(2)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_main, plot):
        assert not plot._heatmap_color_range_rejected
        assert plot.image.isVisible()
        np.testing.assert_array_equal(plot.image.image, values)


@pytest.mark.parametrize("ticks", [(0, 64, 65, 128), (0, 4, 6, 10)])
def test_adjacent_timestamps_explain_why_the_mesh_cannot_be_drawn(tmp_path, monkeypatch, ticks):
    epoch = 1_700_000_000.
    x = epoch + np.array(ticks) * np.spacing(epoch)
    records = [{"x": x, "slow": np.full(4, row), "signal": np.array([0., 10., 99., 7.]) + row}
               for row in range(2)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        assert not plot.image.isVisible() and not plot.heatmap_mesh.isVisible()
        assert plot.heatmap_sample_at(x[1], 0.) is None
        assert "display precision" in plot.plot_state_overlay.detail_label.text()


def test_nearby_epoch_centres_hit_the_painted_cell(tmp_path, monkeypatch, qapplication):
    epoch = 1_700_000_000.
    x = epoch + np.array([0, 8, 12, 20]) * np.spacing(epoch)
    z = np.array([0., 10., 99., 7.])
    records = [{"x": x, "slow": np.full(4, row), "signal": z + row} for row in range(2)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        for width in (770, 960, 1150):
            plot.resize(width, 600)
            qapplication.processEvents()
            for index, value in enumerate(x):
                point = plot.vb.mapViewToScene(QtCore.QPointF(value, 0.))
                plot.mouseMoved(point)
                assert float(plot.pos_labels["z"].text()) == z[index]


@pytest.mark.parametrize("ticks", [(3, 11), (2, 10, 22)])
def test_epoch_readout_tracks_painted_transition(tmp_path, monkeypatch, qapplication, ticks):
    epoch = -1_700_000_000.
    x = epoch + np.array(ticks) * abs(np.spacing(epoch))
    z = np.array([-35., *([100.] * (len(x) - 1))])
    records = [{"x": x, "slow": np.full(len(x), row), "signal": z} for row in range(2)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        for width in (800, 1050, 935):
            plot.resize(width, 704)
            qapplication.processEvents()
            image = plot.widget.grab().toImage()
            left, right = (plot.widget.mapFromScene(plot.vb.mapViewToScene(QtCore.QPointF(t, 0.)))
                           for t in x[:2])

            def colour(column, image=image, left=left):
                return image.pixelColor(round(column * image.devicePixelRatio()),
                                        round(left.y() * image.devicePixelRatio()))

            assert colour(left.x()) != colour(right.x())
            split = next(i for i in range(left.x(), right.x() + 1) if colour(i) == colour(right.x()))
            for column, expected in ((split - 2, -35.), (split + 2, 100.)):
                scene = plot.widget.mapToScene(column, left.y())
                plot.mouseMoved(scene)
                assert float(plot.pos_labels["z"].text()) == expected
                outline = plot.hover_pixel_outline
                assert outline.isVisible()
                rect = outline.rect()
                corner = rect.topRight() if expected == -35. else rect.topLeft()
                pixel = plot.widget.mapFromScene(outline.mapToScene(corner))
                assert abs(pixel.x() - split) <= 1  # The colour transition rounds to a pixel.
            plot.hide_hover_pixel_outline()


def test_incomplete_large_plan_preserves_ticks_in_plot_and_actual_csv(tmp_path, monkeypatch):
    from tests.support.windows.plot_csv_precision import (
        _export_from_dialog,
        _open_csv_dialog,
    )

    width = 1500
    base = 2**60
    records = [
        {"x": np.arange(width), "slow": np.full(width, row),
         "signal": base + row * width + np.arange(width, dtype=np.int64)}
        for row in range(2)
    ]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True, shape=(width, width)) as (_, plot):
        assert plot.worker.result.loaded_from_sql_heatmap
        dialog = _open_csv_dialog(plot)
        rows = _export_from_dialog(monkeypatch, plot, dialog, tmp_path / "ticks.csv", ",")
        dialog.close()
        expected = list(range(base, base + 2 * width))
        assert [Decimal(row[2]) for row in rows[1:]] == expected
        assert plot.dataGrid.ravel().tolist() == expected
        assert not plot.image.isVisible() and not plot.heatmap_mesh.isVisible()
        assert "display precision" in plot.plot_state_overlay.title_label.text()
