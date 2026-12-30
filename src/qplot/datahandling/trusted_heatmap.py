"""Bounded numeric heatmap reduction before transferring acquisition rows.

Every source query covers a finite primary-key interval of one fixed prefix.
Only axis values and spatial sufficient statistics cross the helper boundary.
"""

import sys
from dataclasses import dataclass
from fractions import Fraction
from functools import cached_property

import numpy as np

from qplot.tools.finite_means import finish_cell_means
from qplot.tools.heatmap_geometry import (
    MAX_AGGREGATED_HEATMAP_CELLS,
    NO_SPATIAL_EDGES,
    SpatialBins,
    SpatialEdges,
    coordinate_precision_message,
)
from qplot.tools.heatmap_gridding import (
    MAX_PLANNED_AXIS_VALUES,
    CellMembership,
    PlannedGridCheck,
    SpatialOrigins,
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
    spatial_origins,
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
# Keep four extrema per page for at most a billion consecutive IDs. Sparse
# IDs and longer captures must not turn the watermark into a memory budget.
MAX_RETAINED_PAGES = 4096
MAX_GROUPS = 32_768
# One byte per cell, base64 on the wire. Leave room in the 1 MiB request
# for both axis expressions, their thresholds and the remaining bindings.
MAX_REPLAY_MASK_BYTES = 256 * 1024
MAX_AXIS_VALUES = MAX_PLANNED_AXIS_VALUES
MAX_NUMERIC_HEATMAP_CELLS = MAX_AGGREGATED_HEATMAP_CELLS

COORDINATE_PRECISION_ERROR = coordinate_precision_message()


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
    membership: CellMembership | None = None

    @cached_property
    def disk_bytes(self) -> int:
        """Charge captured arrays and every retained scalar to the prefix cache.

        The immutable capture owns only numbers, including Decimal means.
        Charging a shared scalar once per reference errs on the safe side.
        """
        objects = sum(map(sys.getsizeof, self.grid.flat)) if self.grid.dtype.hasobject else 0
        return objects + self.grid.nbytes + sum(
            a.nbytes for a in (*self.axes, *self.spatial_edges) if a is not None
        )


@dataclass(slots=True)
class _CoordinateSummary:
    """The union of located bounds, possibly wider than the readings used."""

    bounds: tuple | None = None
    all_located: bool = True

    def include(self, bounds: tuple | None, all_located: bool) -> None:
        self.all_located &= all_located
        if self.bounds is None:
            self.bounds = bounds
        elif bounds is not None:
            self.bounds = tuple(
                (min(lo, other_lo), max(hi, other_hi))
                for (lo, hi), (other_lo, other_hi) in zip(self.bounds, bounds, strict=True)
            )


def _coordinate_batch(executor, queries: dict[str | int, TrustedQuery]) -> dict[str | int, tuple]:
    """Keep each summary or distinct axis with its rows across optional scans."""
    results = executor.query_batch(tuple(queries.values()))
    return {key: result.rows for key, result in zip(queries, results, strict=True)}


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
    coordinates = _CoordinateSummary()
    pages: dict[int, _CoordinateSummary] = {}
    previous = None
    repeated_setting = False
    expect_gaps = bool(range_bindings)
    row_count = selected = matching = 0
    executor.report_progress("Scanning coordinates", 0, watermark, reducing_heatmap=True)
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
        queries: dict[str | int, TrustedQuery] = {
            "bounds": TrustedQuery(f'SELECT COUNT(*), MIN({x}), MAX({x}), MIN({y}), MAX({y}) '
                                   f'FROM {table} WHERE {where}', bindings),
        }
        count_query = TrustedQuery(f'SELECT COUNT(*), COUNT({z}) FROM {table} WHERE {interval}', (start, stop))
        if expect_gaps:
            queries["counts"] = count_query
        distinct_queries = {
            axis: TrustedQuery(f'SELECT DISTINCT {(x, y)[axis]} FROM {table} WHERE {where} LIMIT ?',
                               (*bindings, MAX_AXIS_VALUES + 1))
            for axis in active_axes
        }
        # A constant companion axis lets us defer its DISTINCT query.
        setting = None
        if len(active_axes) == 1 and previous is not None:
            lo, hi = previous[active_axes[0]]
            if lo == hi:
                setting = lo
        if setting is None:
            queries.update(distinct_queries)

        # After two full intervals at the same setting, ask SQLite to test
        # that exact value instead of tracking two more extrema per reading.
        # Only a full ID span proves the restriction dropped nothing.
        summary = None
        results = {}
        if repeated_setting and setting is not None:
            axis = active_axes[0]
            fixed, varying = (x, y)[axis], (y, x)[axis]
            count, lo, hi = executor.query(
                f'SELECT COUNT(*), MIN({varying}), MAX({varying}) FROM {table} '
                f'WHERE {fixed}=? AND {where}', (setting, *bindings),
            ).rows[0]
            if count == stop - start:
                summary = (count, setting, setting, lo, hi) if axis == 0 else (count, lo, hi, setting, setting)
            else:
                yield
                executor.check_cancelled()
        if summary is None:
            results = _coordinate_batch(executor, queries)
            summary = results["bounds"][0]
        count, xlo, xhi, ylo, yhi = summary
        # One row per integer primary key is the maximum. If every ID
        # located a reading, every row exists and has a non-NULL signal.
        dense = count == stop - start
        extrema = ((xlo, xhi), (ylo, yhi))
        repeated_setting = (setting is not None and not range_bindings and not expect_gaps
                            and dense and extrema[active_axes[0]] == (setting, setting))
        previous = extrema if count else None
        checks: dict[str | int, TrustedQuery] = {}
        expect_gaps = not dense
        if expect_gaps and "counts" not in results:
            checks["counts"] = count_query
        # Binary64 represents every integer in [-2**53, 2**53]. Outside
        # that range even exact extrema can conceal an inexact interior.
        if count and max(map(abs, (xlo, xhi, ylo, yhi))) > 2**53:
            checks["rounded"] = TrustedQuery(
                f'SELECT 1 FROM {table} WHERE {where} AND ({coordinate_rounding_sql(x, y)}) LIMIT 1',
                bindings,
            )
        if setting is not None and previous is not None:
            lo, hi = previous[active_axes[0]]
            if lo != hi:
                checks.update(distinct_queries)
        if checks:
            yield
            executor.check_cancelled()
            results.update(_coordinate_batch(executor, checks))
        if results.get("rounded"):
            raise TrustedLiveQueryError(COORDINATE_PRECISION_ERROR)
        physical, count_z = results["counts"][0] if expect_gaps else (count, count)
        row_count += physical
        selected += count_z
        matching += count
        coordinates.include(previous, physical == count)
        # Summary sizes adapt independently of the aggregation pages. Include
        # a crossing interval in both pages so neither extent can be too small.
        for page in range(start // AGGREGATE_ROWS, min((stop - 1) // AGGREGATE_ROWS + 1, MAX_RETAINED_PAGES)):
            pages.setdefault(page, _CoordinateSummary()).include(previous, physical == count)
        for axis in active_axes:
            values = unique[axis]
            assert values is not None
            if axis in results:
                values.update(row[0] for row in results[axis])
            elif previous is not None:
                values.add(previous[axis][0])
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
                              np.empty((0, 0)), counts, exact, ((None, None), (None, None)))
    bounds = coordinates.bounds
    assert bounds is not None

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
        lo, hi = bounds[axis]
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
    origins = SpatialOrigins(shape, (edges[0], edges[1]))
    raw_positions, group_positions = spatial_origins(columns, edges)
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

    finite = f'FROM {table} WHERE id>? AND id<=? AND {finite_numeric(z)}'
    readings = f'{finite} AND {located}'
    extent = ", ".join(f"MIN({columns[i]}), MAX({columns[i]})" for i in wide)

    def source(start, stop, keys, *, all_located=False, positions=""):
        (gx, xb), (gy, yb) = keys
        sql = f'SELECT {gx} AS gx, {gy} AS gy, {z} AS v{positions} {finite if all_located else readings}'
        return sql, (*xb, *yb, start, stop, *(() if all_located else range_bindings))

    def grouped_page(start, stop, radix):
        """Return statistics and remaining raw axes, or None to bisect the interval."""
        keys = projections.copy()
        raw_axes = {}
        summary = pages.get(start // AGGREGATE_ROWS)
        group_by = "gx, gy"
        need_probe = bool(wide)
        if summary is not None:
            if summary.bounds is None:
                return (), raw_axes
            for axis, spatial in wide.items():
                assignment = spatial_group(columns[axis], spatial, bounds=summary.bounds[axis])
                if assignment is None:
                    # A sweep crossing or invalid signal may widen the bounds.
                    # Try the original finite extent before deciding to split.
                    break
                keys[axis] = assignment
            else:
                need_probe = False
            # A constant exact setpoint need not be sorted with every sample.
            for axis in exact_keys:
                lo, hi = summary.bounds[axis]
                if lo == hi:
                    keys[axis] = ("?", (lo,))
                    group_by = "gy" if axis == 0 else "gx"
                    break
        if need_probe:
            limits = executor.query(f"SELECT {extent} {readings}", (start, stop, *range_bindings)).rows[0]
            yield
            executor.check_cancelled()
            if limits[0] is None:
                return (), raw_axes
            for i, (axis, spatial) in enumerate(wide.items()):
                assignment = spatial_group(columns[axis], spatial, bounds=limits[2 * i:2 * i + 2])
                if assignment is not None:
                    keys[axis] = assignment
                elif stop - start > MAX_GROUPS:
                    # Split sweep crossings before transferring any raw groups.
                    # Even shuffled input stops splitting at one reply of IDs.
                    return None
                else:
                    raw_axes[axis] = spatial
        sql, bindings = source(start, stop, keys, all_located=summary is not None and summary.all_located,
                               positions=raw_positions)
        rows = executor.query(
            'SELECT gx, gy, TOTAL(v), COUNT(*), MIN(v), MAX(v), '
            "SUM(CASE WHEN v != CAST(v AS INTEGER) THEN ? ELSE typeof(v)='integer' END) AS precision_counts "
            f"{group_positions} FROM ({sql}) GROUP BY {group_by} LIMIT ?",
            (radix, *bindings, MAX_GROUPS + 1),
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
        # One reading per ID at most. A fractional reading adds the radix,
        # an INTEGER adds one and an integral REAL within range adds zero.
        # The integer count cannot carry into the fractional count.
        span = stop - start
        radix = span + 1
        if span * radix >= 2**63:
            raise TrustedLiveResultLimitError(
                "Heatmap precision counts could exceed SQLite's signed 64-bit integer range.")
        page = yield from grouped_page(start, stop, radix)
        if page is None:
            middle = (start + stop) // 2
            pending.extend(((middle, stop), (start, middle)))
        else:
            rows, raw_axes = page
            for number, (gx, gy, total, count, lo, hi, precision_counts, *positions) in enumerate(rows):
                if number % 1024 == 0:
                    executor.check_cancelled()
                fraction, integer = divmod(precision_counts, radix)
                key = indices(gx, gy, raw_axes)
                if positions:
                    origins.add_group(key, positions)
                sums[key] = float(sums[key]) + (total if total is not None else np.nan)
                samples[key] += count
                minima[key] = min(minima[key], lo)
                maxima[key] = max(maxima[key], hi)
                integers[key] |= bool(integer)
                fractional[key] |= bool(fraction)
            aggregated_extent += span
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
    minima[minima != maxima] = np.nan
    grid = finish_cell_means(sums, samples, minima, totals, risky, integers, executor.check_cancelled)
    attempted = {axis: grouping.describe() for axis, grouping in zip("xy", groupings, strict=True)
                 if grouping.attempted}
    return NumericHeatmap(row_count, selected, int(samples.sum()), completed, tuple(axes), grid,
                          counts, exact, bounds,
                          planned_groups=tuple(None if g is None else g.count for g in groups),
                          planned_binning=attempted or None, spatial_edges=(edges[0], edges[1]),
                          membership=origins.membership(samples))
