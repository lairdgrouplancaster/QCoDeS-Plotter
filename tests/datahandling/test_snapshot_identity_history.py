"""Main identity and WAL admission when a source changes during capture."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from qplot.datahandling import readonly
from qplot.datahandling.file_identity import database_instance, path_bound_file_identity
from qplot.datahandling.trusted_live import (
    TrustedLiveReader,
    TrustedLiveUnsupportedSourceError,
)

_READ = "SELECT guid, n FROM runs, points"


def _synthetic_measurement(path, guid, value):
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE runs (guid TEXT)")
        writer.execute("CREATE TABLE points (n INTEGER)")
        writer.execute("INSERT INTO runs VALUES (?)", (guid,))
        writer.execute("INSERT INTO points VALUES (-1)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("UPDATE points SET n=?", (value,))
        writer.commit()
        return Path(f"{path}-wal").read_bytes()


def _capture(path, method, identity, cancelled=None):
    if method == "probe":
        readonly.probe_read_only_database(
            path, expected_database_identity=identity, cancelled_callback=cancelled,
        )
    else:
        with closing(readonly.sqlite_read_only_connection(
            path, expected_database_identity=identity, cancelled_callback=cancelled,
        )) as reader:
            assert reader.execute(_READ).fetchall() == [("A", 11)]


@pytest.mark.parametrize("method", ["probe", "snapshot"])
@pytest.mark.parametrize("stage", ["recheck", "validation", "prefix", "cancel"])
def test_main_observation_survives_a_return_before_retry(tmp_path, monkeypatch, method, stage):
    path, original, other = (tmp_path / name for name in ("source.db", "saved.db", "other.db"))
    _synthetic_measurement(path, "A", 11)
    foreign = _synthetic_measurement(other, "B", 22)
    protected = {file: file.read_bytes() for file in (path, other)}
    approved = database_instance(path)
    a, b = path_bound_file_identity(path), path_bound_file_identity(other)
    assert a and b and a != b

    # Each inspection brackets its descriptor with two observations. Recheck
    # is the bounded touch or the post-copy inspection. Validation is later.
    start = 4 if stage == "validation" else 2
    seen = []

    def observe(file):
        if file != path:
            return path_bound_file_identity(file)
        if len(seen) == start:
            path.rename(original)
            other.rename(path)
        identity = path_bound_file_identity(file)
        seen.append(identity)
        if len(seen) == start + (1 if stage in ("prefix", "cancel") else 2):
            path.rename(other)
            original.rename(path)
        return identity

    failure = None
    with monkeypatch.context() as fault:
        fault.setattr(readonly, "path_bound_file_identity", observe)
        try:
            cancelled = (lambda: b in seen) if stage == "cancel" else None
            _capture(path, method, approved.identity, cancelled)
        except (readonly.DatabaseInstanceChangedError, readonly.ReadOnlyDatabaseCancelledError) as error:
            failure = error
        finally:
            if original.exists():
                path.rename(other)
                original.rename(path)
    assert seen[:start + 1] == [a] * start + [b]
    assert database_instance(path) == approved

    wal = Path(f"{path}-wal")
    with wal.open("xb") as output:
        output.write(foreign)
    with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), TrustedLiveReader.open(path) as reader:
        pytest.fail(f"Attached a foreign measurement to A: {reader.query(_READ).rows}")
    assert wal.read_bytes() == foreign
    assert all(file.read_bytes() == content for file, content in protected.items())
    if stage == "cancel":
        assert isinstance(failure, readonly.ReadOnlyDatabaseCancelledError)
    else:
        assert isinstance(failure, readonly.DatabaseInstanceChangedError)
        assert failure.main_replaced


@pytest.mark.parametrize("method", ["probe", "snapshot"])
@pytest.mark.parametrize("gap", ["unavailable", "fallback"])
def test_unavailable_or_incomparable_native_identity_is_not_replacement(tmp_path, monkeypatch, method, gap):
    path = tmp_path / "source.db"
    _synthetic_measurement(path, "A", 11)
    approved = database_instance(path)
    seen = []

    def observe(file):
        identity = path_bound_file_identity(file)
        if file == path:
            seen.append(identity)
            if len(seen) == 3:
                return None if gap == "unavailable" else ("birthtime", str(path), 1)
        return identity

    with monkeypatch.context() as fault:
        fault.setattr(readonly, "path_bound_file_identity", observe)
        try:
            _capture(path, method, approved.identity)
        except readonly.DatabaseInstanceChangedError as error:
            assert not error.main_replaced
    assert len(seen) >= 3
    with TrustedLiveReader.open(path) as reader:
        assert reader.query(_READ).rows == (("A", 11),)


def test_private_copy_rejects_a_different_open_main_while_the_path_is_unchanged(tmp_path, monkeypatch):
    import builtins

    path, other = tmp_path / "source.db", tmp_path / "other.db"
    _synthetic_measurement(path, "A", 11)
    foreign = _synthetic_measurement(other, "B", 22)
    approved = database_instance(path)
    protected = {file: file.read_bytes() for file in (path, other)}
    original_open = builtins.open
    supplied = []

    def substituted(file, mode="r", *args, **kwargs):
        # A rename can give a copier an open B descriptor while both
        # bracketing path checks still observe A. Supply the real B file.
        if file == path and mode == "rb":
            supplied.append(other)
            return original_open(other, mode, *args, **kwargs)
        return original_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(builtins, "open", substituted)
        with pytest.raises(readonly.DatabaseInstanceChangedError) as error:
            with closing(readonly.sqlite_read_only_connection(
                path, expected_database_identity=approved.identity,
            )) as reader:
                pytest.fail(f"Returned the wrong file's private copy: {reader.execute(_READ).fetchall()}")
    assert supplied and error.value.main_replaced
    with Path(f"{path}-wal").open("xb") as output:
        output.write(foreign)
    with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), TrustedLiveReader.open(path):
        pytest.fail("A foreign main descriptor must keep its WAL out of a subsequent live read")
    assert all(file.read_bytes() == content for file, content in protected.items())


@pytest.mark.parametrize("method", ["probe", "snapshot"])
@pytest.mark.parametrize("changed", [True, False])
def test_marker_observation_precedes_cancellation(tmp_path, monkeypatch, method, changed):
    from qplot.datahandling.file_identity import database_file_identity

    path, original, other = (tmp_path / name for name in ("source.db", "saved.db", "other.db"))
    _synthetic_measurement(path, "A", 11)
    foreign = _synthetic_measurement(other, "B", 22)
    approved = database_instance(path)
    seen = []

    def observe(file):
        if file != path:
            return database_file_identity(file)
        if len(seen) == 1:
            path.rename(original)
            if changed:
                other.rename(path)
        identity = database_file_identity(file)
        seen.append(identity)
        if original.exists():
            if changed:
                path.rename(other)
            original.rename(path)
        return identity

    with monkeypatch.context() as fault:
        fault.setattr(readonly, "database_file_identity", observe)
        with pytest.raises((readonly.ReadOnlyDatabaseCancelledError, readonly.DatabaseInstanceChangedError,
                            FileNotFoundError)):
            _capture(path, method, approved.identity, lambda: len(seen) >= 2)
    assert seen == [approved.identity, database_file_identity(other) if changed else None]
    assert database_instance(path) == approved
    if not changed:
        with TrustedLiveReader.open(path) as reader:
            assert reader.query(_READ).rows == (("A", 11),)
        return

    with Path(f"{path}-wal").open("xb") as output:
        output.write(foreign)
    with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), TrustedLiveReader.open(path) as reader:
        pytest.fail(f"Attached a foreign measurement to A: {reader.query(_READ).rows}")


def _detached_pair(tmp_path, name):
    from qplot.testdata import (
        AxisSpecification,
        MeasurementSpecification,
        RunSpecification,
        generate_database,
    )

    source = tmp_path / f"writer-{name}.db"
    axis = AxisSpecification("gate", "Gate", "V", -1.0, 1.0, 2)
    measurement = MeasurementSpecification("current", "Current", "A", (axis,))
    generate_database([RunSpecification((measurement,))], source)
    with closing(sqlite3.connect(source)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("UPDATE runs SET name=?", (name,))
        writer.commit()
        target = tmp_path / f"{name}.db"
        target.write_bytes(source.read_bytes())
        return target, Path(f"{source}-wal").read_bytes()


def test_wal_proof_binds_the_open_descriptor_before_live_admission(tmp_path, monkeypatch):
    import builtins

    path, own = _detached_pair(tmp_path, "selected")
    _, foreign = _detached_pair(tmp_path, "foreign")
    wal, good = Path(f"{path}-wal"), tmp_path / "own.wal"
    wal.write_bytes(foreign)
    good.write_bytes(own)
    protected = {file: file.read_bytes() for file in (path, wal, good)}
    readonly.quarantine_wal_for_replaced_database(path)
    assert readonly.replacement_wal_is_quarantined(path)
    original = builtins.open
    inputs = []

    def substitute(file, mode="r", *args, **kwargs):
        if file == wal and mode == "rb":
            inputs.append(good)
            file = good
        return original(file, mode, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(builtins, "open", substitute)
        with pytest.raises(readonly.ReadOnlyDatabaseAccessError, match="changed continuously"), closing(
            readonly.sqlite_read_only_connection(path),
        ):
            pytest.fail("Cleared a foreign WAL using the selected writer's descriptor")
    assert len(inputs) == readonly.WAL_SNAPSHOT_ATTEMPTS
    assert readonly.replacement_wal_is_quarantined(path)
    with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), TrustedLiveReader.open(path):
        pytest.fail("A foreign WAL became available to the live reader")
    assert all(file.read_bytes() == content for file, content in protected.items())

    wal.rename(tmp_path / "foreign.wal")
    good.rename(wal)
    with closing(readonly.sqlite_read_only_connection(path)) as view:
        selected = view.execute("SELECT guid, name FROM runs").fetchone()
        assert selected[1] == "selected"
    assert not readonly.replacement_wal_is_quarantined(path)
    with TrustedLiveReader.open(path) as reader:
        assert reader.query("SELECT guid, name FROM runs").rows == (selected,)
    assert path.read_bytes() == protected[path] and wal.read_bytes() == own


def test_changed_main_at_generated_wal_release_blocks_later_foreign_reads(tmp_path, monkeypatch):
    from qplot.datahandling.file_identity import database_file_identity

    path, own = _detached_pair(tmp_path, "selected")
    other, foreign = _detached_pair(tmp_path, "foreign")
    wal = Path(f"{path}-wal")
    wal.write_bytes(own)
    seen = []

    def observe(file):
        if file != path:
            return database_file_identity(file)
        # Initial approval, policy, post-copy approval, then final release.
        value = database_file_identity(other if len(seen) == 3 else file)
        seen.append(value)
        return value

    with monkeypatch.context() as fault:
        fault.setattr(readonly, "database_file_identity", observe)
        with pytest.raises(readonly.DatabaseInstanceChangedError, match="WAL"):
            with closing(readonly.sqlite_read_only_connection(path)):
                pytest.fail("Published a stale WAL proof")
    assert seen == [database_file_identity(path)] * 3 + [database_file_identity(other)]
    assert wal.read_bytes() == own
    wal.rename(tmp_path / "original.wal")
    with wal.open("xb") as output:
        output.write(foreign)
    with pytest.raises(TrustedLiveUnsupportedSourceError, match="WAL"), TrustedLiveReader.open(path) as reader:
        pytest.fail(f"Attached a foreign run: {reader.query('SELECT name FROM runs').rows}")
