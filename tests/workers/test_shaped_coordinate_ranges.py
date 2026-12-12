"""Planned heatmap shapes must not erase differing acquired coordinates."""

import numpy as np
import pytest

from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("direction", [-1., 1.])
@pytest.mark.parametrize("scale", [1., 1e-309, 1e-320, 1e308])
def test_shaped_heatmap_retains_nonrectilinear_record_coordinates(
        tmp_path, axis, direction, scale):
    multiplier = direction * scale
    records = [
        (0., np.array([-1., 0., 1.]) * multiplier, np.array([1., 2., 3.])),
        (1., np.array([-1., 0., .9]) * multiplier, np.array([4., 5., 6.])),
    ]
    with heatmap_dataset(tmp_path, arrays=True, shaped=True, records=records) as dataset:
        worker = make_worker(dataset)
        if axis == "y":
            worker.axes_dict = {"x": "slow", "y": "fast", "z": "signal"}
        run_worker(worker)
        coordinates = np.array([-1., 0., .9, 1.]) * multiplier
        order = np.argsort(coordinates)
        expected = np.array([[1., 2., np.nan, 3.], [4., 5., 6., np.nan]])[:, order]
        np.testing.assert_array_equal(worker.axis_data[axis], coordinates[order])
        np.testing.assert_array_equal(worker.axis_data["y" if axis == "x" else "x"], [0., 1.])
        np.testing.assert_array_equal(worker.dataGrid, expected if axis == "x" else expected.T)
        assert np.count_nonzero(np.isfinite(worker.dataGrid)) == 6
        # The QCoDeS fixture also checks unchanged protected source bytes.


@pytest.mark.parametrize("base, delta", [
    (0., 0.),
    (0., 5e-13),
    (0., 2e-12),
    (1e12, .125),
])
def test_single_channel_preserves_each_recorded_position(tmp_path, base, delta):
    # A single representative gives no scale for an absolute tolerance.
    # Even a change smaller than 1e-12 can be the entire acquired range.
    records = [(0., [base], [7.]), (1., [base + delta], [11.])]
    with heatmap_dataset(tmp_path, records=records, planned_shape=(2, 1)) as dataset:
        worker = make_worker(dataset)
        run_worker(worker)
        np.testing.assert_array_equal(worker.axis_data["x"], [base, base + delta] if delta else [base])
        expected = [[7., np.nan], [np.nan, 11.]] if delta else [[7.], [11.]]
        np.testing.assert_array_equal(worker.dataGrid, expected)


@pytest.mark.parametrize("arrays, shaped", [(False, True), (True, False), (True, True)])
@pytest.mark.parametrize("case", ["exchange", "repeat", "new"])
def test_neighbouring_channels_in_nonuniform_sweep_keep_their_samples(
        tmp_path, arrays, shaped, case):
    hz = 20_000_000_000.
    channels = [0., hz, hz + 1.]
    second = {
        "exchange": [0., hz + 1., hz],
        "repeat": [0., hz, hz],
        "new": [0., hz - 1., hz + 1.],
    }[case]
    records = [(3., channels, [1., 2., 3.]), (9., second, [10., 20., 40.])]
    if case == "new":
        expected_x = [0., hz - 1., hz, hz + 1.]
        expected = [[1., np.nan, 2., 3.], [10., 20., np.nan, 40.]]
    else:
        expected_x = channels
        expected = [[1., 2., 3.], [10., 30., np.nan] if case == "repeat" else [10., 40., 20.]]
    with heatmap_dataset(tmp_path, arrays=arrays, shaped=shaped, records=records) as dataset:
        worker = make_worker(dataset)
        run_worker(worker)
        np.testing.assert_array_equal(worker.axis_data["x"], expected_x)
        np.testing.assert_array_equal(worker.axis_data["y"], [3., 9.])
        np.testing.assert_array_equal(worker.dataGrid, expected)
