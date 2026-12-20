"""Qt-free assignment of heatmap observations to cells and their exact means.

Plot processing and the legacy snapshot preview share these steps. Each caller
keeps its own policy: cell budgets and resolution reporting stay with the plot,
while planned-extent framing, sample density and gap display stay with the
preview. The bound SQL counterparts of the same bins and means are in
``qplot.datahandling.heatmap_reduction``.

Cells are always addressed as ``(row, column)``: rows follow Y and columns
follow X. Empty cells are NaN. Values are never interpolated here.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

from qplot.datahandling.complex_data import project_complex
from qplot.tools.finite_means import FiniteBinMeans
from qplot.tools.heatmap_geometry import bounded_grid_shape, spatial_axis_bins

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


def choose_bin_shape(
    unique_counts: tuple[int, int],
    *,
    max_cells: int,
    exact: tuple[bool, bool] = (True, True),
) -> tuple[int, int]:
    """Return ``(x_bins, y_bins)`` fitting ``max_cells`` without clipping the aspect ratio.

    ``unique_counts`` are the distinct observed X and Y coordinates. ``exact``
    marks counts that are known exactly rather than lower bounds from a
    saturated streaming set.

    Extension point: a later change may add a keyword-only ``planned`` shape
    here, so that read-back (jittered) coordinates are binned to the planned
    acquisition grid. Every current caller passes keywords, so adding it will
    not change them.
    """
    x_count, y_count = unique_counts
    return bounded_grid_shape(x_count, y_count, max_cells=max_cells, exact=exact)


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
    check_cancelled: CancellationCheck = _not_cancelled,
) -> tuple[np.ndarray, np.ndarray]:
    """Keep an axis exact unless its own cardinality needs binning."""
    check_cancelled()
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
    values = np.asarray(values)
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
    check_cancelled: CancellationCheck = _not_cancelled,
    chunk_size: int | None = None,
    complex_mode: str = "magnitude",
) -> HeatmapGrid:
    """Average samples into at most ``bins = (x_bins, y_bins)`` cells.

    Choose ``bins`` with :func:`choose_bin_shape`. ``unique`` holds the sorted,
    distinct observed coordinates. An axis whose distinct count fits its bin
    count keeps those exact coordinates; any other axis uses spatial bins.
    """
    check_cancelled()
    unique_x, unique_y = unique
    x_bins, y_bins = bins
    x_centres, columns = axis_cell_indices(x, unique_x, x_bins, check_cancelled=check_cancelled)
    y_centres, rows = axis_cell_indices(y, unique_y, y_bins, check_cancelled=check_cancelled)
    check_cancelled()
    grid = mean_grid(
        (y_centres.size, x_centres.size), rows, columns, values,
        check_cancelled=check_cancelled, chunk_size=chunk_size, complex_mode=complex_mode,
    )
    return HeatmapGrid(x_centres, y_centres, grid, (int(unique_x.size), int(unique_y.size)), True)
