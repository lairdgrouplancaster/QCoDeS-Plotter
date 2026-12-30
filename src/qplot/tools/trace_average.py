"""Equal-weight means of physical traces with identical measured support."""

import math
from collections.abc import Sequence

import numpy as np

from qplot.datahandling.complex_data import Quantity, resultant_degrees
from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.tools.plot_csv import shared_coordinates_match
from qplot.tools.sample_statistics import finite_mean


def _same_coordinates(reference, candidate):
    if reference.dtype == candidate.dtype and reference.dtype.kind != "O":
        return np.array_equal(reference, candidate)
    return shared_coordinates_match(reference, candidate)


def physical_average(
    traces: Sequence[tuple[np.ndarray, np.ndarray]], *, quantity: Quantity = Quantity.SCALAR,
) -> tuple[np.ndarray, np.ndarray]:
    """Require exact correspondence. Missing partners leave a gap in the result."""
    reference = traces[0][0]
    aligned = []
    for x, y in traces:
        if (x.shape != reference.shape or x.shape != y.shape or not x.size
                or not numeric_isfinite(x).all()):
            raise ValueError("All traces need the same finite X coordinates and paired values.")
        if not _same_coordinates(reference, x):
            if not (_same_coordinates(reference, x[::-1])
                    and (np.all(reference[1:] > reference[:-1])
                         or np.all(reference[1:] < reference[:-1]))):
                raise ValueError("X coordinates must agree exactly, in order or in a reversed sweep.")
            y = y[::-1]
        aligned.append(y)
    if quantity is Quantity.DIRECTION and len(aligned) > 1:
        radians = [np.deg2rad(np.asarray(row, dtype=float)) for row in aligned]
        return reference, resultant_degrees(
            _mean([np.cos(row) for row in radians]), _mean([np.sin(row) for row in radians]),
        )
    return reference, _mean(aligned)


def _mean(samples):
    finite = numeric_isfinite(samples[0])
    for values in samples[1:]:
        finite &= numeric_isfinite(values)
    if not np.any(finite):
        return np.full(finite.shape, np.nan)
    if len(samples) == 1 and finite.all():
        return samples[0]
    if len(samples) == 2 and all(v.dtype.kind == "f" and v.dtype.itemsize <= 8 for v in samples):
        return _float_pair_mean(samples[0], samples[1], finite)

    # Encode each finite binary value in common integer units, then round
    # only the final ratio. This keeps small signals through cancellation.
    mask = None if finite.all() else finite
    total, shift = None, 0
    for values in samples:
        if values.dtype.kind == "f":
            values = values.astype(np.result_type(values.dtype, np.float64), copy=False)
        total, shift = _add_binary_total(total, shift, values, finite_cells=mask)
        if total is None:
            # Extended precision, mixed objects or extreme exponent spread.
            result = np.full(finite.shape, np.nan)
            for i in np.flatnonzero(finite):
                result[i] = finite_mean(np.array([row[i] for row in samples], dtype=object))
            return result
    result = _integer_average(total, len(samples) * (1 << shift))
    result[~finite] = np.nan
    return result


def _float_pair_mean(left: np.ndarray, right: np.ndarray, finite: np.ndarray) -> np.ndarray:
    # Halving commutes with rounding a normal sum. If the mean is
    # subnormal, its sum is already exact in units of the least subnormal.
    # Only an overflowing sum requires halving the (then large) inputs first.
    with np.errstate(over="ignore", invalid="ignore", under="ignore"):
        result = np.add(left, right, dtype=float)
        result[~finite] = np.nan
        overflow = np.isinf(result)
        result[result == 0] = 0.  # Exact cancellation has positive zero.
        result *= .5
        if np.any(overflow):
            result[overflow] = left[overflow] * .5 + right[overflow] * .5
    return result


def _integer_totals(total, values):
    """Accumulate in int64 when proven safe, otherwise use Python integers."""
    lower = int(np.min(values))
    upper = int(np.max(values))
    if total is not None:
        lower += int(np.min(total))
        upper += int(np.max(total))
    if np.iinfo(np.int64).min <= lower and upper <= np.iinfo(np.int64).max:
        # A large unsigned input may wrap before cancellation restores an
        # int64 total; only choose this path when each operand fits too.
        if (int(np.min(values)) >= np.iinfo(np.int64).min
                and int(np.max(values)) <= np.iinfo(np.int64).max
                and (total is None or total.dtype.kind == "i")):
            converted = values.astype(np.int64)
            return converted if total is None else total + converted
    converted = values.astype(object)
    return converted if total is None else total.astype(object) + converted


def _integer_average(total, count):
    # A representable integer numerator needs only the ordinary vectorized
    # division. Otherwise convert each NumPy integer to Python before dividing
    # so conversion cannot round the total prior to forming the mean.
    exact_float_bound = 2 ** (np.finfo(float).nmant + 1)
    if (count <= exact_float_bound and total.dtype.kind != "O"
            and int(np.min(total)) >= -exact_float_bound
            and int(np.max(total)) <= exact_float_bound):
        return total / count
    return np.fromiter((int(value) / count for value in total), dtype=float, count=len(total))


def _binary_integer_samples(values):
    """Represent finite binary samples as integer numerators and one exponent."""
    if values.dtype.kind in "iu":
        return values, 0
    if values.dtype.kind != "f" or not np.all(np.isfinite(values)):
        return None
    if np.finfo(values.dtype).nmant > np.finfo(float).nmant:
        return None
    if np.all(values == np.trunc(values)):
        shift = 0
    else:
        nonzero = np.abs(values[values != 0])
        shift = max(0, 53 - math.frexp(float(np.min(nonzero)))[1])
    with np.errstate(over="ignore"):
        scaled = np.ldexp(values, shift)
    if not np.all(np.isfinite(scaled)):
        return None
    if np.min(scaled) >= -(2**63) and np.max(scaled) < 2**63:
        return scaled.astype(np.int64), shift
    return np.frompyfunc(int, 1, 1)(scaled), shift


def _add_binary_total(total, shift, values, *, finite_cells=None):
    if finite_cells is not None:
        # Invalid cells become gaps after summing their finite neighbours.
        values = np.where(finite_cells, values, 0)
    encoded = _binary_integer_samples(values)
    if encoded is None:
        return None, 0
    numerators, value_shift = encoded
    common_shift = max(shift, value_shift)
    if total is not None and shift != common_shift:
        total = total.astype(object) * (1 << (common_shift - shift))
    if value_shift != common_shift:
        numerators = numerators.astype(object) * (1 << (common_shift - value_shift))
    return _integer_totals(total, numerators), common_shift
