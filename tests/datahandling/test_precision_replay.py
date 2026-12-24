"""Bounded transfer of original samples for exact numeric heatmap means."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import numpy as np
import pytest

from qplot.datahandling import trusted_heatmap
from tests._generator_results import finish_steps
from tests.support.datahandling.trusted_heatmap import plan
from tests.support.workers.tiny_heatmap_bins import _SqlExecutor


@pytest.mark.parametrize("transpose", [False, True])
@pytest.mark.parametrize("mask_budget, transferred", [(12, 21), (11, 57)])
def test_precision_replay_limits_transfer_within_mask_budget(monkeypatch, transpose, mask_budget, transferred):
    """Include both ends, an interior residual and an incomplete last page."""
    records = [(x, y, 6) for y in range(6) for x in range(8)]
    for x, y in ((0, 0), (4, 2), (6, 4)):
        records.extend([(x, y, 1e308), (x, y, 1), (x, y, -1e308)])
    records.extend([(0, 0, None), (0, 0, float("inf"))])
    expected = np.full((3, 4), 6.)
    expected[(0, 1, 2), (0, 2, 3)] = 25 / 7
    monkeypatch.setattr(trusted_heatmap, "MAX_GROUPS", 10)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 13)
    monkeypatch.setattr(trusted_heatmap, "MAX_REPLAY_MASK_BYTES", mask_budget)
    pages = []

    class Observe(_SqlExecutor):
        phase = ""

        def report_progress(self, phase, *args, **kwargs):
            self.phase = phase

        def query(self, sql, bindings=()):
            result = super().query(sql, bindings)
            if self.phase == "Refining numerical precision":
                pages.append(len(result.rows))
            return result

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        conn.executemany("INSERT INTO samples(x, y, z) VALUES (?,?,?)", records)
        conn.execute("PRAGMA query_only=ON")
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            Observe(conn), SimpleNamespace(table_name="samples"),
            plan(x="y" if transpose else "x", y="x" if transpose else "y", max_cells=12),
            len(records), False,
        ))
    assert result.matching_count == 57
    np.testing.assert_array_equal(result.grid, expected.T if transpose else expected)
    assert len(pages) == 6 and max(pages) <= 10
    assert sum(pages) == transferred
