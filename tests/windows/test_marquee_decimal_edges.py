"""Snapping, moving and restoring a marquee must preserve the selected samples."""

import numpy as np
import pytest
from PyQt6 import QtCore, QtGui
from PyQt6.QtTest import QSignalSpy

from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.plot_overlay_integration import _drag_in_view


def _refresh(plot):
    updated = QSignalSpy(plot.trace_updated)
    action = next(a for a in plot.findChildren(QtGui.QAction) if a.text() == "&Refresh plot")
    action.trigger()
    wait_for(lambda: len(updated) and not plot.worker.running and not plot._refresh_pending)


@pytest.mark.timing
@pytest.mark.parametrize("heatmap", [False, True], ids=["line", "heatmap"])
def test_decimal_edges_keep_outliers_out_of_selection(tmp_path, monkeypatch, qapplication, heatmap):
    # The ten centres from -0.9 to 0 lie between -0.95 and 0.05. Storing
    # their span as 1.0 in QRectF reconstructs a high edge just above 0.05.
    axis = np.arange(-10, 11) / 10
    signal = np.full(axis.size, 101.)
    signal[1:11] = [1., 3.] * 5
    records = [{"x": axis, "signal": signal}]
    expected = np.array([1., 3.] * 5)
    if heatmap:
        records = [
            {"x": axis, "slow": np.full_like(axis, y),
             "signal": signal if -0.9 <= y <= 0 else np.full_like(signal, 201.)}
            for y in axis
        ]
        expected = np.tile(expected, (10, 1))

    with array_plot(tmp_path, monkeypatch, records, heatmap=heatmap) as (_, plot):
        plot.resize(900, 600)
        plot.vb.setRange(xRange=(-1.1, 1.1), yRange=(-1.1, 1.1) if heatmap else (-20, 120), padding=0)
        qapplication.processEvents()
        _drag_in_view(plot, QtCore.QPointF(-.9, -.9 if heatmap else -10),
                      QtCore.QPointF(0., 0. if heatmap else 110), QtCore.Qt.KeyboardModifier.AltModifier)

        def check_selection():
            outline = plot.marquee_outline.rect()
            assert (outline.left(), outline.right()) == pytest.approx((-.95, .05))
            if heatmap:
                assert (outline.top(), outline.bottom()) == pytest.approx((-.95, .05))
            actual = plot._marquee_selected_data() if heatmap else plot._marquee_line_values()
            np.testing.assert_array_equal(actual, expected)
            report = plot._marquee_stats_text()
            assert ("Selected grid: 10 × 10" if heatmap else "10 points") in report
            assert "Average: 2.00" in report and "Standard deviation: 1.00" in report
            assert "Min: 1.00" in report and "Max: 3.00" in report

        check_selection()
        _refresh(plot)
        check_selection()

        # Move the block two samples away, then back to the original edges.
        centre = plot.marquee.center()
        plot.begin_marquee_drag(centre, "move")
        plot.drag_marquee_to(centre + QtCore.QPointF(.2, .2 if heatmap else 0.))
        plot.finish_marquee_drag()
        assert plot.marquee.right() == pytest.approx(.25)
        if heatmap:
            assert plot.marquee.bottom() == pytest.approx(.25)
            plot.begin_marquee_drag(plot.marquee.bottomRight(), "ne")
            plot.drag_marquee_to(QtCore.QPointF(0., 0.), QtCore.Qt.KeyboardModifier.ShiftModifier)
        else:
            plot.begin_marquee_drag(plot.marquee.center(), "move")
            plot.drag_marquee_to(centre)
        plot.finish_marquee_drag()
        check_selection()
        _refresh(plot)
        check_selection()
        if heatmap:
            assert plot.zoom_marquee_color()
            assert tuple(plot.image.getLevels()) == (1., 3.)

        # Clip a selection extending past the low edge to the first sample.
        plot.set_marquee_rect(QtCore.QRectF(-2., -2., 1., 1. if heatmap else 120.))
        _refresh(plot)
        if heatmap:
            np.testing.assert_array_equal(plot._marquee_selected_data(), [[201.]])
            assert not plot.zoom_marquee_color()
        else:
            np.testing.assert_array_equal(plot._marquee_line_values(), [101.])
