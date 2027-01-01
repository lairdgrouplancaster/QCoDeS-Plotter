"""Finite sample summaries without offset loss or intermediate overflow."""

import math
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import chain, repeat
from sys import float_info

import numpy as np

# A binary64 significand has fewer than 2**53 integer units. Even if
# every sample has the same sign and exponent, one block fits in int64.
_FLOAT_BLOCK = 1 << (63 - float_info.mant_dig)
# For shorter rows the scalar exact total costs less than initialising
# the exponent bins. This crossover changes only the cost, never precision.
_BINNED_SUM_MIN_SAMPLES = 32
_MIN_FREXP = float_info.min_exp - (float_info.mant_dig - 1)


def _scalar(value):
    return value.item() if isinstance(value, np.generic) else value


def sample_fraction(value):
    """Retain a recorded scalar exactly, including NumPy extended floats."""
    if isinstance(value, np.floating):
        # longdouble.item() can remain a NumPy scalar, which Fraction does
        # not accept. Its integer ratio also preserves wider mantissas.
        return Fraction(*value.as_integer_ratio())
    return Fraction(_scalar(value))


def _float_blocks(values, check_cancelled):
    for start in range(0, values.size, _FLOAT_BLOCK):
        check_cancelled()
        yield values[start:start + _FLOAT_BLOCK]


def exact_short_row_residuals(rows: np.ndarray) -> np.ndarray | None:
    """Centre one bounded block of finite binary64 rows on exact integer lattices.

    Return None if even one observation needs the general rational path.
    """
    width = rows.shape[1]
    if rows.dtype != np.float64 or not 2 < width <= _FLOAT_BLOCK // 2:
        return None
    # Reserve a sign bit and enough room for both terms of n*x - sum(x).
    # Each unit count is strictly below 2**bits in magnitude.
    bits = 63 - (2 * width - 1).bit_length()
    scale = np.frexp(np.max(np.abs(rows), axis=1, keepdims=True))[1] - bits
    # Even the smallest nonzero residual (one unit / width) must be
    # normal, so rescaling the rounded quotient cannot double-round.
    if np.any(scale < float_info.min_exp - 1 + (width - 1).bit_length()):
        return None
    units = np.ldexp(rows, -scale).astype(np.int64)
    if not np.array_equal(np.ldexp(units, scale), rows):
        return None
    numerators = width * units - units.sum(axis=1, keepdims=True)
    # Python integer division rounds the ratio directly. Converting a
    # numerator larger than 2**53 to binary64 first would lose low bits.
    residuals = np.fromiter(
        (value / width for value in numerators.ravel().tolist()),
        dtype=float, count=rows.size,
    )
    return np.ldexp(residuals.reshape(rows.shape), scale)


def _float_total(values, check_cancelled):
    """Sum finite binary64 samples exactly, including subnormals."""
    # frexp gives x = fraction * 2**exponent, with exponent in
    # [-1073, 1024] and fraction * 2**53 an exact signed integer.
    # Sum like exponents in int64, then combine them as Python integers.
    bins = np.empty(float_info.max_exp - _MIN_FREXP + 1, dtype=np.int64)
    total = 0
    for block in _float_blocks(values, check_cancelled):
        fractions, exponents = np.frexp(block.astype(float, copy=False))
        if not np.isfinite(fractions).all():
            raise ValueError("An exact sum requires finite samples.")
        units = (fractions * 2**float_info.mant_dig).astype(np.int64)
        bins.fill(0)
        np.add.at(bins, exponents - _MIN_FREXP, units)
        total += sum(int(bins[i]) << int(i) for i in np.flatnonzero(bins))
    return total, 1 << (float_info.mant_dig - _MIN_FREXP)


def _binary64_trace(values):
    return values.ndim == 1 and values.dtype.kind == "f" and values.dtype.itemsize <= 8


def _binary_total(values, check_cancelled):
    """Accumulate recorded integers/binary floats without per-cell Fractions."""
    if _binary64_trace(values) and values.size >= _BINNED_SUM_MIN_SAMPLES:
        return _float_total(values, check_cancelled)
    total, denominator = 0, 1
    if values.dtype.kind in "iu":
        flat = values.ravel()
        for start in range(0, values.size, 65536):
            check_cancelled()
            total += np.sum(flat[start:start + 65536], dtype=object)
        return int(total), denominator
    for index, value in enumerate(values.flat):
        if index % 1024 == 0:
            check_cancelled()
        if isinstance(value, (int, np.integer)):
            total += int(value) * denominator
        elif isinstance(value, (float, np.floating)):
            numerator, divisor = value.as_integer_ratio()
            # Binary denominators are powers of two, so their maximum is
            # their common denominator. Neither source nor total is rounded.
            if divisor > denominator:
                total *= divisor // denominator
                denominator = divisor
            total += numerator * (denominator // divisor)
        else:
            return None
    return total, denominator


def finite_sum_is_zero(values, *, check_cancelled=lambda: None):
    """Distinguish exact cancellation from a finite mean rounded to zero."""
    values = np.asarray(values)
    exact = _binary_total(values, check_cancelled)
    if exact is not None:
        check_cancelled()
        return exact[0] == 0
    total = Fraction()
    for index, value in enumerate(values.flat):
        if index % 1024 == 0:
            check_cancelled()
        total += sample_fraction(value)
    check_cancelled()
    return total == 0


def _checked_samples(values, check_cancelled):
    for index, value in enumerate(values.flat):
        if index % 1024 == 0:
            check_cancelled()
        yield value


def exact_finite_mean(values, *, check_cancelled=lambda: None) -> Fraction:
    """Keep a finite mean exact when it will be subtracted from another mean."""
    values = np.asarray(values)
    exact = _binary_total(values, check_cancelled)
    if exact is not None:
        total, denominator = exact
        check_cancelled()
        return Fraction(total, denominator * values.size)
    return sum((sample_fraction(v) for v in _checked_samples(values, check_cancelled)), Fraction()) / values.size


def _constant_float(values, check_cancelled=lambda: None) -> float | None:
    """Return an identical reading directly, avoiding sum-then-divide rounding."""
    if not len(values) or values[0] != values[-1]:
        return None
    first = values[0]
    if len(values) <= 16:
        return float(first) if all(value == first for value in values) else None
    for block in _float_blocks(np.asarray(values), check_cancelled):
        if not np.all(block == first):
            return None
    return float(first)


def packed_float_mean(values: memoryview, *, round_once: bool = False) -> float:
    """Mean one bounded interval of finite binary64 samples in a packed strip.

    Iterating the one-dimensional buffer yields Python floats directly.
    General arrays and cancellable jobs use finite_mean instead.
    """
    constant = _constant_float(values)
    if constant is not None:
        return constant
    try:
        count = len(values)
        mean = math.fsum(values) / count
        if round_once:
            # Rounding a sum before division can erase a one-step difference
            # between cells. Sum the residual without rounding count * mean.
            # Inside the nearer midpoint in its direction the answer stands.
            # Replay ties too, including half a subnormal step.
            residual = math.fsum(chain(values, repeat(-mean, count)))
            if residual:
                neighbour = math.nextafter(mean, math.copysign(math.inf, residual))
                step = count * abs(neighbour - mean)
                # Strictly past the midpoint but no farther than the
                # neighbour itself, the nearer answer is unambiguous.
                if step < 2 * abs(residual) <= 2 * step:
                    return neighbour
                if 2 * abs(residual) >= step:
                    return float(exact_finite_mean(values))
        return mean
    except OverflowError:
        return float(exact_finite_mean(values))


def exact_sample_mean(samples, check_cancelled):
    """Keep counter offsets and fractional steps, including extended singletons."""
    total = Fraction()
    extended = False
    for value in _checked_samples(samples, check_cancelled):
        if isinstance(value, np.generic):
            value = value.item()
        if samples.size == 1 and not isinstance(value, np.floating):
            return value
        extended |= isinstance(value, np.floating)
        total += sample_fraction(value)
    return exact_cell_value(total / samples.size, extended=extended)


def exact_cell_value(mean: Fraction, *, extended: bool = False) -> int | Decimal:
    """Retain integer ticks and fractional offsets in processing and numeric CSV."""
    if mean.denominator == 1 and not extended:
        return int(mean)
    # Decimal remains a numeric CSV cell. Use it for extended singleton
    # readings too, as longdouble cannot compare with Decimal means.
    with localcontext() as context:
        context.prec = max(34, Decimal(abs(mean.numerator)).adjusted() + 18)
        return Decimal(mean.numerator) / Decimal(mean.denominator)


def finite_mean(values, *, check_cancelled=lambda: None):
    """Mean finite recorded samples, retaining integer and decimal precision."""
    values = np.asarray(values)
    # Extended floats also lose recorded residuals when math.fsum converts
    # each input to a Python float before summing. Reuse exact binary totals.
    if values.dtype.kind in "iuO" or (values.dtype.kind == "f" and values.dtype.itemsize > 8):
        mean = exact_finite_mean(values, check_cancelled=check_cancelled)
        try:
            return float(mean)
        except OverflowError:
            # A finite extended mean may exceed the display float range.
            # Retain the ordinary float path's signed infinity result.
            return math.inf if mean > 0 else -math.inf
    check_cancelled()
    constant = _constant_float(values.ravel(), check_cancelled)
    if constant is not None:
        return constant
    try:
        if _binary64_trace(values) and values.size >= _FLOAT_BLOCK:
            # Keep one compensated sum across all blocks, with the same
            # cancellation cadence but no Python loop over individual cells.
            blocks = _float_blocks(values, check_cancelled)
            return math.fsum(chain.from_iterable(block.tolist() for block in blocks)) / values.size
        return math.fsum(_checked_samples(values, check_cancelled)) / values.size
    except OverflowError:
        # The sum can exceed float's range even though its mean cannot.
        return float(exact_finite_mean(values, check_cancelled=check_cancelled))


def finite_standard_deviation(values, *, check_cancelled=lambda: None):
    """Population deviation with subtraction before conversion and scaling."""
    values = np.asarray(values).ravel()
    # Subtract extended floating anchors before narrowing to display precision,
    # just as for nearby integer/object samples above float64's precision.
    if values.dtype.kind in "iuO" or (values.dtype.kind == "f" and values.dtype.itemsize > 8):
        anchor = sample_fraction(values[0])
        try:
            if values.dtype.kind in "iu":
                # Python-integer subtraction cannot wrap at signed/unsigned
                # endpoints and converts only the already-centered values.
                shifted = np.empty(values.shape, dtype=float)
                for start in range(0, values.size, 65536):
                    check_cancelled()
                    block = slice(start, start + 65536)
                    shifted[block] = values[block].astype(object) - anchor.numerator
            else:
                def difference(value):
                    if isinstance(value, (int, np.integer)):
                        numerator, denominator = int(value), 1
                    elif isinstance(value, (float, np.floating)):
                        numerator, denominator = value.as_integer_ratio()
                    else:
                        return float(sample_fraction(value) - anchor)
                    return (numerator * anchor.denominator - anchor.numerator * denominator) / (
                        denominator * anchor.denominator)
                shifted = np.fromiter(
                    (difference(v) for v in _checked_samples(values, check_cancelled)),
                    dtype=float, count=values.size,
                )
        except OverflowError:
            shifted = np.full(values.shape, np.inf)
    else:
        values = values.astype(np.float64, copy=False)
        with np.errstate(over="ignore", invalid="ignore"):
            shifted = values - values[0]
    if not np.all(np.isfinite(shifted)):
        # Opposite finite extremes can have unrepresentable differences.
        scale = float(np.max(np.abs(values.astype(float))))
        normalized = values.astype(float) / scale
    else:
        scale = float(np.max(np.abs(shifted)))
        if scale == 0:
            return 0.
        normalized = shifted / scale
    centered = normalized - finite_mean(normalized, check_cancelled=check_cancelled)
    variance = math.fsum(float(v) * float(v) for v in _checked_samples(centered, check_cancelled)) / values.size
    return math.sqrt(variance) * scale
