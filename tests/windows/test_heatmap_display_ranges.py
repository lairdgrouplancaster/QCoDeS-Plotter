"""Finite acquired axes must not install infinite Qt heatmap transforms."""

import csv
import sys
import xml.etree.ElementTree as ET

import numpy as np
import pytest
from PyQt6 import QtGui, QtTest, QtWidgets
from pyqtgraph.exporters import CSVExporter, SVGExporter

import qplot.windows._plot_refresh_ui as refresh_module
from qplot.windows._plot2d_layers import HeatmapLayer
from tests.support.windows.mixed_plot_drops import _added, _drop
from tests.support.windows.mixed_plot_drops import mixed_plot as mixed_plot
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.svg_export_integration import select_exporter


def _paint(plot, application):
    application.processEvents()
    picture = QtGui.QPicture()
    painter = QtGui.QPainter(picture)
    try:
        plot.widget.scene().render(painter)
    finally:
        painter.end()
    application.processEvents()


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("nonuniform", [False, True])
@pytest.mark.parametrize("scale", [1e308, 1e-309, 1e-320])
def test_heatmap_display_range_rejection_retains_samples_and_recovers(
        tmp_path, monkeypatch, qapplication, axis, nonuniform, scale):
    callback_errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *error: callback_errors.append(error))
    if not nonuniform:
        original_loader = refresh_module.loader

        def bounded_loader(*args, **kwargs):
            kwargs.update(max_full_heatmap_points=1, max_heatmap_grid_cells=4)
            return original_loader(*args, **kwargs)

        monkeypatch.setattr(refresh_module, "loader", bounded_loader)
    large = np.array([-1., 0., .8]) * scale if nonuniform else np.array([-1., 0., 1.]) * scale
    x = large if axis == "x" else np.array([0., 1.])
    y = np.array([0., 1.]) if axis == "x" else large
    records = [{"x": x, "slow": np.full(len(x), coordinate),
                "signal": np.arange(len(x), dtype=float) + 100 * index}
               for index, coordinate in enumerate(y)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_main, plot):
        _paint(plot, qapplication)
        initial_worker = plot.worker
        initial_grid = plot.dataGrid.copy()
        # The rejected image has never established a meaningful viewport.
        # Its untouched default range must not trigger the 450ms SQL reload.
        QtTest.QTest.qWait(650)
        assert plot.worker is initial_worker
        np.testing.assert_array_equal(plot.dataGrid, initial_grid)
        assert plot._heatmap_color_range_rejected
        assert not plot.image.isVisible() and not plot.heatmap_mesh.isVisible()
        assert plot.plot_state_overlay.frame.isVisible()
        assert "coordinate range" in plot.plot_state_overlay.title_label.text()
        assert "coordinate range" in plot.plot_status.message
        assert plot.display_synchronized
        original_grid = plot.dataGrid.copy()
        original_axes = {name: values.copy() for name, values in plot.axis_data.items()}
        destination = tmp_path / "retained.csv"
        assert plot._write_heatmap_csv_stage(str(destination), CSVExporter(plot.plot))
        with destination.open(newline="") as handle:
            rows = list(csv.reader(handle))
        exported = np.array([[float(cell) for cell in row] for row in rows[1:]])
        np.testing.assert_array_equal(exported[:, 2], original_grid.ravel())
        np.testing.assert_array_equal(exported[:, 0], np.tile(original_axes["x"], len(original_axes["y"])))
        np.testing.assert_array_equal(exported[:, 1], np.repeat(original_axes["y"], len(original_axes["x"])))

        layer = HeatmapLayer(plot, plot)
        plot.heatmaps["range-test-overlay"] = layer
        try:
            assert layer.geometry is None
            assert "coordinate range" in layer.compatibility_error
            assert not layer.image.isVisible() and not layer.heatmap_mesh.isVisible()
            np.testing.assert_array_equal(layer.data_grid, original_grid)
            for image in (plot.image, layer.image):
                assert np.all(np.isfinite([image.transform().m11(), image.transform().m22()]))
            # A bounded viewport read of the same source must recover. It
            # selects a real recorded centre; no source data are modified.
            centre = float(large[1])
            span = scale / 10
            ranges = {axis: (centre, centre + span),
                      "y" if axis == "x" else "x": (0., 2.)}
            plot.config.config["runtime_settings"]["max_full_heatmap_points"] = 1
            if nonuniform:
                original_loader = refresh_module.loader

                def recovery_loader(*args, **kwargs):
                    kwargs.update(max_full_heatmap_points=1, max_heatmap_grid_cells=4)
                    return original_loader(*args, **kwargs)

                monkeypatch.setattr(refresh_module, "loader", recovery_loader)
            assert plot.load_data(force_sql_heatmap=True, heatmap_axis_ranges=ranges)
            worker = plot.worker
            wait_for(lambda: not worker.running and not plot._heatmap_color_range_rejected)
            plot.monitor.stop()
            assert not plot._heatmap_color_range_rejected, (
                plot.axis_data, plot.plot_state_overlay.title_label.text(),
                plot.plot_state_overlay.detail_label.text(), plot.plot_status.message,
            )
            assert plot.image.isVisible()
            assert layer.geometry is not None and layer.compatibility_error is None
            assert layer.image.isVisible()
            np.testing.assert_array_equal(plot.axis_data[axis], [0.])
            expected = [[1.], [101.]] if axis == "x" else [[100., 101.]]
            if nonuniform:
                # The cached full-resolution route applies the one-cell
                # publication budget after selecting the bounded viewport.
                expected = [[51.]] if axis == "x" else [[100.5]]
            np.testing.assert_array_equal(plot.dataGrid, expected)
            np.testing.assert_array_equal(layer.data_grid, expected)
            _paint(plot, qapplication)
        finally:
            plot.heatmaps.pop("range-test-overlay")
            layer.disconnect_source_updates()
            layer.remove_renderers()
    assert callback_errors == []


@pytest.mark.parametrize("nonuniform", [False, True])
@pytest.mark.parametrize("scale", [1e150, 1e-150, 1e-300])
def test_finite_display_spans_remain_supported(tmp_path, monkeypatch, qapplication, nonuniform, scale):
    callback_errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *error: callback_errors.append(error))
    x = np.array([-1., -.25, 1.]) * scale if nonuniform else np.array([-1., 0., 1.]) * scale
    records = [{"x": x, "slow": np.full(3, row), "signal": np.arange(3.) + 10 * row}
               for row in (0., 1.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_main, plot):
        layer = HeatmapLayer(plot, plot)
        plot.heatmaps["range-test-overlay"] = layer
        try:
            plot._sync_heatmap_colorbar_items(rescale=True)
            _paint(plot, qapplication)
            assert not plot._heatmap_color_range_rejected
            assert plot.image.isVisible() != nonuniform
            assert plot.heatmap_mesh.isVisible() == nonuniform
            assert layer.geometry is not None and layer.compatibility_error is None
            assert layer.image.isVisible() != nonuniform
            assert layer.heatmap_mesh.isVisible() == nonuniform
            assert np.all(np.isfinite(plot._required_heatmap_geometry().rect))
            for renderer in (plot.heatmap_mesh, layer.heatmap_mesh) if nonuniform else (plot.image, layer.image):
                transform = renderer.sceneTransform()
                assert np.all(np.isfinite([transform.m11(), transform.m22(), transform.dx(), transform.dy()]))
        finally:
            plot.heatmaps.pop("range-test-overlay")
            layer.disconnect_source_updates()
            layer.remove_renderers()
    assert callback_errors == []


def test_heatmap_resize_rejection_and_explicit_refresh_recovery(tmp_path, monkeypatch, qapplication):
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *error: errors.append(error))
    x = np.array([-1., 0., 1.]) * 3e-306
    records = [{"x": x, "slow": np.full(3, row), "signal": np.arange(3.) + 10 * row}
               for row in (0., 1.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_main, plot):
        _paint(plot, qapplication)
        assert not plot._heatmap_color_range_rejected
        expected = plot.dataGrid.copy()
        plot.resize(3000, 600)
        wait_for(lambda: plot._heatmap_color_range_rejected)
        _paint(plot, qapplication)
        assert not plot.image.isVisible()
        assert "coordinate range" in plot.plot_state_overlay.title_label.text()
        np.testing.assert_array_equal(plot.dataGrid, expected)
        plot.resize(500, 600)
        qapplication.processEvents()
        plot.refreshWindow(force=True)
        wait_for(lambda: not plot.worker.running and not plot._heatmap_color_range_rejected)
        plot.monitor.stop()
        _paint(plot, qapplication)
        assert plot.image.isVisible()
        assert np.isfinite(plot.image.sceneTransform().m11())
        np.testing.assert_array_equal(plot.dataGrid, expected)
    assert errors == []


def test_overlay_unsafe_zoom_after_axis_assignment_recovers_and_removes(mixed_plot, qapplication, monkeypatch):
    _main, plot, runs = mixed_plot
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda box: QtWidgets.QMessageBox.StandardButton.Ok)
    _drop(plot, runs["heatmap"] if plot.operation_kind == "plot1d" else runs["other_heatmap"])
    run = runs["heatmap"] if plot.operation_kind == "plot1d" else runs["other_heatmap"]
    layer = _added(plot, run)
    plot._set_layer_axes(layer, "Top", "Right")
    _paint(plot, qapplication)
    expected = layer.data_grid.copy()
    plot.top_vb.setXRange(-1e-309, 1e-309, padding=0)
    wait_for(lambda: layer.geometry is None)
    assert "coordinate range" in layer.compatibility_error
    assert not layer.image.isVisible() and not layer.heatmap_mesh.isVisible()
    np.testing.assert_array_equal(layer.data_grid, expected)
    plot.top_vb.setXRange(-1., 3., padding=0)
    layer.from_win.refreshWindow(force=True)
    wait_for(lambda: layer.geometry is not None and not layer.from_win.worker.running)
    layer.from_win.monitor.stop()
    _paint(plot, qapplication)
    assert layer.compatibility_error is None
    assert layer.image.isVisible()
    np.testing.assert_array_equal(layer.data_grid, expected)
    assert plot.remove_heatmap(trace_key=layer.from_win._trace_key)
    plot.top_vb.setXRange(-1e-309, 1e-309, padding=0)
    _paint(plot, qapplication)


@pytest.mark.parametrize("vertical", [False, True])
def test_wide_uniform_heatmap_keeps_partial_bands_and_empty_bands(
        tmp_path, monkeypatch, qapplication, vertical):
    # Each overview footprint on the long axis spans many measurements.
    # A single absent reading must neither erase a band nor fill an empty one.
    axis = np.arange(32_768, dtype=float)
    partial = np.ones_like(axis)
    partial[::10] = np.nan
    tail = np.full_like(axis, np.nan)
    tail[-1] = 1.
    names = ("slow", "x") if vertical else ("x", "slow")
    records = [
        {names[0]: axis, names[1]: np.full_like(axis, row), "signal": signal}
        for row, signal in enumerate((partial, np.full_like(axis, np.nan), np.zeros_like(axis), tail))
    ]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_main, plot):
        plot.resize(960, 600)
        qapplication.processEvents()
        layer = HeatmapLayer(plot, plot)
        try:
            layer.image.setLevels(plot.bar.levels())
            for image in (plot.image, layer.image):
                image.render()
                raster = image.qimage
                length, width = raster.width(), raster.height()
                if vertical:
                    length, width = width, length
                assert width == 4 and 1 < length < len(axis) // 10
                for band in range(4):
                    opaque = [raster.pixelColor(*((band, i) if vertical else (i, band))).alpha() > 0
                              for i in range(length)]
                    if band == 3:
                        assert opaque[-1] and sum(opaque) == 1
                    else:
                        assert sum(opaque) == (0 if band == 1 else length)
                np.testing.assert_array_equal(image.image.T[0] if vertical else image.image[0], partial)
        finally:
            layer.disconnect_source_updates()
            layer.remove_renderers()


@pytest.mark.parametrize("manual", [False, True])
def test_palette_does_not_saturate_intermediate_tiny_values(qapplication, manual):
    from qplot.windows._heatmap_image import HeatmapImage

    image = HeatmapImage()
    image.setLookupTable(np.column_stack([np.arange(256, dtype=np.uint8)] * 3))

    def render(scale):
        data = np.tile(np.r_[np.arange(4, dtype=float) * scale, np.nan], (2, 1))
        levels = {"levels": (scale, 3 * scale)} if manual else {}
        image.setImage(data, autoLevels=not manual, **levels)
        image.render()
        np.testing.assert_array_equal(image.image, data)
        np.testing.assert_array_equal(image.getLevels(), [scale if manual else 0, 3 * scale])
        assert image.qimage.pixelColor(4, 0).alpha() == 0
        return [image.qimage.pixelColor(i, 0).red() for i in range(4)]

    reference = render(1.)
    assert len(set(reference)) == (3 if manual else 4)
    assert render(2.**-1020) == reference


@pytest.mark.parametrize("offset", [0., 100.])
def test_irregular_tiny_mesh_colours_match_unit_scale(tmp_path, monkeypatch, qapplication, offset):
    from PyQt6.QtCore import QPointF

    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: errors.append(args[:2]))
    x = np.array([0., 1., 2., 4., 5.]) + offset
    ramps = []
    for index, scale in enumerate((1., 2.**-1020)):
        path = tmp_path / str(index)
        path.mkdir()
        signal = np.array([-2., -1., np.nan, 0., 1.]) * scale
        records = [dict(x=x, slow=np.full_like(x, row), signal=signal) for row in (0, 1)]
        with array_plot(path, monkeypatch, records, heatmap=True) as (_, plot):
            plot.resize(920, 560)
            qapplication.processEvents()
            image = plot.widget.grab().toImage()
            colours = []
            for value in x:
                point = plot.widget.mapFromScene(plot.vb.mapViewToScene(QPointF(value, 0.)))
                colours.append(image.pixelColor(point * image.devicePixelRatio()).name())
            ramps.append(colours)
            # A translated SVG uses a local-coordinate copy of the mesh.
            destination = path / "mesh.svg"
            dialog = select_exporter(plot, SVGExporter)
            monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                                lambda *_args, path=destination, **_kwargs: (str(path), ""))
            dialog.ui.exportBtn.click()
            dialog.close()
            fills = {node.get("fill") for node in ET.parse(destination).iter()}
            assert not errors
            assert set(colours) - {colours[2]} <= fills
            np.testing.assert_array_equal(plot.dataGrid[0], signal)
    assert not errors
    assert len(set(ramps[0])) == 5 and ramps[0] == ramps[1]


def test_wide_phase_recolour_reuses_directional_footprints(tmp_path, monkeypatch, qapplication):
    import qplot.windows._heatmap_image as renderer
    from qplot.datahandling.complex_data import Quantity, quantity_of
    from tests.support.windows.differentiation_integration import (
        apply_operations,
        operation_option,
    )
    from tests.support.windows.sql_heatmap import idle

    reductions = []
    original = renderer.display_grid

    def counted(*args, **kwargs):
        reductions.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(renderer, "display_grid", counted)
    x = np.arange(32768.)
    angles = np.tile([179., -179.], 16384)
    angles[8192:16384] = 0.
    angles[16384:24576] = 90.
    angles[24576:] = 180.
    records = [dict(x=x, slow=np.full_like(x, row), signal=np.exp(1j * np.deg2rad(angles))) for row in (0, 1)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (window, plot):
        window.config.update("user_preference.complex_nd", "phase")
        plot.refreshWindow(force=True)
        idle(plot)
        plot.resize(920, 560)
        qapplication.processEvents()
        layer = HeatmapLayer(plot, plot)
        try:
            for image in (plot.image, layer.image):
                image.setLookupTable(np.column_stack([np.arange(256, dtype=np.uint8)] * 3))
                image.setLevels((-180., 180.))
                image.render()
                raster = image.qimage
                assert 8 < raster.width() < x.size
                wrap, zero, _, opposite = [raster.pixelColor((2 * i + 1) * raster.width() // 8, 0)
                                            for i in range(4)]
                # An odd footprint can land just to either side of the cut.
                assert min(wrap.red(), 255 - wrap.red()) <= 1
                assert 126 <= zero.red() <= 129 and opposite.red() >= 254
                reductions.clear()
                image.setLevels((-90., 90.))
                image.render()
                image.setLookupTable(np.column_stack([np.arange(255, -1, -1, dtype=np.uint8)] * 3))
                image.render()
                assert not reductions
                image.setImage(np.zeros_like(image.image), autoLevels=False)
                image.render()
                assert len(reductions) == 1

            # The hidden layer can still own the earlier, angular result
            # after the primary has accepted an operation producing offsets.
            with monkeypatch.context() as hold:
                hold.setattr(layer, "refresh", lambda **_kwargs: False)
                operation_option(plot, "Subtract Row Mean").input.click()
                assert apply_operations(plot)[1:] == ([True], [])
                assert quantity_of(plot.display_param) is Quantity.OFFSET
                layer.set_visible(False)
                layer.set_visible(True)
            assert quantity_of(layer.csv_metadata.quantity) is Quantity.DIRECTION
            layer.image.setLookupTable(np.column_stack([np.arange(256, dtype=np.uint8)] * 3))
            layer.image.setLevels((-180., 180.))
            layer.image.render()
            raster = layer.image.qimage
            wrap = raster.pixelColor(raster.width() // 8, 0)
            assert min(wrap.red(), 255 - wrap.red()) <= 1
        finally:
            layer.disconnect_source_updates()
            layer.remove_renderers()
