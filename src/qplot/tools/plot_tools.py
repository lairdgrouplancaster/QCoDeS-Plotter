"""Numerical operations for plots and slices.

Declare new operations in ``operation_registry``, which also defines the
array mapping and cancellation contract in ``execute_operations``.
"""
from decimal import Decimal, localcontext
from fractions import Fraction

import numpy as np

from qplot.datahandling.numeric_samples import numeric_isfinite, numeric_isnan
from qplot.tools.sample_statistics import (
    exact_finite_mean,
    exact_short_row_residuals,
    sample_fraction,
)


def _integer_differences(values, axis=0, step=1, *, cancelled_callback=None):
    """Subtract before conversion; int64 and uint64 gaps can exceed int64."""
    exact_values = np.moveaxis(values.astype(object), axis, -1)
    if values.dtype.kind == "O" and not _integer_samples(values, cancelled_callback):
        # Python also rounds integers before subtracting binary floats.
        # Exact mixed cells preserve steps above 2**53 and allow subtraction
        # between decimal clipping bounds and original binary floats.
        # Missing cells and infinities cannot be converted to Fraction. Keep
        # those as floats so they propagate through only their own stencils.
        finite = numeric_isfinite(exact_values)
        left_values, right_values = exact_values[..., :-step], exact_values[..., step:]

        def mixed_differences():
            pairs = zip(left_values.flat, right_values.flat,
                        finite[..., :-step].flat, finite[..., step:].flat, strict=True)
            for index, (left, right, left_finite, right_finite) in enumerate(pairs):
                if index % 1024 == 0:
                    _check_cancelled(cancelled_callback)
                if left_finite and right_finite:
                    difference = _sample_fraction(right) - _sample_fraction(left)
                else:
                    difference = float(right) - float(left)
                yield _fraction_as_float(difference)

        numeric = np.fromiter(mixed_differences(), dtype=np.float64,
                              count=left_values.size).reshape(left_values.shape)
        return np.moveaxis(numeric, -1, axis)
    with np.errstate(over="ignore", invalid="ignore"):
        differences = exact_values[..., step:] - exact_values[..., :-step]
    try:
        numeric = differences.astype(np.float64)
    except OverflowError:
        # Fraction differences from decimal clipping may exceed float64.
        # Keep signed overflow so finite-input secant/stencil repair can
        # divide the exact difference before rounding the resulting quotient.
        def rounded_cells():
            for index, value in enumerate(differences.flat):
                if index % 1024 == 0:
                    _check_cancelled(cancelled_callback)
                yield _fraction_as_float(value)

        numeric = np.fromiter(rounded_cells(), dtype=np.float64,
                              count=differences.size).reshape(differences.shape)
    return np.moveaxis(numeric, -1, axis)


def _checked_samples(values, cancelled_callback):
    for index, value in enumerate(values.flat):
        if index % 1024 == 0:
            _check_cancelled(cancelled_callback)
        yield value
    _check_cancelled(cancelled_callback)


def _integer_samples(values, cancelled_callback=None):
    if values.dtype.kind in "iu":
        return True
    # Joined QCoDeS records can use object cells to retain mixed int64/uint64.
    return values.dtype.kind == "O" and all(
        isinstance(value, (int, np.integer)) and not isinstance(value, (bool, np.bool_))
        for value in _checked_samples(values, cancelled_callback)
    )


def _numeric_object_samples(values, cancelled_callback=None):
    # Mixed QCoDeS array records can retain Boolean cells alongside integers
    # and floats. Their numeric values are 0/1; keep the exact mixed path so
    # other samples and coordinates are not rounded before subtraction.
    return values.dtype.kind == "O" and all(
        isinstance(value, (int, float, Decimal, Fraction, np.integer, np.floating, np.bool_))
        for value in _checked_samples(values, cancelled_callback)
    )


# At most ten integer digits below the count limit. Leave room for
# subtraction and carry without rounding decimal means to binary64.
_COUNT_LIMIT = 2**32
_COUNT_PLACES = 50
_COUNT_PRECISION = _COUNT_PLACES + 14


def _small_count_grid(values, cancelled_callback):
    """Normalise whole cells alongside decimal count means for exact subtraction.

    Only dense maps qualify. Keep gaps, fractional binary samples, extended
    precision and large counters on the general rational path. A decimal
    difference must be formed *before* conversion, even below 2**32.
    """
    if values.ndim != 2 or values.dtype.kind != "O":
        return None
    counts = np.empty_like(values, order="C")
    for index, value in enumerate(_checked_samples(values, cancelled_callback)):
        if isinstance(value, Decimal):
            if not value.is_finite() or int(value.as_tuple().exponent) < -_COUNT_PLACES:
                return None
        elif type(value) is int or (type(value) is float and value.is_integer()):
            value = int(value)
        else:
            return None
        if not -_COUNT_LIMIT < value < _COUNT_LIMIT:
            return None
        counts.flat[index] = value
    return counts


def _count_differences(samples, step, cancelled_callback):
    """Bound decimal work and round only the finished differences."""
    left, right = samples[..., :-step], samples[..., step:]
    result = np.empty(left.shape, dtype=float)
    for start in range(0, result.size, 1024):
        _check_cancelled(cancelled_callback)
        block = slice(start, start + 1024)
        result.flat[block] = right.flat[block] - left.flat[block]
    return result


def _uniform_coordinate_spacing(coordinates, spacing, cancelled_callback):
    """Check exact intervals before dropping the central sample's coefficient."""
    if not np.all(spacing == spacing[0]):
        return False
    if spacing.size < 2:
        return True
    integer_coordinates = _integer_samples(coordinates, cancelled_callback)
    exact_reference = sample_fraction(coordinates[1]) - sample_fraction(coordinates[0])
    exact_remainder = (exact_reference - sample_fraction(spacing[0])
                       if np.isfinite(spacing[0]) else None)
    for start in range(0, spacing.size, 65536):
        _check_cancelled(cancelled_callback)
        left = coordinates[start:start + 65536]
        right = coordinates[start + 1:start + 65537]
        left = left[:right.size]
        floating = coordinates.dtype.kind == "f"
        if coordinates.dtype.kind == "O" and not integer_coordinates:
            # Ordinary mixed integer/float records also admit the vectorized
            # correction when every coordinate is exactly representable.
            # Stay strictly below 2**53: NumPy integer object comparisons
            # could otherwise coerce an adjacent large integer to float.
            chunk = coordinates[start:start + right.size + 1]
            try:
                with np.errstate(over="ignore", invalid="ignore"):
                    numeric = chunk.astype(float)
                floating = (np.all(np.abs(numeric) < 2**53)
                            and np.all(chunk == numeric.astype(object)))
            except (OverflowError, TypeError, ValueError):
                floating = False
            if floating:
                left, right = numeric[:-1], numeric[1:]
        if floating:
            # Error-free subtraction recovers the discarded low part of
            # right-left. Equal rounded differences alone can hide unequal
            # intervals, such as [-1, 2**-54, 1]. The uniform stencil would
            # then incorrectly bridge a missing central measurement.
            rounded = spacing[start:start + right.size]
            with np.errstate(over="ignore", invalid="ignore"):
                recovered_left = right - rounded
                remainder = ((right - (rounded + recovered_left))
                             + (recovered_left - left))
            if np.all(np.isfinite(remainder)):
                if (sample_fraction(remainder[0]) != exact_remainder
                        or not np.all(remainder == remainder[0])):
                    return False
                continue
        # Integer/object intervals retain their exact values. This fallback
        # also covers a floating subtraction whose correction overflows.
        if integer_coordinates:
            differences = right.astype(object) - left.astype(object)
            if not np.all(differences == exact_reference.numerator):
                return False
        else:
            for index, (before, after) in enumerate(zip(left, right, strict=True)):
                if index % 1024 == 0:
                    _check_cancelled(cancelled_callback)
                if sample_fraction(after) - sample_fraction(before) != exact_reference:
                    return False
    _check_cancelled(cancelled_callback)
    return True


def _gradient_with_integer_samples(
        data, coordinates, spacing, axis, integer_data, *, cancelled_callback=None, counts=False):
    """Use gradient's first-order edges and three-point interior stencil."""
    samples = np.moveaxis(np.asarray(data), axis, -1)
    mixed_objects = not counts and samples.dtype.kind == "O" and not _integer_samples(samples, cancelled_callback)
    dtype = np.float64 if integer_data else np.result_type(samples.dtype, np.float64)
    result = np.empty(samples.shape, dtype=dtype)
    if counts:
        differences = _count_differences(samples, 1, cancelled_callback)
    elif integer_data:
        differences = _integer_differences(samples, axis=-1,
                                           cancelled_callback=cancelled_callback)
    else:
        samples = samples.astype(dtype, copy=False)
        with np.errstate(over="ignore", invalid="ignore"):
            differences = np.diff(samples, axis=-1)
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        slopes = differences / spacing
    if integer_data:
        # Mixed QCoDeS integer/float records use object cells. Their finite
        # floating differences can overflow too; divide the exact recorded
        # difference before rounding, including the first-order edge slopes.
        repair = ((~np.isfinite(slopes) | ~np.isfinite(differences) | ~np.isfinite(spacing) | mixed_objects)
                  & numeric_isfinite(samples[..., 1:])
                  & numeric_isfinite(samples[..., :-1]))
        for index, position in enumerate(zip(*np.nonzero(repair), strict=True)):
            if index % 1024 == 0:
                _check_cancelled(cancelled_callback)
            left = position[-1]
            row = position[:-1]
            distance = _sample_fraction(coordinates[left + 1]) - _sample_fraction(coordinates[left])
            difference = (_sample_fraction(samples[row][left + 1])
                          - _sample_fraction(samples[row][left]))
            slopes[position] = _fraction_as_float(difference / distance)
    else:
        # A finite sample jump can exceed float's range before division by a
        # large, finite spacing restores a representable secant slope.
        repair = (~np.isfinite(differences) & np.isfinite(samples[..., 1:])
                  & np.isfinite(samples[..., :-1]))
        if np.any(repair):
            distances = np.broadcast_to(spacing, differences.shape)
            slopes[repair] = (
                samples[..., 1:][repair] / 2. - samples[..., :-1][repair] / 2.
            ) / (distances[repair] / 2.)

        # The coordinates themselves can be finite while their separation
        # exceeds float64. Divide the original exact differences; scaling
        # an already-overflowed spacing would turn valid slopes into zero.
        repair = (~np.isfinite(spacing) & np.isfinite(samples[..., 1:])
                  & np.isfinite(samples[..., :-1]))
        for index, position in enumerate(zip(*np.nonzero(repair), strict=True)):
            if index % 1024 == 0:
                _check_cancelled(cancelled_callback)
            left = position[-1]
            row = position[:-1]
            distance = _sample_fraction(coordinates[left + 1]) - _sample_fraction(coordinates[left])
            difference = (_sample_fraction(samples[row][left + 1])
                          - _sample_fraction(samples[row][left]))
            slopes[position] = _fraction_as_float(difference / distance)

    if _uniform_coordinate_spacing(coordinates, spacing, cancelled_callback):
        dx = spacing[0]
        if integer_data:
            # Subtract the two outer samples directly to avoid cancellation
            # and overflow when the centre is much larger than either one.
            outer_difference = (_count_differences(samples, 2, cancelled_callback) if counts else
                                _integer_differences(samples, axis=-1, step=2, cancelled_callback=cancelled_callback))
            with np.errstate(over="ignore", invalid="ignore"):
                if abs(dx) > np.finfo(float).max / 2:
                    central = (outer_difference / 2.) / dx
                else:
                    central = outer_difference / (2. * dx)
            repair = ((~np.isfinite(central) | ~np.isfinite(outer_difference) | mixed_objects)
                      & numeric_isfinite(samples[..., 2:])
                      & numeric_isfinite(samples[..., :-2]))
            for index, position in enumerate(zip(*np.nonzero(repair), strict=True)):
                if index % 1024 == 0:
                    _check_cancelled(cancelled_callback)
                left = position[-1]
                row = position[:-1]
                distance = (_sample_fraction(coordinates[left + 2])
                            - _sample_fraction(coordinates[left]))
                difference = (_sample_fraction(samples[row][left + 2])
                              - _sample_fraction(samples[row][left]))
                central[position] = _fraction_as_float(difference / distance)
        else:
            with np.errstate(over="ignore", invalid="ignore"):
                outer_difference = samples[..., 2:] - samples[..., :-2]
                denominator = 2. * dx
                central = outer_difference / denominator
            # Both the two-step difference and twice the spacing can exceed
            # float's range even when their quotient is small. Halve the
            # operands first only for those stencils; ordinary small values
            # retain the direct subtraction's precision and missingness.
            repair = (np.isfinite(samples[..., 2:])
                      & np.isfinite(samples[..., :-2])
                      & (~np.isfinite(outer_difference) | ~np.isfinite(denominator)))
            if np.any(repair):
                central[repair] = (
                    samples[..., 2:][repair] / 2. - samples[..., :-2][repair] / 2.
                ) / dx
        # Although the centre has zero coefficient on a uniform grid,
        # a slope across a gap is not a measurement at its missing centre.
        if not integer_data or mixed_objects:
            central[~numeric_isfinite(samples[..., 1:-1])] = np.nan
        result[..., 1:-1] = central
    else:
        dx1, dx2 = spacing[:-1], spacing[1:]
        # Blend the adjacent secant slopes. Normalized spacings avoid
        # under/overflow in the products used by the equivalent three-point
        # coefficients, and subtraction still precedes weighting so stored
        # offsets cannot erase representable differences.
        scale = np.maximum(np.abs(dx1), np.abs(dx2))
        with np.errstate(over="ignore", invalid="ignore"):
            before, after = dx1 / scale, dx2 / scale
            total = before + after
            left_term = (after / total) * slopes[..., :-1]
            right_term = (before / total) * slopes[..., 1:]
            central = left_term + right_term
        if samples.dtype.kind != "c":
            # Individual secants can overflow while their weighted stencil
            # remains finite. Recover only fully finite source stencils;
            # acquired NaN/Inf samples must retain their usual propagation.
            # Finite opposing terms can also cancel after their individual
            # differences or weights have rounded. Recover small residuals
            # from the recorded stencil, not its already rounded secants.
            # A count difference has already been rounded from Decimal.
            # Keep the exact stencil for opposing terms in these grids.
            opposing = np.signbit(left_term) != np.signbit(right_term)
            cancellation = opposing & (counts | (np.abs(central) <= np.sqrt(np.finfo(float).eps)
                                                  * np.maximum(np.abs(left_term), np.abs(right_term))))
            # A normalized spacing can underflow before multiplication by a
            # large secant restores a representable derivative. Replay those
            # stencils even when the rounded weighted terms have the same sign.
            underflow = ((np.abs(before) < np.finfo(float).tiny)
                         | (np.abs(after) < np.finfo(float).tiny))
            repair = ((~np.isfinite(central) | cancellation | underflow | mixed_objects)
                      & numeric_isfinite(samples[..., :-2])
                      & numeric_isfinite(samples[..., 1:-1])
                      & numeric_isfinite(samples[..., 2:]))
            for index, position in enumerate(zip(*np.nonzero(repair), strict=True)):
                if index % 1024 == 0:
                    _check_cancelled(cancelled_callback)
                centre = position[-1] + 1
                row = position[:-1]

                # Subtract the original coordinates exactly. Rounded spacing
                # loses the small residual when opposing large slopes cancel.
                left, middle, right = map(_sample_fraction, coordinates[centre - 1:centre + 2])
                before_step, after_step = middle - left, right - middle
                before_value, middle_value, after_value = map(
                    _sample_fraction, samples[row][centre - 1:centre + 2],
                )
                derivative = (
                    after_step * (middle_value - before_value) / before_step
                    + before_step * (after_value - middle_value) / after_step
                ) / (before_step + after_step)
                try:
                    central[position] = float(derivative)
                except OverflowError:
                    central[position] = np.inf if derivative > 0 else -np.inf
        result[..., 1:-1] = central

    result[..., 0] = slopes[..., 0]
    result[..., -1] = slopes[..., -1]
    return np.moveaxis(result, -1, axis)


def _check_cancelled(cancelled_callback):
    if cancelled_callback is not None and cancelled_callback():
        raise InterruptedError("Plot operation cancelled.")


def _fraction_as_float(value):
    """Round an exact derived value, retaining signed overflow as infinity."""
    try:
        return float(value)
    except OverflowError:
        return np.inf if value > 0 else -np.inf


def _sample_fraction(value):
    """Use the exact recorded scalar, including NumPy integer/float cells."""
    return sample_fraction(value)


def _fraction_as_extended_float(value, dtype):
    """Round an exact residual to a binary dtype, including halfway ties."""
    numerator, denominator = abs(value.numerator), value.denominator
    if not numerator:
        return dtype.type(0)
    exponent = numerator.bit_length() - denominator.bit_length()
    below_power = (numerator < denominator << exponent if exponent >= 0
                   else numerator << -exponent < denominator)
    exponent -= int(below_power)
    info = np.finfo(dtype)
    # Subnormal values all share the smallest exponent's mantissa unit.
    unit = max(exponent - info.nmant, info.minexp - info.nmant)
    if unit < 0:
        numerator <<= -unit
    else:
        denominator <<= unit
    significand, remainder = divmod(numerator, denominator)
    if 2 * remainder > denominator or (2 * remainder == denominator and significand % 2):
        significand += 1
    rounded = np.ldexp(dtype.type(significand), unit)
    return -rounded if value < 0 else rounded


def _center_finite_rows(rows, finite, cancelled_callback):
    """Enclose each residual using the exact mean of its finite samples."""
    def check():
        _check_cancelled(cancelled_callback)

    if finite.all():
        residuals = exact_short_row_residuals(rows)
        if residuals is not None:
            return residuals

    means = [exact_finite_mean(row[mask], check_cancelled=check)
             for row, mask in zip(rows, finite, strict=True)]
    extended = rows.dtype.itemsize > 8
    if extended:
        result = np.full_like(rows, np.nan)
        repair = finite
    else:
        high = np.array([float(mean) for mean in means])[:, None]
        difference = rows - high
        remainders = [mean - Fraction(value) for mean, value in zip(means, high[:, 0], strict=True)]
        if not any(remainders):
            return difference
        low = np.array([float(remainder) for remainder in remainders])[:, None]
        # TwoSum recovers the exact subtraction as difference + error.
        # Enclose the remainder of the mean, then round outwards once
        # more after subtracting it from the error. If the two endpoints
        # round to the same residual, monotonicity proves that rounding.
        virtual = difference - rows
        error = (rows - (difference - virtual)) - (high + virtual)
        lower = np.nextafter(error - np.nextafter(low, np.inf), -np.inf)
        upper = np.nextafter(error - np.nextafter(low, -np.inf), np.inf)
        result = difference + lower
        repair = result != difference + upper
        exact_low = np.array([value == remainder
                              for value, remainder in zip(low[:, 0], remainders, strict=True)])[:, None]
        # A sample equal to high needs just the one rounded remainder.
        # If both terms of a difference are exact, one subtraction suffices.
        direct = (difference == 0) | ((error == 0) & exact_low)
        np.subtract(difference, low, where=direct, out=result)
        # Overflow precludes an error-free subtraction on that row.
        overflow = np.any(np.isinf(difference), axis=1, keepdims=True)
        repair = finite & ((repair & ~direct) | overflow)
    for index, (i, j) in enumerate(zip(*np.nonzero(repair), strict=True)):
        if index % 1024 == 0:
            check()
        residual = sample_fraction(rows[i, j]) - means[i]
        result[i, j] = (_fraction_as_extended_float(residual, rows.dtype)
                        if extended else _fraction_as_float(residual))
    return result


def _center_float_samples(values, axis=-1, *, ignore_nan=False, cancelled_callback=None):
    """Remove the mean independently along each trace, retaining missing cells."""
    values = np.asarray(values)
    dtype = np.result_type(values.dtype, np.float64)
    samples = np.moveaxis(values.astype(dtype, copy=False), axis, -1)
    if samples.shape[-1] == 0:
        return values.astype(dtype, copy=True)
    rows = samples.reshape(-1, samples.shape[-1])
    centered = np.full(rows.shape, np.nan, dtype=dtype)
    chunk_size = max(1, 65536 // samples.shape[-1])
    for start in range(0, len(rows), chunk_size):
        _check_cancelled(cancelled_callback)
        chunk = rows[start:start + chunk_size]
        result = centered[start:start + len(chunk)]
        finite = np.isfinite(chunk)
        with np.errstate(over="ignore", invalid="ignore", under="ignore"):
            infinite = np.any(np.isinf(chunk), axis=1)
            if np.any(infinite):
                special = chunk[infinite]
                mean_func = np.nanmean if ignore_nan else np.mean
                result[infinite] = special - mean_func(special, axis=1, keepdims=True)
            valid = (np.any(finite, axis=1) if ignore_nan else np.all(finite, axis=1)) & ~infinite
            minimum = np.min(chunk, where=finite, initial=np.inf, axis=1)
            maximum = np.max(chunk, where=finite, initial=-np.inf, axis=1)
            constant = valid & (minimum == maximum)
            result[constant] = chunk[constant] - minimum[constant, None]
            variable = valid & ~constant
            if chunk.shape[1] == 2:
                # Each residual is half a difference. Halving is exact in
                # the normal range. Subnormal differences are integer steps
                # of the smallest subnormal, so only that final half rounds.
                left, right = chunk[variable].T
                residual = (left - right) / 2
                overflow = np.isinf(residual)
                residual[overflow] = left[overflow] / 2 - right[overflow] / 2
                result[variable, 0] = residual
                result[variable, 1] = -residual
                continue
            if np.any(variable):
                result[variable] = _center_finite_rows(
                    chunk[variable], finite[variable], cancelled_callback,
                )
    _check_cancelled(cancelled_callback)
    return np.moveaxis(centered.reshape(samples.shape), -1, axis)


def subtract_mean(
        axis : str,
        data_dict : dict,
        cancelled_callback=None,
        ):
    """
    Subtracts the mean from the dataGrid based on the axis.
    
    Parameters
    ----------
    axis : str
        Which axis to caculate the mean on.
        run through rows (axis="y")
        run through cols (axis="x")
    data_dict : dict{str, np.ndarry}
        This function only uses data_dict["z"] : 
        the 2d numpy array dataGrid of the plot to opperate on
        
    Returns
    -------
    dataGrid : dict{str: np.ndarray}
        returns the updated dictionary in the the form:
            {"z": dataGrid}
    
    """
    dataGrid = data_dict["z"]
    num_axis = 1 if axis == "x" else 0

    _check_cancelled(cancelled_callback)
    counts = _small_count_grid(dataGrid, cancelled_callback)
    if counts is not None and counts.size:
        rows = np.moveaxis(counts, num_axis, -1)
        result = np.empty(rows.shape, dtype=float)
        with localcontext() as context:
            context.prec = _COUNT_PRECISION + len(str(rows.shape[-1]))
            for row, output in zip(rows, result, strict=True):
                total = sum(_checked_samples(row, cancelled_callback))
                for index, value in enumerate(_checked_samples(row, cancelled_callback)):
                    output[index] = (value * len(row) - total) / len(row)
        dataGrid = np.moveaxis(result, -1, num_axis)
    elif dataGrid.dtype.kind in "iuO":
        # Center exact samples before conversion; NaN holes remain missing.
        # Work one row/column at a time so this path stays cancellable.
        samples = np.moveaxis(dataGrid, num_axis, -1)
        centered = np.full(samples.shape, np.nan, dtype=float)
        for position in np.ndindex(samples.shape[:-1]):
            _check_cancelled(cancelled_callback)
            row = samples[position]
            valid = ~numeric_isnan(row)
            values = row[valid]
            if not values.size:
                continue
            if np.all(numeric_isfinite(values)):
                exact = []
                for index, value in enumerate(values):
                    if index % 1024 == 0:
                        _check_cancelled(cancelled_callback)
                    exact.append(sample_fraction(value))
                total = Fraction()
                for start in range(0, len(exact), 1024):
                    _check_cancelled(cancelled_callback)
                    total += sum(exact[start:start + 1024])
                mean = total / len(exact)
                residuals = np.empty(len(exact))
                for index, value in enumerate(exact):
                    if index % 1024 == 0:
                        _check_cancelled(cancelled_callback)
                    residuals[index] = _fraction_as_float(value - mean)
                centered[position][valid] = residuals
            else:
                numeric = values.astype(float)
                centered[position][valid] = numeric - np.mean(numeric)
        dataGrid = np.moveaxis(centered, -1, num_axis)
    elif dataGrid.dtype.kind == "f":
        dataGrid = _center_float_samples(
            dataGrid, num_axis, ignore_nan=True,
            cancelled_callback=cancelled_callback,
        )
    else:
        # Narrow floats must be widened before accumulation and subtraction.
        dataGrid = dataGrid.astype(np.result_type(dataGrid.dtype, np.float64), copy=False)
        mean = np.nanmean(dataGrid, axis=num_axis, keepdims=True)
        _check_cancelled(cancelled_callback)
        dataGrid = dataGrid - mean
    _check_cancelled(cancelled_callback)
    
    return {"z" : dataGrid}
    

def pass_filter(
        which : str,
        limit : float | Decimal,
        data_dict : dict,
        cancelled_callback=None,
        ):
    """
    Filters dependant parameter data to set values outside the limit to the 
    limit
    
    Parameters
    ----------
    which : str
        Whether to do a low or high pass filter.
        low - sets maximum allowed value
        high - sets minimum allowed value
    limit : float
        The boundary value.
    data_dict : dict{str, np.ndarry}
        The data array to operate on.
        This uses the dependant parameter data. (data_dict["y"] or data_dict["z"])
        Integer samples that remain inside the bound retain their exact value.
        Partial fractional clipping may return mixed integer/decimal object cells.
        
    Returns
    -------
    data : dict{str: np.ndarray}
        returns the updated dictionary in the the form:
            {"z": new_data} for 2d
            or 
            {"y": new_data} for 1d
    
    """
    # Get y for 1d or z for 2d
    axis = "z" if data_dict["z"] is not None else "y"
    data = np.asarray(data_dict[axis])
    
    # The controls retain the user's decimal text; direct float callers keep
    # their float value. Compare integers with a decimal bound exactly.
    exact_limit = limit if isinstance(limit, Decimal) else Decimal(str(limit))
    floating_limit: float | np.floating = float(limit)
    if data.dtype.kind == "f" and data.dtype.itemsize > np.dtype(float).itemsize:
        # Configured decimal text must reach extended samples without first
        # rounding through binary64. That narrowing can erase the variation
        # needed by later centering or differentiation. Direct float callers
        # retain the exact binary value they supplied.
        floating_limit = data.dtype.type(str(limit) if isinstance(limit, Decimal) else limit)

    # Set the bounds for arrays that already contain floating-point samples.
    limit_arr: tuple[float | np.floating | None, float | np.floating | None]
    if which == "low":
        limit_arr = (None, floating_limit)
    elif which == "high":
        limit_arr = (floating_limit, None)
    else:
        raise KeyError(f'Invalid value for which: {which}. Must be: "high" or "low"')
    
    _check_cancelled(cancelled_callback)
    if data.dtype.kind in "iuO" and not exact_limit.is_nan():
        # NumPy promotes an integer array to float before clipping against a
        # float bound, even when no element changes. Compare Python integers
        # with the bound first, so adjacent int64/uint64 values stay distinct.
        exact_data = data.astype(object)
        # Decimal comparisons with NaN raise InvalidOperation. Missing cells
        # are never clipped, including holes in an integer heatmap.
        with np.errstate(over="ignore"):
            valid = ~numeric_isnan(exact_data)
        clipped = np.zeros(data.shape, dtype=bool)
        extended_objects = False
        try:
            clipped[valid] = (exact_data[valid] > exact_limit if which == "low"
                              else exact_data[valid] < exact_limit)
        except TypeError:
            # Mixed QCoDeS array records can retain longdouble object cells.
            # NumPy cannot compare these with Decimal; compare their exact
            # binary ratios while retaining the source cells for a no-op.
            for index, value in enumerate(exact_data.flat):
                if index % 1024 == 0:
                    _check_cancelled(cancelled_callback)
                if isinstance(value, np.floating):
                    extended_objects = True
                    value = sample_fraction(value) if np.isfinite(value) else float(value)
                if valid.flat[index]:
                    clipped.flat[index] = (value > exact_limit if which == "low"
                                           else value < exact_limit)
            if not extended_objects:
                raise
        if not np.any(clipped):
            new_data = data.copy()
        elif (data.dtype.kind in "iu" and exact_limit.is_finite()
              and exact_limit == exact_limit.to_integral_value()
              and int(np.iinfo(data.dtype).min) <= exact_limit
              <= int(np.iinfo(data.dtype).max)):
            new_data = data.copy()
            new_data[clipped] = int(exact_limit)
        elif np.all(clipped):
            new_data = np.full(data.shape, exact_limit, dtype=object)
        else:
            # A fractional bound and unchanged large integers need different
            # scalar types. Object cells retain both exactly for later ops and
            # the original-data CSV exporter.
            new_data = exact_data
            new_data[clipped] = exact_limit
            # Retained longdouble and clipped Decimal cells must also support
            # downstream ordering (rendering/statistics). Convert only this
            # mixed processed result, retaining every original binary digit.
            if extended_objects:
                from decimal import localcontext

                for index, value in enumerate(new_data.flat):
                    if index % 1024 == 0:
                        _check_cancelled(cancelled_callback)
                    if not isinstance(value, np.floating):
                        continue
                    if not np.isfinite(value) or value == 0:
                        new_data.flat[index] = Decimal(str(value))
                        continue
                    numerator, denominator = sample_fraction(value).as_integer_ratio()
                    decimal_numerator = Decimal(numerator)
                    with localcontext() as context:
                        # The denominator is 2**k. Multiplying its numerator
                        # by 5**k needs fewer than k additional decimal digits.
                        context.prec = (len(decimal_numerator.as_tuple().digits)
                                        + denominator.bit_length())
                        new_data.flat[index] = decimal_numerator / Decimal(denominator)
    else:
        # NumPy otherwise narrows the bound to float16/float32, which can turn
        # finite clipping limits into infinity or zero before the operation.
        if data.dtype.kind == "f" and data.dtype.itemsize < 8:
            data = data.astype(np.float64)
        new_data = np.clip(data, *limit_arr)
    _check_cancelled(cancelled_callback)
    
    return {axis : new_data}


def differentiate(
        dx : str,
        data_dict : dict,
        cancelled_callback=None,
        ):
    """
    Differentiates the dependant parameter data with respect to the input dx    

    Parameters
    ----------
    dx : str
        The axis to perform the differentiation against.
    data_dict : dict{str : np.ndarry}
        The data array to operate on.
        This uses the dependant parameter data. (data_dict["y"] or data_dict["z"])
        and an independant to find spacing. Coordinates must be finite and
        strictly increasing or decreasing in their supplied order.

    Returns
    -------
    data : dict{str: np.ndarray}
        returns the updated dictionary in the the form:
            {"z": new_data} for 2d
            or 
            {"y": new_data} for 1d

    """
    _check_cancelled(cancelled_callback)
    if dx not in ["x", "y"]:
        raise KeyError(f'Invalid value for dx: {dx}, must be "x" or "y".')
    
    # Get y for 1d or z for 2d
    if data_dict["z"] is not None:
        key = "z"
        axis_num = 1 if dx == "x" else 0
        
    else:
        key = "y"
        axis_num = 0
       
    data = np.asarray(data_dict[key])
    coordinates = np.asarray(data_dict[dx])
    if coordinates.ndim != 1 or coordinates.size < 2:
        raise ValueError("Differentiation requires at least two axis coordinates.")
    integer_coordinates = (_integer_samples(coordinates, cancelled_callback)
                           or _numeric_object_samples(coordinates, cancelled_callback))
    if integer_coordinates:
        spacing = _integer_differences(coordinates, cancelled_callback=cancelled_callback)
    else:
        # Widen narrow floats without rounding extended recorded coordinates
        # before subtraction. Their spacing sets the derivative's physical scale.
        dtype = (np.result_type(coordinates.dtype, np.float64)
                 if coordinates.dtype.kind == "f" else np.float64)
        coordinates = coordinates.astype(dtype)
        with np.errstate(over="ignore", invalid="ignore"):
            spacing = np.diff(coordinates)
    if not np.all(numeric_isfinite(coordinates)):
        raise ValueError("Differentiation axis coordinates must be finite.")
    if np.any(spacing == 0):
        raise ValueError("Differentiation axis coordinates must not repeat.")
    # Reversals can make gradient's three-point stencils singular. Keep the
    # acquisition order: sorting or merging samples would erase hysteresis.
    if not (np.all(spacing > 0) or np.all(spacing < 0)):
        raise ValueError(
            "Differentiation axis coordinates must be strictly increasing or "
            "decreasing; reversing sweeps are not supported."
        )

    _check_cancelled(cancelled_callback)
    counts = _small_count_grid(data, cancelled_callback)
    if counts is not None:
        with localcontext() as context:
            context.prec = _COUNT_PRECISION
            new_data = _gradient_with_integer_samples(
                counts, coordinates, spacing, axis_num, True, counts=True,
                cancelled_callback=cancelled_callback,
            )
    else:
        integer_data = (_integer_samples(data, cancelled_callback)
                        or _numeric_object_samples(data, cancelled_callback))
        new_data = _gradient_with_integer_samples(
            data, coordinates, spacing, axis_num, integer_data,
            cancelled_callback=cancelled_callback,
        )
    _check_cancelled(cancelled_callback)
    
    return {key : new_data}


DEFAULT_FILL_DEPTH = 10


def fill_heatmap(
        which : str,
        data_dict : dict,
        max_depth : int = DEFAULT_FILL_DEPTH,
        cancelled_callback=None,
        ):
    _check_cancelled(cancelled_callback)
    data = data_dict["z"].copy()
    if which == "below":
        lines = (data[:, column] for column in range(data.shape[1]))
    elif which == "right":
        lines = (data[row, :] for row in range(data.shape[0]))
    else:
        raise KeyError(f'Invalid value for which: {which}, must be "below" or "right".')

    if max_depth <= 0:
        return {"z": data}

    for line in lines:
        _check_cancelled(cancelled_callback)
        position = 0
        while position < len(line):
            if position % 1024 == 0:
                _check_cancelled(cancelled_callback)
            if not numeric_isnan(line[position]):
                position += 1
                continue

            gap_start = position
            while position < len(line) and numeric_isnan(line[position]):
                if position % 1024 == 0:
                    _check_cancelled(cancelled_callback)
                position += 1

            gap_length = position - gap_start
            bounded = gap_start > 0 and position < len(line)
            if bounded and gap_length <= max_depth:
                line[gap_start:position] = line[gap_start - 1]

    _check_cancelled(cancelled_callback)
    return {"z" : data}
        

def integrate(
        dx : str,
        data_dict : dict
        ):
    # TO DO
    pass
