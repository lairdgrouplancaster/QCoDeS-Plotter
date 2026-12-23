"""Qt-free assignment of heatmap observations to cells and their exact means.

Plot processing and the legacy snapshot preview share these steps. Each caller
keeps its own policy: cell budgets and resolution reporting stay with the plot,
while planned-extent framing, sample density and gap display stay with the
preview. The bound SQL counterparts of the same bins and means are in
``qplot.datahandling.heatmap_reduction``.

Cells are always addressed as ``(row, column)``: rows follow Y and columns
follow X. Empty cells are NaN. Values are never interpolated here.

Planned-setpoint grouping
-------------------------
Read-back (jittered) setpoints make every recorded coordinate distinct, so an
exact pivot is sparse and striped. When a run has a planned shape and an axis
has more distinct coordinates than planned setpoints, :func:`group_planned_axis`
tries to group the sorted distinct coordinates into at most the planned count
of cells. It splits at the largest gaps between neighbouring coordinates and
accepts a split only when it is unambiguous:

- the split gaps are all more than ``PLANNED_GROUP_SEPARATION`` times every
  gap left inside a group (a clear break in the sorted gap sizes); and
- every split gap is more than ``PLANNED_GROUP_SEPARATION`` times the spread
  (largest minus smallest coordinate) of both groups beside it.

Try linear spacings and, on single-sign axes, logarithmic spacings. Prefer
the finest supported partition. A finer partition than planned can veto the
proposal. Incomplete grids can have fewer groups, complete grids must match
the plan. Require more than two distinct readings per group on average and
check that every reading lies inside its displayed cell, including the outer
edges. Each proposed centre is the mean of its distinct coordinates.

Check the original pairs with PlannedGridCheck before accepting the proposal.
A collision rejects both axes, even when a false split makes the overall
counts look correct. A plan alone cannot distinguish a change in target
between sweeps from read-back scatter.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

from qplot.datahandling.complex_data import project_complex
from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.tools.finite_means import FiniteBinMeans
from qplot.tools.heatmap_geometry import (
    MAX_AGGREGATED_HEATMAP_CELLS,
    AxisGeometry,
    bounded_grid_shape,
    spatial_axis_bins,
    spatial_singleton_width,
)

CancellationCheck = Callable[[], None]


def _not_cancelled() -> None:
    """Default for callers with no cooperative cancellation."""


@dataclass(frozen=True, slots=True)
class HeatmapGrid:
    """Cell centres, the ``(rows, columns)`` mean grid and how it was formed."""

    x: np.ndarray
    y: np.ndarray
    values: np.ndarray
    # Distinct observed X and Y coordinates, before any binning.
    source_counts: tuple[int, int]
    # True when the bounded binning policy formed the cells. An axis that
    # fits its bin count still keeps its exact coordinates.
    binned: bool


# Crossing a reader threshold must not change which setpoints are merged.
MAX_PLANNED_AXIS_VALUES = 262_144
MAX_PLANNED_GROUPS = 1_024
PLANNED_GROUP_SQL_LIMIT_REASON = "too many planned setpoints for a bounded grouping query"

PLANNED_GROUP_SEPARATION = 2.0
# Clean-split candidates examined per axis, finest first. Realistic jitter
# yields one or two; the cap bounds adversarial gap distributions.
MAX_PLANNED_GROUP_CANDIDATES = 16
# Read-back scatter is shown by repeated, differing readings of a setpoint.
# With at most this many distinct coordinates per group on average, a
# grouping cannot be told apart from genuinely distinct positions.
MIN_READINGS_PER_GROUP = 2


@dataclass(frozen=True, slots=True)
class PlannedAxisGroups:
    """Sorted distinct coordinates grouped into planned setpoints."""

    # Mean of each group's distinct coordinates; strictly increasing.
    centres: np.ndarray
    # Smallest and largest distinct coordinate in each group.
    lower: np.ndarray
    upper: np.ndarray

    @property
    def count(self) -> int:
        return int(self.centres.size)

    @property
    def thresholds(self) -> np.ndarray:
        """Split points: a coordinate above the ``i``-th belongs to a later group.

        Each lies at the middle of its split gap, so a coordinate that a
        reader decodes a few ULP differently still finds its group.
        """
        upper, lower = self.upper[:-1], self.lower[1:]
        middle = upper / 2 + lower / 2
        return np.where((middle >= upper) & (middle < lower), middle, upper)

    def indices(self, values: np.ndarray) -> np.ndarray:
        """Index the group of each coordinate."""
        return np.searchsorted(self.thresholds, values, side="left")


@dataclass(frozen=True, slots=True)
class PlannedAxisGrouping:
    """Outcome of comparing one axis's distinct coordinates with its plan."""

    planned_count: int | None
    observed_count: int
    groups: PlannedAxisGroups | None = None
    # Why an axis with more distinct coordinates than planned stays exact.
    reason: str | None = None

    @property
    def attempted(self) -> bool:
        return self.planned_count is not None and self.observed_count > self.planned_count

    def describe(self) -> dict[str, Any]:
        record: dict[str, Any] = {"planned": self.planned_count, "observed": self.observed_count}
        if self.groups is not None:
            record["groups"] = self.groups.count
        if self.reason is not None:
            record["reason"] = self.reason
        return record


def _groups(values: np.ndarray, splits: np.ndarray) -> PlannedAxisGroups:
    starts = np.concatenate(([0], splits + 1))
    ends = np.concatenate((splits, [values.size - 1]))
    lower, upper = values[starts], values[ends]
    # Keep small differences at a large common offset. For extreme finite
    # inputs even the offset sum can overflow, so scale before summation.
    def centre(start, end):
        chunk = values[start:end + 1]
        with np.errstate(over="ignore"):
            offsets = chunk - chunk[0]
        if offsets[-1] >= np.finfo(float).max / chunk.size:
            return math.fsum(chunk / chunk.size)
        return chunk[0] + math.fsum(offsets) / chunk.size

    centres = np.array([centre(start, end) for start, end in zip(starts, ends, strict=True)])
    return PlannedAxisGroups(np.clip(centres, lower, upper), lower, upper)


def _inside_cells(groups: PlannedAxisGroups, observed: int) -> bool:
    """Use the renderer's actual outer edges, including asymmetric singletons."""
    width = (spatial_singleton_width(groups.lower[0], groups.upper[0], observed)
             if groups.count == 1 else 1.0)
    try:
        edges = np.asarray(AxisGeometry(groups.centres, singleton_span=width).edges)
    except ValueError:
        return False
    return bool(np.all(edges[:-1] < groups.lower) and np.all(groups.upper < edges[1:]))


def _clean_split(scale: np.ndarray, gaps: np.ndarray, threshold: float):
    """Return split positions if splitting at every gap >= ``threshold`` is clean."""
    splits = np.flatnonzero(gaps >= threshold)
    starts = np.concatenate(([0], splits + 1))
    ends = np.concatenate((splits, [scale.size - 1]))
    spreads = scale[ends] - scale[starts]
    beside = np.maximum(spreads[:-1], spreads[1:])
    with np.errstate(over="ignore"):
        clean = gaps[splits] > PLANNED_GROUP_SEPARATION * beside
    return splits if bool(np.all(clean)) else None


def _finest_clean_split(scale, max_splits, check_cancelled, *, logarithmic=False):
    """Return the clean split of sorted ``scale`` values with the most groups.

    Only splits at the largest gaps, with a clear break before the next gap,
    are candidates. A well populated partition above ``max_splits`` vetoes
    grouping even if a coarser partition would fit the plan.
    """
    with np.errstate(over="ignore", invalid="ignore"):
        gaps = np.diff(scale)
    if max_splits < 1 or not np.all(np.isfinite(gaps)):
        return None
    # Also look beyond the metadata for contradictory clusters. A stepped
    # change can create an extra cluster without causing a cell collision.
    count = max(max_splits + 1, scale.size // (MIN_READINGS_PER_GROUP + 1))
    top = np.sort(np.partition(gaps, gaps.size - count)[gaps.size - count:])[::-1]
    with np.errstate(over="ignore"):
        breaks = np.flatnonzero(top[:-1] > PLANNED_GROUP_SEPARATION * top[1:]) + 1
    for splits_count in breaks[::-1][:MAX_PLANNED_GROUP_CANDIDATES]:
        check_cancelled()
        splits = _clean_split(scale, gaps, top[splits_count - 1])
        if splits is None:
            continue
        sizes = np.diff(np.concatenate(([0], splits + 1, [scale.size])))
        if splits.size > max_splits and np.any(sizes <= MIN_READINGS_PER_GROUP):
            continue
        # Taking logs after a crop through zero can magnify individual
        # readings into a whole sequence of spurious singleton setpoints.
        if logarithmic and np.count_nonzero(sizes == 1) > 1:
            continue
        return splits
    return None


def _clean_splits(values, max_splits, check_cancelled):
    """Return the finest clean split on a linear or, if single-signed, log scale.

    Relative read-back noise on a log-spaced sweep can exceed the smallest
    setpoint spacing at the far end of the sweep. No single absolute gap then
    separates every setpoint, but logarithmic gaps do.
    """
    found = []
    linear = _finest_clean_split(values, max_splits, check_cancelled)
    if linear is not None:
        found.append(linear)
    if values[0] > 0 or values[-1] < 0:
        check_cancelled()
        with np.errstate(divide="ignore"):
            scale = np.log(values) if values[0] > 0 else -np.log(-values)
        logarithmic = _finest_clean_split(scale, max_splits, check_cancelled, logarithmic=True)
        if logarithmic is not None:
            found.append(logarithmic)
    # More groups merge less; on a tie, prefer the linear scale.
    return max(found, key=lambda splits: splits.size, default=None)


def _too_few_readings(observed, groups):
    return (f"{observed:,} distinct coordinates are too few to show read-back scatter "
            f"in {groups:,} groups")


def group_planned_axis(
    distinct: np.ndarray,
    planned_count: int | None,
    *,
    complete: bool = False,
    check_cancelled: CancellationCheck = _not_cancelled,
) -> PlannedAxisGrouping:
    """Group sorted, distinct coordinates into at most ``planned_count`` setpoints.

    ``complete`` states that every planned observation was recorded, so the
    axis must form exactly ``planned_count`` groups. An axis that does not
    exceed its plan, or has no plan, is not grouped and has no reason.
    """
    values = np.asarray(distinct)
    observed = int(values.size)
    if planned_count is None or int(planned_count) < 1:
        return PlannedAxisGrouping(None, observed)
    planned = int(planned_count)
    if observed <= planned:
        return PlannedAxisGrouping(planned, observed)

    def fallback(reason):
        return PlannedAxisGrouping(planned, observed, reason=reason)

    if values.dtype.kind not in "fiu":
        return fallback("the coordinates are not real numbers")
    values = values.astype(float, copy=False)
    if not np.all(np.isfinite(values)):
        return fallback("some coordinates are not finite")
    check_cancelled()
    with np.errstate(over="ignore", invalid="ignore"):
        gaps = np.diff(values)
    if not np.all(np.isfinite(gaps)):
        return fallback("the coordinate range is too large to compare spacings")
    if not np.all(gaps > 0):
        raise ValueError("Planned grouping needs sorted, distinct coordinates.")
    check_cancelled()

    if planned == 1:
        # The plan has one setpoint. Refuse only if the readings themselves
        # show separate groups, or are too few to show scatter.
        if observed <= MIN_READINGS_PER_GROUP:
            return fallback(_too_few_readings(observed, 1))
        if _clean_splits(values, min(observed - 2, MAX_PLANNED_GROUP_CANDIDATES), check_cancelled) is not None:
            return fallback("the coordinates form separate groups, but one setpoint was planned")
        groups = _groups(values, np.array([], dtype=np.int64))
        if not _inside_cells(groups, observed):
            return fallback("grouped coordinates would fall outside their cells")
        return PlannedAxisGrouping(planned, observed, groups)

    splits = _clean_splits(values, min(planned - 1, observed - 2), check_cancelled)
    if splits is None:
        return fallback(f"the coordinates do not separate cleanly into at most {planned:,} groups")
    if splits.size + 1 > planned:
        return fallback("the coordinates form more separate groups than planned")
    if observed <= MIN_READINGS_PER_GROUP * (splits.size + 1):
        return fallback(_too_few_readings(observed, splits.size + 1))
    if complete and splits.size + 1 < planned:
        return fallback(
            f"the complete run forms only {splits.size + 1:,} separate groups "
            f"for {planned:,} planned setpoints")
    check_cancelled()
    groups = _groups(values, splits)
    if not _inside_cells(groups, observed):
        return fallback("grouped coordinates would fall outside their cells")
    return PlannedAxisGrouping(planned, observed, groups)


UNAVAILABLE_DISTINCT_REASON = "too many distinct coordinates to group within the bounded scan"


def planned_axis_groupings(
    unique: tuple[np.ndarray | None, np.ndarray | None],
    planned: tuple[int, int] | None,
    *,
    observations: int,
    cropped: bool = False,
    observed_counts: tuple[int, int] | None = None,
    coordinates: tuple[np.ndarray, np.ndarray] | None = None,
    check_cancelled: CancellationCheck = _not_cancelled,
) -> tuple[PlannedAxisGrouping, PlannedAxisGrouping]:
    """Group both axes against a planned ``(x_count, y_count)``.

    ``observations`` counts the gridded samples. A run with more samples than
    planned does not follow its plan, so neither axis is grouped. A cropped
    viewport is never treated as complete. A bounded reader passes ``None``
    for an axis whose distinct values it did not retain, with its distinct
    count (or lower bound) in ``observed_counts``. If ``coordinates`` is absent
    the caller must verify the proposed grid with ``PlannedGridCheck``.
    """
    fallback_counts = observed_counts or (0, 0)
    counts = tuple(
        int(values.size) if values is not None else int(fallback_counts[axis])
        for axis, values in enumerate(unique)
    )
    if planned is None:
        return PlannedAxisGrouping(None, counts[0]), PlannedAxisGrouping(None, counts[1])
    total = int(planned[0]) * int(planned[1])
    complete = not cropped and observations >= total

    def grouping(axis):
        count, observed, values = int(planned[axis]), counts[axis], unique[axis]
        if observed <= count:
            return PlannedAxisGrouping(count, observed)
        if observations > total:
            return PlannedAxisGrouping(count, observed, reason=(
                f"the run has {observations:,} samples, more than the {total:,} planned"))
        if values is None or max(counts) > MAX_PLANNED_AXIS_VALUES:
            return PlannedAxisGrouping(count, observed, reason=UNAVAILABLE_DISTINCT_REASON)
        item = group_planned_axis(values, count, complete=complete, check_cancelled=check_cancelled)
        if item.groups is not None and item.groups.count > MAX_PLANNED_GROUPS:
            return without_groups(item, PLANNED_GROUP_SQL_LIMIT_REASON)
        return item

    proposals = (grouping(0), grouping(1))
    if coordinates is None:
        return proposals
    check = PlannedGridCheck(proposals, unique)
    check.add(*coordinates, check_cancelled)
    return check.finish(observations)


def without_groups(grouping: PlannedAxisGrouping, reason: str) -> PlannedAxisGrouping:
    """Keep an axis exact when a reader cannot express its accepted groups."""
    return PlannedAxisGrouping(grouping.planned_count, grouping.observed_count, reason=reason)


def reject_planned_grid(groupings, reason):
    """Reject the whole proposal. Either dimension could explain a collision."""
    return tuple(without_groups(item, reason) if item.groups is not None else item for item in groupings)


COLLISION_REASON = "multiple observations would occupy the same planned cell"


class PlannedGridCheck:
    """Check paired observations before committing to either inferred axis.

    Mark at most one byte per candidate cell, independently of source length.
    Counting the marks once also catches collisions across pages and chunks.
    """

    def __init__(self, groupings, unique):
        self.groupings = groupings
        self.unique = unique
        self.occupied: np.ndarray | None = None
        if not any(item.groups is not None for item in groupings):
            return
        shape = tuple(item.groups.count if item.groups is not None else item.observed_count
                      for item in groupings)
        if any(item.attempted and item.groups is None for item in groupings):
            self.groupings = reject_planned_grid(groupings, "the other axis could not be resolved")
        elif math.prod(shape) > MAX_AGGREGATED_HEATMAP_CELLS or any(axis is None for axis in unique):
            self.groupings = reject_planned_grid(groupings, "too many cells to check the proposed grid")
        else:
            self.occupied = np.zeros(shape, dtype=bool)

    @property
    def required(self) -> bool:
        return self.occupied is not None

    def add_rows(self, rows, check_cancelled):
        if rows:
            x, y = np.asarray(rows, dtype=float).T
            self.add(x, y, check_cancelled)

    def add(self, x, y, check_cancelled):
        if self.occupied is None:
            return
        for start in range(0, x.size, 32_768):
            check_cancelled()
            indices = []
            for values, item, axis in zip((x, y), self.groupings, self.unique, strict=True):
                chunk = values[start:start + 32_768]
                indices.append(item.groups.indices(chunk) if item.groups is not None
                               else exact_axis_indices(chunk, axis))
            self.occupied[tuple(indices)] = True

    def finish(self, observations) -> tuple[PlannedAxisGrouping, PlannedAxisGrouping]:
        if self.occupied is not None and np.count_nonzero(self.occupied) != observations:
            return reject_planned_grid(self.groupings, COLLISION_REASON)
        return self.groupings


def choose_bin_shape(
    unique_counts: tuple[int, int],
    *,
    max_cells: int,
    exact: tuple[bool, bool] = (True, True),
    planned: tuple[PlannedAxisGroups | None, PlannedAxisGroups | None] | None = None,
) -> tuple[int, int]:
    """Return ``(x_bins, y_bins)`` fitting ``max_cells`` without clipping the aspect ratio.

    ``unique_counts`` are the distinct observed X and Y coordinates. ``exact``
    marks counts that are known exactly rather than lower bounds from a
    saturated streaming set. ``planned`` holds each axis's accepted planned
    grouping, if any; a grouped axis counts its groups instead of its
    distinct read-back coordinates.
    """
    counts = list(unique_counts)
    flags = list(exact)
    for axis, groups in enumerate(planned or (None, None)):
        if groups is not None:
            counts[axis] = groups.count
            flags[axis] = True
    return bounded_grid_shape(counts[0], counts[1], max_cells=max_cells, exact=tuple(flags))


def exact_axis_indices(values: np.ndarray, unique_values: np.ndarray) -> np.ndarray:
    """Index each sample among the sorted, distinct coordinates that contain it."""
    return np.searchsorted(unique_values, values)


def spatial_bin_indices(
    values: np.ndarray,
    bounds: tuple[float, float],
    source_count: int,
    bin_count: int,
    *,
    check_cancelled: CancellationCheck = _not_cancelled,
) -> tuple[np.ndarray, np.ndarray]:
    """Assign samples to spatial bins with the same edges as grouped SQL.

    ``bounds`` are the outer observed coordinates, which are the outer cell
    centres. Returns the bin centres and each sample's bin index.
    """
    check_cancelled()
    lower, upper = bounds
    bins = spatial_axis_bins(lower, upper, source_count, bin_count)
    check_cancelled()
    indices = bins.indices(values)
    check_cancelled()
    return bins.centres, indices


def axis_cell_indices(
    values: np.ndarray,
    unique_values: np.ndarray,
    bin_count: int,
    *,
    groups: PlannedAxisGroups | None = None,
    check_cancelled: CancellationCheck = _not_cancelled,
) -> tuple[np.ndarray, np.ndarray]:
    """Keep an axis exact unless its own cardinality needs binning.

    A planned grouping gives each group its own cell when the bins allow;
    otherwise its group count, not its read-back count, sets the spatial bins.
    """
    check_cancelled()
    if groups is not None:
        if groups.count <= bin_count:
            indices = groups.indices(values)
            check_cancelled()
            return groups.centres, indices
        bounds = float(unique_values[0]), float(unique_values[-1])
        return spatial_bin_indices(
            values, bounds, groups.count, bin_count, check_cancelled=check_cancelled,
        )
    if unique_values.size <= bin_count:
        indices = exact_axis_indices(values, unique_values)
        check_cancelled()
        return unique_values, indices

    # A viewport filters the observations. Its limits need not be recorded
    # setpoints. Use the observed extent, as on streamed and SQL paths.
    bounds = float(unique_values[0]), float(unique_values[-1])
    return spatial_bin_indices(
        values, bounds, unique_values.size, bin_count, check_cancelled=check_cancelled,
    )


class BinMeans(Protocol):
    """Bounded per-cell accumulators with an optional exact second pass."""

    @property
    def counts(self) -> np.ndarray: ...

    def add(self, indices: Any, values: Any) -> None: ...

    def begin_exact_replay(self) -> bool: ...

    def replay(self, indices: Any, values: Any) -> None: ...

    def means(self) -> np.ndarray: ...


class _ComplexBinMeans:
    """Reduce paired finite samples coherently before applying the display mode."""

    def __init__(self, shape, check_cancelled, mode, dtype):
        # Narrowing both components of a tiny diagonal to zero would rotate
        # its phase. Keep extended arrays wide until after projection.
        self.dtype = np.result_type(dtype, np.complex128)
        component = self.dtype.type(0).real.dtype
        self.real = FiniteBinMeans(shape, check_cancelled, dtype=component)
        self.imag = FiniteBinMeans(shape, check_cancelled, dtype=component)
        self.mode = mode

    @property
    def counts(self):
        return self.real.counts

    def add(self, indices, values):
        self.real.add(indices, values.real)
        self.imag.add(indices, values.imag)

    def begin_exact_replay(self):
        # Both components must reset their promoted bins before either replays.
        real = self.real.begin_exact_replay()
        imag = self.imag.begin_exact_replay()
        return real or imag

    def replay(self, indices, values):
        self.real.replay(indices, values.real)
        self.imag.replay(indices, values.imag)

    def means(self):
        values = self.real.means().astype(self.dtype)
        values.imag = self.imag.means()
        return project_complex(values, self.mode)


def bin_means(
    shape,
    dtype: np.dtype,
    *,
    check_cancelled: CancellationCheck = _not_cancelled,
    complex_mode: str = "magnitude",
) -> BinMeans:
    """Return bounded per-cell accumulators for samples of ``dtype``.

    Complex samples are averaged as pairs and projected with ``complex_mode``
    only after their means are formed.
    """
    if dtype.kind == "c":
        return _ComplexBinMeans(shape, check_cancelled, complex_mode, dtype)
    return FiniteBinMeans(shape, check_cancelled)


def _reduce_means(shape, indices, values, *, check_cancelled, chunk_size, complex_mode):
    """Accumulate in chunks, then replay the original samples of risky cells exactly."""
    means = bin_means(shape, values.dtype, check_cancelled=check_cancelled, complex_mode=complex_mode)
    step = max(1, values.size if chunk_size is None else int(chunk_size))
    for start in range(0, values.size, step):
        check_cancelled()
        stop = start + step
        means.add(tuple(index[start:stop] for index in indices), values[start:stop])

    # Without chunking, every risky bin is identified before the first
    # addition, so there is no earlier rounded history to replay. A chunked
    # caller always gets the replay pass, which is also a cancellation point.
    if chunk_size is not None and means.begin_exact_replay():
        for start in range(0, values.size, step):
            check_cancelled()
            stop = start + step
            means.replay(tuple(index[start:stop] for index in indices), values[start:stop])

    check_cancelled()
    return means.means()


def finite_samples(
    first: np.ndarray, second: np.ndarray, values: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Select contributors after locating cells, keeping complex pairs intact."""
    finite = numeric_isfinite(values)
    if finite.all():
        return first, second, values
    return first[finite], second[finite], values[finite]


def mean_grid(
    shape: tuple[int, int],
    rows: np.ndarray,
    columns: np.ndarray,
    values: np.ndarray,
    *,
    check_cancelled: CancellationCheck = _not_cancelled,
    chunk_size: int | None = None,
    complex_mode: str = "magnitude",
    occupied_only: bool = False,
) -> np.ndarray:
    """Average the values assigned to each ``(row, column)`` cell; empty cells are NaN.

    ``chunk_size`` bounds the work between cancellation checks. Cells whose
    rounded sum could be inexact are summed exactly; when chunked, they are
    recomputed from the original samples in a second pass. ``None`` reduces
    in one pass, which needs no replay. Integer and object values keep their
    exact means either way.

    ``occupied_only`` allocates accumulators only for visited cells and places
    singly visited cells directly. It suits sparse real-valued grids that are
    reduced in one chunk; it returns a float grid, so it rejects complex and
    object values rather than casting them.
    """
    rows, columns, values = finite_samples(rows, columns, np.asarray(values))
    if occupied_only and values.dtype.kind in "cO":
        raise TypeError(f"An occupied-only mean grid needs real numeric values, not {values.dtype}.")
    options = {"check_cancelled": check_cancelled, "chunk_size": chunk_size, "complex_mode": complex_mode}
    if not occupied_only:
        return _reduce_means(shape, (rows, columns), values, **options)

    grid = np.full(shape, np.nan)
    indices = np.ravel_multi_index((rows, columns), shape)
    occupied, targets = np.unique(indices, return_inverse=True)
    if occupied.size == values.size:
        grid.ravel()[indices] = values
    else:
        grid.ravel()[occupied] = _reduce_means((occupied.size,), (targets,), values, **options)
    return grid


def unique_coordinate_grid(
    x: np.ndarray,
    y: np.ndarray,
    values: np.ndarray,
    *,
    unique: tuple[np.ndarray, np.ndarray] | None = None,
    check_cancelled: CancellationCheck = _not_cancelled,
    chunk_size: int | None = None,
    complex_mode: str = "magnitude",
    occupied_only: bool = False,
) -> HeatmapGrid:
    """Give every distinct X and Y coordinate its own column and row.

    ``unique`` supplies already computed sorted, distinct coordinates.
    Repeated coordinate pairs are averaged; unvisited pairs are NaN.
    """
    if unique is None:
        check_cancelled()
        unique = np.unique(x), np.unique(y)
    unique_x, unique_y = unique
    check_cancelled()
    columns = exact_axis_indices(x, unique_x)
    check_cancelled()
    rows = exact_axis_indices(y, unique_y)
    grid = mean_grid(
        (unique_y.size, unique_x.size), rows, columns, values,
        check_cancelled=check_cancelled, chunk_size=chunk_size,
        complex_mode=complex_mode, occupied_only=occupied_only,
    )
    return HeatmapGrid(unique_x, unique_y, grid, (int(unique_x.size), int(unique_y.size)), False)


def binned_grid(
    x: np.ndarray,
    y: np.ndarray,
    values: np.ndarray,
    bins: tuple[int, int],
    *,
    unique: tuple[np.ndarray, np.ndarray],
    planned: tuple[PlannedAxisGroups | None, PlannedAxisGroups | None] | None = None,
    check_cancelled: CancellationCheck = _not_cancelled,
    chunk_size: int | None = None,
    complex_mode: str = "magnitude",
) -> HeatmapGrid:
    """Average samples into at most ``bins = (x_bins, y_bins)`` cells.

    Choose ``bins`` with :func:`choose_bin_shape`. ``unique`` holds the sorted,
    distinct observed coordinates. An axis whose distinct count fits its bin
    count keeps those exact coordinates; an axis with a ``planned`` grouping
    uses its groups; any other axis uses spatial bins.
    """
    check_cancelled()
    unique_x, unique_y = unique
    x_bins, y_bins = bins
    x_groups, y_groups = planned or (None, None)
    x_centres, columns = axis_cell_indices(
        x, unique_x, x_bins, groups=x_groups, check_cancelled=check_cancelled)
    y_centres, rows = axis_cell_indices(
        y, unique_y, y_bins, groups=y_groups, check_cancelled=check_cancelled)
    check_cancelled()
    grid = mean_grid(
        (y_centres.size, x_centres.size), rows, columns, values,
        check_cancelled=check_cancelled, chunk_size=chunk_size, complex_mode=complex_mode,
    )
    return HeatmapGrid(x_centres, y_centres, grid, (int(unique_x.size), int(unique_y.size)), True)
