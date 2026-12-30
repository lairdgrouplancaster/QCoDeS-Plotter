"""Export responsiveness, cancellation and GUI publication with real Qt owners."""

import gc
import threading
import weakref
from pathlib import Path

import pytest
from PyQt6 import QtCore, QtGui, QtTest, QtWidgets, sip

from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.trusted_live_service import TrustedLiveReadService
from qplot.windows._dataset_handle import DatasetKey
from qplot.windows._error_dialog import ErrorDialog
from qplot.windows._export_paths import (
    UnsafeExportDestinationError,
    collect_protected_database_files,
    prepare_export_destination,
)
from tests.support.windows.export_tasks import (
    export_window as export_window,
)
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    build_line_database,
    trusted_database_artifact_state,
    wait_for,
)


def _start(window, target, writer, **kwargs):
    from qplot.windows._export_tasks import start_export_task

    destination = prepare_export_destination(
        window, str(target), replacement_confirmed=target.exists(),
    )
    return start_export_task(
        window, title="Export raw measurement CSV", destination=destination,
        writer=writer, **kwargs,
    )


def _assert_no_stage(target):
    assert not list(target.parent.glob(f".{target.name}.*"))


@pytest.mark.parametrize("failure", ["connection", "row", "closed"])
def test_failed_registration_does_not_run_on_retry(export_window, tmp_path, monkeypatch, failure):
    from qplot.windows._export_tasks import (
        ExportBatchRow,
        ExportCancelled,
        export_task_manager,
    )

    owner, _errors = export_window
    manager = export_task_manager(owner)
    batch = ExportBatchRow("Rejected batch")
    target = tmp_path / "rejected.csv"
    called = []

    class FailingSignal:
        def connect(self, callback):
            if failure == "closed":
                callback()
            else:
                raise RuntimeError("signal setup failed")

    def fail_install(*_args):
        manager.poll()
        raise RuntimeError("row setup failed")

    with monkeypatch.context() as setup:
        if failure == "row":
            setup.setattr(manager.tree, "setItemWidget", fail_install)
        else:
            setup.setattr(owner, "closed", FailingSignal(), raising=False)
        with pytest.raises((RuntimeError, ExportCancelled)):
            _start(owner, target, lambda *_: called.append(True), batch=batch)
    assert not manager.tasks and not manager.history
    assert not manager.tree.topLevelItemCount()
    assert batch.queued == 0
    manager.poll()
    for path in (tmp_path / "valid.csv", target):
        task = _start(owner, path, lambda name, *_: Path(name).write_text("ok"))
        wait_for(lambda task=task: task.done)
        assert path.read_text() == "ok"
    assert not called


def test_hidden_selection_protects_absent_sidecars_until_detached(export_window, tmp_path):
    window, _ = export_window
    source = tmp_path / "selection.data"
    window.run_selection.attach_dataset(object(), DatasetKey(str(source), "guid"))
    window.hide()
    target = str(source) + "-wal"
    with pytest.raises(UnsafeExportDestinationError, match="input database"):
        prepare_export_destination(None, target)
    window.run_selection.release_dataset()
    assert prepare_export_destination(None, target).filename == target


def test_retiring_reader_protects_source_until_reaped(export_window, tmp_path, monkeypatch):
    window, _ = export_window
    source = tmp_path / "retired.db"
    build_line_database(source, 3, journal_mode="WAL")
    before = trusted_database_artifact_state(source)
    main = database_instance(source)
    assert window.load_file(str(source))
    wait_for(lambda: window.exportDatabaseAction.isEnabled())
    with monkeypatch.context() as pending:
        pending.setattr(TrustedLiveReadService, "wait_closed", lambda *_: False)
        window.close_database()
        assert main.identity in collect_protected_database_files(None).identities
    wait_for(lambda: main.identity not in collect_protected_database_files(None).identities)
    assert_database_artifacts_unchanged_except_trusted_shm(source, before)


def test_queued_exports_keep_distinct_sources_through_cancellation(export_window, tmp_path):
    window, _ = export_window
    window.hide()
    running, release = threading.Event(), threading.Event()

    def block(path, *_args):
        running.set()
        assert release.wait(15)
        return Path(path).write_bytes(b"done")

    first = _start(window, tmp_path / "first.csv", block)
    key = DatasetKey(str(tmp_path / "queued.db"), "guid", (1, 2), sidecar_identities=frozenset({(1, 3)}))
    try:
        wait_for(running.is_set)
        task = _start(window, tmp_path / "queued.csv", lambda *_: True, source_keys=(key,))
        before = collect_protected_database_files(None)
        task.cancel()
        assert before.identities.issuperset({(1, 2), (1, 3)})
        assert (1, 3) in collect_protected_database_files(None).identities
        wait_for(lambda: task.done)
        assert (1, 3) not in collect_protected_database_files(None).identities
        assert (1, 3) in before.identities
    finally:
        release.set()
        wait_for(lambda: not first.manager.tasks)


def test_separate_single_exports_keep_access_to_history(export_window, tmp_path):
    window, _errors = export_window
    for name in ("first.csv", "second.csv"):
        task = _start(window, tmp_path / name, lambda path, *_: Path(path).write_text("data"))
        wait_for(lambda task=task: task.done)
        assert task.manager.tree.isHidden()
        assert task.manager._selected_task() is task
    task.manager.history_button.click()
    assert task.manager.tree.isVisible() and task.manager.tree.topLevelItemCount() == 2


def test_empty_progress_offers_only_close(export_window):
    from qplot.windows._export_tasks import export_task_manager

    manager = export_task_manager(export_window[0])
    manager.dialog.show()
    assert manager.summary.text() == "No exports yet."
    assert not manager.tree.isVisible()
    assert [button.text() for button in manager.dialog.findChildren(QtWidgets.QPushButton)
            if button.isVisible()] == ["Close"]


def test_completed_export_opens_exact_file_and_folder(export_window, tmp_path, monkeypatch):
    window, _errors = export_window
    target = tmp_path / "shared data, μ.csv"
    opened = []
    revealed = []
    monkeypatch.setattr(QtGui.QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    monkeypatch.setattr("qplot.windows._export_tasks.reveal_file_in_file_manager",
                        lambda name: revealed.append(Path(name)) or True)
    task = _start(window, target, lambda name, *_args: Path(name).write_text("data"))
    wait_for(lambda: task.done)
    manager = task.manager
    assert manager.open_file_button.isEnabled()
    assert manager.open_folder_button.isEnabled()
    assert manager.open_folder_button.text() == "Show in folder"
    assert not manager.details_button.isEnabled()
    manager.open_file_button.click()
    manager.open_folder_button.click()
    assert all(url.isLocalFile() for url in opened)
    assert [Path(url.toLocalFile()) for url in opened] == [target]
    assert revealed == [target]
    manager.tree.clearSelection()
    assert not manager.open_file_button.isEnabled()
    manager._open_selected_export(folder=False)
    manager._open_selected_export(folder=True)
    assert len(opened) == len(revealed) == 1


def test_failed_export_details_open_from_row_and_copy(export_window, tmp_path, monkeypatch):
    window, _errors = export_window
    target = tmp_path / "failed.csv"
    target.write_bytes(b"previous export")
    opened = []
    monkeypatch.setattr(QtGui.QDesktopServices, "openUrl", lambda url: opened.append(url) or True)

    def fail(*_args):
        raise OSError("Synthetic export failure")

    task = _start(window, target, fail)
    wait_for(lambda: task.done)
    manager = task.manager
    assert manager.details_button.isEnabled()
    assert not manager.open_file_button.isEnabled()
    assert not manager.open_folder_button.isEnabled()
    manager._open_selected_export(folder=False)
    assert not opened
    manager.details_button.click()
    details = manager.dialog.findChild(ErrorDialog)
    assert details.isVisible()
    details.findChild(QtWidgets.QPushButton, "copyErrorButton").click()
    copied = QtWidgets.QApplication.clipboard().text()
    assert str(target) in copied
    assert task.title in copied
    assert "OSError: Synthetic export failure" in copied
    details.close()
    QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    QtWidgets.QApplication.processEvents()
    QtTest.QTest.mouseClick(
        manager.tree.viewport(), QtCore.Qt.MouseButton.LeftButton,
        pos=manager.tree.visualItemRect(task.row).center(),
    )
    QtTest.QTest.mouseDClick(
        manager.tree.viewport(), QtCore.Qt.MouseButton.LeftButton,
        pos=manager.tree.visualItemRect(task.row).center(),
    )
    details = manager.dialog.findChild(ErrorDialog)
    assert details is not None and details.isVisible()
    assert target.read_bytes() == b"previous export"
    details.close()


def test_pending_cancelled_and_multiple_exports_have_no_file_actions(export_window, tmp_path):
    window, _errors = export_window
    entered, release = threading.Event(), threading.Event()

    def blocked(name, *_args):
        entered.set()
        assert release.wait(10)
        return Path(name).write_text("finished")

    first = _start(window, tmp_path / "first.csv", blocked)
    manager = first.manager
    try:
        wait_for(entered.is_set)
        assert not manager.open_file_button.isEnabled()
        assert not manager.details_button.isEnabled()
        queued = _start(window, tmp_path / "queued.csv", lambda *_args: True)
        manager.tree.setCurrentItem(queued.row)
        assert not manager.open_folder_button.isEnabled()
        queued.cancel()
        wait_for(lambda: queued.done)
        assert not manager.details_button.isEnabled()
        release.set()
        wait_for(lambda: first.done)
        first.row.setSelected(True)
        assert len(manager.tree.selectedItems()) == 2
        assert not manager.open_file_button.isEnabled()
        assert not manager.open_folder_button.isEnabled()
        assert not manager.details_button.isEnabled()
    finally:
        release.set()
        wait_for(lambda: not manager.tasks)


@pytest.mark.parametrize("problem", ["file-missing", "reveal-missing", "folder-missing", "system-refused", "reveal-refused"])
def test_export_open_failure_has_copyable_location(export_window, tmp_path, monkeypatch, problem):
    window, _errors = export_window
    folder = tmp_path / "outputs"
    folder.mkdir()
    target = folder / "export.csv"
    task = _start(window, target, lambda name, *_args: Path(name).write_text("data"))
    wait_for(lambda: task.done)
    manager = task.manager
    opened = []
    monkeypatch.setattr(QtGui.QDesktopServices, "openUrl", lambda url: opened.append(url) or False)
    monkeypatch.setattr("qplot.windows._export_tasks.reveal_file_in_file_manager",
                        lambda name: opened.append(name) or False)
    if problem.endswith("missing"):
        target.unlink()
    if problem == "folder-missing":
        folder.rmdir()
    if problem in ("reveal-missing", "folder-missing", "reveal-refused"):
        manager.open_folder_button.click()
    else:
        manager.open_file_button.click()
    assert len(opened) == (1 if problem.endswith("refused") else 0)
    details = manager.dialog.findChild(ErrorDialog)
    assert details.isVisible()
    assert str(target) in details._copy_text
    details.close()


def test_export_task_keeps_gui_responsive_and_validates_on_gui(export_window, tmp_path):
    window, errors = export_window
    gui_thread = threading.get_ident()
    started, release = threading.Event(), threading.Event()
    ticks, validation_threads = [], []
    timer = QtCore.QTimer(window)
    timer.setInterval(1)
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start()
    target = tmp_path / "responsive.csv"

    def writer(name, cancelled, progress):
        assert threading.get_ident() != gui_thread
        progress("Writing CSV", 0, 2)
        started.set()
        assert release.wait(5), "test did not release blocked writer"
        Path(name).write_text("x,y\n1,7\n2,9\n", encoding="utf-8")
        progress("Writing CSV", 2, 2)
        return {"rows": 2}

    def before_publish():
        validation_threads.append(threading.get_ident())
        assert threading.get_ident() == gui_thread
        assert not target.exists()

    task = _start(window, target, writer, before_publish=before_publish)
    try:
        wait_for(lambda: started.is_set() and len(ticks) >= 3)
        assert not task.done
        assert task.manager.dismiss_button.text() == "Hide"
        assert "in progress" in task.manager.summary.text()
        assert not target.exists()
        assert window._shutdown.resources.inspect().active
        release.set()
        wait_for(lambda: task.done)
        assert task.error is None
        assert task.row.text(1) == "Export complete"
        assert task.bar.format() == "Complete"
        assert task.manager.dismiss_button.text() == "Done"
        assert "Export complete" in task.manager.summary.text()
        assert str(target) in task.manager.summary.text()
        assert task.result == {"rows": 2}
        assert target.read_text(encoding="utf-8") == "x,y\n1,7\n2,9\n"
        assert validation_threads == [gui_thread]
        assert not errors
        _assert_no_stage(target)
    finally:
        release.set()
        timer.stop()
        wait_for(lambda: task.done)


def test_cancelled_export_cannot_replace_existing_approved_output(export_window, tmp_path):
    window, errors = export_window
    target = tmp_path / "cancelled.csv"
    target.write_bytes(b"previous export")
    started, release = threading.Event(), threading.Event()
    validation = []

    def writer(name, cancelled, progress):
        Path(name).write_bytes(b"partially written data")
        started.set()
        assert release.wait(5)
        # Even a writer which finishes just as cancellation arrives must not
        # publish its completed stage.
        Path(name).write_bytes(b"finished but cancelled export")
        return True

    task = _start(
        window, target, writer, before_publish=lambda: validation.append(True),
    )
    try:
        wait_for(started.is_set)
        task.cancel()
        release.set()
        wait_for(lambda: task.done)
        assert task.cancelled
        assert target.read_bytes() == b"previous export"
        assert not validation
        assert not errors
        _assert_no_stage(target)
    finally:
        release.set()
        wait_for(lambda: task.done)


def test_export_task_rejects_source_validator_failure(export_window, tmp_path):
    window, errors = export_window
    target = tmp_path / "replaced-source.csv"
    target.write_bytes(b"previous export")

    def source_changed():
        raise RuntimeError("source instance changed")

    task = _start(
        window, target,
        lambda name, _cancelled, _progress: Path(name).write_bytes(b"stale result"),
        before_publish=source_changed,
    )
    wait_for(lambda: task.done)
    assert isinstance(task.error, RuntimeError)
    assert "source instance changed" in str(task.error)
    assert target.read_bytes() == b"previous export"
    assert task.row.text(1) == "Failed"
    assert "source instance changed" in task.row.toolTip(1)
    assert not errors
    _assert_no_stage(target)


def test_export_task_rejects_concurrent_target_replacement(export_window, tmp_path):
    window, errors = export_window
    target = tmp_path / "replaced-target.csv"
    target.write_bytes(b"approved old output")
    started, release = threading.Event(), threading.Event()

    def writer(name, _cancelled, _progress):
        Path(name).write_bytes(b"new export")
        started.set()
        assert release.wait(5)
        return True

    task = _start(window, target, writer)
    try:
        wait_for(started.is_set)
        target.write_bytes(b"someone else's newer output")
        release.set()
        wait_for(lambda: task.done)
        assert isinstance(task.error, UnsafeExportDestinationError)
        assert target.read_bytes() == b"someone else's newer output"
        assert task.row.text(1) == "Failed"
        assert str(task.error) in task.row.toolTip(1)
        assert not errors
        _assert_no_stage(target)
    finally:
        release.set()
        wait_for(lambda: task.done)


def test_main_window_shutdown_cancels_and_tracks_export_worker(export_window, tmp_path, monkeypatch):
    window, errors = export_window
    target = tmp_path / "shutdown.csv"
    target.write_bytes(b"previous export")
    started, observed_cancel = threading.Event(), threading.Event()

    def writer(name, cancelled, _progress):
        Path(name).write_bytes(b"unfinished export")
        started.set()
        for _ in range(500):
            if cancelled():
                observed_cancel.set()
                return True
            observed_cancel.wait(0.01)
        raise AssertionError("shutdown never cancelled the export")

    task = _start(window, target, writer)
    wait_for(started.is_set)
    assert window._shutdown.resources.inspect().active
    replies = iter([False, True])
    def confirm(parent, _title, message, *, affirmative):
        assert parent is window and affirmative == "Quit qPlot"
        assert "1 unfinished export." in message
        return next(replies)
    monkeypatch.setattr("qplot.windows.main.confirm_action", confirm)
    window.close()
    assert not task.cancelled and not window._shutdown.waiting
    window.close()
    wait_for(lambda: task.done and window._shutdown.ready)
    assert observed_cancel.is_set()
    assert task.cancelled
    assert target.read_bytes() == b"previous export"
    assert not errors
    assert not window._shutdown.resources.inspect().active
    _assert_no_stage(target)


def test_shutdown_cleans_queued_exports_even_after_escalation(export_window, tmp_path, monkeypatch):
    window, errors = export_window
    first_target, queued_target = tmp_path / "active.csv", tmp_path / "queued.csv"
    first_target.write_bytes(b"previous active export")
    queued_target.write_bytes(b"previous queued export")
    started, release = threading.Event(), threading.Event()
    queued_writes = []

    def active_writer(name, _cancelled, _progress):
        Path(name).write_bytes(b"unfinished active export")
        started.set()
        assert release.wait(5)
        return True

    def queued_writer(name, _cancelled, _progress):
        queued_writes.append(name)
        Path(name).write_bytes(b"unexpected queued export")
        return True

    first = _start(window, first_target, active_writer)
    queued = _start(window, queued_target, queued_writer)
    try:
        wait_for(started.is_set)
        assert not queued.done
        messages = []
        monkeypatch.setattr("qplot.windows.main.confirm_action",
                            lambda _parent, _title, message, **_kw: messages.append(message) or True)
        window.close()
        assert len(messages) == 1 and "2 unfinished exports" in messages[0]
        window._shutdown.resources.escalate_cleanup()
        assert first.cancelled and queued.cancelled
        assert window._shutdown.resources.inspect().active
        release.set()
        wait_for(lambda: first.done and queued.done and window._shutdown.ready)
        assert not queued_writes
        assert first_target.read_bytes() == b"previous active export"
        assert queued_target.read_bytes() == b"previous queued export"
        assert not window._export_task_manager.tasks
        assert not window._shutdown.resources.inspect().active
        assert not errors
        _assert_no_stage(first_target)
        _assert_no_stage(queued_target)
    finally:
        release.set()
        wait_for(lambda: first.done and queued.done)


class _PlotOwner(QtWidgets.QMainWindow):
    """A plot retained by an overlay after its close event."""

    closed = QtCore.pyqtSignal(object)

    def closeEvent(self, event):
        self._closed = True
        self.closed.emit(self)
        event.accept()


def test_closed_retained_plot_cannot_publish_or_be_retained_by_history(export_window, tmp_path):
    window, errors = export_window
    owner = _PlotOwner()
    owner.threadPool = window.threadPool
    target = tmp_path / "closed-plot.csv"
    target.write_bytes(b"previous plot export")
    started, release = threading.Event(), threading.Event()
    successes = []

    def writer(name, _cancelled, _progress):
        Path(name).write_bytes(b"closed plot export")
        started.set()
        assert release.wait(5)
        return True

    task = _start(owner, target, writer, on_success=successes.append)
    try:
        wait_for(started.is_set)
        owner.close()
        assert not sip.isdeleted(owner)
        assert task.cancelled
        release.set()
        wait_for(lambda: task.done)
        assert target.read_bytes() == b"previous plot export"
        assert not successes
        assert not errors
        _assert_no_stage(target)
    finally:
        release.set()
        wait_for(lambda: task.done)
        owner.deleteLater()
        QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    # Progress history remains available while a closed plot and its datasets
    # are free to retire. This also catches retained destination validators.
    owner_reference = weakref.ref(owner)
    del owner
    gc.collect()
    assert task in window._export_task_manager.history
    assert owner_reference() is None


def test_many_queued_exports_allocate_only_the_active_stage(export_window, tmp_path, monkeypatch):
    from qplot.windows._export_paths import StagedExport

    window, _errors = export_window
    entered, release = threading.Event(), threading.Event()
    prepared = []
    original_prepare = StagedExport.prepare

    def checked_prepare(stage):
        manager = window._export_task_manager
        assert not any(task.stage.parent_fd is not None or task.stage.stage_fd is not None
                       for task in manager.tasks if task.stage is not stage)
        original_prepare(stage)
        prepared.append(stage)

    monkeypatch.setattr(StagedExport, "prepare", checked_prepare)

    def first_writer(filename, _cancelled, _progress):
        entered.set()
        assert release.wait(10)
        Path(filename).write_text("first\n", encoding="utf-8")
        return True

    def queued_writer(filename, _cancelled, _progress):
        Path(filename).write_text("queued\n", encoding="utf-8")
        return True

    first = _start(window, tmp_path / "first.csv", first_writer)
    try:
        wait_for(entered.is_set)
        queued = [_start(window, tmp_path / f"queued-{index}.csv", queued_writer)
                  for index in range(25)]
        assert prepared == [first.stage]
        assert len(list(tmp_path.glob(".*.csv.*"))) == 1
        assert all(not task.stage.stage_path and task.stage.parent_fd is None
                   and task.stage.stage_fd is None for task in queued)
        for task in queued[::2]:
            task.cancel()
        window._export_task_manager.poll()
        assert all(task.done and task.stage.closed for task in queued[::2])
        assert prepared == [first.stage]
        release.set()
        wait_for(lambda: not window._export_task_manager.tasks)
        assert first.stage.published
        assert all(task.stage.published for task in queued[1::2])
        assert len(prepared) == 1 + len(queued[1::2])
        assert not list(tmp_path.glob(".*.csv.*"))
    finally:
        release.set()
        window._export_task_manager.cancel_all()
        wait_for(lambda: not window._export_task_manager.tasks)


def test_queued_export_rechecks_approval_when_it_starts(export_window, tmp_path):
    window, _errors = export_window
    entered, release = threading.Event(), threading.Event()
    queued_writes = []

    def first_writer(filename, _cancelled, _progress):
        entered.set()
        assert release.wait(10)
        Path(filename).write_text("first", encoding="utf-8")
        return True

    def queued_writer(filename, _cancelled, _progress):
        queued_writes.append(filename)
        Path(filename).write_text("queued", encoding="utf-8")
        return True

    first = _start(window, tmp_path / "first.csv", first_writer)
    try:
        wait_for(entered.is_set)
        changed_target = tmp_path / "changed.csv"
        changed = _start(window, changed_target, queued_writer)
        following = _start(window, tmp_path / "following.csv", queued_writer)
        changed_target.write_text("created since approval", encoding="utf-8")
        release.set()
        wait_for(lambda: not window._export_task_manager.tasks)
        assert first.stage.published and following.stage.published
        assert isinstance(changed.error, UnsafeExportDestinationError)
        assert changed.stage.closed and not changed.stage.published
        assert changed_target.read_text(encoding="utf-8") == "created since approval"
        assert len(queued_writes) == 1
        _assert_no_stage(changed_target)
    finally:
        release.set()
        window._export_task_manager.cancel_all()
        wait_for(lambda: not window._export_task_manager.tasks)


def test_completion_callback_can_close_window_with_queued_exports(export_window, tmp_path, monkeypatch):
    window, errors = export_window
    entered, release = threading.Event(), threading.Event()
    queued_writes = []
    messages = []
    monkeypatch.setattr("qplot.windows.main.confirm_action",
                        lambda _parent, _title, message, **_kw: messages.append(message) or True)

    def first_writer(filename, _cancelled, _progress):
        entered.set()
        assert release.wait(5)
        Path(filename).write_text("completed", encoding="utf-8")
        return True

    first = _start(window, tmp_path / "completed.csv", first_writer,
                   before_publish=lambda: window._export_task_manager.poll(),
                   on_success=lambda _result: window.close())
    queued = _start(window, tmp_path / "queued.csv",
                    lambda *_args: queued_writes.append(True))
    try:
        wait_for(entered.is_set)
        release.set()
        wait_for(lambda: first.done and queued.done and window._shutdown.ready)
        assert first.stage.published
        assert len(messages) == 1 and "1 unfinished export." in messages[0]
        assert queued.cancelled and not queued.stage.published
        assert queued_writes == []
        assert errors == []
        assert not window._export_task_manager.tasks
        assert not window._shutdown.resources.inspect().active
    finally:
        release.set()
        window._export_task_manager.cancel_all()
        wait_for(lambda: not window._export_task_manager.tasks)


def test_partial_manager_does_not_register_a_second_pool(export_window, monkeypatch):
    from qplot.windows._export_tasks import export_task_manager

    window, _ = export_window
    resources = window._shutdown.resources
    previous = resources.pools

    def fail(*_args):
        raise RuntimeError("tree failed")

    with monkeypatch.context() as setup:
        setup.setattr(QtWidgets, "QTreeWidget", fail)
        with pytest.raises(RuntimeError, match="tree failed"):
            export_task_manager(window)
    manager = export_task_manager(window)
    assert resources.pools == (*previous, ("exportThreadPool", manager.pool))
    QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    assert [d for d in window.findChildren(QtWidgets.QDialog) if d.windowTitle() == "Exports"] == [manager.dialog]


def test_registration_after_success_restores_idle_history(export_window, monkeypatch, tmp_path):
    window, _ = export_window

    def write(name, *_args):
        return Path(name).write_bytes(b"data")

    first = _start(window, tmp_path / "first.csv", write)
    wait_for(lambda: first.done)
    manager = first.manager
    previous = manager.summary.text()

    def fail():
        raise RuntimeError("timer failed")

    with monkeypatch.context() as setup:
        setup.setattr(manager.timer, "start", fail)
        with pytest.raises(RuntimeError, match="timer failed"):
            _start(window, tmp_path / "next.csv", write)
    assert manager.history == [first]
    assert manager.summary.text() == previous
    assert not manager.cancel_button.isEnabled()
    assert manager.dismiss_button.text() == "Done"
    retry = _start(window, tmp_path / "next.csv", write)
    wait_for(lambda: retry.done)
    assert retry.stage.published


def test_failed_queued_destination_does_not_keep_retired_plot(export_window, tmp_path):
    window, _ = export_window
    folder = tmp_path / "empty"
    folder.mkdir()

    def write(name, *_args):
        return Path(name).write_bytes(b"data")

    first = _start(window, tmp_path / "first.csv", write)
    owner = _PlotOwner()
    owner.threadPool = window.threadPool
    ref = weakref.ref(owner)
    queued = _start(owner, folder / "second.csv", write)
    folder.rename(tmp_path / "moved")
    wait_for(lambda: first.done and queued.done)
    owner.close()
    owner.deleteLater()
    QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    del owner
    gc.collect()
    assert queued in first.manager.history and queued.stage.closed
    assert queued.error and str(queued.error) in queued.row.toolTip(1)
    assert ref() is None


@pytest.mark.parametrize("existing", [False, True])
def test_final_validator_cancellation_prevents_publication(export_window, tmp_path, monkeypatch, existing):
    from qplot.windows._export_paths import ExportDestinationTransaction
    from qplot.windows._export_tasks import start_export_task

    window, _ = export_window
    target = tmp_path / "last.csv"
    validated = []
    if existing:
        target.write_bytes(b"original")

    def cancel_if_ready(_filename):
        if validated:
            task.cancel()

    destination = prepare_export_destination(
        window, str(target), replacement_confirmed=existing, existing_target_validator=cancel_if_ready,
    )
    if not existing:
        observe = ExportDestinationTransaction.current_protection

        def check(current):
            protection = observe(current)
            cancel_if_ready(current.filename)
            return protection

        monkeypatch.setattr(ExportDestinationTransaction, "current_protection", check)
    task = start_export_task(
        window, title="Export", destination=destination,
        writer=lambda name, *_: Path(name).write_bytes(b"new"),
        before_publish=lambda: validated.append(True),
    )
    wait_for(lambda: task.done)
    assert validated and task.cancelled
    assert not task.stage.published
    assert target.read_bytes() == b"original" if existing else not target.exists()
    _assert_no_stage(target)


def test_history_bounds_payload_after_typed_notification_and_cleanup_error(export_window, tmp_path, monkeypatch):
    from qplot.windows._export_paths import StagedExport

    class DetailedError(ValueError):
        pass

    seen = []
    close = StagedExport.close

    def fail_cleanup(stage):
        close(stage)
        raise DetailedError("Cleanup detail " + "x" * 100_000)

    def notify(error):
        seen.append((type(error), len(str(error))))
        raise RuntimeError("notification failed")

    monkeypatch.setattr(StagedExport, "close", fail_cleanup)
    target = tmp_path / "failed.csv"
    task = _start(export_window[0], target, lambda *_: False, on_failure=notify)
    wait_for(lambda: task.done)
    assert seen == [(DetailedError, 100_015)]
    assert task.owner is None and not task.stage.published and task.stage.closed
    assert isinstance(task.error, ValueError)
    assert str(task.error).startswith("Cleanup detail") and len(str(task.error)) < 100_000
    assert task.error.__traceback__ is task.error.__context__ is task.error.__cause__ is None
    _assert_no_stage(target)
