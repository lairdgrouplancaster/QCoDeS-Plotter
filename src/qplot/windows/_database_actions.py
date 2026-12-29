from __future__ import annotations

import os
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import monotonic, perf_counter
from typing import TYPE_CHECKING

from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw
from PyQt6.QtGui import QDesktopServices
from qcodes.dataset.sqlite.database import get_DB_location

from qplot.datahandling.database import (
    DatabaseInfoWorker,
    DatabaseRefreshWorker,
    RunIdentityChangedError,
)
from qplot.datahandling.file_identity import (
    DatabaseInstance,
    advance_database_observation,
    database_instance,
    database_instances_differ,
    database_observation_invalidated,
    logical_database_path,
)
from qplot.datahandling.readonly import (
    DatabaseInstanceChangedError,
    UnverifiableDatabaseWalError,
    quarantine_wal_for_replaced_database,
    set_qcodes_database_location,
    snapshot_may_be_incomplete,
)
from qplot.datahandling.run_metadata import logical_point_count
from qplot.datahandling.trusted_live_service import (
    SNAPSHOT_FALLBACK_MODE,
    TRUSTED_LIVE_MODE,
    TrustedReadSessionFailedError,
    trusted_reader_unavailable,
)
from qplot.diagnostics import log_event, log_exception
from qplot.windows._database_detail_state import detail_controller

from ._auto_plot import cancel_auto_plot, enqueue_auto_plot, update_auto_plot
from ._config_persistence import persist_config_value
from ._database_generation import DatabaseGeneration, Recovery, ReleasedDatabase
from ._database_load_controller import DatabaseLoadController
from ._database_load_publication import DatabaseLoadPublication
from ._database_load_state import DatabaseLoadSession, DatabaseViewSnapshot
from ._database_load_ui import DatabaseLoadUi
from ._database_refresh_controller import (
    DatabaseRefreshController,
    RefreshPublicationAborted,
    RefreshSession,
    RunMetadata,
    RunStatuses,
)
from ._database_refresh_ui import DatabaseRefreshUi, refresh_reader
from ._export_sources import database_observations
from ._fenced_work import run_startup
from ._reader_retirement import ReaderRetirement
from ._run_selection import MAX_SELECTION_RESTORE_ATTEMPTS, RunSelection
from ._signal_blocking import blocked_signals
from ._small_dialogs import (
    close_default,
    copy_to_clipboard,
    dialog_layout,
    equal_button_widths,
    resize_dialog,
)
from ._widgets.details_tables import (
    CopyableTableWidget,
    format_value,
)

if TYPE_CHECKING:
    from qplot.datahandling.database import DatabaseLoadWorker
    from qplot.datahandling.trusted_live_service import TrustedLiveReadService

DEFAULT_LOAD_PATH_KEY = "file.default_load_path"
RECENT_FILE_PATHS_KEY = "file.recent_file_paths"


@dataclass(frozen=True)
class _SelectedRunState:
    """Generation and cached metadata captured before selection callbacks."""

    generation: int
    run_id: int
    guid: str
    instance: DatabaseInstance | None
    metadata: dict[str, object]

    def current(self, selection: RunSelection) -> bool:
        return (
            selection.is_current(self.generation)
            and selection.guid == self.guid
            and selection.run_id == self.run_id
        )


def _database_paths_equal(first, second):
    """Compare database paths using the platform's logical path spelling."""
    if not first or not second:
        return False
    try:
        return logical_database_path(first) == logical_database_path(second)
    except (TypeError, ValueError, OSError):
        return False


def _recent_database_labels(paths: list[str]) -> list[str]:
    """Use the shortest distinguishing suffix without changing the selected paths."""
    parts = [Path(path).parts for path in paths]
    # Path equality can conflate distinct Windows recent-file keys. Compare
    # spellings as in recent_database_paths, allowing for equivalent glyphs
    # when choosing how many parent folders to show.
    keys = [tuple(os.path.normcase(part) for part in entry) for entry in parts]
    display = [
        tuple(os.path.normcase(unicodedata.normalize("NFC", part)) for part in entry)
        for entry in parts
    ]
    labels = []
    for i, entry in enumerate(parts):
        depth = 1
        twins = []
        for j, other in enumerate(parts):
            if i == j:
                continue
            left, right = display[i], display[j]
            if left == right:
                # No extra folder can separate canonically equivalent full
                # paths. Find the differing spelling and show its code points.
                twins.append(other)
                left, right = keys[i], keys[j]
            while depth < len(entry) and left[-depth:] == right[-depth:]:
                depth += 1
        suffix = list(entry[-depth:])
        for k in range(-depth, 0):
            if any(entry[k] != other[k] for other in twins):
                suffix[k] = "".join(c if c.isascii() else f"{c} [U+{ord(c):04X}]" for c in entry[k])
        labels.append(str(Path(*suffix)))
    return labels


class DatabaseInfoDialog(qtw.QDialog):
    """
    Copyable table dialog for current database diagnostics.

    """

    def __init__(self, rows, parent=None):
        super().__init__(parent)
        technical = {
            "Folder", "File size", "Last modified", "SQLite allocated size",
            "Database schema version", "SQLite application_id", "Tables", "Latest run GUID",
        }
        rows = [(format_value(label), format_value(value)) for label, value in rows]
        summary = [row for row in rows if row[0] not in technical]
        summary_order = {"Database": 0, "Experiments": 1, "Runs": 2, "Access mode": 3, "Path": 5}
        summary.sort(key=lambda row: summary_order.get(row[0], 4))
        self._rows = summary + [row for row in rows if row[0] in technical]
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setObjectName("databaseInfoDialog")
        self.setWindowTitle("Database information")
        layout = dialog_layout(self)

        self.table = CopyableTableWidget(self)
        self.table.setObjectName("databaseInfoTable")
        self.table.setAccessibleName("Database information")
        self._setup_table()
        layout.addWidget(self.table, 1)
        if len(self._rows) > len(summary):
            details = qtw.QCheckBox("Show storage and SQLite details", self)

            def set_details(visible):
                for index in range(len(summary), len(self._rows)):
                    self.table.setRowHidden(index, not visible)

            details.toggled.connect(set_details)
            set_details(False)
            layout.addWidget(details)

        buttons = qtw.QDialogButtonBox(qtw.QDialogButtonBox.StandardButton.Close, self)
        copy_button = buttons.addButton(
            "Copy full report",
            qtw.QDialogButtonBox.ButtonRole.ActionRole,
        )
        assert copy_button is not None
        self.copyButton = copy_button
        self.copyButton.setObjectName("databaseInfoCopyButton")
        self.copyButton.clicked.connect(self.copyAll)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        close = buttons.button(qtw.QDialogButtonBox.StandardButton.Close)
        assert close is not None
        equal_button_widths(self.copyButton, close)
        close_default(buttons)
        resize_dialog(self, 720, 360)


    def _setup_table(self):
        self.table.setColumnCount(2)
        self.table.setHorizontalHeaderLabels(["Field", "Value"])
        vertical = self.table.verticalHeader()
        assert vertical is not None
        vertical.hide()
        vertical.setSectionResizeMode(
            qtw.QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(qtw.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(qtw.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(qtw.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setTextElideMode(QtCore.Qt.TextElideMode.ElideRight)
        self.table.setWordWrap(False)
        self.table.setRowCount(len(self._rows))

        for row, (label, value) in enumerate(self._rows):
            self.table.setItem(row, 0, self._table_item(label))
            self.table.setItem(row, 1, self._table_item(value))

        header = self.table.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(0, qtw.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, qtw.QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(False)


    def _table_item(self, value):
        item = qtw.QTableWidgetItem(value)
        item.setToolTip(value)
        return item


    def copyAll(self):
        copy_to_clipboard(_database_info_rows_clipboard_text(self._rows))


def _database_info_rows_clipboard_text(rows):
    return "\n".join("\t".join(row) for row in rows)


if TYPE_CHECKING:
    from ._run_controls import RunControlsMixin
    from ._status import RecentDatabaseNotice
    from ._trusted_derived_qt import TrustedDerivedQtBridge

    # MainWindow supplies the controls and Qt window. Keep runtime composition
    # in main.py so the actions can also be tested without constructing widgets.
    class _DatabaseActionsBase(RunControlsMixin):
        databaseDetailThreadPool: QtCore.QThreadPool
        databaseLoadThreadPool: QtCore.QThreadPool
        databaseRefreshThreadPool: QtCore.QThreadPool
        recentDatabaseNotice: RecentDatabaseNotice
        _trusted_derived_bridge: TrustedDerivedQtBridge
        _session_recent_database_paths: list[str] | None

        @property
        def _shutdown_started(self) -> bool: ...
        @property
        def _shutdown_ready(self) -> bool: ...
        def close_plot_windows(self, *, confirm: bool, status: bool) -> bool: ...
else:
    _DatabaseActionsBase = object


class DatabaseActionsMixin(_DatabaseActionsBase):
    """
    Database loading, refresh, recent-file, and database-status actions.

    The mixin expects the owning window to provide the widgets and state created
    by MainWindow, plus show_status(), show_error(), and openPlot().
    """

    localLastFile: str | None = None
    _database_loader: DatabaseLoadController
    _restoring_selected_run_publication = False
    database_generation: DatabaseGeneration
    _loaded_database_instance: DatabaseInstance | None = None

    def protected_view_instances(self) -> tuple[DatabaseInstance, ...]:
        observations = database_observations(
            self._loaded_database_instance, self._database_info_instance, self._database_info_worker,
            self._trusted_read_service, *self.reader_retirement.services,
            path=self.fileTextbox.text(),
        )
        replacement = self.database_generation.replacement
        if replacement is not None:
            observations += database_observations(
                replacement.original_instance, path=replacement.database_path,
            )
        return observations

    def _init_database_loader(self) -> None:
        self.database_generation = DatabaseGeneration()
        self._database_loader = DatabaseLoadController(
            DatabaseLoadUi(self),
            observe_instance=lambda path: database_instance(path),
            schedule=lambda callback: QtCore.QTimer.singleShot(0, callback),
        )

    # Read-only observations for the neighbouring refresh, export and selection
    # components. Pending ownership and all mutations belong to the controller.
    @property
    def database_load_generation(self) -> int:
        return self._database_loader.generation

    @property
    def _database_load_active(self) -> bool:
        return self._database_loader.active

    @property
    def _database_load_state(self) -> DatabaseLoadSession | None:
        return self._database_loader.session

    @property
    def _database_load_worker(self) -> DatabaseLoadWorker | None:
        return self._database_loader.worker

    @property
    def load_publication_cancelled(self) -> bool:
        return self._database_loader.publication_cancelled

    @property
    def _database_load_publication_active(self) -> bool:
        return self._database_loader.publication_active

    @property
    def _pending_trusted_read_services(self) -> Mapping[int, TrustedLiveReadService]:
        return self._database_loader.pending_services

    _database_refresher: DatabaseRefreshController

    def _init_database_refresher(self) -> None:
        ui = DatabaseRefreshUi(self)
        self._database_refresher = DatabaseRefreshController(
            ui, schedule=ui.schedule,
        )

    @property
    def _database_refresh_generation(self) -> int:
        return self._database_refresher.generation

    @property
    def _database_refresh_active(self) -> bool:
        return self._database_refresher.active

    @property
    def _database_refresh_worker(self) -> DatabaseRefreshWorker | None:
        return self._database_refresher.worker

    @property
    def _database_refresh_pending(self) -> bool:
        return self._database_refresher.pending

    @property
    def _database_refresh_instance(self) -> DatabaseInstance | None:
        return self._database_refresher.instance

    @property
    def _database_refresh_staged_new_runs(self):
        return self._database_refresher.staged_runs

    @property
    def _database_refresh_publication_active(self) -> bool:
        return self._database_refresher.publication_active

    _database_info_worker: DatabaseInfoWorker | None = None
    _database_info_instance: DatabaseInstance | None = None
    _database_info_dialog: DatabaseInfoDialog | None = None
    _database_info_generation: int = 0

    reader_retirement: ReaderRetirement
    _trusted_read_service: TrustedLiveReadService | None = None
    _database_access_mode: str | None = None
    _database_fallback_reason: str | None = None

    @property
    def database_info_active(self) -> bool:
        return self._database_info_worker is not None

    @property
    def committed_reader(self) -> TrustedLiveReadService | None:
        return self._trusted_read_service

    def database_read_services(self) -> set[TrustedLiveReadService]:
        """All brokers still owned by the view, a load or displaced plots."""
        services = set(self.reader_retirement.services)
        if self._trusted_read_service is not None:
            services.add(self._trusted_read_service)
        services.update(self._database_loader.pending_services.values())
        return services

    def retire_database_reader(self, service: TrustedLiveReadService | None, *, force: bool = False) -> None:
        if service is not None and (force or service is not self._trusted_read_service):
            self.reader_retirement.retire(service, force=force)

    def _detach_database_reader(self) -> TrustedLiveReadService | None:
        active = self._trusted_read_service
        self._trusted_read_service = None
        self._database_access_mode = None
        self._database_fallback_reason = None
        return active

    def retire_database_readers(self) -> None:
        """Transfer every reader before surfacing any close failures."""
        active = self._detach_database_reader()
        pending = self._database_loader.take_pending_services()
        failures = []
        for service in {active, *pending, *self.reader_retirement.services}:
            try:
                self.retire_database_reader(service, force=True)
            except BaseException as error:
                failures.append(error)
        if failures:
            raise BaseExceptionGroup("Database reader retirement failed", failures)

    @property
    def trusted_live(self) -> bool:
        return self._database_access_mode == TRUSTED_LIVE_MODE

    def active_trusted_service_for_instance(
        self, instance: DatabaseInstance | None = None,
    ) -> TrustedLiveReadService | None:
        if not self.trusted_live:
            return None
        service = self._trusted_read_service
        if service is None or trusted_reader_unavailable(service):
            return None
        if instance is None:
            instance = self._loaded_database_instance
        if not isinstance(instance, DatabaseInstance):
            return None
        try:
            service_instance = service.database_instance
        except Exception:
            return None
        # Stage 3 reports its accepted source before SQLite opens it. The exact
        # permitted ``-shm`` may therefore appear after this observation, so a
        # service-to-UI comparison can bind only the main database instance.
        if database_instances_differ(service_instance, instance):
            return None
        return service


    def _advance_loaded_database_sidecar_baseline(self, current_instance):
        """Retain compatible sidecars so a later swap cannot look like creation.

        The first WAL/SHM observation after acceptance is allowed, but it must
        immediately become part of the controller's accepted baseline.  Every
        later guard can then distinguish another legitimate addition from the
        removal or replacement of a sidecar already observed for this view.
        """
        loaded_instance = self._loaded_database_instance
        if not isinstance(loaded_instance, DatabaseInstance) or not isinstance(
                current_instance,
                DatabaseInstance,
                ):
            return False
        next_instance = advance_database_observation(loaded_instance, current_instance)
        if next_instance is None:
            return False
        if next_instance is not loaded_instance:
            self._loaded_database_instance = next_instance
        return True


    @property
    def _database_publication_active(self) -> bool:
        return self._database_load_publication_active or self._database_refresh_publication_active

    def _database_generation_transaction_blocks_path(self, database_path=None) -> bool:
        """Publication blocks every path. Generation reserves its output and released view."""
        if self._database_publication_active:
            return True
        return self.database_generation.reserved and self.database_generation.blocks(
            self.fileTextbox.text() if database_path is None else database_path,
        )

    def database_generation_read_allowed(
        self, database_path: str | None = None, *, operation: str = "accessing the database", notify: bool = True,
    ) -> bool:
        """Central gate for actions that could acquire a database consumer."""
        if self._shutdown_started or self._shutdown_ready:
            return False
        if not self._database_generation_transaction_blocks_path(database_path):
            return True
        if notify:
            reason = ("the current database view to finish loading" if self._database_publication_active
                      else "test-database generation to finish")
            self.show_status(f"Wait for {reason} before {operation}.", 5000)
        return False

    def _database_generation_block_reason(self) -> str | None:
        """Use the same decision for enabling, starting and confirming generation."""
        if self._database_publication_active:
            return "Wait for the current database view to finish loading before generating a test database."
        if self.database_generation.active:
            return "A test database is already being generated."
        if (
            self._shutdown_started or self._shutdown_ready
            or self._database_load_active or self.database_generation.replacement is not None
        ):
            return "Wait for the current database recovery to finish."
        return None

    def run_action_allowed(
            self, database_path: str | None = None, *,
            operation: str = "using run data", notify: bool = True,
            ) -> bool:
        """Admission for user actions, including shortcuts and deferred work."""
        if self._database_load_active:
            if notify:
                self.show_status(f"Wait for database loading to finish before {operation}.", 5000)
            return False
        return self.database_generation_read_allowed(database_path, operation=operation, notify=notify)


    def sync_database_actions(self) -> None:
        """Keep read-producing controls aligned with the path transaction."""
        self.apply_database_availability(
            reads_enabled=self.run_action_allowed(notify=False),
            generation_enabled=self._database_generation_block_reason() is None,
        )

    def _resume_test_database_generation_recovery(self, ended: DatabaseLoadSession | None = None) -> bool:
        """Only the released view may resume after an unrelated load ends."""
        if self.database_generation.replacement is None or self._shutdown_started or self._shutdown_ready:
            return False
        view = self.database_generation.recovery(self.fileTextbox.text(), loading=self._database_load_active)
        if view is None:
            self.sync_database_actions()
            return False
        if ended is not None and ended.generation_recovery:
            # A cancelled or failed recovery must not recursively restart itself.
            self._clear_database_view()
            return False
        if view.outcome is Recovery.REPLACEMENT:
            return self._reload_replaced_database(view.database_path, generation_recovery=True)
        return self.load_file(view.database_path, force=True, generation_recovery=True)

    def load_startup_database(self):
        """
        Load the highest-priority available startup database.

        An explicit path is always attempted so invalid command-line paths keep
        their visible error. Missing saved paths fall back to QCoDeS' current
        database when it exists.

        """
        startup_database_path = getattr(self, "startup_database_path", None)
        if startup_database_path:
            return self.load_database_path(startup_database_path)

        recent_files = self.config.get(RECENT_FILE_PATHS_KEY)
        if recent_files:
            recent_file = os.path.abspath(recent_files[0])
            if os.path.isfile(recent_file):
                return self.load_database_path(recent_file)

        qcodes_database = get_DB_location()
        if qcodes_database and os.path.isfile(qcodes_database):
            return self.load_database_path(qcodes_database)

        return False


    @QtCore.pyqtSlot()
    def open_database_location(self):
        """
        Opens the current database folder in the system file browser.

        """
        database_path = self.fileTextbox.text()
        if not database_path:
            self.show_status("No database is loaded.", 5000)
            return

        folder = os.path.dirname(database_path)
        if not os.path.isdir(folder):
            self.show_error(
                "Database Location Not Found",
                "The current database folder could not be found.",
                database_path,
            )
            return

        opened = QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(folder))
        if opened:
            self.show_status(f"Opened database folder: {folder}", 5000)
        else:
            self.show_error(
                "Open Folder Failed",
                "The database folder could not be opened.",
                folder,
            )


    @QtCore.pyqtSlot()
    def copy_database_path(self):
        """
        Copies the full current database path to the clipboard.

        """
        database_path = self.fileTextbox.text()
        if not database_path:
            self.show_status("No database path to copy.", 3000)
            return

        copy_to_clipboard(database_path)
        self.show_status("Copied database path.", 3000)


    def _clear_snapshot_setpoint_summary_cache(self):
        """Discard summaries captured from the previously accepted source."""

        cache = getattr(self, "_snapshot_setpoint_summary_cache", None)
        if isinstance(cache, dict):
            cache.clear()


    def close_database(self, status=True):
        """
        Clears the current database from the main window state.

        """
        from ._export_tasks import cancel_owner_exports
        from ._statistics_task import cancel_statistics

        cancel_statistics(self)
        cancel_owner_exports(self)
        cancel_auto_plot(self)
        self._database_loader.invalidate()
        derived_bridge = getattr(self, "_trusted_derived_bridge", None)
        if derived_bridge is not None:
            derived_bridge.clear_database()
        self._cancel_database_detail_load()
        self._cancel_database_refresh()
        self.run_selection.invalidate_publication()
        self._cancel_database_info()
        self._release_database_view(status=status)


    def finish_database_shutdown(self) -> None:
        """Release the view after the coordinator has cancelled and fenced every owner."""
        if not self._shutdown_started:
            raise RuntimeError("Database shutdown requires a confirmed close.")
        self._release_database_view(status=False)


    def _release_database_view(self, *, status: bool) -> None:
        try:
            self.retire_database_readers()
        finally:
            try:
                # Release the selected reference while the registry still
                # recognises any shared dataset, including one awaiting eviction.
                self._clear_database_view()
            finally:
                self.dataset_holder.close_all()
        if status:
            self.show_status("Database closed.", 3000)

    def _clear_database_view(self) -> None:
        """Forget the released view without touching plots from other sources."""
        self._loaded_database_instance = None
        self.database_generation.close_view()
        self._set_database_load_controls_enabled(True)
        self._hide_database_load_panel()

        apply_refresh_interval = getattr(self, "_apply_refresh_interval", None)
        if callable(apply_refresh_interval):
            apply_refresh_interval(self._main_refresh_interval())
        else:
            self.monitor.stop()
        self.fileTextbox.setText("")
        self.run_idBox.setText("")
        self.measurementBox.setText("*")
        self.run_selection.clear()
        self.localLastFile = None

        with blocked_signals(self.RunList):
            self.RunList.clearSelection()
            self.RunList.clear()
        self.RunList.scrollToTop()

        self.infoBox.clear()
        self._clear_snapshot_setpoint_summary_cache()
        clear_database_cache = getattr(self.infoBox, "clear_database_cache", None)
        if callable(clear_database_cache):
            clear_database_cache()
        self.infoBox.preview.set_database_runs("", {})
        self.infoBox.scrollToTop()
        self.sync_database_actions()
        self._sync_empty_state()


    @QtCore.pyqtSlot()
    def show_database_info(self):
        """
        Shows a diagnostic report for the current database.

        """
        database_path = self.fileTextbox.text()
        if not database_path:
            self.show_status("No database is loaded.", 5000)
            return
        if not self.run_action_allowed(database_path, operation="showing database information"):
            return
        if self.reload_if_database_instance_changed(database_path):
            return

        if self.database_info_active:
            self.show_status("Database information is already loading.", 3000)
            return

        instance = self._loaded_database_instance
        trusted_service = self.active_trusted_service_for_instance(instance)
        if (
                self.trusted_live
                and trusted_service is None
                ):
            self.show_error(
                "Database Information Failed",
                "Could not read database information.",
                "The trusted reader session is unavailable. Reload the database.",
            )
            return

        self._database_info_generation += 1
        worker = DatabaseInfoWorker(
            self._database_info_generation,
            database_path,
            expected_database_instance=instance,
            deadline=monotonic() + 10.0,
            trusted_service=trusted_service,
        )
        self._database_info_worker = worker
        self._database_info_instance = worker.database_instance

        def abandon() -> None:
            if self._database_info_worker is worker:
                self._cancel_database_info()

        run_startup(
            (
                lambda: worker.signals.finished.connect(self.database_info_finished),
                lambda: self.show_status("Reading database information...", 0),
                lambda: self.databaseDetailThreadPool.start(worker),
            ),
            current=lambda: self._database_info_worker is worker,
            abandon=abandon,
            failed=lambda error: self.show_error(
                "Database Information Failed", "Could not read database information.", str(error),
            ),
        )


    def _cancel_database_info(self):
        dialog = self._database_info_dialog
        worker = self._database_info_worker
        self._database_info_generation += 1
        self._database_info_dialog = None
        self._database_info_worker = None
        self._database_info_instance = None
        try:
            if dialog is not None:
                dialog.close()
        finally:
            if worker is not None:
                worker.cancel()


    @QtCore.pyqtSlot(int, str, object, object)
    def database_info_finished(self, generation, database_path, rows, error):
        if generation != self._database_info_generation:
            return
        instance = self._database_info_instance
        self._database_info_worker = None
        self._database_info_instance = None
        if (
                not _database_paths_equal(database_path, self.fileTextbox.text())
                or not self.run_action_allowed(database_path, notify=False)
                or self.reload_if_worker_database_instance_changed(database_path, instance)
                ):
            return
        if error is not None:
            log_exception("Database information failed", error, __name__)
            self.show_error(
                "Database Information Failed",
                "Could not read database information.",
                str(error),
            )
            return

        self.show_status("Database information loaded.", 3000)
        previous = self._database_info_dialog
        if previous is not None:
            previous.close()
        mode = self.replacement_warning() + "Protected snapshot"
        if self.trusted_live:
            reader = self.committed_reader
            mode = ("Trusted reader (manual refresh only)"
                    if reader is not None and reader.monitoring_issue else "Trusted live reader")
        dialog = DatabaseInfoDialog([*rows, ("Access mode", mode)], parent=self)
        self._database_info_dialog = dialog
        dialog.finished.connect(lambda: setattr(self, "_database_info_dialog", None))
        dialog.copyButton.clicked.connect(
            lambda: self.show_status("Copied database information.", 3000)
            )
        dialog.show()


    @QtCore.pyqtSlot()
    def refreshMain(self, automatic=False, *, retry_preview=False):
        """
        On self.monitor timer or force refresh, check for new runs in Database

        """
        if automatic and self._loaded_database_instance is None:
            # The automatic path is silent: its lifecycle guard has already
            # invalidated this timer, so do not turn a stale queued timeout
            # into repeated "Load a database" status messages.
            apply_refresh_interval = getattr(self, "_apply_refresh_interval", None)
            if callable(apply_refresh_interval):
                apply_refresh_interval(self._main_refresh_interval())
            return

        # Coalesced ticks also come through here after a nested dialog.
        if automatic and refresh_reader(self)[1]:
            self._apply_refresh_interval(self._main_refresh_interval())
            return

        if not self.fileTextbox.text():
            self.show_status("Load a database before refreshing.", 5000)
            return

        database_path = self.fileTextbox.text()
        if not self.run_action_allowed(database_path, operation="refreshing it"):
            return

        if self.reload_if_database_instance_changed(database_path):
            return

        current_instance = database_instance(database_path)
        self._database_refresher.start(database_path, current_instance, automatic=automatic)
        if retry_preview and self._database_access_mode == SNAPSHOT_FALLBACK_MODE:
            self.infoBox.preview.retry_failed_current_preview()


    @QtCore.pyqtSlot(int, str, object)
    def database_refresh_new_runs_ready(
        self, generation, database_path, new_runs, source_worker=None,
    ):
        self._database_refresher.publish_page(generation, database_path, new_runs, source_worker)

    def publish_database_refresh_page(
        self, session: RefreshSession, new_runs: RunMetadata, publication_is_current: Callable[[], bool],
    ) -> None:
        """Apply a basic-row transaction inside the controller's publication gate."""
        publication_source_changed = False
        # The worker adopts additions before emitting a page and waits for
        # acknowledgement. Freeze that observation across all GUI callbacks.
        refresh_instance = session.publication_instance
        database_path = session.path
        publication_baseline_instance = self._loaded_database_instance
        def publication_source_is_current():
            """Perform the final source check inside RunList's rollback scope."""

            nonlocal publication_source_changed
            if not publication_is_current():
                return False
            current_instance = database_instance(database_path)
            if (
                    database_observation_invalidated(
                        refresh_instance,
                        current_instance,
                    )
                    or database_observation_invalidated(
                        publication_baseline_instance,
                        current_instance,
                    )
                    ):
                publication_source_changed = True
                return False
            if not self._advance_loaded_database_sidecar_baseline(current_instance):
                publication_source_changed = True
                return False
            return True

        if not publication_is_current():
            raise RefreshPublicationAborted("The trusted refresh ended before publication.")
        if not _database_paths_equal(database_path, self.fileTextbox.text()):
            raise RefreshPublicationAborted(
                "The selected database changed before refresh publication."
            )
        if self.reload_if_worker_database_instance_changed(
                database_path,
                refresh_instance,
                ):
            raise RefreshPublicationAborted(
                "The database instance changed before refresh publication."
            )
        # The preflight may legitimately bind a newly appeared WAL/SHM.
        # Freeze that promoted observation for the nested-event commit
        # guard so removal/replacement cannot look like another addition.
        publication_baseline_instance = self._loaded_database_instance
        published = self._apply_basic_new_runs(
            new_runs or {},
            continue_loading=publication_is_current,
            commit_check=publication_source_is_current,
        )
        if published is False:
            if publication_source_changed:
                raise DatabaseInstanceChangedError(
                    "The database changed during trusted refresh publication."
                )
            raise RefreshPublicationAborted(
                "Trusted refresh basic-row publication was invalidated."
            )
        sync_empty_state = getattr(self, "_sync_empty_state", None)
        if callable(sync_empty_state):
            sync_empty_state()

    def reconcile_refresh_selection(self, accepted_selected_guid: str) -> None:
        selected_items = getattr(self.RunList, "selectedItems", None)
        if callable(selected_items):
            items = selected_items()
            selected_guid = ""
            if len(items) == 1:
                selected_guid = str(
                    getattr(items[0], "guid", "") or ""
                )
            if selected_guid != accepted_selected_guid:
                if selected_guid:
                    update_selected = getattr(self, "updateSelected", None)
                    if callable(update_selected):
                        update_selected(selected_guid)
                else:
                    clear_selection = getattr(
                        self,
                        "clear_non_single_run_selection",
                        None,
                    )
                    if callable(clear_selection):
                        clear_selection()


    @QtCore.pyqtSlot(int, str, object, object, object)
    def database_refresh_finished(
        self, generation, database_path, new_runs, statuses, error, source_worker=None,
    ):
        self._database_refresher.finish(
            generation, database_path, new_runs, statuses, error, source_worker,
        )

    def complete_database_refresh(
        self, session: RefreshSession, new_runs: RunMetadata, statuses: RunStatuses,
        error: object, is_current: Callable[[], bool],
    ) -> None:
        database_path = session.path
        if self._database_generation_transaction_blocks_path(database_path):
            self._cancel_database_refresh()
            return

        if not _database_paths_equal(database_path, self.fileTextbox.text()):
            return
        if isinstance(error, DatabaseInstanceChangedError):
            self._cancel_database_refresh()
            self._reload_replaced_database(database_path)
            return
        refresh_instance = session.publication_instance
        current_instance = database_instance(database_path)
        loaded_instance = self._loaded_database_instance
        if (
                database_observation_invalidated(
                    refresh_instance,
                    current_instance,
                )
                or database_observation_invalidated(
                    loaded_instance,
                    current_instance,
                )
                ):
            self._reload_replaced_database(database_path)
            return
        self._advance_loaded_database_sidecar_baseline(current_instance)
        if not is_current():
            return
        if isinstance(error, RunIdentityChangedError):
            # The file itself is continuous. Rebuild by GUID without treating
            # an ordinary QCoDeS edit as replacement of the main database.
            self.load_file(database_path, force=True)
            return
        if error is not None:
            log_exception("Main-window refresh failed", error, __name__)
            _, issue = refresh_reader(self, automatic=session.automatic)
            if issue or (session.automatic and isinstance(error, UnverifiableDatabaseWalError)):
                self.pause_automatic_refresh()
            if isinstance(error, UnverifiableDatabaseWalError):
                self.show_error(
                    "Unverifiable Database WAL",
                    "qPlot cannot verify this database's WAL. Close every "
                    "owning QCoDeS/SQLite connection cleanly, or checkpoint "
                    "with the owning writer, then refresh.",
                    str(error),
                    )
                return
            # A trusted page has already advanced maxRunId. A retry after a
            # later status failure cannot rediscover those published runs.
            if (session.staged_runs and session.publication_error is None
                    and self.trusted_live
                    and self.autoPlotBox.isChecked()):
                enqueue_auto_plot(self, [run["guid"] for run in session.staged_runs.values()])
            if issue and session.automatic and isinstance(error, TrustedReadSessionFailedError):
                # Another operation reported the original failure. This tick
                # was waiting behind it, or lost the race to submit.
                return
            self.show_error(
                "Refresh Failed",
                "Could not refresh the run list.",
                issue or str(error),
                )
            return

        if not is_current():
            return
        self._apply_database_refresh_result(
            new_runs, statuses, is_current=is_current,
            unchanged_bootstrap_source=getattr(session.worker, "unchanged_bootstrap_source", False) is True,
        )
        if not is_current():
            return
        if self.reload_if_worker_database_instance_changed(
                database_path,
                refresh_instance,
                discard_stale_publication=True,
                ):
            return


    def replacement_warning(self) -> str:
        instance = self._loaded_database_instance
        if (instance is not None and self._database_access_mode == SNAPSHOT_FALLBACK_MODE
                and snapshot_may_be_incomplete(instance)):
            return "Replacement view may be incomplete. Unverified WAL data excluded. "
        return ""

    def _apply_database_refresh_result(
        self, new_runs, statuses, *, is_current: Callable[[], bool], unchanged_bootstrap_source=False,
    ):
        if self._database_generation_transaction_blocks_path():
            return
        updated_runs = self.RunList.checkWatching(statuses) or {}
        unchanged_completed_run = None
        update_runs = getattr(self.RunList, "updateRuns", None)
        run_id_for_guid = getattr(self.RunList, "run_id_for_guid", None)
        if callable(update_runs) and callable(run_id_for_guid):
            updated_guids = {
                str(metadata.get("guid"))
                for metadata in updated_runs.values()
                if metadata.get("guid")
            }
            remaining_statuses = {}
            for guid, status in (statuses or {}).items():
                if not status or str(guid) in updated_guids:
                    continue
                run_id = run_id_for_guid(guid)
                if run_id is None:
                    continue
                metadata = dict(status)
                metadata.setdefault("guid", str(guid))
                remaining_statuses[run_id] = metadata
                # Watched runs were handled above, including any that finished
                # after the header was read. Only the extra completed selection
                # can receive cheap field enrichment without a source change.
                if (unchanged_bootstrap_source and metadata.get("is_completed")
                        and guid == self.run_selection.guid):
                    unchanged_completed_run = run_id
            updated_runs.update(update_runs(remaining_statuses))
        if updated_runs:
            if self.trusted_live:
                bridge = getattr(self, "_trusted_derived_bridge", None)
                changed = tuple(run_id for run_id in updated_runs if run_id != unchanged_completed_run)
                if bridge is not None and changed:
                    bridge.source_changed(changed)
            else:
                self.infoBox.preview.add_runs(updated_runs)
                prioritize_previews = getattr(self, "_prioritize_preview_runs", None)
                if callable(prioritize_previews):
                    prioritize_previews()
            self._refresh_selected_run_details(updated_runs, live_only=True)

        if not is_current():
            return
        if new_runs and not self._apply_basic_new_runs(new_runs, continue_loading=is_current):
            return

        update_auto_plot(self, updated_runs)
        if not is_current():
            return
        self._sync_empty_state()
        if not is_current():
            return
        checked_at = datetime.now().astimezone().strftime("%H:%M:%S")
        status_prefix = self.replacement_warning() + f"Last checked {checked_at} · "
        if not new_runs:
            if self.RunList.topLevelItemCount() == 0:
                self.show_status(status_prefix + self._empty_database_refresh_status(), 3000)
            else:
                self.show_status(status_prefix + "No new runs", 3000)
            return

        count = len(new_runs)
        noun = "run" if count == 1 else "runs"
        self.show_status(status_prefix + f"Found {count} new {noun}", 5000)

        if is_current() and self.autoPlotBox.isChecked():
            enqueue_auto_plot(self, [run["guid"] for run in new_runs.values()])


    def _apply_basic_new_runs(
            self,
            new_runs,
            *,
            continue_loading: Callable[[], bool],
            commit_check: Callable[[], bool] | None = None,
            ):
        """Add bounded basic rows immediately, then queue their metadata work."""
        if not new_runs:
            return True
        all_run_metadata = getattr(self.RunList, "all_run_metadata", None)
        existing = all_run_metadata() if callable(all_run_metadata) else {}

        def run_key(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return str(value)

        existing_ids = {run_key(run_id) for run_id in existing}
        existing_guids = {
            str(metadata.get("guid"))
            for metadata in existing.values()
            if metadata.get("guid")
        }
        additions = {
            run_id: metadata
            for run_id, metadata in new_runs.items()
            if (
                run_key(run_id) not in existing_ids
                and str(metadata.get("guid") or "") not in existing_guids
            )
        }
        if not additions:
            return True
        # RunList owns the cursor as part of its row transaction. In particular
        # a stale callback must never restore the previous cursor after clear().
        published = self.RunList.addRuns(
            additions, continue_loading=continue_loading, commit_check=commit_check,
        )
        if not published or not continue_loading():
            return False
        if self.trusted_live:
            bridge = getattr(self, "_trusted_derived_bridge", None)
            if bridge is not None:
                bridge.reconcile_runs(self.RunList.all_run_metadata())
        else:
            self.infoBox.preview.add_runs(additions)
            if not continue_loading():
                return False
            prioritize_previews = getattr(self, "_prioritize_preview_runs", None)
            if callable(prioritize_previews):
                prioritize_previews()
            if not continue_loading():
                return False
            self._restart_database_detail_load_for_current_runs(continue_loading)
        return continue_loading()


    def _restart_database_detail_load_for_current_runs(self, is_current: Callable[[], bool]):
        database_path = self.fileTextbox.text()
        if not database_path:
            return
        runs = self.RunList.all_run_metadata()
        self._cancel_database_detail_load()
        if is_current():
            self._start_database_detail_load(database_path, runs)


    def _cancel_database_refresh(self):
        self._database_refresher.invalidate()


    def _reload_replaced_database(
            self,
            database_path,
            *,
            generation_recovery=False,
            load_started_at=None,
            ):
        """Invalidate one replaced database instance and force a safe reload."""
        if not generation_recovery:
            return self.load_file(
                database_path,
                load_started_at,
                force=True,
                replacement=True,
            )
        return self.load_file(
            database_path,
            load_started_at,
            force=True,
            replacement=True,
            generation_recovery=True,
        )


    def reload_if_database_instance_changed(
        self, database_path: str, *, discard_stale_publication: bool = False,
    ) -> bool:
        """Start replacement reload before any action reads a changed source."""

        if self._database_generation_transaction_blocks_path(database_path):
            if discard_stale_publication:
                self._discard_stale_worker_publication()
            return True

        loaded_instance = self._loaded_database_instance
        current_instance = database_instance(database_path)
        changed = database_observation_invalidated(
            loaded_instance, current_instance,
        )
        if not changed:
            if loaded_instance is not None:
                self._advance_loaded_database_sidecar_baseline(current_instance)
            return False
        if discard_stale_publication:
            self._discard_stale_worker_publication()
        self._reload_replaced_database(database_path)
        return True


    def reload_if_worker_database_instance_changed(
        self, database_path: str, expected_instance: DatabaseInstance | None, *,
        discard_stale_publication: bool = False,
    ) -> bool:
        """Reject a metadata callback not bound to the accepted DB instance."""
        if not isinstance(expected_instance, DatabaseInstance):
            return self.reload_if_database_instance_changed(
                database_path,
                discard_stale_publication=discard_stale_publication,
            )

        current_instance = database_instance(expected_instance.logical_path)
        loaded_instance = self._loaded_database_instance
        if (
                database_observation_invalidated(
                    expected_instance,
                    current_instance,
                )
                or (
                    isinstance(loaded_instance, DatabaseInstance)
                    and database_observation_invalidated(
                        loaded_instance,
                        current_instance,
                    )
                )
                ):
            if discard_stale_publication:
                self._discard_stale_worker_publication()
            self._reload_replaced_database(database_path)
            return True
        self._advance_loaded_database_sidecar_baseline(current_instance)
        return False


    def _discard_stale_worker_publication(self):
        """Fail closed after a widget mutation races source replacement.

        Replacement reload owns worker cancellation, session retirement, and
        generation changes.  This local step only removes the callback's
        visible model before that reload is requested, so it cannot leave a
        mixed-source view when reload startup is asynchronous or overridden.
        """
        with blocked_signals(self.run_idBox, self.RunList):
            self._prepare_database_load_ui("", update_path=False)
            self.infoBox.preview.set_database_runs("", {})

        sync_empty_state = getattr(self, "_sync_empty_state", None)
        if callable(sync_empty_state):
            sync_empty_state()


    @QtCore.pyqtSlot()
    def getfile(self):
        """
        Handles event for load action in file menu to load new database.

        """
        filename = qtw.QFileDialog.getOpenFileName(
            self,
            "Open QCoDeS database",
            self.database_open_directory(),
            "QCoDeS databases (*.db)",
        )[0]

        if os.path.isfile(filename):
            self.load_database_path(filename)
        else:
            self.show_status("Database load cancelled.", 3000)


    def database_open_directory(self):
        """
        Returns the directory the database-open dialog should start in.

        """
        current_database = self.fileTextbox.text()
        if current_database:
            current_directory = os.path.dirname(os.path.abspath(current_database))
            if os.path.isdir(current_directory):
                return current_directory

        default_load_path = self.config.get(DEFAULT_LOAD_PATH_KEY)

        if os.path.isdir(default_load_path):
            return default_load_path

        return os.getcwd()


    @QtCore.pyqtSlot()
    def change_default_file(self):
        """
        Chooses the default database-open location.

        """
        if os.path.isdir(self.config.get(DEFAULT_LOAD_PATH_KEY)):
            openDir = self.config.get(DEFAULT_LOAD_PATH_KEY)
        else:
            openDir = os.getcwd()

        foldername = qtw.QFileDialog.getExistingDirectory(
            self,
            "Select Folder",
            openDir,
        )

        if os.path.isdir(foldername):
            if persist_config_value(
                    self,
                    self.config,
                    DEFAULT_LOAD_PATH_KEY,
                    foldername,
                    "the default database folder",
                    ):
                self.show_status(f"Default load folder set to {foldername}", 5000)
                return True
            return False
        else:
            self.show_status("Default load folder unchanged.", 3000)
            return False


    @QtCore.pyqtSlot(str)
    def load_database_path(self, filename):
        """
        Load a database path chosen from the file dialog or dropped by the user.

        """
        load_started_at = perf_counter()
        log_event("Database load requested: %s", filename, logger_name=__name__)

        if not self.database_generation_read_allowed(
                filename,
                operation="reloading that path",
                ):
            return False

        if not os.path.isfile(filename):
            self.show_error(
                "Database Load Failed",
                "The selected database file could not be found.",
                str(filename),
            )
            return False

        abspath = os.path.abspath(filename)
        if not abspath.lower().endswith(".db"):
            self.show_error(
                "Database Load Failed",
                "qPlot can only load QCoDeS .db database files.",
                abspath,
            )
            return False

        # An explicit reopen must discard a persistent SQLite page cache.
        # Keep the existing view until its replacement has been accepted.
        loaded = self._loaded_database_instance
        reopen = (self.trusted_live and loaded is not None
                  and loaded.logical_path == logical_database_path(abspath))
        return self.load_file(abspath, load_started_at, force=reopen)


    def recent_database_paths(self):
        """
        Returns recent database paths, newest first.

        """
        paths = self._session_recent_database_paths
        if paths is None:
            paths = self.config.get(RECENT_FILE_PATHS_KEY)

        deduped = []
        seen = set()
        for path in paths:
            abspath = os.path.abspath(path)
            key = os.path.normcase(abspath)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(abspath)

        return deduped[:10]


    def remember_loaded_database(self, filename):
        """
        Keep the session's recent databases available even when saving fails.

        """
        abspath = os.path.abspath(filename)
        current_paths = list(self.config.get(RECENT_FILE_PATHS_KEY))

        paths = [path for path in self.recent_database_paths() if not _database_paths_equal(path, abspath)]
        paths.insert(0, abspath)
        paths = paths[:10]

        if current_paths == paths and self._session_recent_database_paths is None:
            return True

        try:
            if current_paths != paths:
                self.config.update(RECENT_FILE_PATHS_KEY, paths)
        except Exception as error:
            if self._session_recent_database_paths is None:
                log_exception("Saving recent databases failed", error, __name__)
            self._session_recent_database_paths = paths
            self.recentDatabaseNotice.report_failure(self.config.default_file, error)
            self.refresh_recent_database_menu()
            return False

        self._session_recent_database_paths = None
        self.recentDatabaseNotice.clear()
        self.refresh_recent_database_menu()
        return True


    def refresh_recent_database_menu(self):
        """
        Rebuilds the File -> Recent databases menu.

        """
        if not hasattr(self, "recentDatabaseMenu"):
            return

        self.recentDatabaseMenu.clear()
        paths = self.recent_database_paths()
        self.recentDatabaseMenu.setEnabled(bool(paths))

        if not paths:
            empty_action = QtGui.QAction("No recent databases", self.recentDatabaseMenu)
            empty_action.setEnabled(False)
            self.recentDatabaseMenu.addAction(empty_action)
            return

        labels = _recent_database_labels(paths)
        for index, (path, suffix) in enumerate(zip(paths, labels, strict=True), start=1):
            label = f"{index}. {suffix}"
            action = QtGui.QAction(label.replace("&", "&&"), self.recentDatabaseMenu)
            action.setToolTip(path)
            action.setStatusTip(path)
            # A disconnected drive may return. load_database_path checks
            # availability when selected, without probing every recent path.
            action.triggered.connect(
                lambda _, filename=path: self.load_database_path(filename)
            )
            self.recentDatabaseMenu.addAction(action)


    def load_file(
            self,
            abspath,
            load_started_at=None,
            *,
            force=False,
            replacement=False,
            generation_recovery=False,
            ):
        """
        Updates the database for RunList display and loading datasets.

        """
        if load_started_at is None:
            load_started_at = perf_counter()
        log_event("Loading database file: %s", abspath, logger_name=__name__)

        if generation_recovery:
            if (
                self._database_publication_active or self._shutdown_started or self._shutdown_ready
                or not self.database_generation.permits_recovery(abspath)
            ):
                return False
        elif not self.database_generation_read_allowed(abspath, operation="reloading that path"):
            return False
        if self._database_load_active:
            self.show_status("Wait for the current database load to finish.", 5000)
            return False

        qcodes_database = get_DB_location()
        displayed_database = self.fileTextbox.text()
        same_loaded_database = bool(
            qcodes_database
            and displayed_database
            and logical_database_path(abspath)
            == logical_database_path(qcodes_database)
            == logical_database_path(displayed_database)
        )
        current_instance = database_instance(abspath)
        current_identity = current_instance.identity
        loaded_instance = self._loaded_database_instance
        if current_identity is None and os.path.isfile(abspath):
            if same_loaded_database and loaded_instance is not None:
                self._prepare_replaced_database_reload(abspath)
                self._loaded_database_instance = None
            if generation_recovery:
                self._clear_database_view()
            self.show_error(
                "Database Identity Unavailable",
                "qPlot cannot safely monitor this database for replacement.",
                (
                    "The filesystem did not provide a stable file identity. "
                    "The database was not loaded because qPlot cannot safely "
                    "distinguish normal live writes from a replaced file."
                ),
            )
            return False
        replacement = bool(
            replacement
            or (
                same_loaded_database
                and database_observation_invalidated(
                    loaded_instance,
                    current_instance,
                )
                )
            )
        if same_loaded_database and not replacement:
            self._advance_loaded_database_sidecar_baseline(current_instance)

        if (
                same_loaded_database
                and not replacement
                and not force
                and loaded_instance is not None
                and loaded_instance.identity is not None
                and current_identity == loaded_instance.identity
                and (
                    self._database_access_mode
                    != TRUSTED_LIVE_MODE
                    or self.active_trusted_service_for_instance(current_instance)
                    is not None
                )
                ):
            if self.trusted_live:
                service = self.active_trusted_service_for_instance(current_instance)
                bridge = getattr(self, "_trusted_derived_bridge", None)
                refresh = getattr(bridge, "refresh_active_database", None)
                refreshed = bool(
                    service is not None
                    and callable(refresh)
                    and refresh(
                        self._loaded_database_instance,
                        self.RunList.all_run_metadata(),
                        service,
                    )
                )
                if not refreshed and bridge is not None:
                    generation = self.database_load_generation
                    QtCore.QTimer.singleShot(
                        0,
                        lambda: self._start_trusted_derived_bridge(
                            generation,
                            abspath,
                        ),
                    )
            elif not self.infoBox.preview.has_database(abspath):
                self.infoBox.preview.set_database_runs(
                    abspath,
                    self.RunList.all_run_metadata(),
                )
            elapsed = perf_counter() - load_started_at
            self.show_status(self.replacement_warning() + f"Database is already loaded ({elapsed:.2f} s).", 3000)
            self.remember_loaded_database(abspath)
            return True

        from ._export_tasks import cancel_owner_exports
        from ._statistics_task import cancel_statistics

        cancel_statistics(self)
        cancel_owner_exports(self)
        self._cancel_database_refresh()
        self._cancel_database_info()
        # A retry for a pending source must leave the committed view intact.
        if replacement and same_loaded_database:
            self._prepare_replaced_database_reload(abspath)

        if replacement:
            load_message = (
                f"Database was replaced; reloading {os.path.basename(abspath)}..."
            )
        else:
            load_message = f"Loading database {os.path.basename(abspath)}..."

        session = DatabaseLoadSession(
            abspath=abspath,
            load_started_at=load_started_at,
            reload_same_path=force or same_loaded_database,
            load_instance=current_instance,
            replacement_reload=replacement,
            generation_recovery=generation_recovery,
        )
        if self._shutdown_started or self._shutdown_ready:
            return False
        return self._database_loader.start(session, load_message)


    def _prepare_test_database_replacement(self, abspath) -> ReleasedDatabase:
        """Capture and release a loaded source before tentative publication."""
        selected_dataset = self.run_selection.dataset
        selected_guid = self.run_selection.guid
        if selected_guid is None:
            selected_guid = getattr(selected_dataset, "guid", None)
        if selected_guid is None:
            selected_items = getattr(self.RunList, "selectedItems", None)
            if callable(selected_items):
                items = selected_items()
                if len(items) == 1:
                    selected_guid = getattr(items[0], "guid", None)

        current_tab_index = getattr(self.infoBox, "currentIndex", None)
        loaded_instance = self._loaded_database_instance
        if (
                not isinstance(loaded_instance, DatabaseInstance)
                or loaded_instance.logical_path != logical_database_path(abspath)
                ):
            loaded_instance = database_instance(abspath)

        state = ReleasedDatabase(
            database_path=str(abspath),
            original_instance=loaded_instance,
            selected_guid=selected_guid,
            selected_run_id=self.run_selection.run_id,
            run_id_text=self.run_idBox.text(),
            measurement_text=self.measurementBox.text(),
            details_tab_index=(
                int(current_tab_index()) if callable(current_tab_index) else None
            ),
        )
        self.database_generation.release(state)
        self._release_database_runtime_state(abspath)
        self.sync_database_actions()
        return state


    def _prepare_replaced_database_reload(self, abspath):
        """Quarantine and discard objects after replacement is confirmed."""
        quarantine_wal_for_replaced_database(abspath, previous=self._loaded_database_instance)
        self._release_database_runtime_state(abspath)


    def _release_database_runtime_state(self, abspath):
        """Release database consumers without asserting that publication won."""
        old_instance = self._loaded_database_instance
        derived_bridge = getattr(self, "_trusted_derived_bridge", None)
        if derived_bridge is not None:
            derived_bridge.clear_database()
        self.pause_automatic_refresh()
        # Once consumers have been released, this is no longer a committed
        # source even though the path remains displayed while replacement
        # loading is in progress.
        self._loaded_database_instance = None
        self._cancel_database_refresh()
        self._cancel_database_detail_load()
        self.run_selection.invalidate_publication()
        self._cancel_database_info()
        self.retire_database_reader(self._detach_database_reader(), force=True)

        # Releasing an individual plot cancels its own worker, including
        # retained secondary sources. Global plot cancellation is for shutdown.
        cancel_auto_plot(self)
        self._invalidate_database_runtime_state(old_instance or abspath)

        with blocked_signals(self.run_idBox, self.RunList):
            self._prepare_database_load_ui(abspath)
            self.infoBox.preview.set_database_runs(abspath, {})
        self._sync_empty_state()


    def _prepare_database_load_ui(
            self,
            abspath,
            *,
            release_selected=True,
            clear_details=True,
            update_path=True,
            ):
        """
        Replaces the main-window state with a successfully loaded database.

        """
        self.run_idBox.setText("")
        self.measurementBox.setText("*")
        if release_selected:
            self.run_selection.clear()
        else:
            self.run_selection.forget_run_identity()

        self.RunList.clearSelection()
        self.RunList.clear()
        self.RunList.scrollToTop()

        if clear_details:
            self.infoBox.clear()
            self._clear_snapshot_setpoint_summary_cache()
            clear_database_cache = getattr(self.infoBox, "clear_database_cache", None)
            if callable(clear_database_cache):
                clear_database_cache()
            self.infoBox.scrollToTop()

        if update_path:
            if self.fileTextbox.text() and self.fileTextbox.text() != self.localLastFile:
                self.localLastFile = self.fileTextbox.text()

            self.fileTextbox.setText(abspath)


    def _capture_database_load_publication(self) -> DatabaseViewSnapshot:
        """Capture the committed view while a pending database is staged."""
        return DatabaseViewSnapshot(
            database_path=self.fileTextbox.text(),
            runs=dict(self.RunList.all_run_metadata()),
            run_id_text=self.run_idBox.text(),
            measurement_text=self.measurementBox.text(),
            selection=self.run_selection.snapshot(),
            table_selection=self.RunList.table_selection(),
            local_last_file=self.localLastFile,
            preview_path=self.infoBox.preview.database_path,
            trusted_service=self._trusted_read_service,
            access_mode=self._database_access_mode,
            fallback_reason=self._database_fallback_reason,
            database_instance=self._loaded_database_instance,
            qcodes_database=get_DB_location(),
        )


    def _commit_database_load_view(
            self, snapshot: DatabaseViewSnapshot, abspath, runs, new_service, access_mode,
            fallback_reason, staged_instance,
            ):
        """Publish the staged view without yielding to Qt events."""
        set_qcodes_database_location(abspath)
        self._trusted_read_service = new_service
        self._database_access_mode = access_mode
        self._database_fallback_reason = fallback_reason
        # A WAL/SHM that appeared while B was staged is compatible,
        # but it is now an accepted identity that later guards must
        # retain in order to detect replacement or ABA.
        self._loaded_database_instance = staged_instance
        prior_path = snapshot.database_path
        if prior_path and prior_path != self.localLastFile:
            self.localLastFile = prior_path
        self.fileTextbox.setText(abspath)
        if access_mode == TRUSTED_LIVE_MODE:
            self.infoBox.preview.set_database_runs("", {})
            show_run_preview_placeholders = getattr(
                self.RunList,
                "show_run_preview_placeholders",
                None,
            )
            if callable(show_run_preview_placeholders):
                show_run_preview_placeholders()
        else:
            self.infoBox.preview.set_database_runs(abspath, runs)
        self.infoBox.clear()
        self._clear_snapshot_setpoint_summary_cache()
        clear_database_cache = getattr(
            self.infoBox,
            "clear_database_cache",
            None,
        )
        if callable(clear_database_cache):
            clear_database_cache()
        self.infoBox.scrollToTop()
        self.run_selection.release_dataset()


    def _restore_database_load_publication(
            self,
            snapshot: DatabaseViewSnapshot,
            *,
            continue_loading: Callable[[], bool],
            ) -> bool:
        """Restore A after B fails before its publication transaction commits."""
        if not continue_loading():
            return False
        self._trusted_read_service = snapshot.trusted_service
        self._database_access_mode = snapshot.access_mode
        self._database_fallback_reason = snapshot.fallback_reason
        self._loaded_database_instance = snapshot.database_instance
        self.run_selection.restore(snapshot.selection)
        self.localLastFile = snapshot.local_last_file
        self.run_idBox.setText(snapshot.run_id_text)
        self.measurementBox.setText(snapshot.measurement_text)
        self.RunList.clearSelection()
        self.RunList.clear()
        restored = self.RunList.addRuns(
            snapshot.runs,
            continue_loading=continue_loading,
        )
        if restored is False or not continue_loading():
            return False
        self.RunList.restore_table_selection(snapshot.table_selection)
        if not continue_loading():
            return False
        self.fileTextbox.setText(snapshot.database_path)
        self.infoBox.preview.set_database_runs(
            snapshot.preview_path,
            snapshot.runs,
        )
        set_qcodes_database_location(snapshot.qcodes_database)
        return True


    def _set_database_load_controls_enabled(self, enabled):
        """
        Enables or disables controls that start overlapping database actions.

        """
        for attr in (
            "loadDatabaseButton",
            "openDatabaseFolderButton",
        ):
            widget = getattr(self, attr, None)
            if widget is not None:
                widget.setEnabled(enabled)
        self.sync_database_actions()


    def _show_database_load_panel(self, message):
        """
        Shows the inline database-load progress panel.

        """
        if hasattr(self, "databaseLoadLabel"):
            self.databaseLoadLabel.setText(message)
            self.databaseLoadLabel.setToolTip(message)
        if hasattr(self, "databaseLoadFrame"):
            self.databaseLoadFrame.setVisible(True)
        self.show_status(message, 0)


    def _hide_database_load_panel(self):
        """
        Hides the inline database-load progress panel.

        """
        if hasattr(self, "databaseLoadLabel"):
            self.databaseLoadLabel.setText("")
            self.databaseLoadLabel.setToolTip("")
        if hasattr(self, "databaseLoadFrame"):
            self.databaseLoadFrame.setVisible(False)


    @QtCore.pyqtSlot()
    def cancel_database_load(self):
        """Cancel pending work while preserving the committed database view."""
        self._database_loader.cancel()


    @QtCore.pyqtSlot(int, str)
    def database_load_status(self, generation, message):
        """Deliver worker progress to the controller on the GUI thread."""
        self._database_loader.progress(generation, message)


    @QtCore.pyqtSlot(int, str, object, object)
    def database_load_finished(self, generation, abspath, runs, error, load_worker=None):
        """Deliver worker completion to the controller on the GUI thread."""
        self._database_loader.finish(generation, abspath, runs, error, load_worker)


    def _recover_database_load_publication(self, publication: DatabaseLoadPublication) -> bool:
        """Report or retry a failed publication after its gates have been released."""
        state = publication.session
        abspath = state.abspath
        load_started_at = state.load_started_at
        publication_snapshot = publication.snapshot
        derived_bridge = getattr(self, "_trusted_derived_bridge", None)

        if publication.aborted:
            if publication.rollback_error is not None:
                closed_generation = self.database_load_generation
                log_exception(
                    "Database view rollback failed",
                    publication.rollback_error,
                    __name__,
                )
                self.show_error(
                    "Database Recovery Failed",
                    "qPlot closed the database view because its previous "
                    "state could not be restored safely.",
                    str(publication.rollback_error),
                )
                if publication.rollback_source_changed:
                    rollback_path = publication_snapshot.database_path
                    self._database_loader.queue_retry(
                        DatabaseLoadSession(
                            abspath=rollback_path,
                            load_instance=(publication_snapshot.database_instance
                                           or database_instance(rollback_path)),
                            load_started_at=load_started_at,
                        ),
                        after=closed_generation,
                        message="Previously displayed database changed; retrying...",
                    )
            return False

        if publication.restored:
            if derived_bridge is not None:
                derived_bridge.resume_publications()
            rollback_path = publication_snapshot.database_path
            rollback_runs = publication_snapshot.runs
            if rollback_path and publication.generation == self.database_load_generation:
                self._start_database_detail_load(rollback_path, rollback_runs)
                # resume_publications already rendered the restored selection.
                # Recheck the source after callbacks without reselecting the row
                # and releasing the dataset just restored by rollback.
                if (
                    publication_snapshot.access_mode == TRUSTED_LIVE_MODE
                    and publication_snapshot.selection.guid
                    and publication.generation == self.database_load_generation
                    and _database_paths_equal(rollback_path, self.fileTextbox.text())
                ):
                    self.reload_if_worker_database_instance_changed(
                        rollback_path, publication_snapshot.database_instance,
                        discard_stale_publication=True,
                    )

            if publication.error is None:
                # A user cancellation rolled back a staged model. Both the
                # publication and signal gates have now been released.
                if publication.generation == self.database_load_generation:
                    self._database_loader.host.load_cancelled(state)
                return False

        if publication.error is not None:
            if publication.source_changed:
                self._database_loader.queue_retry(state, after=publication.generation)
                return False
            log_exception(
                "Database view publication failed",
                publication.error,
                __name__,
            )
            self.show_error(
                "Database Load Failed",
                f"Could not publish database {abspath}.",
                str(publication.error),
            )
            self._resume_test_database_generation_recovery(state)
            apply_refresh_interval = getattr(self, "_apply_refresh_interval", None)
            if callable(apply_refresh_interval):
                apply_refresh_interval(self._current_refresh_interval())
            return False

        if publication.cleanup_error is not None:
            log_exception("Previous database cleanup failed", publication.cleanup_error, __name__)
            self.show_error("Database Cleanup Failed", "The new database was loaded, but cleanup failed.",
                            str(publication.cleanup_error))
        return self.database_load_generation == publication.generation


    def _loaded_view_is_current(self, generation: int, path: str, mode: str) -> bool:
        """Status, selection and timer callbacks may close or replace the accepted view."""
        return (
            generation == self.database_load_generation
            and mode == self._database_access_mode
            and self._loaded_database_instance is not None
            and _database_paths_equal(path, self.fileTextbox.text())
            and self.run_action_allowed(path, notify=False)
        )

    def _complete_database_load_publication(self, publication: DatabaseLoadPublication):
        """Revalidate the committed source, then resume selection and progressive work."""
        state = publication.session
        abspath = state.abspath
        load_started_at = state.load_started_at
        generation = publication.generation
        runs = publication.runs
        access_mode = publication.access_mode
        accepted_instance = publication.accepted_instance
        publication_snapshot = publication.snapshot
        derived_bridge = publication.derived_bridge
        final_instance = database_instance(abspath)
        if database_observation_invalidated(publication.staged_instance, final_instance):
            self._reload_replaced_database(
                abspath,
                generation_recovery=bool(state.generation_recovery),
            )
            return
        self._advance_loaded_database_sidecar_baseline(final_instance)

        if state.reload_same_path and not state.replacement_reload:
            self._invalidate_database_runtime_state(publication_snapshot.database_instance or abspath)
        recovered = self.database_generation.committed(abspath, accepted_instance)

        def current() -> bool:
            return self._loaded_view_is_current(generation, abspath, access_mode)

        self.sync_database_actions()
        if not current():
            return
        if recovered is not None:
            self._restore_test_database_replacement_selection(recovered)
        else:
            self.select_default_run()
        if not current():
            return
        prioritize_previews = getattr(self, "_prioritize_preview_runs", None)
        if (
                access_mode != TRUSTED_LIVE_MODE
                and callable(prioritize_previews)
                ):
            prioritize_previews()
        self._sync_empty_state()
        apply_refresh_interval = getattr(self, "_apply_refresh_interval", None)
        if callable(apply_refresh_interval):
            apply_refresh_interval(self._current_refresh_interval())

        if not current():
            return
        elapsed = perf_counter() - load_started_at
        self.remember_loaded_database(abspath)
        run_count = self.RunList.topLevelItemCount()
        run_word = "run" if run_count == 1 else "runs"
        if state.replacement_reload:
            status = (
                f"Database was replaced and reloaded: "
                f"{os.path.basename(abspath)} ({run_count} {run_word})."
            )
        elif run_count == 0:
            status = self._loaded_empty_database_status(abspath, elapsed)
        else:
            status = (
                f"Loaded {run_count} {run_word} from "
                f"{os.path.basename(abspath)} in {elapsed:.2f} s."
            )
        self.show_status(self.replacement_warning() + status, 5000)
        log_event(
            "Loaded %s runs from %s in %.2f s",
            run_count,
            abspath,
            elapsed,
            logger_name=__name__,
        )
        if not current():
            return
        if access_mode == TRUSTED_LIVE_MODE and derived_bridge is not None:
            QtCore.QTimer.singleShot(0, lambda: self._start_trusted_derived_bridge(generation, abspath))
        else:
            self._start_database_detail_load(abspath, runs)


    def _start_trusted_derived_bridge(self, generation, database_path):
        """Start Stage 5C only after the cheap run-list commit returned to Qt."""

        if not self._loaded_view_is_current(generation, database_path, TRUSTED_LIVE_MODE):
            return
        instance = self._loaded_database_instance
        service = self.active_trusted_service_for_instance(instance)
        bridge = getattr(self, "_trusted_derived_bridge", None)
        if (
                not isinstance(instance, DatabaseInstance)
                or service is None
                or bridge is None
                ):
            return
        current = database_instance(database_path)
        if database_observation_invalidated(instance, current):
            self._reload_replaced_database(database_path)
            return
        self._advance_loaded_database_sidecar_baseline(current)
        bridge.bind_database(
            self._loaded_database_instance,
            self.RunList.all_run_metadata(),
            service,
        )


    def _restore_test_database_replacement_selection(self, state: ReleasedDatabase) -> None:
        """Restore the unchanged source's selected run and controller fields."""
        self.measurementBox.setText(state.measurement_text)

        run_id = self.RunList.run_id_for_guid(state.selected_guid) if state.selected_guid else None
        if run_id is None:
            run_id = state.selected_run_id
        item = self.RunList.item_for_run_id(run_id) if run_id is not None else None
        if item is not None:
            self.RunList.setCurrentItem(item)
            self.RunList.scrollToItem(
                item,
                qtw.QAbstractItemView.ScrollHint.PositionAtCenter,
            )
        elif state.run_id_text:
            self.run_idBox.setText(state.run_id_text)
        else:
            self.select_default_run()

        if state.details_tab_index is not None:
            set_current_index = getattr(self.infoBox, "setCurrentIndex", None)
            if callable(set_current_index):
                set_current_index(state.details_tab_index)


    def _cancel_database_detail_load(self):
        detail_controller(self).cancel()


    def _start_database_detail_load(self, abspath, runs):
        if self._database_generation_transaction_blocks_path(abspath):
            return
        if self.trusted_live:
            bridge = getattr(self, "_trusted_derived_bridge", None)
            if bridge is not None:
                if bridge.coordinator is not None:
                    bridge.reconcile_runs(self.RunList.all_run_metadata())
                    bridge.request_priority_update()
            return
        run_ids = self._database_detail_run_order(runs)
        if not run_ids:
            return

        detail_instance = self._loaded_database_instance
        if not isinstance(detail_instance, DatabaseInstance):
            detail_instance = database_instance(abspath)

        if detail_controller(self).start_all(abspath, run_ids, detail_instance):
            QtCore.QTimer.singleShot(0, self._prioritize_database_detail_runs)


    def _database_detail_run_order(self, runs):
        def sort_key(run_id):
            try:
                return int(run_id)
            except (TypeError, ValueError):
                return 0

        return sorted((runs or {}).keys(), key=sort_key, reverse=True)


    def _prioritize_database_detail_runs(self, run_ids=None):
        if self.trusted_live:
            bridge = getattr(self, "_trusted_derived_bridge", None)
            if bridge is not None:
                bridge.request_priority_update()
                return
        detail_controller(self).prioritize(run_ids)


    def _database_detail_priority_run_ids(self, run_ids=None):
        return detail_controller(self).host.priority_run_ids(run_ids)


    @QtCore.pyqtSlot(int, str)
    def database_detail_status(self, generation, message):
        detail_controller(self).status(generation, message, expensive=False)


    @QtCore.pyqtSlot(int, str)
    def database_expensive_detail_status(self, generation, message):
        detail_controller(self).status(generation, message, expensive=True)


    @QtCore.pyqtSlot(int, str, object)
    def database_detail_batch_ready(self, generation, abspath, runs):
        detail_controller(self).publish(generation, abspath, runs, expensive=False)


    @QtCore.pyqtSlot(int, str, object)
    def database_expensive_detail_batch_ready(self, generation, abspath, runs):
        detail_controller(self).publish(generation, abspath, runs, expensive=True)


    def apply_database_detail_batch(self, runs: RunMetadata) -> None:
        if self._database_generation_transaction_blocks_path():
            return
        updated_runs = self.RunList.updateRuns(runs)
        update_auto_plot(self, updated_runs)
        if not updated_runs:
            return

        if not self.trusted_live:
            self.infoBox.preview.add_runs(updated_runs, queue_previews=False)
            prioritize_previews = getattr(self, "_prioritize_preview_runs", None)
            if callable(prioritize_previews):
                prioritize_previews()
        self._refresh_selected_run_details(updated_runs)

    @QtCore.pyqtSlot(int, str, object)
    def database_detail_finished(self, generation, abspath, error):
        detail_controller(self).finish(generation, abspath, error, expensive=False)


    @QtCore.pyqtSlot(int, str, object)
    def database_expensive_detail_finished(self, generation, abspath, error):
        detail_controller(self).finish(generation, abspath, error, expensive=True)


    def _refresh_selected_run_details(self, runs, *, live_only=False):
        # A staged view can retain an old dataset without a selected row.
        # Only the selection owner can say which row may receive a patch.
        guid = self.run_selection.guid
        if not guid:
            return
        trusted = self.trusted_live
        if trusted and not live_only:
            return
        for metadata in runs.values():
            if metadata.get("guid") == guid:
                if live_only and not trusted:
                    self.infoBox.update_live_run_details(metadata)
                else:
                    self.updateSelected(guid)
                return

    def _selection_source(self, row: _SelectedRunState) -> DatabaseInstance | None:
        """Revalidate the selection and sidecars across widget callbacks."""
        instance = row.instance
        if (
            instance is None
            or not row.current(self.run_selection)
            or not _database_paths_equal(self.fileTextbox.text(), instance.logical_path)
            or self.reload_if_worker_database_instance_changed(
                instance.logical_path, instance, discard_stale_publication=True,
            )
        ):
            return None
        return self._loaded_database_instance

    def _selection_row(
        self, guid: str, run_id: int, generation: int, instance: DatabaseInstance | None,
    ) -> _SelectedRunState:
        metadata = self.RunList.metadata_for_guid(guid)
        metadata.setdefault("run_id", run_id)
        metadata.setdefault("guid", guid)
        return _SelectedRunState(generation, run_id, guid, instance, metadata)

    def restore_current_selected_run_view(self) -> None:
        """Repair a late setter using the current row, without opening a reader."""
        if self._restoring_selected_run_publication or not self.database_generation_read_allowed(notify=False):
            return  # The outer loop rechecks its original generation after each setter.
        self._restoring_selected_run_publication = True
        try:
            for _attempt in range(MAX_SELECTION_RESTORE_ATTEMPTS):
                selection = self.run_selection
                if not selection.guid or selection.run_id is None or self._loaded_database_instance is None:
                    break
                row = self._selection_row(
                    selection.guid, selection.run_id, selection.generation, self._loaded_database_instance,
                )
                if self._database_access_mode == SNAPSHOT_FALLBACK_MODE:
                    self.infoBox.set_snapshot_run_unavailable(row.metadata)
                elif self.trusted_live:
                    self.infoBox.set_trusted_run_loading(row.metadata)
                else:
                    break
                if self._selection_source(row) is not None:
                    return
            self.infoBox.clear()
        finally:
            self._restoring_selected_run_publication = False

    def _prepare_selected_run_state(self, guid: str) -> _SelectedRunState | None:
        """Install the row before any dataset cleanup or UI callback can reselect."""
        selection = self.run_selection
        before = selection.generation
        instance = self._loaded_database_instance
        path = instance.logical_path if instance is not None else self.fileTextbox.text()
        if path and self.reload_if_database_instance_changed(path):
            return None
        try:
            run_id = int(self.RunList.run_id_for_guid(guid))
        except (TypeError, ValueError, OverflowError):
            return None
        if not selection.is_current(before):
            return None
        instance = self._loaded_database_instance
        generation = selection.select_run(run_id, guid)
        if not selection.is_current(generation):
            return None
        row = self._selection_row(guid, run_id, generation, instance)
        if not row.current(selection):
            return None
        with blocked_signals(self.run_idBox):
            target = str(run_id)
            for _attempt in range(MAX_SELECTION_RESTORE_ATTEMPTS):
                writing = selection.generation
                self.run_idBox.setText(target)
                if selection.is_current(writing) or self.run_idBox.text() != target:
                    break
                # A late setter overwrote a newer row. Repair only this field.
                current = selection.run_id
                target = "" if current is None else str(current)
        if not row.current(selection):
            return None
        self.sync_database_actions()
        return row if row.current(selection) else None

    @QtCore.pyqtSlot(str)
    def updateSelected(self, guid: str) -> None:
        """Select without opening a QCoDeS dataset or preparing a snapshot."""
        if not self.database_generation_read_allowed(operation="selecting a run"):
            return
        mode = self._database_access_mode
        if mode not in (TRUSTED_LIVE_MODE, SNAPSHOT_FALLBACK_MODE):
            self.show_error(
                "Selection Unavailable",
                "No accepted database reader is bound to the current selection.",
                "Reload the database to establish a trusted live or snapshot "
                "session. qPlot did not load a QCoDeS DataSet.",
            )
            return

        row = self._prepare_selected_run_state(str(guid))
        if row is None:
            return
        if mode == SNAPSHOT_FALLBACK_MODE:
            self._prioritize_preview_runs([row.run_id])
        elif self._trusted_derived_bridge is None:
            self._prioritize_database_detail_runs([row.run_id])
        if not row.current(self.run_selection):
            return
        source = self._selection_source(row)
        if row.instance is not None and source is None:
            self.restore_current_selected_run_view()
            return

        if mode == TRUSTED_LIVE_MODE:
            bridge = self._trusted_derived_bridge
            if source is None or self.active_trusted_service_for_instance(source) is None:
                self.infoBox.set_trusted_run_error(
                    "The accepted trusted session is no longer available. "
                    "Reload the database to continue.", row.metadata,
                )
            elif bridge is None:
                self.infoBox.set_trusted_run_error(
                    "The trusted detail coordinator is unavailable. Reload the database to continue.",
                    row.metadata,
                )
            else:
                bridge.select_run(row.guid)
                return  # The bridge fences its own loading, detail and preview setters.
        elif source is None:
            self.infoBox.set_snapshot_run_error(
                "The accepted snapshot source is no longer available. "
                "Reload the database to continue.", row.metadata,
            )
        else:
            self.infoBox.set_snapshot_run_unavailable(row.metadata)
            if self._selection_source(row) is None:
                self.restore_current_selected_run_view()
                return
            self._show_selected_run_status(row.run_id, logical_point_count(row.metadata))

        if not row.current(self.run_selection) or (source is not None and self._selection_source(row) is None):
            self.restore_current_selected_run_view()

    def _show_selected_run_status(self, run_id, point_count):
        if point_count is None:
            self.show_status(f"Selected run {run_id}.", 5000)
        else:
            self.show_status(
                f"Selected run {run_id} with {point_count:,} {'point' if point_count == 1 else 'points'}.",
                5000,
            )


    def select_default_run(self):
        """
        Select the first visible run so the details pane is not left empty.

        """
        if self._database_generation_transaction_blocks_path():
            return
        if self.RunList.topLevelItemCount() == 0:
            return

        first_item = self.RunList.topLevelItem(0)
        if first_item is None:
            return

        self.RunList.setCurrentItem(first_item)
        self.RunList.scrollToItem(first_item, qtw.QAbstractItemView.ScrollHint.PositionAtTop)


    def _loaded_empty_database_status(self, abspath, elapsed):
        basename = os.path.basename(abspath)
        if self._main_refresh_interval() > 0:
            return (
                f"Loaded empty database {basename} in {elapsed:.2f} s; "
                "waiting for measurements."
            )

        return (
            f"Loaded empty database {basename} in {elapsed:.2f} s; "
            "refresh manually to check for measurements."
        )


    def _empty_database_refresh_status(self):
        if self._main_refresh_interval() > 0:
            return "No measurements found yet; still waiting for new runs."
        return "No measurements found yet."


    def _main_refresh_interval(self):
        current_refresh_interval = getattr(self, "_current_refresh_interval", None)
        if callable(current_refresh_interval):
            return current_refresh_interval()
        return 0.0
