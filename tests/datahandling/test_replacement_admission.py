"""A trusted service and a copy must never discard known replacement history."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from qplot.datahandling import trusted_live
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
from qplot.datahandling.trusted_live_supervisor import TrustedLiveReaderSupervisor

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


@pytest.mark.parametrize("other", [False, True], ids=["returns", "replaced"])
@pytest.mark.parametrize("route", ["probe", "reader", "copy", "raw_csv"])
def test_gap_in_main_identity_retains_the_last_observation(tmp_path, route, other):
    path = tmp_path / "selected.db"
    original = tmp_path / "original.db"
    _writer_image(path, "A", 13)
    with TrustedLiveReader.open(path) as reader:
        assert reader.query(READ).rows == (("A", 13),)
    accepted = database_instance(path)
    before = _state(path)
    path.rename(original)
    if route == "probe":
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
        worker.run()
        assert worker.database_replaced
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
        quarantine_wal_for_replaced_database(path)
        with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"):
            supervisor.query(READ)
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
