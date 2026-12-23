"""Snapshot thumbnails must reduce the same planned cells as the SQL plot."""

import sqlite3
from contextlib import closing

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot.datahandling import heatmap_reduction, snapshot_heatmap
from qplot.datahandling.readonly import load_by_id_read_only
from qplot.datahandling.readSQL import get_runs_via_sql
from qplot.tools import preview_gridding
from qplot.windows._widgets import preview
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


def large_scan(path):
    """Exceed both real SQL thresholds, with 64 sweeps per thumbnail row."""
    rows, columns = 4096, 64
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    with closing(connect(str(path))) as writer:
        experiment = load_or_create_experiment("readback", "synthetic", conn=writer)
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("slow")
        measurement.register_custom_parameter("fast")
        measurement.register_custom_parameter("signal", setpoints=("slow", "fast"))
        measurement.set_shapes({"signal": (rows, columns)})
        with measurement.run(write_in_background=False, in_memory_cache=False) as saver:
            targets = np.geomspace(1., 4., columns)
            for block in range(64):
                slow = np.arange(block * 64, (block + 1) * 64)
                noise = ((np.arange(columns) * 31 + block * 37) % 23 - 11) * 0.0003
                signal = np.rint(100 * np.sin(targets * 5 + block / 9) + block * 2)
                saver.add_result(("slow", np.repeat(slow, columns)),
                                 ("fast", np.tile(targets + noise, 64)),
                                 ("signal", np.tile(signal, 64)))
            return saver.run_id


def test_large_thumbnail_agrees_with_sql_plot(tmp_path, monkeypatch):
    path = tmp_path / "large.db"
    run_id = large_scan(path)
    dataset = load_by_id_read_only(run_id, str(path))
    with closing(dataset.conn):
        worker = make_worker(dataset, force_sql_heatmap=True, max_full_heatmap_points=1,
                             max_heatmap_grid_cells=300_000)
        run_worker(worker)
        assert worker.result.heatmap_planned_binning["x"]["groups"] == 64
        expected = np.asarray(worker.dataGrid, dtype=float).reshape(64, 64, 64).mean(axis=1)

    grids = []
    render = preview.render_heatmap_grid_preview

    def capture(grid, **options):
        grids.append(grid)
        return render(grid, **options)

    monkeypatch.setattr(preview, "render_heatmap_grid_preview", capture)
    metadata = get_runs_via_sql(path)[run_id]
    thumbnail, = preview.generate_run_previews(path, metadata, size=preview.PREVIEW_THUMBNAIL_SIZE)
    assert thumbnail["downsample_strategy"] == "spatial mean"
    grid, = grids
    assert np.isfinite(grid).all(), np.isnan(grid).sum()
    np.testing.assert_array_equal(grid, expected)
    assert thumbnail["image"] == render(expected, size=64, x=worker.axis_data["x"])


@pytest.mark.parametrize(("targets", "return_to_first", "missing_pixels"), [
    ((0,), False, set()),
    ((0, 1), False, set()),
    ((1, 0), False, set()),
    ((0, 1, 2), False, {*range(10), *range(20, 30)}),
    ((2, 1, 0), False, {*range(10, 20), *range(30, 40)}),
    ((0, 1, 2), True, set()),
])
def test_snapshot_framing_counts_sweep_positions(tmp_path, targets, return_to_first, missing_pixels):
    # One acquired row is exact. Jitter in two or three rows exceeds the
    # four-row plan, so use the accepted groups for both count and endpoints.
    records = [(y + (x * 0.001 if len(targets) > 1 else 0), [x],
                [np.inf if len(targets) == 3 and not return_to_first and y == 1 else 10.0 * y + x])
               for y in targets for x in range(5)]
    if return_to_first:
        records.append(records.pop(4))  # Different reading, same first position.
    with heatmap_dataset(tmp_path, arrays=False, planned_shape=(4, 5), records=records) as dataset:
        path = tmp_path / "array_heatmap.db"
        metadata = get_runs_via_sql(path)[dataset.run_id]
        small, = preview.generate_run_previews(path, metadata, size=40)
        queries = []

        def trace(connection):
            if connection is not None:
                connection.set_trace_callback(queries.append)

        large, = preview.generate_run_previews(
            path, dict(metadata, result_count=300_000), size=40, connection_callback=trace,
        )
    assert "downsample_strategy" not in small
    assert large["downsample_strategy"] == "spatial mean"
    endpoints = [sql for sql in queries if "ORDER BY id" in sql and "LIMIT 1" in sql]
    assert len(endpoints) == (2 if len(targets) == 3 else 0)
    for result in (small, large):
        image = result["image"]
        for x in range(40):
            missing = {y for y in range(40) if image.pixelColor(x, y).getRgb()[:3] == (230, 230, 230)}
            assert missing == missing_pixels
    assert small["image"] == large["image"]


def _small_scan(tmp_path, monkeypatch, records, shape, size=16, **kwargs):
    monkeypatch.setattr(preview_gridding, "MAX_PREVIEW_GRID_CELLS", 1)
    with heatmap_dataset(tmp_path, arrays=False, planned_shape=shape, records=records) as dataset:
        path = tmp_path / "array_heatmap.db"
        metadata = get_runs_via_sql(path)[dataset.run_id]
        result, = preview.generate_run_previews(path, metadata, size=size, **kwargs)
        assert result["downsample_strategy"] == "spatial mean"
        return result["image"]


@pytest.mark.parametrize("streaming", [False, True])
def test_descending_partial_readbacks_keep_missing_rows(tmp_path, monkeypatch, streaming):
    # Each axis is jittered, including the row with no finite readings.
    records = [(y + x * 0.001, [x + y * 0.001], [np.inf if y == 2 else 10.0 * y + x])
               for y in (3, 2, 1) for x in (0, 1, 9)]
    queries = []

    def trace(connection):
        if connection is not None:
            if streaming:
                # Seven planning columns and the raw source fit. Eight
                # grouped fields exceed the connection's result width.
                connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 7)
            connection.set_trace_callback(queries.append)

    image = _small_scan(tmp_path, monkeypatch, records, (4, 3), connection_callback=trace)
    assert any("GROUP BY" in sql for sql in queries) == (not streaming)
    assert sum("COUNT(DISTINCT" in sql for sql in queries) == 1
    assert sum("id>" in sql and "id<=" in sql for sql in queries) == 1
    expected = np.array([[np.nan] * 3, [10, 11, 19], [np.nan] * 3, [30, 31, 39]])
    assert image == preview.render_heatmap_grid_preview(expected, size=16, x=[0.002, 1.002, 9.002])


def test_plan_failure_is_not_retried_as_an_aggregation_failure(tmp_path, monkeypatch):
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(1)
        raise sqlite3.OperationalError("planning failed")

    monkeypatch.setattr(snapshot_heatmap, "snapshot_planned_axes", fail)
    records = [(i, np.array([0., 1., 9.]) + i * 0.001, [1, 3, 9]) for i in range(4)]
    with pytest.raises(sqlite3.OperationalError, match="planning failed"):
        _small_scan(tmp_path, monkeypatch, records, (4, 3))
    assert len(attempts) == 1


@pytest.mark.parametrize("reason", ["collision", "distinct", "case"])
def test_rejected_grouping_keeps_spatial_means(tmp_path, monkeypatch, reason):
    # The old spatial bins merge the first two columns and leave a gap.
    records = [(i, np.array([0., 1., 9.]) + i * 0.001, [1, 3, 9]) for i in range(4)]
    if reason == "collision":
        records[-1][1][1] = 0.004
    elif reason == "distinct":
        monkeypatch.setattr(heatmap_reduction, "MAX_PLANNED_AXIS_VALUES", 10)
    else:
        monkeypatch.setattr(heatmap_reduction, "MAX_PLANNED_GROUP_EDGES", 1)
    queries = []

    def trace(connection):
        if connection is not None:
            connection.set_trace_callback(queries.append)

    image = _small_scan(tmp_path, monkeypatch, records, (4, 3), connection_callback=trace)
    assert image == preview.render_heatmap_grid_preview([[2, np.nan, 9]] * 4, size=16)
    distinct = [sql for sql in queries if sql.startswith("SELECT DISTINCT")]
    assert len(distinct) == (0 if reason == "distinct" else 2)
    assert all(sql.endswith("LIMIT 262145") for sql in distinct)
    # Spatial splits use the same SQL tree but own a boundary on its
    # right (>=), unlike planned groups (>). Larger trees stream instead.
    splits = [sql for sql in queries if "CASE WHEN" in sql and "x_group" in sql]
    assert bool(splits) == (reason != "case")
    assert all(" >= " in sql and " > " not in sql for sql in splits)


def test_oversized_axis_reduces_whole_groups_to_pixels(tmp_path, monkeypatch):
    records = [(i, np.array([0., 1., 2., 3., 4., 20.]) + i * 0.001, [1, 3, 9, 11, 5, 7]) for i in range(4)]
    image = _small_scan(tmp_path, monkeypatch, records, (4, 6), size=3)
    assert image == preview.render_heatmap_grid_preview([[2, 10, 6]] * 3, size=3)


def test_cancellation_during_pair_check_stops_before_aggregation(tmp_path, monkeypatch):
    queries = []

    def trace(connection):
        if connection is not None:
            connection.set_trace_callback(queries.append)

    def cancelled():
        return any("id>" in sql and "id<=" in sql for sql in queries)

    records = [(i, np.array([0., 1., 9.]) + i * 0.001, [1, 3, 9]) for i in range(4)]
    with pytest.raises(InterruptedError):
        _small_scan(tmp_path, monkeypatch, records, (4, 3), connection_callback=trace, is_cancelled=cancelled)
    assert any(sql.endswith("LIMIT 32768") for sql in queries)
    assert not any("x_group" in sql for sql in queries)
