"""Independent reference scan shared by loader, interaction and export checks."""

import math
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from random import Random

import numpy as np
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)

# All positions, including the expected bin centres, are representable exactly.
# The smallest separation is a quarter of a hertz at 5 GHz.
CENTRE = 5_000_000_000
TICKS = (-5, -4, 1, 4, 8, 15)
X = tuple(CENTRE + tick / 4 for tick in TICKS)
Y = (-8, -3, 4, 10)
NAMES = ("slow", "fast", "signal")
ENCODINGS = ("scalar", "row", "ragged", "blocks", "full", "singleton")


def scan(seed=None):
    """Acquisition order matters. Revisit selected cells and leave others empty."""
    repeats = {(2, 1), (1, 3), (3, 4)}
    increasing = False
    if seed is not None:
        random = Random(seed)
        increasing = bool(random.getrandbits(1))
        repeats = {(j, random.randint(1, len(X) - 1)) for j in random.sample(range(len(Y)), 3)}
    points = []
    for j, y in enumerate(Y if increasing else reversed(Y)):
        row = TICKS if increasing else reversed(TICKS)
        for i, tick in enumerate(row):
            if (j, i) in repeats:
                _, x, previous = points[-1]
                value = previous + 13 + 2 * j
            else:
                x = CENTRE + tick / 4
                value = tick**2 - 7 * tick + 4 * tick * y - 5 * y + 23
            points.append((y, x, value))
        increasing = not increasing
    return points


def assert_counter_mean(actual, samples):
    """Check numeric CSV precision as well as the original binary64 projection."""
    samples = [Fraction(value) for value in samples]
    reference = sum(samples) / len(samples)
    assert float(actual) == float(reference)
    if reference.denominator == 1:
        assert Fraction(actual) == reference
    else:
        # At 28 significant digits even a uint64 offset leaves eight
        # fractional digits. Compare against an independent rational result.
        with localcontext() as context:
            context.prec = 28
            assert +Decimal(str(actual)) == Decimal(reference.numerator) / Decimal(reference.denominator)


def _records(points, encoding):
    if encoding == "scalar":
        # QCoDeS unrolls numeric vectors into scalar SQL rows. Its single
        # point writer casts setpoints to float before SQLite sees them.
        yield tuple(np.asarray(column) for column in zip(*points, strict=True))
        return
    shapes = {
        "row": [(6,)] * 4,
        "ragged": [(3,), (7,), (1,), (8,), (5,)],
        "blocks": [(2, 4), (1, 3), (3, 3), (1, 4)],
        "full": [(4, 6)],
        "singleton": [(1, 1)] * len(points),
    }[encoding]
    offset = 0
    for shape in shapes:
        end = offset + math.prod(shape)
        y, x, z = (np.asarray(column).reshape(shape)
                   for column in zip(*points[offset:end], strict=True))
        yield y.flat[0].item() if encoding == "row" else y, np.asfortranarray(x), z
        offset = end
    assert offset == len(points)


def write_scan(path, points, encoding, *, live, shaped=False):
    return write_records(path, _records(points, encoding), encoding, live=live,
                         shape=(len(Y), len(X)) if shaped else None)


def write_records(path, records, encoding, *, live, shape=None):
    """Use a new QCoDeS database and close every writer before starting qPlot."""
    assert not path.exists()
    initialise_or_create_database_at(str(path), journal_mode="WAL" if live else "DELETE")
    experiment = load_or_create_experiment("equivalent", sample_name="synthetic")
    saver = None
    try:
        measurement = Measurement(exp=experiment)
        kind = "numeric" if encoding == "scalar" else "array"
        measurement.register_custom_parameter(
            "slow", unit="mV", paramtype="numeric" if encoding == "row" else kind,
        )
        measurement.register_custom_parameter("fast", unit="Hz", paramtype=kind)
        measurement.register_custom_parameter(
            "signal", unit="nA", paramtype=kind, setpoints=NAMES[:2],
        )
        if shape is not None:
            measurement.set_shapes({"signal": shape})
        with measurement.run(write_in_background=False, in_memory_cache=False) as saver:
            for record in records:
                saver.add_result(*zip(NAMES, record, strict=True))
        return saver.dataset.run_id, saver.dataset.guid
    finally:
        if saver is not None:
            saver.dataset.conn.close()
        experiment.conn.close()


@dataclass(frozen=True)
class ExpectedScan:
    x: tuple
    y: tuple
    counts: np.ndarray
    values: np.ndarray


def reference(points, *, binned=False, subtract_row=False):
    """Use physical pairs and rational means, independent of qPlot's reducers."""
    xs, ys = X, Y
    if binned:
        # Extend the scan by half the nominal pitch at each end. The three
        # intervals in quarter-hertz units are [-7, 1), [1, 9), [9, 17].
        # The two voltage intervals are [-11, 1) and [1, 13].
        xs = tuple(CENTRE + tick / 4 for tick in (-3, 5, 13))
        ys = (-5, 7)
    groups = defaultdict(list)
    for y, x, z in points:
        if not math.isfinite(z):
            continue
        if binned:
            x = xs[int(x >= CENTRE + 0.25) + int(x >= CENTRE + 2.25)]
            y = ys[int(y >= 1)]
        groups[y, x].append(Fraction(z))

    means = {key: sum(samples) / len(samples) for key, samples in groups.items()}
    if subtract_row:
        for y in ys:
            row = [key for key in means if key[0] == y]
            offset = sum(means[key] for key in row) / len(row)
            for key in row:
                means[key] -= offset
    counts = np.array([[len(groups[y, x]) for x in xs] for y in ys])
    values = np.array([[float(means.get((y, x), math.nan)) for x in xs] for y in ys])
    return ExpectedScan(xs, ys, counts, values)


def assert_grid(route, axes, grid, expected, *, atol=0):
    """Report the first wrong physical cell, including a misplaced empty cell."""
    np.testing.assert_array_equal(axes["x"], expected.x, err_msg=route)
    np.testing.assert_array_equal(axes["y"], expected.y, err_msg=route)
    assert grid.shape == expected.values.shape, route
    for j, y in enumerate(expected.y):
        for i, x in enumerate(expected.x):
            observed = float(grid[j, i])
            target = expected.values[j, i]
            if math.isnan(target):
                correct = math.isnan(observed)
            else:
                correct = math.isclose(observed, target, rel_tol=0, abs_tol=atol)
            assert correct, (
                f"{route} at x={x} Hz, y={y} mV, {expected.counts[j, i]} samples, "
                f"expected {target} nA, observed {observed} nA"
            )
