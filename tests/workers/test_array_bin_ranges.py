"""Bounded array heatmaps retain bins across finite coordinate ranges."""

import numpy as np
import pytest

import qplot.tools.worker as worker_module
from qplot.datahandling.qcodes_cache import update_cache_parameter_data
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


@pytest.mark.parametrize("route", ["memory", "buffered", "streamed", "grouped"])
@pytest.mark.parametrize("axis", ["x", "y"])
@pytest.mark.parametrize("scale", [1., 1e-309, 1e-320, 1e308])
def test_array_bin_means_and_centres_preserve_coordinate_scale(
        tmp_path, monkeypatch, route, axis, scale):
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS",
                        1 if route in ("streamed", "grouped") else 1000)
    coordinates = np.array([-1., 0., 1.])
    fast = coordinates * (scale if axis == "x" else 1.)
    slow = coordinates * (scale if axis == "y" else 1.)
    records = [(coordinate, fast, np.array([1., 3., 5.]) + 100 * index)
               for index, coordinate in enumerate(slow)]
    with heatmap_dataset(tmp_path, arrays=route != "grouped", shaped=False, records=records) as dataset:
        if route == "memory":
            full = make_worker(dataset)
            run_worker(full)
            assert not full.loaded_from_sql_heatmap
            assert update_cache_parameter_data(
                dataset.cache, "signal", full.updated_read_status, full.updated_write_status, full.cache_data,
            )
        worker = make_worker(dataset, read_data=route != "memory", force_sql_heatmap=route != "memory",
                             max_full_heatmap_points=4 if route == "memory" else 1,
                             max_heatmap_grid_cells=4, max_heatmap_grid_side=2)
        run_worker(worker)
        assert worker.loaded_from_sql_heatmap == (route != "memory")
        assert worker.aggregated_heatmap_source == (route in ("streamed", "grouped"))
        np.testing.assert_array_equal(worker.dataGrid, [[1., 4.], [151., 154.]])
        for name in ("x", "y"):
            # Three unit-spaced cell centres span edges [-1.5, 1.5].
            # Splitting that extent at zero gives the same centres for
            # scalar SQL records and for all array routes.
            expected = np.array([-.75, .75]) * (scale if name == axis else 1.)
            np.testing.assert_array_equal(worker.axis_data[name], expected)
        # The real-QCoDeS fixture separately verifies protected source hashes.
