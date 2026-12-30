"""Full-resolution heatmaps need no DataFrame or approximate cell sums."""

import sys
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest

from qplot.tools.general import data2matrix
from qplot.tools.plot_processing import (
    PlotProcessingInput,
    PlotProcessingSpec,
    PlotProcessor,
)

pytestmark = pytest.mark.pure


def _plot(x, y, values, *, parameter_type="array"):
    signal = SimpleNamespace(name="signal", depends_on_=("y", "x"), type=parameter_type)
    parameters = {name: SimpleNamespace(name=name) for name in ("x", "y")}
    processor = PlotProcessor(
        PlotProcessingSpec(signal, parameters, {"x": "x", "y": "y"}, [], chunk_size=2),
        cancelled=lambda: False,
    )
    arrays = {"x": np.array(x), "y": np.array(y), "signal": values}
    result = processor.process(PlotProcessingInput(arrays, {"signal": len(values)}, from_cache=True))
    assert result.heatmap_full_resolution
    return result


def test_float_grid_keeps_missing_bands_and_compensated_means_without_pandas(monkeypatch):
    monkeypatch.setitem(sys.modules, "pandas", None)
    largest = np.finfo(float).max
    values = np.array([1e16, 1e16, np.inf, 1, 1, -1e16, 1, largest, largest, 5, np.nan])
    original = values.copy()
    result = _plot(
        [3, 12, 0, 12, 3, 12, 3, 0, 0, 12, 15],
        [7, -1, 2, -1, 7, -1, 7, 7, 7, 7, -1],
        values,
    )
    np.testing.assert_array_equal(result.axis_data["x"], [0, 3, 12, 15])
    np.testing.assert_array_equal(result.axis_data["y"], [-1, 2, 7])
    np.testing.assert_array_equal(result.dataGrid, [
        [np.nan, np.nan, 1 / 3, np.nan],
        [np.nan] * 4,
        [largest, 10_000_000_000_000_002 / 3, 5, np.nan],
    ])
    np.testing.assert_array_equal(values, original)


@pytest.mark.parametrize("samples", [
    [2**42] * 2999 + [2**42 + 1],
    [2**51, 2**51 + .5, 2**51 + .5],
    [2**51, 1, -(2**51)],
    [2**51, .125, -(2**51), .125, 0.],
])
def test_cached_scalar_revisits_keep_fractional_counts_and_cancellation(samples):
    # The scalar cache holds ordinary SQL integers in binary64 columns.
    # Compare with a rational sum of the original visits, including mixed
    # storage, and keep another occupied cell as an independent control.
    result = _plot([0] * len(samples) + [1], [0] * (len(samples) + 1),
                   np.array([*samples, 7.]), parameter_type="numeric")
    expected = sum(map(Fraction, samples)) / len(samples)
    assert abs(Fraction(result.dataGrid[0, 0]) - expected) < Fraction(1, 10**18)
    assert result.dataGrid[0, 1] == 7.


def test_duplicate_longdouble_readings_use_a_supported_mean_buffer():
    # Windows longdouble can have binary64 precision but a distinct buffer format.
    values = np.array([2.25, 3.75, 5.5], dtype=np.longdouble)
    result = _plot([5, 5, 2], [7, 7, 7], values)
    assert result.dataGrid.tolist() == [[5.5, 3]]
    assert data2matrix([7, 7, 7], [5, 5, 2], values).to_numpy().tolist() == [[5.5, 3]]


@pytest.mark.parametrize("dtype", [np.int64, np.uint64, object])
def test_integer_grid_retains_single_ticks_and_half_ticks_without_pandas(monkeypatch, dtype):
    monkeypatch.setitem(sys.modules, "pandas", None)
    base = 2**60
    result = _plot([5, 2, 5], [7, -1, 7], np.array([base, base + 1, base + 1], dtype=dtype))
    assert result.dataGrid[0, 0] == base + 1
    assert result.dataGrid[1, 1] == Decimal(base) + Decimal("0.5")
    assert np.isnan(result.dataGrid[0, 1]) and np.isnan(result.dataGrid[1, 0])


@pytest.mark.parametrize("short", [0, 1, 2])
def test_public_matrix_never_broadcasts_unequal_columns(short):
    columns = [np.arange(2, dtype=float) for _ in range(3)]
    columns[short] = columns[short][:1]
    with pytest.raises(ValueError):
        data2matrix(*columns)


def test_public_matrix_returns_complex_means_without_display_projection():
    matrix = data2matrix([2, 2, 1], [3, 3, 0], [1 + 2j, -3 + 4j, -2j])
    assert matrix.loc[2, 3] == -1 + 3j
    assert matrix.loc[1, 0] == -2j


def test_public_complex_mean_keeps_small_terms_and_skips_invalid_pairs():
    values = [1e16 + 1e16j, 1 + 1j, 1 + 1j, complex(2, np.nan)]
    matrix = data2matrix([0] * 4, [0] * 4, values)
    mean = 10_000_000_000_000_002 / 3
    assert matrix.loc[0, 0] == complex(mean, mean)


@pytest.mark.parametrize("dtype", [np.int64, np.uint64])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("count", [8, 9])
def test_grouped_readbacks_preserve_individual_ticks(dtype, swap, count):
    # X readings vary by row, but only one observation occupies each cell.
    y = np.repeat(np.arange(3), 3)[:count]
    column = np.tile(np.arange(3), 3)[:count]
    x = 3 + column + (y - 1) * .01
    ticks = np.arange(2**53, 2**53 + 3, dtype=dtype)
    signal = SimpleNamespace(name="signal", depends_on_=("y", "x"))
    parameters = {name: SimpleNamespace(name=name) for name in ("x", "y")}
    axes = {"x": "y", "y": "x"} if swap else {"x": "x", "y": "y"}
    processor = PlotProcessor(
        PlotProcessingSpec(signal, parameters, axes, []), cancelled=lambda: False,
    )
    arrays = {"x": x, "y": y, "signal": ticks[column]}
    result = processor.process(PlotProcessingInput(arrays, {"signal": count}, (3, 3)))
    from qplot.tools.heatmap_resolution import resolution_report, resolution_summary

    report = resolution_report(result)
    assert (report.source.rows, report.source.columns) == (3, 3)
    assert "averaged" not in resolution_summary(report)
    grid = result.dataGrid.T if swap else result.dataGrid
    assert grid.shape == (3, 3)
    assert grid.ravel()[:count].tolist() == [2**53 + i % 3 for i in range(count)]
    if count == 8:
        assert np.isnan(grid[2, 2])


@pytest.mark.parametrize("mode", ["magnitude", "real", "imag"])
def test_projected_complex_duplicate_means_use_whole_pairs(mode):
    from qplot.tools.heatmap_gridding import mean_grid

    source = np.array([1e16, 1., 1., 1., 1., 1e16, complex(12., np.nan), -2., 2.])
    if mode == "imag":
        source *= 1j
    grid = mean_grid(
        (1, 3), np.zeros(9, dtype=int), np.array([0, 0, 0, 1, 1, 1, 1, 2, 2]), source,
        complex_mode=mode, full_resolution=True,
    )
    expected = 10_000_000_000_000_002 / 3
    np.testing.assert_array_equal(grid, [[expected, expected, 0.]])


@pytest.mark.parametrize("dtype", [float, complex])
@pytest.mark.parametrize("chunk", [None, 4096])
def test_bounded_means_of_constant_readings_are_independent_of_visit_count(dtype, chunk):
    from qplot.tools.heatmap_gridding import mean_grid

    reading = 1_234_567_890_123_456.
    n = 100_000
    values = np.full(n + 1, reading, dtype=dtype)
    columns = np.zeros(n + 1, dtype=int)
    columns[-1] = 1
    grid = mean_grid((1, 2), columns * 0, columns, values,
                     complex_mode="real", chunk_size=chunk)
    np.testing.assert_array_equal(grid, [[reading, reading]])


@pytest.mark.parametrize("reading,repeats", [(float(2**53 - 1), 5), (.1, 3), (.1, 100_003)])
@pytest.mark.parametrize("full,chunk", [(True, None), (False, None), (False, 2)])
def test_equal_visits_do_not_acquire_a_gradient_after_division(reading, repeats, full, chunk):
    from qplot.tools.heatmap_gridding import mean_grid

    values = np.full(repeats + 2, reading)
    columns = np.zeros(values.size, dtype=int)
    columns[-2:] = [1, 2]
    grid = mean_grid((1, 3), columns * 0, columns, values, full_resolution=full,
                     chunk_size=chunk if repeats < 10 else 4096)
    np.testing.assert_array_equal(grid, [[reading] * 3])
    np.testing.assert_array_equal(np.gradient(grid, axis=1), [[0., 0., 0.]])
