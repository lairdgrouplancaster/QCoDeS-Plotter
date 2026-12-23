import csv
import sqlite3
import sys
import threading
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw
from qcodes.dataset import Measurement, initialise_or_create_database_at, new_experiment
from qcodes.dataset.sqlite.database import connect
from qcodes.parameters import ManualParameter
from qcodes.station import Station

from qplot import testdata as testdata_module
from qplot.datahandling.file_identity import (
    database_file_identity,
    database_instance,
    database_publication_guard_path,
)
from qplot.testdata import CSV_COLUMNS, INSTRUCTION_FILE_NAMES, GenerationCancelled
from qplot.windows import _test_database as test_database_module
from qplot.windows._database_actions import DatabaseActionsMixin
from qplot.windows._database_generation import ReleasedDatabase
from qplot.windows._file_manager import reveal_file_in_file_manager
from qplot.windows._test_database import SyntheticDatabaseActionsMixin
from tests.support.generation.database_generation import complete_artifact_state


@pytest.fixture(autouse=True)
def custom_csv_review(monkeypatch):
    from tests.support.windows.generation_review import choose_custom_generation

    choose_custom_generation(monkeypatch)


class ImmediateThreadPool:
    def start(self, worker):
        worker.run()


class GuiHarness(DatabaseActionsMixin, SyntheticDatabaseActionsMixin, qtw.QWidget):
    def __init__(self, directory):
        super().__init__()
        self.directory = str(directory)
        self.reader_retirement = SimpleNamespace(services=())
        self.status_messages = []
        self.errors = []
        self._init_database_loader()
        self._init_database_refresher()
        self._shutdown_started = False
        self._shutdown_ready = False
        self.fileTextbox = qtw.QLineEdit(self)
        self.releases = []
        self.reloads = []
        self.testDatabaseGenerationThreadPool = ImmediateThreadPool()
        self.generateTestDatabaseAction = QtGui.QAction(self)

    def apply_database_availability(self, *, reads_enabled, generation_enabled):
        self.generateTestDatabaseAction.setEnabled(generation_enabled)

    def _prepare_test_database_replacement(self, path):
        self.releases.append(path)
        self.database_generation.release(
            ReleasedDatabase(str(path), database_instance(path), None, None, "", "*", None),
        )

    def _reload_replaced_database(self, database_path, *, generation_recovery=False):
        self.reloads.append((database_path, generation_recovery))
        return True

    def begin_generation(self, path):
        worker = test_database_module.TestDatabaseGenerationWorker([], str(path))
        self.database_generation.begin(str(path))
        self.database_generation.attach(worker)
        worker.signals.finished.connect(self.test_database_generation_finished)
        return worker

    def database_open_directory(self):
        return self.directory

    def show_status(self, message, timeout=5000):
        self.status_messages.append((message, timeout))

    def show_error(self, title, message, details=None):
        self.errors.append((title, message, details))


def write_small_specification(path):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_COLUMNS)
        writer.writerows([
            ("run_1", "axis", "V_SD", "Source-drain voltage", "V", "", "-1", "1", "5"),
            ("run_1", "measurement", "current", "Current", "nA", "V_SD", "", "", ""),
        ])


def test_bundled_templates_review_workload_before_any_output(tmp_path):
    harness = GuiHarness(tmp_path)
    dialog = test_database_module.GenerationReview(harness)
    try:
        dialog.templates.setCurrentIndex(dialog.templates.count() - 1)
        assert "30 GB" in dialog.summary.text()
        points = sum(spec.point_count for spec in dialog.specifications)
        assert f"{points:,} points" in dialog.summary.text()
        assert not dialog.generate.isEnabled()
        assert not list(tmp_path.iterdir())
    finally:
        harness.deleteLater()


def test_create_example_csv_opens_its_folder(tmp_path):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "example.csv"

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch(
                "qplot.windows._test_database.reveal_file_in_file_manager",
                return_value=True,
            ) as reveal_file,
        ):
            assert harness.create_test_database_csv()

        assert csv_path.is_file()
        reveal_file.assert_called_once_with(str(csv_path))
        assert "Created example CSV" in harness.status_messages[-1][0]
        assert harness.errors == []
    finally:
        harness.deleteLater()


def test_create_example_csv_confirms_normalized_existing_path(tmp_path):
    harness = GuiHarness(tmp_path)
    selected_path = tmp_path / "example"
    csv_path = tmp_path / "example.csv"
    sentinel = b"existing example sentinel"
    csv_path.write_bytes(sentinel)

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(selected_path), "CSV Files (*.csv)"),
            ),
            patch("qplot.windows._export_paths.confirm_action", return_value=False) as question,
            patch(
                "qplot.windows._test_database.reveal_file_in_file_manager",
            ) as reveal_file,
        ):
            assert not harness.create_test_database_csv()

        assert csv_path.read_bytes() == sentinel
        assert not selected_path.exists()
        assert set(tmp_path.iterdir()) == {csv_path}
        assert str(csv_path) in question.call_args.args[2]
        reveal_file.assert_not_called()
    finally:
        harness.deleteLater()


def test_export_csv_collection_opens_its_folder(tmp_path):
    harness = GuiHarness(tmp_path)

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getExistingDirectory",
                return_value=str(tmp_path),
            ),
            patch(
                "qplot.windows._test_database.reveal_file_in_file_manager",
                return_value=True,
            ) as reveal_file,
        ):
            assert harness.export_test_database_csv_collection()

        output_paths = tuple(tmp_path / name for name in INSTRUCTION_FILE_NAMES)
        assert all(path.is_file() for path in output_paths)
        reveal_file.assert_called_once_with(output_paths[0])
        assert "Exported 10 instruction CSV files" in harness.status_messages[-1][0]
        assert harness.errors == []
    finally:
        harness.deleteLater()


def test_example_csv_rejects_loaded_database_with_csv_suffix(tmp_path):
    database_path = tmp_path / "loaded-input.csv"
    database_path.write_bytes(b"SQLite format 3\x00loaded database sentinel")
    before = (
        database_path.read_bytes(),
        database_path.stat().st_mtime_ns,
        database_file_identity(database_path),
    )
    harness = GuiHarness(tmp_path)
    harness._loaded_database_instance = database_instance(database_path)

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(database_path), "CSV Files (*.csv)"),
            ),
            patch("qplot.windows._export_paths.confirm_action") as question,
            patch(
                "qplot.windows._test_database.reveal_file_in_file_manager",
            ) as reveal_file,
        ):
            assert not harness.create_test_database_csv()

        assert (
            database_path.read_bytes(),
            database_path.stat().st_mtime_ns,
            database_file_identity(database_path),
        ) == before
        question.assert_not_called()
        reveal_file.assert_not_called()
        assert harness.errors[-1][0] == "Example CSV Creation Failed"
    finally:
        harness.deleteLater()


def test_collection_preflights_all_targets_before_writing(tmp_path):
    database_path = tmp_path / INSTRUCTION_FILE_NAMES[-1]
    database_path.write_bytes(b"SQLite format 3\x00collection database sentinel")
    before = (
        database_path.read_bytes(),
        database_path.stat().st_mtime_ns,
        database_file_identity(database_path),
    )
    harness = GuiHarness(tmp_path)
    harness._loaded_database_instance = database_instance(database_path)

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getExistingDirectory",
                return_value=str(tmp_path),
            ),
            patch(
                "qplot.windows._test_database.reveal_file_in_file_manager",
            ) as reveal_file,
        ):
            assert not harness.export_test_database_csv_collection()

        assert set(tmp_path.iterdir()) == {database_path}
        assert (
            database_path.read_bytes(),
            database_path.stat().st_mtime_ns,
            database_file_identity(database_path),
        ) == before
        reveal_file.assert_not_called()
        assert harness.errors[-1][0] == "CSV Collection Export Failed"
    finally:
        harness.deleteLater()


def test_reveal_file_uses_finder_selection_on_macos(tmp_path):
    csv_path = tmp_path / "example.csv"
    csv_path.touch()
    completed = Mock(returncode=0)

    with (
        patch("qplot.windows._file_manager.sys.platform", "darwin"),
        patch(
            "qplot.windows._file_manager.subprocess.run",
            return_value=completed,
        ) as run,
    ):
        assert reveal_file_in_file_manager(csv_path)

    run.assert_called_once_with(
        ["open", "-R", str(csv_path)],
        capture_output=True,
        check=False,
        timeout=5,
    )


def test_reveal_file_selects_exact_windows_path(tmp_path, monkeypatch):
    target = tmp_path / "data, run μ.csv"
    target.touch()
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    with (
        patch("qplot.windows._file_manager.sys.platform", "win32"),
        patch("qplot.windows._file_manager.os.startfile", create=True) as start,
    ):
        assert reveal_file_in_file_manager(target)
        start.assert_called_once_with(str(tmp_path / "explorer.exe"), arguments=f'/select,"{target}"')
        start.side_effect = OSError("Explorer unavailable")
        assert not reveal_file_in_file_manager(target)


@pytest.mark.parametrize("available", [True, False])
def test_linux_file_manager_selects_file_or_opens_its_folder(tmp_path, available):
    target = tmp_path / "data #μ.csv"
    target.touch()
    with (
        patch("qplot.windows._file_manager.sys.platform", "linux"),
        patch("qplot.windows._file_manager.subprocess.run", return_value=Mock(returncode=0)) as run,
        patch.object(QtGui.QDesktopServices, "openUrl", return_value=True) as open_folder,
    ):
        if not available:
            run.side_effect = FileNotFoundError("busctl")
        assert reveal_file_in_file_manager(target)
        assert run.call_args.args[0][-5:] == ["ShowItems", "ass", "1", target.as_uri(), ""]
        if available:
            open_folder.assert_not_called()
        else:
            assert Path(open_folder.call_args.args[0].toLocalFile()) == tmp_path


def test_generate_database_from_csv_runs_in_worker_pool(tmp_path):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    output_directory = tmp_path / "GUI # %3f space 測定"
    output_directory.mkdir()
    database_path = output_directory / "out#%23 space 測定.db"
    write_small_specification(csv_path)

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getOpenFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(database_path), "QCoDeS Database (*.db)"),
            ),
        ):
            assert harness.generate_test_database_from_csv()

        assert database_path.is_file()
        connection = sqlite3.connect(database_path)
        try:
            assert connection.execute("SELECT name FROM runs").fetchall() == [("run_1",)]
        finally:
            connection.close()
        assert not harness.database_generation.active
        assert harness.database_generation.worker is None
        assert harness.generateTestDatabaseAction.isEnabled()
        assert harness._generation_progress.bar.maximum() == 1
        assert any("Generating run 1 of 1" in message for message, _ in harness.status_messages)
        assert not harness._generation_progress.open_file.isHidden()
        assert not harness._generation_progress.open_folder.isHidden()
        assert "with 1 run and 5 points" in harness.status_messages[-1][0]
        assert harness.errors == []
    finally:
        harness.deleteLater()


@pytest.mark.parametrize("loaded_output", [False, True], ids=["new-output", "loaded-output"])
@pytest.mark.parametrize("failure_stage", ["construct", "connect", "submit"])
def test_generation_start_failure_recovers_controller_and_preserves_files(
    tmp_path, monkeypatch, loaded_output, failure_stage,
):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    database_path = tmp_path / "runs.db"
    write_small_specification(csv_path)
    protected = []
    if loaded_output:
        for suffix in ("", "-wal", "-journal", "-shm"):
            artifact = Path(f"{database_path}{suffix}")
            artifact.write_bytes(f"original {suffix}".encode())
            protected.append((artifact, artifact.read_bytes(), artifact.stat().st_mtime_ns))
        harness.fileTextbox = SimpleNamespace(text=lambda: str(database_path))

    harness.load_file = Mock(return_value=True)
    failure = RuntimeError(f"injected {failure_stage} failure")
    worker = Mock()
    factory = Mock(return_value=worker)
    pool = Mock()
    harness.testDatabaseGenerationThreadPool = pool
    if failure_stage == "construct":
        factory.side_effect = failure
    elif failure_stage == "connect":
        worker.signals.finished.connect.side_effect = failure
    else:
        pool.start.side_effect = failure
    monkeypatch.setattr(test_database_module, "TestDatabaseGenerationWorker", factory)
    quarantine = Mock()
    monkeypatch.setattr(test_database_module, "quarantine_wal_for_replaced_database", quarantine)
    monkeypatch.setattr(qtw.QFileDialog, "getOpenFileName", lambda *a, **kw: (str(csv_path), ""))
    monkeypatch.setattr(qtw.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(database_path), ""))
    monkeypatch.setattr("qplot.windows._generation_dialog.confirm_action", lambda *a, **kw: True)

    try:
        assert not harness.generate_test_database_from_csv()
        assert not harness.database_generation.active
        assert harness.database_generation.worker is None
        assert harness.errors == [(
            "Test Database Generation Failed", "Could not generate the test database.", str(failure),
        )]
        quarantine.assert_not_called()
        if loaded_output:
            harness.load_file.assert_called_once_with(
                str(database_path), force=True, generation_recovery=True,
            )
            assert harness.database_generation.replacement.outcome == "recovering-original"
            assert not harness.database_generation_read_allowed(database_path, notify=False)
        else:
            harness.load_file.assert_not_called()
            assert harness.generateTestDatabaseAction.isEnabled()
            assert not database_path.exists()
        for artifact, contents, mtime in protected:
            assert artifact.read_bytes() == contents
            assert artifact.stat().st_mtime_ns == mtime
    finally:
        harness.deleteLater()


@pytest.mark.parametrize("source", ["direct", "foreign", "wrong-path"])
def test_generation_requires_current_signal_and_target(tmp_path, source):
    class ForeignSignals(QtCore.QObject):
        finished = QtCore.pyqtSignal(str, object, object, bool)

    harness = GuiHarness(tmp_path)
    path = str(tmp_path / "output.db")
    try:
        worker = harness.begin_generation(path)
        if source == "direct":
            harness.test_database_generation_finished(path, [], None, True)
        elif source == "foreign":
            foreign = ForeignSignals()
            foreign.finished.connect(harness.test_database_generation_finished)
            foreign.finished.emit(path, [], None, True)
        else:
            worker.signals.finished.emit(path + ".other", [], None, True)
        assert harness.database_generation.worker is worker
        assert harness.status_messages == []

        worker.signals.finished.emit(path, [], None, True)
        worker.signals.finished.emit(path, [], RuntimeError("duplicate"), False)
        assert not harness.database_generation.active
        assert len(harness.status_messages) == 1
        assert not harness.errors
    finally:
        harness.shutdown_test_database_generation()
        harness.deleteLater()


@pytest.fixture
def pending_generation(tmp_path, monkeypatch):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "input.csv"
    path = str(tmp_path / "output.db")
    write_small_specification(csv_path)
    monkeypatch.setattr(qtw.QFileDialog, "getOpenFileName", lambda *a, **kw: (str(csv_path), ""))
    monkeypatch.setattr(qtw.QFileDialog, "getSaveFileName", lambda *a, **kw: (path, ""))
    harness.testDatabaseGenerationThreadPool = Mock()
    try:
        yield harness, path
    finally:
        harness.deleteLater()


def test_failed_startup_does_not_change_previous_success_dialog(pending_generation, monkeypatch):
    harness, path = pending_generation
    assert harness.generate_test_database_from_csv()
    worker = harness.database_generation.worker
    worker.signals.finished.emit(path, worker.specifications, None, True)
    previous = harness.findChild(test_database_module.GenerationProgress)
    assert previous.status.text() == "Database ready."

    factory = Mock(side_effect=RuntimeError("construction failed"))
    monkeypatch.setattr(test_database_module, "TestDatabaseGenerationWorker", factory)
    assert not harness.generate_test_database_from_csv()
    assert not harness.database_generation.active
    assert harness.errors[-1][2] == "construction failed"
    assert previous.status.text() == "Database ready."
    assert not previous.open_file.isHidden()


@pytest.mark.parametrize("callback", ["show_status", "show_error", "progress"])
def test_generation_feedback_failure_still_releases_and_recovers(pending_generation, monkeypatch, callback):
    harness, path = pending_generation
    harness.fileTextbox.setText(path)
    harness.load_file = Mock(return_value=True)
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: errors.append(args))
    assert harness.generate_test_database_from_csv()
    worker = harness.database_generation.worker
    fail = Mock(side_effect=RuntimeError("feedback failed"))
    if callback == "progress":
        monkeypatch.setattr(harness.findChild(test_database_module.GenerationProgress), "finish", fail)
    else:
        monkeypatch.setattr(harness, callback, fail)
    error = GenerationCancelled() if callback == "show_status" else RuntimeError("worker failed")
    worker.signals.finished.emit(path, [], error, False)

    fail.assert_called_once()
    assert not harness.database_generation.active
    assert harness.database_generation.worker is None
    harness.load_file.assert_called_once_with(path, force=True, generation_recovery=True)
    assert not errors


def test_generation_ignores_old_signals_even_for_same_path(tmp_path):
    harness = GuiHarness(tmp_path)
    path = str(tmp_path / "selected.db")
    old = test_database_module.TestDatabaseGenerationWorker([], path)
    current = test_database_module.TestDatabaseGenerationWorker([], path)
    try:
        old.signals.status.connect(harness.test_database_generation_status)
        old.signals.run_started.connect(harness.test_database_generation_run_started)
        old.signals.finished.connect(harness.test_database_generation_finished)
        job = harness.database_generation
        job.begin(path)
        job.attach(old)
        harness.shutdown_test_database_generation()
        job.begin(path)
        job.attach(current)
        old.signals.status.emit("late progress")
        old.signals.run_started.emit("late run", 1, 3)
        old.signals.finished.emit(path, [], None, True)
        assert harness.status_messages == []
        assert job.worker is current
        assert job.active
    finally:
        harness.shutdown_test_database_generation()
        harness.deleteLater()


def test_generation_feedback_can_supersede_the_job_before_recovery(tmp_path, monkeypatch):
    harness = GuiHarness(tmp_path)
    path = str(tmp_path / "selected.db")
    harness.fileTextbox.setText(path)
    job = harness.database_generation
    replacement = test_database_module.TestDatabaseGenerationWorker([], path)

    def supersede(*_args):
        harness.shutdown_test_database_generation()
        job.begin(path)
        job.attach(replacement)

    monkeypatch.setattr(harness, "show_error", supersede)
    try:
        worker = harness.begin_generation(path)
        harness._prepare_test_database_replacement(path)
        worker.signals.finished.emit(path, [], RuntimeError("failed"), False)
        assert job.worker is replacement and job.active
        assert not harness.reloads
    finally:
        harness.shutdown_test_database_generation()
        harness.deleteLater()


def test_generation_completion_force_reloads_replaced_current_database(tmp_path):
    harness = GuiHarness(tmp_path)
    database_path = tmp_path / "runs.db"
    harness.fileTextbox = type(
        "Field",
        (),
        {"text": lambda _self: str(database_path)},
    )()
    specification = Mock(point_count=5)
    worker = harness.begin_generation(database_path)

    try:
        with patch(
            "qplot.windows._test_database.quarantine_wal_for_replaced_database"
        ) as quarantine:
            worker.signals.finished.emit(
                str(database_path),
                [specification],
                None,
                True,
            )

        quarantine.assert_called_once_with(str(database_path))
        assert harness.reloads == [(str(database_path), False)]
    finally:
        harness.deleteLater()


@pytest.mark.parametrize("phase", ["confirmation", "reader-release", "after-download", "new-file"])
def test_generation_does_not_replace_data_acquired_since_review(tmp_path, monkeypatch, phase):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    write_small_specification(csv_path)
    target = tmp_path / "owner.db"
    if phase != "new-file":
        initialise_or_create_database_at(str(target), journal_mode="DELETE")
    owner_changes = []

    def acquire():
        # Only this independent private fixture writer records an acquisition.
        if phase == "new-file":
            initialise_or_create_database_at(str(target), journal_mode="DELETE")
        with closing(connect(str(target))) as connection:
            experiment = new_experiment("test", sample_name="owner", conn=connection)
            measurement = Measurement(exp=experiment, name="later", station=Station(default=False))
            gate, signal = ManualParameter("gate"), ManualParameter("signal")
            measurement.register_parameter(gate)
            measurement.register_parameter(signal, setpoints=(gate,))
            with measurement.run(write_in_background=False) as data:
                data.add_result((gate, 1.0), (signal, 42.0))
        owner_changes.append(complete_artifact_state(target))

    def confirm(*args, **kwargs):
        if phase == "confirmation":
            acquire()
        return True

    if phase == "reader-release":
        reader = SimpleNamespace(database_instance=database_instance(target), wait_closed=lambda timeout: acquire() or True)
        harness.reader_retirement = SimpleNamespace(services=(reader,))

    def start(worker):
        if phase == "new-file":
            acquire()
        elif phase == "after-download":
            worker.signals.status.connect(lambda message: acquire())
        worker.run()

    monkeypatch.setattr(qtw.QFileDialog, "getOpenFileName", lambda *a, **kw: (str(csv_path), ""))
    monkeypatch.setattr(qtw.QFileDialog, "getSaveFileName", lambda *a, **kw: (str(target), ""))
    prompt = Mock(side_effect=confirm)
    monkeypatch.setattr("qplot.windows._generation_dialog.confirm_action", prompt)
    monkeypatch.setattr(harness.testDatabaseGenerationThreadPool, "start", start)
    monkeypatch.setattr(test_database_module, "database_is_likely_cloud_placeholder",
                        lambda path: phase == "after-download")
    download = Mock()
    monkeypatch.setattr(test_database_module, "prefetch_database_file_with_timeout", download)
    replace = Mock(side_effect=AssertionError("No replacement is authorised"))
    monkeypatch.setattr(testdata_module, "_replace_database_file", replace)
    try:
        assert harness.generate_test_database_from_csv()
        assert len(owner_changes) == 1
        assert prompt.call_count == int(phase != "new-file")
        assert download.call_count == int(phase == "after-download")
        replace.assert_not_called()
        assert complete_artifact_state(target) == owner_changes[0]
        assert set(tmp_path.iterdir()) == {csv_path, target}
        assert not harness.database_generation.active
        assert len(harness.errors) == 1
        expected = "already exists" if phase == "new-file" else "changed since"
        assert expected in harness.errors[0][2]
    finally:
        harness.deleteLater()


def test_generation_releases_current_database_before_replacing_it(tmp_path):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    output_directory = tmp_path / "loaded # %23 測定"
    output_directory.mkdir()
    database_path = output_directory / "runs#%3f 測定.db"
    testdata_module.generate_database(
        [
            testdata_module.RunSpecification(
                (
                    testdata_module.MeasurementSpecification(
                        "old_current",
                        "Old current",
                        "nA",
                        (
                            testdata_module.AxisSpecification(
                                "V_SD", "Source-drain voltage", "V", -1.0, 1.0, 3
                            ),
                        ),
                    ),
                )
            )
        ],
        database_path,
    )
    write_small_specification(csv_path)
    harness.fileTextbox = type(
        "Field",
        (),
        {"text": lambda _self: str(database_path)},
    )()
    retiring_reader = SimpleNamespace(
        database_instance=database_instance(database_path),
        wait_closed=Mock(side_effect=[False, True]),
    )
    unrelated_reader = SimpleNamespace(
        database_instance=database_instance(tmp_path / "other.db"),
        wait_closed=Mock(),
    )
    harness.reader_retirement = SimpleNamespace(services=(retiring_reader, unrelated_reader))

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getOpenFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(database_path), "QCoDeS Database (*.db)"),
            ),
            patch("qplot.windows._generation_dialog.confirm_action", return_value=True),
            patch(
                "qplot.windows._test_database."
                "quarantine_wal_for_replaced_database"
            ) as quarantine,
        ):
            assert harness.generate_test_database_from_csv()

        assert harness.releases == [str(database_path)]
        assert retiring_reader.wait_closed.call_count == 2
        unrelated_reader.wait_closed.assert_not_called()
        quarantine.assert_called_once_with(str(database_path))
        assert harness.reloads == [(str(database_path), True)]
        connection = sqlite3.connect(database_path)
        try:
            assert connection.execute("SELECT name FROM runs").fetchall() == [
                ("run_1",)
            ]
        finally:
            connection.close()
    finally:
        harness.deleteLater()


def test_failed_current_database_replacement_reloads_without_quarantine(tmp_path):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    database_path = tmp_path / "runs.db"
    database_path.write_bytes(b"unchanged database")
    write_small_specification(csv_path)
    harness.fileTextbox = type(
        "Field",
        (),
        {"text": lambda _self: str(database_path)},
    )()
    def reload_after_error(*args, **kwargs):
        assert harness.errors
        return True

    harness.load_file = Mock(side_effect=reload_after_error)
    publication_error = RuntimeError(
        "database active or SQLite sidecars present; close database users and retry"
    )

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getOpenFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(database_path), "QCoDeS Database (*.db)"),
            ),
            patch("qplot.windows._generation_dialog.confirm_action", return_value=True),
            patch(
                "qplot.windows._test_database.generate_database",
                side_effect=publication_error,
            ),
            patch(
                "qplot.windows._test_database."
                "quarantine_wal_for_replaced_database"
            ) as quarantine,
        ):
            assert harness.generate_test_database_from_csv()

        assert harness.releases == [str(database_path)]
        quarantine.assert_not_called()
        harness.load_file.assert_called_once_with(
            str(database_path),
            force=True,
            generation_recovery=True,
        )
        assert harness.errors == [
            (
                "Test Database Generation Failed",
                "Could not generate the test database.",
                str(publication_error),
            )
        ]
        assert database_path.read_bytes() == b"unchanged database"
    finally:
        harness.deleteLater()


def test_ambiguous_sidecar_failure_keeps_guarded_database_unloaded(tmp_path):
    harness = GuiHarness(tmp_path)
    database_path = tmp_path / "guarded.db"
    database_path.write_bytes(b"restored database")
    database_publication_guard_path(database_path).write_text(
        "ambiguous sidecar race",
        encoding="utf-8",
    )
    harness.fileTextbox = type(
        "Field",
        (),
        {"text": lambda _self: str(database_path)},
    )()
    worker = harness.begin_generation(database_path)
    harness._prepare_test_database_replacement(str(database_path))
    harness.load_file = Mock(return_value=True)
    publication_error = RuntimeError(
        "database active or SQLite sidecars present; safety guard retained"
    )

    try:
        with patch(
            "qplot.windows._test_database.quarantine_wal_for_replaced_database"
        ) as quarantine:
            worker.signals.finished.emit(
                str(database_path),
                [Mock(point_count=5)],
                publication_error,
                False,
            )

        quarantine.assert_not_called()
        harness.load_file.assert_not_called()
        assert harness.errors[-1][2] == str(publication_error)
        assert harness.database_generation.replacement.outcome == "ambiguous"
        assert harness.database_generation.replacement is not None
        assert not harness.generateTestDatabaseAction.isEnabled()
        assert not harness.database_generation_read_allowed(
            str(database_path),
            notify=False,
        )
    finally:
        harness.deleteLater()


@pytest.mark.parametrize(("contents", "message"), [
    ("not,a,valid,header\n", "Invalid CSV header"),
    ("x" * (csv.field_size_limit() + 1), "field larger than field limit"),
])
def test_invalid_csv_is_reported_before_database_destination_prompt(tmp_path, contents, message):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "invalid.csv"
    csv_path.write_text(contents, encoding="utf-8")

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getOpenFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch.object(qtw.QFileDialog, "getSaveFileName") as save_dialog,
        ):
            dialog = test_database_module.GenerationReview(harness)
            dialog.exec()

        save_dialog.assert_not_called()
        assert not dialog.generate.isEnabled()
        assert not dialog.browse_output.isEnabled()
        assert message in dialog.summary.text()
    finally:
        harness.deleteLater()


@pytest.mark.parametrize("outcome", ["closed", "cancelled", "timeout"])
def test_generation_waits_for_reader_shutdown_before_touching_output(
    tmp_path, monkeypatch, qapplication, outcome,
):
    database_path = tmp_path / "protected.db"
    database_path.write_bytes(b"existing database sentinel")
    before = (database_path.read_bytes(), database_path.stat().st_mtime_ns,
              database_file_identity(database_path))
    waiting = threading.Event()
    released = threading.Event()

    def wait_closed(timeout):
        assert 0 < timeout <= 0.1
        waiting.set()
        return released.wait(timeout)

    if outcome == "timeout":
        monkeypatch.setattr(test_database_module,
                            "_TEST_DATABASE_READER_RELEASE_TIMEOUT_SECONDS", 0.1)
    generate = Mock()
    monkeypatch.setattr(test_database_module, "generate_database", generate)
    worker = test_database_module.TestDatabaseGenerationWorker(
        [], database_path, overwrite=True,
        read_services=(SimpleNamespace(wait_closed=wait_closed),),
    )
    results = []
    worker.signals.finished.connect(lambda *args: results.append(args))
    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        assert waiting.wait(2)
        generate.assert_not_called()
        if outcome == "closed":
            released.set()
        elif outcome == "cancelled":
            worker.cancel()
        thread.join(2)
        assert not thread.is_alive(), "Reader wait must be bounded and cancellable"
        qapplication.processEvents()
        assert len(results) == 1
        error = results[0][2]
        if outcome == "closed":
            generate.assert_called_once()
            assert error is None
        else:
            generate.assert_not_called()
            assert isinstance(error, GenerationCancelled if outcome == "cancelled" else TimeoutError)
        assert (database_path.read_bytes(), database_path.stat().st_mtime_ns,
                database_file_identity(database_path)) == before
        assert set(tmp_path.iterdir()) == {database_path}
    finally:
        worker.cancel()
        released.set()
        thread.join(2)


def test_generation_cancelled_before_first_run_removes_temporary_database(tmp_path):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    database_path = tmp_path / "runs.db"
    write_small_specification(csv_path)

    class CancellingThreadPool:
        def start(self, worker):
            worker.cancel()
            worker.run()

    harness.testDatabaseGenerationThreadPool = CancellingThreadPool()
    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getOpenFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(database_path), "QCoDeS Database (*.db)"),
            ),
        ):
            assert harness.generate_test_database_from_csv()

        assert not database_path.exists()
        assert not any(
            path.name.startswith(testdata_module._TEMPORARY_DATABASE_PREFIX)
            for path in tmp_path.iterdir()
        )
        assert not harness.database_generation.active
        assert harness.database_generation.worker is None
        assert harness.generateTestDatabaseAction.isEnabled()
        assert "cancelled" in harness.status_messages[-1][0].lower()
    finally:
        harness.deleteLater()


def test_exception_after_publication_is_reloaded_as_replacement(tmp_path):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    database_path = tmp_path / "runs.db"
    replacement_path = tmp_path / "replacement.db"
    database_path.write_bytes(b"original database instance")
    replacement_path.write_bytes(b"published replacement instance")
    write_small_specification(csv_path)
    harness.fileTextbox = type(
        "Field",
        (),
        {"text": lambda _self: str(database_path)},
    )()
    publication_error = RuntimeError("injected failure after publication")

    def publish_then_fail(*_args, **_kwargs):
        replacement_path.replace(database_path)
        raise publication_error

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getOpenFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(database_path), "QCoDeS Database (*.db)"),
            ),
            patch("qplot.windows._generation_dialog.confirm_action", return_value=True),
            patch(
                "qplot.windows._test_database.generate_database",
                side_effect=publish_then_fail,
            ),
            patch(
                "qplot.windows._test_database."
                "quarantine_wal_for_replaced_database"
            ) as quarantine,
        ):
            assert harness.generate_test_database_from_csv()

        assert database_path.read_bytes() == b"published replacement instance"
        assert not harness.database_generation.active
        assert harness.database_generation.worker is None
        assert not harness.generateTestDatabaseAction.isEnabled()
        assert harness.database_generation.replacement is not None
        quarantine.assert_called_once_with(str(database_path))
        assert harness.reloads == [(str(database_path), True)]
        assert harness.errors == [
            (
                "Test Database Generation Failed",
                "Could not generate the test database.",
                str(publication_error),
            )
        ]
    finally:
        harness.deleteLater()


def test_generation_declined_overwrite_leaves_existing_output_unchanged(tmp_path):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    database_path = tmp_path / "runs.db"
    database_path.write_bytes(b"existing owner")
    write_small_specification(csv_path)

    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getOpenFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(database_path), "QCoDeS Database (*.db)"),
            ),
            patch("qplot.windows._generation_dialog.confirm_action", return_value=False) as question,
        ):
            assert not harness.generate_test_database_from_csv()

        question.assert_called_once()
        assert database_path.read_bytes() == b"existing owner"
        assert harness.database_generation.worker is None
        assert "cancelled" in harness.status_messages[-1][0].lower()
    finally:
        harness.deleteLater()


def test_new_gui_output_does_not_clobber_publication_race(tmp_path):
    harness = GuiHarness(tmp_path)
    csv_path = tmp_path / "runs.csv"
    database_path = tmp_path / "runs.db"
    write_small_specification(csv_path)

    class RacingThreadPool:
        def start(self, worker):
            assert not worker.overwrite
            database_path.write_bytes(b"concurrent owner")
            worker.run()

    harness.testDatabaseGenerationThreadPool = RacingThreadPool()
    try:
        with (
            patch.object(
                qtw.QFileDialog,
                "getOpenFileName",
                return_value=(str(csv_path), "CSV Files (*.csv)"),
            ),
            patch.object(
                qtw.QFileDialog,
                "getSaveFileName",
                return_value=(str(database_path), "QCoDeS Database (*.db)"),
            ),
        ):
            assert harness.generate_test_database_from_csv()

        assert database_path.read_bytes() == b"concurrent owner"
        assert harness.errors[0][0] == "Test Database Generation Failed"
        assert "already exists" in harness.errors[0][2]
        assert not any(
            path.name.startswith(testdata_module._TEMPORARY_DATABASE_PREFIX)
            for path in tmp_path.iterdir()
        )
    finally:
        harness.deleteLater()


@pytest.fixture
def csv_folder_harness(tmp_path, monkeypatch):
    from qplot.configuration.config import config

    settings = tmp_path / "settings"
    monkeypatch.setattr(config, "default_path", str(settings))
    monkeypatch.setattr(config, "default_file", str(settings / "config.json"))
    harness = GuiHarness(tmp_path)
    harness.config = config()
    try:
        yield harness
    finally:
        harness.deleteLater()


@pytest.mark.parametrize("opened", [True, False])
def test_open_bundled_csv_folder_uses_installed_resource_directory(csv_folder_harness, opened):
    harness = csv_folder_harness
    expected = test_database_module.resources.files("qplot").joinpath("resources", "testdata")
    with patch.object(test_database_module.QDesktopServices, "openUrl", return_value=opened) as open_url:
        assert harness.open_bundled_test_database_csv_folder() is opened
    assert Path(open_url.call_args.args[0].toLocalFile()) == expected
    assert all((expected / name).is_file() for name in INSTRUCTION_FILE_NAMES)
    assert harness.config.get("file.last_testdata_csv_directory") == ""
    if opened:
        assert "Opened template folder" in harness.status_messages[-1][0]
        assert harness.errors == []
    else:
        assert harness.errors[-1][0] == "Could not open template folder"
        assert "Save bundled CSV templates…" in harness.errors[-1][1]


@pytest.mark.parametrize("action", ["select", "example", "collection"])
def test_csv_actions_remember_folder_across_sessions(csv_folder_harness, tmp_path, action):
    from qplot.configuration.config import config

    harness = csv_folder_harness
    selected = tmp_path / "chosen CSV folder"
    selected.mkdir()
    csv_path = selected / "example.csv"
    if action == "select":
        write_small_specification(csv_path)
        with (
            patch.object(qtw.QFileDialog, "getOpenFileName", return_value=(str(csv_path), "CSV Files (*.csv)")) as choose,
            patch.object(qtw.QFileDialog, "getSaveFileName", return_value=("", "")),
        ):
            assert not harness.generate_test_database_from_csv()
        assert choose.call_args.args[2] == str(tmp_path)
    elif action == "example":
        with (
            patch.object(qtw.QFileDialog, "getSaveFileName", return_value=(str(csv_path), "CSV Files (*.csv)")),
            patch.object(test_database_module, "reveal_file_in_file_manager", return_value=True),
        ):
            assert harness.create_test_database_csv()
    else:
        with (
            patch.object(qtw.QFileDialog, "getExistingDirectory", return_value=str(selected)),
            patch.object(test_database_module, "reveal_file_in_file_manager", return_value=True),
        ):
            assert harness.export_test_database_csv_collection()
    assert harness.config.get("file.last_testdata_csv_directory") == str(selected)
    # A new window/configuration must use the persisted directory for all CSV dialogs.
    harness.config = config()
    with patch.object(qtw.QFileDialog, "getOpenFileName", return_value=("", "")) as choose:
        assert not harness.generate_test_database_from_csv()
    assert choose.call_args.args[2] == str(selected)
    with patch.object(qtw.QFileDialog, "getSaveFileName", return_value=("", "")) as choose:
        assert not harness.create_test_database_csv()
    assert Path(choose.call_args.args[2]).parent == selected
    with patch.object(qtw.QFileDialog, "getExistingDirectory", return_value="") as choose:
        assert not harness.export_test_database_csv_collection()
    assert choose.call_args.args[2] == str(selected)
    assert harness.errors == []


def test_unavailable_csv_folder_falls_back_without_changing_database_folder(csv_folder_harness, tmp_path):
    harness = csv_folder_harness
    harness.config.update("file.last_testdata_csv_directory", str(tmp_path / "removed"))
    assert harness.test_database_csv_directory() == str(tmp_path)
    assert harness.database_open_directory() == str(tmp_path)
    assert harness.config.get("file.default_load_path") == ""


def test_csv_picker_cancellation_does_not_replace_remembered_folder(csv_folder_harness, tmp_path):
    harness = csv_folder_harness
    selected = tmp_path / "remembered"
    selected.mkdir()
    harness.config.update("file.last_testdata_csv_directory", str(selected))
    with patch.object(harness.config, "update") as update:
        with patch.object(qtw.QFileDialog, "getOpenFileName", return_value=("", "")):
            assert not harness.generate_test_database_from_csv()
        with patch.object(qtw.QFileDialog, "getExistingDirectory", return_value=""):
            assert not harness.export_test_database_csv_collection()
        update.assert_not_called()
    assert harness.config.get("file.last_testdata_csv_directory") == str(selected)
