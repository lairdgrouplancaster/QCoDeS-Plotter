"""Compare plotted and exported transforms with independent sample calculations."""

from decimal import Decimal
from fractions import Fraction
from itertools import permutations
from math import log10, sqrt

import numpy as np
import pytest

from qplot.tools import native_transform_math, plot_tools
from qplot.tools.plot_csv import TransformedTrace
from qplot.tools.plot_tools import pass_filter, subtract_mean
from qplot.windows._native_transforms import NativePlotDataItem
from qplot.windows._plot1d_snap import _line_snap_data, _nearest_trace_sample


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("base,step,dtype", [(1e8, 8, np.float32), (5000, 4, np.float16)])
def test_log_mapping_retains_narrow_floating_trends(qapplication, axis, base, step, dtype):
    values = np.array([-1, 0, *(base + step * i for i in range(5))], dtype=dtype)
    x, y = (values, np.arange(7)) if axis == 0 else (np.arange(7), values)
    line = NativePlotDataItem(x, y)
    line.setLogMode(axis == 0, axis == 1)
    expected = [np.nan, np.nan, *(log10(float(v)) for v in values[2:])]
    np.testing.assert_allclose(line.getData()[axis], expected, rtol=2e-15)
    np.testing.assert_array_equal(line.getOriginalDataset()[axis], values)
    np.testing.assert_array_equal(TransformedTrace(x, y, ("x", "y")).values()[axis], values)


@pytest.mark.parametrize("phase", [False, True])
@pytest.mark.parametrize("missing", [np.inf, -np.inf, np.nan])
def test_invalid_spacing_leaves_a_gap_in_both_views_and_csv(qapplication, phase, missing):
    x = np.array([0, 1, missing, 3, 4, 5])
    y = np.arange(6.) ** 2
    line = NativePlotDataItem(x, y)
    if phase:
        line.setPhasemapMode(True)
    else:
        line.setDerivativeMode(True)
    trace = TransformedTrace(x, y, ("x", "y"), phase=phase, derivative=not phase)
    for _, slopes in (line.getData(), trace.values()):
        np.testing.assert_array_equal(slopes, [1., np.nan, np.nan, 7., 9.])


@pytest.mark.parametrize("magnitude", [1e12, 2**48, 2**53, 2**54])
@pytest.mark.parametrize("sign", [-1., 1.])
def test_centred_residual_is_independent_of_the_first_sample(qapplication, magnitude, sign):
    for order in permutations([magnitude, 1, magnitude / 2]):
        row = sign * np.array(order, dtype=float)
        mean = sum(map(Fraction, row)) / len(row)
        expected = [float(Fraction(v) - mean) for v in row]
        x = np.arange(len(row))
        line = NativePlotDataItem(x, row)
        line.setSubtractMeanMode(True)
        trace = TransformedTrace(x, row, ("x", "y"), subtract_mean=True)
        for result in (line.getData()[1], trace.values()[1]):
            np.testing.assert_array_equal(result, expected)
        with_gap = np.append(row, np.nan)
        for axis, grid in (("x", with_gap[None, :]), ("y", with_gap[:, None])):
            result = subtract_mean(axis, {"z": grid})["z"].ravel()
            np.testing.assert_array_equal(result, [*expected, np.nan])


def test_centred_pairs_handle_overflow_and_subnormal_ties():
    top = np.finfo(float).max
    tiny = np.nextafter(0., 1.)
    grid = np.array([[top, -top], [tiny, 2 * tiny], [3 * tiny, 0.], [np.nan, 1.]])
    actual = subtract_mean("x", {"z": grid})["z"]
    np.testing.assert_array_equal(
        actual, [[top, -top], [0., 0.], [2 * tiny, -2 * tiny], [np.nan, 0.]],
    )


@pytest.mark.parametrize("width", [11, 33])
def test_centred_rows_round_independently_across_binary_scales(width):
    rng = np.random.default_rng(172)
    shape = (64, width)
    grid = np.ldexp(rng.uniform(-1., 1., shape), rng.integers(-1073, 1024, shape))
    grid[::3, 4] = np.nan
    expected = np.full_like(grid, np.nan)
    for row, output in zip(grid, expected, strict=True):
        finite = np.isfinite(row)
        values = list(map(Fraction, row[finite]))
        mean = sum(values) / len(values)
        output[finite] = [float(value - mean) for value in values]
    np.testing.assert_array_equal(subtract_mean("x", {"z": grid})["z"], expected)
    np.testing.assert_array_equal(subtract_mean("y", {"z": grid.T})["z"], expected.T)


def test_linear_trace_with_near_mean_keeps_vectorised_subtraction(monkeypatch):
    row = np.linspace(0., 1., 10001)
    original = plot_tools.sample_fraction
    calls = 0

    def counted(value):
        nonlocal calls
        calls += 1
        return original(value)

    monkeypatch.setattr(plot_tools, "sample_fraction", counted)
    result = subtract_mean("x", {"z": row[None, :]})["z"][0]
    mean = sum(map(Fraction, row)) / len(row)
    assert result[5000] == float(Fraction(row[5000]) - mean)
    assert calls < 10


def test_rounded_anchor_does_not_hide_a_fractional_residual():
    for order in permutations([2**54, 5, 2**53 + 2]):
        row = np.array(order, dtype=float)
        result = subtract_mean("x", {"z": row[None, :]})["z"]
        assert result[0, order.index(2**53 + 2)] == -1 / 3


def test_uniform_spectrum_removes_dc_after_rounding_residuals():
    x = np.arange(8)
    y = np.array([2**54, 1, 2, 3, 4, 5, 6, 7], dtype=float)
    trace = TransformedTrace(x, y, ("x", "y"), fft=True, subtract_mean=True)
    assert trace.values()[1][0] == 0.
    # Uniformly resampling (0, 1.25, 2) maps samples (0, 5, 0) to (0, 4, 0).
    # The acquired mean is 5/3. The resampled mean is 4/3.
    irregular = TransformedTrace(
        np.array([0., 1.25, 2.]), np.array([0., 5., 0.]), ("x", "y"),
        fft=True, subtract_mean=True,
    )
    assert irregular.values()[1][0] == pytest.approx(1 / 3)


def test_log_mask_keeps_exact_physical_samples_for_snap_and_selection(qapplication):
    x = np.array([-(2**53) - 1, -(2**53), 1, 2], dtype=np.int64)
    y = np.arange(1., 5.)
    line = NativePlotDataItem(x, y)
    line.setSubtractMeanMode(True)
    # Visible precision collisions still reject the trace.
    assert _line_snap_data(line) is None
    line.setLogMode(True, False)
    samples = _line_snap_data(line)
    assert samples is not None
    visible = np.isfinite(samples.x_view) & np.isfinite(samples.y_view)
    np.testing.assert_array_equal(samples.x_raw[visible], [1, 2])
    np.testing.assert_array_equal(samples.y_raw[visible], [.5, 1.5])
    assert _nearest_trace_sample(samples.x_view, samples.y_view, 0.).point_number == 3
    assert TransformedTrace(x, y, ("x", "y"), subtract_mean=True).values()[1][2] == .5


@pytest.mark.parametrize("start", [1, 5, 13, 101, 10001])
def test_centred_trace_keeps_small_sequential_increments(qapplication, start):
    row = np.array([2**54, *range(start, start + 7)], dtype=float)
    x = np.arange(len(row))
    for rotation in range(len(row)):
        samples = np.roll(row, rotation)
        mean = sum(map(Fraction, samples)) / len(samples)
        expected = [float(Fraction(v) - mean) for v in samples]
        line = NativePlotDataItem(x, samples)
        line.setSubtractMeanMode(True)
        trace = TransformedTrace(x, samples, ("x", "y"), subtract_mean=True)
        result = subtract_mean("x", {"z": samples[None, :]})["z"][0]
        for centred in (line.getData()[1], trace.values()[1], result):
            np.testing.assert_array_equal(centred, expected)
            np.testing.assert_array_equal(np.diff(np.roll(centred, -rotation)[1:]), np.ones(6))


@pytest.mark.parametrize("reverse", [False, True])
def test_irregular_fft_keeps_large_mixed_signal_aligned(qapplication, reverse):
    x = np.array([0., 1.25, 2., 3.])
    y = np.array([1e308, 0, 0, 0], dtype=object)
    if reverse:
        x, y = x[::-1], y[::-1]
    line = NativePlotDataItem(x, y)
    line.setFftMode(True)
    trace = TransformedTrace(x, y, ("x", "y"), fft=True)
    # At uniform positions the amplitudes are [1, 0.2, 0, 0] in units of 1e308.
    for _, spectrum in (line.getData(), trace.values()):
        np.testing.assert_allclose(spectrum / 1e308, [0.3, sqrt(1.04) / 4, 0.2], rtol=2e-15)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("dtype", [float, object])
def test_fft_can_remove_dc_even_if_one_residual_overflows(qapplication, reverse, dtype):
    x = np.arange(3)
    y = np.array([1.7e308, -1.7e308, -1.7e308], dtype=dtype)
    if reverse:
        x, y = x[::-1], y[::-1]
    line = NativePlotDataItem(x, y)
    line.setFftMode(True)
    line.setSubtractMeanMode(True)
    trace = TransformedTrace(x, y, ("x", "y"), fft=True, subtract_mean=True)
    # The two nontrivial cube roots of unity sum to -1.
    for _, spectrum in (line.getData(), trace.values()):
        np.testing.assert_allclose(spectrum / 1.7e308, [0., 2 / 3], rtol=2e-15)


@pytest.mark.parametrize("upper", ["20.1", "1e308"])
def test_decimal_secants_use_exact_differences_on_nonuniform_steps(upper):
    x = np.array([0, 3, 2, 6, -1])
    y = np.array([0, Decimal(upper), Decimal("-1.25"), 3, Decimal(upper)], dtype=object)
    expected = [
        float((Fraction(y[i + 1]) - Fraction(y[i])) / int(step))
        for i, step in enumerate(np.diff(x))
    ]
    trace = TransformedTrace(x, y, ("x", "y"), derivative=True)
    np.testing.assert_array_equal(trace.values()[1], expected)


@pytest.mark.parametrize("limit", ["20.5", "20.1", "20.037"])
def test_clipped_exact_differences_avoid_per_pair_replay(qapplication, monkeypatch, limit):
    # Instrument the repair path instead of relying on wall clock thresholds on busy CI.
    x = np.arange(10000, dtype=np.int64)
    y = pass_filter("low", Decimal(limit), {"y": x % 50, "z": None})["y"]
    original = native_transform_math.sample_fraction
    calls = 0

    def counted(value):
        nonlocal calls
        calls += 1
        return original(value)

    monkeypatch.setattr(native_transform_math, "sample_fraction", counted)
    line = NativePlotDataItem(x, y)
    line.setDerivativeMode(True)
    exact = [min(Decimal(i % 50), Decimal(limit)) for i in range(len(x))]
    expected = [float(b - a) for a, b in zip(exact, exact[1:], strict=False)]
    np.testing.assert_array_equal(line.getData()[1], expected)
    assert calls == 0
    # A non-binary threshold must fall back, retaining the true distance
    # between adjacent values even if their displayed values are identical.
    clipped = np.array([1, Decimal("1.00000000000000001")], dtype=object)
    line.setData(np.array([1, 2]), clipped)
    assert line.getData()[1][0] == 1e-17


@pytest.mark.parametrize("kind", ["float", "mixed"])
def test_native_subtract_mean_preserves_finite_neighbours(qapplication, kind):
    y = np.array([1., np.nan, 4., 7.]) if kind == "float" else np.array(
        [2**60 + 1, np.nan, 2**60 + 4, Decimal(2**60 + 7)], dtype=object,
    )
    x = np.arange(len(y))
    line = NativePlotDataItem(x, y, subtractMeanMode=True)
    for _, actual in (line.getData(), TransformedTrace(x, y, ("x", "y"), subtract_mean=True).values()):
        np.testing.assert_array_equal(actual, [-3., np.nan, 0., 3.])


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("kind", [float, object])
def test_log_collapse_refuses_only_visible_distinct_readings(qapplication, axis, kind):
    values = np.array([10**15, 10**15 + 1, 10**16], dtype=kind)
    inputs = [values, np.array([1., 2., 3.])]
    line = NativePlotDataItem(*inputs[::1 if axis == 0 else -1])
    line.setLogMode(True, True)
    assert not np.size(line.getData()[axis])
    np.testing.assert_array_equal(line.getOriginalDataset()[axis], values)
    inputs[1][1] = 0.
    line.setData(*inputs[::1 if axis == 0 else -1])
    np.testing.assert_array_equal(line.getData()[axis][[0, 2]], [15., 16.])


@pytest.mark.parametrize("start,stop", [(1., 1.1), (2.5, 2.6), (-2., -1.9)])
def test_fft_regular_stored_coordinates_are_not_described_as_irregular(start, stop):
    x = np.linspace(start, stop, 101)
    y = np.arange(len(x))
    assert not native_transform_math.native_spectrum(x, y).resampled
    x[50] += .0001
    assert native_transform_math.native_spectrum(x, y).resampled
