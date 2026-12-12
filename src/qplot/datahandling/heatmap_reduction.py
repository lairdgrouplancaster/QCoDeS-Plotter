"""Numerical rules shared by paged SQL, snapshot plots and spatial previews."""

import math
from fractions import Fraction

import numpy as np

from qplot.tools.heatmap_geometry import spatial_axis_bins


def spatial_group(column, lower, upper, count, bins):
    """Return display centres and the corresponding bound SQLite expression."""
    axis = spatial_axis_bins(lower, upper, count, bins)
    if axis.centres.size <= 1:
        return axis.centres, "0", ()
    # Keep the division last, matching SpatialBins.indices at exact edges.
    expression = f"MIN(CAST((({column} / ? - ?) * ? + ?) * ? / ? AS INTEGER), ?)"
    bindings = (axis.scale, axis.origin, 2 * axis.intervals, axis.span, bins, axis.denominator, bins - 1)
    return axis.centres, expression, bindings


def mean_needs_replay(total, count, minimum, maximum, integer, fractional):
    """Detect unsafe SQL totals or averages, for one group or a grid of groups.

    Opposite signs can lose a residual. An inexact partial integer total or
    a mixed fractional record can also round before division, even at 2**51.
    """
    if np.isscalar(count):
        largest = max(abs(float(minimum)), abs(float(maximum)))
        invalid = total is None or not math.isfinite(total)
    else:
        largest = np.maximum(np.abs(minimum), np.abs(maximum))
        invalid = ~np.isfinite(total)
    return (
        invalid | ((minimum < 0) & (maximum > 0))
        | (largest > (float(np.finfo(float).max) / 2) / count)
        | (integer & ((largest * count >= 2**53) | fractional))
    )


def grouped_means(cursor, source, parameters, check_cancelled):
    """Reduce one private snapshot. Retain at most one entry per occupied bin.

    The source selects x_group, y_group and z_value. Exact means stay rational
    until the caller selects physical plot units or relative preview colours.
    """
    cursor.execute(
        "SELECT x_group, y_group, AVG(z_value), COUNT(*), "
        "MIN(z_value), MAX(z_value), MAX(typeof(z_value)='integer'), "
        "MAX(z_value != CAST(z_value AS INTEGER)) FROM ("
        + source + ") GROUP BY x_group, y_group ORDER BY y_group, x_group",
        parameters,
    )
    xs, ys, means = [], [], []
    replay = {}
    rows = 0
    for number, (x, y, value, count, lo, hi, integer, fraction) in enumerate(cursor):
        if number % 1024 == 0:
            check_cancelled()
        # MIN retains the original integer type for singletons, unlike AVG.
        if count == 1:
            value = lo
        elif mean_needs_replay(value, count, lo, hi, bool(integer), bool(fraction)):
            replay[x, y] = (number, count)
        xs.append(x)
        ys.append(y)
        means.append(value)
        rows += count

    if replay:
        # One extra scan across all risky bins, never one scan per bin.
        totals = dict.fromkeys(replay, Fraction())
        cursor.execute(source, parameters)
        for number, (x, y, sample) in enumerate(cursor):
            if number % 1024 == 0:
                check_cancelled()
            if (x, y) in totals:
                totals[x, y] += Fraction(sample)
        for number, (key, total) in enumerate(totals.items()):
            if number % 1024 == 0:
                check_cancelled()
            position, count = replay[key]
            means[position] = total / count
    check_cancelled()
    return xs, ys, means, rows
