"""Shared heatmap cell means keep their exactness however the work is chunked."""

from decimal import Decimal
from fractions import Fraction

import numpy as np
import pytest

from qplot.tools.heatmap_gridding import mean_grid

pytestmark = pytest.mark.pure


def _risky_samples():
    # Mixed signs and huge magnitudes promote cells to exact sums. A cell can
    # first look safe and become risky only in a later chunk.
    values = np.array([1e16, 3.0, 1.0, -1e16, 2.0, 1e300, -1e300, 5.0, 7.0, -2.0])
    rows = np.array([0, 1, 0, 0, 1, 1, 1, 0, 2, 2])
    columns = np.zeros(values.size, dtype=np.int64)
    return rows, columns, values


@pytest.mark.parametrize("occupied_only", [False, True])
@pytest.mark.parametrize("chunk_size", [None, 1, 2, 3, 100])
def test_means_are_exact_for_every_chunking(chunk_size, occupied_only):
    rows, columns, values = _risky_samples()
    grid = mean_grid(
        (4, 1), rows, columns, values, chunk_size=chunk_size, occupied_only=occupied_only,
    )
    expected = [
        float(sum(map(Fraction, values[rows == row])) / np.count_nonzero(rows == row))
        for row in range(3)
    ]
    np.testing.assert_array_equal(grid[:3, 0], expected)
    assert np.isnan(grid[3, 0])


@pytest.mark.parametrize("values", [np.array([1 + 2j]), np.array([2**70], dtype=object)])
def test_occupied_only_rejects_values_it_would_cast(values):
    with pytest.raises(TypeError, match="real numeric values"):
        mean_grid((1, 1), np.array([0]), np.array([0]), values, occupied_only=True)


@pytest.mark.parametrize("width", [2, 3])
def test_count_gradient_repairs_finite_slope_at_float_limit(width):
    from qplot.tools.plot_tools import differentiate

    step = 2.595919501591735e-308
    readings = np.zeros((width, 3))
    readings[-1] = np.array([4, 5, 5]) * (width - 1)
    grid = mean_grid((1, width), np.zeros(width*3, int), np.repeat(np.arange(width), 3),
                     readings.ravel(), full_resolution=True, scalar_numeric=True)
    expected = float(Fraction(14, 3) / Fraction(step))
    assert np.isfinite(expected)
    result = differentiate("x", {"x": np.arange(width)*step, "z": grid})["z"]
    assert result[0, width-2] == expected


def test_opposing_count_slopes_on_nonuniform_grid_retain_residual():
    from qplot.tools.plot_tools import differentiate

    observations = np.repeat([3e9, 4e9, 72.], 3)
    observations[3] += 1
    grid = mean_grid((1, 3), np.zeros(9, int), np.repeat(np.arange(3), 3), observations,
                     full_resolution=True, scalar_numeric=True)
    # Adjacent secants have weights 2/3 and 1/3 at x=1.
    middle = Fraction(12_000_000_001, 3)
    expected = (2*(middle - 3_000_000_000) + (72-middle)/2)/3
    result = differentiate("x", {"x": np.array([0., 1., 3.]), "z": grid})["z"]
    assert result[0, 1] == float(expected)


def test_opposite_sign_fractional_revisits_round_only_after_division():
    readings = np.array([[.75, .75, -.25], [.75, .75, -.25 - 2**-53]])
    expected = [float(sum(map(Fraction, row)) / 3) for row in readings]
    assert expected[0] > expected[1]
    for full in (False, True):
        grid = mean_grid((1, 2), np.zeros(6, int), np.repeat([0, 1], 3), readings.ravel(),
                         full_resolution=full, scalar_numeric=True)
        np.testing.assert_array_equal(grid[0], expected)


@pytest.mark.parametrize("n", [2, 3, 7, 32, 1025])
def test_fractional_cell_means_match_exact_quotients(n):
    rows = np.random.default_rng(172).standard_normal((24, n))
    rows[0] = np.nextafter(0., 1.) * np.arange(1, n+1)
    rows[1] = np.resize([.5, np.nextafter(.5, 1.)], n)
    rows[2] = np.resize([.75, -.75, 1e-300], n)
    expected = [float(sum(map(Fraction, row)) / n) for row in rows]
    grid = mean_grid((1, len(rows)), np.zeros(rows.size, int), np.repeat(np.arange(len(rows)), n),
                     rows.ravel(), full_resolution=True, scalar_numeric=True)
    np.testing.assert_array_equal(grid[0], expected)


def test_only_cells_with_whole_readings_need_counter_reduction(monkeypatch):
    from qplot.tools import heatmap_gridding

    calls = []
    original = heatmap_gridding.bin_means

    def observe(shape, *args, **kwargs):
        calls.append(shape)
        return original(shape, *args, **kwargs)

    monkeypatch.setattr(heatmap_gridding, "bin_means", observe)
    values = np.array([[.25, -.375, .5], [1., -.25, .125], [2., 2., 3.], [-.1, .1, 1e-25]])
    rows = np.repeat(np.arange(4), 3)
    grid = mean_grid((4, 1), rows, np.zeros_like(rows), values.ravel(),
                     full_resolution=True, scalar_numeric=True)
    expected = [float(sum(map(Fraction, row)) / 3) for row in values]
    np.testing.assert_array_equal(grid.astype(float)[:, 0], expected)
    assert str(grid[2, 0]) == "2." + "3" * 33
    assert calls == [(2,)]


@pytest.mark.parametrize("base", [10**3, 10**9, 2**32, 10**12, 10**15])
@pytest.mark.parametrize("n", [3, 7])
def test_counter_operations_preserve_fractional_steps_and_csv(base, n, monkeypatch):
    from qplot.tools import plot_tools

    readings = np.full((3, n), float(base))
    readings[:, 0] += [1, 2, 4]
    grid = mean_grid((1, 3), np.zeros(3*n, int), np.repeat(np.arange(3), n),
                     readings.ravel(), scalar_numeric=True, full_resolution=True)
    exact = [Fraction(base) + Fraction(k, n) for k in (1, 2, 4)]
    text = [str(v) for v in grid.flat]
    calls = []
    original = plot_tools.sample_fraction

    def observe(value):
        if isinstance(value, Decimal):
            calls.append(value)
        return original(value)

    monkeypatch.setattr(plot_tools, "sample_fraction", observe)
    data = {"z": grid, "x": np.arange(3.) / 64}
    slopes = plot_tools.differentiate("x", data)["z"]
    centred = plot_tools.subtract_mean("x", data)["z"]
    expected = [(exact[1] - exact[0])*64, (exact[2] - exact[0])*32, (exact[2] - exact[1])*64]
    np.testing.assert_allclose(slopes[0], list(map(float, expected)), atol=1e-14, rtol=1e-14)
    residuals = [float(v - sum(exact)/3) for v in exact]
    np.testing.assert_allclose(centred[0], residuals, atol=1e-14, rtol=1e-14)
    assert text == [str(v) for v in grid.flat]
    assert bool(calls) == (base >= 2**32)
