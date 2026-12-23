"""Qt-free snapshot thumbnail grids, axis framing and reduction budgets."""

from collections.abc import Callable
from typing import NamedTuple

import numpy as np

from qplot.tools.heatmap_gridding import (
    axis_cell_indices,
    exact_axis_indices,
    mean_grid,
    planned_axis_groupings,
    unique_coordinate_grid,
)
from qplot.tools.preview_raster import (
    planned_axis_frame,
    preview_values,
    relative_preview_signal,
    sweep_direction,
)

MAX_PREVIEW_ROWS = 50_000
MAX_PREVIEW_GRID_CELLS = 250_000
PREVIEW_SAMPLES_PER_CELL = 4

Shape = tuple[int, int]


class PreviewGrid(NamedTuple):
    """Cell centres when known, and a matrix in ascending (row, column) order."""

    x: np.ndarray | None
    y: np.ndarray | None
    values: np.ndarray


def sampled_grid(
    x: np.ndarray, y: np.ndarray, z: np.ndarray, *, size: int, grid_shape: Shape | None,
    check_cancelled: Callable[[], None] = lambda: None,
) -> PreviewGrid | None:
    """Reduce located samples using the planned, unique or density-binned grid."""
    x = preview_values(x)
    y = preview_values(y)
    z = preview_values(z)
    located = np.isfinite(x) & np.isfinite(y)
    if not np.any(located & np.isfinite(z)):
        return None

    # Every located row places its coordinates and sweep direction, so a row
    # whose readings are all non-finite keeps its place and stays missing.
    # Only the means need finite readings; the others become NaN.
    x = x[located]
    y = y[located]
    z = z[located]
    measured = np.isfinite(z)
    z = np.where(measured, z, np.nan)
    z[measured] = relative_preview_signal(z[measured])

    cells = _fixed_heatmap_grid(
        x,
        y,
        z,
        grid_shape,
        max_cells=MAX_PREVIEW_GRID_CELLS,
        check_cancelled=check_cancelled,
        )
    if cells is None:
        cells = _unique_axis_heatmap_grid(
            x,
            y,
            z,
            max_cells=MAX_PREVIEW_GRID_CELLS,
            check_cancelled=check_cancelled,
            )
    if cells is None:
        cells = _binned_preview_grid(x, y, z, size=size, grid_shape=grid_shape, check_cancelled=check_cancelled)

    return PreviewGrid(*cells)


def row_limit(grid_shape: Shape | None) -> int:
    shape = normalise_grid_shape(grid_shape)
    if shape is None:
        return MAX_PREVIEW_ROWS

    rows, columns = shape
    grid_cells = rows * columns
    if grid_cells <= MAX_PREVIEW_GRID_CELLS:
        return max(MAX_PREVIEW_ROWS, grid_cells)

    return MAX_PREVIEW_ROWS


def spatial_grid_shapes(
        grid_shape: Shape | None,
        *,
        observed_rows: int,
        observed_columns: int,
        size: int,
        directions: tuple[int, int],
        ) -> tuple[tuple[Shape, Shape], Shape]:
    """Return the displayed and aggregated shapes and the aggregate's offset.

    ``directions`` are the (row, column) sweep directions; they only matter
    for an axis that has not yet covered its planned extent.
    """
    max_cells = min(MAX_PREVIEW_ROWS, max(1, int(size) * int(size)))
    observed_shape = (int(observed_rows), int(observed_columns))
    shape = normalise_grid_shape(grid_shape)
    if shape is None:
        target_shape = _preview_bin_shape(
            observed_shape,
            size,
            max_cells=max_cells,
            )
        return (target_shape, target_shape), (0, 0)

    full_shape = _preview_bin_shape(shape, size, max_cells=max_cells)
    aggregate_shape = (
        _covered_preview_bin_count(observed_rows, shape[0], full_shape[0]),
        _covered_preview_bin_count(observed_columns, shape[1], full_shape[1]),
        )
    row, column = [
        planned_axis_frame(covered, target, direction)
        for covered, target, direction in zip(aggregate_shape, full_shape, directions, strict=True)
    ]
    return ((row.length, column.length), aggregate_shape), (row.offset, column.offset)


def _covered_preview_bin_count(observed_count, planned_count, target_count):
    observed_count = max(1, int(observed_count))
    planned_count = max(1, int(planned_count))
    target_count = max(1, int(target_count))
    covered = (
        observed_count * target_count + planned_count - 1
        ) // planned_count
    return min(target_count, max(1, covered))


def _measured_mean_grid(shape, rows, columns, z, check_cancelled):
    """Average the finite readings per cell; cells with none stay NaN."""
    measured = np.isfinite(z)
    return mean_grid(
        shape, rows[measured], columns[measured], z[measured],
        check_cancelled=check_cancelled, occupied_only=True,
    )


def _fixed_heatmap_grid(x, y, z, grid_shape, max_cells=None, *, check_cancelled=lambda: None):
    shape = normalise_grid_shape(grid_shape)
    if shape is None or (max_cells is not None and shape[0] * shape[1] > max_cells):
        return None
    xs, ys = np.unique(x), np.unique(y)
    x_cells, y_cells = (xs, exact_axis_indices(x, xs)), (ys, exact_axis_indices(y, ys))
    if xs.size > shape[1] or ys.size > shape[0]:
        # Read-back coordinates can exceed the plan. Group them to the planned
        # setpoints as the plot does; anything else cannot be placed in
        # acquisition order, so leave it to the unique or binned grid.
        groupings = planned_axis_groupings(
            (xs, ys), (shape[1], shape[0]), observations=int(x.size), coordinates=(x, y),
            check_cancelled=check_cancelled,
        )
        if any(grouping.attempted and grouping.groups is None for grouping in groupings):
            return None
        x_groups, y_groups = groupings[0].groups, groupings[1].groups
        if x_groups is not None:
            x_cells = (x_groups.centres, x_groups.indices(x))
        if y_groups is not None:
            y_cells = (y_groups.centres, y_groups.indices(y))
    (x_centres, column_index), (y_centres, row_index) = x_cells, y_cells
    # Unmeasured planned cells are reserved at the end each sweep has not
    # reached yet; with an unknown direction, only the acquired extent shows.
    rows = planned_axis_frame(y_centres.size, shape[0], sweep_direction(row_index))
    columns = planned_axis_frame(x_centres.size, shape[1], sweep_direction(column_index))
    grid = _measured_mean_grid(
        (rows.length, columns.length),
        row_index + rows.offset,
        column_index + columns.offset,
        z, check_cancelled,
    )
    # Unmeasured planned cells have no coordinates yet; such an axis is
    # drawn in index order.
    return (
        x_centres if columns.length == x_centres.size else None,
        y_centres if rows.length == y_centres.size else None,
        grid,
    )


def _unique_axis_heatmap_grid(x, y, z, max_cells, *, check_cancelled=lambda: None):
    xs, ys = np.unique(x), np.unique(y)
    if not xs.size or not ys.size or xs.size * ys.size > max_cells:
        return None
    # The axes include located rows without a reading; their cells stay NaN.
    measured = np.isfinite(z)
    grid = unique_coordinate_grid(
        x[measured], y[measured], z[measured], unique=(xs, ys),
        check_cancelled=check_cancelled, occupied_only=True,
    )
    return grid.x, grid.y, grid.values


def _binned_preview_grid(x, y, z, size, grid_shape=None, *, check_cancelled=lambda: None):
    """Bin by sample density; return the cell centres and the mean grid.

    As in the plot, an axis whose distinct coordinates fit its bins keeps
    them exactly, so sparse bins cannot leave empty stripes between measured
    rows. Empty bins stay missing: a preview never invents values.
    """
    measured = int(np.count_nonzero(np.isfinite(z)))
    rows, columns = _preview_bin_shape(
        grid_shape, size, max_cells=max(1, measured // PREVIEW_SAMPLES_PER_CELL),
    )
    x_centres, column_index = axis_cell_indices(x, np.unique(x), columns, check_cancelled=check_cancelled)
    y_centres, row_index = axis_cell_indices(y, np.unique(y), rows, check_cancelled=check_cancelled)
    grid = _measured_mean_grid(
        (y_centres.size, x_centres.size), row_index, column_index, z, check_cancelled,
    )
    return x_centres, y_centres, grid


def _preview_bin_shape(grid_shape, size, max_cells):
    size = max(1, int(size))
    max_cells = max(1, min(int(max_cells), size * size))
    shape = normalise_grid_shape(grid_shape)
    if shape is None:
        rows = size
        columns = size
    else:
        rows, columns = shape

    rows = max(1, min(int(rows), size))
    columns = max(1, min(int(columns), size))
    if rows * columns > max_cells:
        scale = np.sqrt(max_cells / (rows * columns))
        rows = max(1, int(rows * scale))
        columns = max(1, int(columns * scale))

    while rows * columns > max_cells:
        if rows >= columns and rows > 1:
            rows -= 1
        elif columns > 1:
            columns -= 1
        else:
            break

    return rows, columns


def normalise_grid_shape(grid_shape) -> Shape | None:
    if grid_shape is None:
        return None

    try:
        if len(grid_shape) < 2:
            return None
    except TypeError:
        return None

    try:
        rows = int(grid_shape[0])
        columns = int(grid_shape[1])
    except (TypeError, ValueError):
        return None

    if rows <= 0 or columns <= 0:
        return None
    return rows, columns
