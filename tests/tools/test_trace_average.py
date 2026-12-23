"""Physical averages with independent coordinate and arithmetic references."""

from fractions import Fraction

import numpy as np
import pytest

from qplot.tools.trace_average import physical_average


def test_opposite_hall_sweeps_preserve_the_slope():
    field = np.arange(-12, 13) / 4
    # Equal and opposite sweep offsets should vanish, leaving 4 microvolts/T.
    forward = 4 * field + 1.
    backward = 4 * field[::-1] - 1.
    x, y = physical_average([(field, forward), (field[::-1], backward)])
    np.testing.assert_array_equal(x, field)
    np.testing.assert_array_equal(y, 4 * field)
    assert (y[-1] - y[0]) / (x[-1] - x[0]) == 4.


@pytest.mark.parametrize("direction", (1, -1))
def test_mean_at_each_measured_coordinate_against_exact_reference(direction):
    x = np.array([0., 1., 3., 7., 9.])
    rows = [np.array([1e20, .2, -1., np.nan, 7.]),
            np.array([7., .3, -1e20, 1., 4.]),
            np.array([-1e20, .1, 1e20, 2., np.inf])]
    pairs = [(x, rows[0]), (x[::direction], rows[1][::direction]), (x, rows[2])]
    lookup = [dict(zip(axis, values, strict=True)) for axis, values in pairs]
    expected = []
    for coordinate in x:
        readings = [trace[coordinate] for trace in lookup]
        expected.append(float(sum(map(Fraction, readings)) / len(rows))
                        if all(np.isfinite(readings)) else np.nan)
    axis, actual = physical_average(pairs)
    np.testing.assert_array_equal(axis, x)
    np.testing.assert_array_equal(actual, expected)


def test_displaced_resonances_one_clock_tick_apart_are_incompatible():
    x = np.arange(2**60, 2**60 + 5, dtype=np.int64)
    y = np.array([0., 1., 7., 1., 0.])
    with pytest.raises(ValueError, match="coordinates"):
        physical_average([(x, y), (x + 1, y)])
