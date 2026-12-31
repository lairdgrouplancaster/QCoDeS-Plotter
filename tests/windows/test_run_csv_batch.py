"""Batch CSV requests retain their selected runs through dialogs and workers."""

import csv
import threading
import time
from pathlib import Path

import pytest
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw

from qplot.datahandling import csv_export
from qplot.windows import _run_csv_export as batch
from tests.support.windows.plot_integration import build_synthetic_database, wait_for
from tests.support.windows.run_menu_source_lifecycle import _run_menu
from tests.support.windows.typed_run_keyboard_launch import (
    typed_run_window as _typed_run_window,
)

typed_run_window = _typed_run_window


def test_batch_review_keeps_large_run_selections_compact_and_complete(qapplication):
    dialogs = []
    try:
        for count in (2, 10_000):
            dialog = batch.BatchCsvDialog(
                None, [(None, run_id) for run_id in range(1, count + 1)],
                {"signal", "measurement_" + "long_name_" * 12},
            )
            dialogs.append(dialog)
            dialog.show()
            qapplication.processEvents()
        small, large = dialogs
        assert large.height() == small.height()
        assert large.width() == small.width()
        assert large.runs.text() == ", ".join(str(run_id) for run_id in range(1, 10_001))
        assert large.runs.isReadOnly()
        assert large.runs.cursorPosition() == 0
        assert large.parameters.currentData() is None
        index = large.parameters.findText("signal")
        large.parameters.setCurrentIndex(index)
        assert large.parameters.currentData() == ("signal",)
    finally:
        for dialog in dialogs:
            dialog.close()
            dialog.deleteLater()


def _select_runs(window, runs):
    window.RunList.clearSelection()
    window.RunList.setCurrentItem(window.RunList._item_for_guid(runs[0][1]))
    for _run_id, guid, _offset in runs:
        window.RunList._item_for_guid(guid).setSelected(True)
    assert set(window.RunList.selected_run_ids()) == {run[0] for run in runs}


def _accept_batch(monkeypatch, folder, *, parameter=None, before_accept=None):
    def accept(dialog):
        choices = [dialog.parameters.itemData(index)
                   for index in range(dialog.parameters.count())]
        assert None in choices
        assert ("signal",) in choices
        assert ("reference",) in choices
        if parameter is not None:
            dialog.parameters.setCurrentIndex(choices.index((parameter,)))
        if before_accept is not None:
            before_accept()
        return qtw.QDialog.DialogCode.Accepted

    def confirm(review):
        review.accept()
        return review.result()

    monkeypatch.setattr(batch.CsvFilenameReview, "exec", confirm)
    monkeypatch.setattr(batch.BatchCsvDialog, "exec", accept)
    monkeypatch.setattr(qtw.QFileDialog, "getExistingDirectory", lambda *_args: str(folder))


@pytest.mark.parametrize("parameter", [None, "signal"], ids=["all", "common-parameter"])
def test_selected_runs_export_separate_csvs_with_selected_parameters(
        typed_run_window, tmp_path, monkeypatch, parameter):
    window, runs = typed_run_window
    _select_runs(window, runs)
    folder = tmp_path / "exports"
    folder.mkdir()
    _accept_batch(monkeypatch, folder, parameter=parameter)

    window.export_selected_runs_csv()
    manager = window._export_task_manager
    wait_for(lambda: not manager.tasks)
    assert len(manager.history) == len(runs)
    assert all(task.error is None and task.stage.published for task in manager.history)
    assert len(list(folder.glob("*.csv"))) == len(runs)
    by_run = {task.result.run_id: task for task in manager.history}
    for run_id, _guid, offset in runs:
        task = by_run[run_id]
        with Path(task.destination.filename).open(newline="", encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
        assert len(rows) == 5
        signal = "signal" if parameter else "signal.signal"
        gate = "gate" if parameter else "signal.gate"
        assert [float(row[gate]) for row in rows] == [-3, -1, 2, 4, 9]
        assert [float(row[signal]) for row in rows] == [offset + x for x in (-3, -1, 2, 4, 9)]
        if parameter:
            assert set(rows[0]) == {"signal", "gate"}
        else:
            assert [float(row["reference.reference"]) for row in rows] == [
                offset + x * x for x in (-3, -1, 2, 4, 9)
            ]
    assert not list(folder.glob(".*.csv"))


@pytest.mark.parametrize("cancel_at", ["review", "folder", "replacement"])
def test_batch_cancel_before_start_does_not_capture_data_or_change_outputs(
        typed_run_window, tmp_path, monkeypatch, cancel_at):
    window, runs = typed_run_window
    _select_runs(window, runs)
    folder = tmp_path / "exports"
    folder.mkdir()
    targets = []
    for run_id, guid, _offset in runs:
        key = window._current_dataset_key(guid)
        suggestion = window._default_run_csv_export_filename(
            key, ("signal", "reference"), run_id=run_id,
        )
        target = folder / Path(suggestion).name
        target.write_bytes(b"previous approved export")
        targets.append(target)

    def must_not_read(*_args, **_kwargs):
        raise AssertionError("Cancelled approval must not read measurement data")

    monkeypatch.setattr(csv_export, "export_raw_csv", must_not_read)
    _accept_batch(monkeypatch, folder)
    if cancel_at == "review":
        monkeypatch.setattr(batch.BatchCsvDialog, "exec", lambda _dialog: qtw.QDialog.DialogCode.Rejected)
    elif cancel_at == "folder":
        monkeypatch.setattr(qtw.QFileDialog, "getExistingDirectory", lambda *_args: "")
    else:
        def cancel_review(review):
            review.table.cellWidget(0, 3).setCurrentText("Replace")
            assert not review.export_button.isEnabled()
            review.reject()
            return review.result()

        monkeypatch.setattr(batch.CsvFilenameReview, "exec", cancel_review)

    window.export_selected_runs_csv()
    assert not getattr(window, "_export_task_manager", None)
    assert all(target.read_bytes() == b"previous approved export" for target in targets)
    assert set(folder.iterdir()) == set(targets)


def test_batch_dialog_selection_changes_do_not_retarget_captured_runs(
        typed_run_window, tmp_path, monkeypatch):
    window, runs = typed_run_window
    _select_runs(window, runs)
    folder = tmp_path / "exports"
    folder.mkdir()
    _accept_batch(monkeypatch, folder, before_accept=lambda: _select_runs(window, runs[:1]))
    window.export_selected_runs_csv()
    manager = window._export_task_manager
    wait_for(lambda: not manager.tasks)
    assert {task.result.guid for task in manager.history} == {run[1] for run in runs}
    assert all(task.stage.published for task in manager.history)
    assert manager.tree.topLevelItemCount() == 1
    group = manager.tree.topLevelItem(0)
    assert group.childCount() == len(runs)
    assert group.text(1) == f"{len(runs)} of {len(runs)} finished"
    assert all(task.row.text(0) == Path(task.destination.filename).name for task in manager.history)


def test_switching_database_cancels_active_and_queued_batch_outputs(
        typed_run_window, tmp_path, monkeypatch):
    window, runs = typed_run_window
    replacement = tmp_path / "other.db"
    build_synthetic_database(replacement)
    _select_runs(window, runs)
    folder = tmp_path / "exports"
    folder.mkdir()
    _accept_batch(monkeypatch, folder)
    started, release = threading.Event(), threading.Event()
    original = csv_export.export_raw_csv

    def blocked_export(filename, **kwargs):
        original_progress = kwargs["progress"]

        def progress(phase, completed, total):
            original_progress(phase, completed, total)
            if phase == "Writing CSV" and completed == 0:
                started.set()
                assert release.wait(10)

        return original(filename, **dict(kwargs, progress=progress))

    monkeypatch.setattr(csv_export, "export_raw_csv", blocked_export)
    window.export_selected_runs_csv()
    manager = window._export_task_manager
    try:
        wait_for(started.is_set)
        assert len(manager.tasks) == len(runs)
        assert window.load_file(str(replacement))
        assert all(task.cancelled for task in manager.history)
        release.set()
        wait_for(lambda: not manager.tasks and not window._database_load_active)
        assert all(not task.stage.published for task in manager.history)
        assert not list(folder.iterdir())
    finally:
        release.set()
        wait_for(lambda: not manager.tasks)


def test_batch_context_menu_keeps_selected_group_when_clicked_row_is_not_current(
        typed_run_window, monkeypatch):
    window, runs = typed_run_window
    _select_runs(window, runs)
    requested = []
    monkeypatch.setattr(window, "export_selected_runs_csv",
                        lambda: requested.append(set(window.RunList.selected_run_ids())))

    def invoke(menu, _state):
        assert len(window.RunList.selected_run_ids()) == 2
        menu.actions()[0].trigger()
        menu.close()

    _run_menu(window, runs[1][1], invoke)
    assert requested == [{run[0] for run in runs}]


@pytest.mark.parametrize("change", ["selection", "close-database", "blocked-clear"])
def test_retired_batch_context_menu_rejects_queued_action(
        typed_run_window, monkeypatch, change):
    window, runs = typed_run_window
    _select_runs(window, runs)
    requested = []
    monkeypatch.setattr(window, "export_selected_runs_csv", lambda: requested.append(True))

    def retire(menu, state):
        action = menu.actions()[0]
        if change == "selection":
            _select_runs(window, runs[:1])
        elif change == "close-database":
            window.close_current_database()
        else:
            blocker = QtCore.QSignalBlocker(window.RunList)
            window.RunList.clear()
            del blocker
        state["visible_after_retirement"] = menu.isVisible()
        action.trigger()
        menu.close()

    state = _run_menu(window, runs[1][1], retire)
    assert not state["visible_after_retirement"]
    assert not requested


def test_csv_button_uses_controls_with_multiple_selected_runs(typed_run_window, monkeypatch):
    window, runs = typed_run_window
    _select_runs(window, runs)
    captured = []
    monkeypatch.setattr(window, "_run_csv_export_request", lambda: ("key", 2, runs[0][0]))
    monkeypatch.setattr(window, "_export_measurement_csv", lambda *args, **kwargs: captured.append((args, kwargs)))
    monkeypatch.setattr(window, "export_selected_runs_csv", lambda: pytest.fail("Button switched to table selection"))
    window.exportRunCsv()
    assert captured == [(("key", 2), {"run_id": runs[0][0]})]

def test_filename_review_rechecks_replacement_and_exports_only_confirmed_rows(
        typed_run_window, tmp_path, monkeypatch):
    window, runs = typed_run_window
    _select_runs(window, runs)
    folder = tmp_path / "reviewed"
    folder.mkdir()
    existing = folder / "repeat.csv"
    existing.write_text("original", encoding="utf-8")
    _accept_batch(monkeypatch, folder)

    def review(dialog):
        assert len(dialog.rows) == 2
        assert not getattr(window, "_export_task_manager", None)
        for index, (run_id, _, _) in enumerate(runs):
            assert dialog.table.item(index, 0).text() == f"Run {run_id} · All measurements"
        first, second = dialog.rows
        first.filename.setText("repeat.csv")
        second.filename.setText("REPEAT.csv")
        assert "Duplicate" in first.status.text()
        first.action.setCurrentText("Replace")
        second.action.setCurrentText("Skip")
        assert dialog.export_button.text() == "Export 1 file"
        existing.write_text("changed since first approval", encoding="utf-8")
        dialog.export_button.click()
        assert not dialog.approved
        assert first.action.currentText() == "Review"
        assert "Changed during review" in first.status.text()
        first.action.setCurrentText("Replace")
        assert existing.read_text(encoding="utf-8") == "changed since first approval"
        dialog.export_button.click()
        return dialog.result()

    monkeypatch.setattr(batch.CsvFilenameReview, "exec", review)
    window.export_selected_runs_csv()
    manager = window._export_task_manager
    wait_for(lambda: not manager.tasks)
    assert [task.result.guid for task in manager.history] == [runs[0][1]]
    assert list(folder.iterdir()) == [existing]
    assert "signal.signal" in existing.read_text(encoding="utf-8").splitlines()[0]


def test_long_source_keeps_filename_readable_and_existing_file_focuses_action(tmp_path, qapplication):
    (tmp_path / "signal.csv").touch()
    source = "Run 202 · " + "measurement_" * 7
    dialog = batch.CsvFilenameReview(None, tmp_path, [(source, "signal.csv")])
    try:
        dialog.show()
        qapplication.processEvents()
        assert dialog.table.columnWidth(1) > dialog.table.columnWidth(0)
        assert dialog.table.item(0, 0).toolTip() == source
        dialog.next_issue.click()
        assert dialog.focusWidget() is dialog.rows[0].action
    finally:
        dialog.close()


def test_review_resolves_only_filename_conflicts(tmp_path, qapplication):
    existing = tmp_path / "signal.csv"
    existing.write_text("original")
    (tmp_path / "signal (2).csv").touch()
    names = ["signal.csv", "signal (3).csv", "signal.csv", "signal.csv", "signal.csv",
             "same.csv", "SAME.csv", "../invalid.csv"]
    dialog = batch.CsvFilenameReview(None, tmp_path, [(str(i), name) for i, name in enumerate(names)])
    try:
        dialog.show()
        dialog.rows[2].action.setCurrentText("Replace")
        dialog.rows[3].action.setCurrentText("Skip")
        assert dialog.summary.text() == "1 ready · 6 need attention · 1 skipped"
        dialog.table.setCurrentCell(0, 0)
        dialog.next_issue.click()
        assert dialog.table.currentRow() == 0 and dialog.table.currentColumn() == 1
        dialog.next_issue.click()
        assert dialog.table.currentRow() == 2 and dialog.table.currentColumn() == 1
        dialog.next_issue.click()
        assert dialog.table.currentRow() == 4
        dialog.unique_names.click()
        assert [row.filename.text() for row in dialog.rows] == [
            "signal (4).csv", "signal (3).csv", "signal.csv", "signal.csv", "signal (5).csv",
            "same.csv", "SAME (2).csv", "../invalid.csv",
        ]
        assert dialog.rows[2].action.currentText() == "Replace"
        assert dialog.rows[3].action.currentText() == "Skip"
        assert dialog.summary.text() == "6 ready · 1 needs attention · 1 skipped"
        assert not dialog.export_button.isEnabled() and not dialog.unique_names.isEnabled()
        dialog.next_issue.click()
        assert dialog.table.currentRow() == 7
        dialog.rows[7].action.setCurrentText("Skip")
        assert dialog.summary.text() == "6 ready · 0 need attention · 2 skipped"
        assert not dialog.next_issue.isEnabled()
        dialog.accept()
        assert len(dialog.approved) == 6
        assert [i for i, target in dialog.approved if target.replacement_confirmed] == [2]
        assert existing.read_text() == "original"
        assert len(list(tmp_path.iterdir())) == 2
    finally:
        dialog.close()


def test_review_actions_survive_relabelling_and_duplicate_resolution(tmp_path):
    existing = tmp_path / "signal.csv"
    existing.write_text("original")
    names = ["signal.csv", "signal.csv", "omitted.csv", "new.csv"]
    dialog = batch.CsvFilenameReview(None, tmp_path, [(str(i), name) for i, name in enumerate(names)])
    try:
        duplicate, replacement, omitted, new = dialog.rows
        duplicate.action.setItemText(duplicate.action.findText("Review"), "Inspect")
        replacement.action.setCurrentText("Replace")
        replacement.action.setItemText(replacement.action.currentIndex(), "Overwrite")
        omitted.action.setCurrentText("Skip")
        omitted.action.setItemText(omitted.action.currentIndex(), "Omit")
        new.action.setItemText(new.action.currentIndex(), "Save")

        dialog.unique_names.click()
        assert duplicate.filename.text() == "signal (2).csv"
        assert replacement.filename.text() == "signal.csv"
        assert dialog.summary.text() == "3 ready · 0 need attention · 1 skipped"
        dialog.accept()
        assert [(row, Path(target.filename).name, target.replacement_confirmed)
                for row, target in dialog.approved] == [
            (0, "signal (2).csv", False), (1, "signal.csv", True), (3, "new.csv", False),
        ]
        assert existing.read_text() == "original"
    finally:
        dialog.close()


def test_review_cannot_approve_a_renamed_prompt_or_missing_choice(tmp_path):
    (tmp_path / "existing.csv").touch()
    dialog = batch.CsvFilenameReview(None, tmp_path, [("Run 1", "existing.csv"), ("Run 2", "new.csv")])
    try:
        pending, new = dialog.rows
        pending.action.setItemText(pending.action.currentIndex(), "Replace")
        new.action.setCurrentText("Skip")
        assert not dialog.export_button.isEnabled()
        dialog.accept()
        assert not dialog.approved

        pending.action.setCurrentText("Skip")
        new.action.setCurrentIndex(-1)
        assert not dialog.export_button.isEnabled()
        dialog.accept()
        assert not dialog.approved
    finally:
        dialog.close()


def test_changing_folder_keeps_edits_and_requires_fresh_replacement_approval(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    for folder in (tmp_path, other):
        (folder / "edited.csv").write_text("existing")
    dialog = batch.CsvFilenameReview(None, tmp_path, [("Run 1", "first.csv"), ("Run 2", "second.csv")])
    try:
        first, second = dialog.rows
        first.filename.setText("edited.csv")
        first.action.setCurrentText("Replace")
        second.action.setCurrentText("Skip")
        second.action.setItemText(second.action.currentIndex(), "Omit")
        monkeypatch.setattr(qtw.QFileDialog, "getExistingDirectory", lambda *_args: str(other))
        next(b for b in dialog.findChildren(qtw.QPushButton) if b.text() == "Change folder…").click()
        assert first.filename.text() == "edited.csv" and second.action.currentText() == "Skip"
        assert first.action.currentText() == "Review" and not dialog.export_button.isEnabled()
        first.action.setCurrentText("Replace")
        dialog.accept()
        [(index, target)] = dialog.approved
        assert index == 0 and target.filename == str(other / "edited.csv") and target.replacement_confirmed
    finally:
        dialog.close()


def test_review_rejects_unsafe_names_and_resets_approval_on_rename(tmp_path):
    existing = tmp_path / "old.csv"
    existing.write_text("keep")
    protected = tmp_path / "database.csv"
    protected.write_bytes(b"SQLite format 3\x00" + bytes(128))
    dialog = batch.CsvFilenameReview(None, tmp_path, [("Run 1 · signal", "old.csv")])
    row, = dialog.rows
    try:
        row.action.setCurrentText("Replace")
        for name in ("../old.csv", "database.csv", "source.db-wal"):
            row.filename.setText(name)
            assert not dialog.export_button.isEnabled()
            assert row.action.findText("Replace") < 0
        row.filename.setText("old.csv")
        assert row.action.currentText() == "Review"
        assert not dialog.export_button.isEnabled()
        row.filename.setText("new.csv")
        dialog.accept()
        _, approval = dialog.approved[0]
        (tmp_path / "new.csv").write_text("appeared after review")
        from qplot.windows._export_paths import UnsafeExportDestinationError
        with pytest.raises(UnsafeExportDestinationError):
            approval.validate()
        assert existing.read_text() == "keep"
    finally:
        dialog.close()


def test_cancelling_reviewed_batch_keeps_completed_file(typed_run_window, monkeypatch, tmp_path):
    window, runs = typed_run_window
    _select_runs(window, runs)
    folder = tmp_path / "batch"
    folder.mkdir()
    _accept_batch(monkeypatch, folder)
    original = csv_export.export_raw_csv
    second_started = threading.Event()

    def export(filename, **kwargs):
        if kwargs["guid"] == runs[1][1]:
            second_started.set()
            while not kwargs["cancelled"]():
                time.sleep(.01)
        return original(filename, **kwargs)

    monkeypatch.setattr(csv_export, "export_raw_csv", export)
    window.export_selected_runs_csv()
    manager = window._export_task_manager
    try:
        wait_for(second_started.is_set)
        first, second = manager.history
        assert first.stage.published
        group = manager.tree.topLevelItem(0)
        manager.poll()
        assert group.text(1) == "1 of 2 finished"
        assert "1 exported" in manager.summary.text() and "1 pending" in manager.summary.text()
        completed = Path(first.destination.filename)
        content = completed.read_bytes()
        manager.cancel_all()
        wait_for(lambda: not manager.tasks)
        assert second.cancelled and not second.stage.published
        assert group.text(1) == "2 of 2 finished"
        assert "1 exported" in manager.summary.text() and "1 cancelled" in manager.summary.text()
        assert list(folder.iterdir()) == [completed]
        assert completed.read_bytes() == content
    finally:
        manager.cancel_all()
        wait_for(lambda: not manager.tasks)
