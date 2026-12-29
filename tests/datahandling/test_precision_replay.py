"""Bounded transfer of original samples for exact numeric heatmap means."""

import sqlite3
from contextlib import closing
from decimal import Decimal, localcontext
from fractions import Fraction
from math import isqrt
from types import SimpleNamespace

import numpy as np
import pytest

from qplot.datahandling import trusted_heatmap
from qplot.datahandling.trusted_live import TrustedLiveResultLimitError
from tests._generator_results import finish_steps
from tests.support.datahandling.trusted_heatmap import plan
from tests.support.workers.tiny_heatmap_bins import (
    RecordingHeatmapExecutor,
    _SqlExecutor,
)


@pytest.mark.parametrize("values, encoded, replay", [
    pytest.param([0, 1, 2, 3], [4], False, id="all-integer"),
    pytest.param([.125, .25, .375, .5], [20], False, id="all-fractional"),
    pytest.param([0., 1., 2., 3.], [0], False, id="integral-reals"),
    pytest.param([.5, 1., 2., .25], [10], False, id="no-integer-storage"),
    pytest.param([.125, .25, .375, 0], [16], True, id="one-zero"),
    pytest.param([.125, .25, .375, .5, 1., 0], [20, 1], True, id="late-zero"),
    pytest.param([1, 2, 3, 4, .125, .25], [4, 6], True, id="short-fractional-tail"),
    pytest.param([2**51, 2**51 + .5, 2**51 + .5], [9], True, id="fractional-residual"),
    pytest.param([2**63 - 1, 1., 2., 3.], [1], True, id="largest-sqlite-integer"),
    pytest.param([2**53 + 1, 2**53 + 3, 2., .25], [7], True, id="large-integers"),
    pytest.param([1e308, 1, -1e308, np.inf], [11], True, id="cancelling"),
    pytest.param([1, None, np.inf, .125], [6], True, id="missing-and-infinite"),
])
def test_single_precision_statistic_per_group(monkeypatch, values, encoded, replay):
    """Each page contributes once, even if its last reading changes the replay decision."""
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 4)
    groups = []

    class Observe(RecordingHeatmapExecutor):
        def query(self, sql, bindings=()):
            result = super().query(sql, bindings)
            if self.phase == "Building heatmap":
                groups.extend(result.rows)
            return result

    with closing(sqlite3.connect(":memory:")) as db:
        # No affinity on z, so 0 and 0.0 retain different SQLite storage classes.
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (0,0,?)", ((v,) for v in values))
        db.execute("PRAGMA query_only=ON")
        executor = Observe(db)
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            executor, SimpleNamespace(table_name="samples"), plan(), len(values), True,
        ))
    finite = [v for v in values if v is not None and np.isfinite(v)]
    assert result.matching_count == len(finite)
    reference = sum(map(Fraction, finite)) / len(finite)
    with localcontext() as context:
        context.prec = 34
        expected = Decimal(reference.numerator) / Decimal(reference.denominator)
    assert result.grid[0, 0] == expected
    assert float(result.grid[0, 0]) == float(reference)
    assert executor.replay_sizes == ([len(finite)] if replay else [])
    assert executor.group_sizes == [1] * len(encoded)
    # Two keys, total, count, extrema and one integer for both precision counts.
    assert [len(row) for row in groups] == [7] * len(encoded)
    assert [row[-1] for row in groups] == encoded


def test_reject_unsafe_precision_sum_before_grouping(monkeypatch):
    # Exercise an oversized future page limit with one occupied ID.
    span = isqrt(2**63) + 1
    monkeypatch.setattr(trusted_heatmap, "SUMMARY_ROWS", span)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", span)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.execute("INSERT INTO samples VALUES (?,0,0,0.5)", (span,))
        db.execute("PRAGMA query_only=ON")
        executor = RecordingHeatmapExecutor(db)
        with pytest.raises(TrustedLiveResultLimitError, match="64-bit"):
            finish_steps(trusted_heatmap.numeric_heatmap(
                executor, SimpleNamespace(table_name="samples"), plan(), span, True,
            ))
        assert not executor.group_sizes


@pytest.mark.parametrize("transpose", [False, True])
@pytest.mark.parametrize("mask_budget, transferred", [(12, 21), (11, 57)])
def test_precision_replay_limits_transfer_within_mask_budget(monkeypatch, transpose, mask_budget, transferred):
    """Include both ends, an interior residual and an incomplete last page."""
    records = [(x, y, 6) for y in range(6) for x in range(8)]
    for x, y in ((0, 0), (4, 2), (6, 4)):
        records.extend([(x, y, 1e308), (x, y, 1), (x, y, -1e308)])
    records.extend([(0, 0, None), (0, 0, float("inf"))])
    expected = np.full((3, 4), 6., dtype=object)
    with localcontext() as context:
        context.prec = 34
        expected[(0, 1, 2), (0, 2, 3)] = Decimal(25) / 7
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
