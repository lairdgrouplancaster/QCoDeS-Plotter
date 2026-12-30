"""Numerical rules shared by paged SQL, snapshot plots and spatial previews."""

import math
import sqlite3
from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction

import numpy as np

from qplot.tools.finite_means import (
    COUNTER_FLOAT_LIMIT,
    counter_quotient_needs_decimal,
    plot_cell_value,
)
from qplot.tools.heatmap_geometry import SpatialBins
from qplot.tools.heatmap_gridding import (
    MAX_PLANNED_AXIS_VALUES,
    MAX_PLANNED_GROUPS,
    PLANNED_GROUP_SQL_LIMIT_REASON,
    CellMembership,
    PlannedGridCheck,
    planned_axis_groupings,
    reject_planned_grid,
)


def finite_numeric(column: str) -> str:
    """SQLite predicate for finite INTEGER or REAL samples, excluding text NaNs."""
    limit = float(np.finfo(float).max)
    return f"{column} BETWEEN {-limit} AND {limit}"


def located_rows(x: str, y: str, signal: str | None) -> str:
    """Both setpoints must be finite and the selected parameter tree present."""
    located = f"{finite_numeric(x)} AND {finite_numeric(y)}"
    return located if signal is None else f"{located} AND {signal} IS NOT NULL"


def nullable_reading(column: str) -> str:
    """Keep coordinates for every located row while omitting invalid readings from AVG."""
    return f"CASE WHEN {finite_numeric(column)} THEN {column} END"


# Each grouping is a binary CASE tree with one bound edge per split.
# These bounds keep two grouped axes within one trusted query's limits on
# bindings (4,096) and SQL text (256 KiB).
MAX_PLANNED_GROUP_EDGES = MAX_PLANNED_GROUPS - 1
MAX_PLANNED_GROUP_SQL_BYTES = 96 * 1024


def planned_group(column, thresholds):
    """Return a bound SQLite expression for each row's planned group index.

    ``thresholds`` are ``PlannedAxisGroups.thresholds``: a coordinate's group
    is the number of thresholds below it, as in ``PlannedAxisGroups.indices``.
    Returns ``None`` if the expression would exceed its bounds.
    """
    return _group_tree(column, thresholds, ">")


def spatial_group(
    column: str, bins: SpatialBins, *, bounds: tuple[float, float] | None = None,
) -> tuple[str, tuple] | None:
    """Use inclusive lower bounds and return global indices even for a page."""
    thresholds = bins.thresholds
    first = 0
    if bounds is not None:
        # Only cuts strictly above the minimum and at or below the maximum
        # can separate this page. Never recompute edges from a local extent.
        first, last = map(bins.index, bounds)
        thresholds = thresholds[first:last]
    return _group_tree(column, thresholds, ">=", offset=first)


def snapshot_spatial_group(
    connection: sqlite3.Connection, index: int, column: str, bins: SpatialBins,
) -> tuple[str, tuple]:
    """Use the same comparisons even for axes too long for one SQL expression."""
    expression = spatial_group(column, bins)
    if expression is not None:
        return expression
    # This is a private snapshot connection. A connection-local scalar
    # function can search the retained thresholds without a temporary table.
    name = ("qplot_x_bin", "qplot_y_bin")[index]
    connection.create_function(name, 1, bins.index, deterministic=True)
    return f"{name}({column})", ()


def _group_tree(column, thresholds, comparison, *, offset=0):
    if len(thresholds) > MAX_PLANNED_GROUP_EDGES:
        return None
    edges = [float(value) for value in thresholds]

    # A long instrument name repeated at every branch can fill the query
    # budget by itself. Bind it once in a one-row projection in that case.
    alias = len(edges) * (len(column.encode("utf-8")) + 40) + 4 > MAX_PLANNED_GROUP_SQL_BYTES
    coordinate = "qplot_coordinate" if alias else column

    def tree(first, last):
        if first == last:
            return str(offset + first), []
        middle = (first + last + 1) // 2
        above, above_bindings = tree(middle, last)
        below, below_bindings = tree(first, middle - 1)
        return (f"CASE WHEN {coordinate} {comparison} ? THEN {above} ELSE {below} END",
                [edges[middle - 1], *above_bindings, *below_bindings])

    expression, bindings = tree(0, len(edges))
    if alias:
        expression = f"(SELECT {expression} FROM (SELECT {column} AS qplot_coordinate))"
    if len(expression.encode("utf-8")) > MAX_PLANNED_GROUP_SQL_BYTES:
        return None
    return expression, tuple(bindings)


def planned_sql_axes(columns, groupings):
    """Keep the two SQL readers on the same bounded assignment policy."""
    expressions: list[tuple[str, tuple] | None] = []
    for column, item in zip(columns, groupings, strict=True):
        if item.groups is None:
            expressions.append(None)
            continue
        expression = planned_group(column, item.groups.thresholds)
        if expression is None:
            return reject_planned_grid(groupings, PLANNED_GROUP_SQL_LIMIT_REASON), (None, None)
        expressions.append(expression)
    return groupings, tuple(expressions)


def planned_coordinate_pages(table, columns, where, bindings, watermark):
    """Check paired coordinates before aggregation discards evidence of collisions."""
    page = 32_768
    sql = (f"SELECT {columns[0]}, {columns[1]} FROM {table} "
           f"WHERE id>? AND id<=? AND {where} LIMIT ?")
    for start in range(0, watermark, page):
        yield sql, (start, min(start + page, watermark), *bindings, page)


def can_plan_snapshot_axes(counts, planned, observations) -> bool:
    """Reject unbounded or overfull proposals before inspecting either axis."""
    return (planned is not None and max(counts) <= MAX_PLANNED_AXIS_VALUES
            and any(counts[i] > planned[i] for i in (0, 1))
            and observations <= planned[0] * planned[1])


def snapshot_planned_axes(
        cursor, table, columns, where, bindings, *, counts, planned, observations,
        watermark, check_cancelled, cropped=False,
        ):
    """Propose and verify the same cell assignments for snapshot plots and previews.

    Both axes supply indices for the collision check, even if just one
    exceeds its plan. Never expose a CASE for a rejected proposal.
    """
    unique: list[np.ndarray | None] = [None, None]
    if can_plan_snapshot_axes(counts, planned, observations):
        for axis, column in enumerate(columns):
            check_cancelled()
            cursor.execute(
                f"SELECT DISTINCT {column} FROM {table} WHERE {where} LIMIT ?",
                (*bindings, MAX_PLANNED_AXIS_VALUES + 1),
            )
            values: list[float] = []
            for number, (value,) in enumerate(cursor):
                if number % 1024 == 0:
                    check_cancelled()
                # The preview can display large integer counters relatively,
                # but float thresholds cannot distinguish rounded coordinates.
                if isinstance(value, int) and float(value) != value:
                    break
                values.append(value)
            if len(values) != counts[axis]:
                break
            unique[axis] = np.sort(np.asarray(values, dtype=float))

    groupings = planned_axis_groupings(
        (unique[0], unique[1]), planned, observations=observations, cropped=cropped,
        observed_counts=counts, check_cancelled=check_cancelled,
    )
    groupings, expressions = planned_sql_axes(columns, groupings)
    check = PlannedGridCheck(groupings, unique)
    if check.required:
        for sql, params in planned_coordinate_pages(table, columns, where, bindings, watermark):
            check_cancelled()
            cursor.execute(sql, params)
            check.add_rows(cursor.fetchall(), check_cancelled)
    groupings = check.finish(observations)
    if not any(item.groups is not None for item in groupings):
        return groupings, (None, None), (None, None)
    centres = tuple(item.groups.centres if item.groups is not None else values
                    for item, values in zip(groupings, unique, strict=True))
    return groupings, expressions, centres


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
        | (integer & ((largest * count >= COUNTER_FLOAT_LIMIT) | fractional))
    )


def spatial_origins(columns, edges, *, nullable=False) -> tuple[str, str]:
    """Project a position per reduced axis only when every contributor agrees.

    NULL denotes a mixture. Snapshot groups can also have zero contributors,
    so exclude missing signals from both extrema and count those groups separately.
    """
    raw = summary = ""
    for axis, (column, edge) in enumerate(zip(columns, edges, strict=True)):
        if edge is None:
            continue
        alias = f"origin_{axis}"
        raw += f", {column} AS {alias}"
        value = f"CASE WHEN z_value IS NOT NULL THEN {alias} END" if nullable else alias
        summary += f", CASE WHEN MIN({value}) = MAX({value}) THEN MIN({value}) END"
    return raw, summary


class GroupedQueryUnavailable(sqlite3.OperationalError):
    """SQLite cannot execute this grouped projection within its limits."""


def grouped_means(
    cursor, source, parameters, check_cancelled, *,
    extra_replay: Callable[[int | float, int | float], bool] | None = None,
    origins: str = "",
):
    """Reduce one private snapshot. Retain at most one entry per occupied bin.

    The source selects x_group, y_group and z_value. NULL readings keep their
    coordinate group but add nothing to its mean. Exact means stay rational
    until the caller selects physical plot units or relative preview colours.
    """
    try:
        cursor.execute(
            "SELECT x_group, y_group, TOTAL(z_value), COUNT(z_value), "
            "MIN(z_value), MAX(z_value), MAX(typeof(z_value)='integer'), "
            f"MAX(z_value != CAST(z_value AS INTEGER)){origins} FROM ("
            + source + ") GROUP BY x_group, y_group ORDER BY y_group, x_group",
            parameters,
        )
    except sqlite3.OperationalError as error:
        # A GROUP BY can exhaust temporary storage or exceed the result
        # column limit even when the three-column source still fits.
        if (getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
                or str(error) == "too many columns in result set"):
            raise GroupedQueryUnavailable(str(error)) from error
        raise
    xs, ys = [], []
    means: list[int | float | Decimal | Fraction] = []
    replay = {}
    candidates = {}
    low, high = math.inf, -math.inf
    rows = occupied = repeated = spatial = 0
    for number, (x, y, total, count, lo, hi, integer, fraction, *positions) in enumerate(cursor):
        if number % 1024 == 0:
            check_cancelled()
        occupied += count > 0
        if count > 1:
            if None in positions:
                spatial += 1
            else:
                repeated += 1
        # MIN preserves constant samples exactly, even across many repeats.
        value: int | float | Decimal
        if not count:
            value = math.nan
        elif count == 1 or lo == hi:
            value = lo if extra_replay is not None else plot_cell_value(lo, integer=bool(integer))
        else:
            value = total / count if total is not None else math.nan
            if mean_needs_replay(total, count, lo, hi, bool(integer), bool(fraction)):
                replay[x, y] = (number, count, integer)
            elif extra_replay is not None:
                candidates[x, y] = (number, count, integer)
            elif integer and counter_quotient_needs_decimal(total, count):
                value = plot_cell_value(Fraction(int(total), count), integer=True)
        if extra_replay is not None and isinstance(value, (int, float)) and math.isfinite(value):
            low, high = min(low, value), max(high, value)
        xs.append(x)
        ys.append(y)
        means.append(value)
        rows += count

    # Colours depend on the range of the means. Even widely separated
    # readings can have a midpoint between adjacent representable means.
    if candidates and extra_replay is not None and extra_replay(low, high):
        replay.update(candidates)
    if replay:
        # One extra scan across all risky bins, never one scan per bin.
        totals = dict.fromkeys(replay, Fraction())
        cursor.execute(source, parameters)
        for number, (x, y, sample, *_) in enumerate(cursor):
            if number % 1024 == 0:
                check_cancelled()
            if sample is not None and (x, y) in totals:
                totals[x, y] += Fraction(sample)
        for number, (key, total) in enumerate(totals.items()):
            if number % 1024 == 0:
                check_cancelled()
            position, count, integer = replay[key]
            mean = total / count
            # Relative thumbnail colours subtract their origin before
            # conversion. Plot cells must retain absolute values for CSV.
            means[position] = mean if extra_replay is not None else plot_cell_value(mean, integer=bool(integer))
    check_cancelled()
    return xs, ys, means, rows, CellMembership(occupied, repeated, spatial)
