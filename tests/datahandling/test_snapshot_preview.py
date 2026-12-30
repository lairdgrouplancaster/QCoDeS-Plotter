"""Observe snapshot preview reads independently of the Qt adapter."""

import sqlite3
import subprocess
import sys
from contextlib import closing

import numpy as np
import pytest

from qplot.datahandling.snapshot_heatmap import spatial_preview
from qplot.datahandling.snapshot_preview import column_types, read_parameter


@pytest.mark.parametrize("offset", [2**60, -(2**60)])
@pytest.mark.parametrize("streaming", [False, True])
def test_wide_companion_preserves_the_two_measured_sweep_positions(offset, streaming):
    with closing(sqlite3.connect(":memory:")) as db:
        cursor = db.cursor()
        cursor.execute("CREATE TABLE results(id INTEGER PRIMARY KEY, x NUMERIC, y REAL, z REAL)")
        cursor.executemany(
            "INSERT INTO results(x, y, z) VALUES (?, ?, ?)",
            [(offset + x, y + x * .001, 10 * y + x) for y in (0, 1) for x in range(5)],
        )
        types = column_types(cursor, "results")
        if streaming:
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 7)
        expected = np.array([[0, 1, 2, 3, 4], [10, 11, 12, 13, 14]]) / 14
        for hint in (10, 300_000):
            result = read_parameter(
                cursor, "results", {"result_count": hint, "setpoint_shape": (4, 5)},
                "z", ["y", "x"], 40, types=types,
            )
            assert result.spatial_mean == (hint > 10)
            grid = result.cells.values
            np.testing.assert_allclose((grid - np.min(grid)) / np.ptp(grid), expected)


@pytest.mark.parametrize("streaming", [False, True])
def test_each_heatmap_uses_its_own_acquired_positions(streaming):
    with closing(sqlite3.connect(":memory:")) as db:
        cursor = db.cursor()
        cursor.execute("CREATE TABLE results(id INTEGER PRIMARY KEY, x NUMERIC, y NUMERIC, z NUMERIC, a NUMERIC)")
        cursor.executemany(
            "INSERT INTO results(x,y,z,a) VALUES (?,?,?,?)",
            [(x + offset, y, None if offset else x, x if offset else None)
             for y in range(3) for offset in (0, 2**60) for x in range(3)],
        )
        types = column_types(cursor, "results")
        if streaming:
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 7)
        for hint in (18, 50_004):
            for name in ("z", "a"):
                preview = read_parameter(cursor, "results", {"result_count": hint}, name,
                                         ["y", "x"], 40, types=types)
                assert preview.spatial_mean == (hint > 18)
                np.testing.assert_array_equal(preview.cells.values, [[0, 1, 2]] * 3)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("spread", [0., 0.0625])
def test_adjacent_real_means_preserve_relative_colour(streaming, spread):
    from qplot.tools.preview_raster import normalised_grid

    with closing(sqlite3.connect(":memory:")) as db:
        cursor = db.cursor()
        cursor.execute("CREATE TABLE results(id INTEGER PRIMARY KEY, x NUMERIC, y NUMERIC, z NUMERIC)")
        low = 0.25
        high = float(np.nextafter(low, np.inf))
        cursor.executemany("INSERT INTO results(x,y,z) VALUES (?,0,?)",
                           [(0, low), (1, low - spread), (1, high + spread), (2, high)] * 12501)
        if streaming:
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 7)
        result = spatial_preview(cursor, "results", "z", x_axis="x", y_axis="y", grid_shape=None, size=40)
        np.testing.assert_array_equal(normalised_grid(result.values), [[0, .5, 1]])


def test_ineligible_counter_plan_skips_type_scans():
    with closing(sqlite3.connect(":memory:")) as db:
        cursor = db.cursor()
        cursor.execute("CREATE TABLE results(id INTEGER PRIMARY KEY, x NUMERIC, y NUMERIC, z NUMERIC)")
        cursor.executemany("INSERT INTO results(x,y,z) VALUES (?,?,?)",
                           [(2**60 + i, 2**60 + i, i) for i in range(10)])
        sql = []
        db.set_trace_callback(sql.append)
        spatial_preview(cursor, "results", "z", x_axis="x", y_axis="y", grid_shape=(2, 2), size=40)
        assert not any("SELECT 1 FROM" in query and "typeof(" in query for query in sql)


def test_snapshot_reduction_runs_without_importing_qt():
    result = subprocess.run(
        [sys.executable, "-c", """
import sqlite3
import sys
from contextlib import closing
from qplot.datahandling.snapshot_preview import column_types, read_parameter

with closing(sqlite3.connect(":memory:")) as connection:
    cursor = connection.cursor()
    cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, x REAL, y REAL, signal REAL)")
    cursor.executemany("INSERT INTO results (x, y, signal) VALUES (0, 0, ?)", [(1,), (3,)])
    for hint in (2, 300_000):
        result = read_parameter(
            cursor, 'results', {'result_count': hint}, 'signal', ['y', 'x'], size=4,
            types=column_types(cursor, 'results'),
        )
        assert result.spatial_mean == (hint > 2)
        assert result.cells.values.size == 1
assert not {'PyQt6', 'pyqtgraph', 'qplot.windows'}.intersection(sys.modules)
"""],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("phase", ["grouping", "replay", "streaming"])
def test_interrupted_query_cannot_restart_or_replan(phase):
    with closing(sqlite3.connect(":memory:")) as connection:
        cursor = connection.cursor()
        cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, x REAL, y REAL, signal REAL)")
        cursor.executemany("INSERT INTO results (x, y, signal) VALUES (0, 0, ?)", [(1e308,), (1.,), (-1e308,)])
        if phase == "streaming":
            connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 7)
        queries = []
        connection.set_trace_callback(queries.append)

        def cancel():
            if not queries or "x_group" not in queries[-1]:
                return 0
            return int(("GROUP BY" in queries[-1]) == (phase == "grouping"))

        connection.set_progress_handler(cancel, 1)
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            spatial_preview(cursor, "results", "signal", x_axis="x", y_axis="y", grid_shape=None, size=4)

    assert sum("COUNT(DISTINCT" in sql for sql in queries) == 1
    assert sum("GROUP BY" in sql for sql in queries) == (phase != "streaming")
    assert sum("x_group" in sql and "GROUP BY" not in sql for sql in queries) == (phase != "grouping")


def test_unrelated_sql_failure_propagates_without_streaming():
    with closing(sqlite3.connect(":memory:")) as connection:
        cursor = connection.cursor()
        cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, x REAL, y REAL, signal REAL)")
        cursor.execute("INSERT INTO results (x, y, signal) VALUES (0, 0, 1)")
        # Override TOTAL with a failing SQLite function so grouping fails
        # independently of the source query, which would still succeed.
        queries = []
        connection.set_trace_callback(queries.append)
        connection.create_function("TOTAL", 1, lambda value: 1 / 0)
        with pytest.raises(sqlite3.OperationalError, match="user-defined function"):
            spatial_preview(cursor, "results", "signal", x_axis="x", y_axis="y", grid_shape=None, size=4)
        assert any("TOTAL(z_value)" in sql and "GROUP BY" in sql for sql in queries)
        assert not any("x_group" in sql and "GROUP BY" not in sql for sql in queries)
