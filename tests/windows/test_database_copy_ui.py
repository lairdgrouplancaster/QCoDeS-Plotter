"""Database export menu, approval and asynchronous publication."""

import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from PyQt6 import QtGui, QtWidgets
from qcodes.dataset import (
    DataSetType,
    Measurement,
    initialise_or_create_database_at,
    load_by_id,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot.datahandling import database_export
from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.readonly import sqlite_read_only_uri
from qplot.windows import _database_export
from qplot.windows._export_paths import UnsafeExportDestinationError
from qplot.windows._export_tasks import export_task_manager
from tests.support.windows.export_tasks import export_window as export_window
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)


def prepare(window, tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE runs(run_id INTEGER PRIMARY KEY, result_table_name TEXT)")
        connection.execute("CREATE TABLE results_197(value REAL)")
        connection.execute("INSERT INTO runs VALUES (197, 'results_197')")
    window._loaded_database_instance = database_instance(source)
    window.fileTextbox.setText(str(source))
    window.RunList.addRuns({197: {"guid": "export-run"}})
    window.sync_database_actions()
    target = tmp_path / "copy.db"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    return source, target


def test_menu_exports_standalone_database(export_window, tmp_path, monkeypatch):
    window, errors = export_window
    source, target = prepare(window, tmp_path, monkeypatch)
    before = source.read_bytes()
    action = window.findChild(QtGui.QAction, "exportDatabaseCopyAction")
    assert action.text().replace("&", "") == "Save a copy of the database…"
    assert action.isEnabled()
    action.trigger()
    manager = window._export_task_manager
    wait_for(lambda: not manager.tasks)
    assert manager.history[-1].error is None
    assert not errors
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT run_id FROM runs").fetchall() == [(197,)]
    assert source.read_bytes() == before
    assert not list(tmp_path.glob(".copy.db.*"))
    assert manager.dialog.windowTitle() == "Exports"


@pytest.mark.parametrize("existing", ["database", "wal", "shm", "journal"])
def test_reject_existing_database_or_sidecars(export_window, tmp_path, monkeypatch, existing):
    window, errors = export_window
    source, target = prepare(window, tmp_path, monkeypatch)
    path = target if existing == "database" else Path(str(target) + "-" + existing)
    content = source.read_bytes() if existing == "database" else b"existing sidecar"
    path.write_bytes(content)
    prompts = []
    monkeypatch.setattr(_database_export, "confirm_action", lambda *args, **kwargs: prompts.append(kwargs) or False)
    _database_export.export_database(window)
    assert not errors and prompts == [{"affirmative": "Choose another name…"}]
    assert path.read_bytes() == content
    assert not getattr(window, "_export_task_manager", None)


def test_occupied_copy_destination_can_be_corrected(export_window, tmp_path, monkeypatch):
    window, errors = export_window
    _, target = prepare(window, tmp_path, monkeypatch)
    target.write_bytes(b"existing file")
    retry_target = tmp_path / "another-copy.db"
    choices = iter((target, retry_target))
    suggestions = []

    def choose(_owner, _title, suggested, *_args, **_kwargs):
        suggestions.append(suggested)
        return str(next(choices)), ""

    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", choose)
    monkeypatch.setattr(_database_export, "confirm_action", lambda *a, **kw: True)
    _database_export.export_database(window)
    wait_for(lambda: not window._export_task_manager.tasks)
    assert suggestions[1] == str(target)
    assert target.read_bytes() == b"existing file"
    assert retry_target.read_bytes().startswith(b"SQLite format 3")
    assert not errors


def test_switch_database_before_publication_cancels(export_window, tmp_path, monkeypatch):
    window, errors = export_window
    _, target = prepare(window, tmp_path, monkeypatch)
    # Hold the queued writer while the GUI selection changes.
    import threading
    started, release = threading.Event(), threading.Event()

    def write(filename, **_kwargs):
        started.set()
        assert release.wait(5)
        Path(filename).write_bytes(b"private completed copy")
        return _kwargs["instance"]

    monkeypatch.setattr(_database_export, "export_database_copy", write)
    _database_export.export_database(window)
    task = window._export_task_manager.history[-1]
    try:
        wait_for(started.is_set)
        window._database_loader.invalidate(cancel=False)
        release.set()
        wait_for(lambda: task.done)
        assert task.cancelled
        assert not target.exists()
        assert not list(tmp_path.glob(".copy.db.*"))
        assert not errors
    finally:
        release.set()
        wait_for(lambda: task.done)


def test_selected_database_action_captures_only_run_selection(copy_request, monkeypatch):
    window, target, _ = copy_request
    window.RunList.item_for_run_id(1).setSelected(True)
    guid, = window.RunList.table_selection().selected
    captured = []

    def choose(*args, **kwargs):
        window.RunList.clearSelection()
        return str(target), ""

    def write(filename, **kwargs):
        captured.append(kwargs["selected_runs"])
        Path(filename).write_bytes(b"test copy")
        return kwargs["instance"]

    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", choose)
    monkeypatch.setattr(_database_export, "export_database_copy", write)
    action = window.findChild(QtGui.QAction, "exportSelectedRunsDatabaseAction")
    assert action.isEnabled()
    action.trigger()
    wait_for(lambda: not export_task_manager(window).tasks)
    assert captured == [((1, guid),)]
    assert target.exists()


def test_selected_database_empty_selection_does_not_export(export_window, monkeypatch):
    window, _ = export_window
    window.RunList.clearSelection()
    monkeypatch.setattr(_database_export, "start_export_task", lambda *a, **k: pytest.fail("Unexpected export"))
    _database_export.export_database(window, selected=True)


@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
@pytest.mark.parametrize("reuse", [False, True], ids=["append", "reuse"])
def test_selected_copy_binds_the_run_before_the_save_dialogue(
    export_window, tmp_path, monkeypatch, mode, reuse,
):
    import qcodes

    window, errors = export_window
    source, target = tmp_path / "source.db", tmp_path / "copy.db"
    initialise_or_create_database_at(str(source), journal_mode=mode)

    def record(sample, value):
        experiment = load_or_create_experiment("selection", sample_name=sample, conn=writer)
        measurement = Measurement(exp=experiment, name=sample)
        measurement.register_custom_parameter("field")
        measurement.register_custom_parameter("flux", setpoints=("field",))
        with measurement.run(write_in_background=False) as saver:
            saver.add_result(("field", 0), ("flux", value))
        return saver.dataset.run_id, saver.dataset.guid

    with closing(connect(str(source))) as writer:
        record("baseline", 0)
        with monkeypatch.context() as backend:
            if reuse:
                # QCoDeS can remove a split dataset and reuse its tail number.
                config = qcodes.config.dataset
                if "sqlite_per_dataset_db" not in config.get("raw_data_backend_config", {}):
                    pytest.skip("QCoDeS does not support split datasets.")
                backend.setitem(config, "raw_data_backend", "sqlite_per_dataset_db")
                backend.setitem(config.raw_data_backend_config.sqlite_per_dataset_db,
                                "raw_data_path", str(tmp_path / "raw"))
            run_id, guid = record("temporary", 11)
        assert window.load_file(str(source))
        wait_for(lambda: window.exportDatabaseAction.isEnabled() and window.RunList.topLevelItemCount() == 2)
        window.monitor.stop()
        window.RunList.clearSelection()
        window.RunList.item_for_run_id(run_id).setSelected(True)
        assert window.RunList.table_selection().selected == (guid,)
        approved = database_instance(source)
        before = []

        def choose(*args, **kwargs):
            if reuse:
                from qcodes.dataset import cleanup_datasets

                cleanup_datasets(source, sample_name="temporary", dry_run=False)
            added_id, added_guid = record("added", 99)
            assert (added_id == run_id) == reuse and added_guid != guid
            assert database_instance(source) == approved
            before.append(trusted_database_artifact_state(source))
            return str(target), ""

        monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", choose)
        action = window.findChild(QtGui.QAction, "exportSelectedRunsDatabaseAction")
        assert action.isEnabled()
        action.trigger()
        task = export_task_manager(window).history[-1]
        wait_for(lambda: task.done)
        assert not errors and not task.cancelled
        assert_database_artifacts_unchanged_except_trusted_shm(source, before[0])
        assert not list(tmp_path.glob(".copy.db.*"))
        if reuse:
            assert not target.exists() and not task.stage.published
            assert "selected runs" in str(task.error)
        else:
            assert task.error is None
            with closing(sqlite3.connect(sqlite_read_only_uri(target, immutable=True), uri=True)) as copy:
                assert copy.execute("SELECT run_id, guid FROM runs").fetchall() == [(run_id, guid)]
                table, = copy.execute("SELECT result_table_name FROM runs").fetchone()
                assert copy.execute(f'SELECT flux FROM "{table}"').fetchall() == [(11,)]


def record_export_runs(source, storage):
    initialise_or_create_database_at(str(source), journal_mode="DELETE")
    guids = {}
    with closing(connect(str(source))) as writer:
        experiment = load_or_create_experiment("export", "sample", conn=writer)
        for index, kind in enumerate(storage, start=1):
            measurement = Measurement(exp=experiment, name=kind)
            measurement.register_custom_parameter("field", unit="T")
            measurement.register_custom_parameter("flux", unit="Wb", setpoints=("field",))
            dataset_class = DataSetType.DataSetInMem if kind == "netcdf-only" else DataSetType.DataSet
            with measurement.run(dataset_class=dataset_class, write_in_background=False) as saver:
                for field in (-2, 0, 5):
                    saver.add_result(("field", field), ("flux", 10 * index + field))
            dataset = saver.dataset
            assert dataset.run_id == index
            guids[index] = dataset.guid
            if kind in {"netcdf-only", "embedded-with-copy"}:
                dataset.export("netcdf", path=source.parent)
                assert Path(dataset.export_info.export_paths["nc"]).is_file()
    return guids


@pytest.fixture
def copy_request(export_window, tmp_path, monkeypatch):
    """Exercise real approval and task ownership with an inert stage."""
    window, errors = export_window
    source = tmp_path / "measurements.db"
    record_export_runs(source, ("embedded",))
    before = trusted_database_artifact_state(source)
    assert window.load_file(str(source))
    wait_for(lambda: window.exportDatabaseAction.isEnabled())
    target = tmp_path / "copy.db"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    writes = []

    def write(filename, **kwargs):
        writes.append(filename)
        Path(filename).write_bytes(b"inert copy")
        return kwargs["instance"]

    monkeypatch.setattr(_database_export, "export_database_copy", write)
    yield window, target, writes
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(source, before)
    assert not list(tmp_path.glob(".copy.db.*"))


def test_copy_retains_promoted_observation(copy_request, monkeypatch):
    window, target, writes = copy_request

    def write(path, *, instance, **kwargs):
        writes.append(path)
        Path(path).write_bytes(b"inert copy")
        return replace(instance, sidecar_identities=instance.sidecar_identities | {(2, 33)})

    monkeypatch.setattr(_database_export, "export_database_copy", write)
    manager = export_task_manager(window)
    window.exportDatabaseAction.trigger()
    task = manager.history[-1]
    wait_for(lambda: task.done)
    assert len(writes) == 1 and not target.exists()
    assert "sidecar" in str(task.error)


def test_copy_rejects_sidecar_swap_after_the_destination_dialogue(copy_request, monkeypatch):
    window, target, writes = copy_request
    sidecars = frozenset()

    def observe(path):
        return replace(database_instance(path), sidecar_identities=sidecars)

    def choose(*args, **kwargs):
        nonlocal sidecars
        sidecars = frozenset({(2, 31)})
        return str(target), ""

    def write(path, **kwargs):
        nonlocal sidecars
        writes.append(path)
        Path(path).write_bytes(b"inert copy")
        sidecars = frozenset({(2, 32)})
        return kwargs["instance"]

    monkeypatch.setattr(database_export, "database_instance", observe)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", choose)
    monkeypatch.setattr(_database_export, "export_database_copy", write)
    manager = export_task_manager(window)
    window.exportDatabaseAction.trigger()
    task = manager.history[-1]
    wait_for(lambda: task.done)
    assert len(writes) == 1
    assert not target.exists()
    assert not task.stage.published
    assert "sidecar" in str(task.error)


def failed_copy(window):
    manager = export_task_manager(window)
    window.exportDatabaseAction.trigger()
    task = manager.history[-1]
    wait_for(lambda: task.done)
    assert isinstance(task.error, UnsafeExportDestinationError)
    assert not task.cancelled and not task.stage.published
    assert task.row.text(1) == "Failed"
    assert not manager.open_file_button.isEnabled()
    return str(task.error)


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("when", ["queued", "after-source-check"])
def test_copy_rechecks_destination_before_staging_and_publication(copy_request, monkeypatch, suffix, when):
    window, target, writes = copy_request
    marker = Path(f"{target}{suffix}")
    submit = _database_export.start_export_task

    def race(owner, *, before_publish, **kwargs):
        if when == "queued":
            marker.write_bytes(b"competitor")

        def check_source():
            before_publish()
            if when == "after-source-check":
                marker.write_bytes(b"competitor")

        return submit(owner, before_publish=check_source, **kwargs)

    monkeypatch.setattr(_database_export, "start_export_task", race)
    failed_copy(window)
    assert len(writes) == (0 if when == "queued" else 1)
    assert marker.read_bytes() == b"competitor"
    if suffix:
        assert not target.exists()


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_copy_detects_competition_at_no_clobber_operation(copy_request, monkeypatch, suffix, when):
    window, target, writes = copy_request
    marker = Path(f"{target}{suffix}")
    competitor = target.with_name("incoming")
    competitor.write_bytes(b"competitor")
    primitive = "rename" if os.name == "nt" else "link"
    publish = getattr(os, primitive)

    def race(source, destination, **kwargs):
        if os.path.basename(destination) != target.name:
            return publish(source, destination, **kwargs)
        if when == "before":
            competitor.replace(marker)
        publish(source, destination, **kwargs)
        if when == "after":
            competitor.replace(marker)

    monkeypatch.setattr(f"qplot.windows._export_paths.os.{primitive}", race)
    error = failed_copy(window)
    assert len(writes) == 1
    assert marker.read_bytes() == b"competitor"
    if suffix:
        assert target.read_bytes() == b"inert copy"
    if suffix or when == "after":
        assert "Do not open" in error


@pytest.mark.parametrize(("storage", "selected", "refused_run"), [
    pytest.param(("embedded", "netcdf-only"), None, 2, id="all-includes-netcdf"),
    pytest.param(("embedded", "netcdf-only"), (1, 2), 2, id="selection-includes-netcdf"),
    pytest.param(("embedded", "netcdf-only"), (2,), 2, id="netcdf-only-selection"),
    pytest.param(("embedded", "netcdf-only"), (1,), None, id="unselected-netcdf"),
    pytest.param(("embedded-with-copy",), None, None, id="all-with-optional-copy"),
    pytest.param(("embedded-with-copy",), (1,), None, id="selected-with-optional-copy"),
])
def test_database_menu_exports_only_embedded_measurements(
    export_window, tmp_path, monkeypatch, storage, selected, refused_run,
):
    window, errors = export_window
    originals = tmp_path / "originals"
    originals.mkdir()
    source = originals / "measurements.db"
    guids = record_export_runs(source, storage)
    before = trusted_database_artifact_state(source)
    assert window.load_file(str(source))
    wait_for(lambda: not window._database_load_active and window.RunList.topLevelItemCount() == len(guids))
    action = window.exportDatabaseAction
    if selected is not None:
        window.RunList.clearSelection()
        for run_id in selected:
            window.RunList._item_for_guid(guids[run_id]).setSelected(True)
        assert set(window.RunList.selected_run_ids()) == set(selected)
        action = window.findChild(QtGui.QAction, "exportSelectedRunsDatabaseAction")

    target = tmp_path / "copy.db"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    assert action.isEnabled()
    action.trigger()
    task = window._export_task_manager.history[-1]
    wait_for(lambda: task.done)
    assert not task.cancelled
    assert_database_artifacts_unchanged_except_trusted_shm(source, before)
    assert not list(tmp_path.glob(".copy.db.*"))
    if refused_run is not None:
        assert f"Run {refused_run} stores measurement data in separate files" in str(task.error)
        assert not target.exists()
        return

    assert task.error is None and not errors
    assert not list(tmp_path.glob("copy.db-*"))
    service = window._trusted_read_service
    window.close_database()
    if service is not None:
        wait_for(lambda: service.closed)
    # Exercise the recipient's copy with both the source DB and the NetCDF paths offline.
    originals.rename(tmp_path / "offline")
    expected_ids = sorted(guids if selected is None else selected)
    with closing(connect(str(target))) as copy:
        assert copy.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall() == [
            (run_id,) for run_id in expected_ids
        ]
        for run_id in expected_ids:
            dataset = load_by_id(run_id, conn=copy)
            assert dataset.guid == guids[run_id]
            values = dataset.get_parameter_data()["flux"]
            assert values["field"].tolist() == [-2, 0, 5]
            assert values["flux"].tolist() == [10 * run_id - 2, 10 * run_id, 10 * run_id + 5]


def test_copy_keeps_runs_when_the_writer_closes_first(export_window, tmp_path, monkeypatch):
    window, errors = export_window
    source = tmp_path / "writer.db"
    target = tmp_path / "saved.db"
    plain = tmp_path / "plain.db"
    initialise_or_create_database_at(str(source), journal_mode="WAL")
    with closing(connect(str(source))) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        experiment = load_or_create_experiment("count", sample_name="synthetic", conn=writer)
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("value")
        for value in (1, 2, 3):
            with measurement.run(write_in_background=False) as saver:
                saver.add_result(("value", value))
            if value == 1:
                assert window.load_file(str(source))
                wait_for(lambda: window.exportDatabaseAction.isEnabled() and window.RunList.topLevelItemCount() == 1)
                window.monitor.stop()
    before = trusted_database_artifact_state(source)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(target), ""))
    window.exportDatabaseAction.trigger()
    task = export_task_manager(window).history[-1]
    wait_for(lambda: task.done)
    assert not errors and not task.error
    reader = window.committed_reader
    window.close_database(status=False)
    wait_for(lambda: reader.closed)
    assert_database_artifacts_unchanged_except_trusted_shm(source, before)
    plain.write_bytes(source.read_bytes())

    def runs(path):
        with closing(sqlite3.connect(sqlite_read_only_uri(path), uri=True)) as db:
            return db.execute("SELECT count(*) FROM runs").fetchone()[0]

    assert runs(plain) < 3
    assert runs(target) == 3
