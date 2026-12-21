"""Try to falsify a proposed planned grid with the original observations."""

import sqlite3
from contextlib import closing

import numpy as np
import pytest

import qplot.datahandling.trusted_heatmap as trusted_heatmap
import qplot.tools.worker as worker_module
from qplot.datahandling.trusted_heatmap import NumericHeatmapPlan, numeric_heatmap
from qplot.tools.plot_processing import PlotProcessingInput
from tests._generator_results import finish_steps
from tests.support.workers.tiny_heatmap_bins import _SqlExecutor
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


def _scan(points, offsets, *, relative=False, snake=False):
    scan = np.asarray(points)[None, :] + np.asarray(offsets)[:, None] * (
        np.asarray(points)[None, :] if relative else 1)
    if snake:
        scan[1::2] = scan[1::2, ::-1]
    return scan


def _gap_scan(gap):
    # The largest internal gap is one unit in the distant third group.
    # Vary the first split independently of its neighbouring spreads.
    near = np.array([0., 0.01, 0.02])
    return np.column_stack([near, near + 0.02 + gap, [50., 50.125, 51.125]])


OFFSETS = [-0.01, 0.0, 0.01, 0.02]
CLOSE = _scan([0, 1, 1.001, 4], OFFSETS)
# A stepped change in the first read-back hides the lost split at 1.001.
FALSE_SPLIT = CLOSE.copy()
FALSE_SPLIT[2:, 0] += 0.3
# One point shifts to the other cluster, leaving enough cells in the grid
# overall. A sample-count check alone cannot detect the duplicate.
CHANGED = _scan([0, 1, 4], OFFSETS)
CHANGED[-1, 1] = 0.025


DRIFT = _scan([0, 10], [-0.01, 0., 0.01] * 2)
DRIFT[3:, 0] += 0.3


@pytest.mark.parametrize("scan, shape, accepted", [
    pytest.param(DRIFT, (6, 2), False, id="extra-cluster-without-collision"),
    pytest.param(_scan([0], [0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 13, 19]),
                 (13, 1), False, id="skewed-singleton"),
    pytest.param(_scan([0.], np.arange(7) * 1e307), (7, 1), True, id="overflowing-offset-sum"),
    pytest.param(_scan(np.arange(1024) * 10, [-1, 0, 1]), (3, 1024), True, id="last-sql-split"),
    pytest.param(_scan(np.arange(1025) * 10, [-1, 0, 1]), (3, 1025), False, id="over-sql-limit"),
    pytest.param(CLOSE, (4, 4), False, id="overlap-complete"),
    pytest.param(CLOSE, (6, 4), False, id="overlap-incomplete"),
    pytest.param(FALSE_SPLIT, (4, 4), False, id="false-split-complete"),
    pytest.param(CHANGED, (6, 3), False, id="changed-sweep"),
    pytest.param(CLOSE, (6, 3), False, id="wrong-plan"),
    pytest.param(_scan([0, 1, 1.001, 5], np.array(OFFSETS) / 1000), (4, 4), True, id="tiny-step"),
    pytest.param(_scan([0, 1, 2], [0, 0, 0.001]), (3, 3), False, id="two-distinct"),
    pytest.param(_scan([0, 10, 50], [-1, 0, 1]), (3, 3), True, id="integers"),
    pytest.param(_scan([2**60, 2**60 + 2**20], [-256, 0, 256]), (3, 2), True, id="large-integers"),
    pytest.param(_scan([0], OFFSETS), (4, 1), True, id="singleton"),
    pytest.param(_gap_scan(1.9999), (3, 3), False, id="below-twice-gap"),
    pytest.param(_gap_scan(2.0001), (3, 3), True, id="above-twice-gap"),
    pytest.param(_scan([0, 5.9999], [-1, 0, 1]), (3, 2), False, id="below-twice-spread"),
    pytest.param(_scan([0, 6.0001], [-1, 0, 1]), (3, 2), True, id="above-twice-spread"),
    pytest.param(_scan([1., 2., 1000.], OFFSETS, relative=True), (4, 3), True, id="relative-log"),
    pytest.param(_scan([-3, 0, 4], OFFSETS, snake=True), (6, 3), True, id="mixed-sign-snake"),
])
def test_planned_grid_never_combines_observations(tmp_path, monkeypatch, scan, shape, accepted):
    rows, columns = scan.shape
    signals = np.arange(scan.size).reshape(scan.shape)
    slow = np.repeat(np.arange(rows), columns)
    data = {"fast": scan.ravel(), "slow": slow, "signal": signals.ravel()}
    records = list(zip(range(rows), scan, signals, strict=True))
    with heatmap_dataset(tmp_path, arrays=False, records=records, planned_shape=shape) as dataset:
        processor = make_worker(dataset).processing
        processor.prepare(PlotProcessingInput(data, {"signal": scan.size}, shape))
        results = {"processor": (processor.axis_data["x"], processor.dataGrid)}
        for route, limit in (("buffered", scan.size), ("grouped", scan.size - 1)):
            monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", limit)
            worker = make_worker(dataset, force_sql_heatmap=True, max_full_heatmap_points=1)
            run_worker(worker)
            results[route] = worker.axis_data["x"], worker.dataGrid
        monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 2 if columns < 100 else 32768)
        plan = NumericHeatmapPlan("fast", "slow", "signal", 1, 250_000, (None, None), False, shape[::-1])
        with closing(sqlite3.connect(tmp_path / "array_heatmap.db")) as connection:
            heatmap = finish_steps(numeric_heatmap(_SqlExecutor(connection), dataset, plan, scan.size, True))
        results["trusted"] = heatmap.axes[0], heatmap.grid

    expected = columns if accepted else np.unique(scan).size
    assert {route: len(x) for route, (x, _) in results.items()} == dict.fromkeys(results, expected)
    for route, (x, grid) in results.items():
        np.testing.assert_array_equal(x, results["processor"][0], err_msg=route)
        grid = np.asarray(grid, dtype=float)
        assert np.isfinite(grid).sum() == scan.size, route
        if accepted:
            np.testing.assert_array_equal(grid, np.take_along_axis(signals, scan.argsort(), axis=1))
        else:
            np.testing.assert_array_equal(grid[slow, np.searchsorted(x, scan.ravel())], signals.ravel())


@pytest.mark.parametrize("base, step", [(0., 0.125), (float(2**60), 256.), (-1., 2**-52)])
def test_sql_case_has_the_same_closed_boundary_as_memory(base, step):
    from qplot.datahandling.heatmap_reduction import planned_group
    from qplot.tools.heatmap_gridding import PlannedAxisGroups

    centres = base + np.arange(5) * step
    groups = PlannedAxisGroups(centres, centres, centres)
    edges = groups.thresholds
    values = np.concatenate([np.nextafter(edges, -np.inf), edges, np.nextafter(edges, np.inf)])
    expression, bindings = planned_group("x", edges)
    with closing(sqlite3.connect(":memory:")) as db:
        assigned = [db.execute(f"SELECT {expression} FROM (SELECT ? AS x)",
                               (*bindings, value)).fetchone()[0] for value in values]
    np.testing.assert_array_equal(assigned, groups.indices(values))


def test_distinct_budget_is_independent_of_reader():
    from qplot.tools.heatmap_gridding import (
        MAX_PLANNED_AXIS_VALUES,
        planned_axis_groupings,
    )

    n = MAX_PLANNED_AXIS_VALUES
    for count in (n, n + 1):
        x = np.r_[np.arange(n // 2), 1_000_000 + np.arange(count - n // 2)]
        grouping, _ = planned_axis_groupings((x, np.arange(n)), (2, n), observations=count)
        assert (grouping.groups is not None) == (count == n)


def test_long_parameter_name_does_not_change_grouping_at_the_sql_byte_limit():
    from qplot.datahandling.heatmap_reduction import (
        MAX_PLANNED_GROUP_SQL_BYTES,
        planned_group,
    )

    name = '"' + "instrument_channel_readback_" * 5 + '"'
    result = planned_group(name, np.arange(1023) + 0.5)
    assert result is not None
    expression, bindings = result
    assert len(expression.encode()) <= MAX_PLANNED_GROUP_SQL_BYTES
    assert len(bindings) == 1023
    with closing(sqlite3.connect(":memory:")) as db:
        rows = db.execute(f"SELECT {expression} FROM (SELECT 0 AS {name} UNION ALL SELECT 1023)",
                          bindings).fetchall()
    assert rows == [(0,), (1023,)]


def test_trusted_pair_check_is_paged_cancellable_and_checks_cross_page_collisions():
    from types import SimpleNamespace

    class Executor(_SqlExecutor):
        cancelled = False

        def check_cancelled(self):
            if self.cancelled:
                raise InterruptedError

        def query(self, sql, bindings=()):
            assert sql.startswith("SELECT ")
            if sql.startswith('SELECT "fast", "slow"'):
                assert "id>? AND id<=?" in sql and sql.endswith("LIMIT ?")
                assert bindings[1] - bindings[0] <= bindings[-1] <= 32_768
                pages.append(bindings[:2])
            return super().query(sql, bindings)

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, fast, slow, signal)")
        db.executemany("INSERT INTO readings VALUES (?, ?, ?, ?)", [
            (1, 0., 0, 1), (2, 1., 0, 2), (3, 0.001, 1, 3),
            (4, 1.001, 1, 4), (5, 1.002, 2, 5), (32769, 0.002, 0, 6)])
        db.execute("PRAGMA query_only=ON")
        executor = Executor(db)
        plan = NumericHeatmapPlan("fast", "slow", "signal", 1, 100, (None, None), False, (2, 3))
        dataset = SimpleNamespace(table_name="readings")
        pages = []
        work = numeric_heatmap(executor, dataset, plan, 32769, False)
        while not pages:
            next(work)
        executor.cancelled = True
        with pytest.raises(InterruptedError):
            next(work)
        assert pages == [(0, 32768)]
        executor.cancelled = False
        pages.clear()
        result = finish_steps(numeric_heatmap(executor, dataset, plan, 32769, False))
        assert pages == [(0, 32768), (32768, 32769)]
        assert result.planned_groups == (None, None)
        assert np.isfinite(result.grid).sum() == 6


def test_streamed_array_rejects_collision_before_reducing_for_display(tmp_path, monkeypatch):
    records = [(i, values, np.arange(3) + 3 * i) for i, values in enumerate(CHANGED)]
    with heatmap_dataset(tmp_path, arrays=True, records=records, planned_shape=(6, 3)) as dataset:
        monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 1)
        worker = make_worker(dataset, force_sql_heatmap=True, max_full_heatmap_points=1,
                             max_heatmap_grid_cells=6)
        run_worker(worker)
        assert "same planned cell" in worker.result.heatmap_planned_binning["x"]["reason"]
        assert worker.dataGrid.size <= 6
