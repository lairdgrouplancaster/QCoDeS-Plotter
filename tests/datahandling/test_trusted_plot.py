import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import numpy as np
import pytest

import qplot.tools.worker as worker_module
from qplot.datahandling import trusted_plot
from qplot.datahandling.trusted_live import TrustedLiveQueryError, TrustedQueryResult
from qplot.datahandling.trusted_live_service import (
    TrustedLiveReadService,
    TrustedReadRequestCancelledError,
    TrustedReadRequestDeadlineError,
)
from qplot.datahandling.trusted_live_supervisor import TrustedLiveReaderSupervisor
from tests.support.datahandling.trusted_plot import (
    make_run as make_run,
)
from tests.support.datahandling.trusted_plot import (
    prohibit_snapshots as prohibit_snapshots,
)
from tests.support.datahandling.trusted_plot import (
    protected_state as protected_state,
)
from tests.support.datahandling.trusted_plot import (
    work as work,
)


@pytest.mark.parametrize("unexpected", [None, "label", b"", b"abc" * 100_000],
                         ids=["null", "text", "empty-blob", "chunked-blob"])
def test_numeric_prefix_transfers_one_cell_per_value_and_preserves_storage(
    tmp_path, monkeypatch, unexpected,
):
    path = tmp_path / "numeric.db"
    _, guid, table = make_run(path)
    # Give a later page a different storage class without changing its declaration.
    with closing(sqlite3.connect(path)) as writer:
        writer.execute(
            f'INSERT INTO "{table}" (id,x,y,z) VALUES (20,?,?,?)',
            (2**60 + 1, unexpected, 0.25),
        )
        writer.commit()
    before = protected_state(path)
    monkeypatch.setattr(trusted_plot, "PAGE_ROWS", 4)
    pages = []
    wait = TrustedLiveReaderSupervisor.wait

    def observe(supervisor, job, **kwargs):
        result = wait(supervisor, job, **kwargs)
        if isinstance(result, TrustedQueryResult) and result.columns[:1] == ("id",):
            pages.append((len(result.rows), len(result.columns)))
        return result

    monkeypatch.setattr(TrustedLiveReaderSupervisor, "wait", observe)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        prefix = service.submit_plot_prefix(dataset).wait()
        assert (prefix.row_count, prefix.watermark) == (13, 20)
        with closing(prefix.connect()) as connection:
            rows = connection.execute(f'SELECT id,x,y,z FROM "{table}" ORDER BY id').fetchall()
        assert rows == [
            *((4*x + y + 1, x, y, 10*x + y) for x in range(3) for y in range(4)),
            (20, 2**60 + 1, unexpected, 0.25),
        ]
        extra = 4 * len(unexpected) if isinstance(unexpected, str) else len(unexpected or b"")
        assert prefix.decode_bytes == 13 * 3 * 128 + extra
        assert pages[:3] == [(4, 4)] * 3
        assert pages[3:] == ([(1, 4)] if unexpected is None else [(1, 4), (1, 7)])
    finally:
        service.close()
    assert protected_state(path) == before


@pytest.mark.parametrize("outcome", ["numeric", "array", "invalid", "cancel"])
def test_private_commit_boundaries_and_publication(tmp_path, monkeypatch, outcome):
    path = tmp_path / "capture.db"
    _, guid, table = make_run(path, arrays=outcome == "array")
    before = protected_state(path)
    monkeypatch.setattr(trusted_plot, "PAGE_ROWS", 1)
    events, spools = [], []
    closed, resume = threading.Event(), threading.Event()
    wait = TrustedLiveReaderSupervisor.wait

    def observe(supervisor, job, **kwargs):
        result = wait(supervisor, job, **kwargs)
        if isinstance(result, TrustedQueryResult):
            if result.columns[:1] == ("id",):
                events.append("page")
            elif result.columns == ("guid", "result_table_name", "run_description"):
                events.append("validate")
                if outcome == "invalid":
                    return TrustedQueryResult(result.columns, ())
        return result

    class Spool(sqlite3.Connection):
        def close(self):
            super().close()
            if outcome == "cancel" and not closed.is_set():
                closed.set()
                assert resume.wait(10)

    def trace(sql):
        if sql in ("COMMIT", "ROLLBACK"):
            events.append(sql)

    def open_spool(target):
        assert target.name == "results.db" and not target.exists()
        spools.append(target)
        connection = sqlite3.connect(target, factory=Spool)
        connection.set_trace_callback(trace)
        return connection

    with closing(TrustedLiveReadService(path)) as service:
        dataset = service.submit_plot_dataset(guid).wait()
        with monkeypatch.context() as patches:
            patches.setattr(TrustedLiveReaderSupervisor, "wait", observe)
            patches.setattr(trusted_plot, "sqlite3", SimpleNamespace(
                connect=open_spool, OperationalError=sqlite3.OperationalError,
                SQLITE_INTERRUPT=sqlite3.SQLITE_INTERRUPT,
            ))
            request = service.submit_plot_prefix(dataset)
            if outcome == "invalid":
                with pytest.raises(TrustedLiveQueryError, match="identity changed"):
                    request.wait(10)
                assert events == ["page"] * 12 + ["validate", "ROLLBACK"]
                assert not spools[0].parent.exists()
            elif outcome == "cancel":
                try:
                    assert closed.wait(10)
                    assert request.cancel()
                finally:
                    resume.set()
                with pytest.raises(TrustedReadRequestCancelledError):
                    request.wait(10)
                # Cancellation during finalisation cannot leave a cached prefix.
                retry = service.submit_plot_prefix(dataset).wait(10)
                assert retry.row_count == 12 and len(spools) == 2
                assert not spools[0].parent.exists()
            else:
                prefix = request.wait(10)
                if outcome == "array":
                    assert events == ["page", "COMMIT"] * 3 + ["validate"]
                else:
                    assert events == ["page"] * 12 + ["validate", "COMMIT"]
        if outcome == "numeric":
            with closing(prefix.connect()) as conn:
                assert conn.execute(f'SELECT x,y,z FROM "{table}" ORDER BY id').fetchall() == [
                    (x, y, 10 * x + y) for x in range(3) for y in range(4)
                ]
    assert protected_state(path) == before


def test_prefix_cache_distinguishes_tables_with_the_same_watermark(tmp_path):
    path = tmp_path / "table.db"
    run_id, guid, table = make_run(path)
    with closing(sqlite3.connect(path)) as writer, closing(TrustedLiveReadService(path)) as service:
        dataset = service.submit_plot_dataset(guid).wait()
        first = service.submit_plot_prefix(dataset).wait()
        writer.execute(f'CREATE TABLE replacement AS SELECT id, x, y, z + 1 AS z FROM "{table}"')
        writer.execute("UPDATE runs SET result_table_name='replacement' WHERE run_id=?", (run_id,))
        writer.commit()
        before = protected_state(path)
        with pytest.raises(TrustedLiveQueryError, match="identity changed"):
            service.submit_plot_prefix(dataset).wait()
        current = service.submit_plot_dataset(guid).wait()
        second = service.submit_plot_prefix(current).wait()
        assert first.watermark == second.watermark and second is not first
        with closing(second.connect()) as connection:
            assert connection.execute("SELECT z FROM replacement WHERE id=1").fetchone() == (1,)
        assert protected_state(path) == before


@pytest.mark.parametrize("change", ["same", "append", "identity", pytest.param("expire", marks=pytest.mark.timing)])
def test_preview_allows_prefix_validation_but_no_data_pages(tmp_path, monkeypatch, change):
    from qplot.datahandling import trusted_live_service

    path = tmp_path / "refresh.db"
    run_id, guid, table = make_run(path)
    ready, resume = threading.Event(), threading.Event()
    finish = threading.Event()
    events = []

    class Preview:
        def __init__(self, executor, path):
            self.bind_executor(executor)

        def bind_executor(self, executor):
            self.executor = executor

        def derived_source_observation(self, run_id, **kwargs):
            self.executor.query("SELECT 1")
            ready.set()
            assert resume.wait(10)
            self.executor.query("SELECT 2")
            if change == "expire":
                assert finish.wait(10)
            self.executor.query("SELECT 3")
            events.append("preview")
            return run_id

    wait = TrustedLiveReaderSupervisor.wait

    def observe(supervisor, job, **kwargs):
        result = wait(supervisor, job, **kwargs)
        if isinstance(result, tuple) and result[0].columns[:1] == ("guid",):
            events.append("validate")
            if change == "expire":
                # Make the control thread inspect the queue while validation
                # is active, before the stale capture regains a queued deadline.
                other = service.submit_cheap_run(run_id, deadline=time.monotonic() - 1)
                with pytest.raises(TrustedReadRequestDeadlineError):
                    other.wait(1)
        if isinstance(result, TrustedQueryResult) and result.columns[:1] == ("id",):
            events.append("page")
        return result

    monkeypatch.setattr(trusted_live_service, "TrustedMetadataQueryAdapter", Preview)
    with closing(sqlite3.connect(path)) as writer, closing(TrustedLiveReadService(path)) as service:
        dataset = service.submit_plot_dataset(guid).wait()
        prefix = service.submit_plot_prefix(dataset).wait()
        if change in ("append", "expire"):
            writer.execute(f'INSERT INTO "{table}" (x,y,z) VALUES (4,0,40)')
        elif change == "identity":
            writer.execute("UPDATE runs SET guid='replacement' WHERE run_id=?", (run_id,))
        writer.commit()
        before = protected_state(path)
        monkeypatch.setattr(TrustedLiveReaderSupervisor, "wait", observe)
        preview = service.submit_derived_source(run_id)
        try:
            assert ready.wait(10)
            deadline = time.monotonic() + 0.5 if change == "expire" else None
            refresh = service.submit_plot_prefix(dataset, deadline=deadline)
            if change == "same":
                # A distinct deadline prevents coalescing. The second check
                # must wait, even though the preview has another transaction.
                second = service.submit_plot_prefix(dataset, deadline=time.monotonic() + 20)
        finally:
            resume.set()
        if change == "expire":
            try:
                with pytest.raises(TrustedReadRequestDeadlineError):
                    refresh.wait(3)
                assert not preview.done
            finally:
                finish.set()
        assert preview.wait(10) == run_id
        if change == "identity":
            with pytest.raises(TrustedLiveQueryError, match="identity changed"):
                refresh.wait(10)
        elif change == "append":
            assert refresh.wait(10).row_count == prefix.row_count + 1
        elif change == "same":
            assert refresh.wait(10) is prefix
            assert second.wait(10) is prefix
        tail = {"same": ["validate"], "append": ["page"], "identity": [], "expire": []}
        assert events == ["validate", "preview", *tail[change]]
        assert protected_state(path) == before


def test_cancel_during_private_batch_keeps_the_reader_available(tmp_path, monkeypatch):
    path = tmp_path / "cancel.db"
    _, guid, table = make_run(path)
    with closing(sqlite3.connect(path)) as writer:
        writer.executemany(f'INSERT INTO "{table}" (x,y,z) VALUES (?,?,?)',
                           ((4, y, y) for y in range(1024)))
        writer.commit()
    before = protected_state(path)
    writing, resume = threading.Event(), threading.Event()
    interrupted = []

    class Spool(sqlite3.Connection):
        def executemany(self, sql, rows):
            writing.set()
            assert resume.wait(10)
            try:
                return super().executemany(sql, rows)
            except sqlite3.OperationalError as error:
                interrupted.append(error.sqlite_errorcode)
                raise

    def open_spool(target):
        assert target.name == "results.db" and not target.exists()
        return sqlite3.connect(target, factory=Spool)

    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        monkeypatch.setattr(trusted_plot, "sqlite3", SimpleNamespace(
            connect=open_spool, OperationalError=sqlite3.OperationalError,
            SQLITE_INTERRUPT=sqlite3.SQLITE_INTERRUPT,
        ))
        request = service.submit_plot_prefix(dataset)
        assert writing.wait(10)
        assert request.cancel()
        resume.set()
        with pytest.raises(TrustedReadRequestCancelledError):
            request.wait()
        assert service.submit_plot_dataset(guid).wait().guid == guid
        assert interrupted == [sqlite3.SQLITE_INTERRUPT]
    finally:
        resume.set()
        service.close()
    assert protected_state(path) == before


@pytest.mark.parametrize("description", [None, "{}", "empty"])
def test_unavailable_plot_description_does_not_retire_reader(tmp_path, monkeypatch, description):
    from qcodes.dataset.descriptions.dependencies import InterDependencies_
    from qcodes.dataset.descriptions.rundescriber import RunDescriber
    from qcodes.dataset.descriptions.versioning.serialization import to_json_for_storage

    from qplot.datahandling.trusted_plot import PlotMetadataUnavailableError

    path = tmp_path / "not-started.db"
    run_id, guid, _ = make_run(path, dimensions=1)
    _, other_guid, _ = make_run(path, dimensions=1)
    writer = sqlite3.connect(path)
    original = writer.execute("SELECT run_description FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
    if description == "empty":
        description = to_json_for_storage(RunDescriber(InterDependencies_()))
    writer.execute("UPDATE runs SET run_description=? WHERE run_id=?", (description, run_id))
    writer.commit()
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    service = TrustedLiveReadService(path)
    try:
        with pytest.raises(PlotMetadataUnavailableError):
            service.submit_plot_dataset(guid).wait()
        assert not service.closed and not service.closing
        assert service.submit_plot_dataset(other_guid).wait().guid == other_guid
        assert protected_state(path) == before
        writer.execute("UPDATE runs SET run_description=? WHERE run_id=?", (original, run_id))
        writer.commit()
        after_write = protected_state(path)
        assert service.submit_plot_dataset(guid).wait().guid == guid
        assert protected_state(path) == after_write
    finally:
        service.close()
        writer.close()


@pytest.mark.parametrize("finish", ["subscriber_cancel", "deadline", "close"])
def test_suspended_capture_lifecycle_and_shared_subscribers(tmp_path, monkeypatch, finish):
    from qplot.datahandling import trusted_plot
    from qplot.datahandling.trusted_live_service import (
        TrustedReadRequestDeadlineError,
        TrustedReadServiceClosedError,
    )

    path = tmp_path / "suspended.db"
    _, guid, _ = make_run(path, arrays=True)
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    original = trusted_plot.plot_prefix
    original_init = trusted_plot.PlotPrefix.__init__
    reached, release = threading.Event(), threading.Event()
    spools = []
    closed_on = []

    def record_spool(self):
        original_init(self)
        spools.append(self.path)

    def suspend(executor, dataset):
        steps = original(executor, dataset)
        try:
            next(steps)  # Suspend inside an array record's private BLOB writer.
            reached.set()
            while not release.is_set():
                executor.check_cancelled()
                time.sleep(0.002)
                yield
            return (yield from steps)
        finally:
            steps.close()
            closed_on.append(threading.get_ident())

    monkeypatch.setattr(trusted_plot.PlotPrefix, "__init__", record_spool)
    monkeypatch.setattr(trusted_plot, "plot_prefix", suspend)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        request = service.submit_plot_prefix(
            dataset, deadline=time.monotonic() + 0.5 if finish == "deadline" else None,
        )
        assert reached.wait(5)
        if finish == "subscriber_cancel":
            second = service.submit_plot_prefix(dataset)
            assert request._state.operation_id == second._state.operation_id
            assert second.progress is request.progress
            cancelled_progress = request.progress
            assert request.cancel()
            with pytest.raises(TrustedReadRequestCancelledError):
                request.wait()
            assert not second.done
            release.set()
            assert second.wait().row_count == 3
            assert request.progress is cancelled_progress
            assert second.progress.phase == "Validating plot data"
            assert len(spools) == 1
        elif finish == "deadline":
            with pytest.raises(TrustedReadRequestDeadlineError):
                request.wait(5)
        else:
            service.close_async()
            with pytest.raises(TrustedReadServiceClosedError):
                request.wait(5)
    finally:
        release.set()
        service.close()
    assert closed_on == [service._dispatcher_thread.ident]
    if finish != "subscriber_cancel":
        assert all(not spool.exists() for spool in spools)
    assert protected_state(path) == before


@pytest.mark.parametrize("arrays,dimensions,limit", [
    (False, 2, 2_000_000), (True, 2, 2_000_000),
    (False, 2, 4), (True, 2, 4), (False, 1, 2_000_000),
])
def test_trusted_worker_data_and_source_protection(tmp_path, monkeypatch, arrays, dimensions, limit):
    path = tmp_path / "source.db"
    _, guid, _ = make_run(path, arrays=arrays, dimensions=dimensions)
    # Retain a writer so the WAL exists throughout the reader session.
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE unrelated(payload)")
    writer.execute("INSERT INTO unrelated VALUES (zeroblob(8000000))")
    writer.commit()
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        result = work(dataset, limit=limit)
        if dimensions == 2:
            np.testing.assert_array_equal(result.dataGrid, np.arange(3)[:, None] * 10 + np.arange(4))
        else:
            np.testing.assert_array_equal(result.axis_data["y"], [0, 10, 20])
        assert protected_state(path) == before
    finally:
        service.close()
        assert protected_state(path) == before
        writer.close()


def test_live_append_refresh_has_no_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "live.db"
    run_id, guid, table = make_run(path)
    writer = sqlite3.connect(path)
    writer.execute("UPDATE runs SET is_completed=0 WHERE run_id=?", (run_id,))
    writer.commit()
    prohibit_snapshots(monkeypatch)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        first = work(dataset)
        assert first.dataset_completed is False
        writer.executemany(f'INSERT INTO "{table}" (x,y,z) VALUES (?,?,?)',
                           [(3, y, 30 + y) for y in range(4)])
        writer.execute("UPDATE runs SET is_completed=1 WHERE run_id=?", (run_id,))
        writer.commit()
        before = protected_state(path)
        second = work(dataset)
        np.testing.assert_array_equal(second.dataGrid, np.arange(4)[:, None] * 10 + np.arange(4))
        assert second.dataset_completed is True
        assert protected_state(path) == before
    finally:
        service.close()
        writer.close()


@pytest.mark.parametrize("cancel", [False, True])
def test_capture_releases_reader_between_pages(tmp_path, monkeypatch, cancel):
    from qplot.datahandling import trusted_plot
    from qplot.datahandling.trusted_live_service import _BrokerQueryExecutor
    path = tmp_path / "concurrent.db"
    run_id, guid, table = make_run(path)
    writer = sqlite3.connect(path)
    writer.execute("UPDATE runs SET is_completed=0 WHERE run_id=?", (run_id,))
    writer.commit()
    monkeypatch.setattr(trusted_plot, "PAGE_ROWS", 2)
    prohibit_snapshots(monkeypatch)
    reached, resume = threading.Event(), threading.Event()
    original = _BrokerQueryExecutor.query

    def pause_after_page(self, sql, *args, **kwargs):
        result = original(self, sql, *args, **kwargs)
        if "WHERE id>? AND id<=?" in sql and not reached.is_set():
            reached.set()
            assert resume.wait(5)
        return result

    monkeypatch.setattr(_BrokerQueryExecutor, "query", pause_after_page)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        request = service.submit_plot_prefix(dataset)
        assert reached.wait(5)
        # A completed pinned-reader page must not retain a WAL reader mark.
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        writer.executemany(f'INSERT INTO "{table}" (x,y,z) VALUES (?,?,?)',
                           [(3, y, 30 + y) for y in range(4)])
        writer.commit()
        if cancel:
            assert request.cancel()
        resume.set()
        if cancel:
            with pytest.raises(TrustedReadRequestCancelledError):
                request.wait()
        else:
            prefix = request.wait()
            assert prefix.row_count == 12  # committed append is beyond the watermark
        second = service.submit_plot_prefix(dataset).wait()
        assert second.row_count == 16
    finally:
        resume.set()
        service.close()
        writer.close()


@pytest.mark.parametrize("inline_limit", [256, 128])
def test_complex_scalars_travel_in_bounded_pages_unless_oversized(tmp_path, monkeypatch, inline_limit):
    from contextlib import closing

    from qcodes.dataset import (
        Measurement,
        initialise_or_create_database_at,
        load_or_create_experiment,
    )

    from qplot.datahandling import trusted_plot
    from qplot.datahandling.trusted_live_service import _BrokerQueryExecutor

    path = tmp_path / "complex.db"
    initialise_or_create_database_at(str(path), journal_mode="WAL")
    experiment = load_or_create_experiment("plots", sample_name="disposable")
    measurement = Measurement(exp=experiment)
    measurement.register_custom_parameter("x")
    # The broker bounds result names. A long parameter name repeated in
    # an unaliased CASE expression can make the generated name too long.
    first = "a" * 350
    for name in (first, "b"):
        measurement.register_custom_parameter(name, setpoints=("x",), paramtype="complex")
    with measurement.run() as saver:
        for i in range(6):
            saver.add_result(("x", i), (first if i % 2 else "b", complex(i, -i - 1)))
        guid, table = saver.dataset.guid, saver.dataset.table_name
    saver.dataset.conn.close()
    experiment.conn.close()
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    monkeypatch.setattr(trusted_plot, "BLOB_CHUNK_BYTES", 1024)
    monkeypatch.setattr(trusted_plot, "INLINE_COMPLEX_BYTES", inline_limit)
    original = _BrokerQueryExecutor.query
    pages, chunks = [], []

    def observe(self, sql, *args, **kwargs):
        result = original(self, sql, *args, **kwargs)
        if "WHERE id>? AND id<=?" in sql:
            pages.append(sum(len(v) for row in result.rows for v in row if isinstance(v, bytes)))
        if "qplot_read_blob" in sql:
            chunks.append(len(result.rows[0][0]))
        return result

    monkeypatch.setattr(_BrokerQueryExecutor, "query", observe)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        prefix = service.submit_plot_prefix(dataset).wait()
        with closing(prefix.connect(decode_arrays=True)) as connection:
            rows = connection.execute(f'SELECT x,"{first}",b FROM "{table}" ORDER BY id').fetchall()
        assert rows == [(i, complex(i, -i - 1), None) if i % 2 else (i, None, complex(i, -i - 1))
                        for i in range(6)]
        assert prefix.decode_bytes == 128 * 3 * len(rows) + sum(pages) + sum(chunks)
        assert max(pages + chunks) <= trusted_plot.BLOB_CHUNK_BYTES
        if inline_limit == 256:
            # Even sparse rows must budget for both complex columns.
            assert not chunks and len(pages) == 3 and all(pages)
        else:
            assert chunks and not any(pages)
    finally:
        service.close()
    assert protected_state(path) == before


def test_large_blob_is_chunked_and_precision_is_preserved(tmp_path, monkeypatch):
    from io import BytesIO
    path = tmp_path / "arrays.db"
    _, guid, table = make_run(path, arrays=True)
    values = np.arange(600_000, dtype=np.int64) + 2**53
    stream = BytesIO()
    np.save(stream, values, allow_pickle=False)
    writer = sqlite3.connect(path)
    writer.execute(f'DELETE FROM "{table}"')
    writer.execute(f'INSERT INTO "{table}" (x,y,z) VALUES (?,?,?)',
                   (0, stream.getvalue(), stream.getvalue()))
    writer.commit()
    prohibit_snapshots(monkeypatch)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        prefix = service.submit_plot_prefix(dataset).wait()
        with prefix.connect(decode_arrays=True) as connection:
            stored = connection.execute(f'SELECT z FROM "{table}"').fetchone()[0]
            np.testing.assert_array_equal(stored, values)
            assert stored.dtype == np.int64
        connection.close()
        assert prefix.path.stat().st_size < 12_000_000
    finally:
        service.close()
        writer.close()


def test_incremental_blob_reader_limits_and_native_protection(tmp_path):
    from qplot.datahandling.trusted_live import (
        TrustedLiveReader,
        TrustedLiveSqlRejectedError,
    )
    from tests.support.datahandling.trusted_live import _assert_safe_audit
    path = tmp_path / "blob.db"
    with sqlite3.connect(path) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE blobs(payload BLOB)")
        writer.execute("INSERT INTO blobs VALUES (zeroblob(5000000))")
    before = protected_state(path)
    with TrustedLiveReader.open(path) as reader:
        assert reader.query("SELECT qplot_read_blob('blobs','payload',1,4999990,10)").rows == ((bytes(10),),)
        for offset, length in [(-1, 1), (0, -1), (0, 262145), (0.5, 1)]:
            with pytest.raises(TrustedLiveSqlRejectedError):
                reader.query("SELECT qplot_read_blob('blobs','payload',1,?,?)", (offset, length))
        assert reader.query("SELECT 1").rows == ((1,),)
        _assert_safe_audit(reader.audit().counters)
    assert protected_state(path) == before
    writer.close()


def test_accepted_trusted_failure_never_falls_back(tmp_path, monkeypatch):
    from qplot.datahandling import trusted_plot
    from qplot.datahandling.trusted_live import TrustedLiveReaderUnavailableError
    path = tmp_path / "failure.db"
    _, guid, _ = make_run(path)
    prohibit_snapshots(monkeypatch)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        def fail(*_args):
            raise TrustedLiveReaderUnavailableError("accepted session failure")
        monkeypatch.setattr(trusted_plot, "plot_prefix", fail)
        worker = worker_module.loader(dataset.cache, dataset.paramspecs["z"], dataset.paramspecs,
                        {"x": "y", "y": "x"})
        errors, finished = [], []
        worker.emitter.errorOccurred.connect(errors.append)
        worker.emitter.finished.connect(finished.append)
        worker.run()
        assert finished == [False]
        assert len(errors) == 1 and isinstance(errors[0], TrustedLiveReaderUnavailableError)
        assert not hasattr(worker, "dataGrid")
    finally:
        service.close()


def test_plot_worker_cancel_discards_partial_prefix(tmp_path, monkeypatch):
    from PyQt6 import QtCore

    from qplot.datahandling.trusted_live_service import _BrokerQueryExecutor
    path = tmp_path / "cancel.db"
    _, guid, _ = make_run(path)
    before = protected_state(path)
    prohibit_snapshots(monkeypatch)
    reached, resume = threading.Event(), threading.Event()
    original = _BrokerQueryExecutor.query
    def pause_after_page(self, sql, *args, **kwargs):
        result = original(self, sql, *args, **kwargs)
        if "WHERE id>? AND id<=?" in sql:
            reached.set()
            assert resume.wait(5)
        return result
    monkeypatch.setattr(_BrokerQueryExecutor, "query", pause_after_page)
    service = TrustedLiveReadService(path)
    thread = None
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        worker = worker_module.loader(dataset.cache, dataset.paramspecs["z"], dataset.paramspecs,
                        {"x": "y", "y": "x"})
        finished = []
        worker.emitter.finished.connect(finished.append, QtCore.Qt.ConnectionType.DirectConnection)
        thread = threading.Thread(target=worker.run)
        thread.start()
        assert reached.wait(5)
        worker.cancel()
        resume.set()
        thread.join(5)
        assert not thread.is_alive()
        assert finished == [False]
        assert not hasattr(worker, "cache_data")
        assert not hasattr(worker, "dataGrid")
        assert worker._trusted_prefix is None
    finally:
        resume.set()
        if thread is not None:
            thread.join(5)
        service.close()
    assert protected_state(path) == before


def test_huge_planned_line_is_rejected_before_cache_allocation(tmp_path, monkeypatch):
    from qcodes.dataset.descriptions.rundescriber import RunDescriber
    from qcodes.dataset.descriptions.versioning import serialization
    path = tmp_path / "planned.db"
    run_id, guid, _ = make_run(path, dimensions=1)
    with sqlite3.connect(path) as writer:
        text = writer.execute("SELECT run_description FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
        description = serialization.from_json_to_current(text)
        huge = RunDescriber(description.interdeps, shapes={"z": (100_000_000,)})
        writer.execute("UPDATE runs SET run_description=? WHERE run_id=?",
                       (serialization.to_json_for_storage(huge), run_id))
    writer.close()
    prohibit_snapshots(monkeypatch)
    service = TrustedLiveReadService(path)
    try:
        dataset = service.submit_plot_dataset(guid).wait()
        worker = worker_module.loader(dataset.cache, dataset.paramspecs["z"], dataset.paramspecs,
                        {"x": "x", "y": "z"})
        errors, finished = [], []
        worker.emitter.errorOccurred.connect(errors.append)
        worker.emitter.finished.connect(finished.append)
        worker.run()
        assert finished == [False]
        assert len(errors) == 1 and "decoding budget" in str(errors[0])
        assert not hasattr(worker, "cache_data")
    finally:
        service.close()
