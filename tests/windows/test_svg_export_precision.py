"""Narrow sweeps retain their shape in both SVG paint routes."""

import numpy as np
import pyqtgraph as pg
import pytest
from PyQt6 import QtCore, QtGui, QtSvg
from PyQt6 import QtWidgets as qtw
from pyqtgraph.exporters import SVGExporter

from qplot.windows._svg_export import svg_bytes
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.svg_export_integration import select_exporter


def _pixels(data):
    renderer = QtSvg.QSvgRenderer(QtCore.QByteArray(data))
    assert renderer.isValid()
    image = QtGui.QImage(renderer.viewBox().size(), QtGui.QImage.Format.Format_RGBA8888)
    image.fill(QtCore.Qt.GlobalColor.white)
    painter = QtGui.QPainter(image)
    try:
        renderer.render(painter)
    finally:
        painter.end()
    return pg.functions.ndarray_from_qimage(image)[:, :, :3].copy()


def _positions(plot, x, y):
    """Project the original measurements, independently of the SVG transforms."""
    (left, right), (bottom, top) = plot.vb.viewRange()
    bounds = plot.vb.sceneBoundingRect()
    columns = bounds.left() + (x - left) / (right - left) * bounds.width()
    rows = bounds.top() + (top - y) / (top - bottom) * bounds.height()
    return columns.astype(int), rows.astype(int)


def _save(plot, tmp_path, monkeypatch, scaling):
    dialog = select_exporter(plot, SVGExporter)
    dialog.currentExporter.params["scaling stroke"] = scaling
    target = tmp_path / f"sweep-{scaling}.svg"
    monkeypatch.setattr(qtw.QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(target), ""))
    dialog.ui.exportBtn.click()
    dialog.close()
    return target.read_bytes()


def test_svg_retains_offset_line_and_restores_after_render_failure(tmp_path, monkeypatch, qapplication):
    delta = np.arange(-10., 11.) * 100.
    x = 5e9 + delta
    y = 5e6 + np.cos(delta / 250)
    with array_plot(tmp_path, monkeypatch, [dict(x=x, signal=y)]) as (_, plot):
        plot.resize(950, 680)
        plot.line.setPen(pg.mkPen("#ef1020", width=3))
        qapplication.processEvents()
        before = plot.widget.grab().toImage()
        curve = plot.line.curve
        original_paint = curve.paint
        scene = plot.widget.scene()
        render = scene.render

        def fail(*args, **kwargs):
            render(*args, **kwargs)
            raise RuntimeError("after drawing the curve")

        with monkeypatch.context() as patch:
            patch.setattr(scene, "render", fail)
            with pytest.raises(RuntimeError, match="after drawing"):
                svg_bytes(SVGExporter(scene))
        assert curve.paint == original_paint
        assert plot.widget.grab().toImage() == before
        columns, rows = _positions(plot, x, y)
        for data in (_save(plot, tmp_path, monkeypatch, False),
                     _save(plot, tmp_path, monkeypatch, True), plot._plot_svg_bytes()):
            assert b"<image" not in data
            pixels = _pixels(data)
            red = (pixels[:, :, 0] > 155) & (pixels[:, :, 1] < 100)
            for c, r in zip(columns, rows, strict=True):
                assert red[r-2:r+3, c-2:c+3].any(), (c, r)
        np.testing.assert_array_equal(curve.getData(), [x, y])
        assert curve.paint == original_paint
        assert plot.widget.grab().toImage() == before


def test_svg_uses_current_view_on_repeated_exports(qapplication):
    widget = pg.PlotWidget(background="w")
    try:
        widget.resize(680, 480)
        widget.show()
        plot = widget.getPlotItem()
        line = plot.plot(pen=pg.mkPen("#ef1020", width=2, style=QtCore.Qt.PenStyle.DashLine))
        delta = np.arange(-6., 7.)
        y = np.cos(delta)
        y[6] = np.nan
        for origin in (0., 5e9):
            line.setData(x=origin + delta, y=y, connect="finite")
            plot.vb.setRange(xRange=(origin - 5, origin + 5), yRange=(-2., 2.), padding=0)
            qapplication.processEvents()
            data = svg_bytes(SVGExporter(widget.scene()))
            assert b"stroke-dasharray" in data
            pixels = _pixels(data)
            red = (pixels[:, :, 0] > 155) & (pixels[:, :, 1] < 100)
            centre = int(plot.vb.sceneBoundingRect().center().x())
            assert red[:, :centre-15].sum() > 100
            assert red[:, centre+15:].sum() > 100
            assert not red[:, centre-15:centre+15].any()  # missing sample
    finally:
        widget.close()
        widget.deleteLater()


@pytest.mark.parametrize("offset", [0., 5e9], ids=["centred", "offset"])
def test_svg_mesh_retains_every_cell_colour(tmp_path, monkeypatch, qapplication, offset):
    x = offset + np.array([-1000., -500., 0., 600., 1000.])
    y = np.arange(4.)
    values = np.arange(20.).reshape(4, 5)
    records = [dict(x=x, slow=np.full(len(x), row), signal=values[row]) for row in range(4)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        plot.resize(950, 680)
        qapplication.processEvents()
        assert plot.heatmap_mesh.isVisible()
        mesh = plot.heatmap_mesh
        original_paint = mesh.paint
        columns, rows = _positions(plot, x, y)
        # A separate raster paint establishes the chosen palette and levels.
        image = plot.widget.grab().toImage().convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
        screen = pg.functions.ndarray_from_qimage(image)
        ratio = image.devicePixelRatio()
        expected = screen[(rows[:, None] * ratio).astype(int), (columns * ratio).astype(int), :3]
        assert len(np.unique(expected.reshape(-1, 3), axis=0)) == values.size
        for data in (_save(plot, tmp_path, monkeypatch, False),
                     _save(plot, tmp_path, monkeypatch, True), plot._plot_svg_bytes()):
            pixels = _pixels(data)
            np.testing.assert_array_equal(pixels[rows[:, None], columns], expected)
        # Exercise a real QPicture playback at a different device DPI.
        standard = pixels
        resolution = QtSvg.QSvgGenerator.setResolution
        dpi = 72 if QtGui.QPicture().logicalDpiX() != 72 else 96
        with monkeypatch.context() as patch:
            patch.setattr(QtSvg.QSvgGenerator, "setResolution", lambda device, _: resolution(device, dpi))
            pixels = _pixels(plot._plot_svg_bytes())
            np.testing.assert_array_equal(pixels[rows[:, None], columns], expected)
            # Include the inward ticks just above the bottom axis.
            bottom = int(plot.vb.sceneBoundingRect().bottom())
            ticks = np.s_[bottom-7:bottom, columns[0]:columns[-1]]
            np.testing.assert_array_equal(pixels[ticks], standard[ticks])
        np.testing.assert_array_equal(plot.dataGrid, values)
        assert mesh.paint == original_paint
