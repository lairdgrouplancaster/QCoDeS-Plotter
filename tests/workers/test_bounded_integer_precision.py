"""Bounded means round acquired integer values only after accumulation."""
from fractions import Fraction

import numpy as np
import pytest

import qplot.tools.worker as worker_module
from qplot.tools.finite_means import FiniteBinMeans
from tests.support.workers.measurement_routes import assert_counter_mean
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


@pytest.mark.parametrize("route", ["memory", "buffered", "streamed"])
@pytest.mark.parametrize("values", [
    (2**63 + 1, -2**63), (2**63, -(2**63) + 1), (2**53 + 1, 2**53 + 2),
    (2**51, 2**51, 2**51, 2**51 + 1, 2**51 + 1),
])
def test_real_bounded_integer_mean(tmp_path, monkeypatch, route, values):
    records = [(0, [0], np.array([v], dtype=np.uint64 if v >= 2**63 else np.int64))
               for v in values]
    records.extend([(1000, [1000], np.array([3], dtype=np.int64)),
                    (2000, [2000], np.array([3], dtype=np.int64))])
    if route == "streamed":
        monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 1)
    monkeypatch.setattr(worker_module, "CANCELLATION_CHUNK_SIZE", 1)
    with heatmap_dataset(tmp_path, shaped=False, records=records) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=route != "memory",
                             max_full_heatmap_points=4, max_heatmap_grid_cells=4)
        run_worker(worker)
        assert_counter_mean(worker.dataGrid[0, 0], values)
        assert np.isnan(worker.dataGrid[0, 1])
        assert worker.dataGrid[1, 1] == 3
        assert worker.aggregated_heatmap_source == (route == "streamed")


@pytest.mark.parametrize("values", [
    np.array([2**53 + 1, 2**53 + 2], dtype=np.int64),
    np.array([2**63 + 1, -(2**63)], dtype=object),
    np.array([2**51, 2**51, 2**51, 2**51 + 1, 2**51 + 1], dtype=np.int64),
])
def test_cross_chunk_exact_replay_keeps_recorded_values(values):
    original = values.copy()
    means = FiniteBinMeans((1, 1))
    indices = (np.array([0]), np.array([0]))
    for value in values:
        means.add(indices, np.array([value], dtype=values.dtype))
    assert means.begin_exact_replay()
    for value in values:
        means.replay(indices, np.array([value], dtype=values.dtype))
    assert_counter_mean(means.means()[0, 0], values.tolist())
    np.testing.assert_array_equal(values, original)


def test_integer_sum_risk_survives_later_floating_record():
    parts = [np.array([2**51], dtype=np.int64)] * 3
    parts += [np.array([2**51 + 1], dtype=np.int64), np.array([2**51 + 1.], dtype=float)]
    indices = (np.array([0]), np.array([0]))
    means = FiniteBinMeans((1, 1))
    for part in parts:
        means.add(indices, part)
    assert means.begin_exact_replay()
    for part in parts:
        means.replay(indices, part)
    assert_counter_mean(means.means()[0, 0], [part[0].item() for part in parts])


def test_integer_exact_replay_remains_cancellable():
    cancelled = False
    def check():
        if cancelled:
            raise InterruptedError("cancelled")
    means = FiniteBinMeans((1, 1), check)
    indices = (np.array([0]), np.array([0]))
    means.add(indices, np.array([2**63 + 1], dtype=np.uint64))
    assert means.begin_exact_replay()
    cancelled = True
    with pytest.raises(InterruptedError):
        means.replay(indices, np.array([2**63 + 1], dtype=np.uint64))


@pytest.mark.parametrize("route", ["full", "buffer", "stream", "trusted"])
@pytest.mark.parametrize("encoding,offset", [
    ("scalar", -(2**60)), ("singleton", 2**63 + 7),
])
def test_heatmap_uses_exact_ticks_across_readers(tmp_path, monkeypatch, route, encoding, offset):
    from contextlib import ExitStack, closing

    from qplot.datahandling import trusted_heatmap
    from qplot.datahandling.readonly import load_by_id_read_only
    from qplot.datahandling.trusted_live_service import TrustedLiveReadService
    from qplot.tools.plot_csv import csv_numeric_text
    from tests.support.datahandling.trusted_plot import protected_state
    from tests.support.workers.measurement_routes import write_records

    path = tmp_path / "ticks.db"
    ticks = [1, 2, 7, 7, 10, 13, 13, 14]
    values = np.array([offset + v for v in ticks], dtype=np.int64 if offset < 0 else np.uint64)
    rows = np.array([0, 0, 0, 0, 1, 1, 1, 1])
    columns = np.array([0, 1, 2, 2, 0, 1, 1, 1])
    records = [(rows[i:i+3], columns[i:i+3], values[i:i+3]) for i in (0, 3, 6)]
    live = route == "trusted"
    run_id, guid = write_records(path, records, encoding, live=live)
    before = protected_state(path)
    if route in {"stream", "trusted"}:
        monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 2)
        monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 3)
    with ExitStack() as stack:
        if live:
            service = stack.enter_context(closing(TrustedLiveReadService(path)))
            dataset = service.submit_plot_dataset(guid).wait()
        else:
            dataset = load_by_id_read_only(run_id, str(path))
            stack.callback(dataset.conn.close)

        limits = dict(max_full_heatmap_points=100 if route == "full" else 1, max_heatmap_grid_cells=8)
        for crop in (None, {"x": (1., 2.)}, None):
            if route == "full" and crop is not None:
                continue
            worker = make_worker(dataset, heatmap_axis_ranges=crop, **limits)
            run_worker(worker)
            assert worker.loaded_from_sql_heatmap == (route != "full")
            grid = worker.dataGrid
            for j, i in np.ndindex(grid.shape):
                col = i + int(crop is not None)
                group = [int(v) for v in values[(rows == j) & (columns == col)]]
                if not group:
                    assert np.isnan(grid[j, i])
                    continue
                assert_counter_mean(grid[j, i], group)
                if len(group) == 1:
                    assert Fraction(csv_numeric_text(grid[j, i])) == group[0]
    assert protected_state(path) == before
