"""Automatic display reduction must leave enough of the new domain to fit."""

import numpy as np
import pytest

from tests.support.windows.native_averaging import click_average
from tests.support.windows.native_transform_labels import click_control
from tests.support.windows.native_transform_labels import (
    no_callback_errors as no_callback_errors,
)
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_overlay_integration import loaded_plot as loaded_plot


@pytest.mark.parametrize("method", ["peak", "mean"])
@pytest.mark.parametrize("gap", [False, True])
@pytest.mark.parametrize("group", [1, 4])
def test_auto_reduction_limits_overloads_only_for_painting(qapplication, no_callback_errors, method, gap, group):
    import pyqtgraph as pg
    from PyQt6 import QtGui

    from qplot.windows._native_transforms import NativePlotDataItem

    widget = pg.PlotWidget(background="k")
    try:
        widget.resize(500, 300)
        widget.hideAxis("left")
        widget.hideAxis("bottom")
        item = NativePlotDataItem(pen=pg.mkPen("m", width=2))
        widget.addItem(item)
        widget.show()
        qapplication.processEvents()
        view = widget.getViewBox()
        # Stay clear of the density threshold between group sizes.
        count = int((group + .5) * view.width() * item.opts["autoDownsampleFactor"])
        x = np.arange(count, dtype=float)
        y = .002 / (1 + ((x / count - .5) * 20)**2)
        overload = count // 4
        y[overload] = -9.9e37
        if gap:
            y[count // 2] = np.nan
        item.setData(x, y)
        item.setDownsampling(ds=1, auto=True, method=method)
        view.setRange(xRange=(0, count-1), yRange=(-.0002, .0023), padding=0)
        qapplication.processEvents()
        drawn = item.curve.getData()[1]
        low, high = view.viewRange()[1]
        floor = high - item.opts["dynamicRangeLimit"] * (high-low)
        assert np.nanmin(drawn) == pytest.approx(floor)
        if gap:
            assert len(drawn) == count and np.isnan(drawn[count // 2])
        image = widget.grab().toImage().convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
        red, green, blue = pg.functions.ndarray_from_qimage(image)[:, :, :3].T
        assert ((red > 128) & (blue > 128) & (green < 64)).any(axis=1).sum() > widget.width() // 2

        # A Y-only zoom must recover the original extreme or group mean.
        view.setYRange(-1e38, 1e36, padding=0)
        qapplication.processEvents()
        divisor = group if method == "mean" and not gap else 1
        assert np.nanmin(item.curve.getData()[1]) == pytest.approx(-9.9e37 / divisor)
        np.testing.assert_array_equal(item.getOriginalDataset()[1], y)
    finally:
        widget.close()


@pytest.mark.parametrize("method", ["mean", "peak"])
def test_auto_downsampling_across_fft(tmp_path, monkeypatch, qapplication, no_callback_errors, method):
    x = np.arange(24000.)
    y = 4 + np.cos(np.pi * x / 4)
    with array_plot(tmp_path, monkeypatch, [dict(x=x, signal=y)]) as (_, plot):
        plot.resize(780, 500)
        plot.force_all_axes_autoscale()
        if method == "mean":
            click_average(plot)
        plot.plot.setDownsampling(ds=1, auto=True, mode=method)
        qapplication.processEvents()
        click_control(plot, "fftCheck")
        plot.force_all_axes_autoscale()
        qapplication.processEvents()

        freq, mag = plot.line.curve.getData()
        assert 2 < len(freq) < len(x) // 2
        assert freq[0] < .001 and freq[-1] > .499
        low, high = plot.vb.viewRange()[0]
        assert low <= 0 and .5 <= high < .6
        # The normalised cosine contributes 0.5 to one bin. Mean divides
        # this and DC by the displayed group size, Peak keeps both maxima.
        group = round((freq[1] - freq[0]) * len(x)) if method == "mean" else 1
        assert mag[0] == pytest.approx(4 / group)
        tone = np.abs(freq - .125) < .001
        assert mag[tone].max() == pytest.approx(.5 / group)
        if method == "mean":
            assert not plot.plot.average_error
            (_, average), = plot.plot.avgCurves.values()
            np.testing.assert_allclose(average.curve.getData(), (freq, mag))

        plot.vb.setXRange(.12, .13, padding=0)
        qapplication.processEvents()
        freq, mag = plot.line.curve.getData()
        assert len(freq) == len(x) // 2 + 1
        assert freq[3000] == pytest.approx(.125)
        assert mag[3000] == pytest.approx(.5)
        click_control(plot, "fftCheck")
        plot.force_all_axes_autoscale()
        qapplication.processEvents()
        raw_x, raw_y = plot.line.curve.getData()
        assert raw_x[0] < 10 and raw_x[-1] > x[-1] - 10
        assert len(raw_y) < len(y)
        np.testing.assert_array_equal(plot.line.getOriginalDataset(), (x, y))


@pytest.mark.parametrize("method", ["mean", "peak", "subsample"])
def test_wide_manual_view_keeps_ordinary_trace_for_autoscale(
    tmp_path, monkeypatch, qapplication, no_callback_errors, method,
):
    x = np.arange(24000.) / 48000
    with array_plot(tmp_path, monkeypatch, [dict(x=x, signal=1 + 2*x)]) as (_, plot):
        plot.resize(780, 500)
        plot.plot.setDownsampling(ds=1, auto=True, mode=method)
        qapplication.processEvents()
        # Leave only one complete group, then none at all.
        for span in (plot.vb.width() * plot.line.opts["autoDownsampleFactor"] / 3, 24000.):
            plot.vb.setXRange(0, span, padding=0)
            qapplication.processEvents()
            np.testing.assert_allclose(plot.vb.viewRange()[0], [0, span])
            drawn_x, drawn_y = plot.line.curve.getData()
            assert 2 < len(drawn_x) < len(x)
            assert drawn_x[0] < .001 and drawn_x[-1] > .499
            np.testing.assert_allclose(drawn_y, 1 + 2*drawn_x, atol=.001)
            plot.force_all_axes_autoscale()
            qapplication.processEvents()
            low, high = plot.vb.viewRange()[0]
            assert low <= 0 and .5 <= high < .6


@pytest.mark.parametrize("mode", ["peak", "mean"])
@pytest.mark.parametrize("descending", [False, True])
def test_reduction_preserves_partial_groups_and_extreme_coordinates(mode, descending, qapplication):
    from qplot.tools.native_transform_math import reduced_line_samples
    from qplot.windows._native_transforms import NativePlotDataItem

    item = NativePlotDataItem()
    single = np.array([42.])
    for values in reduced_line_samples(single, single, 4, mode):
        np.testing.assert_array_equal(values, single)
    x = np.arange(200.) ** 2
    if descending:
        x = x[::-1]
    y = np.random.default_rng(172).permutation(200).astype(float)
    for n in range(1, 201):
        item.setData(x[:n], y[:n])
        for k in range(2, 61):
            item.setDownsampling(ds=k, auto=False, method=mode)
            actual_x, actual_y = item.curve.getData()
            groups = [y[i:min(i+k, n)] for i in range(0, n, k)]
            if mode == "peak":
                indices = [i*k + j for i, block in enumerate(groups)
                           for j in sorted({block.argmin(), block.argmax()})]
                assert np.array_equal(actual_x, x[indices]), (n, k)
                assert np.array_equal(actual_y, y[indices]), (n, k)
            else:
                assert np.array_equal(actual_x, [x[i*k + len(g)//2] for i, g in enumerate(groups)])
                assert np.array_equal(actual_y, [g.mean() for g in groups]), (n, k)


@pytest.mark.parametrize("mode", ["mean", "peak"])
def test_final_live_peak_and_nyquist_bin_are_drawn(loaded_plot, mode):
    plot = loaded_plot
    item = plot.line
    item.setData(np.arange(32769.), np.r_[np.zeros(32768), 12.])
    plot.plot.setDownsampling(ds=2, auto=False, mode=mode)
    assert tuple(v[-1] for v in item.curve.getData()) == (32768., 12.)
    item.setData(np.arange(1024.), np.tile([2., -2.], 512))
    item.setFftMode(True)
    assert tuple(v[-1] for v in item.curve.getData()) == (.5, 2.)


@pytest.mark.parametrize("dtype, high", [(np.float32, 1e8), (float, 1e308), (np.int64, 2**60)])
def test_mean_avoids_overflow_and_cancellation(qapplication, dtype, high):
    from qplot.windows._native_transforms import NativePlotDataItem

    item = NativePlotDataItem()
    item.setData(np.arange(7.), np.array([high, 1, -high, high, high, high, 42], dtype=dtype))
    item.setDownsampling(ds=3, auto=False, method="mean")
    np.testing.assert_array_equal(item.curve.getData()[1], [1/3, high, 42])


@pytest.mark.parametrize("dtype", [np.int64, np.float64])
def test_mean_distinguishes_adjacent_counter_levels(qapplication, dtype, monkeypatch):
    from fractions import Fraction

    from qplot.tools import sample_statistics
    from qplot.windows._native_transforms import NativePlotDataItem

    original = sample_statistics.exact_finite_mean
    replayed = []

    def observe(values):
        replayed.append(len(values))
        return original(values)

    monkeypatch.setattr(sample_statistics, "exact_finite_mean", observe)
    a = 2**53
    samples = np.array([a, a, a-1, a, a-1, a-1], dtype=dtype)
    item = NativePlotDataItem()
    item.setData(np.arange(6.), samples)
    item.setDownsampling(ds=3, auto=False, method="mean")
    expected = [float(Fraction(3*a-k, 3)) for k in (1, 2)]
    np.testing.assert_array_equal(item.curve.getData()[1], expected)
    assert not replayed  # Neither quotient is a tie.


def test_mean_keeps_close_float32_plateaux(qapplication):
    from qplot.windows._native_transforms import NativePlotDataItem

    item = NativePlotDataItem()
    levels = np.asarray([1 + k * 2**-23 for k in (16, 18)], dtype=np.float32)
    item.setData(np.arange(132.), np.repeat(levels, 66))
    item.setDownsampling(ds=66, auto=False, method="mean")
    np.testing.assert_array_equal(item.curve.getData()[1], levels)


@pytest.mark.parametrize("mixed", [True, False])
@pytest.mark.parametrize("log_first", [True, False])
def test_centred_boolean_arrays_keep_physical_levels_and_fft(mixed, log_first, qapplication):
    from qplot.windows._native_transforms import NativePlotDataItem

    item = NativePlotDataItem()
    x = np.array([1, 2, 3, 4, 5., 6., 7., 8.], dtype=object if mixed else float)
    values = np.array([0, 1, 0, 0, 0, 1, 0, 0], bool)
    item.setData(x, values)
    item.setLogMode(log_first, False)
    item.setSubtractMeanMode(True)
    item.setLogMode(True, False)
    expected = [-.25, .75, -.25, -.25] * 2
    np.testing.assert_array_equal(item.curve.getData()[1], expected)
    item.setLogMode(False, False)
    np.testing.assert_array_equal(item.curve.getData()[1], expected)
    item.setFftMode(True)
    np.testing.assert_allclose(item.curve.getData()[1], [0., 0., .25, 0., .25], atol=1e-15)
