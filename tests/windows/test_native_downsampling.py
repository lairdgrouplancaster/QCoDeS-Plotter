"""Automatic display reduction must leave enough of the new domain to fit."""

import numpy as np
import pytest

from tests.support.windows.native_averaging import click_average
from tests.support.windows.native_transform_labels import click_control
from tests.support.windows.native_transform_labels import (
    no_callback_errors as no_callback_errors,
)
from tests.support.windows.numeric_sample_preservation import array_plot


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
