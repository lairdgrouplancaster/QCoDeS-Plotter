"""Deterministic heatmap inputs for gridding characterisation.

The inputs avoid random generators and transcendental functions: every value
is produced by exactly rounded IEEE arithmetic, so the same arrays result on
every platform and NumPy version. Outputs are another matter: magnitude and
phase projections of complex means use the platform's hypot and arctan2, so
the golden tests compare those projections within a few ULP and pin the
exact real and imaginary means separately.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class HeatmapCase:
    """Flat acquisition-order samples, optionally with a planned shape."""

    x: np.ndarray
    y: np.ndarray
    z: np.ndarray
    planned_shape: tuple[int, int] | None = None
    written: int | None = None
    # Shaped QCoDeS caches hold (slow, fast) arrays; flat ones are unshaped.
    shaped: bool = False


def _mesh(x_values, y_values):
    x_values = np.asarray(x_values, dtype=float)
    y_values = np.asarray(y_values, dtype=float)
    return np.tile(x_values, y_values.size), np.repeat(y_values, x_values.size)


def _signal(count, *, scale=7.0, offset=-1.25):
    index = np.arange(count, dtype=np.int64)
    return ((index * 13) % 17).astype(float) / scale + offset + index / 64.0


def regular_complete():
    x, y = _mesh(np.arange(5) * 0.25, np.arange(4) * 0.5 + 1.0)
    return HeatmapCase(x, y, _signal(x.size))


def incomplete_shaped():
    # Four of five planned slow rows, the last one partly written. QCoDeS
    # pads the unwritten tail of a shaped cache with zeros.
    x, y = _mesh(np.arange(5, dtype=float), np.arange(4, dtype=float) * 2.0)
    z = _signal(x.size)
    written = 13
    z[written:] = 0.0
    return HeatmapCase(
        x.reshape(4, 5), y.reshape(4, 5), z.reshape(4, 5),
        planned_shape=(4, 5), written=written, shaped=True,
    )


def incomplete_unshaped():
    x, y = _mesh(np.arange(5, dtype=float), np.arange(4, dtype=float) * 2.0)
    z = _signal(x.size)
    return HeatmapCase(x, y, z, planned_shape=(20,), written=13)


def gaps():
    x, y = _mesh(np.arange(6, dtype=float), np.arange(6, dtype=float) / 4.0)
    z = _signal(x.size)
    z[[3, 14, 22]] = np.nan
    z[8] = np.inf
    z[27] = -np.inf
    x = x.copy()
    y = y.copy()
    x[30] = np.nan
    y[33] = np.inf
    return HeatmapCase(x, y, z)


def scattered():
    index = np.arange(40, dtype=np.int64)
    x = ((index * 7919) % 1000).astype(float) / 1000.0
    y = ((index * 104729) % 997).astype(float) / 997.0
    return HeatmapCase(x, y, _signal(index.size, scale=3.0))


def jittered():
    x, y = _mesh(np.arange(8, dtype=float) / 8.0, np.arange(8, dtype=float))
    index = np.arange(x.size, dtype=np.int64)
    noise = (((index * 37) % 11) - 5).astype(float) * 1e-5
    return HeatmapCase(x + noise, y, _signal(x.size))


def repeated():
    x, y = _mesh(np.arange(4, dtype=float), np.arange(3, dtype=float))
    x = np.concatenate([x, x[::-1], x])
    y = np.concatenate([y, y[::-1], y])
    z = _signal(x.size)
    # One cell needs exact replay: 1e16 + 1 - 1e16 rounds to zero in floats.
    z[[0, 23, 24]] = [1e16, 1.0, -1e16]
    # Same-sign large values overflow a float sum near the maximum.
    z[[5, 18, 29]] = np.finfo(float).max * np.array([0.75, 0.75, 0.75])
    return HeatmapCase(x, y, z)


def integer_counters():
    x, y = _mesh(np.arange(3, dtype=np.int64), np.arange(2, dtype=np.int64))
    x = np.concatenate([x, x])
    y = np.concatenate([y, y])
    base = np.int64(2**60)
    steps = np.arange(x.size, dtype=np.int64) * 3 + 1
    return HeatmapCase(x, y, base + steps)


def unsigned_counters():
    x, y = _mesh(np.arange(3, dtype=np.int64), np.arange(2, dtype=np.int64))
    x = np.concatenate([x, x])
    y = np.concatenate([y, y])
    steps = np.arange(x.size, dtype=np.uint64) * np.uint64(5) + np.uint64(2)
    return HeatmapCase(x, y, np.uint64(2**63) + steps)


def object_integers():
    x, y = _mesh(np.arange(3, dtype=np.int64), np.arange(2, dtype=np.int64))
    x = np.concatenate([x, x])
    y = np.concatenate([y, y])
    z = np.empty(x.size, dtype=object)
    z[:] = [2**70 + 7 * index - (index % 2) for index in range(x.size)]
    return HeatmapCase(x, y, z)


def huge_floats():
    x, y = _mesh(np.arange(3, dtype=float), np.arange(2, dtype=float))
    x = np.concatenate([x, x])
    y = np.concatenate([y, y])
    largest = np.finfo(float).max
    z = np.array([largest, largest / 2, -largest, 1e308, 3.0, -1e-300] * 2)
    z[6:] = z[6:][::-1]
    return HeatmapCase(x, y, z)


def complex_repeated():
    x, y = _mesh(np.arange(3, dtype=float), np.arange(3, dtype=float))
    x = np.concatenate([x, x])
    y = np.concatenate([y, y])
    real = _signal(x.size)
    imag = _signal(x.size, scale=5.0, offset=0.5)[::-1]
    z = real + 1j * imag
    # Opposite phases in one cell average through the origin.
    z[4], z[13] = -2.0 + 0.0j, 2.0 + 1e-12j
    return HeatmapCase(x, y, z)


def single_row():
    # One slow value: the fast axis is binned while the slow axis stays exact.
    x, y = _mesh(np.arange(12, dtype=float) * 0.5, [3.0])
    return HeatmapCase(x, y, _signal(x.size))


def nonuniform_axes():
    x, y = _mesh([1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 1000.0], [0.0, 0.1, 0.5, 2.0, 2.25])
    return HeatmapCase(x, y, _signal(x.size))


REAL_CASES = {
    "regular": regular_complete,
    "incomplete_shaped": incomplete_shaped,
    "incomplete_unshaped": incomplete_unshaped,
    "gaps": gaps,
    "scattered": scattered,
    "jittered": jittered,
    "repeated": repeated,
    "integer_counters": integer_counters,
    "unsigned_counters": unsigned_counters,
    "object_integers": object_integers,
    "huge_floats": huge_floats,
    "nonuniform": nonuniform_axes,
    "single_row": single_row,
}

COMPLEX_CASES = {"complex_repeated": complex_repeated}
