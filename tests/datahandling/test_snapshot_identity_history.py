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
