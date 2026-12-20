"""Qt-free heatmap thumbnail display policy."""

from __future__ import annotations

import numpy as np
import pytest

from qplot.tools.preview_raster import (
    ASCENDING,
    DESCENDING,
    UNKNOWN_DIRECTION,
    AxisFrame,
    planned_axis_frame,
    sweep_direction,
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
