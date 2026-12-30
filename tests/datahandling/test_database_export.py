"""Standalone backup visibility and source preservation."""

import hashlib
import multiprocessing
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from qplot.datahandling import database_export
from qplot.datahandling.database_export import export_database_copy, require_source
from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.readonly import sqlite_read_only_uri
from tests.support.datahandling.database_export import (
    blocked_backup,
    exiting_backup,
    scripted_backup,
    swap_during_snapshot,
)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def insert_embedded_run(writer, run_id, value):
    table = f"results_{run_id}"
    writer.execute("INSERT INTO runs(run_id, result_table_name) VALUES (?, ?)", (run_id, table))
    writer.execute(f'CREATE TABLE "{table}" (value BLOB)')
    writer.execute(f'INSERT INTO "{table}" VALUES (?)', (value,))


@pytest.fixture
def export_scratch(tmp_path, monkeypatch):
    folder = tmp_path / "private-exports"
    folder.mkdir()
    monkeypatch.setattr(database_export, "tempfile", SimpleNamespace(
        TemporaryDirectory=partial(tempfile.TemporaryDirectory, dir=folder),
    ))
    return folder


@pytest.mark.parametrize("live", [False, True])
def test_export_standalone_preserves_source(tmp_path, live):
    path = tmp_path / "source.db"
    writer = sqlite3.connect(path)
    writer.execute("CREATE TABLE runs(run_id INTEGER PRIMARY KEY, result_table_name TEXT)")
    insert_embedded_run(writer, 196, b"earlier")
    writer.commit()
    if live:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
    insert_embedded_run(writer, 197, b"newest" * 100000)
    writer.commit()
    protected = [path] + ([Path(str(path) + "-wal")] if live else [])
    before = {str(p): (digest(p), p.stat().st_mtime_ns) for p in protected}
    stage = tmp_path / "stage.db"
    stage.touch()
    progress = []
    try:
        export_database_copy(
            stage, instance=database_instance(path), live=live,
            cancelled=lambda: False, progress=lambda *args: progress.append(args),
        )
        assert before == {str(p): (digest(p), p.stat().st_mtime_ns) for p in protected}
        with closing(sqlite3.connect(stage.as_uri() + "?mode=ro&immutable=1", uri=True)) as copy:
            assert copy.execute("SELECT run_id FROM runs").fetchall() == [(196,), (197,)]
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert not Path(str(stage) + "-wal").exists()
        assert progress
    finally:
        writer.close()


@pytest.mark.parametrize("current", [frozenset(), frozenset({(1, 31)})], ids=["lost", "disjoint"])
def test_copy_rejects_a_different_accepted_sidecar_before_start(tmp_path, monkeypatch, current):
    source = tmp_path / "source.db"
    source.write_bytes(b"inert source")
    accepted = replace(database_instance(source), sidecar_identities=frozenset({(1, 30)}))
    observed = replace(accepted, sidecar_identities=current)
    monkeypatch.setattr(database_export, "database_instance", lambda _path: observed)
    with pytest.raises(RuntimeError, match="sidecar"):
        require_source(accepted)
    assert source.read_bytes() == b"inert source"


@pytest.mark.parametrize("suffix", ["-journal", "-wal"])
def test_backup_rejects_sidecar_swapped_for_the_entire_snapshot(tmp_path, monkeypatch, suffix):
    path = tmp_path / "source.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER PRIMARY KEY, result_table_name TEXT)")
        insert_embedded_run(writer, 1, b"first")
    # Two byte-identical files isolate identity from the recovery contents.
    sidecar = Path(f"{path}{suffix}")
    sidecar.touch(exist_ok=False)
    approved = database_instance(path)
    assert approved.sidecar_identities
    stage = tmp_path / "copy.stage"
    stage.touch()
    context = multiprocessing.get_context("spawn")

    def process(*, target, args, **kwargs):
        return context.Process(target=swap_during_snapshot, args=(target, sidecar, *args), **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(database_export, "multiprocessing", SimpleNamespace(
            get_context=lambda _: SimpleNamespace(Process=process, Pipe=context.Pipe),
        ))
        with pytest.raises(RuntimeError, match="sidecar"):
            export_database_copy(stage, instance=approved, live=False, cancelled=lambda: False,
                                 progress=lambda *args: None)
    assert stage.stat().st_size == 0
    assert database_instance(path).sidecar_identities == approved.sidecar_identities
    export_database_copy(stage, instance=approved, live=False, cancelled=lambda: False, progress=lambda *args: None)
    assert stage.stat().st_size > 0


@pytest.mark.parametrize("writer_active", [False, True])
def test_copy_accepts_new_writer_or_reader_sidecars(tmp_path, writer_active):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE runs(run_id INTEGER PRIMARY KEY, result_table_name TEXT)")
        insert_embedded_run(writer, 1, b"first")
    selected = database_instance(source)
    assert not selected.sidecar_identities
    stage = tmp_path / "stage.db"
    stage.touch()
    writer = sqlite3.connect(source) if writer_active else None
    try:
        if writer is not None:
            insert_embedded_run(writer, 2, b"committed")
            writer.commit()
            assert database_instance(source).sidecar_identities
        protected = [source, Path(f"{source}-wal")] if writer_active else [source]
        before = [(digest(path), path.stat().st_mtime_ns) for path in protected]
        accepted = export_database_copy(
            stage, instance=selected, live=True,
            cancelled=lambda: False, progress=lambda *_: None,
        )
        assert accepted.sidecar_identities == database_instance(source).sidecar_identities
        assert [(digest(path), path.stat().st_mtime_ns) for path in protected] == before
        with closing(sqlite3.connect(sqlite_read_only_uri(stage, immutable=True), uri=True)) as copy:
            ids = copy.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall()
            assert ids == ([(1,), (2,)] if writer_active else [(1,)])
    finally:
        if writer is not None:
            writer.close()


def test_copy_rechecks_additions_seen_only_by_the_backup_process(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    stage = tmp_path / "stage.db"
    stage.touch()
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE runs(run_id INTEGER PRIMARY KEY, result_table_name TEXT)")
        insert_embedded_run(writer, 1, b"first")
        writer.commit()
        actual = database_instance(source)
        assert actual.sidecar_identities
        # Only the parent sees the simulated loss. The spawned reader binds
        # the real WAL, which the test writer keeps open and unchanged.
        selected = replace(actual, sidecar_identities=frozenset())
        monkeypatch.setattr(database_export, "database_instance", lambda path: selected)
        progress = []
        with pytest.raises(RuntimeError, match="sidecar"):
            export_database_copy(stage, instance=selected, live=True, cancelled=lambda: False,
                                 progress=lambda message, *_: progress.append(message))
        assert "Checking standalone database" in progress
        assert stage.stat().st_size == 0


def test_cancel_during_copy_does_not_write_stage(tmp_path):
    path = tmp_path / "source.db"
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER PRIMARY KEY, value BLOB)")
        writer.execute("INSERT INTO runs VALUES (1, zeroblob(3000000))")
    stage = tmp_path / "stage.db"
    stage.touch()
    cancelled = False

    def progress(phase, *_args):
        nonlocal cancelled
        if phase == "Copying committed data":
            cancelled = True

    with pytest.raises(InterruptedError):
        export_database_copy(stage, instance=database_instance(path), live=True,
                             cancelled=lambda: cancelled, progress=progress)
    assert stage.stat().st_size == 0


def test_replaced_source_is_rejected(tmp_path):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER)")
    instance = database_instance(source)
    source.rename(tmp_path / "old.db")
    source.write_bytes(b"different database")
    stage = tmp_path / "stage.db"
    stage.touch()
    with pytest.raises(RuntimeError, match="replaced"):
        export_database_copy(stage, instance=instance, live=True,
                             cancelled=lambda: False, progress=lambda *_: None)
    assert stage.read_bytes() == b""
    assert source.read_bytes() == b"different database"


@pytest.mark.parametrize("abort, error, message", [
    pytest.param("cancel", InterruptedError, "cancelled", id="cancel"),
    pytest.param("deadline", TimeoutError, "timed out", id="total-deadline"),
    pytest.param("no-progress", TimeoutError, "restarted", id="no-progress"),
    pytest.param("silent", TimeoutError, "stopped responding", id="silent-child"),
    pytest.param("repeated", TimeoutError, "restart", id="repeated-restarts"),
])
def test_aborting_started_export_reaps_child_and_removes_private_files(
    tmp_path, monkeypatch, export_scratch, abort, error, message,
):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER)")
    stage = tmp_path / "stage.db"
    stage.touch()
    before = source.read_bytes()
    clock = [time.monotonic()]
    cancelled = False
    observed_pids = set()
    prior_pids = {child.pid for child in multiprocessing.active_children()}
    pages = {"silent": (8,), "repeated": (8, 1) * 20}.get(abort, (8, 1))
    use_scripted_backup(monkeypatch, pages, finish=False)
    monkeypatch.setattr(database_export, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def progress(phase, *_args):
        nonlocal cancelled
        if phase != "Copying committed data":
            return
        observed_pids.add(_observe_export_child(export_scratch, prior_pids))
        cancelled = abort == "cancel"
        if abort in ("deadline", "no-progress", "silent"):
            clock[0] += 61
        elif abort == "repeated":
            clock[0] += 1

    with pytest.raises(error, match=message):
        export_database_copy(stage, instance=database_instance(source), live=True,
                             cancelled=lambda: cancelled, progress=progress,
                             timeout=60 if abort == "deadline" else 1800)
    assert observed_pids
    assert not observed_pids & {child.pid for child in multiprocessing.active_children()}
    assert not list(export_scratch.iterdir())
    assert stage.read_bytes() == b""
    assert source.read_bytes() == before


def use_scripted_backup(monkeypatch, pages, *, finish):
    context = multiprocessing.get_context("spawn")

    def process(**options):
        options["target"] = partial(scripted_backup, pages=pages, finish=finish)
        return context.Process(**options)

    monkeypatch.setattr(database_export, "multiprocessing", SimpleNamespace(
        get_context=lambda _method: SimpleNamespace(Pipe=context.Pipe, Process=process),
    ))


def test_one_late_restart_allows_steady_catch_up(tmp_path, monkeypatch, export_scratch):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER)")
    before = source.read_bytes()
    stage = tmp_path / "stage.db"
    stage.touch()
    clock = [time.monotonic()]
    monkeypatch.setattr(database_export, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    pages = [9, *range(1, 11)]
    use_scripted_backup(monkeypatch, pages, finish=True)
    completed = []

    def progress(phase, count, _total):
        if phase == "Copying committed data":
            completed.append(count)
            clock[0] += 9  # Eight advancing steps before catching the previous high water mark.

    export_database_copy(stage, instance=database_instance(source), live=True,
                         cancelled=lambda: False, progress=progress)
    assert completed == pages
    assert not list(export_scratch.iterdir())
    assert stage.read_bytes() == b"private export scratch"
    assert source.read_bytes() == before


def _assert_private_export_files(export_scratch):
    files = list(export_scratch.glob("*/copy.db*"))
    assert {path.name for path in files} == {
        "copy.db", "copy.db-wal", "copy.db-shm", "copy.db-journal",
    }
    assert all(path.read_bytes() == b"private export scratch" for path in files)


def _observe_export_child(export_scratch, prior_pids):
    children = [child for child in multiprocessing.active_children()
                if child.pid not in prior_pids and child.name == "qplot-database-export"]
    assert len(children) == 1
    assert children[0].is_alive()
    _assert_private_export_files(export_scratch)
    return children[0].pid


@pytest.mark.parametrize("outcome, message", [
    pytest.param("missing-result", "stopped unexpectedly", id="missing-result"),
    pytest.param("unsuccessful-exit", "did not close cleanly", id="unsuccessful-exit"),
])
def test_incomplete_export_reaps_child_and_never_copies_its_output(
    tmp_path, monkeypatch, export_scratch, outcome, message,
):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER)")
    before = source.read_bytes()
    stage = tmp_path / "stage.db"
    stage.touch()
    released = multiprocessing.get_context("spawn").Event()
    prior_pids = {child.pid for child in multiprocessing.active_children()}
    observed_pids = set()
    monkeypatch.setattr(database_export, "_backup_child", partial(
        exiting_backup, released=released, outcome=outcome,
    ))

    def progress(phase, *_args):
        if phase != "Copying committed data":
            return
        observed_pids.add(_observe_export_child(export_scratch, prior_pids))
        released.set()

    with pytest.raises(RuntimeError, match=message):
        export_database_copy(stage, instance=database_instance(source), live=True,
                             cancelled=lambda: False, progress=progress)

    assert observed_pids
    assert not observed_pids & {child.pid for child in multiprocessing.active_children()}
    assert not list(export_scratch.iterdir())
    assert stage.read_bytes() == b""
    assert source.read_bytes() == before


@pytest.mark.parametrize("operation", ["poll", "receive"])
def test_export_pipe_disconnect_is_reported_and_child_cleanup_completes(
    tmp_path, monkeypatch, export_scratch, operation,
):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER)")
    before = source.read_bytes()
    stage = tmp_path / "stage.db"
    stage.touch()
    context = multiprocessing.get_context("spawn")
    disconnected = False
    pipe_error = BrokenPipeError("injected export pipe disconnect")
    prior_pids = {child.pid for child in multiprocessing.active_children()}
    observed_pids = set()

    def pipe(**kwargs):
        receive, send = context.Pipe(**kwargs)

        def poll(timeout):
            if disconnected:
                if operation == "poll":
                    raise pipe_error
                return True
            return receive.poll(timeout)

        def recv():
            if disconnected:
                raise pipe_error
            return receive.recv()

        return SimpleNamespace(poll=poll, recv=recv, close=receive.close), send

    monkeypatch.setattr(database_export, "multiprocessing", SimpleNamespace(
        get_context=lambda _mode: SimpleNamespace(Pipe=pipe, Process=context.Process),
    ))
    monkeypatch.setattr(database_export, "_backup_child", blocked_backup)

    def progress(phase, *_args):
        nonlocal disconnected
        if phase == "Copying committed data":
            observed_pids.add(_observe_export_child(export_scratch, prior_pids))
            disconnected = True

    with pytest.raises(RuntimeError, match="stopped unexpectedly") as failure:
        export_database_copy(stage, instance=database_instance(source), live=True,
                             cancelled=lambda: False, progress=progress)

    assert failure.value.__cause__ is pipe_error
    assert observed_pids
    assert not observed_pids & {child.pid for child in multiprocessing.active_children()}
    assert not list(export_scratch.iterdir())
    assert stage.read_bytes() == b""
    assert source.read_bytes() == before


def test_existing_staging_contents_are_not_overwritten(tmp_path):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER, result_table_name TEXT)")
    before = source.read_bytes()
    with pytest.raises(ValueError, match="private staging"):
        export_database_copy(source, instance=database_instance(source), live=False,
                             cancelled=lambda: False, progress=lambda *_: None)
    assert source.read_bytes() == before


def _measurement_database(tmp_path):
    from qplot.testdata import (
        AxisSpecification,
        MeasurementSpecification,
        RunSpecification,
        generate_database,
    )

    source = tmp_path / "measurement.db"
    generate_database((RunSpecification((MeasurementSpecification(
        "current", "Current", "A", (AxisSpecification("voltage", "Voltage", "V", 0, 1, 5),),
    ),)),), source)
    return source


def _first_run(source):
    with closing(sqlite3.connect(sqlite_read_only_uri(source, immutable=True), uri=True)) as copy:
        return copy.execute("SELECT run_id, guid FROM runs WHERE run_id = 1").fetchone()


def _start_export_when_released(release, *args):
    assert release.wait(20)
    database_export._backup_child(*args)


@pytest.mark.parametrize("missing", [False, True], ids=["completed", "child-error"])
def test_export_collects_messages_from_child_exiting_after_empty_poll(
    tmp_path, monkeypatch, export_scratch, missing,
):
    source = _measurement_database(tmp_path)
    selected_run = (999, "missing") if missing else _first_run(source)
    before = source.read_bytes()
    stage = tmp_path / "stage.db"
    stage.touch()
    context = multiprocessing.get_context("spawn")
    release = context.Event()
    phases = []

    def pipe(**kwargs):
        receive, send = context.Pipe(**kwargs)

        def poll(timeout):
            ready = receive.poll(timeout)
            if not release.is_set():
                assert not ready
                child, = (p for p in multiprocessing.active_children()
                          if p.name == "qplot-database-export")
                release.set()
                child.join(20)
                assert child.exitcode == 0
            return ready

        return SimpleNamespace(poll=poll, recv=receive.recv, close=receive.close), send

    monkeypatch.setattr(database_export, "_backup_child", partial(_start_export_when_released, release))
    monkeypatch.setattr(database_export, "multiprocessing", SimpleNamespace(
        get_context=lambda _mode: SimpleNamespace(Pipe=pipe, Process=context.Process),
    ))

    def export():
        export_database_copy(stage, instance=database_instance(source), live=False, selected_runs=(selected_run,),
                             cancelled=lambda: False, progress=lambda phase, *_: phases.append(phase))

    if not missing:
        export()
        with closing(sqlite3.connect(stage.as_uri() + "?mode=ro&immutable=1", uri=True)) as copy:
            assert copy.execute("SELECT run_id FROM runs").fetchall() == [(1,)]
        assert "Checking standalone database" in phases
    else:
        with pytest.raises(RuntimeError, match="selected runs are no longer present"):
            export()
        assert stage.read_bytes() == b""
    assert "Copying committed data" in phases
    assert source.read_bytes() == before
    assert not list(export_scratch.iterdir())


def test_real_qcodes_copy_preserves_metadata_and_measurements(tmp_path):
    from qplot.datahandling.readonly import load_by_id_read_only

    source = _measurement_database(tmp_path)
    target = tmp_path / "stage.db"
    target.touch()
    export_database_copy(target, instance=database_instance(source), live=True,
                         cancelled=lambda: False, progress=lambda *_: None)
    dumps = []
    for path in (source, target):
        connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            dumps.append(list(connection.iterdump()))
        finally:
            connection.close()
    assert dumps[0] == dumps[1]
    dataset = load_by_id_read_only(1, database_path=str(target))
    try:
        assert dataset.get_parameter_data()["current"]["current"].size == 5
    finally:
        dataset.conn.close()


@pytest.mark.parametrize("live", [False, True], ids=["snapshot", "live"])
def test_missing_selected_run_leaves_source_and_stage_unchanged(tmp_path, export_scratch, live):
    source = _measurement_database(tmp_path)
    selected = (_first_run(source), (999, "missing"))
    before = source.read_bytes()
    stage = tmp_path / "selected.db"
    stage.touch()

    with pytest.raises(RuntimeError, match="selected runs are no longer present"):
        export_database_copy(stage, instance=database_instance(source), live=live,
                             cancelled=lambda: False, progress=lambda *_: None, selected_runs=selected)

    assert stage.read_bytes() == b""
    assert source.read_bytes() == before
    assert not list(export_scratch.iterdir())


def test_external_results_are_not_misrepresented_as_standalone(tmp_path):
    source = tmp_path / "source.db"
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("CREATE TABLE runs(run_id INTEGER, result_table_name TEXT, raw_data_db_path TEXT)")
        writer.execute("CREATE TABLE recorded_results(value BLOB)")
        writer.execute("INSERT INTO runs VALUES (1, 'recorded_results', 'unavailable-external.db')")
    stage = tmp_path / "stage.db"
    stage.touch()
    with pytest.raises(RuntimeError, match="separate files"):
        export_database_copy(stage, instance=database_instance(source), live=True,
                             cancelled=lambda: False, progress=lambda *_: None)
    assert stage.read_bytes() == b""


def test_writer_can_commit_during_export(tmp_path):
    source = tmp_path / "live.db"
    writer = sqlite3.connect(source, timeout=1)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE runs(run_id INTEGER PRIMARY KEY, result_table_name TEXT)")
        insert_embedded_run(writer, 197, bytes(8_000_000))
        writer.commit()
        committed = False

        def progress(phase, completed, _total):
            nonlocal committed
            if phase == "Copying committed data" and completed > 0 and not committed:
                for run_id in (198, 199):
                    insert_embedded_run(writer, run_id, b"new")
                writer.commit()
                committed = True

        target = tmp_path / "stage.db"
        target.touch()
        export_database_copy(target, instance=database_instance(source), live=True,
                             cancelled=lambda: False, progress=progress)
        assert committed
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as copy:
            assert copy.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall() in (
                [(197,)], [(197,), (198,), (199,)],
            )
            assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        writer.close()

@pytest.mark.parametrize("live", [False, True])
def test_selected_runs_reopen_in_qcodes(tmp_path, live):
    from qcodes.dataset import (
        Measurement,
        initialise_or_create_database_at,
        load_by_id,
        load_or_create_experiment,
    )
    from qcodes.dataset.sqlite.database import connect
    path = tmp_path / "qcodes.db"
    initialise_or_create_database_at(str(path), journal_mode="WAL" if live else "DELETE")
    with closing(connect(str(path))) as writer:
        runs = []
        for i in range(3):
            experiment = load_or_create_experiment(f"experiment-{i}", "sample", conn=writer)
            measurement = Measurement(exp=experiment)
            measurement.register_custom_parameter("x")
            measurement.register_custom_parameter("y", setpoints=("x",))
            with measurement.run(write_in_background=False) as saver:
                saver.add_result(("x", i), ("y", i + 10))
                saver.dataset.add_metadata("note", f"run-{i}")
                saver.dataset.add_snapshot('{"station": {}}', overwrite=True)
                runs.append((saver.dataset.run_id, saver.dataset.guid, saver.dataset.table_name))
        # An unfinished run must remain unfinished in the copy.
        writer.execute("UPDATE runs SET is_completed=0, completed_timestamp=NULL WHERE run_id=?", (runs[2][0],))
        writer.commit()
        protected = [path] + ([Path(str(path) + "-wal")] if live else [])
        before = {str(p): (digest(p), p.stat().st_mtime_ns) for p in protected}
        stage = tmp_path / "selected.db"
        stage.touch()
        # Both numbers and both GUIDs are present. Only their pairing is wrong.
        crossed = ((runs[0][0], runs[2][1]), (runs[2][0], runs[0][1]))
        with pytest.raises(RuntimeError, match="selected runs"):
            export_database_copy(stage, instance=database_instance(path), live=live,
                                 cancelled=lambda: False, progress=lambda *_: None, selected_runs=crossed)
        assert stage.read_bytes() == b""
        phases = []
        export_database_copy(stage, instance=database_instance(path), live=live,
                             cancelled=lambda: False, progress=lambda phase, *_: phases.append(phase),
                             selected_runs=(runs[0][:2], runs[2][:2]))
        assert phases.index("Filtering selected runs") < phases.index("Checking standalone database")
        assert before == {str(p): (digest(p), p.stat().st_mtime_ns) for p in protected}
    with closing(connect(str(stage))) as exported:
        assert exported.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall() == [(runs[0][0],), (runs[2][0],)]
        assert exported.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 2
        assert exported.execute("SELECT name FROM sqlite_master WHERE name=?", (runs[1][2],)).fetchone() is None
        assert exported.execute("PRAGMA foreign_key_check").fetchall() == []
        for i in (0, 2):
            dataset = load_by_id(runs[i][0], conn=exported)
            assert dataset.guid == runs[i][1]
            assert dataset.metadata["note"] == f"run-{i}"
            assert dataset.snapshot == {"station": {}}
            assert dataset.get_parameter_data()["y"]["y"].tolist() == [i + 10]
            assert dataset.completed == (i == 0)


def test_empty_run_selection_rejected(tmp_path):
    with pytest.raises(ValueError, match="Select at least"):
        export_database_copy(tmp_path / "unused", instance=None, live=False,
                             cancelled=lambda: False, progress=lambda *_: None, selected_runs=())
