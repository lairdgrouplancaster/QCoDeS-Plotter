"""Qt owner-thread integration for trusted derived work.

This bridge is the sole trusted-path producer for derived metadata, run-table
thumbnails, and selected-run previews.  The coordinator, helper, cache, and
retry threads can only request one coalesced queued wakeup; all polling, image
decoding, identity validation, and widget mutation happens on the Qt thread.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from PyQt6 import QtCore, QtGui, sip

from qplot.datahandling.complex_data import COMPLEX_1D_KEY, COMPLEX_ND_KEY
from qplot.datahandling.dimensions import (
    MAX_SUPPORTED_PLOT_DIMENSIONS,
    unsupported_plot_message,
)
from qplot.datahandling.file_identity import (
    DatabaseInstance,
    advance_database_observation,
    database_instance,
    database_instances_differ,
)
from qplot.datahandling.trusted_derived_rendering import (
    TRUSTED_DERIVED_RENDERER_VERSION,
)
from qplot.datahandling.trusted_live_service import TrustedDerivedReadService
from qplot.datahandling.trusted_query_types import (
    TrustedParameterView,
    TrustedSetpointSummary,
    TrustedSourceRevision,
)
from qplot.datahandling.trusted_work_coordinator import (
    TrustedDerivedErrorRecord,
    TrustedDerivedRun,
    TrustedSelectedDetailPublication,
    TrustedWorkCoordinator,
)
from qplot.datahandling.trusted_work_scheduler import (
    RenderingOptions,
    ScheduledWork,
    TrustedWorkKind,
    WorkFormat,
    WorkPublication,
)

from ._auto_plot import update_auto_plot
from ._database_detail_state import set_run_metadata_loading
from ._export_sources import database_observations
from ._run_selection import MAX_SELECTION_RESTORE_ATTEMPTS
from ._shutdown_resources import shutdown_step
from ._snapshot_session import (
    SnapshotRequestFence,
    SnapshotSession,
    detach_snapshot_source,
)
from ._widgets._run_formatting import preview_title

if TYPE_CHECKING:
    from qplot.windows.main import MainWindow


_THUMBNAIL_SIZE = 96
_MISSING = object()
_VIEWPORT_EVENTS = {
    QtCore.QEvent.Type.LayoutRequest,
    QtCore.QEvent.Type.Resize,
    QtCore.QEvent.Type.Show,
    QtCore.QEvent.Type.UpdateRequest,
    QtCore.QEvent.Type.Wheel,
}


@dataclass(frozen=True, slots=True)
class DerivedRunMetadata:
    """One accepted, immutable metadata payload and its decoded views."""

    fields: Mapping[str, object]
    parameters: tuple[TrustedParameterView, ...]
    summaries: tuple[TrustedSetpointSummary, ...]


def _pairs(value: object) -> dict[object, object]:
    if not isinstance(value, tuple):
        return {}
    output: dict[object, object] = {}
    for item in value:
        if not isinstance(item, tuple) or len(item) != 2:
            return {}
        output[item[0]] = item[1]
    return output


def decode_trusted_previews(
    measured: Sequence[TrustedParameterView],
    payload: Mapping[str, object],
) -> tuple[list[dict[str, object]], str | None]:
    """Decode bounded images and keep placeholders for unrendered quantities."""
    previews: list[dict[str, object]] = []
    parameters = {
        parameter.name: parameter
        for parameter in measured
    }
    images = payload.get("images")
    if not isinstance(images, tuple):
        return previews, "The derived image collection is invalid."
    for raw in images:
        image_fields = _pairs(raw)
        encoded = image_fields.get("bytes")
        width = image_fields.get("width")
        height = image_fields.get("height")
        dependent = image_fields.get("dependent")
        if (
            not isinstance(encoded, bytes)
            or type(width) is not int
            or type(height) is not int
            or not isinstance(dependent, str)
        ):
            return [], "A derived image descriptor is invalid."
        image = QtGui.QImage.fromData(encoded, "PNG")
        if image.isNull() or image.width() != width or image.height() != height:
            return [], "A derived PNG could not be decoded safely."
        parameter = parameters.get(dependent)
        axes = list(parameter.depends_on) if parameter is not None else []
        title = preview_title(dependent, axes)
        previews.append(
            {
                "parameter": dependent,
                "axes": axes,
                "dimension_count": len(axes),
                "title": title,
                "image": image,
                "complex": image_fields.get("complex_mode") is not None,
                "complex_mode": image_fields.get("complex_mode"),
            }
        )
    # Missing images do not imply unsupported plots. Keep every measured
    # quantity available, including quantities omitted from a partial or
    # bounded payload.
    rendered = {preview["parameter"] for preview in previews}
    for parameter in parameters.values():
        axes = list(parameter.depends_on)
        if axes and parameter.name not in rendered:
            title = preview_title(parameter.name, axes)
            if len(axes) == 3:
                title = "Open the 3D slice viewer"
            elif len(axes) > MAX_SUPPORTED_PLOT_DIMENSIONS:
                title = unsupported_plot_message(parameter.name, axes)
            previews.append({
                "parameter": parameter.name,
                "axes": axes,
                "dimension_count": len(axes),
                "title": title,
                "unsupported": True,
                "complex": parameter.paramtype == "complex",
            })
    return previews, None


class TrustedDerivedQtBridge(QtCore.QObject):
    """Own one active coordinator and transactionally publish into MainWindow."""

    _queuedWakeup = QtCore.pyqtSignal()
    _snapshotResultReady = QtCore.pyqtSignal()

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self._window = window
        self._owner_thread_id = threading.get_ident()
        self._wakeup_lock = threading.Lock()
        self._wakeup_queued = False
        self._accepting_wakeups = False
        self._accepting_publications = False
        self._shutting_down = False
        self._binding_serial = 0
        self._database_instance: DatabaseInstance | None = None
        self._service: TrustedDerivedReadService | None = None
        self._coordinator: TrustedWorkCoordinator | None = None
        self._coordinator_generation: int | None = None
        self._retiring: list[TrustedWorkCoordinator] = []
        self._run_ids: list[int] = []
        self._run_guids: list[str] = []
        self._index_by_guid: dict[str, int] = {}
        self._index_by_run_id: dict[int, int] = {}
        self._metadata_by_guid: dict[str, DerivedRunMetadata] = {}
        self._pending_metadata_guids: set[str] = set()
        self._selected_guid = ""
        self._selected_detail_publication: TrustedSelectedDetailPublication | None = (
            None
        )
        self._detail_display_guid = ""
        self._selected_detail_attempt: object | None = None
        self._restoring_selected_detail = False
        self._snapshot_session = SnapshotSession(
            ready=self._snapshotResultReady.emit,
            is_current=self._snapshot_publication_is_current,
            reject=self._reject_snapshot_request,
        )
        self._last_errors: dict[tuple[str, TrustedWorkKind], str] = {}
        self._last_helper_incarnation = 0
        self._replacement_reload_queued = False
        self._complex_modes = self._configured_complex_modes()
        self._formats = self._work_formats(window.preview_size, *self._complex_modes)

        self._queuedWakeup.connect(  # type: ignore[call-arg]
            self._poll,
            QtCore.Qt.ConnectionType.QueuedConnection,
        )
        self._snapshotResultReady.connect(  # type: ignore[call-arg]
            self._publish_snapshot_results,
            QtCore.Qt.ConnectionType.QueuedConnection,
        )
        self._priority_timer = QtCore.QTimer(self)
        self._priority_timer.setSingleShot(True)
        self._priority_timer.setInterval(0)
        self._priority_timer.timeout.connect(self._apply_priority)
        self._retire_timer = QtCore.QTimer(self)
        self._retire_timer.setInterval(25)
        self._retire_timer.timeout.connect(self._reap_retiring)

        run_list = window.RunList
        run_list.installEventFilter(self)
        viewport = run_list.viewport()
        if viewport is not None:
            viewport.installEventFilter(self)
        header = run_list.header()
        if header is not None:
            header.installEventFilter(self)
            header.sortIndicatorChanged.connect(self.request_priority_update)
        run_list.itemSelectionChanged.connect(self.request_priority_update)
        model = run_list.model()
        if model is not None:
            model.modelReset.connect(self.request_priority_update)
            model.layoutChanged.connect(self.request_priority_update)
            model.rowsInserted.connect(self.request_priority_update)
            model.rowsRemoved.connect(self.request_priority_update)

        info_box = window.infoBox
        page_requested = getattr(info_box, "snapshotPageRequested", None)
        if page_requested is not None:
            page_requested.connect(self._request_snapshot_page)
        full_value_requested = getattr(
            info_box,
            "snapshotFullValueRequested",
            None,
        )
        if full_value_requested is not None:
            full_value_requested.connect(self._request_snapshot_full_value)

    @property
    def coordinator(self) -> TrustedWorkCoordinator | None:
        """Expose the owner-thread coordinator for diagnostics and tests."""

        self._require_owner()
        return self._coordinator

    @property
    def accepting_publications(self) -> bool:
        return self._accepting_publications

    def derived_metadata(self, guid: str) -> DerivedRunMetadata | None:
        """Observe the accepted result without exposing or populating the cache."""
        return self._metadata_by_guid.get(guid)

    def _window_selected_guid(self) -> str | None:
        return self._window.run_selection.guid

    def eventFilter(self, watched, event):  # noqa: N802 - Qt API
        if event.type() in _VIEWPORT_EVENTS:
            self.request_priority_update()
        return super().eventFilter(watched, event)

    @QtCore.pyqtSlot()
    def request_priority_update(self, *_args) -> None:
        """Coalesce selection, sorting, filtering, scrolling, and resize noise."""

        if self._shutting_down or self._coordinator is None:
            return
        self._priority_timer.start()

    def suspend_publications(self) -> None:
        """Disarm queued work before a database publication transaction."""

        self._require_owner()
        self._priority_timer.stop()
        with self._wakeup_lock:
            self._accepting_wakeups = False
        self._accepting_publications = False
        self._binding_serial += 1

    def resume_publications(self) -> None:
        """Resume an unchanged committed binding after transaction rollback."""

        self._require_owner()
        if self._shutting_down or self._coordinator is None:
            return
        self._accepting_publications = True
        with self._wakeup_lock:
            self._accepting_wakeups = True
        runs = self._window.RunList.all_run_metadata()
        preview = self._window.infoBox.preview
        refresh = getattr(preview, "refresh_trusted_derived_runs", None)
        if callable(refresh):
            refresh(runs)
        else:
            preview.set_trusted_derived_runs(runs)
        set_run_metadata_loading(self._window, self._pending_metadata_guids)
        self.select_run(self._window_selected_guid())
        self.request_priority_update()
        self._request_wakeup()

    def refresh_active_database(
        self,
        database: DatabaseInstance,
        runs: Mapping[int, Mapping[str, object]],
        service: TrustedDerivedReadService,
    ) -> bool:
        """Idempotently refresh one already-active trusted database binding."""

        self._require_owner()
        coordinator = self._coordinator
        if (
            self._shutting_down
            or not self._accepting_publications
            or coordinator is None
            or self._database_instance is None
            or self._service is not service
            or database_instances_differ(self._database_instance, database)
            or database_instances_differ(database, service.database_instance)
        ):
            return False
        _derived, run_ids, run_guids = self._normalise_runs(database, runs, service)
        if (
            run_ids[: len(self._run_ids)] != self._run_ids
            or run_guids[: len(self._run_guids)] != self._run_guids
        ):
            return False
        if len(run_ids) > len(self._run_ids):
            self.reconcile_runs(runs)
        self._database_instance = database
        preview = self._window.infoBox.preview
        refresh = getattr(preview, "refresh_trusted_derived_runs", None)
        if callable(refresh):
            refresh(runs)
        else:
            preview.set_trusted_derived_runs(runs)
        self.select_run(self._window_selected_guid())
        self.request_priority_update()
        self._request_wakeup()
        return True

    def bind_database(
        self,
        database: DatabaseInstance,
        runs: Mapping[int, Mapping[str, object]],
        service: TrustedDerivedReadService,
    ) -> None:
        """Bind after the cheap run-list transaction has committed."""

        self._require_owner()
        if self._shutting_down:
            return
        if not isinstance(database, DatabaseInstance) or database.identity is None:
            raise ValueError("The trusted Qt bridge requires an exact database.")
        if not isinstance(service, TrustedDerivedReadService):
            raise TypeError("service must be TrustedDerivedReadService.")
        if database_instances_differ(database, service.database_instance):
            raise ValueError("The bridge service is bound to another database.")
        derived_runs, run_ids, run_guids = self._normalise_runs(database, runs, service)
        index_by_guid = {guid: index for index, guid in enumerate(run_guids)}
        selected_guid = str(self._window_selected_guid() or "")
        priority = (
            index_by_guid.get(selected_guid),
            self._visible_stable_indices(index_by_guid),
        )

        self.suspend_publications()
        self._invalidate_selected_detail_viewer()
        coordinator = self._coordinator
        if coordinator is None:
            coordinator = TrustedWorkCoordinator(
                database,
                derived_runs,
                service,
                formats=self._formats,
                wakeup=self._request_wakeup,
                on_publish=self._publish,
                on_selected_detail=self._publish_selected_detail,
                on_error=self._record_error,
            )
            self._coordinator = coordinator
            coordinator.set_priority(*priority, pump=False)
        else:
            coordinator.switch_database(
                database,
                derived_runs,
                service,
                priority=priority,
                defer_start=True,
            )

        self._database_instance = database
        self._service = service
        self._run_ids = run_ids
        self._run_guids = run_guids
        self._index_by_guid = index_by_guid
        self._index_by_run_id = {
            run_id: index for index, run_id in enumerate(self._run_ids)
        }
        self._metadata_by_guid = {}
        self._selected_guid = ""
        self._selected_detail_publication = None
        self._detail_display_guid = ""
        self._last_errors = {}
        self._last_helper_incarnation = 0
        self._replacement_reload_queued = False
        self._coordinator_generation = coordinator.snapshot().generation
        preview = self._window.infoBox.preview
        preview.set_trusted_derived_runs(runs)
        self._pending_metadata_guids.clear()
        self._set_metadata_loading(run_guids)
        self._accepting_publications = True
        with self._wakeup_lock:
            self._accepting_wakeups = True
        # A completion can race through while publications are suspended for
        # the baseline transaction. Its notifier is deliberately discarded,
        # so drain once after rearming to avoid stranding the sole active slot.
        coordinator.poll()
        self._apply_priority()
        self.select_run(self._window_selected_guid())
        coordinator.start()

    def reconcile_runs(
        self,
        runs: Mapping[int, Mapping[str, object]],
    ) -> None:
        """Append newly visible basic rows without rebuilding the coordinator."""

        self._require_owner()
        coordinator = self._coordinator
        database = self._database_instance
        service = self._service
        if (
            coordinator is None
            or database is None
            or service is None
            or not self._accepting_publications
        ):
            return
        _all, run_ids, run_guids = self._normalise_runs(database, runs, service)
        if run_ids[: len(self._run_ids)] != self._run_ids:
            raise ValueError("Trusted UI run reconciliation must be append-only.")
        if run_guids[: len(self._run_guids)] != self._run_guids:
            raise ValueError("Trusted UI run GUIDs must remain a stable prefix.")
        if len(run_ids) == len(self._run_ids):
            return
        additions = [
            self._derived_run(database, run_id, guid, service)
            for run_id, guid in zip(
                run_ids[len(self._run_ids) :],
                run_guids[len(self._run_guids) :],
                strict=True,
            )
        ]
        index_by_guid = {guid: index for index, guid in enumerate(run_guids)}
        selected_guid = str(self._window_selected_guid() or "")
        visible_indices = self._visible_stable_indices(index_by_guid)
        self._set_metadata_loading(run_guids[len(self._run_guids) :])
        coordinator.reconcile_runs(
            (*coordinator.runs, *additions),
            priority=(index_by_guid.get(selected_guid), visible_indices),
        )
        self._run_ids = run_ids
        self._run_guids = run_guids
        self._index_by_guid = index_by_guid
        self._index_by_run_id = {
            run_id: index for index, run_id in enumerate(self._run_ids)
        }
        self._window.infoBox.preview.add_trusted_derived_runs(runs)
        self.request_priority_update()

    def select_run(self, guid: str | None) -> None:
        """Publish retained state for the selection, then reprioritise pending work."""

        self._require_owner()
        if not self._accepting_publications:
            return
        exact_guid = str(guid or "")
        binding = self._binding_serial
        selection = self._window.run_selection
        generation = selection.generation

        def current() -> bool:
            return (
                self._accepting_publications
                and binding == self._binding_serial
                and selection.is_current(generation)
                and exact_guid == self._selected_guid
            )

        selection_changed = exact_guid != self._selected_guid
        if selection_changed:
            self._selected_detail_attempt = None
            self._selected_guid = exact_guid
            self._selected_detail_publication = None
            self._detail_display_guid = ""
            self._invalidate_selected_detail_viewer()
            if not current():
                return
        coordinator = self._coordinator
        selected_index = self._index_by_guid.get(exact_guid)
        if coordinator is not None:
            coordinator.set_priority(
                selected_index,
                self._visible_stable_indices(),
            )
            if not current():
                return
        preview = self._window.infoBox.preview
        if not exact_guid or selected_index is None:
            preview.clear_current_run()
            if not current():
                self._restore_selected_detail_after_reentry()
                return
            self.request_priority_update()
            return
        if not self._render_selected_overview(exact_guid):
            return
        needs_replay = getattr(preview, "trusted_preview_needs_replay", None)
        if callable(needs_replay) and needs_replay(exact_guid):
            self._request_completed_work(exact_guid, TrustedWorkKind.PREVIEW)
        self.request_priority_update()

    def _render_selected_overview(self, guid: str, *, error: str | None = None) -> bool:
        """Patch rich detail or render current basics without reviving a stale row."""
        selection = self._window.run_selection
        generation = selection.generation
        binding = self._binding_serial
        attempt = self._selected_detail_attempt
        metadata = self._metadata_by_guid.get(guid)

        def current() -> bool:
            if (
                self._accepting_publications
                and binding == self._binding_serial
                and selection.is_current(generation)
                and attempt is self._selected_detail_attempt
                and metadata is self._metadata_by_guid.get(guid)
            ):
                return True
            self._restore_selected_detail_after_reentry()
            return False

        info = self._window.infoBox
        run = self._window.RunList.metadata_for_guid(guid)
        if self._detail_display_guid == guid:
            if error is None:
                info.update_live_run_details(run)
        elif error is not None:
            info.set_trusted_run_error(error, run)
        elif metadata is not None:
            info.set_trusted_derived_metadata(
                run, metadata.parameters, metadata.summaries, metadata.fields,
            )
        else:
            info.set_trusted_run_loading(run)
        if not current():
            return False
        info.preview.set_current_guid(guid)
        return current()

    def source_changed(self, run_ids: Sequence[int]) -> None:
        """Coalesce live appends/completion changes through Stage 5B invalidation."""

        self._require_owner()
        coordinator = self._coordinator
        if coordinator is None or not self._accepting_publications:
            return
        seen: set[int] = set()
        for run_id in run_ids:
            try:
                exact = int(run_id)
            except (TypeError, ValueError):
                continue
            index = self._index_by_run_id.get(exact)
            if index is None or index in seen:
                continue
            seen.add(index)
            if self._run_guids[index] == self._selected_guid:
                self._selected_detail_publication = None
                self._invalidate_selected_detail_viewer()
            guid = self._run_guids[index]
            discard_plot = getattr(
                self._window.infoBox.preview, "discard_plot_previews", None
            )
            if callable(discard_plot) and discard_plot(guid):
                self._window.RunList.set_run_previews(guid, [])
            self._set_metadata_loading((guid,))
            coordinator.source_changed(index)

    def helper_restarted(self) -> None:
        """Invalidate queued and cached work at an explicit helper boundary."""

        self._require_owner()
        coordinator = self._coordinator
        if coordinator is None or not self._accepting_publications:
            return
        self._selected_detail_publication = None
        self._invalidate_selected_detail_viewer()
        self._last_helper_incarnation += 1
        self._set_metadata_loading(self._run_guids)
        coordinator.helper_restarted()
        self._coordinator_generation = coordinator.snapshot().generation

    def update_preview_size(self, preview_size: int) -> None:
        """Invalidate only full previews; run-table thumbnails stay current."""

        self._require_owner()
        preview_format = self._preview_format(preview_size, *self._complex_modes)
        if self._formats[TrustedWorkKind.PREVIEW] == preview_format:
            return
        self._formats = {**self._formats, TrustedWorkKind.PREVIEW: preview_format}
        discard = getattr(
            self._window.infoBox.preview,
            "discard_trusted_previews",
            None,
        )
        if callable(discard):
            discard()
        coordinator = self._coordinator
        if coordinator is not None and self._accepting_publications:
            coordinator.update_format(TrustedWorkKind.PREVIEW, preview_format)

    def _configured_complex_modes(self) -> tuple[str, str]:
        config = getattr(self._window, "config", None)
        return ((config.get(COMPLEX_1D_KEY), config.get(COMPLEX_ND_KEY))
                if config is not None else ("magnitude", "magnitude"))

    def update_complex_preferences(self) -> None:
        """Discard stale components and schedule both image sizes with new keys."""
        self._require_owner()
        modes = self._configured_complex_modes()
        if modes == self._complex_modes:
            return
        self._complex_modes = modes
        self._formats = self._work_formats(self._window.preview_size, *modes)
        self._window.infoBox.preview.discard_trusted_previews()
        self._window.RunList.show_run_preview_placeholders()
        coordinator = self._coordinator
        if coordinator is not None and self._accepting_publications:
            for kind in (TrustedWorkKind.THUMBNAIL, TrustedWorkKind.PREVIEW):
                coordinator.update_format(kind, self._formats[kind])
            self.request_priority_update()

    def clear_database(self) -> None:
        """Stop publication immediately and retire work without a GUI wait."""

        self._require_owner()
        self.suspend_publications()
        guids = self._run_guids
        coordinator = self._coordinator
        # Transfer ownership before calling Qt or requesting cancellation.
        # A failed close must remain visible to the reaper and escalation.
        if coordinator is not None:
            self._retiring.append(coordinator)
        self._coordinator = None
        self._coordinator_generation = None
        self._database_instance = None
        self._service = None
        self._run_ids = []
        self._run_guids = []
        self._index_by_guid = {}
        self._index_by_run_id = {}
        self._metadata_by_guid = {}
        self._selected_guid = ""
        self._selected_detail_attempt = None
        self._selected_detail_publication = None
        self._detail_display_guid = ""
        self._last_errors = {}
        self._replacement_reload_queued = False
        if coordinator is not None:
            self._retire_timer.start()
            coordinator.close_async()
        self._set_metadata_loading(guids, loading=False)
        self._invalidate_selected_detail_viewer()

    def shutdown(self) -> None:
        self._require_owner()
        if self._shutting_down:
            return
        self._shutting_down = True
        try:
            self.clear_database()
        finally:
            with self._wakeup_lock:
                self._accepting_wakeups = False
            self._snapshot_session.shutdown()

    def protected_database_instances(self) -> tuple[DatabaseInstance, ...]:
        return database_observations(
            self._database_instance, self._service,
            *(coordinator.scheduler for coordinator in self._retiring),
        )

    def background_active(self) -> bool:
        self._require_owner()
        self._reap_retiring()
        return (
            bool(self._retiring)
            or (self._shutting_down and self._coordinator is not None)
            or any(self._snapshot_session.pending_counts())
        )

    def shutdown_diagnostic(self) -> str | None:
        self._require_owner()
        snapshot_work, snapshot_futures = self._snapshot_session.pending_counts()
        parts: list[str] = []
        if self._shutting_down and self._coordinator is not None:
            parts.append("trusted_derived_coordinator_still_attached")
        if self._retiring:
            parts.append(f"trusted_derived_coordinators_retiring={len(self._retiring)}")
        if snapshot_work or snapshot_futures:
            parts.append(
                "trusted_snapshot_work="
                f"{snapshot_work},trusted_snapshot_futures={snapshot_futures}"
            )
        return ",".join(parts) or None

    def escalate_cleanup(self) -> tuple[str, ...]:
        self._require_owner()
        diagnostics: list[str] = []
        with shutdown_step(diagnostics, "snapshot cleanup"):
            if self._shutting_down:
                self._snapshot_session.shutdown()
            else:
                self._snapshot_session.cancel()
        retiring = tuple(self._retiring)
        with shutdown_step(diagnostics, "active coordinator cleanup"):
            if self._coordinator is not None:
                if self._shutting_down:
                    self.clear_database()
                else:
                    self._coordinator.close_async()
        for coordinator in retiring:
            with shutdown_step(diagnostics, "retiring coordinator cleanup"):
                coordinator.close_async()
        with shutdown_step(diagnostics, "coordinator reap"):
            self._reap_retiring()
        return tuple(diagnostics)

    @QtCore.pyqtSlot()
    def _poll(self) -> None:
        self._require_owner()
        with self._wakeup_lock:
            self._wakeup_queued = False
        if not self._accepting_publications or self._shutting_down:
            self._reap_retiring()
            return
        coordinator = self._coordinator
        if coordinator is not None:
            coordinator.poll()
        self._reap_retiring()

    def _request_wakeup(self) -> None:
        """Thread-safe notifier used by both worker and retry-timer threads."""

        with self._wakeup_lock:
            if (
                not self._accepting_wakeups
                or self._wakeup_queued
                or self._shutting_down
            ):
                return
            self._wakeup_queued = True
        try:
            self._queuedWakeup.emit()
        except RuntimeError:
            with self._wakeup_lock:
                self._wakeup_queued = False

    @QtCore.pyqtSlot()
    def _apply_priority(self) -> None:
        self._require_owner()
        coordinator = self._coordinator
        if coordinator is None or not self._accepting_publications:
            return
        selected_guid = str(self._window_selected_guid() or "")
        coordinator.set_priority(
            self._index_by_guid.get(selected_guid),
            self._visible_stable_indices(),
        )

    def _visible_stable_indices(
        self,
        index_by_guid: Mapping[str, int] | None = None,
    ) -> tuple[int, ...]:
        stable_indices = self._index_by_guid if index_by_guid is None else index_by_guid
        run_list = self._window.RunList
        viewport = run_list.viewport()
        if viewport is None or viewport.height() <= 0:
            return ()
        first = run_list.itemAt(QtCore.QPoint(1, 1))
        if first is None:
            for y in range(0, viewport.height(), 8):
                first = run_list.itemAt(QtCore.QPoint(1, y))
                if first is not None:
                    break
        visible: list[int] = []
        item = first
        while item is not None:
            rect = run_list.visualItemRect(item)
            if rect.isValid() and rect.top() > viewport.rect().bottom():
                break
            guid = str(getattr(item, "guid", "") or "")
            index = stable_indices.get(guid)
            if index is not None:
                visible.append(index)
            item = run_list.itemBelow(item)
        return tuple(dict.fromkeys(visible))

    def _publish(self, publication: WorkPublication) -> None:
        self._require_owner()
        if not self._publication_is_current(publication):
            return
        payload = publication.result
        if not isinstance(payload, dict):
            return
        kind = publication.key.kind
        if payload.get("kind") != kind.name.lower():
            return
        source = _pairs(payload.get("source"))
        guid = publication.key.run_guid
        index = self._index_by_guid.get(guid)
        if index is None:
            return
        run_id = self._run_ids[index]
        if source.get("run_id") not in (None, run_id):
            return
        if source.get("run_guid") not in (None, guid):
            return
        incarnation = source.get("helper_incarnation")
        if type(incarnation) is int:
            if incarnation < self._last_helper_incarnation:
                return
            if (
                self._last_helper_incarnation
                and incarnation > self._last_helper_incarnation
            ):
                # The helper can retire itself after a bounded-read failure.
                # Treat its first replacement result as a boundary and let
                # the coordinator reschedule against the new namespace.
                self._last_helper_incarnation = incarnation
                self._selected_detail_publication = None
                self._invalidate_selected_detail_viewer()
                coordinator = self._coordinator
                if coordinator is not None:
                    self._set_metadata_loading(self._run_guids)
                    coordinator.helper_restarted()
                    self._coordinator_generation = coordinator.snapshot().generation
                return
            self._last_helper_incarnation = incarnation

        if kind is TrustedWorkKind.METADATA:
            self._publish_metadata(publication, run_id, guid, payload)
            return
        if kind is TrustedWorkKind.THUMBNAIL:
            accepts = getattr(self._window.RunList, "accepts_run_preview", None)
            if callable(accepts) and not accepts(guid):
                return
        accepted = self.derived_metadata(guid)
        parameters = accepted.parameters if accepted is not None else ()
        previews, decode_error = decode_trusted_previews(parameters, payload)
        if decode_error is not None:
            previews = [self._unavailable_preview(parameters, decode_error)]
        status = str(payload.get("status") or "error")
        description = str(payload.get("description") or "Derived result unavailable.")
        if status not in {"ok", "empty"} and not previews:
            previews = [self._unavailable_preview(parameters, description)]
        if kind is TrustedWorkKind.THUMBNAIL:
            fill = getattr(self._window.infoBox.preview, "fill_plot_placeholders", None)
            if callable(fill):
                previews = fill(guid, previews)
            self._window.RunList.set_run_previews(guid, previews)
            self._window.RunList.set_run_preview_generating(guid, False)
        elif kind is TrustedWorkKind.PREVIEW:
            self._window.infoBox.preview.publish_trusted_previews(
                guid,
                previews,
            )

    def _selected_detail_is_current(
        self, publication: TrustedSelectedDetailPublication,
    ) -> bool:
        coordinator = self._coordinator
        if (
            coordinator is None
            or publication.key.kind is not TrustedWorkKind.METADATA
            or publication.generation != self._coordinator_generation
            or publication.run_guid != publication.key.run_guid
            or publication.run_index != self._index_by_guid.get(publication.run_guid)
            or publication.run_id != self._run_ids[publication.run_index]
            or publication.run_guid != self._selected_guid
            or publication.run_guid
            != str(self._window_selected_guid() or "")
            or coordinator.snapshot().selected_index != publication.run_index
        ):
            return False
        if not self._publication_is_current(
            WorkPublication(
                publication.generation,
                publication.key,
                None,
                True,
            )
        ):
            return False
        return True

    def _publish_selected_detail(
        self,
        publication: TrustedSelectedDetailPublication,
    ) -> None:
        self._require_owner()
        if not self._selected_detail_is_current(publication):
            return
        detail = publication.detail
        if (
            detail.run.run_id != publication.run_id
            or str(detail.run.as_dict().get("guid") or "") != publication.run_guid
        ):
            return
        detached = detach_snapshot_source(publication)
        if detached is None:
            return
        publication, detail, snapshot_source, snapshot_token = detached
        attempt = object()
        self._selected_detail_attempt = attempt

        def current() -> bool:
            if (
                self._selected_detail_attempt is attempt
                and self._selected_detail_is_current(publication)
            ):
                return True
            # A newer nested callback owns its publication and snapshot source.
            # Only discard state still owned by this failed attempt.
            if self._selected_detail_attempt is attempt:
                self._selected_detail_publication = None
                self._detail_display_guid = ""
                self._invalidate_selected_detail_viewer()
            self._restore_selected_detail_after_reentry()
            return False

        current_run = self._window.RunList.metadata_for_guid(publication.run_guid)
        detail_run = detail.run.as_dict()
        detail_run["run_id"] = publication.run_id
        detail_run["guid"] = publication.run_guid
        merged_run = self._preserve_newer_live_facts(current_run, detail_run)
        # Accepted detail, including a newer detail for the same run, defines a
        # new request session.  Cancel and forget the prior source before any
        # widget can observe the replacement token.
        self._invalidate_selected_detail_viewer()
        if not current():
            return
        if snapshot_source is not None:
            self._snapshot_session.bind(snapshot_source, snapshot_token)
        self._window.RunList.updateRuns({publication.run_id: merged_run})
        if not current():
            return
        update_auto_plot(self._window, {publication.run_id: merged_run})
        if not current():
            return
        self._selected_detail_publication = publication
        self._detail_display_guid = publication.run_guid
        self._window.infoBox.set_snapshot_run_detail(detail)
        if not current():
            return
        self._window.infoBox.update_live_run_details(merged_run)
        if not current():
            return
        # Detail rendering and later overview patches must never detach the
        # independently retained Stage 5C preview selection.
        self._window.infoBox.preview.set_current_guid(publication.run_guid)
        if not current():
            return

    def _restore_selected_detail_after_reentry(self) -> None:
        """Boundedly repair a setter that resumed after a newer publication."""
        if self._restoring_selected_detail or self._shutting_down:
            return
        self._restoring_selected_detail = True
        selection = self._window.run_selection
        try:
            for _ in range(MAX_SELECTION_RESTORE_ATTEMPTS):
                if not self._accepting_publications:
                    break
                attempt = self._selected_detail_attempt
                generation = selection.generation
                guid = self._selected_guid
                publication = self._selected_detail_publication

                def current(
                    attempt=attempt, guid=guid, publication=publication, generation=generation,
                ) -> bool:
                    if (
                        not self._accepting_publications
                        or attempt is not self._selected_detail_attempt
                        or guid != self._selected_guid
                        or not selection.is_current(generation)
                    ):
                        return False
                    if publication is not None and not self._selected_detail_is_current(publication):
                        if self._selected_detail_publication is publication:
                            self._selected_detail_publication = None
                            self._detail_display_guid = ""
                            self._invalidate_selected_detail_viewer()
                        return False
                    return True

                if publication is not None and current():
                    observed = self._window.RunList.metadata_for_guid(guid)
                    run = publication.detail.run.as_dict()
                    run["run_id"] = publication.run_id
                    run["guid"] = publication.run_guid
                    self._window.RunList.updateRuns({
                        publication.run_id: self._preserve_newer_live_facts(observed, run),
                    })
                    if not current():
                        continue
                    self._window.infoBox.set_snapshot_run_detail(publication.detail)
                    if not current():
                        continue
                    metadata = self._window.RunList.metadata_for_guid(guid)
                    self._window.infoBox.update_live_run_details(metadata)
                    if not current():
                        continue
                    self._window.infoBox.preview.set_current_guid(guid)
                    if not current():
                        continue
                else:
                    if not self._accepting_publications:
                        break
                    self._detail_display_guid = ""
                    if guid:
                        self.select_run(guid)
                    else:
                        self._window.infoBox.clear()
                    if not current():
                        continue
                return
            if not self._accepting_publications:
                # A suspended coordinator still owns its staged transaction.
                # After retirement only the window can restore a different
                # access mode or the cleared selection without another read.
                if self._coordinator is None and not self._shutting_down and not sip.isdeleted(self._window):
                    self._window.restore_current_selected_run_view()
                return
            # Pathological repeated reentry must not leave the last stale setter
            # visible. A newer snapshot session remains owned by its publication.
            self._detail_display_guid = ""
            self._window.infoBox.clear()
        finally:
            self._restoring_selected_detail = False

    def _request_completed_work(
        self,
        guid: str,
        kind: TrustedWorkKind,
    ) -> bool:
        coordinator = self._coordinator
        database = self._database_instance
        generation = self._coordinator_generation
        index = self._index_by_guid.get(guid)
        if (
            coordinator is None
            or database is None
            or generation is None
            or index is None
            or not self._accepting_publications
        ):
            return False
        return coordinator.request_completed_work(
            index,
            kind,
            database_instance=database,
            generation=generation,
            run_guid=guid,
            prioritize=True,
        )

    def _set_metadata_loading(self, guids: Sequence[str], *, loading: bool = True) -> None:
        # Retain presentation state across a rolled-back database switch, which
        # rebuilds the old rows from their measurement metadata.
        if loading:
            self._pending_metadata_guids.update(guids)
        else:
            self._pending_metadata_guids.difference_update(guids)
        set_run_metadata_loading(self._window, guids, loading=loading)

    def _publish_metadata(
        self,
        publication: WorkPublication,
        run_id: int,
        guid: str,
        payload: Mapping[str, object],
    ) -> None:
        status = str(payload.get("status") or "error")
        description = str(payload.get("description") or "Run metadata unavailable.")
        if status != "ok":
            self._set_metadata_loading((guid,), loading=False)
            if guid == self._window_selected_guid():
                self._render_selected_overview(guid, error=description)
            return
        metadata = {
            str(name): value
            for name, value in _pairs(payload.get("metadata")).items()
            if isinstance(name, str)
        }
        if metadata.get("run_id") != run_id or metadata.get("guid") != guid:
            self._set_metadata_loading((guid,), loading=False)
            return
        raw_run_fields = _pairs(metadata.get("run_fields"))
        run_fields: dict[str, object] = {
            str(name): self._thaw_payload_value(value)
            for name, value in raw_run_fields.items()
        }
        # An omitted field leaves existing metadata alone; an explicit None
        # invalidates earlier evidence (including acquired counts and shapes).
        run_fields["run_id"] = run_id
        run_fields["guid"] = guid
        current_run = self._window.RunList.metadata_for_guid(guid)
        run_fields = self._preserve_newer_live_facts(current_run, run_fields)
        parameters = self._parameter_views(metadata.get("parameters"))
        dimensions = {
            parameter.name: len(parameter.depends_on)
            for parameter in parameters if parameter.depends_on
        }
        measured_parameters = run_fields.get("measure_parameters")
        if not isinstance(measured_parameters, (list, tuple)):
            measured_parameters = ()
        run_fields["preview_dimensions"] = [
            dimensions.get(name) if isinstance(name, str) else None
            for name in measured_parameters
        ]
        summaries = self._setpoint_summaries(metadata.get("setpoint_summaries"))
        self._metadata_by_guid[guid] = DerivedRunMetadata(
            MappingProxyType(metadata), parameters, summaries,
        )
        self._window.RunList.updateRuns({run_id: run_fields})
        if not self._publication_is_current(publication):
            return
        self._set_metadata_loading((guid,), loading=False)
        update_auto_plot(self._window, {run_id: run_fields})
        # PreviewTab replaces each run record, while RunList merges patches.
        # Give both consumers the same accepted facts, including omitted fields
        # retained by RunList and explicit clears from this publication.
        current_run = self._window.RunList.metadata_for_guid(guid) or run_fields
        self._window.infoBox.preview.add_trusted_derived_runs({run_id: current_run})
        if guid != self._window_selected_guid():
            return
        retained = self._selected_detail_publication
        if retained is not None and retained.key != publication.key:
            self._selected_detail_publication = None
            self._invalidate_selected_detail_viewer()
        if guid == self._window_selected_guid() and self._publication_is_current(publication):
            self._render_selected_overview(guid)

    @staticmethod
    def _preserve_newer_live_facts(
        current: Mapping[str, object],
        derived: dict[str, object],
    ) -> dict[str, object]:
        """Merge a captured prefix without rolling back later cheap refresh facts."""

        merged = dict(derived)
        current_count = current.get("result_count")
        derived_count = derived.get("result_count")
        if type(current_count) is int and (
            type(derived_count) is not int or current_count > derived_count
        ):
            merged["result_count"] = current_count
        current_activity = current.get("database_modified_timestamp")
        derived_activity = derived.get("database_modified_timestamp")
        if isinstance(current_activity, (int, float)) and (
            not isinstance(derived_activity, (int, float))
            or current_activity > derived_activity
        ):
            merged["database_modified_timestamp"] = current_activity
        if bool(current.get("is_completed")):
            merged["is_completed"] = True
        if current.get("completed_timestamp") is not None:
            merged["completed_timestamp"] = current["completed_timestamp"]
        if current.get("measurement_exception") is not None:
            merged["measurement_exception"] = current["measurement_exception"]
        return merged

    def _publication_is_current(self, publication: WorkPublication) -> bool:
        if (
            self._shutting_down
            or not self._accepting_publications
            or self._coordinator is None
            or self._database_instance is None
            or self._service is None
            or publication.generation != self._coordinator_generation
            or publication.key.database_instance != self._database_instance
            or publication.key.renderer_version
            != self._formats[publication.key.kind].renderer_version
            or publication.key.rendering_options
            != self._formats[publication.key.kind].options
        ):
            return False
        window = self._window
        if sip.isdeleted(window) or sip.isdeleted(window.RunList):
            return False
        if (
            getattr(window, "_shutdown_started", False)
            or getattr(window, "_shutdown_ready", False)
            or getattr(window, "_trusted_read_service", None) is not self._service
            or getattr(window, "_loaded_database_instance", None) is None
        ):
            return False
        loaded = window._loaded_database_instance
        if database_instances_differ(self._database_instance, loaded):
            return False
        current = database_instance(self._database_instance.logical_path)
        if advance_database_observation(self._database_instance, current) is None:
            self._queue_replacement_reload()
            return False
        index = self._index_by_guid.get(publication.key.run_guid)
        if index is None:
            return False
        runs = self._coordinator.runs
        if (
            index >= len(runs)
            or runs[index].run_guid != publication.key.run_guid
            or runs[index].source_revision != publication.key.source_revision
        ):
            return False
        try:
            item_run_id = int(window.RunList.run_id_for_guid(publication.key.run_guid))
        except (TypeError, ValueError):
            return False
        return item_run_id == self._run_ids[index]

    def _queue_replacement_reload(self) -> None:
        if self._replacement_reload_queued or self._database_instance is None:
            return
        expected_database = self._database_instance
        self._replacement_reload_queued = True
        path = expected_database.logical_path
        self._invalidate_selected_detail_viewer()
        self.suspend_publications()
        QtCore.QTimer.singleShot(
            0,
            lambda: self._run_queued_replacement_reload(path, expected_database),
        )

    def _run_queued_replacement_reload(
        self,
        path: str,
        expected_database: DatabaseInstance,
    ) -> None:
        """Reload only while this bridge still owns the replacement claim."""

        self._require_owner()
        if (
            not self._replacement_reload_queued
            or self._shutting_down
            or self._database_instance is not expected_database
        ):
            return
        self._replacement_reload_queued = False
        self._window._reload_replaced_database(path)

    @QtCore.pyqtSlot(object)
    def _request_snapshot_page(self, request: object) -> None:
        self._submit_snapshot_request(request, kind="page")

    @QtCore.pyqtSlot(object)
    def _request_snapshot_full_value(self, request: object) -> None:
        self._submit_snapshot_request(request, kind="value")

    def _submit_snapshot_request(self, request: object, *, kind: str) -> None:
        """Fence and submit at most two selected-session Snapshot requests."""

        self._require_owner()
        publication = self._selected_detail_publication
        database = self._database_instance
        service = self._service
        generation = self._coordinator_generation
        request_token = getattr(request, "session_token", _MISSING)
        parent_handle = getattr(request, "parent_handle", _MISSING)
        continuation = getattr(request, "continuation", _MISSING)
        handle = getattr(request, "handle", _MISSING) if kind == "value" else None
        path = getattr(request, "path", _MISSING) if kind == "value" else None
        if (
            kind not in {"page", "value"}
            or publication is None
            or database is None
            or service is None
            or generation is None
            or request_token is _MISSING
            or parent_handle is _MISSING
            or continuation is _MISSING
            or (kind == "value" and (handle is _MISSING or path is _MISSING))
        ):
            self._reject_snapshot_request(request)
            return
        try:
            service_generation = service.session_generation
        except (AttributeError, RuntimeError):
            self._reject_snapshot_request(request)
            return
        if type(service_generation) is not int or service_generation <= 0:
            self._reject_snapshot_request(request)
            return
        fence = SnapshotRequestFence(
            database_instance=database,
            binding_serial=self._binding_serial,
            coordinator_generation=generation,
            helper_incarnation=publication.helper_incarnation,
            source_revision=publication.key.source_revision,
            selection_generation=publication.selection_generation,
            run_index=publication.run_index,
            run_id=publication.run_id,
            run_guid=publication.run_guid,
            service=service,
            service_session_generation=service_generation,
            snapshot_token=request_token,
            session_serial=self._snapshot_session.serial,
            parent_handle=parent_handle,
            continuation=continuation,
            request=request,
            kind=kind,
            handle=handle,
            path=path,
        )
        if not self._snapshot_session.submit(fence):
            self._reject_snapshot_request(request)

    @QtCore.pyqtSlot()
    def _publish_snapshot_results(self) -> None:
        """Publish worker outcomes only after repeating the complete fence."""

        self._require_owner()
        for outcome in self._snapshot_session.take_results():
            request = outcome.work.fence.request
            if not self._snapshot_session.accepts(outcome):
                self._reject_snapshot_request(request)
                continue
            info_box = self._window.infoBox
            if outcome.work.fence.kind == "page":
                accept = getattr(info_box, "accept_snapshot_page", None)
                if callable(accept):
                    accepted = accept(outcome.value)
                    if accepted is False:
                        self._reject_snapshot_request(request)
                else:
                    self._reject_snapshot_request(request)
            else:
                show = getattr(info_box, "show_snapshot_full_value", None)
                if callable(show):
                    accepted = show(request, outcome.value)
                    if accepted is False:
                        self._reject_snapshot_request(request)
                else:
                    self._reject_snapshot_request(request)

    def _snapshot_publication_is_current(self, fence: SnapshotRequestFence) -> bool:
        """Validate Qt-owned database and selection identity at each boundary."""

        self._require_owner()
        publication = self._selected_detail_publication
        service = self._service
        coordinator = self._coordinator
        if (
            self._shutting_down
            or not self._accepting_publications
            or publication is None
            or service is None
            or coordinator is None
            or self._database_instance != fence.database_instance
            or self._binding_serial != fence.binding_serial
            or self._coordinator_generation != fence.coordinator_generation
            or publication.generation != fence.coordinator_generation
            or publication.key.database_instance != fence.database_instance
            or publication.helper_incarnation != fence.helper_incarnation
            or publication.key.source_revision != fence.source_revision
            or publication.selection_generation != fence.selection_generation
            or publication.run_index != fence.run_index
            or publication.run_id != fence.run_id
            or publication.run_guid != fence.run_guid
            or publication.key.run_guid != fence.run_guid
            or service is not fence.service
            or fence.run_index < 0
            or fence.run_index >= len(self._run_ids)
            or self._run_ids[fence.run_index] != fence.run_id
            or self._run_guids[fence.run_index] != fence.run_guid
            or self._selected_guid != fence.run_guid
            or str(self._window_selected_guid() or "")
            != fence.run_guid
        ):
            return False
        try:
            if service.session_generation != fence.service_session_generation:
                return False
            selected_index = coordinator.snapshot().selected_index
        except (AttributeError, RuntimeError):
            return False
        if selected_index != fence.run_index:
            return False
        return self._publication_is_current(
            WorkPublication(
                fence.coordinator_generation,
                publication.key,
                None,
                True,
            )
        )

    def _reject_snapshot_request(self, request: object) -> None:
        reject = getattr(self._window.infoBox, "reject_snapshot_request", None)
        if callable(reject):
            reject(request)

    def _invalidate_selected_detail_viewer(self) -> None:
        self._snapshot_session.cancel()
        invalidate_snapshot = getattr(
            self._window.infoBox,
            "invalidate_trusted_snapshot",
            None,
        )
        if callable(invalidate_snapshot):
            invalidate_snapshot()
        invalidate = getattr(
            self._window.infoBox,
            "invalidate_trusted_full_values",
            None,
        )
        if callable(invalidate):
            invalidate()

    def _record_error(
        self,
        work: ScheduledWork,
        error: TrustedDerivedErrorRecord,
    ) -> None:
        self._require_owner()
        if not self._accepting_publications:
            return
        self._last_errors[(work.key.run_guid, work.key.kind)] = error.message

    @staticmethod
    def _unavailable_preview(
        parameters: Sequence[TrustedParameterView], description: str,
    ) -> dict[str, object]:
        parameter = next((item for item in parameters if item.depends_on), None)
        axes = list(parameter.depends_on) if parameter is not None else []
        return {
            "parameter": parameter.name if parameter is not None else "",
            "axes": axes,
            "dimension_count": len(axes),
            "title": description,
            "unsupported": True,
        }

    @staticmethod
    def _thaw_payload_value(value: object) -> object:
        """Restore immutable payload sequences to the run-list list contract."""

        if isinstance(value, tuple):
            return [TrustedDerivedQtBridge._thaw_payload_value(item) for item in value]
        return value

    @staticmethod
    def _parameter_views(value: object) -> tuple[TrustedParameterView, ...]:
        if not isinstance(value, tuple):
            return ()
        output: list[TrustedParameterView] = []
        for item in value:
            if not isinstance(item, tuple) or len(item) != 5:
                return ()
            name, label, unit, depends_on, paramtype = item
            if not all(
                isinstance(part, str) for part in (name, label, unit, paramtype)
            ):
                return ()
            if not isinstance(depends_on, tuple) or not all(
                isinstance(axis, str) for axis in depends_on
            ):
                return ()
            output.append(
                TrustedParameterView(name, label, unit, depends_on, paramtype)
            )
        return tuple(output)

    @staticmethod
    def _setpoint_summaries(value: object) -> tuple[TrustedSetpointSummary, ...]:
        if not isinstance(value, tuple):
            return ()
        output: list[TrustedSetpointSummary] = []
        for item in value:
            if not isinstance(item, tuple) or len(item) != 4:
                return ()
            name, first, last, steps = item
            if not isinstance(name, str) or (
                steps is not None and type(steps) is not int
            ):
                return ()
            output.append(TrustedSetpointSummary(name, first, last, steps))
        return tuple(output)

    def _normalise_runs(
        self,
        database: DatabaseInstance,
        runs: Mapping[int, Mapping[str, object]],
        service: TrustedDerivedReadService,
    ) -> tuple[tuple[TrustedDerivedRun, ...], list[int], list[str]]:
        ordered: list[tuple[int, str]] = []
        for raw_run_id, metadata in runs.items():
            try:
                run_id = int(raw_run_id)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "Trusted run ids must be positive integers."
                ) from error
            guid = str(metadata.get("guid") or "")
            if run_id <= 0 or not guid:
                raise ValueError("Every trusted run requires an id and GUID.")
            ordered.append((run_id, guid))
        ordered.sort(key=lambda item: item[0])
        run_ids = [item[0] for item in ordered]
        run_guids = [item[1] for item in ordered]
        if len(run_ids) != len(set(run_ids)) or len(run_guids) != len(set(run_guids)):
            raise ValueError("Trusted run ids and GUIDs must be unique.")
        derived = tuple(
            self._derived_run(database, run_id, guid, service)
            for run_id, guid in ordered
        )
        return derived, run_ids, run_guids

    @staticmethod
    def _derived_run(
        database: DatabaseInstance,
        run_id: int,
        guid: str,
        service: TrustedDerivedReadService,
    ) -> TrustedDerivedRun:
        provisional = repr(
            (
                "qplot-stage5c-provisional-source-v1",
                database.logical_path,
                database.resolved_path,
                database.identity,
                service.source_revision_namespace.nonce,
                run_id,
                guid,
            )
        ).encode("utf-8", errors="surrogatepass")
        return TrustedDerivedRun(
            run_id,
            guid,
            TrustedSourceRevision(hashlib.sha256(provisional).digest()),
        )

    @staticmethod
    def _work_formats(preview_size: int, complex_1d="magnitude", complex_nd="magnitude") -> dict[TrustedWorkKind, WorkFormat]:
        return {
            # Earlier metadata could treat a planned array shape as a result-row count.
            TrustedWorkKind.METADATA: WorkFormat(f"{TRUSTED_DERIVED_RENDERER_VERSION}-run-metadata-v2"),
            TrustedWorkKind.THUMBNAIL: WorkFormat(
                TRUSTED_DERIVED_RENDERER_VERSION,
                RenderingOptions.from_mapping(
                    {"height": _THUMBNAIL_SIZE, "width": _THUMBNAIL_SIZE,
                     "complex_1d": complex_1d, "complex_nd": complex_nd}
                ),
            ),
            TrustedWorkKind.PREVIEW: TrustedDerivedQtBridge._preview_format(
                preview_size, complex_1d, complex_nd
            ),
        }

    @staticmethod
    def _preview_format(preview_size: int, complex_1d="magnitude", complex_nd="magnitude") -> WorkFormat:
        size = max(1, min(2_048, int(preview_size)))
        return WorkFormat(
            TRUSTED_DERIVED_RENDERER_VERSION,
            RenderingOptions.from_mapping({"height": size, "width": size,
                                           "complex_1d": complex_1d, "complex_nd": complex_nd}),
        )

    @QtCore.pyqtSlot()
    def _reap_retiring(self) -> None:
        self._require_owner()
        remaining: list[TrustedWorkCoordinator] = []
        for coordinator in self._retiring:
            coordinator.poll()
            if not coordinator.wait_closed(0.0):
                remaining.append(coordinator)
        self._retiring = remaining
        if not remaining:
            self._retire_timer.stop()

    def _require_owner(self) -> None:
        if (
            threading.get_ident() != self._owner_thread_id
            or QtCore.QThread.currentThread() != self.thread()
        ):
            raise RuntimeError(
                "TrustedDerivedQtBridge must mutate state on its Qt owner thread."
            )


__all__ = ["TrustedDerivedQtBridge"]
