"""Bounded SQL planning and reduction for snapshot heatmap thumbnails."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction

import numpy as np

from qplot.diagnostics import log_exception
from qplot.tools import preview_gridding
from qplot.tools.preview_gridding import PreviewGrid, Shape
from qplot.tools.preview_raster import (
    ASCENDING,
    MIN_DIRECTION_VALUES,
    UNKNOWN_DIRECTION,
    direction_from_ends,
    means_need_relative_precision,
    preview_values,
)

from ._sqlite_identifiers import quote_identifier_text
from .heatmap_reduction import (
    GroupedQueryUnavailable,
    can_plan_snapshot_axes,
    grouped_means,
    planned_group,
    snapshot_planned_axes,
    spatial_group,
)

# Other operational errors, including interrupted reads, must propagate.
_MISSING_ID = "no such column: id"


@dataclass(frozen=True, slots=True)
class _SpatialPlan:
    """A single checked assignment for both SQL and streamed means."""

    source: str
    parameters: tuple[int | float, ...]
    shape: Shape
    offsets: Shape
    x: np.ndarray | None
    y: np.ndarray | None


def spatial_preview(
    cursor: sqlite3.Cursor, table_name: str, parameter: str, *,
    x_axis: str, y_axis: str, grid_shape: Shape | None, size: int,
    check_cancelled: Callable[[], None] = lambda: None, require_signal: bool = False,
) -> PreviewGrid | None:
    """Reduce located rows once, falling back only for an unavailable grouped query."""
    check_cancelled()
    plan = _spatial_plan(
        cursor, table_name, parameter, x_axis=x_axis, y_axis=y_axis,
        grid_shape=grid_shape, size=size, check_cancelled=check_cancelled, require_signal=require_signal,
    )
    if plan is None:
        return None
    check_cancelled()
    try:
        xs, ys, means, _ = grouped_means(
            cursor, plan.source, plan.parameters, check_cancelled,
            extra_replay=means_need_relative_precision,
        )
    except GroupedQueryUnavailable as error:
        check_cancelled()
        log_exception("SQL preview aggregation failed. Using streaming spatial means.", error, __name__)
        grid = _streaming_means(cursor, plan, check_cancelled)
        if grid is None:
            return None
    else:
        if not means:
            return None
        row_offset, column_offset = plan.offsets
        grid = np.full(plan.shape, np.nan)
        grid[np.asarray(ys) + row_offset, np.asarray(xs) + column_offset] = preview_values(
            np.asarray(means, dtype=object))
    check_cancelled()
    return PreviewGrid(plan.x, plan.y, grid)


def _streaming_means(
    cursor: sqlite3.Cursor, plan: _SpatialPlan, check_cancelled: Callable[[], None],
) -> np.ndarray | None:
    """Fallback without GROUP BY. Store only one exact total per occupied bin."""
    row_offset, column_offset = plan.offsets
    check_cancelled()
    totals: dict[tuple[int, int], Fraction] = {}
    counts = np.zeros(plan.shape, dtype=np.int64)
    cursor.execute(plan.source, plan.parameters)
    for number, (x, y, value) in enumerate(cursor):
        if number % 1024 == 0:
            check_cancelled()
        key = (y + row_offset, x + column_offset)
        totals[key] = totals.get(key, 0) + Fraction(value)
        counts[key] += 1
    if not totals:
        return None
    grid = np.full(plan.shape, np.nan, dtype=object)
    for number, (key, total) in enumerate(totals.items()):
        if number % 1024 == 0:
            check_cancelled()
        grid[key] = total / int(counts[key])
    return preview_values(grid)


def _counter_origin(low, high) -> int | None:
    # Numeric QCoDeS counters can differ by one at a 60-bit offset. Subtract
    # in SQLite integer arithmetic before the shared floating-point geometry.
    # A thumbnail uses relative positions and never publishes physical labels.
    if (isinstance(low, int) and isinstance(high, int)
            and max(abs(low), abs(high)) >= 2**53 and high - low <= 2**53):
        return low
    return None


def _preview_axis_group(column, low, high, count, bins):
    if _counter_origin(low, high) is not None and low != high and bins > 1:
        _, expression, bindings = spatial_group(f"({column} - ?)", 0., float(high - low), count, bins)
        return expression, (low, *bindings)
    _, expression, bindings = spatial_group(column, float(low), float(high), count, bins)
    return expression, bindings


def _spatial_plan(
    cursor: sqlite3.Cursor, table_name: str, parameter: str, *,
    x_axis: str, y_axis: str, grid_shape: Shape | None, size: int, check_cancelled: Callable[[], None],
    require_signal: bool,
) -> _SpatialPlan | None:
    table = quote_identifier_text(table_name)
    x, y, z = map(quote_identifier_text, (x_axis, y_axis, parameter))
    limit = float(np.finfo(float).max)
    # Rows with finite setpoints define the axes and sweep direction, so a row
    # whose readings are all missing keeps its place; means need a reading.
    located = " AND ".join(f"{name} BETWEEN {-limit} AND {limit}" for name in (x, y))
    if require_signal:
        located += f" AND {z} IS NOT NULL"
    valid = f"{located} AND {z} BETWEEN {-limit} AND {limit}"
    cursor.execute(
        f"SELECT MIN({x}), MAX({x}), COUNT(DISTINCT {x}), "
        f"MIN({y}), MAX({y}), COUNT(DISTINCT {y}), COUNT(*) FROM {table} WHERE {located}"
    )
    x_min, x_max, x_count, y_min, y_max, y_count, observations = cursor.fetchone()
    if not x_count or not y_count:
        return None
    shape = preview_gridding.normalise_grid_shape(grid_shape)

    def planning_coordinate(column, low, high):
        origin = _counter_origin(low, high)
        if origin is None:
            return column
        # A REAL mixed with large INTEGERs would round the offset during
        # subtraction. Keep the physical reader's rejection rule in that case.
        check_cancelled()
        cursor.execute(f"SELECT 1 FROM {table} WHERE {located} AND typeof({column}) != 'integer' LIMIT 1")
        if cursor.fetchone() is not None:
            return column
        # The bounded CASE tree can repeat this expression at every split.
        # Only a decimal SQLite integer is embedded, with no extra bindings.
        return f"({column} - ({origin:d}))"

    coordinates = (x, y)
    expressions = (None, None)
    axes = (None, None)
    if shape and can_plan_snapshot_axes((x_count, y_count), shape[::-1], observations):
        check_cancelled()
        span = rowid_span(cursor, table_name)
        check_cancelled()
        if span is not None:
            coordinates = (planning_coordinate(x, x_min, x_max), planning_coordinate(y, y_min, y_max))
            _, expressions, axes = snapshot_planned_axes(
                cursor, table, coordinates, located, (), counts=(x_count, y_count),
                planned=shape[::-1], observations=observations, watermark=span[1],
                check_cancelled=check_cancelled,
            )
            if axes[0] is not None and axes[1] is not None:
                x_count, y_count = len(axes[0]), len(axes[1])

    def direction(column, expression, observed, planned):
        # Only an incomplete axis needs its sweep direction, and fewer than
        # three distinct values leave it unknown without reading the table.
        if shape is None or observed >= planned:
            return ASCENDING
        if observed < MIN_DIRECTION_VALUES:
            return UNKNOWN_DIRECTION
        # Compare accepted positions before any reduction to pixel indices.
        position, bindings = expression or (column, ())
        return _sql_sweep_direction(cursor, table, position, located, observed, bindings)

    directions = (
        direction(y, expressions[1], y_count, shape[0] if shape else 0),
        direction(x, expressions[0], x_count, shape[1] if shape else 0),
    )
    (full_shape, (rows, columns)), offsets = preview_gridding.spatial_grid_shapes(
        shape, observed_rows=y_count, observed_columns=x_count, size=size, directions=directions,
    )

    def axis_sql(index, column, low, high, count, bins):
        axis = axes[index]
        expression = expressions[index]
        if axis is not None and expression is None and count <= bins:
            # An exact companion axis may also be non-uniform. Each value
            # except the last is the inclusive upper bound of its own cell.
            expression = planned_group(coordinates[index], axis[:-1])
        if expression is None:
            return (*_preview_axis_group(column, low, high, count, bins), None)
        if count > bins:
            # Reduce whole setpoints to pixels, never split a jitter cluster.
            sql, bindings = expression
            return f"(({sql}) * ? / ?)", (*bindings, bins, count), None
        return (*expression, axis if count == full_shape[1 - index] else None)

    gx, x_bindings, x_centres = axis_sql(0, x, x_min, x_max, x_count, columns)
    gy, y_bindings, y_centres = axis_sql(1, y, y_min, y_max, y_count, rows)
    source = (f"SELECT {gx} AS x_group, {gy} AS y_group, {z} AS z_value "
              f"FROM {table} WHERE {valid}")
    return _SpatialPlan(source, (*x_bindings, *y_bindings), full_shape, offsets, x_centres, y_centres)


def _sql_sweep_direction(cursor, table, position, valid, distinct_count, bindings=()):
    """Compare the first and latest acquired positions of one axis.

    Each read walks QCoDeS's ``id`` primary key from one end and stops at
    the first eligible row. Without an ``id`` column the direction is unknown.
    """
    ends = []
    try:
        for order in ("", " DESC"):
            cursor.execute(f"SELECT {position} FROM {table} WHERE {valid} ORDER BY id{order} LIMIT 1", bindings)
            row = cursor.fetchone()
            if row is None:
                return UNKNOWN_DIRECTION
            ends.append(row[0])
    except sqlite3.OperationalError as error:
        # A cancelled preview interrupts SQLite; only a missing id is unknown.
        if str(error) != _MISSING_ID:
            raise
        return UNKNOWN_DIRECTION
    first, latest = ends
    return direction_from_ends(first, latest, distinct_count)


def rowid_span(cursor: sqlite3.Cursor, table_name: str) -> tuple[int, int] | None:
    """Read QCoDeS id bounds. A missing id disables id-based sampling."""
    table = quote_identifier_text(table_name)
    try:
        cursor.execute(f"SELECT MIN(id), MAX(id) FROM {table}")
        first_rowid, last_rowid = cursor.fetchone()
    except sqlite3.OperationalError as error:
        if str(error) != _MISSING_ID:
            raise
        return None

    if first_rowid is None or last_rowid is None:
        return None

    try:
        return int(first_rowid), int(last_rowid)
    except (TypeError, ValueError):
        return None
