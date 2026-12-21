"""Every plot reader bins the same read-back run to the same planned grid."""

import sqlite3
from contextlib import closing

import numpy as np
import pytest

import qplot.datahandling.heatmap_reduction as heatmap_reduction
import qplot.datahandling.trusted_heatmap as trusted_heatmap
import qplot.tools.worker as worker_module
from qplot.datahandling.trusted_heatmap import NumericHeatmapPlan, numeric_heatmap
from qplot.tools.heatmap_gridding import UNAVAILABLE_DISTINCT_REASON, group_planned_axis
from tests._generator_results import finish_steps
from tests.support.workers.tiny_heatmap_bins import _SqlExecutor
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)

COLUMNS, ROWS = 30, 20
SETPOINTS = np.linspace(-1.0, 2.0, COLUMNS)


def _records():
    """Slow setpoints exact, fast setpoints read back with deterministic noise."""
    records = []
    for row in range(ROWS):
        index = np.arange(COLUMNS) + row * COLUMNS
        noise = ((((index * 37) % 23) - 11) / 11.0) * 2e-3
        fast = SETPOINTS + noise
        signal = np.cos(SETPOINTS * 2.0) + row * 0.5
        records.append((row * 0.25, fast, signal))
    return records


def _expected():
    grid = np.array([signal for _slow, _fast, signal in _records()])
    return grid, np.arange(ROWS) * 0.25


def _planned_plan(**overrides):
    values = dict(x="fast", y="slow", z="signal", full_limit=1, max_cells=250_000,
                  ranges=(None, None), operations=False, planned=(COLUMNS, ROWS))
    return NumericHeatmapPlan(**(values | overrides))


def _reference_centres(tmp_path, dataset, *, decoded):
    """Planned centres from the stored coordinates, read as the route reads them.

    QCoDeS decodes numeric columns through 15 significant digits, so the
    in-memory route and array records see slightly different coordinates from
    qPlot's raw SQL readers. Each route must match its own reading exactly.
    """
    if decoded:
        values = np.ravel(dataset.cache.data()["signal"]["fast"])
    else:
        with closing(sqlite3.connect(tmp_path / "array_heatmap.db")) as connection:
            values = np.array([row[0] for row in connection.execute(
                f'SELECT fast FROM "{dataset.table_name}"')], dtype=float)
    return group_planned_axis(np.unique(values), COLUMNS).groups.centres


def _trusted(tmp_path, dataset, plan):
    # The trusted helper reads raw REAL values, without QCoDeS's converters.
    with closing(sqlite3.connect(tmp_path / "array_heatmap.db")) as connection:
        return finish_steps(numeric_heatmap(
            _SqlExecutor(connection), dataset, plan, COLUMNS * ROWS, True))


def _check(grid, x_axis, y_axis):
    expected, slow = _expected()
    # QCoDeS stores numeric values as their shortest 15-digit form.
    np.testing.assert_allclose(np.asarray(grid, dtype=float), expected, rtol=1e-14, atol=0)
    np.testing.assert_allclose(x_axis, SETPOINTS, atol=2e-3)
    np.testing.assert_array_equal(y_axis, slow)


@pytest.mark.parametrize("arrays", [False, True])
@pytest.mark.parametrize("route", ["memory", "sql_rows", "sql_grouped"])
def test_worker_routes_agree_on_the_planned_grid(tmp_path, monkeypatch, route, arrays):
    with heatmap_dataset(tmp_path, arrays=arrays, shaped=True, records=_records(),
                         planned_shape=(ROWS, COLUMNS)) as dataset:
        options = {}
        if route != "memory":
            options = dict(force_sql_heatmap=True, max_full_heatmap_points=1)
        if route == "sql_grouped":
            # Force grouped SQL (or two-pass array streaming) means.
            monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 1)
        worker = make_worker(dataset, **options)
        run_worker(worker)
        _check(worker.dataGrid, worker.axis_data["x"], worker.axis_data["y"])
        result = worker.result
        assert result.heatmap_planned_binning == {
            "x": {"planned": COLUMNS, "observed": COLUMNS * ROWS, "groups": COLUMNS}}
        assert result.heatmap_downsample_info["grid_binned"]
        assert result.heatmap_downsample_info["planned_group_columns"] == COLUMNS
        # Every reader centres a cell on the mean of the same distinct values.
        decoded = arrays
        np.testing.assert_array_equal(
            worker.axis_data["x"], _reference_centres(tmp_path, dataset, decoded=decoded))


def test_trusted_numeric_heatmap_bins_to_the_planned_grid(tmp_path):
    with heatmap_dataset(tmp_path, arrays=False, shaped=True, records=_records(),
                         planned_shape=(ROWS, COLUMNS)) as dataset:
        heatmap = _trusted(tmp_path, dataset, _planned_plan())
        _check(heatmap.grid, *heatmap.axes)
        np.testing.assert_array_equal(heatmap.axes[0], _reference_centres(tmp_path, dataset, decoded=False))
        assert heatmap.planned_groups == (COLUMNS, None)
        assert heatmap.planned_binning == {
            "x": {"planned": COLUMNS, "observed": COLUMNS * ROWS, "groups": COLUMNS}}
        # Without a plan, the read-back axis keeps its distinct coordinates.
        unplanned = _trusted(tmp_path, dataset, _planned_plan(planned=None))
        assert unplanned.grid.shape == (ROWS, COLUMNS * ROWS)
        assert unplanned.planned_binning is None


def test_trusted_bounded_grid_uses_planned_counts_for_its_aspect(tmp_path):
    with heatmap_dataset(tmp_path, arrays=False, shaped=True, records=_records(),
                         planned_shape=(ROWS, COLUMNS)) as dataset:
        heatmap = _trusted(tmp_path, dataset, _planned_plan(max_cells=150))
        # 30 x 20 planned setpoints in 150 cells, rather than 600 x 20 read-back positions.
        assert heatmap.grid.shape == (10, 15)


def test_trusted_falls_back_when_distinct_values_are_not_retained(tmp_path, monkeypatch):
    monkeypatch.setattr(trusted_heatmap, "MAX_AXIS_VALUES", 100)
    with heatmap_dataset(tmp_path, arrays=False, shaped=True, records=_records(),
                         planned_shape=(ROWS, COLUMNS)) as dataset:
        heatmap = _trusted(tmp_path, dataset, _planned_plan())
        assert heatmap.planned_groups == (None, None)
        assert heatmap.planned_binning["x"]["reason"] == UNAVAILABLE_DISTINCT_REASON


@pytest.mark.parametrize("route", ["trusted", "snapshot"])
def test_too_many_groups_for_one_query_fall_back(tmp_path, monkeypatch, route):
    monkeypatch.setattr(heatmap_reduction, "MAX_PLANNED_GROUP_EDGES", 10)
    with heatmap_dataset(tmp_path, arrays=False, shaped=True, records=_records(),
                         planned_shape=(ROWS, COLUMNS)) as dataset:
        if route == "trusted":
            heatmap = _trusted(tmp_path, dataset, _planned_plan())
            binning, shape = heatmap.planned_binning, heatmap.grid.shape
        else:
            monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 1)
            worker = make_worker(dataset, force_sql_heatmap=True, max_full_heatmap_points=1)
            run_worker(worker)
            binning, shape = worker.result.heatmap_planned_binning, worker.dataGrid.shape
        assert binning["x"]["reason"] == heatmap_reduction.PLANNED_GROUP_SQL_LIMIT_REASON
        assert shape == (ROWS, COLUMNS * ROWS)
