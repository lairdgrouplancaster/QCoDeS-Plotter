"""A trusted service and a copy must never discard known replacement history."""

import multiprocessing
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from qplot.datahandling import database, trusted_live
from qplot.datahandling.csv_export import export_raw_csv
from qplot.datahandling.database import database_access_error
from qplot.datahandling.database_export import export_database_copy, require_source
from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.readonly import (
    DatabaseInstanceChangedError,
    UnverifiableDatabaseWalError,
    quarantine_wal_for_replaced_database,
    replacement_wal_is_quarantined,
    sqlite_read_only_connection,
)
from qplot.datahandling.trusted_live import (
    TrustedLiveDeadlineExceededError,
    TrustedLiveReader,
    TrustedLiveSourceChangedError,
    TrustedLiveSourceIOError,
    TrustedLiveUnsupportedSourceError,
)
from qplot.datahandling.trusted_live_service import TrustedLiveReadService
from qplot.datahandling.trusted_live_supervisor import (
    TrustedLiveHelperExitedError,
    TrustedLiveReaderSupervisor,
)

READ = 'SELECT guid, s FROM runs, samples'


def _writer_image(path, guid, signal):
    """Only the fixture writer touches its own source. Return a one-page WAL."""
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE runs(run_id INTEGER, guid TEXT, result_table_name TEXT)")
        writer.execute("CREATE TABLE samples(s INTEGER)")
        writer.execute("INSERT INTO runs VALUES(1, ?, 'samples')", (guid,))
        writer.execute("INSERT INTO samples VALUES(0)")
        writer.commit()
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        writer.execute("UPDATE samples SET s=?", (signal,))
        writer.commit()
        return Path(f"{path}-wal").read_bytes()


def _new_file(path, contents):
    with path.open("xb") as output:
        output.write(contents)


def _state(*paths):
    return [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]


def _exit_before_reply(target, channel, method, *args):
    """Let the real worker reach its reply, then lose the transport entirely."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(args[channel], method, lambda *_: os._exit(73))
        target(*args)


@pytest.mark.parametrize("sidecar_only", [False, True])
def test_backup_rejection_is_visible_to_parent_callbacks_before_pipe_drain(tmp_path, monkeypatch, sidecar_only):
    path, moved = tmp_path / "source.db", tmp_path / "moved"
    original_frames = _writer_image(path, "A", 13)
    other = tmp_path / "other.db"
    _writer_image(other, "B", 78)
    wal = Path(f"{path}-wal")
    _new_file(wal, original_frames)
    before = _state(path, wal, other)
    selected = database_instance(path)
    stage = tmp_path / "stage.db"
    stage.touch()
    context = multiprocessing.get_context("spawn")
    start = context.Process.start
    observed = []

    def start_while_changed(process):
        displaced = wal if sidecar_only else path
        displaced.rename(moved)
        if not sidecar_only:
            other.rename(path)
        try:
            start(process)
            process.join(20)
            assert process.exitcode == 0
        finally:
            if not sidecar_only:
                path.rename(other)
            moved.rename(displaced)
        # Another parent operation can arrive before this one polls the
        # worker pipe. A lost sidecar alone must never quarantine the main.
        observed.append(replacement_wal_is_quarantined(path))

    monkeypatch.setattr(context.Process, "start", start_while_changed)
    with pytest.raises(RuntimeError, match="sidecar was replaced"):
        export_database_copy(stage, instance=selected, live=True, cancelled=lambda: False, progress=lambda *_: None)
    assert observed == [not sidecar_only]
    assert replacement_wal_is_quarantined(path) is not sidecar_only
    assert not stage.read_bytes()
    assert _state(path, wal, other) == before


@pytest.mark.parametrize(("route", "change"), [
    (route, change)
    for route in ("reader", "copy", "snapshot_copy", "probe")
    for change in ("replacement", "replacement_exit", "missing")
    if route != "probe" or change != "replacement_exit"
] + [("probe", stop) for stop in ("cancel", "timeout", "run_timeout")])
def test_child_observation_survives_restoration_before_the_parent_receives_it(
    tmp_path, monkeypatch, route, change,
):
    path, original, alternate = (tmp_path / name for name in ("selected.db", "original.db", "other.db"))
    _writer_image(path, "A", 13)
    other_frames = _writer_image(alternate, "B", 78)
    protected = _state(path, alternate)
    selected = require_source(database_instance(path))
    wal = Path(f"{path}-wal")
    stage = tmp_path / "stage.db"
    stage.touch()
    observations = []

    @contextmanager
    def changed_source():
        path.rename(original)
        if change != "missing":
            alternate.rename(path)
        if change == "replacement":
            _new_file(wal, other_frames)
        try:
            observations.append(database_instance(path).identity)
            yield
        finally:
            if change != "missing":
                path.rename(alternate)
            original.rename(path)

    context = multiprocessing.get_context("spawn")
    start = context.Process.start

    def start_while_changed(process):
        # Process.start returns before the supervisor's receiver starts or the
        # copy parent polls. The small error reply fits in an empty pipe.
        with changed_source():
            start(process)
            process.join(20)
            assert process.exitcode == (73 if change == "replacement_exit" else 0)

    with monkeypatch.context() as fault:
        if route == "probe" and change in ("cancel", "timeout"):
            popen = database.subprocess.Popen

            def completed_child(*args, **kwargs):
                with changed_source():
                    child = popen(*args, **kwargs)
                    assert child.wait(timeout=20) == 1
                    return child

            fault.setattr(database.subprocess, "Popen", completed_child)
            elapsed = iter((0.0, 21.0))
            fault.setattr(database, "perf_counter", lambda: next(elapsed))
            check = partial(
                database_access_error, str(path), timeout=20, expected_database_identity=selected.identity,
                cancelled_callback=lambda: change == "cancel" and bool(observations),
            )
            if change == "cancel":
                with pytest.raises(InterruptedError, match="cancelled"):
                    check()
            else:
                assert "Timed out" in check()
        elif route == "probe":
            run = database.subprocess.run

            def probe(*args, **kwargs):
                with changed_source():
                    result = run(*args, **kwargs)
                    if change == "run_timeout":
                        # TimeoutExpired can carry bytes even with text=True.
                        raise database.subprocess.TimeoutExpired(
                            args[0], kwargs["timeout"], stderr=result.stderr.encode(),
                        )
                    return result

            fault.setattr(database.subprocess, "run", probe)
            failure = database_access_error(str(path), timeout=20, expected_database_identity=selected.identity)
            if change == "run_timeout":
                assert "Timed out" in failure
            else:
                assert failure.error_type == ("FileNotFoundError" if change == "missing"
                                              else "DatabaseInstanceChangedError")
        else:
            fault.setattr(context.Process, "start", start_while_changed)
            if change == "replacement_exit":
                process_type = context.Process

                def interrupt(**options):
                    reply = (1, "send_bytes") if route == "reader" else (0, "send")
                    options["target"] = partial(_exit_before_reply, options["target"], *reply)
                    return process_type(**options)

                fault.setattr(context, "Process", interrupt)
            if route == "reader":
                failure_type = {
                    "replacement": TrustedLiveSourceChangedError,
                    "replacement_exit": TrustedLiveHelperExitedError,
                    "missing": TrustedLiveUnsupportedSourceError,
                }[change]
                with pytest.raises(failure_type), TrustedLiveReaderSupervisor.open(path):
                    pytest.fail("The helper admitted a changed or missing source")
            else:
                message = "stopped unexpectedly" if change == "replacement_exit" else "replaced"
                with pytest.raises(RuntimeError, match=message):
                    export_database_copy(
                        stage, instance=selected, live=route == "copy",
                        cancelled=lambda: False, progress=lambda *_: None,
                    )
    assert len(observations) == 1 and observations[0] != selected.identity
    assert database_instance(path) == selected
    assert _state(path, alternate) == protected
    assert not stage.read_bytes()
    if change == "missing":
        with TrustedLiveReader.open(path) as reader:
            assert reader.query(READ).rows == (("A", 13),)
        assert require_source(selected) == selected
        return

    # A returns before the parent learns of the failure. B's WAL is retained
    # or arrives only afterwards. A fresh stat cannot prove what the child saw.
    if change != "replacement":
        _new_file(wal, other_frames)
    assert wal.read_bytes() == other_frames
    before = _state(path, wal)
    with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), TrustedLiveReader.open(path) as reader:
        pytest.fail(f"The restored file acquired foreign measurements: {reader.query(READ).rows}")
    with closing(sqlite_read_only_connection(path)) as snapshot:
        assert snapshot.execute(READ).fetchall() == [("A", 13)]
    for live in (False, True):
        with pytest.raises(UnverifiableDatabaseWalError, match="WAL"):
            export_database_copy(stage, instance=selected, live=live,
                                 cancelled=lambda: False, progress=lambda *_: None)
        assert not stage.read_bytes()
    with closing(TrustedLiveReadService(path)) as service:
        csv = tmp_path / "readings.csv"
        with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"):
            export_raw_csv(csv, database_path=path, guid="A", service=service)
        assert not csv.exists()
    assert _state(path, wal) == before
    assert not Path(f"{path}-shm").exists()


def test_snapshot_disappearance_during_private_open_preserves_the_approval(tmp_path):
    path, away = tmp_path / "source.db", tmp_path / "away.db"
    _writer_image(path, "A", 17)
    selected = require_source(database_instance(path))
    before = _state(path)

    def private_open(*args, **kwargs):
        connection = sqlite3.Connection(*args, **kwargs)
        path.rename(away)
        return connection

    with (pytest.raises(DatabaseInstanceChangedError),
          closing(sqlite_read_only_connection(path, factory=private_open))):
        pytest.fail("A snapshot lost its source during open")
    away.rename(path)
    assert require_source(database_instance(path)) == selected
    assert before == _state(path)


def test_run_refresh_binds_accepted_sidecars_inside_metadata_snapshot(tmp_path, monkeypatch):
    from qplot.datahandling import readSQL
    from tests.support.datahandling.trusted_plot import make_run

    path = tmp_path / "scan.db"
    run_id, guid, _ = make_run(path)
    journal = Path(f"{path}-journal")
    journal.touch(exist_ok=False)
    approved = database_instance(path)
    original = readSQL.qcodes_read_only_connection

    def open_during_turnover(*args, **kwargs):
        saved = tmp_path / "saved"
        journal.rename(saved)
        try:
            return original(*args, **kwargs)
        finally:
            saved.rename(journal)

    def refresh():
        worker = database.DatabaseRefreshWorker(1, path, 0, (), expected_database_instance=approved)
        received = []
        worker.signals.finished.connect(lambda *args: received.append(args))
        worker.run()
        (outcome,) = received
        return outcome[2], outcome[-1]

    with monkeypatch.context() as fault:
        fault.setattr(readSQL, "qcodes_read_only_connection", open_during_turnover)
        rows, error = refresh()
    assert isinstance(error, DatabaseInstanceChangedError)
    assert not rows and not replacement_wal_is_quarantined(path)
    rows, error = refresh()
    assert error is None and rows[run_id]["guid"] == guid


def _exercise_retained_plot(path, previous):
    from qplot.tools.worker import loader

    class Dataset:
        path_to_db = str(path)
        table_name = "samples"

    class Cache:
        _dataset = Dataset()

    class Parameter:
        name = "s"

    worker = loader(Cache(), Parameter(), {}, {}, database_identity=previous.identity)
    worker.expected_sidecar_identities = previous.sidecar_identities
    worker.expected_resolved_database_path = previous.resolved_path
    worker.run()
    assert worker.database_replaced


@pytest.mark.parametrize("other", [False, True], ids=["returns", "replaced"])
@pytest.mark.parametrize("route", ["probe", "reader", "copy", "raw_csv", "plot"])
def test_gap_in_main_identity_retains_the_last_observation(tmp_path, route, other, monkeypatch):
    path = tmp_path / "selected.db"
    original = tmp_path / "original.db"
    _writer_image(path, "A", 13)
    with TrustedLiveReader.open(path) as reader:
        assert reader.query(READ).rows == (("A", 13),)
    accepted = database_instance(path)
    before = _state(path)
    path.rename(original)
    if route == "plot":
        from qplot.tools import worker as worker_module

        # A lost link may resolve to the selected spelling while its target
        # is unavailable. Use a public path resolver to model this on Windows.
        with monkeypatch.context() as fault:
            fault.setattr(worker_module, "canonical_database_path", lambda _: str(original))
            _exercise_retained_plot(path, accepted)
    elif route == "probe":
        assert database_access_error(str(path))
    elif route == "reader":
        with (pytest.raises((TrustedLiveSourceIOError, TrustedLiveUnsupportedSourceError)),
              TrustedLiveReaderSupervisor.open(path)):
            pytest.fail("A missing main file cannot back a helper")
    elif route == "copy":
        with pytest.raises(RuntimeError, match="no longer available"):
            require_source(accepted)
    else:
        with pytest.raises(DatabaseInstanceChangedError):
            export_raw_csv(tmp_path / "stage.csv", database_path=path, guid="A",
                           expected_database_identity=accepted.identity)
    assert not path.exists()
    assert _state(original) == before
    if other:
        _writer_image(path, "B", 44)
        assert database_instance(path).identity != accepted.identity
        old_frames = _writer_image(tmp_path / "unrelated.db", "C", -27)
        wal = Path(f"{path}-wal")
        _new_file(wal, old_frames)
        protected = _state(path, wal)
        with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), TrustedLiveReader.open(path):
            pytest.fail("The new file must not take on unrelated measurements")
        with pytest.raises(UnverifiableDatabaseWalError, match="WAL"):
            require_source(database_instance(path))
        assert _state(path, wal) == protected
    else:
        original.rename(path)
        assert database_instance(path).identity == accepted.identity
        with TrustedLiveReader.open(path) as reader:
            assert reader.query(READ).rows == (("A", 13),)
        assert require_source(database_instance(path)).identity == accepted.identity
        assert _state(path) == before


def test_unknown_identity_cannot_authorise_a_reader_or_poison_a_later_retry(tmp_path):
    path = tmp_path / "selected.db"
    _writer_image(path, "A", 13)
    selected = require_source(database_instance(path))
    with pytest.raises(TrustedLiveSourceIOError):
        trusted_live.require_trusted_source(replace(selected, identity=None))
    assert require_source(database_instance(path)) == selected


@pytest.mark.parametrize("retained", [True, False], ids=["retained", "late"])
def test_known_replacement_excludes_unrelated_results_from_readers_and_copies(tmp_path, retained):
    first, second, path = (tmp_path / name for name in ("first.db", "second.db", "new.db"))
    old_frames = _writer_image(first, "A", -37)
    _writer_image(second, "B", 93)
    _new_file(path, second.read_bytes())
    wal = Path(f"{path}-wal")
    if retained:
        _new_file(wal, old_frames)
    selected = database_instance(path)
    previous = replace(selected, identity=database_instance(first).identity)
    assert quarantine_wal_for_replaced_database(path, previous=previous)
    if not retained:
        # Permission must not outlive the check that there is no sidecar.
        with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), TrustedLiveReader.open(path):
            pytest.fail("A late WAL could be opened through this reader.")
        with pytest.raises(UnverifiableDatabaseWalError, match="WAL"):
            require_source(selected)
        _new_file(wal, old_frames)

    before = _state(path, wal)
    with closing(sqlite_read_only_connection(path)) as snapshot:
        assert snapshot.execute(READ).fetchall() == [("B", 93)]
    for reader in (TrustedLiveReader, TrustedLiveReaderSupervisor):
        with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), reader.open(path) as opened:
            pytest.fail(f"Trusted reader accepted an unpaired family: {opened.query(READ).rows}")
    for live in (False, True):
        stage = tmp_path / f"stage-{live}.db"
        stage.touch(exist_ok=False)
        with pytest.raises(UnverifiableDatabaseWalError, match="WAL"):
            export_database_copy(
                stage, instance=selected, live=live,
                cancelled=lambda: False, progress=lambda *_: None,
            )
        assert not stage.read_bytes()
    assert replacement_wal_is_quarantined(path)
    assert _state(path, wal) == before
    assert not Path(f"{path}-shm").exists()


@pytest.mark.parametrize("boundary", ["approved", "preflight", "raw_csv", "snapshot", "probe", "plot"])
def test_early_source_rejection_survives_retry_at_the_current_identity(
    tmp_path, monkeypatch, boundary,
):
    first, second, path = (tmp_path / name for name in ("first.db", "second.db", "view.db"))
    old_frames = _writer_image(first, "A", -37)
    _writer_image(second, "B", 93)
    _new_file(path, second.read_bytes())
    wal = Path(f"{path}-wal")
    _new_file(wal, old_frames)
    selected = database_instance(path)
    previous = replace(selected, identity=database_instance(first).identity)
    before = _state(path, wal)
    if boundary == "approved":
        with (pytest.raises(TrustedLiveSourceChangedError),
              TrustedLiveReader.open(path, expected_database_instance=previous)):
            pytest.fail("Stale approval admitted")
    elif boundary == "preflight":
        # Let the two checked main-handle proofs see different files. The
        # ordinary stat observation alone would miss this change.
        observe = trusted_live.checked_path_bound_file_identity
        mains = []

        def switched(candidate):
            if Path(candidate) == path:
                mains.append(candidate)
                if len(mains) == 2:
                    return observe(first)
            return observe(candidate)

        with monkeypatch.context() as patch:
            patch.setattr(trusted_live, "checked_path_bound_file_identity", switched)
            with pytest.raises(TrustedLiveSourceChangedError), TrustedLiveReader.open(path):
                pytest.fail("A changed preflight identity was accepted")
    elif boundary == "raw_csv":
        with pytest.raises(DatabaseInstanceChangedError):
            export_raw_csv(tmp_path / "raw.csv", database_path=path, guid="A",
                           expected_database_identity=previous.identity)
    elif boundary == "probe":
        failure = database_access_error(str(path), expected_database_identity=previous.identity)
        assert failure.error_type == DatabaseInstanceChangedError.__name__
    elif boundary == "snapshot":
        with (pytest.raises(DatabaseInstanceChangedError),
              closing(sqlite_read_only_connection(path, expected_database_identity=previous.identity))):
            pytest.fail("A stale snapshot was accepted")
    else:
        _exercise_retained_plot(path, previous)
    with (pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"),
          TrustedLiveReader.open(path, expected_database_instance=selected) as reader):
        pytest.fail(f"A retry mixed the run and samples: {reader.query(READ).rows}")
    with closing(sqlite_read_only_connection(path)) as snapshot:
        assert snapshot.execute(READ).fetchall() == [("B", 93)]
    with pytest.raises(UnverifiableDatabaseWalError, match="WAL"):
        require_source(selected)
    assert _state(path, wal) == before


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("phase", ["Preparing database copy", "Preparing exported file"])
def test_new_quarantine_blocks_copy_during_callbacks(tmp_path, live, phase):
    path, stage = tmp_path / "writer.db", tmp_path / "stage.db"
    _writer_image(path, "C", 103)
    before = _state(path)
    stage.touch(exist_ok=False)
    phases = []

    def learn_of_replacement(label, *_):
        phases.append(label)
        if label == phase:
            quarantine_wal_for_replaced_database(path)

    with pytest.raises(UnverifiableDatabaseWalError, match="WAL"):
        export_database_copy(
            stage, instance=database_instance(path), live=live, cancelled=lambda: False,
            progress=learn_of_replacement,
        )
    assert phase in phases
    if phase == "Preparing database copy":
        assert not stage.read_bytes()
        assert phases == [phase]
    assert _state(path) == before


@pytest.mark.timing
def test_restarting_helper_does_not_forget_quarantine(tmp_path):
    path = tmp_path / "writer.db"
    _writer_image(path, "D", 70)
    with TrustedLiveReaderSupervisor.open(path) as supervisor:
        assert supervisor.query(READ).rows == (("D", 70),)
        job = supervisor.submit_query(
            "WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq "
            "WHERE n < 100000000) SELECT SUM(n) FROM seq", timeout=0.01,
        )
        with pytest.raises(TrustedLiveDeadlineExceededError):
            supervisor.wait(job)
        assert supervisor.helper_pid is None
        previous_incarnation = supervisor.incarnation
        quarantine_wal_for_replaced_database(path)
        with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"):
            supervisor.query(READ)
        assert supervisor.incarnation == previous_incarnation
        assert supervisor.helper_pid is None


def test_inflight_reply_observes_late_quarantine(tmp_path):
    path = tmp_path / "writer.db"
    _writer_image(path, "E", 71)
    with TrustedLiveReaderSupervisor.open(path) as supervisor:
        job = supervisor.submit_query(READ)
        quarantine_wal_for_replaced_database(path)
        with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"):
            supervisor.wait(job)


def test_hard_link_cannot_hide_a_wal_from_either_reader(tmp_path):
    seed, original, alias = (tmp_path / name for name in ("seed.db", "original.db", "alias.db"))
    frames = _writer_image(seed, "H", 88)
    # Build another compatible, complete database. The WAL changes the result only.
    _writer_image(original, "H", 12)
    wal = Path(f"{original}-wal")
    _new_file(wal, frames)
    with TrustedLiveReader.open(original) as reader:
        assert reader.query(READ).rows == (("H", 88),)
    try:
        alias.hardlink_to(original)
    except OSError as error:
        pytest.skip(f"Hard links unavailable: {error}")
    before = _state(original, wal)
    with pytest.raises(TrustedLiveUnsupportedSourceError, match="hard link"), TrustedLiveReader.open(alias):
        pytest.fail("A hard link can hide committed WAL results.")
    with pytest.raises(UnverifiableDatabaseWalError, match="hard link"):
        with closing(sqlite_read_only_connection(alias)) as snapshot:
            pytest.fail(f"Accepted an incomplete view: {snapshot.execute(READ).fetchall()}")
    with pytest.raises(UnverifiableDatabaseWalError, match="hard link"):
        require_source(database_instance(alias))
    assert _state(original, wal) == before
