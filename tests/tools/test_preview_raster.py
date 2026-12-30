"""Qt-free heatmap thumbnail display policy."""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest

from qplot.datahandling.trusted_derived_rendering import _viridis_rgba
from qplot.tools.preview_raster import (
    ASCENDING,
    DESCENDING,
    MISSING_CELL_RGB,
    UNKNOWN_DIRECTION,
    VIRIDIS_RGB,
    AxisFrame,
    colour_index,
    colour_indices,
    direction_from_ends,
    display_grid,
    nearest_coordinate_bins,
    non_uniform_axis,
    planned_axis_frame,
    preview_values,
    sweep_direction,
    viridis_rgb,
    viridis_rgb_grid,
)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], UNKNOWN_DIRECTION),
        ([3.0, 3.0, 3.0], UNKNOWN_DIRECTION),
        # Two distinct values cannot separate a one-step sweep from flicker.
        ([0.0, 0.0, 1.0, 1.0], UNKNOWN_DIRECTION),
        ([9.0, 9.0, 8.0], UNKNOWN_DIRECTION),
        ([0.0, 1.0, 2.0], ASCENDING),
        ([9.0, 8.0, 8.0, 7.0], DESCENDING),
        # One-LSB read-back flicker at the start does not decide.
        ([0.0, -0.001, -0.001, 1.0, 2.0], ASCENDING),
        # A sweep that turns back mid-run keeps its overall direction.
        ([0.0, 1.0, 2.0, 3.0, 2.0, 1.0], ASCENDING),
        # A completed serpentine row returns to its start: unknown.
        ([0.0, 1.0, 2.0, 2.0, 1.0, 0.0], UNKNOWN_DIRECTION),
        (np.array([2**60 + 2, 2**60 + 1, 2**60], dtype=object), DESCENDING),
    ],
)
def test_sweep_direction_compares_the_first_and_latest_values(values, expected):
    assert sweep_direction(values) == expected


def test_direction_from_ends_needs_three_distinct_values():
    assert direction_from_ends(0.0, 5.0, 2) == UNKNOWN_DIRECTION
    assert direction_from_ends(0.0, 5.0, 3) == ASCENDING
    assert direction_from_ends(5.0, 0.0, 3) == DESCENDING
    assert direction_from_ends(1.0, 1.0, 9) == UNKNOWN_DIRECTION


@pytest.mark.parametrize(
    ("observed", "planned", "direction", "expected"),
    [
        (10, 10, UNKNOWN_DIRECTION, AxisFrame(10, 0)),
        (3, 10, ASCENDING, AxisFrame(10, 0)),
        (3, 10, DESCENDING, AxisFrame(10, 7)),
        (1, 10, UNKNOWN_DIRECTION, AxisFrame(1, 0)),
        (3, 10, UNKNOWN_DIRECTION, AxisFrame(3, 0)),
    ],
)
def test_planned_axis_frame_reserves_the_unreached_end(observed, planned, direction, expected):
    assert planned_axis_frame(observed, planned, direction) == expected


@pytest.mark.parametrize(
    "values",
    [
        np.linspace(-3.0, 7.0, 1001),
        np.array([0.0, 1.0, 0.5, 255 / 256, 1 / 256, 0.25, np.nextafter(1.0, 0.0)]),
        np.array([4.0, 4.0, 4.0]),
        np.array([-np.finfo(float).max, 0.0, np.finfo(float).max, 1e308]),
        np.array([1e-300, 2e-300, 3e-300]),
    ],
)
def test_grid_and_single_value_colours_are_identical(values):
    """The snapshot preview's grid colours equal the trusted renderers' per-cell colours."""
    low, high = float(values.min()), float(values.max())
    expected = np.array([viridis_rgb(float(value), low, high) for value in values], dtype=np.uint8)
    np.testing.assert_array_equal(viridis_rgb_grid(values), expected)
    assert [_viridis_rgba(float(value), low, high) for value in values] == [
        (*colour, 255) for colour in expected.tolist()
    ]


def test_non_finite_cells_take_the_missing_colour_and_leave_the_scale_alone():
    values = np.array([[0.0, np.nan], [np.inf, 1.0], [-np.inf, 0.5]])
    rgb = viridis_rgb_grid(values)
    for index in ((0, 1), (1, 0), (2, 0)):
        assert tuple(rgb[index]) == MISSING_CELL_RGB
    assert tuple(rgb[0, 0]) == viridis_rgb(0.0, 0.0, 1.0)
    assert tuple(rgb[1, 1]) == viridis_rgb(1.0, 0.0, 1.0)
    assert tuple(viridis_rgb_grid(np.full((2, 2), np.nan))[0, 0]) == MISSING_CELL_RGB


def test_plot_thumbnail_reuses_projected_means_on_a_background():
    # Reduced cells mix exact thirds, whole counts and missing readings.
    counts = np.arange(90).reshape(9, 10)
    cells = np.array([200. + i // 3 if i % 3 == 0 else Decimal(200) + Decimal(i) / 3
                      for i in range(90)]).reshape(counts.shape)
    cells[2, 4] = np.nan
    projected = cells.astype(float)
    sample = np.s_[::2, 2::2]
    shown = preview_values(cells[sample], projected=projected[sample])
    assert np.shares_memory(shown, projected)
    reference = counts.astype(float)
    reference[2, 4] = np.nan
    np.testing.assert_array_equal(viridis_rgb_grid(shown), viridis_rgb_grid(reference[sample]))


@pytest.mark.parametrize("background, divisor", [(2**42, 3000), (2**60, 1)])
def test_plot_thumbnail_protects_close_steps_in_the_selected_region(background, divisor):
    low = Decimal(background)
    high = low + Decimal(1) / divisor
    cells = np.array([[0., low, np.nan, high, 2 * background]], dtype=object)
    projected = cells.astype(float)
    assert projected[0, 1] == projected[0, 3]
    for sample in (np.s_[:, 1:-1], np.s_[:, 1::2]):
        shown = preview_values(cells[sample], projected=projected[sample])
        assert shown[0, 0] < shown[0, -1]
        np.testing.assert_array_equal(np.isnan(shown), np.isnan(projected[sample]))
    assert cells[0, 1] == low and cells[0, 3] == high


def test_table_is_matplotlib_viridis_with_the_documented_end_points():
    assert len(VIRIDIS_RGB) == 256 * 3
    assert viridis_rgb(0.0, 0.0, 1.0) == (68, 1, 84)
    assert viridis_rgb(1.0, 0.0, 1.0) == (253, 231, 36)
    assert viridis_rgb(0.5, 0.0, 1.0) == (32, 144, 140)


def test_display_grid_downsamples_by_averaging():
    grid = np.array([[0.0, 0.0], [100.0, 100.0], [0.0, 0.0], [100.0, 100.0]])
    np.testing.assert_allclose(display_grid(grid, size=2), np.full((2, 2), 50.0))


def test_display_grid_never_fills_gaps():
    # Previews never invent values, however complete the rest of the grid.
    mostly_complete = np.arange(16, dtype=float).reshape(4, 4)
    mostly_complete[1, 1] = np.nan
    sparse = np.full((4, 4), np.nan)
    sparse[0, :2] = [1.0, 2.0]

    np.testing.assert_array_equal(display_grid(mostly_complete, size=4), mostly_complete)
    sparse_display = display_grid(sparse, size=4)
    assert np.isnan(sparse_display[1:, :]).all()
    np.testing.assert_array_equal(sparse_display[0, :2], [1.0, 2.0])


def test_display_grid_averages_finite_cells_only():
    grid = np.array([[1.0, np.inf, 3.0, np.nan], [np.nan, np.nan, -np.inf, 5.0]])
    np.testing.assert_array_equal(display_grid(grid, size=2), [[1.0, 3.0], [np.nan, 5.0]])


def test_uniform_and_unknown_axes_stay_in_index_space():
    grid = np.arange(12.0).reshape(3, 4)
    assert non_uniform_axis(np.array([0.0, 0.5, 1.0, 1.5]), 4) is None
    assert non_uniform_axis(np.array([0.0, 10.0]), 2) is None
    assert non_uniform_axis(None, 4) is None
    assert non_uniform_axis(np.array([0.0, 2.0, 1.0, 3.0]), 4) is None
    np.testing.assert_array_equal(
        display_grid(grid, 2, x=np.array([0.0, 0.5, 1.0, 1.5]), y=np.array([3.0, 4.0, 5.0])),
        display_grid(grid, 2),
    )


def test_non_uniform_axis_is_resampled_at_physical_widths():
    # Edges at -0.5, 0.5, 1.5, 6 and 14: physical widths 1, 1, 4.5 and 8.
    x = np.array([0.0, 1.0, 2.0, 10.0])
    columns = display_grid(np.array([[10.0, 20.0, 30.0, 40.0]]), 29, x=x)[0]
    assert columns.shape == (29,)
    # 29 pixels over 14.5 units: two pixels per unit.
    np.testing.assert_array_equal(columns, [10.0] * 2 + [20.0] * 2 + [30.0] * 9 + [40.0] * 16)


def test_non_uniform_axis_averages_cells_sharing_a_pixel():
    x = np.array([0.0, 0.1, 0.2, 10.0])
    columns = display_grid(np.array([[1.0, 2.0, np.nan, 7.0]]), 4, x=x)[0]
    # The three closely spaced centres share the first pixel; NaN is skipped.
    assert columns[0] == 1.5
    np.testing.assert_array_equal(columns[1:], [7.0, 7.0, 7.0])


@pytest.mark.parametrize("offset", [0., -28.])
@pytest.mark.parametrize("side", [-1, 0, 1])
def test_irregular_preview_assigns_a_sample_on_the_pixel_edge_to_the_right(offset, side):
    centres = np.array([0., 2., 27.75, 28., 28.25, 96., 98.]) + offset
    if side:
        centres[3] = np.nextafter(centres[3], np.inf * side)
    # The 100-unit extent starts at -1 + offset. Pixels 57 and 58 meet
    # at 28 + offset. Each already contains one recorded zero.
    grid = np.array([[0., 0., 0., 10., 0., 0., 0.]])
    expected = [5., 0.] if side < 0 else [0., 5.]
    np.testing.assert_array_equal(display_grid(grid, 200, x=centres)[0, 57:59], expected)
    np.testing.assert_array_equal(display_grid(grid.T, 200, y=centres)[57:59, 0], expected)


def test_empty_pixel_on_a_cell_boundary_inherits_the_cell_on_the_right():
    # The axis spans [0, 29]. Pixel 12 has no sample and its centre
    # 12.5 * 29 / 200 = 1.8125 is exactly halfway between 0.75 and 2.875.
    centres = np.array([0.25, 0.75, 2.875, 26., 28.])
    grid = np.array([[1., 2., 3., 4., 5.]])
    np.testing.assert_array_equal(display_grid(grid, 200, x=centres)[0, 11:14], [2., 3., 3.])


def test_nearest_coordinate_bins_follows_positions():
    positions = [0.0, 0.001, 0.5, 1.0]
    # Pixel 1 (0.25) is nearer 0.001; pixel 3 (0.75) ties and takes the lower bin.
    assert nearest_coordinate_bins(5, positions) == (0, 1, 2, 2, 3)
    assert nearest_coordinate_bins(1, positions) == (2,)


def test_grid_colour_indices_match_the_scalar_index():
    fractions = np.concatenate([
        np.linspace(-0.5, 1.5, 4001),
        [0.0, 1.0, 255 / 256, np.nextafter(255 / 256, 0.0), 1 / 256, np.nextafter(1 / 256, 0.0),
         np.nextafter(1.0, 0.0), np.nextafter(0.0, 1.0)],
    ])
    assert colour_indices(fractions).tolist() == [colour_index(float(value)) for value in fractions]


def test_preview_preserves_physical_peak_for_non_divisible_widths():
    grid = np.zeros((1, 300))
    grid[0, 200] = 1
    for size in (150, 199, 200, 201, 299):
        assert display_grid(grid, size).argmax() == (401 * size) // 600


def test_preview_weights_each_finite_cell_once_in_either_orientation():
    grid = np.array([[0., np.nan], [0., 90.]])
    for values in (grid, grid.T, grid[::-1], grid[:, ::-1]):
        np.testing.assert_array_equal(display_grid(values, 1), [[30.]])


@pytest.mark.parametrize("shape", [(7, 13), (2, 17), (11, 1)])
def test_non_divisible_pixels_match_sums_of_recorded_cells(shape):
    size = 5
    cells = np.arange(np.prod(shape), dtype=float).reshape(shape)
    cells[::2, ::3] = np.nan
    cells[1::3, 1::4] = np.inf
    expected = np.full(tuple(min(n, size) for n in shape), np.nan)
    # Assign every original centre directly, then take the ratio of small
    # integer totals. A pixel can cover very different finite counts per row.
    totals = np.zeros(expected.shape, dtype=int)
    counts = np.zeros_like(totals)
    for (row, column), value in np.ndenumerate(cells):
        if np.isfinite(value):
            i = int((row + .5) * expected.shape[0] / shape[0])
            j = int((column + .5) * expected.shape[1] / shape[1])
            totals[i, j] += int(value)
            counts[i, j] += 1
    np.divide(totals, counts, out=expected, where=counts != 0)
    np.testing.assert_array_equal(display_grid(cells, size), expected)
    np.testing.assert_array_equal(display_grid(cells.T, size), expected.T)


def test_irregular_footprints_keep_wide_cells_and_cancel_only_within_one_pixel():
    x = [0., 1., 2., 8.]
    y = [0., .5, 1., 1.5, 2., 16.]
    small = 2.**-56
    cells = np.array([
        [1e308, 1e308, 0., 1.],
        [-1e308, np.nan, np.nan, 3.],
        [-1e308, small, 90., 5.],
        [small, -1., np.nan, 7.],
        [1., np.nan, 0., 9.],
        [np.nan, -np.inf, np.nan, -0.],
    ])
    # The horizontal span [-.5, 11] gives centre groups [0, 1], [2], [8]
    # with the last cell repeated. Vertically [-.25, 23] puts the first five
    # centres together. The next pixel centre is 6.725, still in the 2 cell.
    # Eight finite observations in the first rectangle sum to 2 * small.
    expected = np.array([
        [small / 4, 30., 5., 5., 5.],
        [1., 0., 9., 9., 9.],
        *[[np.nan, np.nan, -0., -0., -0.]] * 3,
    ])
    for actual in (display_grid(cells, 5, x=x, y=y), display_grid(cells.T, 5, x=y, y=x).T):
        np.testing.assert_array_equal(actual, expected)
        assert np.signbit(actual[2:, 2:]).all()


@pytest.mark.parametrize("grid,expected", [
    ([[1e18, 1.], [-1e18, 1.]], .5),
    ([[1e308, 0.], [1e308, 1e308]], 7.5e307),
])
def test_pixel_means_survive_cancellation_and_overflow(grid, expected):
    for cells in (np.array(grid), np.array(grid).T):
        np.testing.assert_array_equal(display_grid(cells, 1), [[expected]])


def test_irregular_preview_uses_relative_time_at_an_epoch():
    epoch = 1_700_000_000.
    time = np.array([0, 64, 65, 8192]) * np.spacing(epoch)
    readings = np.array([[0., 10., 99., 7.]])
    relative = display_grid(readings, 200, x=time)
    assert relative[0, 120] == 7.
    np.testing.assert_array_equal(display_grid(readings, 200, x=epoch + time), relative)
