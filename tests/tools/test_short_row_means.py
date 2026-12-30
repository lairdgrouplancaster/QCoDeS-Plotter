"""Independent residuals and work bounds for short binary rows."""

from fractions import Fraction
from itertools import permutations

import numpy as np
import pytest

from qplot.tools.plot_tools import subtract_mean


def _reference(row):
    samples = [Fraction(float(value)) for value in row if np.isfinite(value)]
    mean = sum(samples) / len(samples)
    return [float(Fraction(float(value)) - mean) if np.isfinite(value) else np.nan for value in row]


@pytest.mark.parametrize("width", [3, 4, 5, 31, 32, 511, 512, 513])
def test_short_rows_round_the_exact_residual_once(width):
    rng = np.random.default_rng(width)
    rows = rng.uniform(1, 2, (9, width))
    rows[::2, ::2] *= -1
    rows = np.ldexp(rows, np.arange(-800, 801, 200)[:, None])
    expected = np.asarray([_reference(row) for row in rows])
    np.testing.assert_array_equal(subtract_mean("x", {"z": rows})["z"], expected)
    np.testing.assert_array_equal(subtract_mean("y", {"z": rows.T})["z"], expected.T)


@pytest.mark.parametrize("triple", [
    (1., np.nextafter(1., 2.), -1.5),
    (1., np.nextafter(1., 2.), np.nan),
    (2.**1000, 1., -(2.**1000)),
    (0., np.nextafter(0., 1.), np.finfo(float).tiny),
    (np.finfo(float).max, np.nextafter(np.finfo(float).max, 0.), np.finfo(float).max),
])
def test_short_row_permutations_and_fallback(triple):
    rows = np.array(list(permutations(triple)))
    np.testing.assert_array_equal(subtract_mean("x", {"z": rows})["z"], [_reference(row) for row in rows])


def test_short_rows_bound_work_by_chunk_and_keep_cancellation():
    rows = np.tile([1., 1.5, np.nextafter(1., 2.)], (50_000, 1))
    calls = []

    def check():
        calls.append(True)
        return False

    centered = subtract_mean("x", {"z": rows}, cancelled_callback=check)["z"]
    np.testing.assert_array_equal(centered, np.tile(_reference(rows[0]), (len(rows), 1)))
    assert 3 <= len(calls) < 100
    calls.clear()
    with pytest.raises(InterruptedError):
        subtract_mean("x", {"z": rows}, cancelled_callback=lambda: check() or len(calls) == 3)
