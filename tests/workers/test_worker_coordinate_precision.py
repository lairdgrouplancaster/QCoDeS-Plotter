"""Distinct QCoDeS coordinates must never become implicit duplicate cells."""

from contextlib import closing

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

import qplot.tools.worker as worker_module
from qplot.datahandling.readonly import load_by_id_read_only
from qplot.datahandling.trusted_live_service import TrustedLiveReadService
from tests.support.windows.complex_line_data import database_state
from tests.support.workers.worker_coordinate_precision import (
    coordinate_dataset as coordinate_dataset,
)
from tests.support.workers.worker_coordinate_precision import (
    coordinate_worker as coordinate_worker,
)
from tests.support.workers.worker_coordinate_precision import (
    run_coordinate_worker as run_coordinate_worker,
)


@pytest.mark.parametrize("shaped", [False, True])
@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize("force_sql,split", [(False, False), (True, False), (True, True)])
def test_collapsed_coordinates_fail_before_publishing_averaged_cells(
    tmp_path, shaped, swapped, force_sql, split,
):
    coordinates = np.array([2**53, 2**53 + 1, 2**53 + 4], dtype=np.int64)
    with coordinate_dataset(tmp_path, coordinates=coordinates, shaped=shaped, split=split) as dataset:
        worker = coordinate_worker(dataset, swapped=swapped, force_sql_heatmap=force_sql)
        finished, errors = run_coordinate_worker(worker)
        assert finished == [False]
        assert len(errors) == 1
        assert "coordinate precision" in str(errors[0])
        assert "distinct values" in str(errors[0])
        assert getattr(worker, "dataGrid", None) is None


@pytest.mark.parametrize("split", [False, True])
def test_rounding_alone_is_rejected_without_claiming_a_collision(tmp_path, split):
    # The first centre rounds down to 2**53 but all three centres stay distinct.
    coordinates = np.array([2**53 + 1, 2**53 + 8, 2**53 + 16], dtype=np.int64)
    with coordinate_dataset(tmp_path, coordinates=coordinates, split=split) as dataset:
        worker = coordinate_worker(dataset, force_sql_heatmap=True)
        finished, errors = run_coordinate_worker(worker)
        assert finished == [False] and worker.result is None
        assert len(errors) == 1
        message = str(errors[0])
        assert "parameter 'fast'" in message
        assert "would round coordinates" in message and "could merge distinct values" in message


@pytest.mark.parametrize("force_sql", [False, True])
@pytest.mark.parametrize("duplicate", [False, True])
def test_large_representable_and_truly_duplicate_coordinates_remain_supported(tmp_path, force_sql, duplicate):
    coordinates = np.array([2**53, 2**53 if duplicate else 2**53 + 8, 2**53 + 16])
    with coordinate_dataset(tmp_path, coordinates=coordinates) as dataset:
        worker = coordinate_worker(dataset, force_sql_heatmap=force_sql)
        assert run_coordinate_worker(worker) == ([True], [])
        expected = [[2, 10], [22, 30]] if duplicate else [[1, 3, 10], [21, 23, 30]]
        np.testing.assert_array_equal(worker.dataGrid, expected)


def test_coordinate_precision_check_remains_cancellable(tmp_path, monkeypatch):
    with coordinate_dataset(tmp_path, coordinates=np.array([0, 1, 2])) as dataset:
        worker = coordinate_worker(dataset)
        checks = []

        def cancel_after_unique():
            checks.append(True)
            if len(checks) == 2:
                worker.cancel()
            original_check()

        original_check = worker.processing._check_cancelled
        monkeypatch.setattr(worker.processing, "_check_cancelled", cancel_after_unique)
        with pytest.raises(worker_module.PlotWorkCancelled):
            worker.processing.checked_coordinates(np.array([2**53, 2**53 + 4]), "fast")


@pytest.mark.parametrize("unsigned", [False, True])
def test_collisions_between_records_with_different_dtypes(tmp_path, unsigned):
    if unsigned:
        coordinates = np.array([2**63 - 1, 2**63, 2**63 + 4096], dtype=np.uint64)
        dtypes = (np.int64, np.uint64)
    else:
        coordinates = np.array([2**53 + 1, 2**53, 2**53 + 4], dtype=np.int64)
        dtypes = (np.int64, np.float64)
    with coordinate_dataset(tmp_path, coordinates=coordinates, split=True, record_dtypes=dtypes) as dataset:
        worker = coordinate_worker(dataset, force_sql_heatmap=True)
        finished, errors = run_coordinate_worker(worker)
        assert finished == [False]
        assert len(errors) == 1 and "coordinate precision" in str(errors[0])
        assert getattr(worker, "dataGrid", None) is None


@pytest.mark.parametrize("discarded_inexact", [False, True])
def test_streaming_precision_guard_after_unique_set_saturates(tmp_path, monkeypatch, discarded_inexact):

    # Each source value is a separate chunk. A one-coordinate limit drops the
    # set before the last sample arrives; no unbounded history may be retained.
    coordinates = np.array([2**53 + 1, 0, 2**53] if discarded_inexact else [0, 2**53, 2**53 + 1])
    monkeypatch.setattr(worker_module, "CANCELLATION_CHUNK_SIZE", 1)
    monkeypatch.setattr(worker_module, "MAX_ARRAY_HEATMAP_AXIS_VALUES", 1)
    with coordinate_dataset(tmp_path, coordinates=coordinates) as dataset:
        worker = coordinate_worker(dataset, force_sql_heatmap=True, max_heatmap_grid_cells=1)
        finished, errors = run_coordinate_worker(worker)
        assert finished == [False]
        assert len(errors) == 1 and "coordinate precision" in str(errors[0])
        assert getattr(worker, "dataGrid", None) is None


def test_unacquired_coordinates_do_not_trigger_precision_error(tmp_path):
    with coordinate_dataset(tmp_path, coordinates=np.array([0, 1, 2])) as dataset:
        worker = coordinate_worker(dataset)
        signal = np.array([[1, 2, 3], [0, 0, 0]])
        data = {"fast": np.array([[0, 1, 2], [2**53, 2**53 + 1, 2**53 + 4]]),
                "slow": np.array([[0, 0, 0], [0, 0, 0]])}
        acquired = np.array([[True, True, True], [False, False, False]])
        axes, _, grid = worker.processing.for_shaped_2d(data, signal, acquired=acquired)
        np.testing.assert_array_equal(axes["x"], [0, 1, 2])
        np.testing.assert_array_equal(grid, [[1, 2, 3]])


def test_numpy_object_scalar_comparison_cannot_hide_coordinate_collision(tmp_path):
    with coordinate_dataset(tmp_path, coordinates=np.array([0, 1, 2])) as dataset:
        worker = coordinate_worker(dataset)
        values = np.array([np.int64(2**53 + 1), np.float64(2**53)], dtype=object)
        with pytest.raises(ValueError, match="coordinate precision"):
            worker.processing.checked_coordinates(values, "fast")


@pytest.mark.parametrize("route", ["buffered", "grouped", "trusted"])
# Two slow rows: each cell budget leaves 4, 3 and 2 bins on the fast axis.
@pytest.mark.parametrize("offsets,cells,swapped", [
    ([0, 1, 2048], 8, False),
    ([0, 1023, 2048], 8, True),
    ([0, 1023, 2048], 4, False),
], ids=["collision", "rounded-centre", "crosses-bin-edge"])
def test_scalar_heatmaps_check_coordinates_before_sql_reduction(
    tmp_path, monkeypatch, route, offsets, cells, swapped,
):
    # A reading just below the midpoint rounds onto the right bin's edge.
    # The extra fractional row also forces mixed SQLite storage types.
    base = 2**60
    xs = [base + offset for offset in offsets] + [base + 4096, 0.5]
    path = tmp_path / "scalar-coordinates.db"
    initialise_or_create_database_at(str(path), journal_mode="WAL" if route == "trusted" else "DELETE")
    with closing(connect(str(path))) as writer:
        experiment = load_or_create_experiment("ticks", "test", conn=writer)
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("slow")
        measurement.register_custom_parameter("fast")
        measurement.register_custom_parameter("signal", setpoints=("slow", "fast"))
        with measurement.run(write_in_background=False, in_memory_cache=False) as saver:
            saver.dataset.add_results([
                {"slow": row, "fast": x, "signal": 10 * row + i}
                for row in range(2) for i, x in enumerate(xs)
            ])
            run_id, guid = saver.dataset.run_id, saver.dataset.guid

    if route == "grouped":
        monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 1)
    protected = database_state(path)
    service = TrustedLiveReadService(path) if route == "trusted" else None
    dataset = None
    try:
        dataset = (service.submit_plot_dataset(guid).wait() if service
                   else load_by_id_read_only(run_id, str(path)))
        axis = "y" if swapped else "x"
        limits = {"max_full_heatmap_points": 1, "max_heatmap_grid_cells": cells}
        # Include the fractional row for the collision case only. Otherwise
        # use exactly three coordinates so the bin boundary is base + 1024.
        ranges = None if offsets[1] == 1 else {axis: (base, base + 2048)}
        worker = coordinate_worker(dataset, swapped=swapped, heatmap_axis_ranges=ranges, **limits)
        finished, errors = run_coordinate_worker(worker)
        assert finished == [False]
        assert len(errors) == 1 and "coordinate precision" in str(errors[0])
        assert worker.result is None and worker._sql_connection is None

        # An out-of-view integer must not block an exact viewport on retry.
        retry = coordinate_worker(dataset, swapped=swapped, **limits,
                                  heatmap_axis_ranges={axis: (base + 1536, base + 4096)})
        assert run_coordinate_worker(retry) == ([True], [])
        np.testing.assert_array_equal(retry.axis_data[axis], [base + 2048, base + 4096])
        expected = np.array([[2, 3], [12, 13]])
        np.testing.assert_array_equal(retry.dataGrid, expected.T if swapped else expected)
    finally:
        if service:
            service.close()
        elif dataset is not None:
            dataset.conn.close()
        assert database_state(path) == protected


@pytest.mark.parametrize("force_sql", [False, True])
def test_two_tick_centres_report_insufficient_render_precision(tmp_path, force_sql):
    with coordinate_dataset(tmp_path, coordinates=np.array([2**53, 2**53 + 4, 2**53 + 8])) as dataset:
        worker = coordinate_worker(dataset, force_sql_heatmap=force_sql)
        finished, errors = run_coordinate_worker(worker)
        assert finished == [False] and len(errors) == 1
        assert "display precision" in str(errors[0])
