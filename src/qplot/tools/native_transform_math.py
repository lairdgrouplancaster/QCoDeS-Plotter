"""Precision-preserving arithmetic for native line transforms.

Rendering, display-range checks and PyQtGraph hooks stay in
``windows._native_transforms``; these helpers operate on recorded samples.
"""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import lcm, pi, sqrt, ulp

import numpy as np

from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.tools.plot_tools import (
    _center_float_samples,
    _check_cancelled,
    _fraction_as_extended_float,
    _fraction_as_float,
    _integer_differences,
    _integer_samples,
    subtract_mean,
)
from qplot.tools.sample_statistics import (
    exact_finite_mean,
    finite_mean,
    packed_float_mean,
    sample_fraction,
)


def _checked_items(values, cancelled_callback):
    """Bound cancellation latency inside precision-preserving Python loops."""
    for index, value in enumerate(values):
        if index % 1024 == 0:
            _check_cancelled(cancelled_callback)
        yield value
    _check_cancelled(cancelled_callback)


def _safe_difference(values: np.ndarray, *, cancelled_callback=None) -> np.ndarray:
    """Subtract samples before narrowing arithmetic can overflow or wrap."""
    if values.dtype.kind == "b":
        # NumPy's Boolean diff reports changes, losing their direction.
        return np.diff(values.astype(np.int8)).astype(np.float64)
    if values.dtype.kind in "iu":
        # Narrow integers fit in int64 even after subtraction. For 64-bit
        # integers, Python integers cover the full signed/unsigned difference
        # range. Converting samples to float first would erase adjacent steps
        # above 2**53; casting uint64 to int64 would wrap at the signed boundary.
        dtype = np.int64 if values.dtype.itemsize < 8 else object
        return np.diff(values.astype(dtype)).astype(np.float64)
    if values.dtype.kind == "O":
        # Limit operations retain integers alongside fractional clipped cells.
        # Subtract adjacent integer cells before their float view is made.
        return _integer_differences(values, cancelled_callback=cancelled_callback)
    if values.dtype.kind == "f" and values.dtype.itemsize < 8:
        # np.diff retains float16/float32, so even finite operands can
        # overflow before the derivative divides or FFT validates the span.
        return np.diff(values.astype(np.float64))
    return np.diff(values)


def _center_integer_samples(values: np.ndarray, *, cancelled_callback=None) -> np.ndarray:
    """Center integer samples before float conversion can erase their steps."""
    if not len(values):
        return np.array([], dtype=np.float64)
    # Python integers avoid both uint64 wraparound and int64 overflow. Using
    # the exact numerator also retains fractional means above float's integer
    # precision (for example, four adjacent samples near 2**63).
    total = sum(map(int, _checked_items(values, cancelled_callback)))
    count = len(values)
    return np.fromiter(
        ((count * int(value) - total) / count
         for value in _checked_items(values, cancelled_callback)),
        dtype=np.float64, count=count,
    )


def centred_trace(values: np.ndarray, *, cancelled_callback=None) -> np.ndarray:
    """Centre one displayed or exported trace, preserving unmeasured positions."""
    if values.dtype.kind in "iu":
        return _center_integer_samples(values, cancelled_callback=cancelled_callback)
    if values.dtype.kind == "O":
        return subtract_mean("x", {"z": values[None, :]}, cancelled_callback)["z"][0]
    return _center_float_samples(values, ignore_nan=True, cancelled_callback=cancelled_callback)


def _center_object_samples(values: np.ndarray, *, cancelled_callback=None) -> np.ndarray:
    """Keep integer steps when a limit leaves mixed integer/float cells."""
    numeric = values.astype(np.float64)
    if not np.all(np.isfinite(numeric)):
        return numeric - np.mean(numeric)
    exact = [sample_fraction(value) for value in _checked_items(values, cancelled_callback)]
    mean = sum(_checked_items(exact, cancelled_callback)) / len(exact)
    return np.fromiter(
        (_fraction_as_float(value - mean) for value in _checked_items(exact, cancelled_callback)),
        dtype=np.float64, count=len(exact),
    )


def _exact_difference_view(values, cancelled_callback):
    """Return doubles only if they also retain every adjacent difference."""
    # A fractional clip mixes Decimal and integer cells. A conversion that
    # retains each cell is necessary but insufficient: a rounded difference
    # can still change the quotient. Prove that each block's values share a
    # binary unit with one bit spare for subtraction, including its boundary.
    samples = np.empty(values.size, dtype=float)
    for start in range(0, values.size, 65536):
        _check_cancelled(cancelled_callback)
        block = slice(max(0, start - 1), start + 65536)
        original = values[block]
        try:
            with np.errstate(over="ignore", under="ignore", invalid="ignore"):
                converted = original.astype(float, copy=False)
                if not np.all(np.isfinite(converted)):
                    return None
                exponent = int(np.frexp(np.max(np.abs(converted)))[1])
                # Wider counters require the exact path. Mixed NumPy
                # integer and floating scalars can compare equal after
                # implicit promotion even if their integers differ.
                shift = np.finfo(float).nmant - exponent
                if shift < 0:
                    return None
                if values.dtype.kind not in "iu":
                    if not np.array_equal(original, converted):
                        return None
                    scaled = np.ldexp(converted, shift)
                    if not np.all(scaled == np.trunc(scaled)):
                        return None
                samples[block] = converted
        except OverflowError:
            return None
    return samples


def _decimal_secants(dense_x, values, cancelled_callback):
    """Use exact integer ticks for fractional limits on integer readings."""
    # A level such as 20.1 is not a binary float. Express clipped levels
    # and unchanged samples in a common unit, dividing only at the end.
    # More general mixtures retain the exact scalar fallback.
    ratios: dict[Decimal, tuple[int, int]] = {}
    scale = 1
    for value in _checked_items(values, cancelled_callback):
        if type(value) is int:
            continue
        if not isinstance(value, Decimal) or not value.is_finite():
            return None
        if value not in ratios:
            numerator, denominator = value.as_integer_ratio()
            scale = lcm(scale, denominator)
            if scale > 2**53:
                return None
            ratios[value] = numerator, denominator
    if not ratios:
        return None
    distances = np.diff(dense_x)
    if (np.any(distances != np.trunc(distances))
            or np.any(np.abs(distances) > 2**53 // scale)):
        return None
    levels = {v: n * (scale // d) for v, (n, d) in ratios.items()}
    try:
        ticks = np.fromiter(
            (v * scale if type(v) is int else levels[v]
             for v in _checked_items(values, cancelled_callback)),
            dtype=float, count=values.size,
        )
    except OverflowError:
        # Multiplication by the common denominator can overflow even for
        # levels representable as finite doubles in the original units.
        return None
    # One spare bit ensures exact adjacent differences, including a sign change.
    if np.any(np.abs(ticks) > 2**52):
        return None
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.diff(ticks) / (distances * scale)


def _safe_secant(x: np.ndarray, y: np.ndarray, *, cancelled_callback=None) -> np.ndarray:
    """Recover finite quotients when either finite difference overflows."""
    if "O" in (x.dtype.kind, y.dtype.kind):
        dense_x = _exact_difference_view(x, cancelled_callback)
        if dense_x is not None:
            dense_y = _exact_difference_view(y, cancelled_callback)
            if dense_y is not None:
                x, y = dense_x, dense_y
            elif y.dtype.kind == "O":
                secants = _decimal_secants(dense_x, y, cancelled_callback)
                if secants is not None:
                    return secants
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        numerator = _safe_difference(y, cancelled_callback=cancelled_callback)
        denominator = _safe_difference(x, cancelled_callback=cancelled_callback)
        result = numerator / denominator
    mixed_objects = ((x.dtype.kind == "O" and not _integer_samples(x, cancelled_callback))
                     or (y.dtype.kind == "O" and not _integer_samples(y, cancelled_callback)))
    # A finite difference divided by an infinite *setpoint* gives a
    # convincing zero. Only overflowing differences of valid samples can
    # be repaired; a missing endpoint must break both neighbouring pairs.
    valid = numeric_isfinite(x) & numeric_isfinite(y)
    valid_pairs = valid[:-1] & valid[1:]
    result[~valid_pairs] = np.nan
    repair = valid_pairs & (~np.isfinite(numerator) | ~np.isfinite(denominator) | mixed_objects)
    for index in _checked_items(np.flatnonzero(repair), cancelled_callback):
        # This is a rare fallback. Exact fractions avoid both difference
        # overflow and underflow while dividing by a huge coordinate span.
        cells = [value.item() if isinstance(value, np.generic) else value
                 for value in (x[index], x[index + 1], y[index], y[index + 1])]
        left_x, right_x, left_y, right_y = map(sample_fraction, cells)
        distance = right_x - left_x
        if distance:
            quotient = (right_y - left_y) / distance
            try:
                result[index] = float(quotient)
            except OverflowError:
                result[index] = np.inf if quotient > 0 else -np.inf
    return result


class _FFTCoordinatesError(ValueError):
    """Coordinates cannot define a native coordinate-domain FFT."""


def _interpolate_fft_samples(targets, coordinates, samples, *, cancelled_callback=None):
    """Retain extended samples and repair overflowing interpolation segments."""
    extended = any(values.dtype.kind == "f" and values.dtype.itemsize > 8
                   for values in (targets, coordinates, samples))
    if extended:
        # np.interp accepts only binary64 arrays. Retain extended recorded
        # residuals through resampling, including cancellation in FFT DC.
        dtype = np.result_type(targets, coordinates, samples, np.float64)
        targets = targets.astype(dtype, copy=False)
        coordinates = coordinates.astype(dtype, copy=False)
        samples = samples.astype(dtype, copy=False)
    with np.errstate(over="ignore", under="ignore", invalid="ignore", divide="ignore"):
        differences = np.diff(samples)
        if not extended:
            result = np.interp(targets, coordinates, samples)
            # np.interp divides the sample difference by the coordinate
            # distance first. Only locate target segments again if any
            # slope can overflow or lose precision to underflow.
            slopes = differences / np.diff(coordinates)
            unsafe = (~np.isfinite(slopes)
                      | ((np.abs(slopes) < np.finfo(float).tiny) & (differences != 0)))
            if not np.any(unsafe):
                _check_cancelled(cancelled_callback)
                return result
        segments = np.searchsorted(coordinates, targets, side="right") - 1
        segments = np.clip(segments, 0, len(coordinates) - 2)
        if extended:
            left, right = coordinates[segments], coordinates[segments + 1]
            before, after = samples[segments], samples[segments + 1]
            weights = (targets - left) / (right - left)
            result = before + differences[segments] * weights
            # Match interpolation of missing/infinite samples and preserve
            # exact endpoints, where zero times infinity must not erase data.
            alternate = after - differences[segments] * (1 - weights)
            result = np.where(np.isnan(result), alternate, result)
            result = np.where(before == after, before, result)
            result = np.where(targets == left, before, result)
            result = np.where(targets == right, after, result)
    finite_endpoints = np.isfinite(samples[segments]) & np.isfinite(samples[segments + 1])
    repair = ~np.isfinite(differences[segments])
    if not extended:
        positions = np.flatnonzero(unsafe[segments] & ~repair & finite_endpoints)
        if positions.size:
            # A whole large sweep can have unrepresentable slopes. Bounded
            # interpolation weights avoid a Python/Fraction loop per sample.
            selected = segments[positions]
            left, right = coordinates[selected], coordinates[selected + 1]
            target = targets[positions]
            before, after = samples[selected], samples[selected + 1]
            with np.errstate(over="ignore", under="ignore", invalid="ignore", divide="ignore"):
                span = right - left
                before_weight = (right - target) / span
                after_weight = (target - left) / span
                # Compute both weights independently: 1 - after_weight can
                # erase a small, representable contribution near an endpoint.
                recovered = before * before_weight + after * after_weight
            at_left, at_right = target == left, target == right
            recovered = np.where(at_left, before, np.where(at_right, after, recovered))
            result[positions] = recovered
            # A tiny weight can still contribute a representable sample when
            # multiplied by a large amplitude. Preserve that rare exact path;
            # actual endpoints need no interpolation and remain vectorized.
            repair[positions] = (~(at_left | at_right)
                                 & (~np.isfinite(recovered)
                                    | (np.abs(before_weight) < np.finfo(float).tiny)
                                    | (np.abs(after_weight) < np.finfo(float).tiny)))
    repair &= finite_endpoints & (coordinates[segments] != coordinates[segments + 1])
    for index in _checked_items(np.flatnonzero(repair), cancelled_callback):
        segment = segments[index]
        left, right, target = map(sample_fraction, (
            coordinates[segment], coordinates[segment + 1], targets[index],
        ))
        before, after = map(sample_fraction, (samples[segment], samples[segment + 1]))
        interpolated = before + (after - before) * (target - left) / (right - left)
        result[index] = (_fraction_as_extended_float(interpolated, result.dtype)
                         if extended else float(interpolated))
    return result


def _normalized_real_fft(samples):
    """Bound FFT sums with binary scaling without erasing small source cells."""
    count = len(samples)
    if not np.all(np.isfinite(samples)):
        return np.fft.rfft(samples) / count
    largest = float(np.max(np.abs(samples)))
    if largest <= np.finfo(float).max / count:
        return np.fft.rfft(samples) / count
    # Each butterfly is bounded by the sum of absolute source amplitudes.
    # A length-sized binary divisor bounds that sum and retains normal small
    # samples exactly; dividing by the largest sample can erase whole signals.
    shift = (count - 1).bit_length()
    scaled = np.ldexp(samples, -shift)
    # Binary scaling may still round subnormal source cells. Transform just
    # that tiny tail separately, with exact binary normalization in its range.
    tail = (samples != 0) & (np.abs(scaled) < np.finfo(float).tiny)
    if np.any(tail):
        scaled[tail] = 0.
    spectrum: np.ndarray = np.fft.rfft(scaled) / count
    # Roundoff at the largest representable source must not turn bounded
    # components into infinity while their binary units are restored.
    bound = np.ldexp(largest, -shift)
    spectrum = (np.ldexp(np.clip(spectrum.real, -bound, bound), shift)
                + 1j * np.ldexp(np.clip(spectrum.imag, -bound, bound), shift))
    if np.any(tail):
        small = np.where(tail, samples, 0.)
        tail_shift = -int(np.frexp(np.max(np.abs(small)))[1])
        tail_spectrum = np.fft.rfft(np.ldexp(small, tail_shift)) / count
        spectrum += (np.ldexp(tail_spectrum.real, -tail_shift)
                     + 1j * np.ldexp(tail_spectrum.imag, -tail_shift))
    return spectrum


def _fft_sample_ratio(value):
    if isinstance(value, (int, np.integer, bool, np.bool_)):
        return int(value), 1
    return value.as_integer_ratio()


def _resample_fft_samples(coordinates, samples, recorded_coordinates, *, cancelled_callback=None):
    """Recover interpolation whose signal is sensitive to grid rounding."""
    targets = np.linspace(coordinates[0], coordinates[-1], len(coordinates))
    result = _interpolate_fft_samples(targets, coordinates, samples,
                                      cancelled_callback=cancelled_callback)
    result[0], result[-1] = samples[0], samples[-1]
    if np.all(samples == samples[0]):
        return result
    first, last = map(sample_fraction, (recorded_coordinates[0], recorded_coordinates[-1]))
    step = (last - first) / (len(coordinates) - 1)
    projection_exact = False
    if coordinates[0] == 0:
        if recorded_coordinates.dtype.kind in "iu":
            exact = recorded_coordinates.astype(object) - int(recorded_coordinates[0])
            projection_exact = bool(np.all(np.equal(exact, coordinates)))
        elif recorded_coordinates.dtype.kind == "f" and recorded_coordinates.dtype.itemsize <= 8:
            numeric = recorded_coordinates.astype(float, copy=False)
            if numeric[0] == 0:
                projection_exact = np.array_equal(numeric, coordinates)
            else:
                with np.errstate(over="ignore", invalid="ignore"):
                    relative = numeric - numeric[0]
                    virtual_anchor = numeric - relative
                    residual = (numeric - (relative + virtual_anchor)) + (virtual_anchor - numeric[0])
                projection_exact = bool(np.array_equal(relative, coordinates) and np.all(residual == 0))
    if projection_exact:
        # The bit bound proves every binary grid-index product is exact.
        if (step.denominator & (step.denominator - 1) == 0
                and (abs(step.numerator) * (len(coordinates) - 1)).bit_length() <= 53
                and sample_fraction(float(step)) == step):
            return result
    indices = np.arange(len(targets))
    if projection_exact:
        # Only division to form the step and multiplication by the index can
        # move this grid. Full ULP bounds also cover subnormal steps/targets;
        # do not round a subnormal remainder away before multiplying it.
        step_ulp = 2 * np.spacing(float(step) / 2)
        uncertainty = indices * step_ulp + 2 * np.spacing(np.abs(targets) / 2)
        uncertainty = np.maximum(uncertainty, 8 * np.nextafter(0., 1.))
    else:
        # Include coordinate projection, spacing and target arithmetic.
        span = float(coordinates[-1] - coordinates[0])
        uncertainty = np.full(len(targets), max(
            8 * np.finfo(float).eps * max(
                abs(float(coordinates[0])), abs(float(coordinates[-1])), abs(span),
            ),
            8 * np.nextafter(0., 1.),
        ))
    segments = np.clip(np.searchsorted(coordinates, targets, side="right") - 1,
                       0, len(coordinates) - 2)

    def needs_exact(intervals, points):
        before = samples[intervals].astype(result.dtype, copy=False)
        after = samples[intervals + 1].astype(result.dtype, copy=False)
        width = coordinates[intervals + 1] - coordinates[intervals]
        scale = np.maximum(np.maximum(np.abs(before), np.abs(after)), np.abs(result[points]))
        scale = np.where(scale > 0, scale, 1.)
        with np.errstate(over="ignore", under="ignore", divide="ignore", invalid="ignore"):
            difference = np.abs(before / scale - after / scale) + 2 * np.finfo(result.dtype).eps
            error = (uncertainty[points] / width) * difference
            # Bound relative signal error, not just coordinate displacement.
            # Ordinary floating interpolation stays unchanged below sqrt(eps);
            # a zero or small residual therefore receives stricter recovery.
            allowance = np.sqrt(np.finfo(float).eps) * np.abs(result[points] / scale)
        # If uncertainty spans a whole interval, it may cross further source
        # cells too. Exact bracketing resolves those collapsed/narrow groups.
        return ((width <= uncertainty[points])
                | ((before != after)
                   & ((error > allowance) | ~np.isfinite(error)
                      | ~np.isfinite(allowance) | (error == 0))))

    selected = needs_exact(segments, indices)
    # A rounded target can land in a flat bracket while its true position
    # remains in a changing neighbour. Check both sides of uncertain edges.
    for offset, boundary in ((-1, segments), (1, segments + 1)):
        neighbours = segments + offset
        near = ((neighbours >= 0) & (neighbours < len(coordinates) - 1)
                & (np.abs(targets - coordinates[boundary]) <= uncertainty))
        points = indices[near]
        selected[near] |= needs_exact(neighbours[near], points)
    selected[[0, -1]] = False
    positions = np.flatnonzero(selected)
    if not positions.size:
        return result

    # Keep the target as integer numerator/denominator even when no float can
    # represent it. Binary64 recovery needs no per-target Fraction objects.
    common = lcm(first.denominator, last.denominator)
    first_numerator = first.numerator * (common // first.denominator)
    delta = last.numerator * (common // last.denominator) - first_numerator
    denominator = common * (len(coordinates) - 1)
    start = first_numerator * (len(coordinates) - 1)

    for position in _checked_items(positions, cancelled_callback):
        numerator = start + delta * int(position)
        segment = int(segments[position])
        left, left_d = _fft_sample_ratio(recorded_coordinates[segment])
        right, right_d = _fft_sample_ratio(recorded_coordinates[segment + 1])
        if numerator * left_d < left * denominator or numerator * right_d > right * denominator:
            low, high = 0, len(recorded_coordinates) - 1
            while high - low > 1:
                middle = (low + high) // 2
                value, divisor = _fft_sample_ratio(recorded_coordinates[middle])
                if value * denominator <= numerator * divisor:
                    low = middle
                else:
                    high = middle
            segment = low
            left, left_d = _fft_sample_ratio(recorded_coordinates[segment])
            right, right_d = _fft_sample_ratio(recorded_coordinates[segment + 1])
        before, after = samples[segment], samples[segment + 1]
        weight_n = (numerator * left_d - left * denominator) * right_d
        weight_d = denominator * (right * left_d - left * right_d)
        if weight_n == 0:
            result[position] = before
        elif weight_n == weight_d:
            result[position] = after
        elif np.isfinite(before) and np.isfinite(after):
            before_n, before_d = _fft_sample_ratio(before)
            after_n, after_d = _fft_sample_ratio(after)
            interpolated_n = (
                before_n * after_d * weight_d
                + (after_n * before_d - before_n * after_d) * weight_n
            )
            interpolated_d = before_d * after_d * weight_d
            if result.dtype.itemsize > 8:
                result[position] = _fraction_as_extended_float(
                    Fraction(interpolated_n, interpolated_d), result.dtype,
                )
            else:
                result[position] = interpolated_n / interpolated_d
        else:
            # Preserve missing/infinite interpolation for an interior target.
            result[position] = np.interp(.5, [0., 1.], [before, after])
    return result


def _requires_resampling(
    x: np.ndarray, dx: np.ndarray, spacing: float, recorded: np.ndarray, *, cancelled_callback=None,
) -> bool:
    """Test local support and displacement from the grid used for frequency labels."""
    # Budget round-off in rebasing, forming the span and spacing, and
    # multiplying by the index. Cap this in sample units: a shift of d
    # samples means at most pi*d radians up to Nyquist. The loss of the
    # in-phase component, 1 - cos(pi*d), is then at most half an epsilon.
    eps = np.finfo(float).eps
    roundoff = 4 * eps * (len(x) - 1)
    # Rounding a stored coordinate displaces it by up to half a unit in
    # its last place. An interval contains two such rounded endpoints.
    # Retain the phase-error cap and the separate exact support check.
    storage = 0.
    if recorded.dtype == np.float64:
        storage = ulp(max(abs(float(recorded[0])), abs(float(recorded[-1])))) / spacing
    interval_tolerance = min(roundoff + storage, sqrt(eps) / pi)
    position_tolerance = min(roundoff + storage / 2, sqrt(eps) / pi)
    unsupported = (
        "FFT requires consistent sampling. Each interval must be more than half "
        "and less than one and a half times the mean spacing. Check for gaps or clusters."
    )
    resample = False
    with np.errstate(over="ignore", under="ignore"):
        for start in range(0, len(dx), 65_536):
            _check_cancelled(cancelled_callback)
            stop = min(start + 65_536, len(dx))
            deviation = np.abs(dx[start:stop] / spacing - 1.)
            # Each interval must be closer to one nominal step than to
            # zero or two. At a half-step boundary, compare the actual
            # recorded coordinates exactly instead of rounding a tie.
            if np.any(deviation > .5 + roundoff):
                raise _FFTCoordinatesError(unsupported)
            borderline = np.flatnonzero(deviation >= .5 - roundoff)
            if borderline.size:
                step = (sample_fraction(recorded[-1]) - sample_fraction(recorded[0])) / (len(x) - 1)
                for index in _checked_items(start + borderline, cancelled_callback):
                    interval = sample_fraction(recorded[index + 1]) - sample_fraction(recorded[index])
                    if 2 * abs(interval - step) >= step:
                        raise _FFTCoordinatesError(unsupported)
            if not resample:
                targets = np.arange(start + 1, stop + 1) * spacing
                offsets = (x[start + 1:stop + 1] - x[0] - targets) / spacing
                resample = bool(np.any(deviation > interval_tolerance)
                                or np.any(np.abs(offsets) > position_tolerance))
    return resample


def _prepare_fft_coordinates(
    x: np.ndarray, y: np.ndarray | None = None, *, cancelled_callback=None,
) -> tuple[np.ndarray, float, bool, bool]:
    """Validate a trace and determine its physical frequency grid and sampling."""
    message = "FFT requires finite, strictly monotonic coordinates with a nonzero span."
    if y is not None and (y.shape != x.shape or not np.all(numeric_isfinite(y))):
        raise _FFTCoordinatesError("FFT requires finite readings paired with every coordinate.")
    if x.dtype.kind == "b":
        x = x.astype(np.uint8)
    elif x.dtype.kind == "f" and x.dtype.itemsize < 8:
        # Widen the coordinates too: x[-1] - x[0], interpolation, and the
        # uniformity check must all operate beyond the source dtype's range.
        x = x.astype(np.float64)
    with np.errstate(over="ignore", invalid="ignore"):
        dx = _safe_difference(x, cancelled_callback=cancelled_callback)
    if not np.all(numeric_isfinite(x)) or len(x) == 0:
        raise _FFTCoordinatesError(message)
    # Retain PyQtGraph's supported one-sample DC spectrum.
    if len(x) == 1:
        return x, 1., False, False
    reverse = bool(np.all(dx < 0))
    if reverse:
        x, dx = x[::-1], -dx[::-1]
    elif not np.all(dx > 0):
        raise _FFTCoordinatesError(message)
    recorded = x
    coordinate_scale = 1.
    if x.dtype.kind in "iuO":
        # Rebase before float conversion to retain nearby steps above 2**53
        # without unsigned/signed overflow.
        exact: np.ndarray = x.astype(object)
        if x.dtype.kind == "O" and not _integer_samples(x, cancelled_callback):
            exact = np.array([sample_fraction(value)
                              for value in _checked_items(exact, cancelled_callback)], dtype=object)
        with np.errstate(over="ignore", invalid="ignore"):
            try:
                rebased = (exact - exact[0]).astype(np.float64)
            except (TypeError, OverflowError):
                exact = np.array([sample_fraction(value)
                                  for value in _checked_items(exact, cancelled_callback)], dtype=object)
                rebased = np.fromiter(
                    (_fraction_as_float(value - exact[0])
                     for value in _checked_items(exact, cancelled_callback)),
                    dtype=np.float64, count=len(exact),
                )
        if np.all(np.isfinite(rebased)):
            x = rebased
        else:
            # Mixed float/integer coordinate records also use object cells.
            # Their finite span can exceed float64 before rebasing finishes.
            # Scale exact differences before converting them to float.
            coordinate_scale = float(np.max(np.abs(x.astype(np.float64))))
            anchor = sample_fraction(exact[0])
            scale = Fraction(coordinate_scale)
            x = np.fromiter(
                (float((sample_fraction(value) - anchor) / scale)
                 for value in _checked_items(exact, cancelled_callback)),
                dtype=np.float64, count=len(exact),
            )
            dx = np.diff(x)
    elif x.dtype.kind == "f" and x[0] != 0:
        # Uniform targets near a large recorded offset can round to an
        # acquired coordinate before interpolation. Remove the offset while
        # retaining the recorded spacing and the original stored samples.
        with np.errstate(over="ignore", invalid="ignore"):
            rebased = x - x[0]
        if (np.all(np.isfinite(rebased))
                and rebased[-1] <= np.finfo(float).max
                and np.all(np.diff(rebased) > 0)):
            # A wide sweep across zero can instead merge nearby coordinates
            # when rebased. Keep its original interpolation coordinates.
            x = rebased
    with np.errstate(over="ignore", invalid="ignore"):
        span = float(x[-1] - x[0])
    if not np.isfinite(span):
        # A finite sweep may cross zero over more than float64's range.
        # Interpolate on scaled coordinates and restore units in frequency.
        coordinate_scale = float(np.max(np.abs(x)))
        x = x / coordinate_scale
        dx = np.diff(x)
    with np.errstate(over="ignore", invalid="ignore"):
        spacing = float(x[-1] - x[0]) / (len(x) - 1)
    if not (np.isfinite(spacing) and spacing > 0 and np.all(np.diff(x) >= 0)):
        raise _FFTCoordinatesError(message)
    period = spacing * len(x)
    frequency_step = ((1. / period) if np.isfinite(period)
                      else (1. / spacing) / len(x)) / coordinate_scale
    # Finite acquired coordinates can imply an unrepresentable reciprocal
    # axis. Reject before multiplying the bins (including 0 * infinity).
    if (not np.isfinite(frequency_step) or frequency_step <= 0
            or not np.isfinite(frequency_step * (len(x) // 2))):
        raise _FFTCoordinatesError("FFT requires finite, representable frequencies.")
    resampled = _requires_resampling(x, dx, spacing, recorded, cancelled_callback=cancelled_callback)
    return x, frequency_step, reverse, resampled


def native_fft_coordinate_error(x: np.ndarray | None, y: np.ndarray | None = None) -> str | None:
    """Validate populated traces; pending or empty curves have no spectrum."""
    if x is None or len(x) == 0:
        return None
    try:
        _prepare_fft_coordinates(x, y)
    except _FFTCoordinatesError as error:
        return str(error)
    return None


def _resampling_reference(first, last):
    """Use a retained endpoint for a large common offset, never a skipped sample."""
    # Both endpoints belong to the uniform grid. For endpoints far apart or
    # of opposite sign, translating by either can erase small contributions.
    if first * last > 0 and abs(first) <= 2 * abs(last) and abs(last) <= 2 * abs(first):
        return first
    return 0


def _resample_wide_integers(x, y, anchor, *, cancelled_callback=None):
    """Interpolate before narrowing when no shared offset preserves all bits."""
    count = len(x)
    first = sample_fraction(x[0])
    step = (sample_fraction(x[-1]) - first) / (count - 1)
    result = np.empty(count)
    total = Fraction()
    segment = 0
    left, right = first, sample_fraction(x[1])
    before, after = sample_fraction(y[0]) - anchor, sample_fraction(y[1]) - anchor
    for index in _checked_items(range(count), cancelled_callback):
        target = first + index * step
        while target > right:
            segment += 1
            if segment % 1024 == 0:
                _check_cancelled(cancelled_callback)
            left, right = right, sample_fraction(x[segment + 1])
            before, after = after, sample_fraction(y[segment + 1]) - anchor
        value = before + (after - before) * (target - left) / (right - left)
        result[index] = float(value)
        total += value
        # Unrelated segment widths can cause unbounded denominator growth.
        # Retain exact ties for ordinary grids. For very large denominators,
        # bound the mean error well below the smallest binary64 (2**-1074).
        if total.denominator.bit_length() > 2048:
            total = Fraction((total.numerator << 1100) // total.denominator, 1 << 1100)
    return result, total / count


@dataclass(frozen=True)
class NativeSpectrum:
    frequencies: np.ndarray
    magnitudes: np.ndarray
    resampled: bool


def native_fourier_transform(
    x: np.ndarray, y: np.ndarray, *, subtract_mean=False, cancelled_callback=None,
) -> tuple[np.ndarray, np.ndarray]:
    """Return the pair of physical columns for transformed data consumers."""
    spectrum = native_spectrum(x, y, subtract_mean=subtract_mean, cancelled_callback=cancelled_callback)
    return spectrum.frequencies, spectrum.magnitudes


def native_spectrum(
    x: np.ndarray, y: np.ndarray, *, subtract_mean=False, cancelled_callback=None,
) -> NativeSpectrum:
    """Return the full normalised spectrum with the sampling decision used."""
    recorded_coordinates = x
    _check_cancelled(cancelled_callback)
    x, frequency_step, reverse, resampled = _prepare_fft_coordinates(
        x, y, cancelled_callback=cancelled_callback,
    )
    _check_cancelled(cancelled_callback)
    if y.dtype.kind == "O":
        numeric: np.ndarray = y.astype(np.float64)
        if not np.all(np.isfinite(numeric)) or np.max(np.abs(numeric)) > np.finfo(float).max / 2.:
            # Keep one acquisition order for values and coordinates. The
            # descending-sweep reversal below must apply to this fallback too.
            y = numeric
    # Linear interpolation preserves constants. Applying the shift to the
    # resampled DC bin keeps the small samples intact through interpolation.
    acquired_mean = None
    if subtract_mean and resampled and y.dtype.kind == "f" and np.all(np.isfinite(y)):
        acquired_mean = exact_finite_mean(y, check_cancelled=lambda: _check_cancelled(cancelled_callback))
    elif subtract_mean and not (resampled and y.dtype.kind in "iuO"):
        if y.dtype.kind in "iu":
            y = _center_integer_samples(y, cancelled_callback=cancelled_callback)
        elif y.dtype.kind == "O":
            y = _center_object_samples(y, cancelled_callback=cancelled_callback)
        elif (len(x) == 1 or np.max(np.abs(y)) <= np.finfo(float).max / 2.
              or not np.all(np.isfinite(y))):
            # A larger finite pulse may overflow when centred. Transform
            # the original samples instead and set uniform DC below.
            y = _center_float_samples(y, cancelled_callback=cancelled_callback)
    if len(x) == 1:
        # abs(minimum signed integer) wraps in the recorded dtype.
        # The FFT spectrum uses floating magnitudes, including its DC bin.
        return NativeSpectrum(np.array([0.]), np.abs(y.astype(np.float64)), False)
    if reverse:
        y = y[::-1]
        recorded_coordinates = recorded_coordinates[::-1]
    if y.dtype.kind == "f" and y.dtype.itemsize < 8:
        # NumPy's FFT retains float32 precision. Widen before its internal
        # unnormalized sum can overflow, not just before normalization.
        y = y.astype(np.float64)
    dc_offset = None
    recorded_samples = y
    resampling_anchor = Fraction()
    if y.dtype.kind in "iu":
        if resampled:
            anchor = _resampling_reference(int(y[0]), int(y[-1]))
            resampling_anchor = dc_offset = Fraction(anchor)
            if subtract_mean:
                dc_offset -= Fraction(sum(map(int, _checked_items(y, cancelled_callback))), len(y))
            y = np.fromiter((int(value) - anchor for value in _checked_items(y, cancelled_callback)),
                            dtype=np.float64, count=len(y))
        else:
            dc_offset = Fraction(sum(map(int, _checked_items(y, cancelled_callback))), len(y))
            y = _center_integer_samples(y, cancelled_callback=cancelled_callback)
    elif y.dtype.kind == "O":
        # FFT converts integer/object arrays to float. Remove their
        # exact offset first so adjacent recorded integers survive;
        # restore only DC after any nonuniform interpolation.
        exact = [sample_fraction(value)
                 for value in _checked_items(y, cancelled_callback)]
        offset = (_resampling_reference(exact[0], exact[-1]) if resampled else
                  sum(_checked_items(exact, cancelled_callback), Fraction()) / len(exact))
        resampling_anchor = dc_offset = Fraction(offset)
        if subtract_mean:
            dc_offset -= sum(_checked_items(exact, cancelled_callback), Fraction()) / len(exact)
        y = np.array([float(value - offset)
                      for value in _checked_items(exact, cancelled_callback)])
    # Keep the ordinary interpolation semantics: nonuniform sweeps have
    # the mean of the resampled signal, not the acquired sample mean.
    float_dc = None
    if not subtract_mean and dc_offset is None and np.all(np.isfinite(y)) and not resampled:
        # FFT accumulation can erase a measured cancellation residual.
        # Compute DC before amplitude scaling can round that residual.
        float_dc = finite_mean(y, check_cancelled=lambda: _check_cancelled(cancelled_callback))
    float_anchor = None
    if dc_offset is None and y.dtype.kind == "f" and np.all(np.isfinite(y)):
        # A large floating DC offset can leak into small AC bins during
        # FFT accumulation. Nearby same-sign values satisfy Sterbenz's
        # lemma: subtracting this recorded anchor retains every source
        # difference exactly, including subnormals. Wider signals keep
        # their existing scaling path so anchoring cannot erase samples.
        anchor = float(y[0])
        absolute = np.abs(y)
        if (anchor != 0. and np.all(np.signbit(y) == np.signbit(anchor))
                and np.min(absolute) >= abs(anchor) / 2.
                and np.max(absolute) / 2. <= abs(anchor)):
            float_anchor = Fraction(anchor)
            y = y - anchor
    if acquired_mean is not None:
        dc_offset = (float_anchor or Fraction()) - acquired_mean
    resampled_mean = None
    if resampled:
        _check_cancelled(cancelled_callback)
        if recorded_samples.dtype.kind in "iuO" and np.max(np.abs(y)) >= 2**53:
            y, resampled_mean = _resample_wide_integers(
                recorded_coordinates, recorded_samples, resampling_anchor,
                cancelled_callback=cancelled_callback,
            )
        else:
            y = _resample_fft_samples(x, y, recorded_coordinates, cancelled_callback=cancelled_callback)
        if dc_offset is None and np.all(np.isfinite(y)):
            if float_anchor is None:
                float_dc = finite_mean(y, check_cancelled=lambda: _check_cancelled(cancelled_callback))
            else:
                # Resampling changes the centered mean. Restore its sign
                # and the exact anchor before rounding the resulting DC.
                centered_mean = exact_finite_mean(y, check_cancelled=lambda: _check_cancelled(cancelled_callback))
                float_dc = float(float_anchor + centered_mean)
    _check_cancelled(cancelled_callback)
    magnitudes = np.abs(_normalized_real_fft(y))
    _check_cancelled(cancelled_callback)
    if np.all(np.isfinite(y)):
        # The normalized magnitude cannot exceed the largest source cell.
        # Retain that bound when hypot's final rounding reaches overflow.
        magnitudes = np.minimum(magnitudes, np.max(np.abs(y)))
    if subtract_mean and not resampled and np.all(np.isfinite(y)):
        # A uniform centred signal has zero DC by construction. The sum of
        # individually rounded residuals can leave a spurious finite offset.
        magnitudes[0] = 0.
    elif dc_offset is not None:
        # Resampling may change the centered mean. Restore its signed
        # value before taking the magnitude, retaining the exact offset.
        if resampled_mean is not None:
            dc_offset += resampled_mean
        elif resampled:
            dc_offset += exact_finite_mean(y, check_cancelled=lambda: _check_cancelled(cancelled_callback))
        magnitudes[0] = abs(_fraction_as_float(dc_offset))
    elif float_dc is not None:
        magnitudes[0] = abs(float_dc)
    frequencies = np.arange(len(magnitudes), dtype=float) * frequency_step
    return NativeSpectrum(frequencies, magnitudes, resampled)


def reduced_line_samples(
    x: np.ndarray, y: np.ndarray, group: int, method: str,
) -> tuple[np.ndarray, np.ndarray]:
    """Reduce finite mapped samples in acquisition order, including the tail."""
    if group <= 1 or len(y) <= 1:
        return x, y
    group = min(group, len(y))
    end = len(y) - len(y) % group
    blocks = y[:end].reshape(-1, group)
    if method == "peak":
        if group == 2:
            return x, y
        # Each extreme stays at its measured x. Flat groups retain both
        # endpoints, so a constant trace still spans the acquired range.
        pairs = np.column_stack((blocks.argmin(axis=1), blocks.argmax(axis=1)))
        pairs[pairs[:, 0] == pairs[:, 1], 1] = group - 1
        pairs.sort(axis=1)
        pairs += np.arange(0, end, group)[:, None]
        indices = pairs.ravel()
        if end < len(y):
            tail = y[end:]
            first, last = sorted((int(tail.argmin()), int(tail.argmax())))
            if first == last:
                last = len(tail) - 1
            indices = np.append(indices, [end + first, end + last] if first != last else [end])
        return x[indices], y[indices]

    # A mean represents its group at the middle sample, in display units.
    starts = np.arange(0, len(y), group)
    middle = starts + np.minimum(group, len(y) - starts) // 2
    if group == 2 and y.dtype.kind == "f" and y.dtype.itemsize <= 8:
        # Pairwise addition in binary64 is enough unless it overflows.
        with np.errstate(over="ignore"):
            pairs = blocks.astype(float, copy=False)
            means = (pairs[:, 0] + pairs[:, 1]) / 2
        overflow = ~np.isfinite(means)
        means[overflow] = pairs[overflow, 0] / 2 + pairs[overflow, 1] / 2
        return x[middle], np.append(means, y[end:]) if end < len(y) else means
    if (y.dtype.itemsize > 8 or
            (y.dtype.kind in "iu" and (int(y.max()) > 2**53 or int(y.min()) < -(2**53)))):
        return x[middle], np.asarray([finite_mean(y[i:i + group]) for i in starts])
    packed = memoryview(np.asarray(y, dtype=float))
    return x[middle], np.fromiter(
        (packed_float_mean(packed[i:i + group], round_once=True) for i in range(0, len(y), group)),
        dtype=float, count=len(starts),
    )
