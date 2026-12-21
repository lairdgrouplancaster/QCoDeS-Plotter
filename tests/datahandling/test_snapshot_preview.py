"""Observe snapshot preview reads independently of the Qt adapter."""

import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from qplot.datahandling.snapshot_heatmap import spatial_preview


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
        # Override AVG with a failing SQLite function so grouping fails
        # independently of the source query, which would still succeed.
        connection.create_function("AVG", 1, lambda value: 1 / 0)
        with pytest.raises(sqlite3.OperationalError, match="user-defined function"):
            spatial_preview(cursor, "results", "signal", x_axis="x", y_axis="y", grid_shape=None, size=4)
