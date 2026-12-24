"""Read-back coordinates are grouped to planned setpoints only when unambiguous."""

import numpy as np
import pytest

from qplot.tools.heatmap_gridding import (
    PLANNED_GROUP_SEPARATION,
    axis_cell_indices,
    choose_bin_shape,
    group_planned_axis,
    planned_axis_groupings,
)

pytestmark = pytest.mark.pure


def _readings(setpoints, repeats, noise):
    """Deterministic read-back values around each setpoint (no random generator)."""
    setpoints = np.asarray(setpoints, dtype=float)
    index = np.arange(repeats * setpoints.size)
    offsets = (((index * 37) % 23) - 11) / 11.0
    return np.unique(np.repeat(setpoints, repeats) + offsets * noise(np.repeat(setpoints, repeats)))


def _absolute(amplitude):
    return lambda values: np.full(values.shape, amplitude)


def _assert_each_setpoint_has_its_own_group(grouping, setpoints, values):
    groups = grouping.groups
    assert groups is not None, grouping.reason
    assert groups.count == len(setpoints)
    # The group of each reading is the group of its nearest setpoint.
    nearest = np.abs(values[:, None] - np.asarray(setpoints)[None, :]).argmin(axis=1)
    np.testing.assert_array_equal(groups.indices(values), nearest)
    assert np.all(np.diff(groups.centres) > 0)
    # Every reading lies inside its own cell, between the centre midpoints.
    edges = groups.centres[:-1] / 2 + groups.centres[1:] / 2
    np.testing.assert_array_equal(np.searchsorted(edges, values), nearest)


def test_uniform_jitter_gives_each_planned_setpoint_its_own_group():
    setpoints = np.linspace(0, 1, 100)
    values = _readings(setpoints, 100, _absolute(1e-4))
    grouping = group_planned_axis(values, 100, complete=True)
    _assert_each_setpoint_has_its_own_group(grouping, setpoints, values)
    assert grouping.describe() == {"planned": 100, "observed": values.size, "groups": 100}
    np.testing.assert_allclose(grouping.groups.centres, setpoints, atol=1e-4)


def test_log_spaced_setpoints_with_relative_noise_are_grouped():
    # The noise at 1,000 exceeds the smallest setpoint spacing near 1, so
    # only the logarithmic scale separates every setpoint.
    setpoints = np.array([1.0, 1.2, 1.5, 2.0, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0, 300.0, 1000.0])
    values = _readings(setpoints, 40, lambda v: v * 3e-4)
    assert values.max() - values.min() > 0
    grouping = group_planned_axis(values, setpoints.size, complete=True)
    _assert_each_setpoint_has_its_own_group(grouping, setpoints, values)


def test_negative_log_spaced_setpoints_are_grouped():
    setpoints = -np.array([1.0, 1.2, 1.5, 2.0, 3.0, 5.0, 10.0, 20.0, 50.0, 100.0, 300.0, 1000.0])[::-1]
    values = _readings(setpoints, 40, lambda v: np.abs(v) * 3e-4)
    _assert_each_setpoint_has_its_own_group(
        group_planned_axis(values, setpoints.size, complete=True), setpoints, values)


def test_incomplete_run_forms_groups_only_for_reached_setpoints():
    planned = np.linspace(0, 1, 100)
    reached = planned[:30]
    values = _readings(reached, 50, _absolute(1e-4))
    _assert_each_setpoint_has_its_own_group(group_planned_axis(values, 100), reached, values)
    # A complete run must reach every planned setpoint.
    complete = group_planned_axis(values, 100, complete=True)
    assert complete.groups is None
    assert complete.reason == "the complete run forms only 30 separate groups for 100 planned setpoints"


def test_jitter_too_large_to_separate_falls_back():
    setpoints = np.linspace(0, 1, 20)
    values = _readings(setpoints, 50, _absolute(0.4 / 19))
    grouping = group_planned_axis(values, 20)
    assert grouping.groups is None
    assert grouping.reason == "the coordinates do not separate cleanly into at most 20 groups"


def test_two_setpoints_closer_than_their_jitter_are_not_merged_in_a_complete_run():
    setpoints = np.array([0.0, 1.0, 2.0, 2.001, 3.0, 4.0])
    values = _readings(setpoints, 30, _absolute(0.01))
    grouping = group_planned_axis(values, setpoints.size, complete=True)
    assert grouping.groups is None
    assert "only 5 separate groups" in grouping.reason


def test_scattered_coordinates_are_never_grouped():
    index = np.arange(5000)
    values = np.unique(((index * 7919) % 100_003) / 100_003)
    assert group_planned_axis(values, 100).groups is None


def test_split_needs_a_clear_break_in_the_gap_sizes():
    # Two candidate partitions: gaps of 1 and 0.6 are too similar to choose.
    values = np.array([0.0, 0.001, 1.001, 1.002, 1.602, 1.603])
    assert group_planned_axis(values, 2).groups is None
    # A clear break at the planned count is accepted.
    separated = np.array([0.0, 0.001, 1.001, 1.002, 1.003])
    assert group_planned_axis(separated, 2).groups.count == 2
    assert PLANNED_GROUP_SEPARATION == 2.0


def test_repeated_exact_readings_are_grouped_from_their_distinct_values():
    # A quantised read-back repeats a few exact values around each setpoint.
    setpoints = np.arange(10.0)
    readings = np.repeat(setpoints, 30) + np.tile([-0.01, 0.0, 0.0, 0.01, 0.0, 0.01], 50)
    distinct = np.unique(readings)
    grouping = group_planned_axis(distinct, 10, complete=True)
    _assert_each_setpoint_has_its_own_group(grouping, setpoints, readings)
    with pytest.raises(ValueError, match="sorted, distinct"):
        group_planned_axis(np.sort(readings), 10)


def test_non_finite_coordinates_fall_back():
    values = np.array([0.0, 0.001, 1.0, 1.001, np.nan])
    grouping = group_planned_axis(values, 2)
    assert grouping.groups is None
    assert grouping.reason == "some coordinates are not finite"


def test_single_planned_setpoint():
    readings = _readings([5.0], 40, _absolute(1e-3))
    grouping = group_planned_axis(readings, 1, complete=True)
    assert grouping.groups.count == 1
    assert grouping.groups.lower[0] == readings[0] and grouping.groups.upper[0] == readings[-1]
    # Readings that form separate groups contradict a single planned setpoint.
    separate = _readings([5.0, 6.0], 40, _absolute(1e-3))
    assert group_planned_axis(separate, 1).groups is None
    # One distinct value, or no plan, needs no grouping and gives no reason.
    for grouping in (group_planned_axis(np.array([5.0]), 1), group_planned_axis(readings, None)):
        assert grouping.groups is None and grouping.reason is None and not grouping.attempted


@pytest.mark.parametrize("dtype", [np.int64, float])
def test_setpoints_at_two_to_the_sixty(dtype):
    # Coordinates exactly representable as floats: multiples of 256 at 2**60.
    base = 2**60
    setpoints = [base + step * 2**20 for step in range(8)]
    readings = np.array(sorted({point + 256 * offset for point in setpoints for offset in range(-3, 4)}),
                        dtype=dtype)
    grouping = group_planned_axis(readings, 8, complete=True)
    assert grouping.groups is not None, grouping.reason
    assert grouping.groups.count == 8
    np.testing.assert_array_equal(grouping.groups.centres, np.array(setpoints, dtype=float))
    np.testing.assert_array_equal(grouping.groups.indices(readings.astype(float)),
                                  np.repeat(np.arange(8), 7))


def test_more_samples_than_planned_disables_grouping():
    values = _readings(np.arange(4.0), 5, _absolute(1e-3))
    x_grouping, y_grouping = planned_axis_groupings(
        (values, np.arange(3.0)), (4, 3), observations=13)
    assert x_grouping.groups is None
    assert x_grouping.reason == "the run has 13 samples, more than the 12 planned"
    assert y_grouping.reason is None and not y_grouping.attempted


def test_cropped_view_is_not_treated_as_complete():
    values = _readings(np.arange(4.0), 5, _absolute(1e-3))
    complete, _ = planned_axis_groupings((values, np.arange(5.0)), (8, 5), observations=40)
    cropped, _ = planned_axis_groupings((values, np.arange(5.0)), (8, 5), observations=40, cropped=True)
    assert complete.groups is None and "complete run" in complete.reason
    assert cropped.groups.count == 4


def test_chooser_counts_groups_and_bins_beyond_them_spatially():
    setpoints = np.linspace(0, 1, 100)
    values = _readings(setpoints, 100, _absolute(1e-4))
    groups = group_planned_axis(values, 100).groups
    assert values.size == 2300
    # Read-back cardinality alone would cut the slow axis to 29 rows.
    assert choose_bin_shape((values.size, 100), max_cells=20_000) == (678, 29)
    assert choose_bin_shape((values.size, 100), max_cells=20_000, planned=(groups, None)) == (100, 100)
    assert choose_bin_shape((values.size, 100), max_cells=2_500, planned=(groups, None)) == (50, 50)
    centres, indices, edges = axis_cell_indices(values, values, 100, groups=groups)
    assert edges is None
    np.testing.assert_array_equal(centres, groups.centres)
    # Fewer bins than groups: spatial bins sized by the group count.
    centres, indices, edges = axis_cell_indices(values, values, 50, groups=groups)
    assert centres.size == 50
    assert len(edges) == centres.size + 1
    assert edges[0] < values.min() and values.max() < edges[-1]
    assert np.all((edges[:-1] < centres) & (centres < edges[1:]))
    np.testing.assert_array_equal(np.bincount(indices), np.full(50, 2 * 23))


def test_grouping_is_cancellable():
    values = _readings(np.linspace(0, 1, 50), 20, _absolute(1e-4))
    calls = []

    def check():
        calls.append(1)
        if len(calls) > 2:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        group_planned_axis(values, 50, check_cancelled=check)


def test_a_few_differing_positions_are_not_read_back_scatter():
    # A second sweep that moved one position is not evidence of jitter.
    few = group_planned_axis(np.array([-1.0, 0.0, 0.9, 1.0]), 3, complete=True)
    assert few.groups is None
    assert few.reason == "4 distinct coordinates are too few to show read-back scatter in 3 groups"
    single = group_planned_axis(np.array([0.0, 2e-12]), 1)
    assert single.groups is None and "too few" in single.reason
    # Three readings per setpoint are.
    assert group_planned_axis(np.array([-1.0, -0.999, -0.998, 1.0, 1.001, 1.002]), 2).groups.count == 2
