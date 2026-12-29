"""Explicit synthetic-data actions, separate from ordinary database viewing.

The worker is the only GUI entry point to the synthetic database writer.
The mixin owns CSV selection, overwrite consent, worker startup and its outcome.
MainWindow also supplies DatabaseActionsMixin's reader gates, retirement and
recovery methods; those stay with the readers they protect. It supplies the
widgets, configuration, worker pool and error/status presentation as well.
"""

import os
import stat
import threading
from functools import partial
from importlib import resources
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw
from PyQt6.QtGui import QDesktopServices

from qplot.datahandling.cloud_files import (
    CLOUD_SYNC_TIMEOUT_KEY,
    DATABASE_CLOUD_SYNC_TIMEOUT_SECONDS,
    database_is_likely_cloud_placeholder,
    prefetch_database_file_with_timeout,
)
from qplot.datahandling.file_identity import (
    DatabaseInstance,
    canonical_database_path,
    database_instance,
    database_publication_guard_path,
    main_replacement_confirmed,
)
from qplot.datahandling.readonly import quarantine_wal_for_replaced_database
from qplot.diagnostics import log_exception
from qplot.testdata import (
    GenerationCancelled,
    GenerationDestinationState,
    example_csv_contents,
    generate_database,
    generation_destination_state,
    instruction_collection_contents,
)

from ._config_persistence import persist_config_value
from ._database_generation import DatabaseGeneration
from ._export_paths import (
    choose_export_path,
    prepare_export_destination,
    write_export_atomically,
)
from ._fenced_work import cancel_quietly, quietly
from ._file_manager import reveal_file_in_file_manager
from ._generation_dialog import GenerationProgress, GenerationReview

_TEST_DATABASE_READER_RELEASE_TIMEOUT_SECONDS = 10.0
LAST_TESTDATA_CSV_DIRECTORY_KEY = "file.last_testdata_csv_directory"


def _database_publication_is_guarded(database_path):
    """Fail closed if publication is in flight or its guard cannot be inspected."""
    try:
        database_publication_guard_path(database_path).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _write_export_bytes(filename, content):
    """Write one private staging file for the shared export transaction."""
    with open(filename, "wb") as output_file:
        output_file.write(content)
    return True


class TestDatabaseGenerationSignals(QtCore.QObject):
    """Signals emitted by background test-database generation."""

    status = QtCore.pyqtSignal(str)
    run_started = QtCore.pyqtSignal(str, int, int)
    finished = QtCore.pyqtSignal(str, object, object, bool)


class TestDatabaseGenerationWorker(QtCore.QRunnable):
    """Generate a test database without blocking the GUI thread."""

    def __init__(
        self,
        specifications,
        database_path,
        overwrite=False,
        *,
        confirmed_destination: GenerationDestinationState | None = None,
        read_services=(),
        cloud_sync_timeout=DATABASE_CLOUD_SYNC_TIMEOUT_SECONDS,
    ):
        super().__init__()
        self.signals = TestDatabaseGenerationSignals()
        self.specifications = list(specifications)
        self.database_path = str(database_path)
        # Direct worker callers grant overwrite permission at construction.
        # The GUI has already pinned its approval before asking the user.
        if overwrite and confirmed_destination is None:
            confirmed_destination = generation_destination_state(Path(self.database_path))
        self.confirmed_destination = confirmed_destination if overwrite else None
        self._read_services = tuple(read_services)
        self.cloud_sync_timeout = cloud_sync_timeout
        self._cancelled = threading.Event()
        self._publication_completed = threading.Event()

    @property
    def overwrite(self) -> bool:
        return self.confirmed_destination is not None

    def cancel(self):
        """Request cooperative cancellation and temporary-file cleanup."""
        self._cancelled.set()

    def run(self):
        error: Exception | None = None
        try:
            self._wait_for_read_services()
            confirmed = self._prefetch_existing_output()
            generate_database(
                self.specifications,
                self.database_path,
                overwrite=self.overwrite,
                confirmed_destination=confirmed,
                cancelled_callback=self._cancelled.is_set,
                publication_callback=self._publication_completed.set,
                run_started_callback=self.signals.run_started.emit,
            )
        except GenerationCancelled as err:
            error = err
        except Exception as err:
            error = err
            log_exception("Test database generation failed", err, __name__)

        try:
            self.signals.finished.emit(
                self.database_path,
                self.specifications,
                error,
                self._publication_completed.is_set(),
            )
        except RuntimeError as err:
            if "wrapped C/C++ object" not in str(err):
                raise

    def _prefetch_existing_output(self):
        """Materialise an online-only replacement target using read-only I/O."""
        if self._cancelled.is_set():
            raise GenerationCancelled("Test-database generation was cancelled")
        confirmed = self.confirmed_destination
        if confirmed is None or not database_is_likely_cloud_placeholder(
            self.database_path
        ):
            return confirmed
        path = Path(self.database_path)
        generation_destination_state(path, confirmed=confirmed)
        if not stat.S_ISREG(confirmed.mode):
            return confirmed  # The generator rejects special files without opening them.
        try:
            prefetch_database_file_with_timeout(
                self.database_path,
                timeout=self.cloud_sync_timeout,
                status_callback=self.signals.status.emit,
                cancelled_callback=self._cancelled.is_set,
            )
        except InterruptedError as error:
            raise GenerationCancelled(
                "Test-database generation was cancelled"
            ) from error
        after = generation_destination_state(path)
        # Hydration may change ctime and cloud flags, but must not silently
        # redirect overwrite consent to another file or another data version.
        if after is None or confirmed._replace(ctime_ns=after.ctime_ns) != after:
            raise RuntimeError(
                "The existing output database changed while downloading from cloud "
                "storage. No replacement was generated. Retry or choose another output path."
            )
        self.signals.status.emit(f"Generating test database {path.name}...")
        return after

    def _wait_for_read_services(self):
        """Release qPlot's old file handles before generating their replacement."""
        deadline = monotonic() + _TEST_DATABASE_READER_RELEASE_TIMEOUT_SECONDS
        for service in self._read_services:
            while True:
                if self._cancelled.is_set():
                    raise GenerationCancelled("Test-database generation was cancelled")
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        "qPlot's database reader did not finish closing before "
                        "test-database generation. The output database was not changed."
                    )
                if service.wait_closed(min(0.1, remaining)):
                    break


if TYPE_CHECKING:
    from ._database_actions import DatabaseActionsMixin

    class _SyntheticDatabaseBase(DatabaseActionsMixin):
        testDatabaseGenerationThreadPool: QtCore.QThreadPool
else:
    _SyntheticDatabaseBase = object


class SyntheticDatabaseActionsMixin(_SyntheticDatabaseBase):
    """User-requested synthetic generation composed into the main window."""

    database_generation: DatabaseGeneration
    _generation_progress: GenerationProgress | None = None

    def protected_generation_instances(self) -> tuple[DatabaseInstance, ...]:
        target = self.database_generation.target
        return () if target is None else (database_instance(target),)

    @QtCore.pyqtSlot()
    def open_bundled_test_database_csv_folder(self):
        """Open the installed CSV templates for inspection in the file manager."""
        try:
            templates = resources.files("qplot").joinpath("resources", "testdata")
            if not isinstance(templates, os.PathLike):
                raise FileNotFoundError(str(templates))
            directory = os.fspath(templates)
            if not os.path.isdir(directory):
                raise FileNotFoundError(directory)
            if not QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(directory)):
                raise OSError("The file manager could not open the bundled CSV folder.")
        except Exception as error:
            log_exception(
                "Opening bundled test-data CSV folder failed", error, __name__
            )
            self.show_error(
                "Could not open template folder",
                "Use Save bundled CSV templates… to copy the templates to a folder of your choice.",
                str(error),
            )
            return False
        self.show_status(f"Opened template folder: {directory}", 5000)
        return True

    def test_database_csv_directory(self):
        """Use the last CSV folder, falling back when it is no longer available."""
        config = getattr(self, "config", None)
        if config is not None:
            directory = config.get(LAST_TESTDATA_CSV_DIRECTORY_KEY)
            if directory and os.path.isdir(directory):
                return directory
        return self.database_open_directory()

    def _remember_test_database_csv_directory(self, directory):
        config = getattr(self, "config", None)
        if config is None:
            return
        directory = os.path.abspath(directory)
        if config.get(LAST_TESTDATA_CSV_DIRECTORY_KEY) != directory:
            persist_config_value(
                self,
                config,
                LAST_TESTDATA_CSV_DIRECTORY_KEY,
                directory,
                "the last test-data CSV folder",
            )

    @QtCore.pyqtSlot()
    def create_test_database_csv(self):
        """Create an example test-data CSV and open its folder."""
        suggested_path = os.path.join(
            self.test_database_csv_directory(),
            "qplot-test-runs.csv",
        )
        try:
            destination = choose_export_path(
                self,
                caption="Save example CSV template",
                suggested_path=suggested_path,
                name_filter="CSV Files (*.csv)",
                required_suffix=".csv",
                replace_title="Replace Example CSV?",
                file_description="example CSV file",
            )
            if destination is None:
                self.show_status("Example CSV creation cancelled.", 3000)
                return False
            write_export_atomically(
                destination,
                lambda temporary: _write_export_bytes(
                    temporary, example_csv_contents()
                ),
            )
        except Exception as err:
            log_exception("Example test-data CSV creation failed", err, __name__)
            self.show_error(
                "Example CSV Creation Failed",
                "Could not create the example test-database CSV.",
                str(err),
            )
            return False

        csv_path = destination.filename
        self._remember_test_database_csv_directory(os.path.dirname(csv_path))
        opened = reveal_file_in_file_manager(csv_path)
        if not opened:
            self.show_error(
                "Open CSV Folder Failed",
                "The example CSV was created, but its folder could not be opened.",
                csv_path,
            )
            return True

        self.show_status(f"Created example CSV and opened its folder: {csv_path}", 5000)
        return True

    @QtCore.pyqtSlot()
    def export_test_database_csv_collection(self):
        """Export the installed cumulative CSV collection and open its folder."""
        directory = qtw.QFileDialog.getExistingDirectory(
            self,
            "Save bundled CSV templates",
            self.test_database_csv_directory(),
        )
        if not directory:
            self.show_status("CSV collection export cancelled.", 3000)
            return False

        directory = os.path.abspath(directory)
        try:
            collection = instruction_collection_contents()
            destinations = tuple(
                prepare_export_destination(
                    self,
                    os.path.join(directory, filename),
                )
                for filename, _content in collection
            )
            for destination, (_filename, content) in zip(
                destinations,
                collection,
                strict=True,
            ):
                write_export_atomically(
                    destination,
                    partial(_write_export_bytes, content=content),
                )
            output_paths = tuple(
                Path(destination.filename) for destination in destinations
            )
        except Exception as err:
            log_exception("Test-data CSV collection export failed", err, __name__)
            self.show_error(
                "CSV Collection Export Failed",
                "Could not export the test-database CSV collection.",
                str(err),
            )
            return False

        self._remember_test_database_csv_directory(directory)
        opened = reveal_file_in_file_manager(output_paths[0])
        if not opened:
            self.show_error(
                "Open CSV Folder Failed",
                "The CSV collection was exported, but its folder could not be opened.",
                directory,
            )
            return True

        self.show_status(
            f"Exported {len(output_paths)} instruction CSV files and opened their "
            f"folder: {directory}",
            5000,
        )
        return True

    @QtCore.pyqtSlot()
    def generate_test_database_from_csv(self):
        """Choose a CSV and generate its QCoDeS database in the background."""
        reason = self._database_generation_block_reason()
        if reason:
            self.show_status(reason, 5000)
            return False

        review = GenerationReview(self)
        try:
            if review.exec() != qtw.QDialog.DialogCode.Accepted:
                self.show_status("Test database generation cancelled.", 3000)
                return False
            specifications = review.specifications
            database_path = review.database_path
            confirmed_destination = review.confirmed_destination
        finally:
            review.deleteLater()
        if self._database_generation_block_reason():
            self.show_status("The database view changed. Review generation again after loading finishes.", 5000)
            return False

        token = self.database_generation.begin(database_path)
        try:
            self._start_test_database_generation(
                specifications, database_path, confirmed_destination, token
            )
        except Exception as error:
            worker = self.database_generation.worker
            completion = self.database_generation.take_start_failure(token)
            if completion is None:
                return False
            cancel_quietly(worker, "Generation startup cancellation failed", __name__)
            log_exception("Test database generation could not start", error, __name__)
            self._complete_test_database_generation(
                completion, worker, database_path, specifications, error, False,
            )
            return False
        return True

    def _start_test_database_generation(self, specifications, database_path, confirmed_destination, token):
        """Release matching readers and hand generation to the worker pool."""
        current_database = self.fileTextbox.text()
        resolved_path = canonical_database_path(database_path)
        if current_database and canonical_database_path(current_database) == resolved_path:
            # Capture the accepted instance before releasing its readers. Only
            # the terminal callback may confirm replacement and quarantine.
            self._prepare_test_database_replacement(database_path)
        read_services = tuple(
            service for service in self.reader_retirement.services
            if service.database_instance.resolved_path == resolved_path
        )
        self.sync_database_actions()
        if not self.database_generation.is_current(token):
            return
        worker = TestDatabaseGenerationWorker(
            specifications,
            database_path,
            overwrite=confirmed_destination is not None,
            confirmed_destination=confirmed_destination,
            read_services=read_services,
            cloud_sync_timeout=(
                self.config.get(CLOUD_SYNC_TIMEOUT_KEY)
                if getattr(self, "config", None) is not None
                else DATABASE_CLOUD_SYNC_TIMEOUT_SECONDS
            ),
        )
        if not self.database_generation.is_current(token):
            worker.cancel()
            return
        self.database_generation.attach(worker)
        worker.signals.status.connect(self.test_database_generation_status)
        worker.signals.run_started.connect(self.test_database_generation_run_started)
        worker.signals.finished.connect(self.test_database_generation_finished)
        self.show_status(
            f"Generating test database {os.path.basename(database_path)}...",
            0,
        )
        if self.database_generation.worker is not worker:
            return
        previous = self._generation_progress
        if previous is not None:
            previous.close()
        if self.database_generation.worker is not worker:
            return
        progress = GenerationProgress(self, database_path, worker)
        self._generation_progress = progress

        def dismissed():
            if self._generation_progress is progress:
                self._generation_progress = None

        progress.finished.connect(dismissed)
        progress.show()
        if self.database_generation.worker is worker:
            self.testDatabaseGenerationThreadPool.start(worker)

    def _report_generation_status(self, message: str) -> GenerationProgress | None:
        worker = self.database_generation.worker
        if worker is None or self.sender() is not worker.signals:
            return None
        self.show_status(message, 0)
        progress = self._generation_progress
        if (
            self.database_generation.worker is worker and progress is not None
            and progress.worker is worker and progress.dismiss.isEnabled()
        ):
            progress.status.setText(message)
            return progress
        return None

    @QtCore.pyqtSlot(str)
    def test_database_generation_status(self, message):
        self._report_generation_status(message)

    @QtCore.pyqtSlot(str, int, int)
    def test_database_generation_run_started(self, message, run_number, total_runs):
        progress = self._report_generation_status(message)
        if progress is not None:
            progress.bar.setRange(0, total_runs)
            unit = "run" if total_runs == 1 else "runs"
            progress.bar.setFormat(f"%v of %m {unit} complete")
            progress.bar.setValue(run_number - 1)

    def shutdown_test_database_generation(self) -> None:
        """Invalidate generation even when the worker cannot accept cancellation."""
        try:
            self.database_generation.shutdown()
        finally:
            progress = self._generation_progress
            if progress is not None and progress.worker is not None:
                progress.finish("Generation cancelled.", False)
                progress.close()

    @QtCore.pyqtSlot(str, object, object, bool)
    def test_database_generation_finished(
        self,
        database_path,
        specifications,
        error,
        publication_completed,
    ):
        """Accept only the attached worker's own terminal signal."""
        worker = self.database_generation.worker
        token = self.database_generation.take_result(database_path, self.sender())
        if token is not None:
            self._complete_test_database_generation(
                token, worker, database_path, specifications, error, publication_completed,
            )

    def _complete_test_database_generation(
        self, token, worker, database_path, specifications, error, publication_completed,
    ):
        job = self.database_generation
        if not job.is_current(token):
            return
        quietly(
            partial(self._report_generation_outcome, token, worker, database_path, specifications, error),
            "Generation result feedback failed", __name__,
        )
        # Feedback can close the application or start loading another database.
        if not job.is_current(token):
            return
        view = job.replacement
        current = self.fileTextbox.text()
        current_matches = bool(
            current and canonical_database_path(current) == canonical_database_path(database_path)
        )
        replaced = error is None or publication_completed or (
            view is not None and main_replacement_confirmed(view.original_instance, database_instance(database_path))
        )
        guarded = _database_publication_is_guarded(database_path)
        if replaced and (view is not None or current_matches):
            quarantine_wal_for_replaced_database(database_path)
        job.finish(token, replaced=replaced, guarded=guarded)
        if view is not None:
            self._resume_test_database_generation_recovery()
        elif guarded or not current_matches or self._database_load_active:
            self.sync_database_actions()
        elif replaced:
            self._reload_replaced_database(database_path)
        else:
            self.load_file(database_path, force=True)

    def _report_generation_outcome(self, token, worker, database_path, specifications, error):
        cancelled = isinstance(error, GenerationCancelled)
        progress = self._generation_progress
        if worker is not None and progress is not None and progress.worker is worker:
            outcome = "Database ready."
            if cancelled:
                outcome = "Generation cancelled."
            elif error is not None:
                outcome = "Database generation failed."
            quietly(
                partial(progress.finish, outcome, error is None),
                "Generation progress update failed", __name__,
            )
        if not self.database_generation.is_current(token):
            return

        if cancelled:
            self.show_status("Test database generation cancelled.", 3000)
        elif error is not None:
            self.show_error(
                "Test Database Generation Failed",
                "Could not generate the test database.",
                str(error),
            )
        else:
            run_count = len(specifications)
            point_count = sum(
                specification.point_count for specification in specifications
            )
            run_word = "run" if run_count == 1 else "runs"
            self.show_status(
                f"Generated {os.path.basename(database_path)} with {run_count} "
                f"{run_word} and {point_count} points.",
                7000,
            )
