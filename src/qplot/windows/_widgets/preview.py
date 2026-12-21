import json
import sqlite3
import threading
from collections import OrderedDict
from fractions import Fraction
from math import isfinite
from time import monotonic
from weakref import finalize

import numpy as np
from PyQt6 import QtCore, QtGui, sip
from PyQt6 import QtWidgets as qtw

from qplot.datahandling._sqlite_identifiers import (
    quote_identifier_text as _sqlite_identifier,
)
from qplot.datahandling.dimensions import (
    MAX_SUPPORTED_PLOT_DIMENSIONS,
    MAX_VIEWER_DIMENSIONS,
    unsupported_plot_message,
)
from qplot.datahandling.file_identity import (
    DatabaseInstance,
    database_instances_differ,
)
from qplot.datahandling.file_identity import (
    database_instance as capture_database_instance,
)
from qplot.datahandling.heatmap_reduction import (
    grouped_means,
    planned_group,
    snapshot_planned_axes,
    spatial_group,
)
from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.datahandling.readonly import (
    DatabaseInstanceChangedError,
    quarantine_wal_for_replaced_database,
    sqlite_read_only_connection,
)
from qplot.datahandling.trusted_presentation import bounded_presentation_error
from qplot.diagnostics import log_exception
from qplot.tools.heatmap_gridding import (
    axis_cell_indices,
    exact_axis_indices,
    mean_grid,
    planned_axis_groupings,
    unique_coordinate_grid,
)
from qplot.tools.preview_raster import (
    ASCENDING,
    MIN_DIRECTION_VALUES,
    UNKNOWN_DIRECTION,
    direction_from_ends,
    display_grid,
    normalised_position,
    planned_axis_frame,
    sweep_direction,
    viridis_rgb_grid,
)

from .._dragdrop import make_run_previews_mime
from ._preview_controller import (
    PREVIEW_PLOTTED_PRIORITY,
    PREVIEW_REMAINING_PRIORITY,
    PREVIEW_SELECTED_PRIORITY,
    PREVIEW_SELECTED_THUMBNAIL_PRIORITY,
    PREVIEW_VISIBLE_PRIORITY,
    PreviewController,
    is_thumbnail_priority,
)
from ._preview_selection import (
    active_preview_labels,
    preview_key,
    preview_menu_token,
    select_preview,
    selected_preview_targets,
)
from ._preview_ui import PreviewQtHost
from ._run_formatting import preview_title as _preview_title
from ._run_formatting import preview_tooltip_text

PREVIEW_SIZE = 200
PREVIEW_THUMBNAIL_SIZE = 64
PREVIEW_FAILURE_MESSAGE = "Preview failed. Reselect the run or press Refresh to retry."
PREVIEW_BACKGROUND_COLOR = "#f4f7fb"
UNLOADED_PREVIEW_STYLE = (
    "QLabel { color: #808080; border: 1px solid #a0a0a0;"
    " background-color: rgba(128, 128, 128, 24); }"
)
PREVIEW_HEIGHT_PADDING = 48
COLLAPSE_MINIMUM_RATIO = 0.25
MAX_PREVIEW_ROWS = 50_000
MAX_PREVIEW_GRID_CELLS = 250_000
MAX_PREVIEW_DEPENDENCIES = 8_192
PREVIEW_SAMPLES_PER_CELL = 4
PREVIEW_ROWID_CHUNK = 900
PREVIEW_MAX_ACTIVE_WORKERS = 2
PREVIEW_SQL_PROGRESS_OPCODES = 1_000
PREVIEW_SELECTED_PROPERTY = "previewSelected"
PREVIEW_CACHE_MAX_BYTES = 128 * 1024 * 1024
PREVIEW_CACHE_MAX_ENTRIES = 512


def _bounded_preview_error(error):
    """Detach traceback state before a preview failure crosses into Qt."""

    if error is None:
        return None
    message = bounded_presentation_error(error)
    if isinstance(error, DatabaseInstanceChangedError):
        return DatabaseInstanceChangedError(message)
    return message


def _raise_if_preview_aborted(is_cancelled=None, deadline=None):
    if is_cancelled is not None and is_cancelled():
        raise InterruptedError("Preview generation cancelled.")
    if deadline is not None and monotonic() >= deadline:
        raise TimeoutError("Preview generation deadline exceeded.")


def _preview_abort_requested(is_cancelled=None, deadline=None):
    return bool(
        (is_cancelled is not None and is_cancelled())
        or (deadline is not None and monotonic() >= deadline)
    )


class _PreviewDatabaseBinding:
    """Share one monotonically promoted source baseline across preview workers."""

    def __init__(self, database_instance):
        self._database_instance = database_instance
        self._lock = threading.RLock()

    @property
    def database_instance(self):
        with self._lock:
            return self._database_instance

    def require_current(self):
        with self._lock:
            self._database_instance = _require_current_preview_database_instance(
                self._database_instance,
            )
            return self._database_instance


class PreviewTab(qtw.QWidget):
    """
    Displays background-generated preview images for database runs.

    """
    plotRequested = QtCore.pyqtSignal(str)
    exportRequested = QtCore.pyqtSignal(str)
    batchExportRequested = QtCore.pyqtSignal(object)
    statsRequested = QtCore.pyqtSignal(str)
    previewsReady = QtCore.pyqtSignal(str, object)
    previewGenerationChanged = QtCore.pyqtSignal(str, bool)
    databaseReplaced = QtCore.pyqtSignal(str)

    def __init__(
            self,
            *args,
            preview_size=PREVIEW_SIZE,
            cache_max_entries=None,
            cache_max_bytes=None,
            ):
        super().__init__(*args)

        self.preview_size = int(preview_size or PREVIEW_SIZE)
        self.complex_modes = ("magnitude", "magnitude")
        self._cache_max_entries = (
            None if cache_max_entries is None else int(cache_max_entries)
        )
        self._cache_max_bytes = (
            None if cache_max_bytes is None else int(cache_max_bytes)
        )
        if self._cache_max_entries is not None and self._cache_max_entries < 1:
            raise ValueError("cache_max_entries must be positive")
        if self._cache_max_bytes is not None and self._cache_max_bytes < 1:
            raise ValueError("cache_max_bytes must be positive")
        self._update_minimum_height()
        self.database_path = ""
        self.database_instance: DatabaseInstance | None = None
        self._database_binding: _PreviewDatabaseBinding | None = None
        controller = PreviewController(PreviewQtHost(self), max_workers=PREVIEW_MAX_ACTIVE_WORKERS)
        self._preview_controller = controller
        # Keep cleanup alive independently of widget/controller cycles. Native
        # deletion and Python collection share the same one-shot cancellation.
        self.destroyed.connect(finalize(self, controller.reset, close=True))
        self.current_guid = None
        self.run_metadata = {}
        self.cache = OrderedDict()
        self.thumbnail_cache = OrderedDict()
        self._plot_previews = {}
        self.cache_bytes = 0
        self.errors = {}
        self.thumbnail_errors = {}
        self._explicit_guids: set[str] = set()
        self.metadata_signatures = {}
        self._preview_active = True
        self._trusted_derived_mode = False

        # A widget-owned QThreadPool waits for its runnables in the QObject
        # destructor.  If a Python QRunnable needs the GIL while SIP is
        # deleting this widget, both threads can wait forever.  The shared Qt
        # pool outlives the widget, so deletion never waits on preview work.
        thread_pool = QtCore.QThreadPool.globalInstance()
        if thread_pool is None:
            raise RuntimeError("Qt global thread pool is unavailable")
        self.thread_pool = thread_pool

        self.scroll_area = qtw.QScrollArea()
        self.scroll_area.setWidgetResizable(True)

        self.content = qtw.QWidget()
        self.content_layout = qtw.QHBoxLayout()
        self.content_layout.setContentsMargins(8, 8, 8, 8)
        self.content_layout.setSpacing(8)
        self.content_layout.addStretch()
        self.content.setLayout(self.content_layout)
        self.scroll_area.setWidget(self.content)

        layout = qtw.QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.scroll_area)
        self.setLayout(layout)

        self._show_message("Select a run")


    @property
    def generation(self):
        return self._preview_controller.generation

    @property
    def queue(self):
        return self._preview_controller.queue

    @property
    def active(self):
        return self._preview_controller.active

    @property
    def _workers(self):
        return self._preview_controller.workers

    @property
    def _active_priorities(self):
        return self._preview_controller.priorities

    @property
    def _start_scheduled(self):
        return self._preview_controller.scheduled

    @property
    def _shutting_down(self):
        return self._preview_controller.closed

    def shutdown(self):
        """Stop scheduling preview work without waiting for active queries."""
        if not self._shutting_down:
            self._explicit_guids.clear()
            self._preview_controller.reset(close=True)


    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)


    def preferred_tab_height(self):
        return self.preview_size + PREVIEW_HEIGHT_PADDING


    def _update_minimum_height(self):
        self.setMinimumHeight(
            max(1, round(self.preferred_tab_height() * COLLAPSE_MINIMUM_RATIO))
            )


    def has_database(self, database_path):
        return bool(database_path) and self.database_path == database_path


    def set_preview_size(self, preview_size):
        preview_size = int(preview_size)
        if preview_size == self.preview_size:
            return

        self.preview_size = preview_size
        self._plot_previews = {}
        self._update_minimum_height()
        if self._trusted_derived_mode:
            self.cache = OrderedDict()
            self.cache_bytes = 0
            self.errors = {}
            if self.current_guid:
                self._show_message("Generating preview...")
            return
        self._preview_controller.reset()
        self.cache = OrderedDict()
        self.cache_bytes = 0
        self.errors = {}
        self.metadata_signatures = {
            guid: self._metadata_signature(metadata)
            for guid, metadata in self.run_metadata.items()
            }

        if self.current_guid:
            self._show_message("Generating preview...")
            self._enqueue(
                self.current_guid,
                priority=PREVIEW_SELECTED_PRIORITY,
                allow_active=True,
                )
        for guid in self._explicit_guids:
            self._enqueue(guid, priority=PREVIEW_PLOTTED_PRIORITY)
        self._schedule_start_next()


    def set_complex_preferences(self, modes):
        modes = tuple(modes)
        if modes == self.complex_modes:
            return False
        self.complex_modes = modes
        if self._trusted_derived_mode:
            return True  # The bridge owns format invalidation and scheduling.
        current_guid = self.current_guid
        self.set_database_runs(self.database_path, dict(self.run_metadata))
        if current_guid:
            self.set_current_guid(current_guid)
        return True


    def set_database_runs(self, database_path, runs):
        self._preview_controller.reset()
        self._trusted_derived_mode = False
        self.database_instance = _preview_database_instance(database_path)
        self._database_binding = (
            _PreviewDatabaseBinding(self.database_instance)
            if self.database_instance is not None
            else None
        )
        self.database_path = (
            self.database_instance.logical_path
            if self.database_instance is not None
            else ""
        )
        self.current_guid = None
        self.run_metadata = self._normalise_runs(runs)
        self.cache = OrderedDict()
        self.thumbnail_cache = OrderedDict()
        self._plot_previews = {}
        self.cache_bytes = 0
        self.errors = {}
        self.thumbnail_errors = {}
        self._explicit_guids = set()
        self.metadata_signatures = {
            guid: self._metadata_signature(metadata)
            for guid, metadata in self.run_metadata.items()
            }

        self._show_message("Select a run")


    def set_trusted_derived_runs(self, runs):
        """Bind plain run identities without enabling the legacy producer."""

        self._preview_controller.reset()
        self._trusted_derived_mode = True
        self.database_instance = None
        self._database_binding = None
        self.database_path = ""
        self.current_guid = None
        self.run_metadata = self._normalise_runs(runs)
        self.cache = OrderedDict()
        self.thumbnail_cache = OrderedDict()
        self._plot_previews = {}
        self.cache_bytes = 0
        self.errors = {}
        self.thumbnail_errors = {}
        self._explicit_guids = set()
        self.metadata_signatures = {}
        self._show_message("Select a run")


    def add_trusted_derived_runs(self, runs):
        """Append bridge-owned run metadata without scheduling legacy work."""

        if not self._trusted_derived_mode:
            return
        for guid, metadata in self._normalise_runs(runs).items():
            old = self.run_metadata.get(guid)
            if old is not None and self._metadata_signature(old) != self._metadata_signature(metadata):
                # The first metadata result can arrive after the plot. Keep
                # only images of the very same completed physical prefix.
                count = metadata.get("result_count")
                partial = self._plot_previews.get(guid, {})
                if not (
                    old.get("result_count") is None
                    and old.get("result_table_name") == metadata.get("result_table_name")
                    and metadata.get("is_completed")
                    and type(count) is int
                    and all(p.get("_completed_result_count") == count for p in partial.values())
                ):
                    self.discard_plot_previews(guid)
            self.run_metadata[guid] = metadata


    def refresh_trusted_derived_runs(self, runs):
        """Refresh an unchanged trusted binding without discarding its LRU."""

        if not self._trusted_derived_mode:
            self.set_trusted_derived_runs(runs)
            return
        normalised = self._normalise_runs(runs)
        valid_guids = set(normalised)
        for guid in tuple(self.cache):
            if guid not in valid_guids:
                self._drop_cached(guid)
            elif (
                any(p.get("_from_plot") for p in self.cache[guid])
                and self._metadata_signature(self.run_metadata.get(guid, {}))
                != self._metadata_signature(normalised[guid])
            ):
                self._drop_cached(guid)
        for guid in tuple(self._plot_previews):
            if (
                guid not in valid_guids
                or self._metadata_signature(self.run_metadata.get(guid, {}))
                != self._metadata_signature(normalised[guid])
            ):
                self._plot_previews.pop(guid, None)
        self.errors = {
            guid: error
            for guid, error in self.errors.items()
            if guid in valid_guids
        }
        self.run_metadata = normalised
        if self.current_guid not in valid_guids:
            self.clear_current_run()


    def trusted_preview_needs_replay(self, guid):
        """Return whether a selected trusted preview was evicted or never seen."""

        exact_guid = str(guid or "")
        return bool(
            self._trusted_derived_mode
            and exact_guid in self.run_metadata
            and exact_guid not in self.cache
            and exact_guid not in self.errors
        )


    def discard_trusted_previews(self):
        """Release decoded previews after a trusted render-format change."""

        if not self._trusted_derived_mode:
            return
        self.cache = OrderedDict()
        self._plot_previews = {}
        self.cache_bytes = 0
        self.errors = {}
        if self.current_guid:
            self._show_message("Generating preview...")


    def publish_trusted_previews(self, guid, previews, *, error=None):
        """Accept GUI-thread decoded Stage 5B images through one UI path."""

        if not self._trusted_derived_mode or self._shutting_down:
            return
        guid = str(guid or "")
        if not guid or guid not in self.run_metadata:
            return
        if error:
            self.errors[guid] = str(error)
            self._drop_cached(guid)
        else:
            self.errors.pop(guid, None)
            previews = self.fill_plot_placeholders(guid, list(previews or []))
            self._store_cached(guid, previews)
            self._plot_previews.pop(guid, None)
        if guid != self.current_guid:
            return
        if error:
            self._show_message("Preview unavailable", str(error))
        else:
            self._show_previews(previews)

    def fill_plot_placeholders(self, guid, previews):
        """Keep real background images and fill unavailable measurements individually."""
        plotted = {
            p["parameter"]: p for p in self.cache.get(guid, ()) if p.get("_from_plot")
        }
        plotted.update(self._plot_previews.get(guid, {}))
        if not plotted:
            return previews
        if not previews:
            return list(plotted.values())
        return [
            plotted.get(p.get("parameter"), p) if p.get("unsupported") else p
            for p in previews
        ]

    def publish_plot_preview(self, guid, preview):
        """Use an unmodified plot when its run preview is pending or unavailable."""

        guid = str(guid or "")
        parameter = str(preview.get("parameter") or "")
        if (
            self._shutting_down or not guid or not parameter
            or guid not in self.run_metadata or preview.get("image") is None
        ):
            return
        plotted = dict(preview, _from_plot=True)
        cached = self.cache.get(guid)
        if cached is not None:
            if cached and not any(
                p.get("parameter") == parameter and p.get("unsupported") for p in cached
            ):
                return
            previews = [
                plotted if p.get("parameter") == parameter else p for p in cached
            ] or [plotted]
            self._store_cached(guid, previews)
        else:
            partial = self._plot_previews.setdefault(guid, {})
            partial[parameter] = plotted
            previews = list(partial.values())
        generation = self.generation
        self.previewsReady.emit(guid, previews)
        if generation != self.generation or guid != self.current_guid:
            return
        if cached is not None:
            if self.cache.get(guid) is previews:
                self._show_previews(previews)
        elif self._plot_previews.get(guid) is partial:
            self._show_previews(previews)

    def discard_plot_previews(self, guid):
        """Forget a plot image after its trusted source changes."""

        guid = str(guid or "")
        had_partial = self._plot_previews.pop(guid, None) is not None
        if any(p.get("_from_plot") for p in self.cache.get(guid, ())):
            self._drop_cached(guid)
        elif not had_partial:
            return False
        if guid == self.current_guid and guid not in self.cache:
            self._show_message("Generating preview...")
        return True


    def add_runs(self, runs, queue_previews=True):
        if self._trusted_derived_mode:
            self.add_trusted_derived_runs(runs)
            return
        if not self.database_path:
            return

        for guid, metadata in self._normalise_runs(runs).items():
            signature = self._metadata_signature(metadata)
            old_signature = self.metadata_signatures.get(guid)
            changed = old_signature is not None and signature != old_signature
            self.run_metadata[guid] = metadata
            self.metadata_signatures[guid] = signature

            if changed:
                self._drop_cached(guid)
                self._plot_previews.pop(guid, None)
                self.thumbnail_cache.pop(guid, None)
                self.errors.pop(guid, None)
                self.thumbnail_errors.pop(guid, None)
                active_worker = self._workers.get((self.generation, guid))
                if active_worker is not None:
                    self._preview_controller.cancel_worker(active_worker)

            if queue_previews and guid == self.current_guid and guid not in self.thumbnail_errors:
                self._enqueue(
                    guid,
                    priority=PREVIEW_REMAINING_PRIORITY,
                    allow_active=changed,
                    )
        self._start_next()


    def set_current_run(self, dataset):
        self.set_current_guid(getattr(dataset, "guid", None))


    def set_current_guid(self, guid, *, retry_failed=False):
        """Select a preview by its plain run GUID without a DataSet object."""
        if not guid:
            self.clear_current_run()
            return

        guid = str(guid)
        retry_failed = retry_failed or guid != self.current_guid
        self.current_guid = guid
        if self._trusted_derived_mode:
            if guid not in self.run_metadata:
                self._show_message("No preview available")
            elif guid in self.cache:
                self._show_previews(self._cached_previews(guid))
            elif guid in self._plot_previews:
                self._show_previews(list(self._plot_previews[guid].values()))
            elif guid in self.errors:
                self._show_message("Preview unavailable", self.errors[guid])
            else:
                self._show_message("Generating preview...")
            return
        if not self.database_path or guid not in self.run_metadata:
            self._show_message("No preview available")
            return

        thumbnail_error = self.thumbnail_errors.get(guid)
        error = thumbnail_error or self.errors.get(guid)
        if error:
            if not retry_failed:
                self._show_preview_failure(error)
                return
            self.thumbnail_errors.pop(guid, None)
            self.errors.pop(guid, None)
        priority = (
            PREVIEW_SELECTED_PRIORITY if guid in self.thumbnail_cache
            else PREVIEW_SELECTED_THUMBNAIL_PRIORITY
        )
        if guid in self.cache:
            self._show_previews(self._cached_previews(guid))
            if not thumbnail_error:
                return
        elif guid in self._plot_previews:
            self._show_previews(list(self._plot_previews[guid].values()))
            if not thumbnail_error:
                priority = PREVIEW_SELECTED_PRIORITY
        else:
            self._show_message("Retrying preview..." if error else "Generating preview...")

        self._enqueue(guid, priority=priority)
        self._start_next()

    def retry_failed_current_preview(self):
        guid = self.current_guid
        if guid in self.thumbnail_errors or guid in self.errors:
            self.set_current_guid(guid, retry_failed=True)

    def _show_preview_failure(self, error):
        guid = self.current_guid
        if guid in self.cache:
            self._show_previews(self._cached_previews(guid))
        elif guid in self._plot_previews:
            self._show_previews(list(self._plot_previews[guid].values()))
        else:
            self._show_message(PREVIEW_FAILURE_MESSAGE, error)


    def set_preview_active(self, active):
        """Generate the selected full-size preview only when it can be seen."""
        self._preview_active = bool(active)
        if not self._preview_active or not self.current_guid:
            return
        self.set_current_guid(self.current_guid)


    def clear_current_run(self):
        self.current_guid = None
        self._show_message("Select a run")


    def show_trusted_live_placeholder(self):
        """Retain the trusted selection while its bridge result is pending."""

        if self._trusted_derived_mode and self.current_guid:
            self._show_message("Generating preview...")
            return
        self.current_guid = None
        self._show_message("Preview deferred for trusted live access until Stage 5")


    def _normalise_runs(self, runs):
        if not runs:
            return {}

        out = {}
        for run_id, metadata in runs.items():
            guid = metadata.get("guid")
            if not guid:
                continue

            run_metadata = dict(metadata)
            run_metadata["run_id"] = run_id
            out[guid] = run_metadata
        return out


    def _metadata_signature(self, metadata):
        return tuple(
            _signature_value(metadata.get(key))
            for key in (
                "result_table_name",
                "result_count",
                "run_description",
                "measure_parameters",
                "sweep_parameters",
                "setpoint_shape",
                "point_shape",
                )
            )


    def prioritize_runs(self, selected_run_ids=None, visible_run_ids=None):
        if not self.database_path:
            return

        selected_guids = self._guids_for_run_ids(selected_run_ids)
        if self.current_guid and self.current_guid not in selected_guids:
            selected_guids.insert(0, self.current_guid)
        visible_guids = [
            guid for guid in self._guids_for_run_ids(visible_run_ids)
            if guid not in selected_guids
            ]
        selected_thumbnail_guids = [
            guid for guid in selected_guids
            if guid not in self.thumbnail_cache
            ]
        selected_preview_guids = [
            guid for guid in selected_guids
            if guid in self.thumbnail_cache
            ]
        visible_thumbnail_guids = [
            guid for guid in visible_guids
            if guid not in self.thumbnail_cache
            ]
        visible_preview_guids = [
            guid for guid in visible_guids
            if guid in self.thumbnail_cache
            ]

        requested_priorities = {
            guid: PREVIEW_VISIBLE_PRIORITY
            for guid in visible_thumbnail_guids
            }
        requested_priorities.update({
            guid: PREVIEW_SELECTED_PRIORITY
            for guid in selected_preview_guids
            })
        requested_priorities.update({
            guid: PREVIEW_SELECTED_THUMBNAIL_PRIORITY
            for guid in selected_thumbnail_guids
            })
        requested_priorities.update({
            guid: PREVIEW_REMAINING_PRIORITY
            for guid in visible_preview_guids
            })
        for guid in self._explicit_guids:
            requested_priorities[guid] = max(
                PREVIEW_PLOTTED_PRIORITY,
                requested_priorities.get(guid, PREVIEW_PLOTTED_PRIORITY),
            )
        requested_guids = set(requested_priorities)
        self._preview_controller.retain_queued(requested_guids)

        for active_key in tuple(self.active):
            generation, guid = active_key
            if generation != self.generation:
                continue

            requested_priority = requested_priorities.get(guid)
            worker = self._workers.get(active_key)
            if requested_priority is None:
                if worker is not None:
                    self._preview_controller.cancel_worker(worker)
                continue

            if (
                    worker is not None
                    and getattr(worker, "is_cancelled", lambda: False)()
                    ):
                self._preview_controller.set_priority(active_key, requested_priority)
                self._enqueue(
                    guid,
                    priority=requested_priority,
                    allow_active=True,
                    )
                continue

            active_priority = self._active_priorities.get(
                active_key,
                PREVIEW_VISIBLE_PRIORITY,
                )
            if requested_priority > active_priority:
                # A visible job that becomes selected already contains exactly
                # the work the interactive slot would perform.
                self._preview_controller.set_priority(active_key, requested_priority)
            elif requested_priority < active_priority:
                # Release the interactive role when selection moves.  Queue
                # the old run again as background work because cancellation
                # can interrupt its current SQL statement.
                if worker is not None:
                    self._preview_controller.cancel_worker(worker)
                self._preview_controller.set_priority(active_key, requested_priority)
                self._enqueue(
                    guid,
                    priority=requested_priority,
                    allow_active=True,
                    )

        for guid in selected_thumbnail_guids:
            self._enqueue(guid, priority=PREVIEW_SELECTED_THUMBNAIL_PRIORITY)
        for guid in selected_preview_guids:
            self._enqueue(guid, priority=PREVIEW_SELECTED_PRIORITY)
        for guid in visible_thumbnail_guids:
            self._enqueue(guid, priority=PREVIEW_VISIBLE_PRIORITY)
        for guid in visible_preview_guids:
            self._enqueue(guid, priority=PREVIEW_REMAINING_PRIORITY)
        for guid in self._explicit_guids:
            self._enqueue(guid, priority=PREVIEW_PLOTTED_PRIORITY)

        # Preserve the run-list viewport order for equal-priority visible
        # requests.  This also removes any accidental duplicate queue entries.
        ordered_guids = [
            *selected_thumbnail_guids,
            *selected_preview_guids,
            *visible_thumbnail_guids,
            *visible_preview_guids,
        ]
        prioritized_guids = set(ordered_guids)
        ordered_guids.extend(
            guid for guid in self._explicit_guids if guid not in prioritized_guids
            )
        self._preview_controller.order_queued(ordered_guids)

        self._preempt_for_higher_priority_request()
        self._start_next()


    def request_guids(self, guids):
        """Queue plotted runs until their preview generation completes."""
        if not self.database_path:
            return
        if isinstance(guids, (str, bytes)) or not hasattr(guids, "__iter__"):
            guids = [guids]

        for guid in guids:
            if not guid or guid not in self.run_metadata or guid in self.cache:
                continue

            self.errors.pop(guid, None)
            self._explicit_guids.add(guid)
            active_key = (self.generation, guid)
            worker = self._workers.get(active_key)
            if active_key not in self.active:
                self._enqueue(guid, priority=PREVIEW_PLOTTED_PRIORITY)
            elif (
                    worker is not None
                    and getattr(worker, "is_cancelled", lambda: False)()
                    ):
                self._enqueue(
                    guid,
                    priority=PREVIEW_PLOTTED_PRIORITY,
                    allow_active=True,
                    )
            else:
                self._preview_controller.set_priority(active_key, PREVIEW_PLOTTED_PRIORITY)

        self._start_next()


    def _guids_for_run_ids(self, run_ids):
        if run_ids is None:
            return []
        if isinstance(run_ids, (str, bytes)) or not hasattr(run_ids, "__iter__"):
            run_ids = [run_ids]

        lookup = self._run_id_lookup()
        guids = []
        seen = set()
        for run_id in run_ids:
            for key in self._run_id_keys(run_id):
                guid = lookup.get(key)
                if guid is None or guid in seen:
                    continue
                guids.append(guid)
                seen.add(guid)
                break
        return guids


    def _run_id_lookup(self):
        lookup: dict[int | str, str] = {}
        for guid, metadata in self.run_metadata.items():
            for key in self._run_id_keys(metadata.get("run_id")):
                lookup.setdefault(key, guid)
        return lookup


    def _run_id_keys(self, run_id):
        if run_id is None:
            return []

        keys = []

        def add(value):
            if value not in keys:
                keys.append(value)

        add(run_id)
        try:
            int_run_id = int(run_id)
        except (TypeError, ValueError):
            add(str(run_id))
        else:
            add(int_run_id)
            add(str(int_run_id))
        return keys


    def _enqueue_all(self, priority=PREVIEW_REMAINING_PRIORITY):
        for guid in self.run_metadata:
            self._enqueue(guid, priority=priority)


    def _enqueue(self, guid, priority=0, allow_active=False):
        if self._shutting_down:
            return
        is_thumbnail = is_thumbnail_priority(priority)
        if is_thumbnail and guid in self.thumbnail_cache:
            return
        if not is_thumbnail and guid in self.cache:
            return
        if guid in (self.thumbnail_errors if is_thumbnail else self.errors):
            return
        if (self.generation, guid) in self.active and not allow_active:
            return
        if guid not in self.run_metadata:
            return
        if not self.database_path:
            return

        self._preview_controller.enqueue(guid, priority, allow_active=allow_active)


    def _cancel_workers(self):
        self._preview_controller.cancel_workers()


    def _preempt_for_higher_priority_request(self):
        self._preview_controller.preempt()


    def _cached_previews(self, guid):
        previews = self.cache.pop(guid)
        self.cache[guid] = previews
        return previews


    def _drop_cached(self, guid):
        previews = self.cache.pop(guid, None)
        if previews is not None:
            self.cache_bytes = max(
                0,
                self.cache_bytes - self._preview_bytes(previews),
                )


    def _store_cached(self, guid, previews):
        self._drop_cached(guid)
        self.cache[guid] = previews
        self.cache_bytes += self._preview_bytes(previews)
        max_entries = (
            PREVIEW_CACHE_MAX_ENTRIES
            if self._cache_max_entries is None
            else self._cache_max_entries
        )
        max_bytes = (
            PREVIEW_CACHE_MAX_BYTES
            if self._cache_max_bytes is None
            else self._cache_max_bytes
        )
        while (
                len(self.cache) > max_entries
                or self.cache_bytes > max_bytes
                ):
            evict_guid = next(
                (cached_guid for cached_guid in self.cache if cached_guid != self.current_guid),
                None,
                )
            if evict_guid is None:
                evict_guid = next(iter(self.cache), None)
            if evict_guid is None:
                break
            self._drop_cached(evict_guid)


    @staticmethod
    def _preview_bytes(previews):
        total = 0
        for preview in previews or []:
            image = preview.get("image") if isinstance(preview, dict) else None
            size_in_bytes = getattr(image, "sizeInBytes", None)
            if callable(size_in_bytes):
                total += max(0, int(size_in_bytes()))
        return total


    def _schedule_start_next(self):
        self._preview_controller.schedule()


    def _start_next(self):
        self._preview_controller.pump()


    @QtCore.pyqtSlot(object, int, str, object, object)
    def _worker_signal_finished(self, worker, generation, guid, previews, error):
        self._worker_finished(generation, guid, previews, error, worker)


    def _worker_finished(
            self,
            generation,
            guid,
            previews,
            error,
            completed_worker=None,
            ):
        self._preview_controller.finish(generation, guid, completed_worker, previews, error)


    def _publish_preview(self, job, previews, error):
        generation, guid = job.key
        worker = job.worker
        completed_priority = job.priority
        if isinstance(error, DatabaseInstanceChangedError):
            self._database_was_replaced(worker.database_instance)
            return

        try:
            self.database_instance = worker.require_current_database_instance()
        except DatabaseInstanceChangedError:
            self._database_was_replaced(worker.database_instance)
            return

        is_thumbnail = job.is_thumbnail
        if not is_thumbnail:
            self._explicit_guids.discard(guid)
        if error:
            (self.thumbnail_errors if is_thumbnail else self.errors)[guid] = str(error)
        else:
            previews = self.fill_plot_placeholders(guid, previews)
            if is_thumbnail:
                self.thumbnail_cache[guid] = previews
                if (
                        guid == self.current_guid
                        or completed_priority
                        == PREVIEW_SELECTED_THUMBNAIL_PRIORITY
                        ):
                    self._enqueue(guid, priority=PREVIEW_SELECTED_PRIORITY, allow_active=True)
                else:
                    self._enqueue(guid, priority=PREVIEW_REMAINING_PRIORITY, allow_active=True)
            else:
                self._store_cached(guid, previews)
                self._plot_previews.pop(guid, None)

        # Cache/error mutation can yield to test hooks and future Qt-facing
        # helpers.  Revalidate at the actual publication boundary so a sidecar
        # swap in that window clears the just-staged state before any signal or
        # selected-preview render can expose it.
        try:
            self.database_instance = worker.require_current_database_instance()
        except DatabaseInstanceChangedError:
            self._database_was_replaced(worker.database_instance)
            return

        if not error:
            self.previewsReady.emit(guid, previews)

            # Qt signals are direct for the ordinary same-thread connection.
            # A receiver can therefore change the selected database generation
            # or replace a sidecar before control returns here.  Revalidate at
            # that yield boundary before rendering the selected preview.
            if generation != self.generation:
                return
            try:
                current_instance = worker.require_current_database_instance()
            except DatabaseInstanceChangedError:
                self._database_was_replaced(worker.database_instance)
                return
            if generation != self.generation:
                return
            self.database_instance = current_instance

        if guid == self.current_guid and (not is_thumbnail or error):
            if error:
                self._show_preview_failure(str(error))
            else:
                self._show_previews(previews)

            # Rendering mutates several widgets.  Treat it as another
            # publication boundary so a replacement observed from a widget
            # hook cannot leave stale pixels/cache visible when this callback
            # returns.
            if generation != self.generation:
                return
            try:
                current_instance = worker.require_current_database_instance()
            except DatabaseInstanceChangedError:
                self._database_was_replaced(worker.database_instance)
                return
            if generation != self.generation:
                return
            self.database_instance = current_instance



    def _database_was_replaced(self, replaced_instance):
        """Discard stale previews and ask MainWindow to reload the source."""
        replaced_path = replaced_instance.logical_path
        self._preview_controller.reset()
        self.database_path = ""
        self.database_instance = None
        self._database_binding = None
        self.current_guid = None
        self.run_metadata = {}
        self.cache = OrderedDict()
        self.thumbnail_cache = OrderedDict()
        self._plot_previews = {}
        self.cache_bytes = 0
        self.errors = {}
        self.thumbnail_errors = {}
        self._explicit_guids = set()
        self.metadata_signatures = {}
        self._show_message("Database replaced; reloading previews...")
        self.databaseReplaced.emit(replaced_path)


    def preview_selection_labels(self):
        labels = []
        for index in range(self.content_layout.count()):
            item = self.content_layout.itemAt(index)
            card = item.widget() if item is not None else None
            if isinstance(card, PreviewCard):
                labels.extend(card.findChildren(PreviewImageLabel))
        return labels


    def _clear_layout(self):
        selected = {preview_key(label) for label in self.preview_selection_labels()
                    if label._selected}
        while self.content_layout.count():
            item = self.content_layout.takeAt(0)
            if item is None:
                continue
            widget = item.widget()
            if widget is not None:
                for label in widget.findChildren(PreviewImageLabel):
                    label._preview_retired = True
                widget.hide()
                widget.setParent(self)
                widget.deleteLater()
        return selected


    def _show_message(self, message, tooltip=None):
        self._clear_layout()
        if message in ("Generating preview...", "Retrying preview..."):
            metadata = self.run_metadata.get(self.current_guid, {})
            for dimension in preview_placeholder_dimensions(metadata) or [None]:
                placeholder = qtw.QLabel(f"{dimension}D" if dimension else "")
                placeholder.setObjectName("previewPlaceholder")
                placeholder.setFixedSize(self.preview_size, self.preview_size)
                placeholder.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
                placeholder.setFrameShape(qtw.QFrame.Shape.Box)
                if dimension in (1, 2):
                    placeholder.setStyleSheet(UNLOADED_PREVIEW_STYLE)
                placeholder.setToolTip(message)
                placeholder.setAccessibleName(
                    f"{dimension}D preview pending" if dimension else "Preview pending"
                )
                self.content_layout.addWidget(placeholder)
        label = qtw.QLabel(message)
        label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        label.setMinimumHeight(120)
        if tooltip:
            label.setToolTip(tooltip)
        self.content_layout.addWidget(label)
        self.content_layout.addStretch()


    def _show_previews(self, previews):
        selected = self._clear_layout()

        if not previews:
            self._show_message("No 1D or 2D previews")
            return

        for preview in previews:
            card = PreviewCard(preview, self.preview_size, self.current_guid, self)
            card.plotRequested.connect(self.plotRequested)
            card.exportRequested.connect(self.exportRequested)
            card.statsRequested.connect(self.statsRequested)
            self.content_layout.addWidget(card)
        self.content_layout.addStretch()
        for label in self.preview_selection_labels():
            label.set_selected(preview_key(label) in selected)


class PreviewCard(qtw.QWidget):
    plotRequested = QtCore.pyqtSignal(str)
    exportRequested = QtCore.pyqtSignal(str)
    statsRequested = QtCore.pyqtSignal(str)

    def __init__(self, preview, preview_size, guid=None, *args):
        super().__init__(*args)
        self.parameter = preview.get("parameter", "")

        if preview.get("unsupported"):
            label = unsupported_preview_label(
                preview,
                preview_size,
                "previewUnsupported",
                )
            label.guid = str(guid or "")
            label.plotRequested.connect(self.plotRequested)
            label.exportRequested.connect(self.exportRequested)
            label.statsRequested.connect(self.statsRequested)
            layout = qtw.QHBoxLayout()
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(label)
            self.setLayout(layout)
            return

        image = DraggablePreviewImageLabel(
            guid,
            self.parameter,
            preview.get("axes") or [],
            )
        image.setObjectName("previewImage")
        image.setFixedSize(preview_size, preview_size)
        image.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        image.setPixmap(QtGui.QPixmap.fromImage(preview["image"]))
        image.setToolTip(preview_tooltip_text(preview))
        image.set_preview_accessibility(preview["title"])
        image.set_complex_dataset(preview.get("complex", False))
        image.plotRequested.connect(self.plotRequested)
        image.exportRequested.connect(self.exportRequested)
        image.statsRequested.connect(self.statsRequested)

        layout = qtw.QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(image)
        self.setLayout(layout)


class PreviewImageLabel(qtw.QLabel):
    plotRequested = QtCore.pyqtSignal(str)
    exportRequested = QtCore.pyqtSignal(str)
    statsRequested = QtCore.pyqtSignal(str)

    def __init__(self, parameter, *args, plot_supported=True):
        super().__init__(*args)
        self.parameter = parameter
        self.guid = ""
        self._qplot_preview_label = True
        self._preview_retired = False
        self.plot_supported = plot_supported
        self._selected = False
        self._complex_dataset = False
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        self.setProperty(PREVIEW_SELECTED_PROPERTY, False)
        self.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.DefaultContextMenu)
        self.set_preview_accessibility(parameter)


    def set_preview_accessibility(self, title=None):
        title = str(title or self.parameter or "").strip()
        accessible_name = f"Plot preview: {title}" if title else "Plot preview"
        self.setAccessibleName(accessible_name)
        self.setAccessibleDescription(
            "Ctrl/Cmd-click to select several thumbnails; Shift-click selects a range. "
            "Drag a highlighted thumbnail to add the selection to a plot. "
            "Press Enter to plot; Space toggles selection. "
            "Press Menu or Shift+F10 for plot, export and statistics actions."
            if self.plot_supported else
            "Ctrl/Cmd-click to select several thumbnails; Shift-click selects a range. "
            "Press Menu or Shift+F10 for CSV export and statistics. Plotting is unavailable."
            )


    def set_selected(self, selected):
        self._selected = bool(selected)
        self.setProperty(PREVIEW_SELECTED_PROPERTY, self._selected)
        self.update()


    def set_complex_dataset(self, complex_dataset):
        self._complex_dataset = bool(complex_dataset)
        self.setProperty("complexDataset", self._complex_dataset)
        description = self.accessibleDescription().removeprefix("Complex-valued measurement. ")
        self.setAccessibleDescription(
            ("Complex-valued measurement. " if self._complex_dataset else "") + description
        )
        self.update()


    def select_preview(self, *, modifiers=QtCore.Qt.KeyboardModifier.NoModifier,
                       preserve=False):
        select_preview(self, modifiers=modifiers, preserve=preserve)


    def _selection_scope(self):
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, (PreviewTab, qtw.QTreeWidget)):
                return parent
            parent = parent.parentWidget()
        return self.window()


    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.parameter:
            self.select_preview(modifiers=event.modifiers())
            if event.modifiers() & (
                QtCore.Qt.KeyboardModifier.ControlModifier
                | QtCore.Qt.KeyboardModifier.MetaModifier
                | QtCore.Qt.KeyboardModifier.ShiftModifier
            ):
                # Thumbnail selection is independent of the table's row
                # selection. Do not toggle rows with the same modifier click.
                event.accept()
                return
        super().mousePressEvent(event)


    def paintEvent(self, event):
        super().paintEvent(event)

        painter = QtGui.QPainter(self)
        if self._complex_dataset:
            font = painter.font()
            font.setPixelSize(max(9, min(13, self.width() // 4)))
            painter.setFont(font)
            metrics = painter.fontMetrics()
            badge = QtCore.QRect(
                self.width() - metrics.horizontalAdvance("ℂ") - 5, 2,
                metrics.horizontalAdvance("ℂ") + 3, metrics.height(),
            )
            background = self.palette().color(QtGui.QPalette.ColorRole.Base)
            background.setAlpha(215)
            painter.fillRect(badge, background)
            painter.setPen(self.palette().color(QtGui.QPalette.ColorRole.Text))
            painter.drawText(badge, QtCore.Qt.AlignmentFlag.AlignCenter, "ℂ")
        if not self._selected:
            return
        color = self.palette().color(QtGui.QPalette.ColorRole.Highlight)
        rect = self.rect()
        border_width = 2
        painter.fillRect(rect.left(), rect.top(), rect.width(), border_width, color)
        painter.fillRect(
            rect.left(), rect.bottom() - border_width + 1,
            rect.width(), border_width, color,
            )
        painter.fillRect(rect.left(), rect.top(), border_width, rect.height(), color)
        painter.fillRect(
            rect.right() - border_width + 1, rect.top(),
            border_width, rect.height(), color,
            )


    def mouseDoubleClickEvent(self, event):
        if not self.plot_supported and event.button() == QtCore.Qt.MouseButton.LeftButton:
            # Ignoring this event lets the containing run table open every
            # measurement in the run instead of leaving this thumbnail inert.
            event.accept()
            return
        if self.plot_supported and event.button() == QtCore.Qt.MouseButton.LeftButton and self.parameter:
            self.plotRequested.emit(self.parameter)
            event.accept()
            return

        super().mouseDoubleClickEvent(event)


    def keyPressEvent(self, event):
        key = event.key()
        if key == QtCore.Qt.Key.Key_Space and self.parameter:
            self.select_preview(modifiers=QtCore.Qt.KeyboardModifier.ControlModifier)
            event.accept()
            return
        if self.plot_supported and self.parameter and key in (
                QtCore.Qt.Key.Key_Return,
                QtCore.Qt.Key.Key_Enter,
                ):
            self.select_preview()
            self.plotRequested.emit(self.parameter)
            event.accept()
            return

        context_menu_key = key == QtCore.Qt.Key.Key_Menu
        shift_f10 = (
            key == QtCore.Qt.Key.Key_F10
            and bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)
            )
        if self.parameter and (context_menu_key or shift_f10):
            self.select_preview(preserve=True)
            self._show_context_menu(self.mapToGlobal(self.rect().center()))
            event.accept()
            return

        super().keyPressEvent(event)


    def contextMenuEvent(self, event):
        if not self.parameter:
            super().contextMenuEvent(event)
            return

        self.select_preview(preserve=True)
        self._show_context_menu(event.globalPos())
        event.accept()


    def _show_context_menu(self, global_position):
        self.select_preview(preserve=True)
        scope = self._selection_scope()
        token = preview_menu_token(scope)
        targets = selected_preview_targets(scope)
        menu = qtw.QMenu(self)

        def is_current():
            return (not sip.isdeleted(self)
                    and not self._preview_retired
                    and self in active_preview_labels(scope)
                    and preview_menu_token(scope) == token)

        def execute_menu():
            try:
                menu.exec(global_position)
            finally:
                if not sip.isdeleted(menu):
                    menu.deleteLater()

        batch_signal = getattr(scope, "batchExportRequested", None)
        if len(targets) > 1 and batch_signal is not None:
            export_action = QtGui.QAction("Export selected measurements as CSV…", menu)
            menu.addAction(export_action)
            export_action.triggered.connect(
                lambda: batch_signal.emit(targets) if is_current() else None,
            )
            execute_menu()
            return

        plot_action = QtGui.QAction("&Plot", menu)
        plot_action.setEnabled(self.plot_supported)
        plot_action.triggered.connect(
            lambda: self.plotRequested.emit(self.parameter) if is_current() else None,
        )
        menu.addAction(plot_action)

        export_action = QtGui.QAction("Export this &measurement as CSV…", menu)
        export_action.triggered.connect(
            lambda: self.exportRequested.emit(self.parameter) if is_current() else None,
        )
        menu.addAction(export_action)

        stats_action = QtGui.QAction("Measurement &statistics…", menu)
        stats_action.setStatusTip("Show statistics for the whole recorded measurement.")
        stats_action.triggered.connect(
            lambda: self.statsRequested.emit(self.parameter) if is_current() else None,
        )
        menu.addAction(stats_action)

        execute_menu()


class DraggablePreviewImageLabel(PreviewImageLabel):
    dragFinished = QtCore.pyqtSignal()

    def __init__(self, guid, parameter, axes=None, *args, axes_pending=False):
        super().__init__(parameter, *args)
        self.guid = guid or ""
        self.axes = list(axes or [])
        self.axes_pending = axes_pending
        self.drag_active = False
        self._drag_start_pos = None
        self._collapse_selection_on_release = False
        if self.guid:
            self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)


    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.pos()
            self._collapse_selection_on_release = self._selected and not event.modifiers()
            if self._collapse_selection_on_release:
                # Defer a plain click on a selected item until release, so a
                # drag can keep the rest of the highlighted group.
                self.setFocus(QtCore.Qt.FocusReason.MouseFocusReason)
                event.accept()
                return
        super().mousePressEvent(event)


    def mouseReleaseEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            if self._collapse_selection_on_release:
                self.select_preview()
            self._collapse_selection_on_release = False
            self._drag_start_pos = None
        super().mouseReleaseEvent(event)


    def mouseMoveEvent(self, event):
        if not (
            event.buttons() & QtCore.Qt.MouseButton.LeftButton
            and self._drag_start_pos is not None
            and self.guid
            and self.parameter
            ):
            super().mouseMoveEvent(event)
            return

        distance = (event.pos() - self._drag_start_pos).manhattanLength()
        if distance < qtw.QApplication.startDragDistance():
            super().mouseMoveEvent(event)
            return

        self._start_drag()
        event.accept()


    def _start_drag(self):
        self.select_preview(preserve=True)
        labels = [label for label in active_preview_labels(self._selection_scope()) if label._selected]
        if not labels:
            labels = [self]
        previews = [{"guid": label.guid, "parameter": label.parameter,
                     "axes": getattr(label, "axes", []),
                     "axes_pending": getattr(label, "axes_pending", False)} for label in labels]
        instance = self.window().__dict__.get("_loaded_database_instance")
        if instance is not None:
            for preview in previews:
                preview["database_path"] = instance.logical_path
        drag = QtGui.QDrag(self)
        drag.setMimeData(make_run_previews_mime(previews))
        pixmap = self.grab()
        if len(previews) > 1:
            painter = QtGui.QPainter(pixmap)
            font = painter.font()
            font.setPixelSize(10)
            painter.setFont(font)
            count = str(len(previews))
            width = painter.fontMetrics().horizontalAdvance(count) + 4
            badge = QtCore.QRect(1, self.height() - 14, width, 13)
            painter.fillRect(badge, self.palette().color(QtGui.QPalette.ColorRole.Highlight))
            painter.setPen(self.palette().color(QtGui.QPalette.ColorRole.HighlightedText))
            painter.drawText(badge, QtCore.Qt.AlignmentFlag.AlignCenter, count)
            painter.end()
        drag.setPixmap(pixmap)
        drag.setHotSpot(self.rect().center())

        self.drag_active = True
        try:
            drag.exec(QtCore.Qt.DropAction.CopyAction)
        finally:
            self.drag_active = False
            self._drag_start_pos = None
            self._collapse_selection_on_release = False
            self.dragFinished.emit()


class PreviewWorker(QtCore.QRunnable):
    def __init__(
            self,
            generation,
            database_path,
            guid,
            metadata,
            preview_size,
            *,
            deadline=None,
        ):
        super().__init__()
        self.signals = PreviewSignals()
        self.generation = generation
        binding = (
            database_path
            if isinstance(database_path, _PreviewDatabaseBinding)
            else None
        )
        database_instance = (
            binding.database_instance
            if binding is not None
            else _preview_database_instance(database_path)
        )
        if database_instance is None:
            raise ValueError("PreviewWorker requires a database path")
        self._database_binding = binding or _PreviewDatabaseBinding(database_instance)
        self._set_database_instance(database_instance)
        self.guid = guid
        self.metadata = metadata
        self.preview_size = preview_size
        self.complex_modes = ("magnitude", "magnitude")
        self.deadline = deadline
        self._cancelled = threading.Event()
        self._connection_lock = threading.Lock()
        self._publication_lock = threading.RLock()
        self._connection = None


    def cancel(self):
        with self._publication_lock:
            self._cancelled.set()
        with self._connection_lock:
            connection = self._connection
        if connection is not None:
            try:
                connection.interrupt()
            except Exception:
                # The worker may have closed the connection between the lock
                # release and this cross-thread cancellation request.
                pass


    def is_cancelled(self):
        return self._cancelled.is_set()


    def _set_connection(self, connection):
        with self._connection_lock:
            self._connection = connection
        if connection is not None and self._cancelled.is_set():
            try:
                connection.interrupt()
            except Exception:
                # A concurrent close can defeat interrupt; the worker cancellation flag
                # still rejects further work.
                pass


    def _set_database_instance(self, database_instance):
        self.database_instance = database_instance
        self.database_path = database_instance.logical_path
        self.resolved_database_path = database_instance.resolved_path
        self.database_identity = database_instance.identity
        self.sidecar_identities = database_instance.sidecar_identities


    def require_current_database_instance(self):
        database_instance = self._database_binding.require_current()
        self._set_database_instance(database_instance)
        return database_instance


    def _emit_finished(self, previews, error):
        with self._publication_lock:
            if self._cancelled.is_set():
                previews = []
                error = None
            else:
                error = _bounded_preview_error(error)
            try:
                self.signals.finished.emit(
                    self,
                    self.generation,
                    self.guid,
                    previews,
                    error,
                )
            except RuntimeError as err:
                message = str(err)
                if not (
                        "wrapped C/C++ object" in message
                        and "has been deleted" in message
                        ):
                    raise


    def run(self):
        try:
            if self._cancelled.is_set():
                previews = []
            else:
                preview_kwargs = {
                    "size": self.preview_size,
                    "is_cancelled": self._cancelled.is_set,
                    "connection_callback": self._set_connection,
                }
                if self.deadline is not None:
                    preview_kwargs["deadline"] = self.deadline
                if self.complex_modes != ("magnitude", "magnitude"):
                    preview_kwargs["complex_modes"] = self.complex_modes
                previews = generate_run_previews(
                    self._database_binding,
                    self.metadata,
                    **preview_kwargs,
                    )
                self._set_database_instance(
                    self._database_binding.database_instance,
                )
            if self._cancelled.is_set():
                previews = []
            self._emit_finished(previews, None)
        except InterruptedError:
            self._emit_finished([], None)
        except DatabaseInstanceChangedError as error:
            self._emit_finished([], error)
        except Exception as error:
            if self._cancelled.is_set():
                self._emit_finished([], None)
                return
            log_exception("Preview generation failed", error, __name__)
            self._emit_finished([], error)


class PreviewSignals(QtCore.QObject):
    finished = QtCore.pyqtSignal(object, int, str, object, object)


def generate_run_previews(
        database_path,
        metadata,
        size=PREVIEW_SIZE,
        is_cancelled=None,
        connection_callback=None,
        deadline=None,
        complex_modes=("magnitude", "magnitude"),
        ):
    _raise_if_preview_aborted(is_cancelled, deadline)

    table_name = metadata.get("result_table_name")
    if not database_path or not table_name:
        return []

    binding = (
        database_path
        if isinstance(database_path, _PreviewDatabaseBinding)
        else None
    )
    database_instance = (
        binding.database_instance
        if binding is not None
        else _preview_database_instance(database_path)
    )
    if database_instance is None:
        return []
    binding = binding or _PreviewDatabaseBinding(database_instance)
    database_instance = binding.require_current()

    dependencies = _dependencies_from_metadata(metadata)
    if not dependencies:
        return []

    previews = []
    connection_kwargs = {
        "timeout": 10,
        "expected_database_identity": database_instance.identity,
    }
    if is_cancelled is not None:
        connection_kwargs["cancelled_callback"] = is_cancelled
    if deadline is not None:
        connection_kwargs["deadline"] = deadline
    conn = sqlite_read_only_connection(
        database_instance.logical_path,
        **connection_kwargs,
        )
    cursor = None
    try:
        if connection_callback is not None:
            connection_callback(conn)
        if is_cancelled is not None or deadline is not None:
            conn.set_progress_handler(
                lambda: int(_preview_abort_requested(is_cancelled, deadline)),
                PREVIEW_SQL_PROGRESS_OPCODES,
                )
        cursor = conn.cursor()
        available_columns = _table_columns(cursor, table_name)
        cursor.execute(f"PRAGMA table_info({_sqlite_identifier(table_name)})")
        column_types = {row[1]: str(row[2]).lower() for row in cursor.fetchall()}
        if not metadata.get("run_description"):
            # Compact run metadata omits the full description. The union of
            # a run's sweep axes cannot describe each quantity in a mixed
            # run: resolve their exact QCoDeS layouts within this read view.
            dependencies = _dependencies_from_result_layout(cursor, table_name)
        for parameter, axes in dependencies.items():
            _raise_if_preview_aborted(is_cancelled, deadline)
            if parameter not in available_columns:
                continue

            declared_axes = [str(axis) for axis in axes]
            if len(declared_axes) > MAX_SUPPORTED_PLOT_DIMENSIONS:
                previews.append(_unsupported_preview(parameter, declared_axes))
                continue

            axes = [axis for axis in declared_axes if axis in available_columns]
            if len(axes) in (1, 2) and any(
                column_types.get(name) in ("complex", "array") for name in (*axes, parameter)
            ):
                preview = _preview_complex_or_array(
                    cursor, table_name, parameter, axes, column_types, size,
                    complex_modes[0 if len(axes) == 1 else 1],
                    lambda: _raise_if_preview_aborted(is_cancelled, deadline),
                )
            elif len(axes) == 1:
                preview = _preview_1d(cursor, table_name, metadata, parameter, axes[0], size)
            elif len(axes) >= 2:
                preview = _preview_2d(
                    cursor,
                    table_name,
                    metadata,
                    parameter,
                    axes[:2],
                    size,
                    check_cancelled=lambda: _raise_if_preview_aborted(is_cancelled, deadline),
                    )
            else:
                continue

            if preview is not None:
                previews.append(preview)
        _raise_if_preview_aborted(is_cancelled, deadline)
    except sqlite3.OperationalError as error:
        if "interrupted" in str(error).lower():
            _raise_if_preview_aborted(is_cancelled, deadline)
        raise
    finally:
        try:
            if cursor is not None:
                cursor.close()
        finally:
            try:
                if connection_callback is not None:
                    connection_callback(None)
            finally:
                conn.close()

    binding.require_current()
    return previews


def _preview_database_instance(database_source):
    """Return the exact source instance carried by one preview request."""
    if isinstance(database_source, DatabaseInstance):
        return database_source
    if not database_source:
        return None
    return capture_database_instance(database_source)


def _require_current_preview_database_instance(expected_instance):
    """Reject a preview if its accepted logical source has been replaced."""
    current_instance = capture_database_instance(expected_instance.logical_path)
    if (
            not database_instances_differ(expected_instance, current_instance)
            and expected_instance.sidecar_identities.issubset(
                current_instance.sidecar_identities,
            )
            ):
        if (
                expected_instance.sidecar_identities
                == current_instance.sidecar_identities
                ):
            return expected_instance
        return current_instance
    quarantine_wal_for_replaced_database(expected_instance.logical_path)
    raise DatabaseInstanceChangedError(
        "The database was replaced while qPlot was generating a preview."
    )


def _unsupported_preview(parameter, axes):
    axes = [str(axis) for axis in axes]
    return {
        "parameter": str(parameter),
        "axes": axes,
        "dimension_count": len(axes),
        "title": ("Open the 3D slice viewer" if len(axes) == 3 else unsupported_plot_message(parameter, axes)),
        "unsupported": True,
        }


def _dependencies_from_result_layout(cursor, table_name):
    rows = cursor.execute(
        "SELECT measured.parameter, axis.parameter "
        "FROM dependencies AS dependency "
        "JOIN layouts AS measured ON measured.layout_id = dependency.dependent "
        "JOIN layouts AS axis ON axis.layout_id = dependency.independent "
        "JOIN runs ON runs.run_id = measured.run_id "
        "WHERE runs.result_table_name = ? "
        "ORDER BY measured.layout_id, dependency.axis_num LIMIT ?",
        (table_name, MAX_PREVIEW_DEPENDENCIES + 1),
    ).fetchall()
    if len(rows) > MAX_PREVIEW_DEPENDENCIES:
        raise ValueError("The measurement dependencies exceed the preview limit.")
    dependencies: dict[str, list[str]] = {}
    for parameter, axis in rows:
        dependencies.setdefault(parameter, []).append(axis)
    return dependencies


def unsupported_preview_label(preview, size, object_name):
    """Keep plot actions available when only thumbnail rendering is unavailable."""
    dimensions = int(preview.get("dimension_count") or len(preview.get("axes") or []))
    plot_supported = 1 <= dimensions <= MAX_VIEWER_DIMENSIONS
    label = (DraggablePreviewImageLabel(
        preview.get("guid", ""), preview.get("parameter", ""), preview.get("axes") or [],
    ) if plot_supported else PreviewImageLabel(preview.get("parameter", ""), plot_supported=False))
    label.setText(f"{dimensions}D")
    label.setObjectName(object_name)
    action = "Open 3D slice viewer" if dimensions == 3 else (
        f"Open {dimensions}D plot" if plot_supported else f"{dimensions}D measurement unsupported"
    )
    label.setAccessibleName(action)
    label.setFixedSize(int(size), int(size))
    label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
    label.setWordWrap(True)
    label.setToolTip(
        "Open the 3D slice viewer" if dimensions == 3 else
        f"{action}\nPreview unavailable.\n{preview_tooltip_text(preview)}" if plot_supported else
        preview_tooltip_text(preview) or "Unsupported measurement dimensionality"
    )
    label.setFrameShape(qtw.QFrame.Shape.Box)
    label.setFrameShadow(qtw.QFrame.Shadow.Plain)
    if dimensions in (1, 2):
        label.setStyleSheet(UNLOADED_PREVIEW_STYLE)
    label.set_complex_dataset(preview.get("complex", False))
    return label


def _preview_complex_or_array(cursor, table_name, parameter, axes, column_types,
                              size, mode, check):
    from qplot.datahandling._trusted_preview_raster import _UnsupportedNumericData
    from qplot.datahandling.trusted_array_preview import render_array_samples
    from qplot.datahandling.trusted_query_types import TRUSTED_DERIVED_MAX_ARRAY_BYTES

    # Bound transferred NPY bytes before decoding. Native complex scalars and
    # array records have different useful row budgets; neither uses SQL AVG.
    columns = (*axes, parameter)
    row_limit = 8 if any(column_types.get(name) == "array" for name in columns) else 1_024
    blob_limit = TRUSTED_DERIVED_MAX_ARRAY_BYTES // (len(columns) * row_limit)
    selected = ", ".join(
        f"CASE WHEN typeof({quoted}) IN ('integer', 'real') OR "
        f"(typeof({quoted})='blob' AND length({quoted}) <= {blob_limit}) "
        f"THEN {quoted} ELSE NULL END AS {quoted}"
        for quoted in map(_sqlite_identifier, columns)
    )
    check()
    rows = _select_eligible_rows(cursor, _sqlite_identifier(table_name), selected, columns, row_limit)
    check()
    try:
        rgba, _, complex_mode = render_array_samples(
            columns, rows, axes, parameter, size, size, check, complex_mode=mode,
        )
    except _UnsupportedNumericData:
        preview = _unsupported_preview(parameter, axes)
        preview["complex"] = column_types.get(parameter) == "complex"
        return preview
    image = QtGui.QImage(bytes(rgba), size, size, size * 4, QtGui.QImage.Format.Format_RGBA8888).copy()
    return {"parameter": parameter, "axes": list(axes), "title": _preview_title(parameter, axes),
            "image": image, "complex": complex_mode is not None, "complex_mode": complex_mode}


def _preview_1d(cursor, table_name, metadata, parameter, axis, size):
    x, y = _select_arrays(
        cursor,
        table_name,
        [axis, parameter],
        metadata,
        eligible_columns=[axis, parameter],
        )
    image = render_sparkline_preview(x, y, size=size)
    return {
        "parameter": parameter,
        "axes": [axis],
        "title": _preview_title(parameter, [axis]),
        "image": image,
        }


def _preview_2d(
        cursor,
        table_name,
        metadata,
        parameter,
        axes,
        size,
        *,
        check_cancelled=lambda: None,
        ):
    grid_shape = _preview_grid_shape(metadata, parameter)
    aggregate = _aggregate_large_heatmap_preview(
        cursor,
        table_name,
        metadata,
        parameter,
        grid_shape,
        size,
        axes=axes,
        check_cancelled=check_cancelled,
        )
    if aggregate is not None:
        grid, centres = aggregate
        image = render_heatmap_grid_preview(grid, size=size, **centres)
        return {
            "parameter": parameter,
            "axes": list(axes),
            "title": _preview_title(parameter, axes),
            "image": image,
            "downsample_strategy": "spatial mean",
            }

    x, y, z = _select_arrays(
        cursor,
        table_name,
        [axes[1], axes[0], parameter],
        metadata,
        max_rows=_preview_2d_row_limit(grid_shape),
        sampling="stratified",
        )
    image = render_heatmap_preview(
        x,
        y,
        z,
        size=size,
        grid_shape=grid_shape,
        check_cancelled=check_cancelled,
        )
    return {
        "parameter": parameter,
        "axes": list(axes),
        "title": _preview_title(parameter, axes),
        "image": image,
        }


def _preview_values(values):
    """Convert a bounded, autoscaled preview after preserving relative steps."""
    values = np.asarray(values)
    if values.dtype.kind in "iu" and values.size:
        low, high = int(values.min()), int(values.max())
        if max(abs(low), abs(high)) >= 2**53 and high - low <= 2**53:
            return (values - values.min()).astype(float)
    if values.dtype.kind == "O":
        finite = numeric_isfinite(values)
        samples = values[finite].tolist()
        if samples:
            low, high = min(samples), max(samples)
            # Even when both endpoints fit, an exact average halfway between
            # adjacent floats can disappear if we round before normalisation.
            magnitude = max(abs(low), abs(high))
            if ((magnitude >= 2**53 and high - low <= 2**53)
                    or (high - low < magnitude / 2 and any(v != float(v) for v in samples))):
                result = np.full(values.shape, np.nan)
                result[finite] = [normalised_position(value, low, high) for value in samples]
                return result
    return values.astype(float, copy=False)


def render_displayed_plot_preview(worker, parameter, size):
    """Render loaded plot data in the acquisition's preview orientation."""

    axes = list(getattr(parameter, "depends_on_", ()) or ())
    if len(axes) not in (1, 2):
        return None
    axis_data = getattr(worker, "axis_data", None)
    if not isinstance(axis_data, dict):
        return None
    # The last setpoint is horizontal in a run preview, even if the plot
    # places it on Y. An Im vs Re plot has the measured parameter on both axes.
    vertical_param = getattr(worker, "axis_param", {}).get("y")
    swapped = getattr(vertical_param, "name", None) == axes[-1]
    complex_samples = getattr(worker, "complex_samples", None)
    size = int(size)
    if len(axes) == 1:
        x = np.asarray(axis_data.get("x", [])).ravel()
        y = np.asarray(axis_data.get("y", [])).ravel()
        if swapped:
            x, y = y, x
        count = min(x.size, y.size)
        if count == 0:
            return None
        x, y = x[:count], y[:count]
        valid = numeric_isfinite(x) & numeric_isfinite(y)
        x, y = x[valid], y[valid]
        if not x.size:
            return None
        # Keep GUI-thread painting bounded even for a very long line.
        limit = max(2, 4 * size)
        if x.size > limit:
            indices = np.linspace(0, x.size - 1, limit, dtype=np.intp)
            x, y = x[indices], y[indices]
        image = render_sparkline_preview(x, y, size=size)
    else:
        grid = np.asarray(getattr(worker, "dataGrid", []))
        if grid.ndim != 2 or not grid.size or not numeric_isfinite(grid).any():
            return None
        x_centres, y_centres = _plot_cell_centres(axis_data, grid.shape)
        if swapped:
            grid = grid.T
            x_centres, y_centres = y_centres, x_centres
        if complex_samples is not None:
            # Only projected values remain here. Sample the displayed cells
            # directly so averaging cannot invent a phase at ±180°.
            rows, columns = (np.linspace(0, n - 1, min(n, size)).round().astype(np.intp) for n in grid.shape)
            image = render_heatmap_grid_preview(grid[np.ix_(rows, columns)], size=size, projected=True)
        else:
            # Bound the spatial reduction work on the GUI thread.
            max_axis = max(1, 4 * size)
            row_step = max(1, (grid.shape[0] + max_axis - 1) // max_axis)
            column_step = max(1, (grid.shape[1] + max_axis - 1) // max_axis)
            image = render_heatmap_grid_preview(
                grid[::row_step, ::column_step], size=size,
                x=None if x_centres is None else x_centres[::column_step],
                y=None if y_centres is None else y_centres[::row_step],
            )
    name = str(parameter.name)
    return {
        "parameter": name,
        "axes": axes,
        "title": _preview_title(name, axes),
        "image": image,
        "complex": complex_samples is not None,
        "complex_mode": complex_samples.mode if complex_samples is not None else None,
    }


def _plot_cell_centres(axis_data, shape):
    """Return a plotted grid's (X, Y) cell centres, or ``None`` where they do not fit it."""
    def centres(name, count):
        values = np.asarray(axis_data.get(name, []))
        if values.ndim != 1 or values.size != count or values.dtype.kind not in "iuf":
            return None
        return values
    return centres("x", shape[1]), centres("y", shape[0])


def _preview_2d_row_limit(grid_shape):
    shape = _normalise_grid_shape(grid_shape)
    if shape is None:
        return MAX_PREVIEW_ROWS

    rows, columns = shape
    grid_cells = rows * columns
    if grid_cells <= MAX_PREVIEW_GRID_CELLS:
        return max(MAX_PREVIEW_ROWS, grid_cells)

    return MAX_PREVIEW_ROWS


def render_sparkline_preview(x, y, size=PREVIEW_SIZE):
    image = QtGui.QImage(size, size, QtGui.QImage.Format.Format_RGB32)
    image.fill(QtGui.QColor(PREVIEW_BACKGROUND_COLOR))

    x = _preview_values(x)
    y = _preview_values(y)
    valid = np.isfinite(x) & np.isfinite(y)
    x = x[valid]
    y = y[valid]
    if x.size == 0:
        return image

    x_range = _finite_range(x)
    y_range = _finite_range(y)
    plot_margin = 10
    plot_size = size - 2 * plot_margin

    def scale(values, data_range, invert=False):
        low, high = data_range
        if high == low:
            scaled = np.full(values.shape, 0.5)
        else:
            span = high - low
            if np.isfinite(span):
                scaled = (values - low) / span
            else:
                # Finite opposite-sign endpoints can have an infinite span.
                # Scale before subtraction only in that case, retaining the
                # direct arithmetic for tiny or closely spaced ranges.
                magnitude = max(abs(low), abs(high))
                scaled_low, scaled_high = low / magnitude, high / magnitude
                scaled = (values / magnitude - scaled_low) / (scaled_high - scaled_low)
        if invert:
            scaled = 1 - scaled
        return plot_margin + scaled * plot_size

    xs = scale(x, x_range)
    ys = scale(y, y_range, invert=True)

    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    painter.setPen(QtGui.QPen(QtGui.QColor(210, 0, 0), 3))

    if x.size == 1:
        painter.drawEllipse(QtCore.QPointF(float(xs[0]), float(ys[0])), 3, 3)
    else:
        path = QtGui.QPainterPath(QtCore.QPointF(float(xs[0]), float(ys[0])))
        for x_value, y_value in zip(xs[1:], ys[1:], strict=False):
            path.lineTo(float(x_value), float(y_value))
        painter.drawPath(path)

    painter.end()
    return image


def _relative_preview_signal(values):
    """Remove a common offset before averaging adjacent representable samples.

    A midpoint may be unrepresentable in physical units. For autoscaled
    colours the relative value is sufficient. Subtraction is exact when
    both endpoints have the same sign and differ by at most a factor of two.
    """
    low, high = float(np.nanmin(values)), float(np.nanmax(values))
    if low < high and high - low <= max(abs(low), abs(high)) / 2:
        return values - low
    return values


def render_heatmap_preview(x, y, z, size=PREVIEW_SIZE, grid_shape=None, *, check_cancelled=lambda: None):
    image = QtGui.QImage(size, size, QtGui.QImage.Format.Format_RGB32)
    image.fill(QtGui.QColor(PREVIEW_BACKGROUND_COLOR))

    x = _preview_values(x)
    y = _preview_values(y)
    z = _preview_values(z)
    located = np.isfinite(x) & np.isfinite(y)
    if not np.any(located & np.isfinite(z)):
        return image

    # Every located row places its coordinates and sweep direction, so a row
    # whose readings are all non-finite keeps its place and stays missing.
    # Only the means need finite readings; the others become NaN.
    x = x[located]
    y = y[located]
    z = z[located]
    measured = np.isfinite(z)
    z = np.where(measured, z, np.nan)
    z[measured] = _relative_preview_signal(z[measured])

    cells = _fixed_heatmap_grid(
        x,
        y,
        z,
        grid_shape,
        max_cells=MAX_PREVIEW_GRID_CELLS,
        check_cancelled=check_cancelled,
        )
    if cells is None:
        cells = _unique_axis_heatmap_grid(
            x,
            y,
            z,
            max_cells=MAX_PREVIEW_GRID_CELLS,
            check_cancelled=check_cancelled,
            )
    if cells is None:
        cells = _binned_preview_grid(x, y, z, size=size, grid_shape=grid_shape, check_cancelled=check_cancelled)

    x_centres, y_centres, grid = cells
    return render_heatmap_grid_preview(grid, size=size, x=x_centres, y=y_centres)


def render_heatmap_grid_preview(grid, size=PREVIEW_SIZE, *, projected=False, x=None, y=None):
    """Draw a ``(rows, columns)`` grid with row 0 at the bottom.

    ``x`` and ``y`` are the column and row cell centres, when known, so a
    non-uniform axis is drawn with physical cell widths. Projected complex
    cells are drawn as given, without averaging.
    """
    image = QtGui.QImage(size, size, QtGui.QImage.Format.Format_RGB32)
    image.fill(QtGui.QColor(PREVIEW_BACKGROUND_COLOR))

    grid = _preview_values(grid)
    if grid.size == 0 or np.all(np.isnan(grid)):
        return image

    grid = _relative_preview_signal(grid)
    if not projected:
        grid = display_grid(grid, size, x=x, y=y)
    rgb = viridis_rgb_grid(grid)
    rgb = np.flipud(rgb)
    rgb_bytes = rgb.tobytes()
    source = QtGui.QImage(
        rgb_bytes,
        rgb.shape[1],
        rgb.shape[0],
        rgb.shape[1] * 3,
        QtGui.QImage.Format.Format_RGB888,
        ).copy()

    return source.scaled(
        size,
        size,
        QtCore.Qt.AspectRatioMode.IgnoreAspectRatio,
        QtCore.Qt.TransformationMode.FastTransformation,
        ).convertToFormat(QtGui.QImage.Format.Format_RGB32)


def _aggregate_large_heatmap_preview(
        cursor,
        table_name,
        metadata,
        parameter,
        grid_shape,
        size,
        *,
        axes=None,
        check_cancelled=lambda: None,
        ):
    shape = _normalise_grid_shape(grid_shape)
    if not _preview_requires_spatial_aggregation(
            cursor,
            table_name,
            metadata,
            shape,
            ):
        return None

    if axes is None:
        axes = _dependencies_from_metadata(metadata).get(parameter, [])
    if len(axes) < 2:
        return None

    centres: dict[str, np.ndarray] = {}
    layout = dict(check_cancelled=check_cancelled, centres=centres, x_axis=axes[1],
                  y_axis=axes[0], grid_shape=shape, size=size)
    try:
        grid = _spatial_mean_preview_grid(cursor, table_name, parameter, **layout)
    except (InterruptedError, TimeoutError):
        raise
    except Exception as error:
        check_cancelled()
        log_exception(
            "SQL preview aggregation failed; using streaming spatial means",
            error,
            __name__,
            )
        grid = _streaming_spatial_mean_preview_grid(cursor, table_name, parameter, **layout)
    return None if grid is None else (grid, centres)


def _preview_requires_spatial_aggregation(
        cursor,
        table_name,
        metadata,
        grid_shape,
        ):
    shape = _normalise_grid_shape(grid_shape)
    if shape is not None and shape[0] * shape[1] > MAX_PREVIEW_GRID_CELLS:
        return True

    row_limit = _preview_2d_row_limit(shape)
    if _metadata_result_count(metadata) > row_limit:
        return True

    rowid_span = _rowid_span(cursor, table_name)
    if rowid_span is not None:
        first_rowid, last_rowid = rowid_span
        return last_rowid - first_rowid + 1 > row_limit

    table = _sqlite_identifier(table_name)
    cursor.execute(f"SELECT COUNT(*) FROM {table}")
    row = cursor.fetchone()
    return bool(row and row[0] and int(row[0]) > row_limit)


def _spatial_mean_preview_grid(cursor, table_name, parameter, *, check_cancelled=lambda: None, **layout):
    setup = _spatial_preview_aggregation_setup(
        cursor, table_name, parameter, check_cancelled=check_cancelled, **layout,
    )
    if setup is None:
        return None
    source, parameters, full_shape, (row_offset, column_offset) = setup
    xs, ys, means, _ = grouped_means(cursor, source, parameters, check_cancelled)
    if not means:
        return None
    grid = np.full(full_shape, np.nan)
    grid[np.asarray(ys) + row_offset, np.asarray(xs) + column_offset] = _preview_values(
        np.asarray(means, dtype=object))
    return grid


def _streaming_spatial_mean_preview_grid(cursor, table_name, parameter, *, check_cancelled=lambda: None, **layout):
    """Fallback without GROUP BY. Store only one exact total per occupied bin."""
    setup = _spatial_preview_aggregation_setup(
        cursor, table_name, parameter, check_cancelled=check_cancelled, **layout,
    )
    if setup is None:
        return None
    source, parameters, full_shape, (row_offset, column_offset) = setup
    totals: dict[tuple[int, int], Fraction] = {}
    counts = np.zeros(full_shape, dtype=np.int64)
    cursor.execute(source, parameters)
    for number, (x, y, value) in enumerate(cursor):
        if number % 1024 == 0:
            check_cancelled()
        key = (y + row_offset, x + column_offset)
        totals[key] = totals.get(key, 0) + Fraction(value)
        counts[key] += 1
    if not totals:
        return None
    grid = np.full(full_shape, np.nan, dtype=object)
    for number, (key, total) in enumerate(totals.items()):
        if number % 1024 == 0:
            check_cancelled()
        grid[key] = total / int(counts[key])
    return _preview_values(grid)


def _preview_axis_group(column, low, high, count, bins):
    # Numeric QCoDeS counters can differ by one at a 60-bit offset. Subtract
    # in SQLite integer arithmetic before the shared floating-point geometry.
    # A thumbnail uses relative positions and never publishes physical labels.
    if (isinstance(low, int) and isinstance(high, int)
            and max(abs(low), abs(high)) >= 2**53 and high - low <= 2**53
            and low != high and bins > 1):
        _, expression, bindings = spatial_group(f"({column} - ?)", 0., float(high - low), count, bins)
        return expression, (low, *bindings)
    _, expression, bindings = spatial_group(column, float(low), float(high), count, bins)
    return expression, bindings


def _spatial_preview_aggregation_setup(
        cursor, table_name, parameter, *, x_axis, y_axis, grid_shape, size, check_cancelled, centres=None,
        ):
    table = _sqlite_identifier(table_name)
    x, y, z = map(_sqlite_identifier, (x_axis, y_axis, parameter))
    limit = float(np.finfo(float).max)
    # Rows with finite setpoints define the axes and sweep direction, so a row
    # whose readings are all missing keeps its place; means need a reading.
    located = " AND ".join(f"{name} BETWEEN {-limit} AND {limit}" for name in (x, y))
    valid = f"{located} AND {z} BETWEEN {-limit} AND {limit}"
    cursor.execute(
        f"SELECT MIN({x}), MAX({x}), COUNT(DISTINCT {x}), "
        f"MIN({y}), MAX({y}), COUNT(DISTINCT {y}), COUNT(*) FROM {table} WHERE {located}"
    )
    x_min, x_max, x_count, y_min, y_max, y_count, observations = cursor.fetchone()
    if not x_count or not y_count:
        return None
    shape = _normalise_grid_shape(grid_shape)

    expressions = (None, None)
    axes = (None, None)
    if shape and (x_count > shape[1] or y_count > shape[0]):
        check_cancelled()
        span = _rowid_span(cursor, table_name)
        check_cancelled()
        if span is not None:
            _, expressions, axes = snapshot_planned_axes(
                cursor, table, (x, y), located, (), counts=(x_count, y_count),
                planned=shape[::-1], observations=observations, watermark=span[1],
                check_cancelled=check_cancelled,
            )
            if axes[0] is not None and axes[1] is not None:
                x_count, y_count = len(axes[0]), len(axes[1])

    def direction(column, expression, observed, planned):
        # Only an incomplete axis needs its sweep direction, and fewer than
        # three distinct values leave it unknown without reading the table.
        if shape is None or observed >= planned:
            return ASCENDING
        if observed < MIN_DIRECTION_VALUES:
            return UNKNOWN_DIRECTION
        # Compare accepted positions before any reduction to pixel indices.
        position, bindings = expression or (column, ())
        return _sql_sweep_direction(cursor, table, position, located, observed, bindings)

    directions = (
        direction(y, expressions[1], y_count, shape[0] if shape else 0),
        direction(x, expressions[0], x_count, shape[1] if shape else 0),
    )
    (full_shape, (rows, columns)), offsets = _spatial_preview_grid_shapes(
        shape, observed_rows=y_count, observed_columns=x_count, size=size, directions=directions,
    )

    def axis_sql(index, column, low, high, count, bins):
        axis = axes[index]
        expression = expressions[index]
        if axis is not None and expression is None and count <= bins:
            # An exact companion axis may also be non-uniform. Each value
            # except the last is the inclusive upper bound of its own cell.
            expression = planned_group(column, axis[:-1])
        if expression is None:
            return _preview_axis_group(column, low, high, count, bins)
        if count > bins:
            # Reduce whole setpoints to pixels, never split a jitter cluster.
            sql, bindings = expression
            return f"(({sql}) * ? / ?)", (*bindings, bins, count)
        if centres is not None and count == full_shape[1 - index]:
            centres[("x", "y")[index]] = axis
        return expression

    gx, x_bindings = axis_sql(0, x, x_min, x_max, x_count, columns)
    gy, y_bindings = axis_sql(1, y, y_min, y_max, y_count, rows)
    source = (f"SELECT {gx} AS x_group, {gy} AS y_group, {z} AS z_value "
              f"FROM {table} WHERE {valid}")
    return source, (*x_bindings, *y_bindings), full_shape, offsets


def _sql_sweep_direction(cursor, table, position, valid, distinct_count, bindings=()):
    """Compare the first and latest acquired positions of one axis.

    Each read walks QCoDeS's ``id`` primary key from one end and stops at
    the first eligible row. Without an ``id`` column the direction is unknown.
    """
    ends = []
    try:
        for order in ("", " DESC"):
            cursor.execute(f"SELECT {position} FROM {table} WHERE {valid} ORDER BY id{order} LIMIT 1", bindings)
            row = cursor.fetchone()
            if row is None:
                return UNKNOWN_DIRECTION
            ends.append(row[0])
    except sqlite3.OperationalError as error:
        # A cancelled preview interrupts SQLite; only a missing id is unknown.
        if "interrupted" in str(error).lower():
            raise
        return UNKNOWN_DIRECTION
    first, latest = ends
    return direction_from_ends(first, latest, distinct_count)


def _spatial_preview_grid_shapes(
        grid_shape,
        *,
        observed_rows,
        observed_columns,
        size,
        directions=(ASCENDING, ASCENDING),
        ):
    """Return the displayed and aggregated shapes and the aggregate's offset.

    ``directions`` are the (row, column) sweep directions; they only matter
    for an axis that has not yet covered its planned extent.
    """
    max_cells = min(MAX_PREVIEW_ROWS, max(1, int(size) * int(size)))
    observed_shape = (int(observed_rows), int(observed_columns))
    shape = _normalise_grid_shape(grid_shape)
    if shape is None:
        target_shape = _preview_bin_shape(
            observed_shape,
            size,
            max_cells=max_cells,
            )
        return (target_shape, target_shape), (0, 0)

    full_shape = _preview_bin_shape(shape, size, max_cells=max_cells)
    aggregate_shape = (
        _covered_preview_bin_count(observed_rows, shape[0], full_shape[0]),
        _covered_preview_bin_count(observed_columns, shape[1], full_shape[1]),
        )
    frames = [
        planned_axis_frame(covered, target, direction)
        for covered, target, direction in zip(aggregate_shape, full_shape, directions, strict=True)
    ]
    displayed = tuple(frame.length for frame in frames)
    offsets = tuple(frame.offset for frame in frames)
    return (displayed, aggregate_shape), offsets


def _covered_preview_bin_count(observed_count, planned_count, target_count):
    observed_count = max(1, int(observed_count))
    planned_count = max(1, int(planned_count))
    target_count = max(1, int(target_count))
    covered = (
        observed_count * target_count + planned_count - 1
        ) // planned_count
    return min(target_count, max(1, covered))


def _measured_mean_grid(shape, rows, columns, z, check_cancelled):
    """Average the finite readings per cell; cells with none stay NaN."""
    measured = np.isfinite(z)
    return mean_grid(
        shape, rows[measured], columns[measured], z[measured],
        check_cancelled=check_cancelled, occupied_only=True,
    )


def _fixed_heatmap_grid(x, y, z, grid_shape, max_cells=None, *, check_cancelled=lambda: None):
    shape = _normalise_grid_shape(grid_shape)
    if shape is None or (max_cells is not None and shape[0] * shape[1] > max_cells):
        return None
    xs, ys = np.unique(x), np.unique(y)
    x_cells, y_cells = (xs, exact_axis_indices(x, xs)), (ys, exact_axis_indices(y, ys))
    if xs.size > shape[1] or ys.size > shape[0]:
        # Read-back coordinates can exceed the plan. Group them to the planned
        # setpoints as the plot does; anything else cannot be placed in
        # acquisition order, so leave it to the unique or binned grid.
        groupings = planned_axis_groupings(
            (xs, ys), (shape[1], shape[0]), observations=int(x.size), coordinates=(x, y),
            check_cancelled=check_cancelled,
        )
        if any(grouping.attempted and grouping.groups is None for grouping in groupings):
            return None
        x_groups, y_groups = groupings[0].groups, groupings[1].groups
        if x_groups is not None:
            x_cells = (x_groups.centres, x_groups.indices(x))
        if y_groups is not None:
            y_cells = (y_groups.centres, y_groups.indices(y))
    (x_centres, column_index), (y_centres, row_index) = x_cells, y_cells
    # Unmeasured planned cells are reserved at the end each sweep has not
    # reached yet; with an unknown direction, only the acquired extent shows.
    rows = planned_axis_frame(y_centres.size, shape[0], sweep_direction(row_index))
    columns = planned_axis_frame(x_centres.size, shape[1], sweep_direction(column_index))
    grid = _measured_mean_grid(
        (rows.length, columns.length),
        row_index + rows.offset,
        column_index + columns.offset,
        z, check_cancelled,
    )
    # Unmeasured planned cells have no coordinates yet; such an axis is
    # drawn in index order.
    return (
        x_centres if columns.length == x_centres.size else None,
        y_centres if rows.length == y_centres.size else None,
        grid,
    )


def _unique_axis_heatmap_grid(x, y, z, max_cells, *, check_cancelled=lambda: None):
    xs, ys = np.unique(x), np.unique(y)
    if not xs.size or not ys.size or xs.size * ys.size > max_cells:
        return None
    # The axes include located rows without a reading; their cells stay NaN.
    measured = np.isfinite(z)
    grid = unique_coordinate_grid(
        x[measured], y[measured], z[measured], unique=(xs, ys),
        check_cancelled=check_cancelled, occupied_only=True,
    )
    return grid.x, grid.y, grid.values


def _binned_preview_grid(x, y, z, size=PREVIEW_SIZE, grid_shape=None, *, check_cancelled=lambda: None):
    """Bin by sample density; return the cell centres and the mean grid.

    As in the plot, an axis whose distinct coordinates fit its bins keeps
    them exactly, so sparse bins cannot leave empty stripes between measured
    rows. Empty bins stay missing: a preview never invents values.
    """
    measured = int(np.count_nonzero(np.isfinite(z)))
    rows, columns = _preview_bin_shape(
        grid_shape, size, max_cells=max(1, measured // PREVIEW_SAMPLES_PER_CELL),
    )
    x_centres, column_index = axis_cell_indices(x, np.unique(x), columns, check_cancelled=check_cancelled)
    y_centres, row_index = axis_cell_indices(y, np.unique(y), rows, check_cancelled=check_cancelled)
    grid = _measured_mean_grid(
        (y_centres.size, x_centres.size), row_index, column_index, z, check_cancelled,
    )
    return x_centres, y_centres, grid


def _preview_bin_shape(grid_shape, size, max_cells):
    size = max(1, int(size))
    max_cells = max(1, min(int(max_cells), size * size))
    shape = _normalise_grid_shape(grid_shape)
    if shape is None:
        rows = size
        columns = size
    else:
        rows, columns = shape

    rows = max(1, min(int(rows), size))
    columns = max(1, min(int(columns), size))
    if rows * columns > max_cells:
        scale = np.sqrt(max_cells / (rows * columns))
        rows = max(1, int(rows * scale))
        columns = max(1, int(columns * scale))

    while rows * columns > max_cells:
        if rows >= columns and rows > 1:
            rows -= 1
        elif columns > 1:
            columns -= 1
        else:
            break

    return rows, columns


def _normalise_grid_shape(grid_shape):
    if grid_shape is None:
        return None

    try:
        if len(grid_shape) < 2:
            return None
    except TypeError:
        return None

    try:
        rows = int(grid_shape[0])
        columns = int(grid_shape[1])
    except (TypeError, ValueError):
        return None

    if rows <= 0 or columns <= 0:
        return None
    return rows, columns


def _preview_grid_shape(metadata, parameter):
    run_description = _json_dict(metadata.get("run_description"))
    shapes = run_description.get("shapes")
    if isinstance(shapes, dict):
        shape = shapes.get(parameter)
        normalised = _normalise_grid_shape(shape)
        if normalised is not None:
            return normalised

    for key in ("setpoint_shape", "point_shape"):
        normalised = _normalise_grid_shape(metadata.get(key))
        if normalised is not None:
            return normalised

    return None


def _select_arrays(
        cursor,
        table_name,
        columns,
        metadata,
        max_rows=None,
        sampling="stride",
        eligible_columns=None,
        ):
    max_rows = int(max_rows or MAX_PREVIEW_ROWS)
    count = _metadata_result_count(metadata)

    selected_columns = ", ".join(_sqlite_identifier(column) for column in columns)
    table = _sqlite_identifier(table_name)
    if eligible_columns:
        rows = _select_eligible_rows(
            cursor,
            table,
            selected_columns,
            eligible_columns,
            max_rows,
            )
        return _rows_to_float_arrays(rows, len(columns))

    rowid_span = _rowid_span(cursor, table_name)
    if rowid_span is None:
        cursor.execute(
            f"SELECT {selected_columns} FROM {table} LIMIT ?",
            (max_rows, )
            )
    else:
        first_rowid, last_rowid = rowid_span
        span = max(0, last_rowid - first_rowid + 1)
        # QCoDeS reserves id as its primary key. A measurement may itself
        # be named rowid, shadowing SQLite's implicit record identifier.
        if (count and count <= max_rows) or (span and span <= max_rows):
            cursor.execute(f"SELECT {selected_columns} FROM {table} ORDER BY id")
        elif sampling == "stratified":
            rows = _select_stratified_rows(
                cursor,
                table,
                selected_columns,
                first_rowid,
                last_rowid,
                max_rows,
                )
            return _rows_to_float_arrays(rows, len(columns))
        else:
            step_source = count if count else span
            step = max(1, (step_source + max_rows - 1) // max_rows)
            cursor.execute(
                f"""
                WITH RECURSIVE sample(rowid) AS (
                    VALUES(?)
                    UNION ALL
                    SELECT rowid + ? FROM sample WHERE rowid + ? <= ?
                )
                SELECT {selected_columns}
                FROM {table}
                WHERE id IN (SELECT rowid FROM sample)
                ORDER BY id
                LIMIT ?
                """,
                (first_rowid, step, step, last_rowid, max_rows),
                )

    rows = cursor.fetchall()
    if not rows:
        return [np.array([], dtype=float) for _ in columns]

    return _rows_to_float_arrays(rows, len(columns))


def _select_eligible_rows(
        cursor,
        table,
        selected_columns,
        eligible_columns,
        max_rows,
        ):
    predicate = " AND ".join(
        f"{_sqlite_identifier(column)} IS NOT NULL"
        for column in dict.fromkeys(eligible_columns)
        )
    cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE {predicate}")
    eligible_count = int(cursor.fetchone()[0] or 0)
    if eligible_count <= max_rows:
        cursor.execute(
            f"SELECT {selected_columns} FROM {table} "
            f"WHERE {predicate} ORDER BY id"
            )
        return cursor.fetchall()

    step = max(1, (eligible_count + max_rows - 1) // max_rows)
    cursor.execute(
        f"""
        WITH eligible AS (
            SELECT {selected_columns},
                   ROW_NUMBER() OVER (ORDER BY id) AS id
            FROM {table}
            WHERE {predicate}
        )
        SELECT {selected_columns}
        FROM eligible
        WHERE (id - 1) % ? = 0
        ORDER BY id
        LIMIT ?
        """,
        (step, max_rows),
        )
    return cursor.fetchall()


def _select_stratified_rows(
        cursor,
        table,
        selected_columns,
        first_rowid,
        last_rowid,
        max_rows,
        ):
    rowids = _sample_rowids(first_rowid, last_rowid, max_rows)
    rows = []
    for start in range(0, len(rowids), PREVIEW_ROWID_CHUNK):
        chunk = [int(value) for value in rowids[start:start + PREVIEW_ROWID_CHUNK]]
        placeholders = ", ".join("?" for _ in chunk)
        cursor.execute(
            (
                f"SELECT {selected_columns} FROM {table} "
                f"WHERE id IN ({placeholders}) ORDER BY id"
                ),
            chunk,
            )
        rows.extend(cursor.fetchall())

    return rows


def _sample_rowids(first_rowid, last_rowid, max_rows):
    span = max(0, last_rowid - first_rowid + 1)
    count = min(max_rows, span)
    if count <= 0:
        return np.array([], dtype=np.int64)

    starts = (np.arange(count, dtype=np.int64) * span) // count
    ends = ((np.arange(1, count + 1, dtype=np.int64) * span) // count) - 1
    widths = np.maximum(ends - starts + 1, 1)
    jitter = (
        np.arange(count, dtype=np.int64) * 1_103_515_245 + 12_345
        ) % widths
    rowids = first_rowid + starts + jitter
    rowids[0] = first_rowid
    rowids[-1] = last_rowid
    return np.unique(rowids)


def _rowid_span(cursor, table_name):
    table = _sqlite_identifier(table_name)
    try:
        cursor.execute(f"SELECT MIN(id), MAX(id) FROM {table}")
        first_rowid, last_rowid = cursor.fetchone()
    except Exception:
        return None

    if first_rowid is None or last_rowid is None:
        return None

    try:
        return int(first_rowid), int(last_rowid)
    except (TypeError, ValueError):
        return None


def _metadata_result_count(metadata):
    count = metadata.get("result_count")
    try:
        return int(count)
    except (TypeError, ValueError):
        return 0


def _rows_to_float_arrays(rows, column_count):
    columns = []
    for index in range(column_count):
        values: list[int | float] = []
        wide_integer = False
        for row in rows:
            value = row[index]
            if isinstance(value, int):
                wide_integer |= abs(value) > 2**53
                values.append(value)
                continue
            try:
                values.append(float(value))
            except (TypeError, ValueError):
                values.append(np.nan)
        if wide_integer:
            # Normalise sampled SQLite integers before converting to Qt's
            # floating coordinates. Adjacent counter values can otherwise
            # become indistinguishable on either axis or the colour scale.
            # A sibling output can share the axis but use a different range.
            # Only rows carrying this output contribute to its scale.
            finite = [value for value, row in zip(values, rows, strict=True)
                      if row[-1] is not None and isfinite(value)]
            if finite:
                low, high = min(finite), max(finite)
                values = [
                    normalised_position(value, low, high)
                    if row[-1] is not None and isfinite(value) else np.nan
                    for value, row in zip(values, rows, strict=True)
                ]
        columns.append(np.asarray(values, dtype=float))
    return columns


def preview_placeholder_dimensions(metadata):
    """Use known per-measurement dependencies, never guess from global axes."""
    dimensions = metadata.get("preview_dimensions")
    if isinstance(dimensions, (list, tuple)):
        return [value if type(value) is int and value > 0 else None for value in dimensions]
    if dimensions is None:
        dimensions = {}
        raw_description = metadata.get("run_description")
        description = (
            raw_description if isinstance(raw_description, dict)
            else _json_dict(raw_description)
        )
        interdependencies = description.get("interdependencies_", {})
        dependencies = (
            interdependencies.get("dependencies", {})
            if isinstance(interdependencies, dict) else {}
        )
        if not dependencies:
            dependencies = _legacy_dependencies(description)
        if isinstance(dependencies, dict):
            dimensions = {
                name: len(axes) for name, axes in dependencies.items()
                if isinstance(axes, (list, tuple))
            }
    return [dimensions.get(name) for name in metadata.get("measure_parameters") or []]


def _dependencies_from_metadata(metadata):
    run_description = _json_dict(metadata.get("run_description"))
    dependencies = (
        run_description
        .get("interdependencies_", {})
        .get("dependencies", {})
        )
    if not dependencies:
        dependencies = _legacy_dependencies(run_description)

    normalised = {}
    for parameter, axes in dependencies.items():
        parameter = _parameter_name(parameter)
        if axes is None:
            axes = []
        elif isinstance(axes, (str, dict)):
            axes = [axes]
        axes = [_parameter_name(axis) for axis in axes]
        axes = [axis for axis in axes if axis]
        if parameter and axes:
            normalised[parameter] = axes

    if normalised:
        return normalised

    measure_parameters = metadata.get("measure_parameters") or []
    sweep_parameters = metadata.get("sweep_parameters") or []
    return {
        parameter: list(sweep_parameters)
        for parameter in measure_parameters
        if sweep_parameters
        }


def _legacy_dependencies(run_description):
    out = {}
    paramspecs = run_description.get("interdependencies", {}).get("paramspecs", [])
    for paramspec in paramspecs:
        if not isinstance(paramspec, dict):
            continue
        name = paramspec.get("name")
        depends_on = paramspec.get("depends_on") or []
        if name and depends_on:
            out[name] = depends_on
    return out


def _parameter_name(value):
    if isinstance(value, dict):
        return value.get("name", "")
    return str(value)


def _json_dict(value):
    if not value:
        return {}

    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}

    return decoded if isinstance(decoded, dict) else {}


def _signature_value(value):
    """Freeze nested metadata so in-place mutations cannot hide changes."""

    if isinstance(value, dict):
        return tuple(
            (str(key), _signature_value(item))
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            )
    if isinstance(value, (list, tuple)):
        return tuple(_signature_value(item) for item in value)
    return value


def _table_columns(cursor, table_name):
    cursor.execute(f"PRAGMA table_info({_sqlite_identifier(table_name)})")
    return {row[1] for row in cursor.fetchall()}


def _finite_range(values):
    low = float(np.nanmin(values))
    high = float(np.nanmax(values))
    return low, high
