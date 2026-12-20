"""Heatmap preview semantics: previews never invent values.

Missing, non-finite and not-yet-measured cells keep the neutral missing colour
in the legacy snapshot preview (small and SQL paths) and in the provisional
thumbnail drawn from an open plot.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from PyQt6 import QtGui

from qplot.windows._widgets import preview as preview_module
from qplot.windows._widgets.preview import (
    render_displayed_plot_preview,
    render_heatmap_preview,
)

MISSING = (230, 230, 230)


def _rgb(image, x, y):
    colour = QtGui.QColor(image.pixel(x, y))
    return colour.red(), colour.green(), colour.blue()


def _cell_colours(image, rows, columns):
    """Sample each cell centre; row 0 is the bottom of the image."""
    cell_height = image.height() // rows
    cell_width = image.width() // columns
    return [
        [
            _rgb(image, column * cell_width + cell_width // 2,
                 image.height() - 1 - (row * cell_height + cell_height // 2))
            for column in range(columns)
        ]
        for row in range(rows)
    ]


def _mesh(rows, columns, *, slow=None, fast=None):
    slow = np.arange(rows, dtype=float) if slow is None else np.asarray(slow, dtype=float)
    fast = np.arange(columns, dtype=float) if fast is None else np.asarray(fast, dtype=float)
    y = np.repeat(slow, fast.size)
    x = np.tile(fast, slow.size)
    z = np.arange(x.size, dtype=float)
    return x, y, z


def _sql_preview(rows, *, planned_shape, size=40, max_rows=100):
    """Run the large spatial-mean path on an in-memory result table."""
    connection = sqlite3.connect(":memory:")
    try:
        cursor = connection.cursor()
        cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, slow_y REAL, fast_x REAL, signal REAL)")
        cursor.executemany("INSERT INTO results (slow_y, fast_x, signal) VALUES (?, ?, ?)", rows)
        metadata = {
            "result_count": len(rows),
            "setpoint_shape": list(planned_shape),
            "measure_parameters": ["signal"],
            "sweep_parameters": ["slow_y", "fast_x"],
        }
        captured = []
        render = preview_module.render_heatmap_grid_preview

        def capture(grid, *args, **options):
            captured.append(np.array(grid, copy=True))
            return render(grid, *args, **options)

        with (
            patch.object(preview_module, "MAX_PREVIEW_ROWS", max_rows),
            patch.object(preview_module, "MAX_PREVIEW_GRID_CELLS", 4),
            patch.object(preview_module, "render_heatmap_grid_preview", side_effect=capture),
        ):
            result = preview_module._preview_2d(
                cursor, "results", metadata, "signal", ["slow_y", "fast_x"], size=size,
            )
        assert result["downsample_strategy"] == "spatial mean"
        return captured[0], result["image"]
    finally:
        connection.close()


def test_snapshot_preview_keeps_interior_gaps_and_infinities_missing(qapplication):
    x, y, z = _mesh(10, 10)
    z[45] = np.nan
    z[22] = np.inf
    z[77] = -np.inf

    image = render_heatmap_preview(x, y, z, size=40, grid_shape=(10, 10))
    colours = _cell_colours(image, 10, 10)

    for index in (45, 22, 77):
        row, column = divmod(index, 10)
        assert colours[row][column] == MISSING
    measured = [colour for row in colours for colour in row if colour != MISSING]
    assert len(measured) == 97


def test_plot_derived_preview_keeps_interior_gaps_missing(qapplication):
    grid = np.arange(100, dtype=float).reshape(10, 10)
    grid[4, 5] = np.nan
    grid[2, 2] = np.nan
    worker = SimpleNamespace(axis_data={"x": np.arange(10.), "y": np.arange(10.)}, dataGrid=grid)

    preview = render_displayed_plot_preview(worker, SimpleNamespace(name="z", depends_on_=("y", "x")), 40)
    colours = _cell_colours(preview["image"], 10, 10)

    assert colours[4][5] == MISSING
    assert colours[2][2] == MISSING
    assert sum(colour == MISSING for row in colours for colour in row) == 2


@pytest.mark.parametrize("written_rows", [8, 9])
def test_incomplete_snapshot_preview_shows_future_rows_missing(qapplication, written_rows):
    # More than 75 % complete: the unmeasured rows must not copy the last row.
    x, y, z = _mesh(written_rows, 10)

    image = render_heatmap_preview(x, y, z, size=40, grid_shape=(10, 10))
    colours = _cell_colours(image, 10, 10)

    for row in range(10):
        missing = [colour == MISSING for colour in colours[row]]
        assert all(missing) if row >= written_rows else not any(missing)


def test_incomplete_large_preview_shows_future_rows_missing(qapplication):
    x, y, z = _mesh(8, 10)
    grid, image = _sql_preview(list(zip(y, x, z, strict=True)), planned_shape=(10, 10))

    assert grid.shape == (10, 10)
    assert np.isfinite(grid[:8]).all()
    assert np.isnan(grid[8:]).all()
    colours = _cell_colours(image, 10, 10)
    for row in range(10):
        missing = [colour == MISSING for colour in colours[row]]
        assert all(missing) if row >= 8 else not any(missing)
