import sqlite3
import threading
from contextlib import closing
from fractions import Fraction
from random import Random
from types import SimpleNamespace

import numpy as np
import pytest

import qplot.tools.worker as worker_module
from qplot.datahandling import trusted_heatmap, trusted_plot
from qplot.datahandling.trusted_heatmap import NumericHeatmap
from qplot.datahandling.trusted_live import TrustedLiveQueryError, TrustedQueryResult
from qplot.datahandling.trusted_live_service import (
    TrustedLiveReadService,
    TrustedReadRequestCancelledError,
)
from qplot.datahandling.trusted_live_supervisor import TrustedLiveReaderSupervisor
from tests._generator_results import finish_steps
from tests.support.datahandling.trusted_heatmap import (
    plan as plan,
)
from tests.support.datahandling.trusted_plot import (
    make_run,
    prohibit_snapshots,
    protected_state,
)
from tests.support.workers.measurement_routes import assert_counter_mean
from tests.support.workers.tiny_heatmap_bins import RecordingHeatmapExecutor


@pytest.mark.parametrize("transpose", [False, True])
def test_wide_sweep_transfers_cell_statistics_instead_of_raw_groups(tmp_path, monkeypatch, transpose):
    # One acquisition interval exceeds both the SQL tree and reply limits.
    # Each of 2,048 equal cells owns exactly 32 consecutive integer positions.
    width, visits = 2048, 32
    length = width * visits
    path = tmp_path / "wide-sweep.db"
    _, guid, table = make_run(path)
    with sqlite3.connect(path) as writer:
        writer.execute(f'DELETE FROM "{table}"')
        writer.executemany(f'INSERT INTO "{table}" (id,x,y,z) VALUES (?,?,0,?)',
                           ((i + 1, i, i) for i in range(length)))
    writer.close()
    before = protected_state(path)
    replies = []
    wait = TrustedLiveReaderSupervisor.wait

    def observe(supervisor, job, **kwargs):
        result = wait(supervisor, job, **kwargs)
        if isinstance(result, TrustedQueryResult) and result.columns[:2] == ("gx", "gy"):
            replies.append(len(result.rows))
        return result

    monkeypatch.setattr(TrustedLiveReaderSupervisor, "wait", observe)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        settings = plan(x="y" if transpose else "x", y="x" if transpose else "y", max_cells=width)
        result = service.submit_plot_prefix(dataset, heatmap_plan=settings).wait()
    finally:
        service.close()
    assert protected_state(path) == before
    assert result.row_count == result.selected_count == result.matching_count == length
    expected = np.arange(length).reshape(width, visits).mean(axis=1)
    np.testing.assert_array_equal(result.axes[int(transpose)], expected)
    np.testing.assert_array_equal(result.grid, expected[:, None] if transpose else expected[None, :])
    assert 0 < sum(replies) <= width + len(replies)
    assert len(replies) <= 4


def test_saturated_sweep_uses_the_default_grid_and_single_bin_tail():
    # The first page alone would require eight raw replies. The last
    # coordinate pushes cardinality past the retained set and leaves a gap.
    length, last = 262_144, 4_194_304
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,0,?)", ((i, i) for i in range(length)))
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,?,?)", ((last, i, i) for i in range(1, 16)))
        db.execute("PRAGMA query_only=ON")
        executor = RecordingHeatmapExecutor(db)
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            executor, SimpleNamespace(table_name="samples"), plan(x="x", y="y", max_cells=250_000),
            length + 15, True,
        ))
    assert result.cardinality_exact == (False, True)
    assert result.matching_count == length + 15
    # The nominal pitch is 16. Compare against integer arithmetic over
    # the exact padded interval, independently of the shared edge builder.
    x = np.arange(length, dtype=np.int64)
    keys = (x + 8) * 15_625 // (last + 16)
    expected = np.full((16, 15_625), np.nan)
    expected[0, :keys[-1] + 1] = np.bincount(keys, weights=x) / np.bincount(keys)
    expected[1:, -1] = np.arange(1, 16)
    np.testing.assert_array_equal(result.grid, expected)
    assert executor.group_sizes == [keys[-1] + 1, 15]
    assert executor.probes == 0


@pytest.mark.parametrize("transpose", [False, True])
@pytest.mark.parametrize("retained", [4, 2])
def test_sweep_reuses_only_covered_pages(monkeypatch, transpose, retained):
    # Eight two-axis summaries, then four single-axis summaries. The slow
    # coordinate changes exactly when DISTINCT becomes optional.
    monkeypatch.setattr(trusted_heatmap, "SUMMARY_ROWS", 512)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 2048)
    monkeypatch.setattr(trusted_heatmap, "MAX_AXIS_VALUES", 4095)
    monkeypatch.setattr(trusted_heatmap, "MAX_RETAINED_PAGES", retained)
    settings = plan(x="y" if transpose else "x", y="x" if transpose else "y", max_cells=4096)
    statements = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,?,?)",
                       ((i, i // 4096, i if i != 5000 else np.inf) for i in range(8192)))
        db.execute("PRAGMA query_only=ON")
        db.set_trace_callback(statements.append)
        executor = RecordingHeatmapExecutor(db)
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            executor, SimpleNamespace(table_name="samples"), settings, 8192, False,
        ))
    # Exact rational pitch 8191/4095, padded by half a pitch at either end.
    x = np.delete(np.arange(8192), 5000)
    keys = (x * 8190 + 8191) * 2048 // (2 * 8191 * 4096) + (x // 4096) * 2048
    counts = np.bincount(keys)
    expected = np.full(4096, np.nan)
    np.divide(np.bincount(keys, weights=x), counts, out=expected, where=counts > 0)
    expected = expected.reshape(2, 2048)
    np.testing.assert_array_equal(result.grid, expected.T if transpose else expected)
    assert result.matching_count == 8191 and result.selected_count == 8192
    assert executor.probes == 4 - retained
    assert sum("SELECT DISTINCT" in sql for sql in statements) == 16
    assert sum("GROUP BY gx, gy" in sql for sql in statements) == 4 - retained


@pytest.mark.parametrize("cancel", [False, True])
def test_deferred_distinct_reads_interior_values_or_cancels(monkeypatch, cancel):
    monkeypatch.setattr(trusted_heatmap, "MAX_AXIS_VALUES", 4)
    monkeypatch.setattr(trusted_heatmap, "SUMMARY_ROWS", 5)
    statements = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,?,?)",
                       ((i, y, y + 1) for i, y in enumerate([0] * 5 + [1, 3, 2])))
        db.execute("PRAGMA query_only=ON")
        db.set_trace_callback(statements.append)
        executor = RecordingHeatmapExecutor(db)
        work = trusted_heatmap.numeric_heatmap(
            executor, SimpleNamespace(table_name="samples"), plan(x="x", y="y", max_cells=16), 8, True,
        )
        next(work)  # x saturates while y remains constant.
        next(work)  # The next summary detects a change within this interval.
        assert sum("SELECT DISTINCT" in sql for sql in statements) == 2
        if cancel:
            executor.cancelled = True
            with pytest.raises(InterruptedError):
                next(work)
            assert sum("SELECT DISTINCT" in sql for sql in statements) == 2
        else:
            result = finish_steps(work)
            assert sum("SELECT DISTINCT" in sql for sql in statements) == 3
            np.testing.assert_array_equal(result.axes[1], [0, 1, 2, 3])
            np.testing.assert_array_equal(np.nanmax(result.grid, axis=1), [1, 2, 3, 4])


def test_dense_coordinate_scan_needs_only_bounds_and_distinct_values(monkeypatch):
    monkeypatch.setattr(trusted_heatmap, "SUMMARY_ROWS", 3)
    statements = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,?,?)", [
            (-2**53, 0, 1), (0, 0, 2), (2**53, 0, 3),
            (-2**53, 1, 4), (0, 1, np.inf),
        ])
        db.execute("PRAGMA query_only=ON")
        db.set_trace_callback(statements.append)
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            RecordingHeatmapExecutor(db), SimpleNamespace(table_name="samples"),
            plan(x="x", y="y", max_cells=6), 5, True,
        ))
    assert result.row_count == result.selected_count == 5
    assert result.matching_count == 4
    np.testing.assert_array_equal(result.axes[0], [-2**53, 0, 2**53])
    np.testing.assert_array_equal(result.grid, [[1, 2, 3], [4, np.nan, np.nan]])
    assert not any("COUNT(*), COUNT(" in sql or " AS REAL)" in sql for sql in statements)


@pytest.fixture
def short_sweep_pages(monkeypatch):
    monkeypatch.setattr(trusted_heatmap, "SUMMARY_ROWS", 5)
    monkeypatch.setattr(trusted_heatmap, "LARGE_SUMMARY_ROWS", 5)
    monkeypatch.setattr(trusted_heatmap, "MAX_AXIS_VALUES", 4)


def _coordinate_scans(statements):
    return [s for s in statements if s.startswith("SELECT COUNT(*), MIN(")]


@pytest.mark.parametrize("transpose", [False, True])
@pytest.mark.parametrize("setting", [-0., 2**53 + 2])
def test_stable_sweep_scans_only_the_varying_extrema(short_sweep_pages, transpose, setting):
    statements = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,?,?)", (
            (i, setting if i < 10 else abs(setting), i if i != 19 else np.inf) for i in range(20)
        ))
        db.execute("PRAGMA query_only=ON")
        db.set_trace_callback(statements.append)
        settings = plan(x="y" if transpose else "x", y="x" if transpose else "y", max_cells=5)
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            RecordingHeatmapExecutor(db), SimpleNamespace(table_name="samples"), settings, 20, True,
        ))
    # Each interval is read once. After two full spans at the same setting
    # only the varying axis needs extrema, even across a change in zero sign.
    scans = _coordinate_scans(statements)
    assert [s.count("MIN(") for s in scans] == [2, 2, 1, 1]
    assert all('MIN("x")' in s and 'MAX("x")' in s for s in scans)
    assert (result.row_count, result.selected_count, result.matching_count) == (20, 20, 19)
    assert result.bounds[int(transpose)] == (0, 19)
    slow = result.axes[int(not transpose)]
    np.testing.assert_array_equal(slow, [setting])
    assert np.signbit(slow[0]) == np.signbit(setting)
    # Five nominal positions across [0, 19] give pitch 19/4.
    np.testing.assert_array_equal(result.spatial_edges[int(transpose)], (38 * np.arange(6) - 19) / 8)
    x = np.arange(19)
    keys = (8 * x + 19) // 38
    expected = np.bincount(keys, weights=x) / np.bincount(keys)
    np.testing.assert_array_equal(result.grid, expected[:, None] if transpose else expected[None, :])


@pytest.mark.parametrize("cancel", [False, True])
def test_changed_sweep_discards_partial_summary_before_retry(short_sweep_pages, cancel):
    statements = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,?,?)", (
            (i, y, y + 1) for i, y in enumerate([0] * 10 + [0, 3, 2, 1, 0])
        ))
        db.execute("PRAGMA query_only=ON")
        db.set_trace_callback(statements.append)
        executor = RecordingHeatmapExecutor(db)
        work = trusted_heatmap.numeric_heatmap(
            executor, SimpleNamespace(table_name="samples"), plan(x="x", y="y", max_cells=16), 15, True,
        )
        next(work)
        next(work)
        next(work)  # Partial match. No data from this page may be used.
        assert statements[-1].count("MIN(") == 1
        if cancel:
            executor.cancelled = True
            before = len(statements)
            with pytest.raises(InterruptedError):
                next(work)
            assert len(statements) == before
            return
        next(work)  # Both extrema are needed before the deferred DISTINCT.
        assert statements[-1].count("MIN(") == 2
        result = finish_steps(work)
    assert result.row_count == result.selected_count == result.matching_count == 15
    np.testing.assert_array_equal(result.axes[1], [0, 1, 2, 3])
    np.testing.assert_array_equal(np.nanmax(result.grid, axis=1), [1, 2, 3, 4])


@pytest.mark.parametrize("case", ["sparse", "crop", "changing", "late-gap"])
def test_sweep_prediction_requires_dense_stable_pages_without_crop(short_sweep_pages, case):
    rows = [(i + 1, i, i // 5 if case == "changing" else 0, i) for i in range(20)
            if not (case == "sparse" and i % 5 == 1 or case == "late-gap" and i == 12)]
    statements = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples VALUES (?,?,?,?)", rows)
        db.execute("PRAGMA query_only=ON")
        db.set_trace_callback(statements.append)
        settings = plan(x="x", y="y", max_cells=16, ranges=((0, 15) if case == "crop" else None, None))
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            RecordingHeatmapExecutor(db), SimpleNamespace(table_name="samples"), settings, 20, False,
        ))
    scans = [s.count("MIN(") for s in _coordinate_scans(statements)]
    assert scans == ([2, 2, 1, 2, 2] if case == "late-gap" else [2] * 4)
    assert result.row_count == result.selected_count == len(rows)
    assert result.matching_count == (16 if case == "crop" else len(rows))


@pytest.mark.parametrize("fixed_axis", [False, True])
def test_sweep_prediction_rejects_rounded_integer_on_either_axis(short_sweep_pages, fixed_axis):
    rows = [(i, 2**53, 1) for i in range(15)]
    rows[12] = (12, 2**53 + 1, np.inf) if fixed_axis else (2**53 + 1, 2**53, np.inf)
    rows[13] = (2**53 + 2, 2**53, 1)
    statements = []
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x NUMERIC, y NUMERIC, z NUMERIC)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,?,?)", rows)
        db.execute("PRAGMA query_only=ON")
        db.set_trace_callback(statements.append)
        with pytest.raises(TrustedLiveQueryError, match="would round coordinates"):
            finish_steps(trusted_heatmap.numeric_heatmap(
                RecordingHeatmapExecutor(db), SimpleNamespace(table_name="samples"), plan(), 15, True,
            ))
    # A changed setting forces an unrestricted rescan. A large interior
    # reading on the varying axis must still be checked after a full match.
    scans = [s.count("MIN(") for s in _coordinate_scans(statements)]
    assert scans == ([2, 2, 1, 2] if fixed_axis else [2, 2, 1])


@pytest.mark.parametrize("cancel", [False, True])
def test_late_gap_batches_counts_precision_and_deferred_axis(short_sweep_pages, cancel):
    batches = []

    class Observe(RecordingHeatmapExecutor):
        def query_batch(self, queries):
            batches.append([q.sql for q in queries])
            return super().query_batch(queries)

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples VALUES (?,?,?,?)", [
            *((i + 1, i, 0, i + 1) for i in range(5)),
            (6, 2**53, 1, 11), (8, 2**53 + 2, 3, 13), (9, 2**53 + 1, 5, None),
            (10, 2**53 + 4, 2, 12), (11, np.inf, 4, 45), (12, 0, 1, np.inf), (13, 0, 3, 7),
        ])
        db.execute("PRAGMA query_only=ON")
        executor = Observe(db)
        work = trusted_heatmap.numeric_heatmap(
            executor, SimpleNamespace(table_name="samples"), plan(x="x", y="y", max_cells=16), 13, False,
        )
        next(work)  # Dense page saturates x and predicts constant y.
        next(work)  # The gap and changing y require more information.
        assert len(batches) == 2 and len(batches[1]) == 1
        if cancel:
            executor.cancelled = True
            with pytest.raises(InterruptedError):
                next(work)
            assert len(batches) == 2
            return
        result = finish_steps(work)
    assert len(batches[2]) == 3
    assert (result.row_count, result.selected_count, result.matching_count) == (12, 11, 9)
    np.testing.assert_array_equal(result.axes[1], [0, 1, 2, 3])
    expected = np.full((4, 4), np.nan)
    expected[0, 0] = 3
    expected[3, 0] = 7
    expected[1:, 3] = [11, 12, 13]
    np.testing.assert_array_equal(result.grid, expected)


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("transpose", [False, True])
def test_large_exact_extrema_do_not_hide_rounded_interior(monkeypatch, transpose, sign):
    monkeypatch.setattr(trusted_heatmap, "SUMMARY_ROWS", 3)
    monkeypatch.setattr(trusted_heatmap, "MAX_AXIS_VALUES", 2)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,?,?)", [
            (0, 0, 1), (1, 0, 2), (2, 0, 3),
            (0, 0, 4), (sign * (2**53 + 1), 1, np.inf), (sign * (2**53 + 2), 0, 5),
        ])
        db.execute("PRAGMA query_only=ON")

        def read(y_limits):
            ranges = (None, y_limits)
            settings = plan(x="y" if transpose else "x", y="x" if transpose else "y",
                            ranges=ranges[::-1] if transpose else ranges)
            return finish_steps(trusted_heatmap.numeric_heatmap(
                RecordingHeatmapExecutor(db), SimpleNamespace(table_name="samples"), settings, 6, True,
            ))

        with pytest.raises(TrustedLiveQueryError, match="would round coordinates"):
            read(None)
        cropped = read((-1, 0))
        assert (cropped.row_count, cropped.selected_count, cropped.matching_count) == (6, 6, 5)


@pytest.mark.parametrize("shuffle", [False, True], ids=["sweep-crossing", "shuffled"])
@pytest.mark.parametrize("transpose", [False, True])
def test_wide_page_edges_gaps_crop_and_exact_replay(monkeypatch, shuffle, transpose):
    # The physical extent is [-0.5, 4095.5]. Put three distinct coordinates
    # immediately below, on and above a cut well away from the first bin.
    x = np.arange(4096, dtype=float)
    edge = 2047.5
    x[2047:2050] = [np.nextafter(edge, -np.inf), edge, np.nextafter(edge, np.inf)]
    records = [(v, 1, i if i not in (20, 21) else np.inf) for i, v in enumerate(x)]
    records += [(v, 1, 3) for v in x[:1800] if v > 21]
    records += [(edge, 1, 1e308), (edge, 1, 1), (edge, 1, -1e308),
                (x[-1], 1, 2**53 + 1), (x[-1], 1, 0.25)]
    if shuffle:
        Random(31).shuffle(records)
    # Compute independent exact means, including visits across page boundaries.
    cells = [[] for _ in range(2048)]
    for value, _, signal in records:
        if np.isfinite(signal):
            cells[(Fraction(value) + Fraction(1, 2)) // 2].append(Fraction(signal))
    expected = np.array([float(sum(cell) / len(cell)) if cell else np.nan for cell in cells])
    records += [(-1, 1, 999), (4096, 1, 999), (0, 2, 999), (0, 1, None),
                (np.inf, 1, 999), (0, -np.inf, 999)]
    page, limit = 3072, 384
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", page)
    monkeypatch.setattr(trusted_heatmap, "MAX_GROUPS", limit)

    # Sparse IDs include a whole empty interval and a partial last page.
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples VALUES (?,?,?,?)",
                       ((page + 1 + 2 * i, *row) for i, row in enumerate(records)))
        watermark = db.execute("SELECT MAX(id) FROM samples").fetchone()[0]
        db.execute("PRAGMA query_only=ON")
        ranges = ((0, 4095), (0.5, 1.5))
        settings = plan(x="y" if transpose else "x", y="x" if transpose else "y",
                        max_cells=2048, ranges=ranges[::-1] if transpose else ranges)
        executor = RecordingHeatmapExecutor(db)
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            executor, SimpleNamespace(table_name="samples"), settings, watermark, True,
        ))
    progress, replay = executor.progress, executor.replay_sizes
    assert result.row_count == len(records) and result.selected_count == len(records) - 1
    assert result.matching_count == sum(map(len, cells)) == sum(replay)
    np.testing.assert_array_equal(result.grid.astype(float), expected[:, None] if transpose else expected[None, :])
    for key in (1024, 2047):
        assert_counter_mean(result.grid.ravel()[key], cells[key])
    np.testing.assert_array_equal(result.spatial_edges[int(transpose)], np.arange(2049) * 2 - .5)
    assert progress[0] == 0 and progress[-1] == watermark and np.all(np.diff(progress) > 0)
    # A full split tree has 15 nodes. A locally assignable page can
    # still return the one overflow sentinel before it is bisected.
    assert len(executor.group_sizes) <= executor.probes <= 15 * ((watermark + page - 1) // page)
    assert max(executor.group_sizes) <= limit + 1 and max(replay) <= limit
    if shuffle:
        assert max(executor.group_sizes) <= limit  # No oversized raw replies.


def test_wide_range_probe_yields_and_checks_cancellation_before_aggregation():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,1,2)", ((i,) for i in range(4096)))
        db.execute("PRAGMA query_only=ON")
        executor = RecordingHeatmapExecutor(db)
        work = trusted_heatmap.numeric_heatmap(
            executor, SimpleNamespace(table_name="samples"), plan(max_cells=2048), 4096, True,
        )
        while not executor.probes:
            next(work)
        executor.cancelled = True
        with pytest.raises(InterruptedError):
            next(work)
        assert executor.probes == 1 and not executor.group_sizes


@pytest.mark.parametrize('dense_tail', [False, True])
def test_adaptive_summary_matches_small_batches_and_bounds_dense_replies(tmp_path, monkeypatch, dense_tail):
    from qplot.datahandling.trusted_live_service import _BrokerQueryExecutor

    # Exercise saturation with the original boundary independently of the
    # production coordinate-retention budget.
    monkeypatch.setattr(trusted_heatmap, 'MAX_AXIS_VALUES', 131_072)

    path = tmp_path / 'summary-boundary.db'
    _, guid, table = make_run(path)
    length = 700_003 if dense_tail else 400_003
    with sqlite3.connect(path) as writer:
        writer.execute(f'DELETE FROM "{table}"')
        writer.executemany(f'INSERT INTO "{table}" (id,x,y,z) VALUES (?,?,?,?)',
                           ((i + 1, i, i if dense_tail and i >= 196_608 else i % 2, i % 97 + 1)
                            for i in range(length)))
    writer.close()
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    original = _BrokerQueryExecutor.query_batch
    summaries = []

    def record(executor, queries, **kwargs):
        results = original(executor, queries, **kwargs)
        if queries[0].sql.startswith('SELECT COUNT(*), MIN('):
            summaries.append((queries[0].bindings, [len(result.rows) for result in results]))
        return results

    monkeypatch.setattr(_BrokerQueryExecutor, 'query_batch', record)
    captures = []
    for batch in (262_144, 65_536):
        monkeypatch.setattr(trusted_heatmap, 'LARGE_SUMMARY_ROWS', batch)
        summaries.clear()
        service = TrustedLiveReadService(path)
        try:
            dataset = service.submit_plot_dataset(guid).wait()
            result = service.submit_plot_prefix(
                dataset, heatmap_plan=plan(x='x', y='y', max_cells=64),
            ).wait()
            captures.append(result)
            assert result.row_count == result.selected_count == result.matching_count == length
        finally:
            service.close()
        assert all(sum(sizes) <= 2 * 65_536 + 3 for _, sizes in summaries)
        if batch == 262_144:
            assert [interval for interval, _ in summaries[:3]] == [
                (0, 65_536), (65_536, 131_072), (131_072, 196_608),
            ]
            assert summaries[3][0] == (196_608, 327_680)
            assert summaries[3][1] == [1, 131_072 if dense_tail else 2]
            if dense_tail:
                assert summaries[-1][1] == [1]  # Bounds/counts continue after both axes saturate.
        else:
            assert len(summaries) == (11 if dense_tail else 7)
    actual, reference = captures
    present = np.isfinite(reference.grid.astype(float))
    np.testing.assert_array_equal(np.isnan(actual.grid.astype(float)), ~present)
    np.testing.assert_array_equal(actual.grid[present], reference.grid[present])
    for axis, expected in zip(actual.axes, reference.axes, strict=True):
        np.testing.assert_array_equal(axis, expected)
    assert actual.bounds == reference.bounds
    assert actual.cardinality_exact == reference.cardinality_exact == (False, not dense_tail)
    assert actual.unique_counts == reference.unique_counts
    assert protected_state(path) == before


@pytest.mark.parametrize("width,height", [(2000, 2), (140000, 1)])
def test_narrow_numeric_grid_retains_more_than_800_coordinates(tmp_path, width, height):
    path = tmp_path / 'narrow.db'
    _, guid, table = make_run(path)
    with sqlite3.connect(path) as writer:
        writer.execute(f'DELETE FROM "{table}"')
        writer.executemany(f'INSERT INTO "{table}" (id,x,y,z) VALUES (?,?,?,?)',
                           ((height*x+y+1, x, y, x+10*y)
                            for x in range(width) for y in range(height)))
    writer.close()
    before = protected_state(path)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        result = service.submit_plot_prefix(
            dataset, heatmap_plan=plan(x='x', y='y', max_cells=250000),
        ).wait()
        assert result.grid.shape == (height, width)
        assert result.cardinality_exact == (True, True)
        np.testing.assert_array_equal(result.axes[0], np.arange(width))
        np.testing.assert_array_equal(result.grid, np.arange(width)[None, :] + 10*np.arange(height)[:, None])
    finally:
        service.close()
    assert protected_state(path) == before


def test_larger_aggregate_batches_preserve_weighted_means_and_reply_limits(tmp_path, monkeypatch):
    from qplot.datahandling.trusted_live_service import _BrokerQueryExecutor

    path = tmp_path / 'batch-boundary.db'
    _, guid, table = make_run(path)
    length = 262_145  # One full new batch and a one-row tail with a large outlier.
    values = np.arange(length, dtype=np.int64) % 101
    values[-1] = 1_000_000_000
    with sqlite3.connect(path) as writer:
        writer.execute(f'DELETE FROM "{table}"')
        writer.executemany(f'INSERT INTO "{table}" (id,x,y,z) VALUES (?,?,?,?)',
                           ((i + 1, i % 16, (i // 16) % 8, int(value))
                            for i, value in enumerate(values)))
    writer.close()
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    original = _BrokerQueryExecutor.query
    replies = []

    def record(executor, sql, bindings=None, **kwargs):
        result = original(executor, sql, bindings, **kwargs)
        if 'SELECT gx, gy, TOTAL(v)' in sql:
            replies.append((bindings[-2] - bindings[-3], len(result.rows)))
        return result

    monkeypatch.setattr(_BrokerQueryExecutor, 'query', record)
    grids = []
    for batch in (trusted_heatmap.AGGREGATE_ROWS, 65_536):
        monkeypatch.setattr(trusted_heatmap, 'AGGREGATE_ROWS', batch)
        replies.clear()
        service = TrustedLiveReadService(path)
        try:
            dataset = service.submit_plot_dataset(guid).wait()
            result = service.submit_plot_prefix(
                dataset, heatmap_plan=plan(x='x', y='y', max_cells=128),
            ).wait()
            grids.append(result.grid.copy())
            assert result.row_count == result.matching_count == length
        finally:
            service.close()
        assert [span for span, _ in replies] == [batch] * (length // batch) + [length % batch]
        assert all(size <= trusted_heatmap.MAX_GROUPS for _, size in replies)
    np.testing.assert_array_equal(grids[0], grids[1])
    keys = np.arange(length) % 128
    expected = (np.bincount(keys, weights=values) / np.bincount(keys)).reshape(8, 16)
    np.testing.assert_array_equal(grids[0].astype(float), expected)
    assert_counter_mean(grids[0][0, 0], values[::128].tolist())
    assert protected_state(path) == before


@pytest.mark.parametrize('ranges', [(None, None), ((1., 3.), (0., 2.)), ((100., 101.), None)])
def test_paged_means_match_existing_spatial_renderer(tmp_path, monkeypatch, ranges):
    path = tmp_path / 'means.db'
    _, guid, table = make_run(path)
    writer = sqlite3.connect(path)
    # Unequal group sizes straddle page boundaries. Nonfinite observations
    # must affect neither extents nor means.
    writer.executemany(f'INSERT INTO "{table}" (x,y,z) VALUES (?,?,?)',
                       [(0, 0, 1), (0, 0, 2), (0, 0, 3), (1, 1, float('inf')),
                        (float('inf'), 1, 999), (1, 1, None)])
    writer.commit()
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    monkeypatch.setattr(trusted_heatmap, 'SUMMARY_ROWS', 5)
    monkeypatch.setattr(trusted_heatmap, 'AGGREGATE_ROWS', 5)
    monkeypatch.setattr(trusted_heatmap, 'MAX_GROUPS', 2)  # exercise page splitting
    monkeypatch.setattr(worker_module, 'MAX_SQL_HEATMAP_SOURCE_ROWS', 1)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        axis_ranges = {axis: bounds for axis, bounds in zip(('x', 'y'), ranges, strict=True)
                       if bounds is not None}
        def render():
            worker = worker_module.loader(dataset.cache, dataset.paramspecs['z'], dataset.paramspecs,
                            {'x': 'y', 'y': 'x'}, max_full_heatmap_points=4,
                            max_heatmap_grid_cells=4,
                            heatmap_axis_ranges=axis_ranges)
            errors, finished = [], []
            worker.emitter.errorOccurred.connect(errors.append)
            worker.emitter.finished.connect(finished.append)
            worker.run()
            assert not errors
            assert finished == [True]
            return worker
        actual = render()
        assert all(isinstance(value, NumericHeatmap) for value in service._plot_prefix_cache.values())
        monkeypatch.setattr(worker_module.loader, '_trusted_heatmap_plan', lambda self: None)
        reference = render()
        present = np.isfinite(reference.dataGrid.astype(float))
        np.testing.assert_array_equal(np.isnan(actual.dataGrid.astype(float)), ~present)
        np.testing.assert_array_equal(actual.dataGrid[present], reference.dataGrid[present])
        for axis in ('x', 'y'):
            np.testing.assert_array_equal(actual.axis_data[axis], reference.axis_data[axis])
        assert protected_state(path) == before
    finally:
        service.close()
        writer.close()


@pytest.mark.parametrize('values', [
    [1e308, 1e308], [1e308, 1., -1e308], [2**53 + 1, 2**53 + 3, -(2**53)],
])
def test_paged_aggregation_preserves_sensitive_means(tmp_path, monkeypatch, values):
    path = tmp_path / 'precision.db'
    _, guid, table = make_run(path)
    with sqlite3.connect(path) as writer:
        writer.execute(f'DELETE FROM "{table}"')
        writer.executemany(f'INSERT INTO "{table}" (x,y,z) VALUES (0,0,?)', [(v,) for v in values])
    writer.close()
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    monkeypatch.setattr(trusted_heatmap, 'AGGREGATE_ROWS', 1)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        result = service.submit_plot_prefix(dataset, heatmap_plan=plan(full_limit=1)).wait()
        assert_counter_mean(result.grid[0, 0], values)
        assert protected_state(path) == before
    finally:
        service.close()


@pytest.mark.parametrize('cancel', [False, True])
def test_large_summary_yield_allows_writer_checkpoint_append_and_cancel(tmp_path, monkeypatch, cancel):
    path = tmp_path / 'live-summary.db'
    run_id, guid, table = make_run(path)
    writer = sqlite3.connect(path)
    writer.execute(f'DELETE FROM "{table}"')
    writer.executemany(f'INSERT INTO "{table}" (id,x,y,z) VALUES (?,?,0,7)',
                       [(i + 1, i) for i in range(48)])
    writer.execute('UPDATE runs SET is_completed=0 WHERE run_id=?', (run_id,))
    writer.commit()
    prohibit_snapshots(monkeypatch)
    monkeypatch.setattr(trusted_heatmap, 'SUMMARY_ROWS', 4)
    monkeypatch.setattr(trusted_heatmap, 'LARGE_SUMMARY_ROWS', 16)
    monkeypatch.setattr(trusted_heatmap, 'MAX_AXIS_VALUES', 3)
    reached, release = threading.Event(), threading.Event()
    original = trusted_heatmap.numeric_heatmap

    def suspend(*args):
        steps = original(*args)
        try:
            next(steps)  # Four rows saturate x's exact-cardinality budget.
            next(steps)  # The first larger summary transaction has ended.
            reached.set()
            while not release.is_set():
                args[0].check_cancelled()
                yield
            return (yield from steps)
        finally:
            steps.close()

    monkeypatch.setattr(trusted_heatmap, 'numeric_heatmap', suspend)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        settings = plan(x='x', y='y', max_cells=8)
        assert not service.reducing_heatmap
        request = service.submit_plot_prefix(dataset, heatmap_plan=settings)
        assert reached.wait(10)
        assert service.reducing_heatmap
        duplicate = service.submit_plot_prefix(dataset, heatmap_plan=settings)
        assert duplicate.cancel()
        assert service.reducing_heatmap
        assert request.progress.phase == "Scanning coordinates"
        assert (request.progress.completed, request.progress.total) == (12, 48)
        assert writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
        writer.executemany(f'INSERT INTO "{table}" (id,x,y,z) VALUES (?,?,0,7)',
                           [(i + 1, i) for i in range(48, 52)])
        writer.execute('UPDATE runs SET is_completed=1 WHERE run_id=?', (run_id,))
        writer.commit()
        before = protected_state(path)
        if cancel:
            assert request.cancel()
        release.set()
        if cancel:
            with pytest.raises(TrustedReadRequestCancelledError):
                request.wait(10)
        else:
            result = request.wait(10)
            assert not result.completed and result.row_count == 48
            assert result.bounds == ((0, 47), (0, 0))
            np.testing.assert_array_equal(result.grid, np.full((1, 4), 7.))
        assert not service.reducing_heatmap
        refreshed = service.submit_plot_prefix(dataset, heatmap_plan=settings).wait()
        assert refreshed.completed and refreshed.row_count == 52
        assert not service.reducing_heatmap
        assert refreshed.bounds == ((0, 51), (0, 0))
        np.testing.assert_array_equal(refreshed.grid, np.full((1, 4), 7.))
        assert protected_state(path) == before
    finally:
        release.set()
        service.close()
        writer.close()


@pytest.mark.parametrize('cancel', [False, True])
def test_aggregate_capture_releases_source_and_fixes_append_watermark(tmp_path, monkeypatch, cancel):
    path = tmp_path / 'live.db'
    run_id, guid, table = make_run(path)
    writer = sqlite3.connect(path)
    writer.execute('UPDATE runs SET is_completed=0 WHERE run_id=?', (run_id,))
    writer.commit()
    prohibit_snapshots(monkeypatch)
    reached, release = threading.Event(), threading.Event()
    original = trusted_heatmap.numeric_heatmap

    def suspend(*args):
        steps = original(*args)
        try:
            next(steps)
            reached.set()
            while not release.is_set():
                args[0].check_cancelled()
                yield
            return (yield from steps)
        finally:
            steps.close()

    monkeypatch.setattr(trusted_heatmap, 'numeric_heatmap', suspend)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        settings = plan(max_cells=100)
        request = service.submit_plot_prefix(dataset, heatmap_plan=settings)
        assert reached.wait(10)
        assert writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
        writer.executemany(f'INSERT INTO "{table}" (x,y,z) VALUES (?,?,?)',
                           [(3, y, 30 + y) for y in range(4)])
        writer.execute('UPDATE runs SET is_completed=1 WHERE run_id=?', (run_id,))
        writer.commit()
        before = protected_state(path)
        if cancel:
            assert request.cancel()
        release.set()
        if cancel:
            with pytest.raises(TrustedReadRequestCancelledError):
                request.wait(10)
        else:
            result = request.wait(10)
            assert not result.completed
            np.testing.assert_array_equal(result.grid, np.arange(3)[:, None] * 10 + np.arange(4))
        result = service.submit_plot_prefix(dataset, heatmap_plan=settings).wait()
        assert result.completed and result.row_count == 16
        np.testing.assert_array_equal(result.grid, np.arange(4)[:, None] * 10 + np.arange(4))
        # Completed refresh validates source identity, then reuses plot data.
        monkeypatch.setattr(trusted_heatmap, 'numeric_heatmap', lambda *args: pytest.fail('recaptured'))
        assert service.submit_plot_prefix(dataset, heatmap_plan=settings).wait() is result
        assert protected_state(path) == before
    finally:
        release.set()
        service.close()
        writer.close()


def test_numeric_aggregation_never_merges_distinct_integer_coordinates(tmp_path, monkeypatch):
    path = tmp_path / 'coordinates.db'
    _, guid, table = make_run(path)
    with sqlite3.connect(path) as writer:
        writer.execute(f'DELETE FROM "{table}"')
        writer.executemany(f'INSERT INTO "{table}" (x,y,z) VALUES (?,0,?)',
                           [(2**53, 1), (2**53 + 1, 100)])
    writer.close()
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        with pytest.raises(TrustedLiveQueryError, match='would round coordinates'):
            service.submit_plot_prefix(dataset, heatmap_plan=plan(full_limit=1)).wait()
        assert not service.reducing_heatmap
        assert service.submit_plot_dataset(guid).wait().guid == guid
        assert protected_state(path) == before
    finally:
        service.close()


def test_large_numeric_plot_never_stages_raw_rows_and_refuses_full_resolution_operations(tmp_path, monkeypatch):
    from qplot.datahandling.trusted_live import TrustedLiveResultLimitError
    from qplot.tools.operation_registry import OperationExecutionError
    path = tmp_path / 'bounded.db'
    _, guid, _ = make_run(path)
    prohibit_snapshots(monkeypatch)
    monkeypatch.setattr(trusted_plot, 'PlotPrefix', lambda: pytest.fail('staged raw acquisition rows'))
    monkeypatch.setattr(trusted_heatmap, 'MAX_AXIS_VALUES', 2)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        result = service.submit_plot_prefix(dataset, heatmap_plan=plan()).wait()
        assert isinstance(result, NumericHeatmap)
        assert result.grid.size <= 4
        assert result.cardinality_exact == (False, False)
        plot_worker = worker_module.loader(
            dataset.cache, dataset.paramspecs['z'], dataset.paramspecs, {'x': 'y', 'y': 'x'},
            max_full_heatmap_points=4, max_heatmap_grid_cells=4,
        )
        plot_worker.run()
        assert not plot_worker.heatmap_full_resolution
        assert plot_worker.heatmap_downsample_info['source_dimensions_limited']
        with pytest.raises(OperationExecutionError):
            service.submit_plot_prefix(dataset, heatmap_plan=plan(operations=True)).wait()
        monkeypatch.setattr(trusted_heatmap, 'MAX_NUMERIC_HEATMAP_CELLS', 3)
        with pytest.raises(TrustedLiveResultLimitError, match='memory budget'):
            service.submit_plot_prefix(dataset, heatmap_plan=plan(max_cells=9)).wait()
        assert service.submit_plot_dataset(guid).wait().guid == guid
    finally:
        service.close()


@pytest.mark.parametrize("value", [.1, 1 / 3, 1.1e-9])
def test_unequal_repeat_counts_keep_paged_constant_signal(monkeypatch, value):
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 3)
    visits = [1, 3, 4, 7, 19]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE samples(id INTEGER PRIMARY KEY, x, y, z)")
        db.executemany("INSERT INTO samples(x,y,z) VALUES (?,0,?)", (
            (x, value) for x, count in enumerate(visits) for _ in range(count)
        ))
        db.execute("PRAGMA query_only=ON")
        result = finish_steps(trusted_heatmap.numeric_heatmap(
            RecordingHeatmapExecutor(db), SimpleNamespace(table_name="samples"),
            plan(x="x", y="y", max_cells=len(visits)), sum(visits), True,
        ))
    np.testing.assert_array_equal(result.grid, [[value] * len(visits)])
