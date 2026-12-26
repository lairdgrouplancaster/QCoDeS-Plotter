"""Full-resolution heatmaps need no DataFrame or approximate cell sums."""

import sys
from decimal import Decimal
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


def _plot(x, y, values):
    signal = SimpleNamespace(name="signal", depends_on_=("y", "x"))
    parameters = {name: SimpleNamespace(name=name) for name in ("x", "y")}
    processor = PlotProcessor(
        PlotProcessingSpec(signal, parameters, {"x": "x", "y": "y"}, [], chunk_size=2),
        cancelled=lambda: False,
    )
    arrays = {"x": np.array(x), "y": np.array(y), "signal": values}
    result = processor.process(PlotProcessingInput(arrays, {"signal": len(values)}))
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
