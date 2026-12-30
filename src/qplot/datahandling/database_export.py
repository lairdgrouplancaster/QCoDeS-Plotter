"""Isolated, cancellable SQLite backups of an accepted database source."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import stat
import tempfile
import threading
import time
from contextlib import closing
from multiprocessing.connection import wait

from .file_identity import (
    DatabaseInstance,
    advance_database_observation,
    database_instance,
)
from .readonly import (
    MainReplacementSignal,
    quarantine_wal_for_replaced_database,
    require_complete_database,
    sqlite_read_only_connection,
    sqlite_read_only_uri,
)

SOURCE_PROGRESS_TIMEOUT = 60
# A late commit can legitimately require copying nearly every page again.
# Limit lost attempts independently of source silence and overall duration.
MAX_BACKUP_RESTARTS = 8


def require_source(
    instance: DatabaseInstance, *, observed: DatabaseInstance | None = None,
) -> DatabaseInstance:
    """Accept additions while retaining every main and sidecar identity already bound."""
    if observed is None:
        observed = database_instance(instance.logical_path)
    accepted = advance_database_observation(instance, observed)
    if instance.identity is None or accepted is None:
        if instance.identity is not None:
            quarantine_wal_for_replaced_database(instance.logical_path, previous=instance, observed=observed)
        raise RuntimeError(
            "The source database or a SQLite sidecar was replaced or is no longer available. "
            "Reopen the database and try again."
        )
    require_complete_database(accepted)
    return accepted


def _retain_selected_runs(output, selected_runs: tuple[tuple[int, str], ...]):
    """Filter only our private backup, retaining QCoDeS identities and provenance."""
    with closing(sqlite3.connect(output)) as target:
        with target:
            target.execute("CREATE TEMP TABLE selected_runs (run_id INTEGER PRIMARY KEY)")
            target.executemany("INSERT INTO selected_runs VALUES (?)", ((i,) for i, _guid in selected_runs))
            # A deleted tail number can be reused without changing the source
            # file identity. Check the actual backup before filtering any rows.
            copied = target.execute("SELECT run_id, guid FROM runs JOIN selected_runs USING (run_id)")
            if set(copied) != set(selected_runs):
                raise ValueError("Some selected runs are no longer present or have changed. Refresh and try again.")
            tables = target.execute(
                "SELECT result_table_name FROM runs WHERE run_id NOT IN selected_runs"
            ).fetchall()
            retained = {row[0] for row in target.execute(
                "SELECT result_table_name FROM runs WHERE run_id IN selected_runs"
            )}
            for (name,) in tables:
                if name in retained or name in {"runs", "experiments", "layouts", "dependencies"}:
                    raise ValueError("Unexpected shared result table in the database.")
                if name:
                    # Externally stored runs name a table that is absent from the catalogue.
                    target.execute('DROP TABLE IF EXISTS main."' + name.replace('"', '""') + '"')
            target.execute("DELETE FROM dependencies WHERE dependent IN "
                           "(SELECT layout_id FROM layouts WHERE run_id NOT IN selected_runs) "
                           "OR independent IN "
                           "(SELECT layout_id FROM layouts WHERE run_id NOT IN selected_runs)")
            target.execute("DELETE FROM layouts WHERE run_id NOT IN selected_runs")
            target.execute("DELETE FROM runs WHERE run_id NOT IN selected_runs")
            target.execute("DELETE FROM experiments WHERE exp_id NOT IN (SELECT exp_id FROM runs)")
        # Remove discarded measurement pages as well as reducing the file size.
        target.execute("VACUUM")
        if target.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("The selected-run database has inconsistent references.")


def _require_embedded_results(connection):
    # QCoDeS also records an export path for an optional NetCDF copy of an
    # embedded run. Check the retained runs' actual storage in this backup.
    columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
    external = "result.name IS NULL"
    if "raw_data_db_path" in columns:
        external += " OR runs.raw_data_db_path IS NOT NULL"
    run = connection.execute(
        "SELECT runs.run_id FROM runs LEFT JOIN main.sqlite_schema AS result "
        "ON result.type = 'table' AND result.name = runs.result_table_name "
        f"WHERE {external} LIMIT 1"
    ).fetchone()
    if run is not None:
        raise RuntimeError(
            f"Run {run[0]} stores measurement data in separate files "
            "and cannot be exported as a standalone database."
        )


def _backup_child(channel, instance, live, output, deadline, selected_runs, replacement: MainReplacementSignal):
    """Only this process opens SQLite; the parent owns its temporary folder."""
    # Snapshot-reader and native-VFS scratch files must also be recoverable by
    # the parent after forced child termination.
    tempfile.tempdir = os.path.dirname(output)
    stopped = threading.Event()
    operation_deadline = [time.monotonic() + SOURCE_PROGRESS_TIMEOUT]
    parent = multiprocessing.parent_process()

    def watchdog():
        # Also release native source locks if the GUI process dies or a native
        # backup step never returns. Only private output can be incomplete.
        while not stopped.is_set():
            if (time.monotonic() >= min(deadline, operation_deadline[0])
                    or (parent is not None and wait([parent.sentinel], timeout=0.1))):
                os._exit(1)
            if parent is None:
                stopped.wait(0.1)

    threading.Thread(target=watchdog, name="database-export-watchdog", daemon=True).start()
    try:
        replacement.watch_in_child(instance)
        instance = require_source(instance)

        def progress(completed, total):
            operation_deadline[0] = time.monotonic() + 10
            channel.send(("progress", completed, total))

        if live:
            import apsw

            from .trusted_live import TrustedLiveReader

            with TrustedLiveReader.open(
                instance.logical_path, expected_database_instance=instance,
            ) as source:
                # Bind the native preflight observation to the selected
                # family. The VFS independently proves SQLite's open handles.
                require_source(instance, observed=source.source_identity.database_instance)
                with closing(apsw.Connection(output)) as target:
                    progress(0, 0)
                    source.export_backup(target, progress=progress)
                    target.execute("PRAGMA journal_mode=DELETE").fetchall()
        else:
            with closing(sqlite_read_only_connection(
                instance.logical_path, expected_database_identity=instance.identity,
                deadline=time.monotonic() + SOURCE_PROGRESS_TIMEOUT,
            )) as snapshot, closing(sqlite3.connect(output)) as private_copy:
                snapshot.backup(private_copy, pages=256, progress=lambda _status, left, total:
                                progress(total - left, total))
                private_copy.execute("PRAGMA journal_mode=DELETE").fetchall()
        # Recheck the pre-open baseline. A sidecar first seen inside a
        # transient reader need not survive closure of that reader.
        instance = require_source(instance)
        # Both source handles are closed. VACUUM and quick_check on the
        # private copy can run silently for longer than a source lock may last.
        operation_deadline[0] = deadline
        if selected_runs is not None:
            channel.send(("filtering",))
            _retain_selected_runs(output, selected_runs)
        # Verify that the published file can be read alone, without sidecars.
        channel.send(("validating",))
        with closing(sqlite3.connect(
            sqlite_read_only_uri(output, immutable=True), uri=True,
        )) as check:
            _require_embedded_results(check)
            if check.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise RuntimeError("The exported database failed its integrity check.")
        channel.send(("done", instance))
    except BaseException as error:
        channel.send(("error", str(error)[:500]))
    finally:
        stopped.set()
        channel.close()


def export_database_copy(filename, *, instance, live, cancelled, progress,
                         timeout=1800, selected_runs: tuple[tuple[int, str], ...] | None = None) -> DatabaseInstance:
    """Write a private export stage, never an existing user database.

    The caller supplies an owned empty stage and publishes it atomically only
    after success. A spawned process isolates native locks from other readers.
    Its scratch database and sidecars stay in a parent-owned temporary folder.
    A selection binds each run ID to the GUID captured before approval.
    """
    def check():
        if cancelled():
            raise InterruptedError("Database export cancelled.")
        if time.monotonic() >= deadline:
            raise TimeoutError("Database export timed out. Pause acquisition and retry.")

    if selected_runs is not None:
        selected_runs = tuple(dict.fromkeys(selected_runs))
        if not selected_runs or any(
            type(i) is not int or i < 1 or not isinstance(guid, str) or not guid
            for i, guid in selected_runs
        ):
            raise ValueError("Select at least one valid run to export.")
    deadline = time.monotonic() + timeout
    check()
    instance = require_source(instance)
    context = multiprocessing.get_context("spawn")
    with tempfile.TemporaryDirectory(prefix="qplot-database-export-") as folder:
        output = os.path.join(folder, "copy.db")
        progress("Preparing database copy", 0, None)
        check()
        # Bind any additions across the callback before handing this
        # observation to the child. No unapproved source crosses spawn.
        instance = require_source(instance)
        replacement = MainReplacementSignal()
        receive, send = context.Pipe(duplex=False)
        process = context.Process(
            target=_backup_child, args=(send, instance, live, output, deadline, selected_runs, replacement),
            daemon=True, name="qplot-database-export",
        )
        started = False
        try:
            replacement.monitor(instance)
            process.start()
            started = True
            send.close()
            last_progress = time.monotonic()
            previous_pages = -1
            restarts = 0
            source_closed = False
            while True:
                check()
                try:
                    message_ready = receive.poll(0.05)
                    if not message_ready and not process.is_alive():
                        # The child may have sent its final messages after the timed poll.
                        message_ready = receive.poll(0)
                        if not message_ready:
                            check()
                            raise RuntimeError("The database export process stopped unexpectedly.")
                    if message_ready:
                        message = receive.recv()
                except (EOFError, OSError) as error:
                    # Windows can report a disconnected pipe from poll(),
                    # before recv() has an opportunity to report EOF.
                    check()
                    raise RuntimeError("The database export process stopped unexpectedly.") from error
                if message_ready:
                    if message[0] == "done":
                        break
                    if message[0] == "error":
                        raise RuntimeError(message[1])
                    if message[0] in ("filtering", "validating"):
                        source_closed = True
                        phase = ("Filtering selected runs" if message[0] == "filtering"
                                 else "Checking standalone database")
                        progress(phase, 0, None)
                    else:
                        pages = message[1]
                        now = time.monotonic()
                        if pages < previous_pages:
                            restarts += 1
                        if restarts > MAX_BACKUP_RESTARTS or now - last_progress > SOURCE_PROGRESS_TIMEOUT:
                            raise TimeoutError(
                                "Database backup stalled or restarted too often. "
                                "Pause acquisition and retry."
                            )
                        if pages > previous_pages:
                            last_progress = now
                        previous_pages = pages
                        progress("Copying committed data", message[1], message[2] or None)
                elif not source_closed and time.monotonic() - last_progress > SOURCE_PROGRESS_TIMEOUT:
                    raise TimeoutError(
                        "Database export stopped responding. Check the source drive "
                        "and pause any active acquisition before retrying."
                    )
            process.join(2)
            if process.is_alive() or process.exitcode != 0:
                raise RuntimeError("The database export process did not close cleanly.")
            instance = require_source(instance, observed=message[1])
            instance = require_source(instance)
            size = os.path.getsize(output)
            copied = 0
            with open(output, "rb") as source, open(filename, "r+b") as target:
                stage = os.fstat(target.fileno())
                if not stat.S_ISREG(stage.st_mode) or stage.st_size or stage.st_nlink != 1:
                    raise ValueError("Database export requires an empty, private staging file.")
                while chunk := source.read(1024 * 1024):
                    check()
                    target.write(chunk)
                    copied += len(chunk)
                    progress("Preparing exported file", copied, size)
            check()
            return require_source(instance)
        finally:
            try:
                send.close()
                receive.close()
                if started or process.pid is not None:
                    if process.is_alive():
                        process.terminate()
                        process.join(2)
                    if process.is_alive():
                        process.kill()
                        process.join(2)
                    if process.is_alive():
                        raise RuntimeError("Could not stop the database export process.")
                    process.close()
            finally:
                replacement.retire(instance)
