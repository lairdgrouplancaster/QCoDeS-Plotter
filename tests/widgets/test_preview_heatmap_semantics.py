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

from qplot.datahandling import snapshot_heatmap
from qplot.datahandling.file_identity import DatabaseInstance
from qplot.datahandling.trusted_derived_rendering import render_trusted_derived_payload
from qplot.datahandling.trusted_query_types import (
    Trusted2DGridLayout,
    TrustedDerivedSourceObservation,
    TrustedParameterView,
)
from qplot.datahandling.trusted_work_scheduler import RenderingOptions, TrustedWorkKind
from qplot.tools import preview_gridding
from qplot.windows._widgets import preview as preview_module
from qplot.windows._widgets.preview import (
    render_displayed_plot_preview,
    render_heatmap_preview,
)
from tests.support.datahandling.trusted_derived_rendering import _decode_png_rgba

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
            patch.object(preview_gridding, "MAX_PREVIEW_ROWS", max_rows),
            patch.object(preview_gridding, "MAX_PREVIEW_GRID_CELLS", 4),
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


# Direction-aware planned-extent framing.

def _descending_rows(written_rows, rows=10, columns=10):
    # Slow axis swept 9 -> 0, interrupted after ``written_rows`` rows.
    return _mesh(written_rows, columns, slow=np.arange(rows - 1, rows - 1 - written_rows, -1.0))


def _missing_rows(colours):
    return [row for row, cells in enumerate(colours) if all(colour == MISSING for colour in cells)]


def test_interrupted_descending_sweep_is_drawn_at_its_physical_end(qapplication):
    x, y, z = _descending_rows(3)

    image = render_heatmap_preview(x, y, z, size=40, grid_shape=(10, 10))
    colours = _cell_colours(image, 10, 10)

    # Slow values 9, 8 and 7 belong at the top; the unmeasured 6..0 below.
    assert _missing_rows(colours) == list(range(7))
    assert not any(colour == MISSING for row in colours[7:] for colour in row)
    # The first acquired row (slow = 9, the lowest signals) is the top one.
    assert colours[9][0] == _rgb(render_heatmap_preview(
        np.array([0., 1.]), np.array([0., 0.]), np.array([0., 1.]), size=40), 0, 39)


def test_interrupted_descending_sweep_large_path_is_drawn_at_its_physical_end(qapplication):
    x, y, z = _descending_rows(3)
    grid, image = _sql_preview(list(zip(y, x, z, strict=True)), planned_shape=(10, 10))

    assert grid.shape == (10, 10)
    assert np.isnan(grid[:7]).all()
    assert np.isfinite(grid[7:]).all()
    # Rows are ordered by coordinate: slow = 9 (signals 0..9) is the top row.
    np.testing.assert_array_equal(grid[9], np.arange(10.))
    assert _missing_rows(_cell_colours(image, 10, 10)) == list(range(7))


def test_interrupted_descending_fast_sweep_reserves_its_left_end(qapplication):
    # The first row, fast axis swept 9 -> 0, interrupted after four points.
    x = np.array([9., 8., 7., 6.])
    y = np.zeros(4)
    z = np.arange(4.)

    image = render_heatmap_preview(x, y, z, size=40, grid_shape=(10, 10))
    colours = _cell_colours(image, 1, 10)

    # One slow value has no direction, so only the acquired row is shown,
    # filling the height; the fast axis keeps its planned extent.
    assert [colour == MISSING for colour in colours[0]] == [True] * 6 + [False] * 4


@pytest.mark.parametrize("large", [False, True])
def test_unknown_slow_direction_shows_the_acquired_extent(qapplication, large):
    x, y, z = _mesh(1, 10)
    if large:
        grid, image = _sql_preview(list(zip(y, x, z, strict=True)), planned_shape=(10, 10))
        assert grid.shape == (1, 10)
    else:
        image = render_heatmap_preview(x, y, z, size=40, grid_shape=(10, 10))
    colours = _cell_colours(image, 10, 10)
    assert not any(colour == MISSING for row in colours for colour in row)


def test_large_path_without_an_id_column_does_not_reserve_future_rows(qapplication):
    connection = sqlite3.connect(":memory:")
    try:
        cursor = connection.cursor()
        cursor.execute("CREATE TABLE results (slow_y REAL, fast_x REAL, signal REAL)")
        x, y, z = _descending_rows(3)
        cursor.executemany("INSERT INTO results VALUES (?, ?, ?)", list(zip(y, x, z, strict=True)))
        with (
            patch.object(preview_gridding, "MAX_PREVIEW_ROWS", 100),
            patch.object(preview_gridding, "MAX_PREVIEW_GRID_CELLS", 4),
        ):
            grid = snapshot_heatmap.spatial_preview(
                cursor, "results", "signal", x_axis="fast_x", y_axis="slow_y", grid_shape=(10, 10), size=40,
            ).values
    finally:
        connection.close()
    assert grid.shape == (3, 10)
    assert np.isfinite(grid).all()


def _trusted_incomplete_observation(rows, *, slow_values, fast_values, slow_reversed):
    slow_count, fast_count = len(slow_values), len(fast_values)
    sample_rows = tuple(
        (index + 1, float(slow_values[index // fast_count]), float(fast_values[index % fast_count]), float(index))
        for index in range(rows)
    )
    return TrustedDerivedSourceObservation(
        1, DatabaseInstance("/data/h2.db", "/data/h2.db", (7, 21)), 1, "h2-guid", b"service", 2, 3,
        "results-h2", ("id", "slow", "fast", "signal"), b"h2-schema", rows,
        (
            TrustedParameterView("slow", "Slow", "V", (), "numeric"),
            TrustedParameterView("fast", "Fast", "V", (), "numeric"),
            TrustedParameterView("signal", "Signal", "A", ("slow", "fast"), "numeric"),
        ),
        ("signal",), (slow_count, fast_count), ("id", "slow", "fast", "signal"), sample_rows,
        validated_2d_layouts=(
            Trusted2DGridLayout(
                dependent="signal", dependencies=("slow", "fast"), shape=(slow_count, fast_count),
                fast_axis_index=1, first_row_id=1, fast_id_stride=1, slow_id_stride=fast_count,
                sample_slow_indexes=tuple(range(slow_count)), sample_fast_indexes=tuple(range(fast_count)),
                slow_reversed=slow_reversed, fast_reversed=False, serpentine=False,
                complete=False, source="observed",
            ),
        ),
    )


def _trusted_rgb(observation, size):
    payload = render_trusted_derived_payload(
        observation, TrustedWorkKind.THUMBNAIL,
        RenderingOptions((("height", size), ("width", size))),
    )
    image = dict(payload["images"][0])
    _, _, rgba = _decode_png_rgba(image["bytes"])
    return lambda x, y: tuple(rgba[(y * size + x) * 4:(y * size + x) * 4 + 3])


def test_interrupted_descending_sweep_matches_the_trusted_thumbnail_colours(qapplication):
    # 100 pixels place each of 10 cells' centres on the same cell in both
    # renderers, so the missing cells can be compared directly.
    written, size = 3, 100
    observation = _trusted_incomplete_observation(
        written * 10, slow_values=np.arange(9, -1, -1.0), fast_values=np.arange(10.), slow_reversed=True,
    )
    trusted = _trusted_rgb(observation, size)
    x, y, z = _descending_rows(written)
    snapshot = render_heatmap_preview(x, y, z, size=size, grid_shape=(10, 10))

    # Both renderers share one colour table and normalisation, so every
    # measured and missing cell has the same colour.
    for row in range(10):
        for column in range(10):
            px, py = column * 10 + 5, size - 1 - (row * 10 + 5)
            assert trusted(px, py) == _rgb(snapshot, px, py), (row, column)
    assert trusted(5, 4) != MISSING and trusted(5, size - 5) == MISSING


# Coordinate-faithful pixel mapping.

LOG_X = np.array([1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 200.0, 500.0, 1000.0])


def _column_colours(image, row=None):
    y = image.height() // 2 if row is None else row
    return [_rgb(image, x, y) for x in range(image.width())]


def _expected_columns(centres, values, pixels):
    """Independent model: cells span midway to their neighbours. A pixel holding
    cell centres shows their mean; any other pixel shows the cell it lies in."""
    centres = np.asarray(centres, dtype=float)
    values = np.asarray(values, dtype=float)
    edges = np.concatenate([[1.5 * centres[0] - 0.5 * centres[1]],
                            (centres[:-1] + centres[1:]) / 2,
                            [1.5 * centres[-1] - 0.5 * centres[-2]]])
    low, span = edges[0], edges[-1] - edges[0]
    owner = np.clip(((centres - low) / span * pixels).astype(int), 0, pixels - 1)
    columns = []
    for pixel in range(pixels):
        if np.any(owner == pixel):
            columns.append(values[owner == pixel].mean())
        else:
            centre = low + (pixel + 0.5) * span / pixels
            columns.append(values[np.clip(np.searchsorted(edges, centre, side="right") - 1, 0, centres.size - 1)])
    return np.asarray(columns)


def _expected_colours(centres, values, pixels):
    columns = _expected_columns(centres, values, pixels)
    return [_colour_of(value, columns.min(), columns.max()) for value in columns]


def _colour_of(value, low, high):
    from qplot.tools.preview_raster import viridis_rgb
    return viridis_rgb(float(value), float(low), float(high))


@pytest.mark.parametrize("planned", [False, True])
def test_snapshot_preview_draws_log_spaced_axis_at_physical_widths(qapplication, planned):
    x, y, _ = _mesh(4, LOG_X.size, fast=LOG_X)
    z = np.tile(np.arange(LOG_X.size, dtype=float), 4)
    size = 100

    image = render_heatmap_preview(x, y, z, size=size, grid_shape=(4, LOG_X.size) if planned else None)

    assert _column_colours(image) == _expected_colours(LOG_X, np.arange(10), size)
    # Index-space drawing would give each cell 10 pixels; the widest, last
    # cell now covers 40 % of the image.
    assert _column_colours(image).count(_colour_of(9, 1.5, 9)) == 40


def test_snapshot_preview_keeps_uniform_axes_unchanged(qapplication):
    grid = np.arange(12.0).reshape(3, 4)
    with_centres = preview_module.render_heatmap_grid_preview(
        grid, size=40, x=np.array([0.0, 0.25, 0.5, 0.75]), y=np.array([1.0, 2.0, 3.0]))
    assert with_centres == preview_module.render_heatmap_grid_preview(grid, size=40)


def test_plot_derived_preview_draws_log_spaced_axis_at_physical_widths(qapplication):
    grid = np.tile(np.arange(LOG_X.size, dtype=float), (4, 1))
    worker = SimpleNamespace(axis_data={"x": LOG_X, "y": np.arange(4.0)}, dataGrid=grid)

    preview = render_displayed_plot_preview(worker, SimpleNamespace(name="z", depends_on_=("y", "x")), 100)

    assert _column_colours(preview["image"]) == _expected_colours(LOG_X, np.arange(10), 100)


def test_incomplete_planned_axis_stays_in_index_space(qapplication):
    # Unmeasured cells have no coordinates, so that axis cannot be physical.
    x = LOG_X[:6]
    y = np.zeros(6)
    image = render_heatmap_preview(x, y, np.arange(6.0), size=100, grid_shape=(4, LOG_X.size))
    colours = _column_colours(image)
    assert colours[60:] == [MISSING] * 40
    assert colours[:10] == [_colour_of(0, 0, 5)] * 10


def _trusted_log_observation(slow_count=4):
    rows = slow_count * LOG_X.size
    observation = _trusted_incomplete_observation(
        rows, slow_values=np.arange(float(slow_count)), fast_values=LOG_X, slow_reversed=False,
    )
    # Signal = fast index, so each column's colour names its cell.
    sample_rows = tuple((*row[:3], float(index % LOG_X.size)) for index, row in enumerate(observation.sample_rows))
    layout = observation.validated_2d_layouts[0]
    from dataclasses import replace
    return replace(observation, sample_rows=sample_rows,
                   validated_2d_layouts=(replace(layout, complete=True),))


def test_trusted_thumbnail_draws_log_spaced_axis_by_coordinate(qapplication):
    size = 100
    trusted = _trusted_rgb(_trusted_log_observation(), size)
    colours = [trusted(px, size // 2) for px in range(size)]

    # The trusted renderer anchors the outer cell centres at the image edges
    # and gives each pixel its nearest sampled cell by coordinate.
    positions = (LOG_X - LOG_X[0]) / (LOG_X[-1] - LOG_X[0])
    targets = np.arange(size) / (size - 1)
    nearest = np.argmin(np.abs(targets[:, None] - positions[None, :]), axis=1)
    assert colours == [_colour_of(value, 0, 9) for value in nearest]
    assert colours.count(_colour_of(9, 0, 9)) > 20
    assert colours.count(_colour_of(1, 0, 9)) == 0


def test_cancelled_direction_read_is_not_mistaken_for_an_unknown_direction():
    connection = sqlite3.connect(":memory:")
    try:
        cursor = connection.cursor()
        cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, slow_y REAL, fast_x REAL DEFAULT 0, signal REAL DEFAULT 1)")
        cursor.executemany("INSERT INTO results (slow_y) VALUES (?)", [(float(value),) for value in range(2000)])
        queries = []
        connection.set_trace_callback(queries.append)
        connection.set_progress_handler(lambda: int(bool(queries) and "ORDER BY id" in queries[-1]), 1)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            snapshot_heatmap.spatial_preview(
                cursor, "results", "signal", x_axis="fast_x", y_axis="slow_y", grid_shape=(3000, 1), size=40,
            )
        assert "ORDER BY id" in queries[-1]
    finally:
        connection.close()


def _slow_rows(slow_values, columns=10, *, serpentine=False):
    """Rows in acquisition order; a serpentine scan reverses alternate rows."""
    xs, ys = [], []
    for index, slow in enumerate(slow_values):
        fast = np.arange(float(columns))
        xs.append(fast[::-1] if serpentine and index % 2 else fast)
        ys.append(np.full(columns, slow, dtype=float))
    x, y = np.concatenate(xs), np.concatenate(ys)
    return x, y, x + 10 * np.round(y)


def _flicker_rows():
    # A read-back slow axis: the first reading is 0, then it settles one LSB
    # lower for the rest of the first row; five of 20 planned rows written.
    x, y, z = _slow_rows([0.0, 1.0, 2.0, 3.0, 4.0])
    y[1:10] = -0.001
    return x, y, z


def test_read_back_flicker_does_not_reverse_the_framing(qapplication):
    x, y, z = _flicker_rows()
    image = render_heatmap_preview(x, y, z, size=40, grid_shape=(20, 10))
    # Six distinct slow values sit at the bottom; the unmeasured rows above.
    assert _missing_rows(_cell_colours(image, 20, 10)) == list(range(6, 20))


def test_read_back_flicker_large_path_does_not_reverse_the_framing():
    x, y, z = _flicker_rows()
    grid, _ = _sql_preview(list(zip(y, x, z, strict=True)), planned_shape=(20, 10), size=20, max_rows=400)
    assert grid.shape == (20, 10)
    assert np.isnan(grid[10:]).all()
    assert np.isfinite(grid[:2]).any()


def test_serpentine_interrupted_scan_reserves_rows_above(qapplication):
    x, y, z = _slow_rows(range(5), serpentine=True)
    image = render_heatmap_preview(x, y, z, size=40, grid_shape=(20, 10))
    colours = _cell_colours(image, 20, 10)
    assert _missing_rows(colours) == list(range(5, 20))
    # Reversed rows are placed by coordinate, not by acquisition order:
    # z = x + 10 * row, so row 1 runs from 10 at x = 0 to 19 at x = 9.
    assert colours[1][0] == _colour_of(10, 0, 49)
    assert colours[1][9] == _colour_of(19, 0, 49)


def test_slow_axis_turning_back_keeps_its_overall_direction(qapplication):
    x, y, z = _slow_rows([0.0, 1.0, 2.0, 3.0, 4.0, 3.0, 2.0])
    image = render_heatmap_preview(x, y, z, size=40, grid_shape=(20, 10))
    assert _missing_rows(_cell_colours(image, 20, 10)) == list(range(5, 20))


@pytest.mark.parametrize("slow_values", [[0.0, 1.0], [9.0, 8.0]])
@pytest.mark.parametrize("large", [False, True])
def test_two_row_run_has_unknown_direction(qapplication, slow_values, large):
    x, y, z = _slow_rows(slow_values)
    if large:
        grid, image = _sql_preview(list(zip(y, x, z, strict=True)), planned_shape=(10, 10))
        assert grid.shape == (2, 10)
    else:
        image = render_heatmap_preview(x, y, z, size=40, grid_shape=(10, 10))
    # Only the acquired extent is shown, filling the image.
    assert _missing_rows(_cell_colours(image, 10, 10)) == []


# A row whose signal is entirely non-finite still has located coordinates.

def _complete_run_with_missing_row(slow_values, missing_slow):
    x, y, z = _slow_rows(slow_values)
    z[y == missing_slow] = np.nan
    return x, y, z


@pytest.mark.parametrize("slow_values", [np.arange(10.), np.arange(9., -1., -1.)], ids=["ascending", "descending"])
@pytest.mark.parametrize("missing_slow", [4.0, 0.0, 9.0])
@pytest.mark.parametrize("large", [False, True])
def test_all_missing_row_stays_in_place(qapplication, slow_values, missing_slow, large):
    x, y, z = _complete_run_with_missing_row(slow_values, missing_slow)
    if large:
        grid, image = _sql_preview(list(zip(y, x, z, strict=True)), planned_shape=(10, 10))
        assert grid.shape == (10, 10)
        assert np.isnan(grid[int(missing_slow)]).all()
        assert np.isfinite(np.delete(grid, int(missing_slow), axis=0)).all()
    else:
        image = render_heatmap_preview(x, y, z, size=40, grid_shape=(10, 10))
    colours = _cell_colours(image, 10, 10)
    # Rows are ordered by coordinate, so the unmeasured row keeps its own place.
    assert _missing_rows(colours) == [int(missing_slow)]
    assert not any(colour == MISSING for row, cells in enumerate(colours) if row != missing_slow for colour in cells)
