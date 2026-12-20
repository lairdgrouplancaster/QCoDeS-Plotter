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
