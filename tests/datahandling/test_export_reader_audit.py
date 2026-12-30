"""Observe the native handles in the real spawned database-copy process."""

import multiprocessing
import os
import tempfile
import threading
from contextlib import closing, contextmanager, nullcontext
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from qplot.datahandling import database_export
from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.trusted_live import TrustedLiveReader
from tests.support.datahandling.trusted_live import (
    _assert_protected_artifacts_unchanged,
    _assert_safe_audit,
    _stable_artifact_state,
)
from tests.support.datahandling.trusted_live import live_writer as live_writer


def _audited_backup(receipt, interrupt, *args):
    """Run inside the spawned child. Keep audit traffic off the application pipe."""
    original_open = TrustedLiveReader.open
    original_backup = TrustedLiveReader.export_backup

    @contextmanager
    def audited_source(*open_args, **kwargs):
        with original_open(*open_args, **kwargs) as reader:
            yield reader
        receipt.send((os.getpid(), "closed", dict(reader.audit().counters)))

    def pause_after_step(reader, destination, *, progress):
        def notify(completed, total):
            receipt.send((os.getpid(), "copying", dict(reader.audit().counters)))
            progress(completed, total)
            # The parent must cancel and reap this process during a real copy.
            if not threading.Event().wait(15):
                raise AssertionError("Parent did not interrupt the backup")

        original_backup(reader, destination, progress=notify)

    with closing(receipt), patch.object(TrustedLiveReader, "open", audited_source):
        if interrupt:
            with patch.object(TrustedLiveReader, "export_backup", pause_after_step):
                database_export._backup_child(*args)
        else:
            database_export._backup_child(*args)


@pytest.mark.parametrize("outcome", ["success", "missing-run", "cancel"])
def test_export_child_uses_read_only_handles(live_writer, tmp_path, monkeypatch, outcome):
    path = live_writer.database_path
    live_writer.request("commit", value="before backup", payload_size=3_000_000)
    before = _stable_artifact_state(path)
    stage = tmp_path / "stage.db"
    stage.touch()
    scratch = tmp_path / "private"
    scratch.mkdir()
    monkeypatch.setattr(database_export, "tempfile", SimpleNamespace(
        TemporaryDirectory=partial(tempfile.TemporaryDirectory, dir=scratch),
    ))
    cancel = outcome == "cancel"
    expected = nullcontext()
    if cancel:
        expected = pytest.raises(InterruptedError, match="cancelled")
    elif outcome == "missing-run":
        expected = pytest.raises(RuntimeError, match="selected runs are no longer present")
    interrupted = False

    def progress(phase, copied, total):
        nonlocal interrupted
        if cancel and phase == "Copying committed data" and copied:
            assert copied < total
            interrupted = True

    receive, send = multiprocessing.get_context("spawn").Pipe(duplex=False)
    with closing(receive), closing(send):
        monkeypatch.setattr(database_export, "_backup_child", partial(_audited_backup, send, cancel))
        with expected:
            database_export.export_database_copy(
                stage, instance=database_instance(path), live=True,
                cancelled=lambda: interrupted, progress=progress, timeout=45,
                selected_runs=((999, "missing"),) if outcome == "missing-run" else None,
            )
        assert receive.poll(5), "No native audit from the backup child"
        pid, phase, counters = receive.recv()
    assert pid != os.getpid()
    assert phase == ("copying" if cancel else "closed")
    _assert_safe_audit(counters)
    if not cancel:
        assert counters["proof_active"] == 0
        assert counters["proof_open"] == counters["proof_close"]
    assert (stage.stat().st_size > 0) == (outcome == "success")
    assert not list(scratch.iterdir())
    _assert_protected_artifacts_unchanged(before, _stable_artifact_state(path))
    # Only the separate synthetic QCoDeS writer may advance its WAL.
    live_writer.request("commit", value="after backup")
    busy, frames, copied = live_writer.request("checkpoint", mode="RESTART")
    assert busy == 0 and frames == copied
