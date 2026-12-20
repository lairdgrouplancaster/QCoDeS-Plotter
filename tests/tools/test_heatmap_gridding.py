"""Shared heatmap cell means keep their exactness however the work is chunked."""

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
