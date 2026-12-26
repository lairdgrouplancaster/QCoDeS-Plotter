"""Bounded numeric heatmap reduction before transferring acquisition rows.

Every source query covers a finite primary-key interval of one fixed prefix.
Only axis values and spatial sufficient statistics cross the helper boundary.
"""

from dataclasses import dataclass
from fractions import Fraction

import numpy as np

from qplot.tools.heatmap_geometry import (
    MAX_AGGREGATED_HEATMAP_CELLS,
    NO_SPATIAL_EDGES,
    SpatialBins,
    SpatialEdges,
)
from qplot.tools.heatmap_gridding import (
    MAX_PLANNED_AXIS_VALUES,
    PlannedGridCheck,
    axis_reduction,
    choose_bin_shape,
    planned_axis_groupings,
)
from qplot.tools.operation_registry import OperationExecutionError

from .heatmap_reduction import (
    finite_numeric,
    located_rows,
    mean_needs_replay,
    planned_coordinate_pages,
    planned_sql_axes,
    spatial_group,
)
from .trusted_live import (
    TrustedLiveQueryError,
    TrustedLiveResultLimitError,
    TrustedQuery,
)

SUMMARY_ROWS = 65_536
# Once an axis has exceeded the exact-cardinality budget, at most one bounded
# DISTINCT result remains. Larger intervals then amortise helper overhead
# without doubling the maximum coordinate payload of the original summaries.
LARGE_SUMMARY_ROWS = 262_144
# Aggregation returns bounded sufficient statistics, unlike the summary's
# distinct coordinates and precision replay's raw values. Larger intervals
# amortise helper/transaction overhead while retaining the reply split limit.
AGGREGATE_ROWS = 262_144
MAX_GROUPS = 32_768
# One byte per cell, base64 on the wire. Leave room in the 1 MiB request
# for both axis expressions, their thresholds and the remaining bindings.
MAX_REPLAY_MASK_BYTES = 256 * 1024
MAX_AXIS_VALUES = MAX_PLANNED_AXIS_VALUES
MAX_NUMERIC_HEATMAP_CELLS = MAX_AGGREGATED_HEATMAP_CELLS

COORDINATE_PRECISION_ERROR = (
    "Heatmap coordinate precision is insufficient. "
    "Recorded coordinates would be merged or rounded by floating-point display."
)


def coordinate_rounding_sql(x: str, y: str) -> str:
    """Test quoted numeric coordinates before grouping or converting to float.

    SQLite compares INTEGER and REAL without first rounding both to REAL.
    Check every matching sample, including interior points on a binned axis.
    """
    return f"{x} != CAST({x} AS REAL) OR {y} != CAST({y} AS REAL)"


class PlotOperationLimitError(TrustedLiveQueryError, OperationExecutionError):
    """A plot's resolution limit does not invalidate its trusted session."""


@dataclass(frozen=True)
class NumericHeatmapPlan:
    x: str
    y: str
    z: str
    full_limit: int
    max_cells: int
    ranges: tuple
    operations: bool
    # Planned (x_count, y_count) from the run's shapes, following the axes.
    planned: tuple[int, int] | None = None


@dataclass
class NumericHeatmap:
    row_count: int
    selected_count: int
    matching_count: int
    completed: bool
    axes: tuple
    grid: np.ndarray
    unique_counts: tuple
    cardinality_exact: tuple
    bounds: tuple
    watermark: int = 0
    # Planned group counts per axis, and each attempted axis's outcome.
    planned_groups: tuple = (None, None)
    planned_binning: dict | None = None
    spatial_edges: SpatialEdges = NO_SPATIAL_EDGES

    @property
    def disk_bytes(self):
        # Share the broker's bounded cache accounting with private prefixes.
        return self.grid.nbytes + sum(
            a.nbytes for a in (*self.axes, *self.spatial_edges) if a is not None
        )


def numeric_heatmap(executor, dataset, plan, watermark, completed):
    from .trusted_plot import identifier

    table = identifier(dataset.table_name)
    x, y, z = (identifier(name) for name in (plan.x, plan.y, plan.z))
    located = located_rows(x, y, z)
    range_bindings = []
    for name, limits in zip((x, y), plan.ranges, strict=True):
        if limits is not None:
            located += f' AND {name} BETWEEN ? AND ?'
            range_bindings.extend(limits)
    unique: list[set[int | float] | None] = [set(), set()]
    lower: list[int | float | None] = [None, None]
    upper: list[int | float | None] = [None, None]
    row_count = selected = matching = 0
    executor.report_progress("Scanning coordinates", 0, watermark)
    start = 0
    while start < watermark:
        executor.check_cancelled()
        active_axes = [axis for axis in range(2) if unique[axis] is not None]
        summary_rows = LARGE_SUMMARY_ROWS if len(active_axes) < 2 else SUMMARY_ROWS
        if active_axes:
            # A larger retained coordinate set must not grow a single helper
            # reply beyond the previous two-axis summary payload bound.
            summary_rows = min(summary_rows, 2 * SUMMARY_ROWS)
        stop = min(start + summary_rows, watermark)
        interval = 'id>? AND id<=?'
        where = f'{interval} AND {located}'
        bindings = (start, stop, *range_bindings)
        queries = [
            TrustedQuery(f'SELECT COUNT(*), COUNT({z}) FROM {table} WHERE {interval}', (start, stop)),
            TrustedQuery(f'SELECT COUNT(*), MIN({x}), MAX({x}), MIN({y}), MAX({y}), '
                         f'MAX({coordinate_rounding_sql(x, y)}) '
                         f'FROM {table} WHERE {where}', bindings),
        ]
        for axis in active_axes:
            name = (x, y)[axis]
            queries.append(TrustedQuery(
                f'SELECT DISTINCT {name} FROM {table} WHERE {where} LIMIT ?',
                (*bindings, MAX_AXIS_VALUES + 1),
            ))
        results = executor.query_batch(tuple(queries))
        count, count_z = results[0].rows[0]
        row_count += count
        selected += count_z
        count, *bounds, rounded = results[1].rows[0]
        if rounded:
            raise TrustedLiveQueryError(COORDINATE_PRECISION_ERROR)
        matching += count
        if count:
            for axis in range(2):
                lo, hi = bounds[2 * axis:2 * axis + 2]
                lower[axis] = lo if lower[axis] is None else min(lower[axis], lo)
                upper[axis] = hi if upper[axis] is None else max(upper[axis], hi)
        for axis, result in zip(active_axes, results[2:], strict=True):
            values = unique[axis]
            assert values is not None
            values.update(row[0] for row in result.rows)
            if len(values) > MAX_AXIS_VALUES:
                unique[axis] = None
        start = stop
        executor.report_progress("Scanning coordinates", stop, watermark)
        yield

    x_count, y_count = (len(values) if values is not None else MAX_AXIS_VALUES + 1 for values in unique)
    counts = (x_count, y_count)
    exact = (unique[0] is not None, unique[1] is not None)
    if not matching:
        return NumericHeatmap(row_count, selected, 0, completed, (np.array([]), np.array([])),
                              np.empty((0, 0)), counts, exact, tuple(zip(lower, upper, strict=True)))

    # Use the same geometry as the existing SQL heatmap renderer. Read-back
    # coordinates may be grouped to the planned shape from the distinct
    # values already retained by the scan; a saturated axis stays as before.
    xs, ys = (None if values is None else np.array(sorted(values), dtype=float) for values in unique)
    distinct = (xs, ys)
    groupings = planned_axis_groupings(
        distinct, plan.planned, observations=matching, cropped=any(limits is not None for limits in plan.ranges),
        observed_counts=counts, check_cancelled=executor.check_cancelled,
    )
    groupings, expressions = planned_sql_axes((x, y), groupings)
    check = PlannedGridCheck(groupings, distinct)
    if check.required:
        for sql, bindings in planned_coordinate_pages(table, (x, y), located, range_bindings, watermark):
            executor.check_cancelled()
            check.add_rows(executor.query(sql, bindings).rows, executor.check_cancelled)
            yield
    groupings = check.finish(matching)
    groups = (groupings[0].groups, groupings[1].groups)
    bins = choose_bin_shape(counts, max_cells=plan.max_cells, exact=exact, planned=groups)
    if bins[0] * bins[1] > MAX_NUMERIC_HEATMAP_CELLS:
        raise TrustedLiveResultLimitError(
            "The numeric heatmap exceeds its bounded aggregation memory budget. "
            f"Reduce max_heatmap_grid_cells to at most {MAX_NUMERIC_HEATMAP_CELLS:,}.")
    axes = []
    projections: list[tuple[str, tuple]] = []
    edges: list[np.ndarray | None] = [None, None]
    wide: dict[int, SpatialBins] = {}
    exact_keys = set()
    columns = (x, y)
    for axis, (name, size) in enumerate(zip(columns, bins, strict=True)):
        lo, hi = lower[axis], upper[axis]
        assert lo is not None and hi is not None
        item = axis_reduction(lo, hi, counts[axis], size, exact=exact[axis], groups=groups[axis],
                              check_cancelled=executor.check_cancelled)
        if item is None:
            centres = distinct[axis]
            assert centres is not None
            axes.append(centres)
            projections.append((name, ()))
            exact_keys.add(axis)
            continue
        axes.append(item.centres)
        if isinstance(item, SpatialBins):
            edges[axis] = item.edges
            assignment = spatial_group(name, item)
            if assignment is None:
                # Keep raw keys for exact replay and the bounded fallback.
                # Aggregation first tries a smaller tree for each interval.
                wide[axis] = item
                assignment = (name, ())
        else:
            assignment = expressions[axis]
        projections.append(assignment)
    shape = (len(axes[1]), len(axes[0]))
    sums = np.zeros(shape)
    samples = np.zeros(shape, dtype=np.int64)
    minima, maxima = np.full(shape, np.inf), np.full(shape, -np.inf)
    integers = np.zeros(shape, dtype=bool)
    fractional = np.zeros(shape, dtype=bool)

    def index(axis, value, raw_axes):
        if axis in raw_axes:
            return raw_axes[axis].index(value)
        if axis in exact_keys:
            return int(np.searchsorted(axes[axis], value))
        return int(value)

    def indices(gx, gy, raw_axes):
        return index(1, gy, raw_axes), index(0, gx, raw_axes)

    readings = f'FROM {table} WHERE id>? AND id<=? AND {located} AND {finite_numeric(z)}'
    extent = ", ".join(f"MIN({columns[i]}), MAX({columns[i]})" for i in wide)

    def source(start, stop, keys):
        (gx, xb), (gy, yb) = keys
        sql = f'SELECT {gx} AS gx, {gy} AS gy, {z} AS v {readings}'
        return sql, (*xb, *yb, start, stop, *range_bindings)

    def grouped_page(start, stop):
        """Return statistics and remaining raw axes, or None to bisect the interval."""
        keys = projections.copy()
        raw_axes = {}
        if wide:
            bounds = executor.query(f"SELECT {extent} {readings}", (start, stop, *range_bindings)).rows[0]
            yield
            executor.check_cancelled()
            if bounds[0] is None:
                return (), raw_axes
            for i, (axis, spatial) in enumerate(wide.items()):
                limits = bounds[2 * i:2 * i + 2]
                assignment = spatial_group(columns[axis], spatial, bounds=limits)
                if assignment is not None:
                    keys[axis] = assignment
                elif stop - start > MAX_GROUPS:
                    # Split sweep crossings before transferring any raw groups.
                    # Even shuffled input stops splitting at one reply of IDs.
                    return None
                else:
                    raw_axes[axis] = spatial
        sql, bindings = source(start, stop, keys)
        rows = executor.query(
            'SELECT gx, gy, TOTAL(v), COUNT(*), MIN(v), MAX(v), '
            f"MAX(typeof(v)='integer'), MAX(v != CAST(v AS INTEGER)) "
            f"FROM ({sql}) GROUP BY gx, gy LIMIT ?",
            (*bindings, MAX_GROUPS + 1),
        ).rows
        return None if len(rows) > MAX_GROUPS else (rows, raw_axes)

    # Split dense pages when necessary, keeping response size independent of
    # the configured display size and acquisition length.
    pending: list[tuple[int, int]] = []
    next_start = 0
    aggregated_extent = 0
    executor.report_progress("Building heatmap", 0, watermark, stage=2)
    while pending or next_start < watermark:
        executor.check_cancelled()
        if pending:
            start, stop = pending.pop()
        else:
            start, stop = next_start, min(next_start + AGGREGATE_ROWS, watermark)
            next_start = stop
        page = yield from grouped_page(start, stop)
        if page is None:
            middle = (start + stop) // 2
            pending.extend(((middle, stop), (start, middle)))
        else:
            rows, raw_axes = page
            for number, (gx, gy, total, count, lo, hi, integer, fraction) in enumerate(rows):
                if number % 1024 == 0:
                    executor.check_cancelled()
                key = indices(gx, gy, raw_axes)
                sums[key] = float(sums[key]) + (total if total is not None else np.nan)
                samples[key] += count
                minima[key] = min(minima[key], lo)
                maxima[key] = max(maxima[key], hi)
                integers[key] |= bool(integer)
                fractional[key] |= bool(fraction)
            aggregated_extent += stop - start
            executor.report_progress("Building heatmap", aggregated_extent, watermark, stage=2)
        yield

    with np.errstate(over='ignore', invalid='ignore'):
        risky = (samples > 0) & mean_needs_replay(
            sums, np.maximum(samples, 1), minima, maxima, integers, fractional,
        )
    totals = {tuple(key): Fraction() for key in np.argwhere(risky)}
    if totals:
        executor.report_progress("Refining numerical precision", 0, watermark, stage=2)
        # Replay original values, never averages of page averages. This keeps
        # cancellation residuals, large integers and near-overflow means.
        # Only when both SQL expressions return cell indices can SQLite
        # test the row-major mask directly. Raw coordinate keys still need
        # Python's exact or wide-axis lookup, as do oversized grids.
        mask = None
        if not exact_keys and not wide and risky.nbytes <= MAX_REPLAY_MASK_BYTES:
            mask = risky.tobytes()
        for start in range(0, watermark, MAX_GROUPS):
            executor.check_cancelled()
            sql, bindings = source(start, min(start + MAX_GROUPS, watermark), projections)
            if mask is not None:
                sql = (f"SELECT gx, gy, v FROM ({sql}) "
                       f"WHERE substr(?, 1 + gy * {shape[1]} + gx, 1) != x'00'")
                bindings = (*bindings, mask)
            for number, (gx, gy, value) in enumerate(executor.query(sql, bindings).rows):
                if number % 1024 == 0:
                    executor.check_cancelled()
                key = indices(gx, gy, wide)
                if key in totals:
                    totals[key] += Fraction(value)
            executor.report_progress("Refining numerical precision", min(start + MAX_GROUPS, watermark), watermark, stage=2)
            yield
    executor.report_progress("Finalising heatmap", stage=2)
    grid = np.full(shape, np.nan)
    np.divide(sums, samples, out=grid, where=samples > 0)
    for key, total in totals.items():
        executor.check_cancelled()
        grid[key] = float(total / int(samples[key]))
    attempted = {axis: grouping.describe() for axis, grouping in zip("xy", groupings, strict=True)
                 if grouping.attempted}
    return NumericHeatmap(row_count, selected, int(samples.sum()), completed, tuple(axes), grid,
                          counts, exact, tuple(zip(lower, upper, strict=True)),
                          planned_groups=tuple(None if g is None else g.count for g in groups),
                          planned_binning=attempted or None, spatial_edges=(edges[0], edges[1]))
