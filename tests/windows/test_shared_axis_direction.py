"""Check the coordinates actually painted against the scales shared by the datasets."""

from math import log10

import pytest
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw

from tests.support.windows.merged_trace_metadata import merged_plots as merged_plots
from tests.support.windows.mixed_plot_drops import _added, _drop, _wait_for
from tests.support.windows.mixed_plot_drops import mixed_plot as mixed_plot


def _reverse(plot, side, *, log=False):
    editor = plot.open_plot_appearance_dialog(page="Axes")
    plot.open_axis_scale_dialog(side)
    checks = {box.text(): box for box in editor.findChildren(qtw.QCheckBox) if box.isVisible()}
    if log:
        checks["Log scale"].click()
    checks["Reverse axis"].click()
    editor.accept()
    qtw.QApplication.processEvents()


def _check_position(plot, position, x, y, horizontal="bottom", vertical="left"):
    point = QtCore.QPointF(x, y)
    x_view = plot.plot.getAxis(horizontal).linkedView()
    y_view = plot.plot.getAxis(vertical).linkedView()
    assert position.x() == pytest.approx(x_view.mapViewToScene(point).x(), abs=1)
    assert position.y() == pytest.approx(y_view.mapViewToScene(point).y(), abs=1)


def _line_point(trace, index):
    x, y = trace.curve.getData()
    return trace.curve.mapToScene(QtCore.QPointF(x[index], y[index]))


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
@pytest.mark.parametrize("side,horizontal,vertical", [
    ("bottom", "bottom", "right"),
    ("left", "top", "left"),
    ("top", "top", "right"),
    ("right", "top", "right"),
])
def test_reversed_scale_matches_both_renderers(mixed_plot, monkeypatch, side, horizontal, vertical):
    _, plot, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _drop(plot, runs["other_heatmap"])
    layer = _added(plot, runs["other_heatmap"])
    _drop(plot, runs["line"])
    trace = _added(plot, runs["line"])
    key = next(iter(plot.lines))
    for kind, item in (("trace", key), ("heatmap", layer.trace_key)):
        plot.set_dataset_property(kind, item, "x_axis", horizontal.capitalize())
        plot.set_dataset_property(kind, item, "y_axis", vertical.capitalize())
    plot.plot.getAxis(horizontal).linkedView().setXRange(-1, 3, padding=0)
    plot.plot.getAxis(vertical).linkedView().setYRange(-1, 25, padding=0)
    for reversed_axis in (True, False):
        _reverse(plot, side)
        for name in {"bottom", "left", horizontal, vertical}:
            low, high = plot.plot.getAxis(name).range
            assert (low > high) == (reversed_axis and name == side)
        # The last line sample and the final map cell both have X = 2.
        assert layer.image.isVisible()
        cell = layer.image.mapToScene(QtCore.QPointF(2.5, 1.5))
        _check_position(plot, cell, 2, 20, horizontal, vertical)
        _check_position(plot, _line_point(trace, 2), 2, 2, horizontal, vertical)


@pytest.mark.parametrize("mixed_plot", ["volume"], indirect=True)
@pytest.mark.parametrize("apply", [True, False])
def test_reversed_slice_axis_follows_swap_and_cancel(mixed_plot, apply):
    _, plot, runs = mixed_plot
    _drop(plot, runs["line"])
    trace = _added(plot, runs["line"])
    plot.set_dataset_property("trace", next(iter(plot.lines)), "y_axis", "Right")
    _reverse(plot, "bottom")
    editor = plot.open_plot_appearance_dialog()
    editor.swap_axes.click()
    _wait_for(lambda: plot.axis_param["x"].name == "y" and not plot.worker.running)
    if apply:
        editor.accept()
    else:
        editor.reject()
        _wait_for(lambda: plot.axis_param["x"].name == "x" and not plot.worker.running)
    qtw.QApplication.processEvents()
    assert plot.vb.xInverted() == (not apply)
    assert plot.vb.yInverted() == apply
    sides = ("top", "left") if apply else ("bottom", "right")
    _check_position(plot, _line_point(trace, 2), 2, 2, *sides)


@pytest.mark.parametrize("mixed_plot", ["scale"], indirect=True)
def test_promotion_inherits_direction_for_surviving_overlay(mixed_plot):
    _, plot, runs = mixed_plot
    _drop(plot, runs["drain"])
    _added(plot, runs["drain"])
    _drop(plot, runs["line"])
    _added(plot, runs["line"])
    plot.set_dataset_property("trace", next(iter(plot.lines)), "y_axis", "Right")
    _reverse(plot, "bottom")
    primary = next(entry for entry in plot.plot_item_order if plot.is_primary(*entry))
    result = plot.remove_plot_items([primary])
    trace = _added(result, runs["line"])
    _wait_for(lambda: result.worker is not None and not result.worker.running)
    qtw.QApplication.processEvents()
    assert result.vb.xInverted()
    _check_position(result, _line_point(trace, 2), 2, 2, "bottom", "right")


@pytest.mark.parametrize("merged_plots", [[1, 2, 10, 100]], indirect=True)
@pytest.mark.parametrize("late", ["add", "move"])
def test_reversed_log_axis_and_cursor_after_overlay_change(merged_plots, late):
    _, (plot, source, _peer), *_ = merged_plots
    if late == "move":
        assert plot.add_preview_trace(source, None)
    _reverse(plot, "bottom", log=True)
    if late == "add":
        assert plot.add_preview_trace(source, None)
    key = plot.window_trace_key(source)
    plot.set_dataset_property("trace", key, "y_axis", "Right")
    trace = plot.lines[key]
    # Separate the two runs on screen despite their identical data values.
    plot.right_vb.setYRange(0, 10, padding=0)
    qtw.QApplication.processEvents()
    assert plot.vb.xInverted()
    point = _line_point(trace, 1)
    _check_position(plot, point, log10(2), 4, "bottom", "right")
    plot.mouseMoved(point)
    assert plot.trace_label.text().startswith(f"Run {source.ds.run_id}:")
    assert float(plot.pos_labels["x"].text()) == pytest.approx(2)
    assert float(plot.pos_labels["y"].text()) == pytest.approx(4)


def test_linked_windows_share_ranges_but_reverse_independently(merged_plots):
    _, (plot, source, peer), *_ = merged_plots
    assert plot.add_preview_trace(source, None)
    key = plot.window_trace_key(source)
    plot.set_dataset_property("trace", key, "y_axis", "Right")
    plot.resume_axis_link("x", peer.axis_link("x"))
    _reverse(plot, "bottom")
    peer.vb.setXRange(.5, 2.5, padding=0)
    qtw.QApplication.processEvents()
    assert plot.vb.linkedView(0) is peer.vb
    assert plot.vb.xInverted() and not peer.vb.xInverted()
    # The two windows can have different margins. A pan must translate
    # both by the same amount, regardless of those screen offsets.
    low, high = plot.vb.viewRange()[0]
    peer.vb.setXRange(.75, 2.75, padding=0)
    qtw.QApplication.processEvents()
    assert plot.vb.viewRange()[0] == pytest.approx([low + .25, high + .25])
    assert plot.right_vb.viewRange()[0] == plot.vb.viewRange()[0]
    _check_position(plot, _line_point(plot.lines[key], 1), 1, 1, "bottom", "right")


def test_reverse_single_pair_keeps_zoom_autoscale_and_cursor(merged_plots):
    _, (plot, *_), *_ = merged_plots
    _reverse(plot, "bottom")
    plot.vb.setXRange(.5, 2.5, padding=0)
    qtw.QApplication.processEvents()
    assert plot.vb.viewRange()[0] == pytest.approx([.5, 2.5])
    plot.force_all_axes_autoscale()
    qtw.QApplication.processEvents()
    low, high = plot.vb.viewRange()[0]
    assert low <= 0 and high >= 3
    assert _line_point(plot.line, 1).x() > _line_point(plot.line, 2).x()
    plot.mouseMoved(_line_point(plot.line, 1))
    assert float(plot.pos_labels["x"].text()) == 1
    assert float(plot.pos_labels["y"].text()) == 1
