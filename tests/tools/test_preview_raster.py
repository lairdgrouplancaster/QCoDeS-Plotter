"""Qt-free heatmap thumbnail display policy."""

from __future__ import annotations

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
    planned_axis_frame,
    sweep_direction,
    viridis_rgb,
    viridis_rgb_grid,
)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], UNKNOWN_DIRECTION),
        ([3.0, 3.0, 3.0], UNKNOWN_DIRECTION),
        ([0.0, 0.0, 1.0, 1.0], ASCENDING),
        ([9.0, 9.0, 8.0], DESCENDING),
        # Serpentine fast axes: the first change decides.
        ([0.0, 1.0, 2.0, 2.0, 1.0, 0.0], ASCENDING),
        (np.array([2**60 + 1, 2**60], dtype=object), DESCENDING),
    ],
)
def test_sweep_direction_uses_the_first_two_distinct_values(values, expected):
    assert sweep_direction(values) == expected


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


def test_table_is_matplotlib_viridis_with_the_documented_end_points():
    assert len(VIRIDIS_RGB) == 256 * 3
    assert viridis_rgb(0.0, 0.0, 1.0) == (68, 1, 84)
    assert viridis_rgb(1.0, 0.0, 1.0) == (253, 231, 36)
    assert viridis_rgb(0.5, 0.0, 1.0) == (32, 144, 140)
