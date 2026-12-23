from collections.abc import Mapping
from datetime import datetime
from typing import cast

from PyQt6 import (
    QtCore,
    QtGui,
    sip,
)
from PyQt6 import (
    QtWidgets as qtw,
)

from qplot.datahandling.trusted_presentation import (
    TRUSTED_PRESENTATION_MAX_TOOLTIP_BYTES,
    bounded_presentation_error,
    bounded_presentation_text,
    bounded_selected_run_fields,
    normalize_presentation_tree,
)
from qplot.datahandling.trusted_query_types import (
    TrustedParameterView,
    TrustedRunRecord,
    TrustedSelectedRunDetail,
    TrustedSetpointSummary,
)

from .._commands import MEASUREMENT_COMMANDS, create_action
from .._config_persistence import persist_config_value
from .._run_selection import RunTableSelection
from ._run_formatting import (
    complete_cell_sort_value,
    format_complete_cell,
    format_duration_dhms,
    format_point_count,
    format_run_state,
    format_run_status,
    format_storage_size,
    format_time_taken_seconds,
    format_timestamp,
    measured_parameter_count,
    point_count_sort_value,
    progress_percent_value,
    run_failed,
    run_is_complete,
    run_tooltip_plain_text,
    run_tooltip_text,
    time_taken_seconds,
)
from .details_tables import (
    FULL_VALUE_ID_ROLE,
    CopyableTableWidget,
    SnapshotTreePageRequest,
    SnapshotTreeValueRequest,
    TrustedFullValueDialog,
    WrappedValueDelegate,
    format_value,
    infoTree,
    snapshot_parameters,
)
from .preview import (
    COLLAPSE_MINIMUM_RATIO,
    PreviewTab,
)
from .run_list_items import (
    MEASUREMENT_PREVIEW_SIZE,
    MEASUREMENT_PREVIEW_SPACING,
    METADATA_LOADING_ROLE,
    EqualsAlignedDelegate,
    RunMetadataDelegate,
    RunPreviewCell,
    SortableTreeWidgetItem,
)

# The widget module also exposes the shared formatting helpers and delegate.
__all__ = [
    "RunList",
    "moreInfo",
    "WrappedValueDelegate",
    "complete_cell_sort_value",
    "format_complete_cell",
    "format_duration_dhms",
    "format_point_count",
    "format_run_state",
    "format_run_status",
    "format_storage_size",
    "format_time_taken_seconds",
    "format_timestamp",
    "measured_parameter_count",
    "point_count_sort_value",
    "progress_percent_value",
    "run_failed",
    "run_is_complete",
    "run_tooltip_plain_text",
    "run_tooltip_text",
    "time_taken_seconds",
]

MAX_RUN_PREVIEW_WIDGETS = 500
# Four thumbnails, cell margins, spacing before the trailing stretch, and the
# theme's QTreeView::item horizontal padding (6 px on each side).
DEFAULT_MEASUREMENTS_COLUMN_WIDTH = (
    4 * (MEASUREMENT_PREVIEW_SIZE + MEASUREMENT_PREVIEW_SPACING) + 4 + 12
)
RUN_LIST_EVENT_YIELD_ROWS = 250
RUN_TABLE_COLUMN_WIDTHS_KEY = "GUI.run_table_column_widths"
RUN_TABLE_VISIBLE_COLUMNS_KEY = "GUI.run_table_visible_columns"


def _run_progress_patch(current, incoming):
    """Reconcile independent detail and refresh reads of one append-only run."""
    completed = incoming.get("is_completed")
    if completed is not None and not completed and run_is_complete(current):
        return None
    previous = current.get("result_count")
    count = incoming.get("result_count")
    if type(previous) is not int or type(count) is not int:
        return incoming
    if count < previous:
        return None
    # A completed snapshot status can omit the acquired count. The earlier
    # prefix no longer proves it, and rows need not be points.
    if (count > previous and current.get("read_setpoint_count") is not None
            and "read_setpoint_count" not in incoming):
        return {**incoming, "read_setpoint_count": None}
    return incoming


class RunList(qtw.QTreeWidget):
    """
    A modified PyQt6.QtWidgets.QTreeWidget, formated as a list which displays
    all run_ids and other properties found in self.cols.

    All QTreeWidgetItem are converted to SortableTreeWidgetItem to allow the user to sort
    by any columns.

    """

    column_ids = (
        "run_id",
        "experiment",
        "sample",
        "measurements",
        "setpoints",
        "name",
        "started",
        "completed",
        "status",
        "duration",
        "size",
        "guid",
    )
    column_labels = {
        "run_id": "ID",
        "experiment": "Experiment",
        "sample": "Sample",
        "measurements": "Measurements",
        "setpoints": "Setpoints",
        "name": "Name",
        "started": "Started",
        "completed": "Completed",
        "status": "Status",
        "duration": "Duration",
        "size": "Size",
        "guid": "GUID",
    }
    cols = [
        "ID",
        "Experiment",
        "Sample",
        "Measurements",
        "Setpoints",
        "Name",
        "Started",
        "Completed",
        "Status",
        "Duration",
        "Size",
        "GUID",
    ]
    _metadata_loading_columns = (
        "Setpoints", "Started", "Status", "Duration", "Size", "Completed",
    )
    default_visible_column_ids = (
        "run_id",
        "measurements",
        "setpoints",
        "started",
        "status",
        "duration",
        "size",
    )
    default_visible_columns = (
        "ID",
        "Measurements",
        "Setpoints",
        "Started",
        "Status",
        "Duration",
        "Size",
    )
    column_widths = {
        "ID": 48,
        "Measurements": DEFAULT_MEASUREMENTS_COLUMN_WIDTH + 50,
        "Experiment": 120,
        "Sample": 112,
        "Name": 150,
        "Status": 140,
        "Duration": 96,
        "Size": 78,
        "Started": 142,
        "Completed": 142,
        "GUID": 286,
    }
    elastic_column_widths = {
        "Setpoints": 200,
    }
    representative_column_values = {
        "ID": "999",
        "Experiment": "experiment-name",
        "Sample": "sample-name",
        "Name": "run-name",
        "Setpoints": "1,200,120 = 10,001 × 60",
        "Started": "2026-05-04 13:05:16",
        "Status": "Interrupted (100.0%)",
        "Duration": "57,116.6 s",
        "Size": "unknown",
        "Completed": "2026-05-04 13:05:16",
        "GUID": "00000000-0000-0000-0000-000000000000",
    }
    readable_column_widths = {
        "ID": 48,
        "Measurements": DEFAULT_MEASUREMENTS_COLUMN_WIDTH,
        "Experiment": 96,
        "Sample": 88,
        "Name": 112,
        "Setpoints": 100,
        "Started": 128,
        "Status": 132,
        "Duration": 84,
        "Size": 70,
        "Completed": 128,
        "GUID": 220,
    }
    minimum_column_widths = {
        "ID": 48,
        "Measurements": 84,
        "Experiment": 80,
        "Sample": 72,
        "Name": 80,
        "Setpoints": 80,
        "Started": 84,
        "Status": 72,
        "Duration": 68,
        "Size": 50,
        "Completed": 84,
        "GUID": 120,
    }
    compact_growth_order = (
        "Measurements",
        "Experiment",
        "Sample",
        "Name",
        "Started",
        "Completed",
        "Duration",
        "Size",
        "Status",
        "GUID",
        "Setpoints",
        "ID",
    )
    preferred_growth_order = (
        "Setpoints",
        "Name",
        "Experiment",
        "Sample",
        "Started",
        "Completed",
        "Duration",
        "Size",
        "Measurements",
        "Status",
        "GUID",
        "ID",
    )
    compact_shrink_order = (
        "Setpoints",
        "GUID",
        "Name",
        "Experiment",
        "Sample",
        "Started",
        "Completed",
        "Measurements",
        "Duration",
        "Status",
        "Size",
        "ID",
    )

    selected = QtCore.pyqtSignal([str])
    nonSingleSelection = QtCore.pyqtSignal()
    plot = QtCore.pyqtSignal([str])
    previewPlotRequested = QtCore.pyqtSignal(str, str)
    previewExportRequested = QtCore.pyqtSignal(str, str)
    batchExportRequested = QtCore.pyqtSignal(object)
    previewStatsRequested = QtCore.pyqtSignal(str, str)
    _shortcut_keys = "1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    def __init__(
        self,
        *args,
        initalize=False,
        initialize=None,
        config=None,
        **kargs,
    ):
        super().__init__(*args, **kargs)
        # Retained as no-op compatibility flags. Database loading is owned by
        # the controller and arrives through addRuns/setRuns.
        _ = initalize, initialize

        self.watching: list[SortableTreeWidgetItem] = []
        self.preview_cells: dict[str, RunPreviewCell] = {}
        self._preview_selection_generation = 0
        self._preview_publication_suspended = False
        self._items_by_guid: dict[str, SortableTreeWidgetItem] = {}
        self._resizing_columns = False
        self._manual_column_widths = False
        self._config = config
        self._saved_column_widths = None
        self._column_width_cache: dict[str, int] = {}
        self._column_width_save_timer = QtCore.QTimer(self)
        self._column_width_save_timer.setSingleShot(True)
        self._column_width_save_timer.setInterval(250)
        self._column_width_save_timer.timeout.connect(self._persist_column_widths)
        self._preview_widgets_enabled = True
        self.maxRunId = 0

        self.setColumnCount(len(self.cols))
        self.setHeaderLabels(self.cols)
        self.headerItem().setText(self.column_ids.index("run_id"), "Run")
        header = self.header()
        if header is not None:
            header.setStretchLastSection(False)
            header.setMinimumSectionSize(32)
            header.setMinimumHeight(
                max(header.sizeHint().height(), self.fontMetrics().height() + 8)
            )
            for column in range(len(self.cols)):
                header.setSectionResizeMode(
                    column,
                    qtw.QHeaderView.ResizeMode.Interactive,
                )
        self.setRootIsDecorated(False)
        self.setSelectionMode(qtw.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setIndentation(0)
        self.setUniformRowHeights(False)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollMode(qtw.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setItemDelegate(RunMetadataDelegate(self))
        self._setpoints_delegate = EqualsAlignedDelegate(self)
        self.setItemDelegateForColumn(
            self.cols.index("Setpoints"),
            self._setpoints_delegate,
        )
        self._column_width_cache = self._preferred_column_widths()
        self._apply_column_widths(
            [self._column_width_cache[name] for name in self.cols]
        )
        self.apply_configured_column_widths()
        self.apply_configured_column_visibility()

        if header is not None:
            header.sectionResized.connect(self._column_resized)
            header.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
            header.customContextMenuRequested.connect(self._open_header_menu)

        # Slot connections
        self.itemSelectionChanged.connect(self.onSelect)
        self.itemDoubleClicked.connect(self._double_clicked)

        # Setup Context Menu
        self.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.prepareMenu)

        context_action = create_action(
            "context.show",
            self,
            status_tip="Show run-list context menu",
        )
        # Focused measurement thumbnails handle Shift+F10 themselves. The
        # current table row can belong to a different run.
        context_action.setShortcutContext(QtCore.Qt.ShortcutContext.WidgetShortcut)
        context_action.triggered.connect(self.openKeyboardMenu)
        self.addAction(context_action)

    def addRuns(self, runs, *, continue_loading=None, commit_check=None):
        """
        Adds Row to table.

        Parameters
        ----------
        runs : dict{int: dict}
            Row data to be added.
            Plain run metadata supplied by the controller.

        """
        if not runs:
            return True

        # clear() replaces this index before destroying its Qt items. A nested
        # close or switch leaves no rows in the new view for us to roll back.
        original_index = self._items_by_guid

        def current():
            return (continue_loading is None or continue_loading()) and self._items_by_guid is original_index

        previous_max_run_id = self.maxRunId
        added_items: list[SortableTreeWidgetItem] = []
        guid_history: list[
            tuple[
                str,
                SortableTreeWidgetItem,
                SortableTreeWidgetItem | None,
            ]
        ] = []
        preview_history: list[tuple[str, RunPreviewCell, RunPreviewCell | None]] = []
        committed = False

        def roll_back_added_items():
            for guid, cell, previous_cell in reversed(preview_history):
                if self.preview_cells.get(guid) is not cell:
                    continue
                if previous_cell is None:
                    self.preview_cells.pop(guid, None)
                else:
                    self.preview_cells[guid] = previous_cell
                cell.deleteLater()

            for item in reversed(added_items):
                if self._items_by_guid is not original_index:
                    return
                for watching_index in range(len(self.watching) - 1, -1, -1):
                    if self.watching[watching_index] is item:
                        del self.watching[watching_index]
                item_index = self.indexOfTopLevelItem(item)
                if item_index >= 0:
                    self.takeTopLevelItem(item_index)

            for guid, item, previous_item in reversed(guid_history):
                if self._items_by_guid.get(guid) is not item:
                    continue
                if previous_item is None:
                    self._items_by_guid.pop(guid, None)
                else:
                    self._items_by_guid[guid] = previous_item

        try:
            if (
                self._preview_widgets_enabled
                and self.topLevelItemCount() + len(runs) > MAX_RUN_PREVIEW_WIDGETS
            ):
                self._disable_measurement_preview_widgets()

            # Prevent constant resorting while rows are added.
            self.setSortingEnabled(False)

            run_count = len(runs)
            for row_index, (run_id, metadata) in enumerate(runs.items(), start=1):
                if not current():
                    return False
                append_to_watching = False
                measurement_count = measured_parameter_count(metadata)
                arr = self._run_column_texts(run_id, metadata)

                if not run_is_complete(metadata):
                    append_to_watching = True

                # Convert arr to easy to sort QTreeWidgetItem
                item = SortableTreeWidgetItem(arr)
                item.set_guid(str(metadata.get("guid") or ""))
                item.run_metadata = dict(metadata)
                for col_name in ("ID", "Setpoints", "Size"):
                    item.setTextAlignment(
                        self.cols.index(col_name),
                        QtCore.Qt.AlignmentFlag.AlignRight
                        | QtCore.Qt.AlignmentFlag.AlignVCenter,
                    )
                item.setTextAlignment(
                    self.cols.index("Status"), QtCore.Qt.AlignmentFlag.AlignCenter
                )
                item.setTextAlignment(
                    self.cols.index("Duration"),
                    QtCore.Qt.AlignmentFlag.AlignRight
                    | QtCore.Qt.AlignmentFlag.AlignVCenter,
                )
                item.setData(
                    self.cols.index("Measurements"),
                    QtCore.Qt.ItemDataRole.UserRole,
                    measurement_count,
                )
                item.setData(
                    self.cols.index("Measurements"),
                    QtCore.Qt.ItemDataRole.AccessibleTextRole,
                    self._measurement_accessible_text(metadata, measurement_count),
                )
                item.setSizeHint(
                    self.cols.index("Measurements"),
                    QtCore.QSize(0, MEASUREMENT_PREVIEW_SIZE + 6),
                )
                item.setData(
                    self.cols.index("Setpoints"),
                    QtCore.Qt.ItemDataRole.UserRole,
                    point_count_sort_value(metadata),
                )
                item.setData(
                    self.cols.index("Started"),
                    QtCore.Qt.ItemDataRole.UserRole,
                    metadata.get("run_timestamp"),
                )
                item.setData(
                    self.cols.index("Completed"),
                    QtCore.Qt.ItemDataRole.UserRole,
                    metadata.get("completed_timestamp"),
                )
                item.setData(
                    self.cols.index("Status"),
                    QtCore.Qt.ItemDataRole.UserRole,
                    complete_cell_sort_value(metadata),
                )
                item.setData(
                    self.cols.index("Duration"),
                    QtCore.Qt.ItemDataRole.UserRole,
                    time_taken_seconds(metadata),
                )
                item.setData(
                    self.cols.index("Size"),
                    QtCore.Qt.ItemDataRole.UserRole,
                    metadata.get("storage_bytes"),
                )
                item.update_tooltip()
                self._refresh_metadata_loading(item)

                # Add to top.  Record every mutation before the next operation
                # so a nested-event abort or widget error can remove the whole
                # page instead of leaving an unacknowledged prefix visible.
                self.addTopLevelItem(item)
                added_items.append(item)
                previous_item = self._items_by_guid.get(item.guid)
                guid_history.append((item.guid, item, previous_item))
                self._items_by_guid[item.guid] = item
                if self._preview_widgets_enabled:
                    previous_cell = self.preview_cells.get(item.guid)
                    try:
                        self._set_measurement_preview_cell(item, measurement_count)
                    finally:
                        current_cell = self.preview_cells.get(item.guid)
                        if (
                            current_cell is not None
                            and current_cell is not previous_cell
                        ):
                            preview_history.append(
                                (item.guid, current_cell, previous_cell)
                            )
                else:
                    self._set_compact_measurement_cell(item, measurement_count)

                # If unfinished run
                if append_to_watching:
                    self.watching.append(item)

                if row_index < run_count and row_index % RUN_LIST_EVENT_YIELD_ROWS == 0:
                    # Basic-row construction is deliberately bounded so a large
                    # trusted page or initial run list cannot monopolise Qt. Detail
                    # work starts only after addRuns returns (or after the refresh
                    # worker receives its explicit publication acknowledgement).
                    QtCore.QCoreApplication.processEvents(
                        QtCore.QEventLoop.ProcessEventsFlag.AllEvents,
                        5,
                    )
                    if not current():
                        return False

            # Callers that stage database-backed rows may need one last source
            # identity observation after the nested event yields above.  Keep
            # it inside this transaction so failure removes the entire page.
            if commit_check is not None and not commit_check():
                return False

            self._setpoints_delegate.invalidate_width_cache()
            self.setSortingEnabled(True)
            if not current():
                return False
            # maxRunId is the accepted GUI cursor.  Publish it only after every
            # row in this page and the final view update have succeeded.
            self.maxRunId = max(previous_max_run_id, max(runs, default=0))
            committed = True
            return True
        finally:
            if not committed and self._items_by_guid is original_index:
                roll_back_added_items()
                self._setpoints_delegate.invalidate_width_cache()
                self.setSortingEnabled(True)

    def set_metadata_loading(self, guids=None, *, run_ids=None, columns=None, loading=True):
        """Present pending work separately from missing measurement metadata."""
        columns = set(self._metadata_loading_columns if columns is None else columns)
        items = (self._items_by_guid.values() if guids is None else
                 (self._item_for_guid(guid) for guid in guids))
        ids = None if run_ids is None else {str(run_id) for run_id in run_ids}
        sorting_enabled = self.isSortingEnabled()
        self.setSortingEnabled(False)
        try:
            for item in items:
                if item is None or (ids is not None and item.text(0) not in ids):
                    continue
                pending = item.loading_columns
                updated = pending | columns if loading else pending - columns
                if pending == updated:
                    continue
                item.loading_columns = updated
                item.update_tooltip()
                self._refresh_metadata_loading(item)
        finally:
            self._setpoints_delegate.invalidate_width_cache()
            self.setSortingEnabled(sorting_enabled)

    def _refresh_metadata_loading(self, item):
        values = self._run_column_texts(item.text(0), item.run_metadata)
        for name in self._metadata_loading_columns:
            column = self.cols.index(name)
            value = values[column]
            pending = name in item.loading_columns and value in ("Unknown", "")
            pending_text = "Pending" if name == "Setpoints" else "Loading…"
            description = "Pending setpoint count" if name == "Setpoints" else "Loading run metadata"
            item.setText(column, pending_text if pending else value)
            item.setData(column, METADATA_LOADING_ROLE, pending)
            item.setData(column, QtCore.Qt.ItemDataRole.AccessibleTextRole,
                         description if pending else None)
            if pending:
                item.setToolTip(column, description + "…")

    def updateRuns(self, runs):
        """
        Merge updated metadata into existing rows.

        Background detail loading uses this to fill expensive columns without
        rebuilding the table or disturbing the user's selection.

        """
        if not runs:
            return {}

        updated = {}
        sorting_enabled = self.isSortingEnabled()
        sort_column = self.sortColumn()
        mutable_columns = {
            self.cols.index(name)
            for name in (
                "Measurements",
                "Setpoints",
                "Experiment",
                "Sample",
                "Name",
                "Started",
                "Status",
                "Duration",
                "Size",
                "Completed",
                "GUID",
            )
        }
        suspend_sorting = sorting_enabled and sort_column in mutable_columns
        if suspend_sorting:
            self.setSortingEnabled(False)
        for run_id, metadata in runs.items():
            guid = metadata.get("guid")
            item = self._item_for_guid(guid)
            if item is None:
                continue

            patch = _run_progress_patch(item.run_metadata, metadata)
            if patch is None:
                continue
            merged_metadata = dict(patch)
            if (
                item.run_metadata.get("storage_bytes") is not None
                and item.run_metadata.get("storage_bytes_estimated") is False
                and merged_metadata.get("storage_bytes_estimated") is True
            ):
                merged_metadata.pop("storage_bytes", None)
                merged_metadata.pop("storage_bytes_estimated", None)

            item.run_metadata.update(merged_metadata)
            self._refresh_run_item(item)
            self._sync_watching_item(item)
            updated[run_id] = dict(item.run_metadata)

        self._setpoints_delegate.invalidate_width_cache()
        if suspend_sorting:
            self.setSortingEnabled(True)
        return updated

    def _refresh_run_item(self, item):
        metadata = item.run_metadata
        measurement_count = measured_parameter_count(metadata)

        self._refresh_metadata_columns(item)

        measurements_col = self.cols.index("Measurements")
        item.setData(
            measurements_col,
            QtCore.Qt.ItemDataRole.UserRole,
            measurement_count,
        )
        item.setData(
            measurements_col,
            QtCore.Qt.ItemDataRole.AccessibleTextRole,
            self._measurement_accessible_text(metadata, measurement_count),
        )
        item.setSizeHint(
            measurements_col,
            QtCore.QSize(0, MEASUREMENT_PREVIEW_SIZE + 6),
        )
        cell = self.preview_cells.get(item.guid)
        if self._preview_widgets_enabled and (
            cell is None or cell.placeholder_count != measurement_count
        ):
            self._set_measurement_preview_cell(item, measurement_count)
        elif not self._preview_widgets_enabled:
            self._set_compact_measurement_cell(item, measurement_count)
        elif cell is not None:
            cell.update_placeholder_metadata(metadata)

        setpoints_col = self.cols.index("Setpoints")
        item.setText(setpoints_col, format_point_count(metadata))
        item.setData(
            setpoints_col,
            QtCore.Qt.ItemDataRole.UserRole,
            point_count_sort_value(metadata),
        )

        complete_col = self.cols.index("Status")
        item.setText(complete_col, format_complete_cell(metadata))
        item.setData(
            complete_col,
            QtCore.Qt.ItemDataRole.UserRole,
            complete_cell_sort_value(metadata),
        )

        duration_col = self.cols.index("Duration")
        item.setText(duration_col, format_time_taken_seconds(metadata))
        item.setData(
            duration_col,
            QtCore.Qt.ItemDataRole.UserRole,
            time_taken_seconds(metadata),
        )

        size_col = self.cols.index("Size")
        item.setText(size_col, format_storage_size(metadata.get("storage_bytes")))
        item.setData(
            size_col,
            QtCore.Qt.ItemDataRole.UserRole,
            metadata.get("storage_bytes"),
        )

        item.update_tooltip()
        self._refresh_metadata_loading(item)

    @classmethod
    def _run_column_texts(cls, run_id, metadata):
        values = {
            "ID": str(run_id),
            "Measurements": "",
            "Setpoints": format_point_count(metadata),
            "Experiment": cls._metadata_cell_text(metadata.get("exp_name")),
            "Sample": cls._metadata_cell_text(metadata.get("sample_name")),
            "Name": cls._metadata_cell_text(metadata.get("name")),
            "Started": format_timestamp(metadata.get("run_timestamp")),
            "Status": format_complete_cell(metadata),
            "Duration": format_time_taken_seconds(metadata),
            "Size": format_storage_size(metadata.get("storage_bytes")),
            "Completed": cls._format_completed_timestamp(metadata),
            "GUID": cls._metadata_cell_text(metadata.get("guid")),
        }
        for name in cls._metadata_loading_columns:
            if values[name] == "unknown":
                values[name] = "Unknown"
        return [values[name] for name in cls.cols]

    @staticmethod
    def _metadata_cell_text(value):
        return "" if value is None else str(value)

    @staticmethod
    def _format_completed_timestamp(metadata):
        completed_timestamp = metadata.get("completed_timestamp")
        if completed_timestamp:
            return format_timestamp(completed_timestamp)
        if run_is_complete(metadata):
            return "unknown"
        return "Ongoing" if metadata.get("is_completed") is not None else "unknown"

    def _refresh_metadata_columns(self, item):
        metadata = item.run_metadata
        values = {
            "Experiment": self._metadata_cell_text(metadata.get("exp_name")),
            "Sample": self._metadata_cell_text(metadata.get("sample_name")),
            "Name": self._metadata_cell_text(metadata.get("name")),
            "Started": format_timestamp(metadata.get("run_timestamp")),
            "Completed": self._format_completed_timestamp(metadata),
            "GUID": self._metadata_cell_text(metadata.get("guid") or item.guid),
        }
        for name, value in values.items():
            item.setText(self.cols.index(name), value)

        item.setData(
            self.cols.index("Started"),
            QtCore.Qt.ItemDataRole.UserRole,
            metadata.get("run_timestamp"),
        )
        item.setData(
            self.cols.index("Completed"),
            QtCore.Qt.ItemDataRole.UserRole,
            metadata.get("completed_timestamp"),
        )

    def _sync_watching_item(self, item):
        watching = item in self.watching
        complete = run_is_complete(item.run_metadata)
        if complete and watching:
            self.watching.remove(item)
        elif not complete and not watching:
            self.watching.append(item)

    def clear(self):
        self._preview_selection_generation += 1
        self._preview_selection_anchor = None
        self.preview_cells = {}
        self._items_by_guid = {}
        self.watching = []
        self.maxRunId = 0
        self._preview_widgets_enabled = True
        self.setUniformRowHeights(False)
        self._setpoints_delegate.invalidate_width_cache()
        super().clear()
        self.setSortingEnabled(True)

    def preview_selection_labels(self):
        """Use current row order, ignoring removed and hidden thumbnails."""
        column = self.cols.index("Measurements")
        if self.isColumnHidden(column):
            return []
        labels = []
        for index in range(self.topLevelItemCount()):
            item = self.topLevelItem(index)
            if item is None or item.isHidden():
                continue
            cell = self.preview_cells.get(getattr(item, "guid", ""))
            if cell is not None and self.itemWidget(item, column) is cell:
                labels.extend(cell.preview_selection_labels())
        return labels

    def _set_measurement_preview_cell(self, item, measurement_count):
        column = self.cols.index("Measurements")
        cell = RunPreviewCell(item.guid, measurement_count, self)
        cell.update_placeholder_metadata(item.run_metadata)
        cell.plotRequested.connect(self._preview_plot_requested)
        cell.exportRequested.connect(self._preview_export_requested)
        cell.statsRequested.connect(self._preview_stats_requested)
        accessible_text = self._measurement_accessible_text(
            item.run_metadata,
            measurement_count,
        )
        cell.setAccessibleName(accessible_text)
        cell.setAccessibleDescription(
            "Measurement previews. Focus a preview for plot and export actions."
        )
        self.preview_cells[item.guid] = cell
        self.setItemWidget(item, column, cell)

    def _set_compact_measurement_cell(self, item, measurement_count):
        column = self.cols.index("Measurements")
        item.setText(column, str(measurement_count))
        item.setSizeHint(column, QtCore.QSize(0, 22))
        item.setToolTip(
            column,
            "Inline previews are disabled for this large run list. "
            "Select the run to use the Preview tab.",
        )

    def _disable_measurement_preview_widgets(self):
        column = self.cols.index("Measurements")
        for guid, cell in tuple(self.preview_cells.items()):
            item = self._items_by_guid.get(guid)
            if item is not None:
                self.removeItemWidget(item, column)
                self._set_compact_measurement_cell(
                    item,
                    measured_parameter_count(item.run_metadata),
                )
            cell.deleteLater()
        self.preview_cells.clear()
        self._preview_widgets_enabled = False
        self.setUniformRowHeights(True)

    @QtCore.pyqtSlot(str, object)
    def set_run_previews(self, guid, previews):
        if self._preview_publication_suspended:
            return
        cell = self.preview_cells.get(guid)
        if cell is not None:
            cell.show_previews(previews)

    def accepts_run_preview(self, guid):
        """Return whether one inline cell can own a decoded thumbnail now."""

        return (
            not self._preview_publication_suspended
            and str(guid or "") in self.preview_cells
        )

    def run_preview_is_ready(self, guid):
        """Expose bounded inline-cell readiness for acceptance diagnostics."""

        cell = self.preview_cells.get(str(guid or ""))
        return bool(cell is not None and cell._has_rendered_previews)

    @QtCore.pyqtSlot(str, bool)
    def set_run_preview_generating(self, guid, generating):
        if self._preview_publication_suspended:
            return
        cell = self.preview_cells.get(guid)
        if cell is not None:
            cell.set_generating(generating)

    def set_preview_publication_suspended(self, suspended):
        """Gate source-bound preview callbacks during a run-list transaction."""
        previous = self._preview_publication_suspended
        self._preview_publication_suspended = bool(suspended)
        return previous

    def show_run_preview_placeholders(self):
        """Discard rendered run-list previews without changing row metadata."""
        for cell in tuple(self.preview_cells.values()):
            cell.show_placeholders(generating=False)

    @QtCore.pyqtSlot(str, str)
    def _preview_plot_requested(self, guid, parameter):
        item = self._item_for_guid(guid)
        if item is not None:
            self.setCurrentItem(item)
        self.previewPlotRequested.emit(guid, parameter)

    @QtCore.pyqtSlot(str, str)
    def _preview_export_requested(self, guid, parameter):
        item = self._item_for_guid(guid)
        if item is not None:
            self.setCurrentItem(item)
        self.previewExportRequested.emit(guid, parameter)

    @QtCore.pyqtSlot(str, str)
    def _preview_stats_requested(self, guid, parameter):
        self.previewStatsRequested.emit(guid, parameter)

    def _item_for_guid(self, guid):
        return self._items_by_guid.get(guid)

    @staticmethod
    def _measurement_accessible_text(metadata, measurement_count):
        parameters = [
            str(parameter)
            for parameter in metadata.get("measure_parameters", [])
            if parameter
        ]
        noun = "measurement" if measurement_count == 1 else "measurements"
        summary = f"{measurement_count} {noun}"
        if parameters:
            summary += f": {', '.join(parameters)}"
        return summary

    def _column_resized(self, column, old_size, new_size):
        if self._resizing_columns or old_size == new_size:
            return

        if 0 <= column < len(self.cols) and new_size >= 32:
            self._column_width_cache[self.cols[column]] = new_size
        self._manual_column_widths = True
        if self._config is not None:
            self._column_width_save_timer.start()

    def reset_column_widths(self):
        self._column_width_save_timer.stop()
        if self._config is not None and not persist_config_value(
            self,
            self._config,
            RUN_TABLE_COLUMN_WIDTHS_KEY,
            [],
            "the run-table column widths",
        ):
            return False

        self._saved_column_widths = None
        self._manual_column_widths = False
        self._column_width_cache = self._preferred_column_widths()
        self._resize_columns(force=True)
        return True

    def apply_configured_column_widths(self):
        """Apply saved widths, or restore responsive defaults when none exist."""
        widths = self._configured_column_widths()
        self._column_width_save_timer.stop()
        if widths is None:
            self._saved_column_widths = None
            self._manual_column_widths = False
            self._column_width_cache = self._preferred_column_widths()
            self._resize_columns(force=True)
            return

        self._apply_column_widths(widths)
        self._saved_column_widths = widths
        self._manual_column_widths = True

    def _configured_column_widths(self):
        if self._config is None:
            return None
        widths = self._config.get(RUN_TABLE_COLUMN_WIDTHS_KEY)
        if not widths:
            return None
        return list(widths)

    def _apply_column_widths(self, widths):
        self._resizing_columns = True
        try:
            for column, (name, width) in enumerate(zip(self.cols, widths, strict=True)):
                self._column_width_cache[name] = width
                self.setColumnWidth(column, width)
        finally:
            self._resizing_columns = False

    def finish_pending_column_width_save(self) -> None:
        """Save the user's last drag before the application event loop ends."""
        if self._column_width_save_timer.isActive():
            self._column_width_save_timer.stop()
            self._persist_column_widths(notify=False)

    def _persist_column_widths(self, *, notify: bool = True) -> None:
        if self._config is None or not self._manual_column_widths:
            return

        for column, name in enumerate(self.cols):
            if not self.isColumnHidden(column) and self.columnWidth(column) >= 32:
                self._column_width_cache[name] = self.columnWidth(column)
        persisted_widths = [
            max(32, self._column_width_cache.get(name, 32)) for name in self.cols
        ]
        previous_widths = self._saved_column_widths

        def rollback():
            if previous_widths is None:
                self._manual_column_widths = False
                self._resize_columns(force=True)
            else:
                self._apply_column_widths(previous_widths)
                self._manual_column_widths = True

        if persist_config_value(
            self if notify else None,
            self._config,
            RUN_TABLE_COLUMN_WIDTHS_KEY,
            persisted_widths,
            "the run-table column widths",
            rollback,
        ):
            self._saved_column_widths = [
                max(32, self._column_width_cache.get(name, 32)) for name in self.cols
            ]

    def visible_column_ids(self):
        return [
            column_id
            for column, column_id in enumerate(self.column_ids)
            if not self.isColumnHidden(column)
        ]

    def visible_columns(self):
        return [
            self.column_labels[column_id] for column_id in self.visible_column_ids()
        ]

    def apply_configured_column_visibility(self):
        """Show the columns selected in the current configuration."""
        self._apply_visible_column_ids(self._configured_visible_column_ids())

    def _configured_visible_column_ids(self):
        if self._config is None:
            return list(self.default_visible_column_ids)
        configured = self._config.get(RUN_TABLE_VISIBLE_COLUMNS_KEY)
        configured_set = set(configured)
        return [
            column_id for column_id in self.column_ids if column_id in configured_set
        ]

    def set_column_visible(self, column, visible):
        """Show or hide one column and persist the complete visible set."""
        column_id = self._resolve_column_id(column)
        visible_ids = self.visible_column_ids()
        currently_visible = column_id in visible_ids
        if bool(visible) == currently_visible:
            return True

        if visible:
            visible_ids.append(column_id)
        else:
            visible_ids.remove(column_id)
        visible_set = set(visible_ids)
        visible_ids = [
            candidate for candidate in self.column_ids if candidate in visible_set
        ]

        if self._config is not None and not persist_config_value(
            self,
            self._config,
            RUN_TABLE_VISIBLE_COLUMNS_KEY,
            visible_ids,
            "the run-table columns",
        ):
            return False

        self._apply_visible_column_ids(visible_ids)
        return True

    def reset_column_visibility(self):
        visible_ids = list(self.default_visible_column_ids)
        if self._config is not None and not persist_config_value(
            self,
            self._config,
            RUN_TABLE_VISIBLE_COLUMNS_KEY,
            visible_ids,
            "the run-table columns",
        ):
            return False

        self._apply_visible_column_ids(visible_ids)
        return True

    def _resolve_column_id(self, column):
        if column in self.column_ids:
            return column
        for column_id, label in self.column_labels.items():
            if column == label:
                return column_id
        raise ValueError(f"Unknown run-table column: {column!r}")

    def _apply_visible_column_ids(self, visible_ids):
        visible_set = set(visible_ids)
        for column, name in enumerate(self.cols):
            width = self.columnWidth(column)
            if not self.isColumnHidden(column) and width >= 32:
                self._column_width_cache[name] = width

        self._resizing_columns = True
        try:
            for column, (column_id, name) in enumerate(
                zip(self.column_ids, self.cols, strict=True)
            ):
                is_visible = column_id in visible_set
                self.setColumnHidden(column, not is_visible)
                if is_visible:
                    self.setColumnWidth(
                        column,
                        max(32, self._column_width_cache.get(name, 32)),
                    )
        finally:
            self._resizing_columns = False

        sort_column = self.sortColumn()
        if (
            self.isSortingEnabled()
            and 0 <= sort_column < len(self.cols)
            and self.isColumnHidden(sort_column)
            and visible_set
        ):
            first_visible_column = next(
                column
                for column, column_id in enumerate(self.column_ids)
                if column_id in visible_set
            )
            header = self.header()
            sort_order = (
                header.sortIndicatorOrder()
                if header is not None
                else QtCore.Qt.SortOrder.AscendingOrder
            )
            self.sortItems(first_visible_column, sort_order)

        if not self._manual_column_widths:
            self._resize_columns(force=True)

    def _build_header_menu(self):
        menu = qtw.QMenu(self)
        columns_menu = menu.addMenu("Columns")
        visible_ids = set(self.visible_column_ids())
        for column_id in self.column_ids:
            label = self.headerItem().text(self.column_ids.index(column_id))
            action = columns_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(column_id in visible_ids)
            action.setProperty("runTableColumnId", column_id)
            action.triggered.connect(
                lambda checked, selected=column_id, source=action: (
                    self._toggle_column_from_action(
                        selected,
                        checked,
                        source,
                    )
                )
            )

        columns_menu.addSeparator()
        defaults_action = columns_menu.addAction("Restore defaults")
        defaults_action.triggered.connect(self.reset_column_visibility)

        menu.addSeparator()
        reset_action = menu.addAction("Reset column widths")
        reset_action.triggered.connect(self.reset_column_widths)
        return menu

    def _toggle_column_from_action(self, column_id, visible, action):
        if not self.set_column_visible(column_id, visible):
            action.setChecked(column_id in self.visible_column_ids())

    def _open_header_menu(self, pos):
        header = self.header()
        if header is None:
            return
        menu = self._build_header_menu()
        try:
            menu.exec(header.mapToGlobal(pos))
        finally:
            if not sip.isdeleted(menu):
                menu.deleteLater()

    def _resize_columns(self, force=False):
        if self._manual_column_widths and not force:
            return

        header = self.header()
        if header is not None:
            header.setStretchLastSection(False)
            header.setMinimumSectionSize(32)

            for col in range(len(self.cols)):
                header.setSectionResizeMode(col, qtw.QHeaderView.ResizeMode.Interactive)

        viewport = self.viewport()
        available_width = viewport.width() if viewport is not None else 0
        visible_names = self.visible_columns()
        if not visible_names:
            return

        preferred_widths = {
            name: width
            for name, width in self._preferred_column_widths().items()
            if name in visible_names
        }
        preferred_width = sum(preferred_widths.values())
        if available_width <= 0:
            available_width = preferred_width

        if available_width < preferred_width:
            readable_widths = {
                name: width
                for name, width in self.readable_column_widths.items()
                if name in visible_names
            }
            minimum_widths = {
                name: width
                for name, width in self.minimum_column_widths.items()
                if name in visible_names
            }
            readable_width = sum(readable_widths.values())
            if available_width < readable_width:
                widths = self._grow_column_widths(
                    minimum_widths,
                    readable_widths,
                    available_width,
                    [
                        name
                        for name in self.compact_growth_order
                        if name in visible_names
                    ],
                )
            else:
                widths = self._grow_column_widths(
                    readable_widths,
                    preferred_widths,
                    available_width,
                    [
                        name
                        for name in self.preferred_growth_order
                        if name in visible_names
                    ],
                )
        else:
            extra_width = max(0, available_width - preferred_width)
            widths = dict(preferred_widths)
            elastic_name = next(
                (
                    name
                    for name in ("Setpoints", "Name", "Experiment", "Sample", "GUID")
                    if name in widths
                ),
                next(
                    (name for name in reversed(visible_names) if name != "Started"),
                    None,
                ),
            )
            if elastic_name is not None:
                widths[elastic_name] += extra_width

        self._resizing_columns = True
        try:
            for name, width in widths.items():
                self._column_width_cache[name] = width
                self.setColumnWidth(self.cols.index(name), width)
        finally:
            self._resizing_columns = False

    def _preferred_column_widths(self):
        """Return roomy widths adjusted for the active platform font."""
        widths = {
            **self.elastic_column_widths,
            **self.column_widths,
        }
        metrics = QtGui.QFontMetrics(self.font())
        for name, value in self.representative_column_values.items():
            widths[name] = max(widths[name], metrics.horizontalAdvance(value) + 12)
        return widths

    def _grow_column_widths(self, base_widths, target_widths, available_width, order):
        widths = dict(base_widths)
        deficit = sum(widths.values()) - available_width
        if deficit > 0:
            return widths

        extra_width = max(0, available_width - sum(widths.values()))
        for name in order:
            target = target_widths.get(name, widths.get(name, 0))
            grow_by = min(max(0, target - widths.get(name, 0)), extra_width)
            widths[name] = widths.get(name, 0) + grow_by
            extra_width -= grow_by
            if extra_width <= 0:
                break
        return widths

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_columns()

    def setRuns(self, runs):
        """
        Reset the table from controller-supplied plain run metadata.

        """
        self.clear()
        self.addRuns(runs)
        return runs

    def item_for_run_id(self, run_id: int | str) -> SortableTreeWidgetItem | None:
        """Find the row used by typed selection and run actions."""
        matches = self.findItems(str(run_id), QtCore.Qt.MatchFlag.MatchExactly, 0)
        if matches and isinstance(matches[0], SortableTreeWidgetItem):
            return matches[0]
        return None

    def metadata_for_id(self, run_id: int | str | None) -> dict[str, object]:
        """Copy one loaded row without materialising the whole run list."""
        item = self.item_for_run_id(run_id) if run_id is not None else None
        return dict(item.run_metadata) if item is not None else {}

    def all_run_metadata(self):
        runs = {}
        for index in range(self.topLevelItemCount()):
            item = self.topLevelItem(index)
            if item is None:
                continue

            run_id: int | str
            try:
                run_id = int(item.text(0))
            except ValueError:
                run_id = item.text(0)

            runs[run_id] = dict(getattr(item, "run_metadata", {}))
        return runs

    def visible_run_ids(self, limit=50):
        run_ids: list[int | str] = []
        viewport = self.viewport()
        if viewport is None:
            return run_ids

        viewport_rect = viewport.rect()
        for index in range(self.topLevelItemCount()):
            item = self.topLevelItem(index)
            if item is None:
                continue

            rect = self.visualItemRect(item)
            if not rect.isValid():
                continue
            if rect.bottom() < viewport_rect.top():
                continue
            if rect.top() > viewport_rect.bottom():
                if run_ids:
                    break
                continue

            run_id = self._item_run_id(item)
            if run_id is None:
                continue
            run_ids.append(run_id)
            if len(run_ids) >= limit:
                break
        return run_ids

    def table_selection(self) -> RunTableSelection:
        current = self.currentItem()
        return RunTableSelection(
            current.guid if isinstance(current, SortableTreeWidgetItem) else None,
            tuple(item.guid for item in self.selectedItems() if isinstance(item, SortableTreeWidgetItem)),
        )

    def restore_table_selection(self, selection: RunTableSelection) -> None:
        """Restore focus independently of selection after rebuilding the rows."""
        self.clearSelection()
        current = self._item_for_guid(selection.current)
        self.setCurrentItem(current, 0, QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)
        for guid in selection.selected:
            item = self._item_for_guid(guid)
            if item is not None:
                item.setSelected(True)

    def selected_run_ids(self):
        run_ids = []
        for item in self.selectedItems():
            if isinstance(item, SortableTreeWidgetItem):
                run_id = self._item_run_id(item)
                if run_id is not None:
                    run_ids.append(run_id)
        return run_ids

    def metadata_for_guid(self, guid: str) -> dict[str, object]:
        """Copy the row's current fields without exposing a mutable tree item."""
        item = self._item_for_guid(guid)
        return {} if item is None else dict(item.run_metadata)

    def run_id_for_guid(self, guid):
        item = self._item_for_guid(guid)
        if item is None:
            return None
        return self._item_run_id(item)

    def _item_run_id(self, item):
        try:
            return int(item.text(0))
        except (TypeError, ValueError):
            text = item.text(0)
            return text if text else None

    def checkWatching(self, statuses):
        """
        Apply controller-supplied statuses to unfinished runs.

        """
        statuses = statuses or {}
        to_remove = []
        updated_runs = {}
        for run in self.watching:
            status = _run_progress_patch(run.run_metadata, statuses.get(run.guid) or {})
            if not status:
                continue

            if status.get("database_modified_timestamp") is not None:
                run.run_metadata["database_modified_timestamp"] = status[
                    "database_modified_timestamp"
                ]

            if status.get("run_timestamp") is not None:
                run.run_metadata["run_timestamp"] = status["run_timestamp"]

            if status.get("is_completed") is not None:
                run.run_metadata["is_completed"] = bool(status["is_completed"])

            shape_metadata_changed = False
            for field in (
                "read_setpoint_count",
                "point_shape",
                "setpoint_shape",
                "setpoint_shape_source",
                "setpoint_count",
                "setpoint_count_source",
                "expected_results",
                "expected_results_source",
            ):
                if field not in status:
                    continue
                if run.run_metadata.get(field) != status[field]:
                    shape_metadata_changed = True
                # None is meaningful here: it clears a stale early inference.
                run.run_metadata[field] = status[field]

            if status.get("result_count") is not None:
                run.run_metadata["result_count"] = status["result_count"]

            if status.get("result_count") is not None or shape_metadata_changed:
                points_col = self.cols.index("Setpoints")
                run.setText(points_col, format_point_count(run.run_metadata))
                run.setData(
                    points_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                    point_count_sort_value(run.run_metadata),
                )
                complete_col = self.cols.index("Status")
                run.setText(complete_col, format_complete_cell(run.run_metadata))
                run.setData(
                    complete_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                    complete_cell_sort_value(run.run_metadata),
                )
                time_taken_col = self.cols.index("Duration")
                run.setText(time_taken_col, format_time_taken_seconds(run.run_metadata))
                run.setData(
                    time_taken_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                    time_taken_seconds(run.run_metadata),
                )

            if status.get("measurement_exception") is not None:
                run.run_metadata["measurement_exception"] = status[
                    "measurement_exception"
                ]
                complete_col = self.cols.index("Status")
                run.setText(complete_col, format_complete_cell(run.run_metadata))
                run.setData(
                    complete_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                    complete_cell_sort_value(run.run_metadata),
                )

            if status.get("storage_bytes") is not None:
                storage_col = self.cols.index("Size")
                run.run_metadata["storage_bytes"] = status["storage_bytes"]
                run.setText(storage_col, format_storage_size(status["storage_bytes"]))
                run.setData(
                    storage_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                    status["storage_bytes"],
                )

            completed_timestamp = status.get("completed_timestamp")
            if completed_timestamp is not None:
                run.run_metadata["completed_timestamp"] = completed_timestamp

            if run_is_complete(run.run_metadata):
                complete_col = self.cols.index("Status")
                run.setText(complete_col, format_complete_cell(run.run_metadata))
                run.setData(
                    complete_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                    complete_cell_sort_value(run.run_metadata),
                )
                time_taken_col = self.cols.index("Duration")
                run.setText(time_taken_col, format_time_taken_seconds(run.run_metadata))
                run.setData(
                    time_taken_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                    time_taken_seconds(run.run_metadata),
                )
                to_remove.append(run)

            self._refresh_metadata_columns(run)
            run.update_tooltip()
            self._refresh_metadata_loading(run)
            run_id: int | str
            try:
                run_id = int(run.text(0))
            except ValueError:
                run_id = run.text(0)
            updated_runs[run_id] = dict(run.run_metadata)

        # Remove runs outside for loops to prevent interfering with loop indexing
        for run in to_remove:
            self.watching.remove(run)

        return updated_runs

    @QtCore.pyqtSlot(QtCore.QPoint)
    def prepareMenu(self, pos):
        """
        Produces the context menu at mouse position on right click.
        Allows user to open specific plots from the selected run.

        Selects the row under the pointer before building actions so every menu
        command targets the row that was actually clicked.

        Parameters
        ----------
        pos : PyQt6.QtCore.QPoint
            The cursor position to open the menu at.

        """
        main = self.main_window()
        if main is None:
            return

        item = self.itemAt(pos)
        if item is None:
            main.show_status("Right-click a run to open its plot menu.", 3000)
            return
        item = cast(qtw.QTreeWidgetItem, item)
        while True:
            parent = item.parent()
            if parent is None:
                break
            item = parent
        if not isinstance(item, SortableTreeWidgetItem):
            return

        if item not in self.selectedItems():
            self.clearSelection()
            self.setCurrentItem(item)
            item.setSelected(True)

        menu = qtw.QMenu(self)

        if len(self.selectedItems()) > 1:
            selected_items = tuple(self.selectedItems())
            generation = getattr(main, "database_load_generation", None)
            export_selected = create_action("run.export_selected", menu)
            def export_group():
                if (generation == getattr(main, "database_load_generation", None)
                        and {id(item) for item in self.selectedItems()}
                        == {id(item) for item in selected_items}):
                    main.export_selected_runs_csv()
            export_selected.triggered.connect(export_group)
            menu.addAction(export_selected)
            self.itemSelectionChanged.connect(menu.close)
            model = self.model()
            if model is not None:
                model.modelAboutToBeReset.connect(menu.close)
            try:
                menu.exec(self.mapToGlobal(pos))
            finally:
                if not sip.isdeleted(menu):
                    menu.deleteLater()
            return

        open_all = create_action(
            "run.plot_selected_all",
            menu,
            text="&Plot all",
        )
        open_all.setShortcutContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
        guid = item.guid
        load_generation = getattr(main, "database_load_generation", None)

        def launch_current(callback, *args, **kwargs):
            # A queued input must not reuse this menu after selection or source
            # publication has replaced the row that supplied its measurements.
            if (getattr(main, "database_load_generation", None) == load_generation
                    and self._item_for_guid(guid) is item
                    and self.currentItem() is item
                    and item in self.selectedItems()):
                callback(*args, **kwargs)

        open_all.triggered.connect(lambda _: launch_current(main.open_selected_run_all))
        menu.addAction(open_all)

        selected_dataset = main.run_selection.dataset
        if selected_dataset is None:
            parameter_targets = [
                (str(name), None)
                for name in item.run_metadata.get("measure_parameters", ())
                if name
            ]
        else:
            parameter_targets = [
                (param.name, param)
                for param in selected_dataset.get_parameters()
                if param.depends_on
            ]

        for index, (parameter_name, param) in enumerate(parameter_targets):
            text = "  - " + parameter_name.replace("&", "&&")
            if index < len(MEASUREMENT_COMMANDS):
                open_win = create_action(MEASUREMENT_COMMANDS[index], menu, text=text)
                open_win.setShortcutContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
            else:
                open_win = QtGui.QAction(text, menu)

            if param is None:
                open_win.triggered.connect(
                    lambda _, name=parameter_name: launch_current(main.open_selected_measurement, name)
                )
            else:
                open_win.triggered.connect(
                    lambda _, selected_param=param: launch_current(main.openPlot,
                        params=[selected_param]
                    )
                )

            menu.addAction(open_win)

        # Model signals remain available when source publication blocks the
        # RunList's own signals. Ordinary incremental metadata updates do not
        # reset the model and leave this menu usable.
        self.itemSelectionChanged.connect(menu.close)
        model = self.model()
        if model is not None:
            model.modelAboutToBeReset.connect(menu.close)
        try:
            menu.exec(self.mapToGlobal(pos))
        finally:
            if not sip.isdeleted(menu):
                menu.deleteLater()

    @QtCore.pyqtSlot()
    def openKeyboardMenu(self):
        """
        Opens the run context menu from the keyboard.

        """
        item = self.currentItem()
        pos = self.visualItemRect(item).center() if item else self.rect().center()
        self.prepareMenu(pos)

    def main_window(self):
        """
        Returns the owning main window regardless of intermediate layouts.

        """
        window = self.window()
        if hasattr(window, "run_selection") and hasattr(window, "openPlot"):
            return window

        parent = self.parentWidget()
        while parent is not None:
            if hasattr(parent, "run_selection") and hasattr(parent, "openPlot"):
                return parent
            parent = parent.parentWidget()

        return None

    @QtCore.pyqtSlot()
    def onSelect(self):
        """
        Event handler for right/click on table.
        This emits a signal connected to:
            qplot.windows.main.MainWindow.updateSelected()
        for further loading.

        Returns
        -------
        None.

        """
        if len(self.selectedItems()) == 1:  # Check multiple items are not selected
            item = self.selectedItems()[0]
            if isinstance(item, SortableTreeWidgetItem):
                self.selected.emit(item.guid)
                return

        # A zero- or multiple-row selection must explicitly invalidate the
        # MainWindow's single-run action target.  Previously it emitted no
        # signal, leaving the previous single selection available to plot and
        # CSV actions even though it was no longer visible in the run list.
        self.nonSingleSelection.emit()

    @QtCore.pyqtSlot(qtw.QTreeWidgetItem, int)
    def _double_clicked(self, item, column):
        """
        Emits a signal to tell qplot.windows.main.MainWindow to open all params
        of selected row.

        Parameters
        ----------
        Unused but required by signal

        """
        self.plot.emit(None)

    def add_plot(self, target_win, param):
        """
        Event handler for add _ to _ context menu option

        Parameters
        ----------
        target_win : qplot.windows.plotWin.plotWidget
            The subplot will be added to this window.
        param : qcodes.dataset.descriptions.param_spec.ParamSpec
            The depandant parameter that will be added to the target_win.

        """
        main = self.main_window()
        if main is None:
            return

        selected = self.selectedItems()
        if not selected:
            return
        selected_item = selected[0]
        if not isinstance(selected_item, SortableTreeWidgetItem):
            return

        main.add_trace_to_plot(target_win, selected_item.guid, param.name, param=param)

    def add_all(self, target_win, param_dict):
        """
        Event handler for add _ to _ context menu all action.
        Add all plots which are able to be added to the target window

        Parameters
        ----------
        target_win : qplot.windows.plotWin.plotWidget
            The subplot will be added to this window.
        param_dict : dict{qcodes.dataset.descriptions.param_spec.ParamSpec}
            A dictionary of all parameters to try to add.

        """
        for param, depends_on in param_dict.items():
            if depends_on == target_win.param.depends_on_:
                self.add_plot(target_win, param)


class moreInfo(qtw.QTabWidget):
    openSnapshotPlots = QtCore.pyqtSignal()
    exportSnapshotCsv = QtCore.pyqtSignal()
    snapshotPageRequested = QtCore.pyqtSignal(object)
    snapshotFullValueRequested = QtCore.pyqtSignal(object)

    def __init__(self, *args, preview_size=None):
        super().__init__(*args)
        self.setObjectName("runDetailsTabs")
        self.setDocumentMode(True)
        self.tabBar().setExpanding(True)
        self._trusted_full_values = {}
        self._full_value_dialog = None
        self._trusted_detail_identity = None
        self._trusted_snapshot_session_token = ""
        self._pending_snapshot_value_request = None

        self.overview = CopyableTableWidget()
        self.parameters = CopyableTableWidget()
        self.preview = PreviewTab(preview_size=preview_size)
        self._update_preview_minimum_height()
        self.metadata = infoTree(expand_all=True, truncate_values=True)
        self.snapshot = infoTree(expand_all=True, truncate_values=False)
        self.raw = infoTree(
            expand_all=False,
            truncate_values=False,
            expand_top_level=True,
        )
        self.metadata.fullValueRequested.connect(self._show_trusted_full_value)
        self.raw.fullValueRequested.connect(self._show_trusted_full_value)
        self.snapshot.snapshotPageRequested.connect(self._relay_snapshot_page_request)
        self.snapshot.snapshotFullValueRequested.connect(
            self._relay_snapshot_full_value_request
        )

        self._setup_table(self.overview, ["Field", "Value"])
        self._setup_table(
            self.parameters,
            ["Name", "Label", "Unit", "From", "To", "Steps", "Delay", "Instrument"],
        )

        self.addTab(self.overview, "Overview")
        self.addTab(self.parameters, "Sweep parameters")
        self.addTab(self.preview, "Preview")
        self.addTab(self.metadata, "Metadata")
        self.addTab(self.snapshot, "Snapshot")
        self.addTab(self.raw, "Raw key-value")
        for index, tooltip in enumerate((
            "Summary of the selected run, including acquisition status and timing.",
            "Measured parameters and the setpoints on which they depend.",
            "Measurement previews. Double-click a supported preview to open its plot.",
            "Metadata recorded with this run.",
            "Instrument and station settings captured in the QCoDeS snapshot.",
            "Raw key-value fields recorded for this run.",
        )):
            self.setTabToolTip(index, tooltip)
        self.currentChanged.connect(self._preview_tab_changed)
        self._preview_tab_changed(self.currentIndex())

    def _preview_tab_changed(self, index):
        self.preview.set_preview_active(self.widget(index) is self.preview)

    def set_preview_size(self, preview_size):
        self.preview.set_preview_size(preview_size)
        self._update_preview_minimum_height()

    def _update_preview_minimum_height(self):
        preferred_height = self.preview.preferred_tab_height() + 36
        self.setMinimumHeight(max(1, round(preferred_height * COLLAPSE_MINIMUM_RATIO)))

    def _setup_table(self, table, headers):
        table.setObjectName("detailsTable")
        table.setColumnCount(len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().hide()
        table.verticalHeader().setMinimumSectionSize(16)
        table.verticalHeader().setDefaultSectionSize(20)
        table.horizontalHeader().setFixedHeight(22)
        table.setAlternatingRowColors(True)
        table.setEditTriggers(qtw.QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(qtw.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setTextElideMode(QtCore.Qt.TextElideMode.ElideRight)
        table.setWordWrap(False)
        table.horizontalHeader().setStretchLastSection(True)

    def setInfo(
        self,
        info,
        dataset=None,
        run_metadata=None,
        setpoint_summaries=None,
    ):
        self.clear()

        self._set_overview(info, dataset, run_metadata=run_metadata)
        self._set_parameters(info, dataset, setpoint_summaries)
        self.preview.set_current_run(dataset)
        self.metadata.setInfo(info.get("MetaData", {}))
        self.snapshot.setInfo(info.get("Snapshot", {}))
        self.raw.setInfo(info)

    def set_trusted_run_detail(self, detail: TrustedSelectedRunDetail) -> None:
        """Render a selected trusted run without dataset or database access."""
        self._set_plain_run_detail(detail, preview_guid=None)

    def set_trusted_derived_metadata(
        self,
        run_metadata,
        parameters,
        setpoint_summaries,
        metadata,
    ) -> None:
        """Render one Stage 5B metadata publication without database access."""

        run_metadata = self._trusted_run_metadata(run_metadata)
        guid = run_metadata.get("guid")
        self.clear(keep_preview=bool(guid) and self.preview.current_guid == guid)
        self._set_trusted_overview(run_metadata, parameters)
        self._set_trusted_parameters(
            tuple(parameters or ()),
            tuple(setpoint_summaries or ()),
            {},
        )
        self.preview.set_current_guid(guid)
        self.metadata.setBoundedView(normalize_presentation_tree(metadata or {}))
        unavailable = normalize_presentation_tree(
            {
                "Status": (
                    "Snapshot detail is not part of bounded background derived work."
                )
            }
        )
        self.snapshot.setBoundedView(unavailable)
        self.raw.setBoundedView(
            normalize_presentation_tree(
                {
                    "Run": run_metadata,
                    "Derived metadata": metadata or {},
                }
            )
        )

    def set_snapshot_run_detail(self, detail: TrustedSelectedRunDetail) -> None:
        """Render snapshot detail primitives and preview by plain GUID."""
        if not isinstance(detail, TrustedSelectedRunDetail):
            raise TypeError("detail must be a TrustedSelectedRunDetail.")
        guid = detail.run.as_dict().get("guid")
        self._set_plain_run_detail(detail, preview_guid=guid)

    def _set_plain_run_detail(self, detail, *, preview_guid) -> None:
        if not isinstance(detail, TrustedSelectedRunDetail):
            raise TypeError("detail must be a TrustedSelectedRunDetail.")

        detail_run = detail.run.as_dict()
        detail_guid = str(detail_run.get("guid") or "")
        detail_identity = (detail.run.run_id, detail_guid)
        raw_expanded = (
            self.raw.expandedPaths()
            if self._trusted_detail_identity == detail_identity
            else None
        )
        # Same-run preview cards retain their selected measurement keys when
        # they are redrawn. Clearing the preview first discards those keys.
        self.clear(keep_preview=bool(preview_guid) and self.preview.current_guid == preview_guid)
        self._trusted_detail_identity = detail_identity
        self._trusted_full_values = {
            value.identifier: value for value in detail.presentation.full_values
        }
        run_metadata = detail_run
        run_metadata.setdefault("run_id", detail.run.run_id)
        snapshot = detail.snapshot
        presentation = detail.presentation
        snapshot_parameters = {
            parameter.name: dict(parameter.fields) for parameter in snapshot.parameters
        }

        self._set_trusted_overview(run_metadata, detail.parameters)
        self._set_trusted_parameters(
            detail.parameters,
            detail.setpoint_summaries,
            snapshot_parameters,
            parameters_truncated=presentation.parameters_truncated,
        )
        if preview_guid is None:
            self.preview.show_trusted_live_placeholder()
        else:
            self.preview.set_current_guid(preview_guid)
        self.metadata.setBoundedView(presentation.metadata)
        self.snapshot.setBoundedView(snapshot, expand_all=False)
        self._trusted_snapshot_session_token = self.snapshot.snapshotSessionToken
        self.raw.setBoundedView(
            presentation.raw,
            expanded_paths=raw_expanded,
        )
        self.snapshot.expandDefaultSnapshotContainer()

    @QtCore.pyqtSlot(str, str)
    def _show_trusted_full_value(self, identifier, path) -> None:
        value = self._trusted_full_values.get(str(identifier))
        if value is None:
            return
        dialog = self._full_value_dialog
        if dialog is None:
            dialog = TrustedFullValueDialog(self)
            self._full_value_dialog = dialog
        dialog.show_value(
            path=str(path),
            text=value.text,
            utf8_bytes=value.utf8_bytes,
        )

    @QtCore.pyqtSlot(object)
    def _relay_snapshot_page_request(self, request) -> None:
        if (
            isinstance(request, SnapshotTreePageRequest)
            and request.session_token
            and request.session_token == self._trusted_snapshot_session_token
        ):
            self.snapshotPageRequested.emit(request)

    @QtCore.pyqtSlot(object)
    def _relay_snapshot_full_value_request(self, request) -> None:
        if (
            not isinstance(request, SnapshotTreeValueRequest)
            or not request.session_token
            or request.session_token != self._trusted_snapshot_session_token
            or self._pending_snapshot_value_request is not None
        ):
            return
        self._pending_snapshot_value_request = request
        self.snapshotFullValueRequested.emit(request)

    def accept_snapshot_page(self, page) -> bool:
        """Publish one already-bounded Snapshot page on the Qt owner thread."""

        if QtCore.QThread.currentThread() != self.thread():
            raise RuntimeError("Snapshot page publication must run on the Qt thread.")
        return self.snapshot.acceptSnapshotPage(page)

    def reject_snapshot_page(self, request) -> bool:
        """Release one failed page request without exposing stale content."""

        return self.reject_snapshot_request(request)

    def reject_snapshot_request(self, request) -> bool:
        """Release one exact failed Snapshot request without changing content."""

        if QtCore.QThread.currentThread() != self.thread():
            raise RuntimeError("Snapshot request rejection must run on the Qt thread.")
        if isinstance(request, SnapshotTreePageRequest):
            return self.snapshot.rejectSnapshotPage(request)
        if (
            isinstance(request, SnapshotTreeValueRequest)
            and request == self._pending_snapshot_value_request
            and request.session_token == self._trusted_snapshot_session_token
        ):
            self._pending_snapshot_value_request = None
            return True
        return False

    def show_snapshot_full_value(
        self,
        request: SnapshotTreeValueRequest,
        result,
    ) -> bool:
        """Show exact Snapshot text only after its complete request fence wins."""

        if QtCore.QThread.currentThread() != self.thread():
            raise RuntimeError("Snapshot value publication must run on the Qt thread.")
        if (
            not isinstance(request, SnapshotTreeValueRequest)
            or request != self._pending_snapshot_value_request
            or request.session_token != self._trusted_snapshot_session_token
        ):
            return False
        text = getattr(result, "text", None)
        utf8_bytes = getattr(result, "utf8_bytes", None)
        if not isinstance(text, str) or type(utf8_bytes) is not int or utf8_bytes < 0:
            return False
        try:
            if len(text.encode("utf-8")) != utf8_bytes:
                return False
        except UnicodeEncodeError:
            return False
        self._pending_snapshot_value_request = None
        dialog = self._full_value_dialog
        if dialog is None:
            dialog = TrustedFullValueDialog(self)
            self._full_value_dialog = dialog
        dialog.show_value(
            path=request.path,
            text=text,
            utf8_bytes=utf8_bytes,
        )
        return True

    def invalidate_trusted_snapshot(self) -> None:
        """Drop the active Snapshot session, its items, and any exact viewer."""

        if QtCore.QThread.currentThread() != self.thread():
            raise RuntimeError("Snapshot invalidation must run on the Qt thread.")
        self._trusted_snapshot_session_token = ""
        self._pending_snapshot_value_request = None
        self.snapshot.invalidateSnapshot()
        dialog = self._full_value_dialog
        self._full_value_dialog = None
        if dialog is not None:
            dialog.discard_value()
            dialog.deleteLater()

    def invalidate_trusted_full_values(self) -> None:
        """Drop the sole selected-detail backing and any open exact viewer."""

        self._trusted_full_values = {}
        self.invalidate_trusted_snapshot()
        for tree in (self.metadata, self.raw):
            iterator = qtw.QTreeWidgetItemIterator(tree)
            while iterator.value() is not None:
                item = iterator.value()
                item.setData(0, FULL_VALUE_ID_ROLE, None)
                item.setData(1, FULL_VALUE_ID_ROLE, None)
                iterator += 1

    def set_trusted_run_loading(
        self,
        run: TrustedRunRecord | Mapping[str, object] | None = None,
    ) -> None:
        """Render cached basics and loading placeholders without I/O."""
        run_metadata = self._trusted_run_metadata(run)
        self.clear()
        self._set_trusted_overview(run_metadata)
        self._set_parameter_message("Loading run details...")
        self.preview.show_trusted_live_placeholder()
        self._set_bounded_placeholder_views(
            run_metadata,
            "Status",
            "Loading run details...",
        )

    def set_snapshot_run_loading(
        self,
        run: TrustedRunRecord | Mapping[str, object] | None = None,
    ) -> None:
        """Render snapshot basics immediately and queue preview by GUID."""
        run_metadata = self._trusted_run_metadata(run)
        self.clear()
        self._set_trusted_overview(run_metadata)
        self._set_parameter_message("Loading run details...")
        self.preview.set_current_guid(run_metadata.get("guid"))
        self._set_bounded_placeholder_views(
            run_metadata,
            "Status",
            "Loading run details...",
        )

    def set_snapshot_run_unavailable(
        self,
        run: TrustedRunRecord | Mapping[str, object] | None = None,
    ) -> None:
        """Render fallback basics without starting selected-detail I/O.

        Snapshot-fallback previews retain their separately accepted GUID path,
        but ordinary row selection does not prepare another private database
        snapshot merely to fill the detail tabs.
        """
        run_metadata = self._trusted_run_metadata(run)
        message = (
            "Detailed run metadata is unavailable in snapshot mode. "
            "Use Open plots or Export raw CSV on the Overview tab to inspect this run."
        )
        # A detail update for the same row must not look like a reselection.
        self.clear(keep_preview=self.preview.current_guid == run_metadata.get("guid"))
        self._set_trusted_overview(run_metadata)
        self._set_parameter_message("Detailed run metadata unavailable")
        actions = qtw.QWidget(self.overview)
        buttons = qtw.QHBoxLayout(actions)
        buttons.setContentsMargins(2, 1, 2, 1)
        for title, signal in (("Open plots", self.openSnapshotPlots), ("Export raw CSV…", self.exportSnapshotCsv)):
            button = qtw.QPushButton(title, actions)
            button.clicked.connect(lambda _checked=False, request=signal: request.emit())
            buttons.addWidget(button)
        buttons.addStretch()
        self.overview.insertRow(0)
        self.overview.setItem(0, 0, qtw.QTableWidgetItem("Snapshot mode"))
        self.overview.setItem(0, 1, qtw.QTableWidgetItem())
        self.overview.setCellWidget(0, 1, actions)
        self.overview.setRowHeight(0, actions.sizeHint().height())
        self.preview.set_current_guid(run_metadata.get("guid"))
        self._set_bounded_placeholder_views(run_metadata, "Status", message)

    def set_trusted_run_error(
        self,
        error: BaseException | str,
        run: TrustedRunRecord | Mapping[str, object] | None = None,
    ) -> None:
        """Render a bounded trusted-detail failure while retaining basics."""
        run_metadata = self._trusted_run_metadata(run)
        message = bounded_presentation_error(error)
        self.clear()
        self._set_trusted_overview(run_metadata)
        self._set_parameter_message("Run details unavailable")
        self.preview.show_trusted_live_placeholder()
        self._set_bounded_placeholder_views(run_metadata, "Error", message)

    def set_snapshot_run_error(
        self,
        error: BaseException | str,
        run: TrustedRunRecord | Mapping[str, object] | None = None,
    ) -> None:
        """Retain snapshot preview and basics when detail loading fails."""
        run_metadata = self._trusted_run_metadata(run)
        message = bounded_presentation_error(error)
        self.clear()
        self._set_trusted_overview(run_metadata)
        self._set_parameter_message("Run details unavailable")
        self.preview.set_current_guid(run_metadata.get("guid"))
        self._set_bounded_placeholder_views(run_metadata, "Error", message)

    def _set_bounded_placeholder_views(self, run_metadata, field, message):
        status_view = normalize_presentation_tree({field: message})
        raw_view = normalize_presentation_tree({"Run": run_metadata, field: message})
        self.metadata.setBoundedView(status_view)
        self.snapshot.setBoundedView(status_view)
        self.raw.setBoundedView(raw_view)

    def update_live_run_details(self, run_metadata):
        """Patch authoritative live fields without rebuilding run details."""
        if not self._has_authoritative_run_state(run_metadata):
            return

        is_completed = run_metadata.get("is_completed")
        updates = {
            "Status": self._status_text(None, run_metadata),
            "Duration": self._time_taken_from_metadata(run_metadata),
            "Started": self._run_timestamp(None, run_metadata, "run_timestamp"),
        }
        data_points = self._trusted_data_points_text(run_metadata)
        if data_points is not None:
            updates["Data points"] = data_points
        elif any(
            field in run_metadata
            for field in ("read_setpoint_count", "setpoint_count")
        ):
            # An explicit unavailable count invalidates the previously shown
            # value. A status-only update carries no count observation.
            row = self._overview_row("Data points")
            if row is not None:
                self.overview.removeRow(row)
        if bool(is_completed):
            updates["Completed"] = self._run_timestamp(
                None,
                run_metadata,
                "completed_timestamp",
            )

        vertical_scroll_bar = cast(
            qtw.QScrollBar,
            self.overview.verticalScrollBar(),
        )
        horizontal_scroll_bar = cast(
            qtw.QScrollBar,
            self.overview.horizontalScrollBar(),
        )
        vertical_scroll = vertical_scroll_bar.value()
        horizontal_scroll = horizontal_scroll_bar.value()
        for field, value in updates.items():
            if self._has_value(value):
                self._set_overview_value(field, value)
        vertical_scroll_bar.setValue(vertical_scroll)
        horizontal_scroll_bar.setValue(horizontal_scroll)

    def clear(self, *, keep_preview=False):
        self.invalidate_trusted_full_values()
        self._trusted_detail_identity = None
        self.overview.setRowCount(0)
        self.parameters.clearSpans()
        self.parameters.setRowCount(0)
        if not keep_preview:
            self.preview.clear_current_run()
        self.metadata.clear()
        self.snapshot.clear()
        self.raw.clear()

    def scrollToTop(self):
        self.overview.scrollToTop()
        self.parameters.scrollToTop()
        self.metadata.scrollToTop()
        self.snapshot.scrollToTop()
        self.raw.scrollToTop()

    def _set_overview(self, info, dataset, run_metadata=None):
        structure = info.get("Data Structure", {})
        param_info = {
            key: value for key, value in structure.items() if isinstance(value, dict)
        }
        measured = list((run_metadata or {}).get("measure_parameters") or [])
        setpoints = list((run_metadata or {}).get("sweep_parameters") or [])
        if not measured and not setpoints and dataset is not None:
            params = list(dataset.get_parameters())
            setpoint_names = {
                axis for param in params for axis in getattr(param, "depends_on_", ())
            }
            measured = [
                getattr(param, "name", "")
                for param in params
                if getattr(param, "name", "") not in setpoint_names
            ]
            setpoints = [
                getattr(param, "name", "")
                for param in params
                if getattr(param, "name", "") in setpoint_names
            ]
        elif not measured and not setpoints:
            measured = [
                name for name, details in param_info.items() if details.get("axes")
            ]
            setpoints = [
                name for name, details in param_info.items() if not details.get("axes")
            ]

        rows = [
            ("Status", self._status_text(dataset, run_metadata)),
            ("Data points", structure.get("Data points")),
            ("Duration", self._time_taken_value(dataset, info, run_metadata)),
            ("Measured parameters", ", ".join(measured)),
            ("Setpoints", ", ".join(setpoints)),
            ("Started", self._run_timestamp(dataset, run_metadata, "run_timestamp")),
            (
                "Completed",
                self._run_timestamp(dataset, run_metadata, "completed_timestamp"),
            ),
            ("Experiment", self._run_attr(dataset, run_metadata, "exp_name")),
            ("Sample", self._run_attr(dataset, run_metadata, "sample_name")),
            ("Name", self._run_attr(dataset, run_metadata, "name")),
            ("GUID", self._run_attr(dataset, run_metadata, "guid")),
        ]
        rows = [(key, value) for key, value in rows if self._has_value(value)]

        self._fill_key_value_table(self.overview, rows)

    def _set_parameters(self, info, dataset, setpoint_summaries=None):
        params = list(dataset.get_parameters()) if dataset is not None else []
        snapshot_params = snapshot_parameters(info.get("Snapshot"))
        seen_axes = set()
        for param in params:
            for axis in getattr(param, "depends_on_", ()):
                if axis in seen_axes:
                    continue
                seen_axes.add(axis)

        setpoint_summaries = {
            str(name): dict(summary)
            for name, summary in (setpoint_summaries or {}).items()
        }
        setpoint_rows = []
        measured_rows = []

        for param in params:
            name = getattr(param, "name", "")
            snap = snapshot_params.get(name, {})
            is_setpoint = name in seen_axes and not getattr(param, "depends_on_", ())
            values = self._parameter_row_values(
                param, snap, is_setpoint, setpoint_summaries
            )

            if is_setpoint:
                setpoint_rows.append(values)
            else:
                measured_rows.append(values)

        self._fill_parameter_groups(setpoint_rows, measured_rows)

    def _set_trusted_overview(self, run_metadata, parameters=()):
        run_metadata = dict(bounded_selected_run_fields(run_metadata or {}))
        if parameters and not (
            run_metadata.get("measure_parameters")
            or run_metadata.get("sweep_parameters")
        ):
            setpoint_names = {
                name for parameter in parameters for name in parameter.depends_on
            }
            run_metadata["measure_parameters"] = [
                parameter.name
                for parameter in parameters
                if parameter.name not in setpoint_names
            ]
            run_metadata["sweep_parameters"] = [
                parameter.name
                for parameter in parameters
                if parameter.name in setpoint_names
            ]
            run_metadata = dict(bounded_selected_run_fields(run_metadata))
        info = {
            "Data Structure": {
                "Data points": self._trusted_data_points_text(run_metadata),
            }
        }
        self._set_overview(info, None, run_metadata=run_metadata)

    @staticmethod
    def _trusted_logical_point_count(run_metadata):
        acquired = run_metadata.get("read_setpoint_count")
        if type(acquired) is int and acquired >= 0:
            return acquired
        observed = run_metadata.get("setpoint_count")
        if (
            run_metadata.get("setpoint_count_source") == "observed"
            and type(observed) is int
            and observed >= 0
        ):
            return observed
        return None

    @classmethod
    def _trusted_data_points_text(cls, run_metadata):
        logical_count = cls._trusted_logical_point_count(run_metadata)
        if logical_count is None:
            return None
        if run_metadata.get("setpoint_shape") or run_metadata.get("point_shape"):
            formatted = format_point_count(run_metadata)
            if formatted != "unknown":
                return formatted
        return f"{logical_count:,}"

    def _set_trusted_parameters(
        self,
        parameters: tuple[TrustedParameterView, ...],
        summaries: tuple[TrustedSetpointSummary, ...],
        snapshot_params,
        *,
        parameters_truncated=False,
    ) -> None:
        seen_axes = set()
        for parameter in parameters:
            for axis in parameter.depends_on:
                if axis in seen_axes:
                    continue
                seen_axes.add(axis)

        summary_values = {
            summary.name: {
                "from": summary.first,
                "to": summary.last,
                "steps": summary.steps,
            }
            for summary in summaries
        }
        setpoint_rows = []
        measured_rows = []
        for parameter in parameters:
            snap = snapshot_params.get(parameter.name, {})
            is_setpoint = parameter.name in seen_axes and not parameter.depends_on
            values = self._parameter_row_values(
                parameter,
                snap,
                is_setpoint,
                summary_values,
            )
            if is_setpoint:
                setpoint_rows.append(values)
            else:
                measured_rows.append(values)

        self._fill_parameter_groups(setpoint_rows, measured_rows)
        if parameters_truncated:
            row = self.parameters.rowCount()
            self.parameters.insertRow(row)
            self.parameters.setSpan(row, 0, 1, self.parameters.columnCount())
            item = self._table_item(
                "Additional or oversized parameter details were omitted at "
                "presentation limits."
            )
            font = item.font()
            font.setItalic(True)
            item.setFont(font)
            self.parameters.setItem(row, 0, item)
            self._resize_table(self.parameters)

    def _fill_parameter_groups(self, setpoint_rows, measured_rows):
        groups = [
            ("Set parameters", setpoint_rows),
            ("Measure parameters", measured_rows),
        ]
        self.parameters.clearSpans()
        self.parameters.setRowCount(sum(1 + len(rows) for _, rows in groups))

        row = 0
        for heading, rows in groups:
            self._set_parameter_heading_row(row, heading)
            row += 1
            for values in rows:
                for col, value in enumerate(values):
                    self.parameters.setItem(
                        row, col, self._table_item(value, max_len=80)
                    )
                row += 1

        self._resize_table(self.parameters)

    def _set_parameter_message(self, message):
        self.parameters.clearSpans()
        self.parameters.setRowCount(1)
        self.parameters.setSpan(0, 0, 1, self.parameters.columnCount())
        item = self._table_item(message)
        font = item.font()
        font.setItalic(True)
        item.setFont(font)
        self.parameters.setItem(0, 0, item)
        self._resize_table(self.parameters)

    def _trusted_run_metadata(self, run):
        if run is None:
            return {}
        if isinstance(run, TrustedRunRecord):
            metadata = dict(run.fields)
            metadata.setdefault("run_id", run.run_id)
            return dict(bounded_selected_run_fields(metadata))
        if isinstance(run, Mapping):
            return dict(bounded_selected_run_fields(run))
        raise TypeError("run must be a TrustedRunRecord, mapping, or None.")

    def _set_parameter_heading_row(self, row, heading):
        for col in range(self.parameters.columnCount()):
            item = self._table_item(heading if col == 0 else "")
            font = item.font()
            font.setBold(True)
            item.setFont(font)
            item.setToolTip(heading)
            self.parameters.setItem(row, col, item)

    def _parameter_row_values(self, param, snap, is_setpoint, setpoint_summaries):
        name = getattr(param, "name", "")
        common = [
            name,
            getattr(param, "label", "") or snap.get("label", ""),
            getattr(param, "unit", "") or snap.get("unit", ""),
        ]
        instrument = snap.get("instrument_name", snap.get("instrument", ""))

        if not is_setpoint:
            return common + ["", "", "", "", instrument]

        summary = setpoint_summaries.get(name, {})
        return common + [
            summary.get("from", snap.get("value", snap.get("raw_value", ""))),
            summary.get("to", snap.get("value", snap.get("raw_value", ""))),
            summary.get("steps", ""),
            self._parameter_delay(snap),
            instrument,
        ]

    def _parameter_delay(self, snap):
        for key in ("delay", "post_delay", "inter_delay"):
            value = snap.get(key)
            if self._has_value(value):
                return value
        return ""

    def _time_taken_value(self, dataset, info, run_metadata=None):
        if self._has_authoritative_run_state(run_metadata):
            return self._time_taken_from_metadata(run_metadata)

        started = self._dataset_attr(dataset, "run_timestamp_raw")
        completed = self._dataset_attr(dataset, "completed_timestamp_raw")
        if not self._has_value(started):
            started = self._dataset_attr(dataset, "run_timestamp")
        if not self._has_value(completed):
            completed = self._dataset_attr(dataset, "completed_timestamp")
        if not self._has_value(started):
            return ""

        end = completed if self._has_value(completed) else (
            (run_metadata or {}).get("database_modified_timestamp")
        )
        if not self._has_value(end):
            return ""
        try:
            seconds = max(
                0, self._timestamp_seconds(end) - self._timestamp_seconds(started)
            )
        except (TypeError, ValueError):
            return ""

        per_point = self._time_per_point(seconds, info, dataset)
        if self._has_value(per_point):
            return f"{seconds:.2f} s\t({format_duration_dhms(seconds)}; {per_point} s/point)"
        return f"{seconds:.2f} s\t({format_duration_dhms(seconds)})"

    def _time_taken_from_metadata(self, run_metadata):
        seconds = time_taken_seconds(run_metadata)
        if seconds is None:
            return ""

        points = self._trusted_logical_point_count(run_metadata)
        per_point = self._time_per_point(
            seconds,
            {"Data Structure": {"Data points": points}},
            None,
        )
        if self._has_value(per_point):
            return f"{seconds:.2f} s\t({format_duration_dhms(seconds)}; {per_point} s/point)"
        return f"{seconds:.2f} s\t({format_duration_dhms(seconds)})"

    def _timestamp_seconds(self, value):
        if isinstance(value, (int, float)):
            return float(value)

        if isinstance(value, datetime):
            return value.timestamp()

        text = str(value)
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                return datetime.strptime(text, fmt).timestamp()
            except ValueError:
                pass

        return float(value)

    def _time_per_point(self, seconds, info, dataset):
        points = info.get("Data Structure", {}).get("Data points")
        try:
            points = float(points)
        except (TypeError, ValueError):
            return ""

        if points <= 0:
            return ""

        return f"{seconds / points:.3g}"

    def _fill_key_value_table(self, table, rows):
        table.setRowCount(len(rows))
        for row, (key, value) in enumerate(rows):
            table.setItem(row, 0, self._table_item(key))
            table.setItem(row, 1, self._table_item(value, max_len=140))
        self._resize_table(table)

    def _resize_table(self, table):
        header = table.horizontalHeader()
        last_col = table.columnCount() - 1
        stretch_cols = {last_col}
        if table.columnCount() > 2:
            stretch_cols.update({0, 1})

        for col in range(table.columnCount()):
            if col in stretch_cols:
                header.setSectionResizeMode(col, qtw.QHeaderView.ResizeMode.Stretch)
            else:
                header.setSectionResizeMode(
                    col, qtw.QHeaderView.ResizeMode.ResizeToContents
                )
        header.setStretchLastSection(False)
        for row in range(table.rowCount()):
            table.setRowHeight(row, 20)

    def _table_item(self, value, max_len=None):
        text = format_value(value, max_len=max_len)
        item = qtw.QTableWidgetItem(text)
        tooltip, _truncated = bounded_presentation_text(
            format_value(value),
            limit=TRUSTED_PRESENTATION_MAX_TOOLTIP_BYTES,
        )
        item.setToolTip(tooltip)
        return item

    def _dataset_attr(self, dataset, name):
        if dataset is None:
            return ""
        value = getattr(dataset, name, "")
        return value() if callable(value) else value

    def _run_attr(self, dataset, run_metadata, name):
        if run_metadata is not None:
            value = run_metadata.get(name)
            if self._has_value(value):
                return value
        return self._dataset_attr(dataset, name)

    def _run_timestamp(self, dataset, run_metadata, name):
        if self._has_authoritative_run_state(run_metadata):
            if name == "completed_timestamp" and not bool(
                run_metadata.get("is_completed")
            ):
                return ""
            value = run_metadata.get(name)
        else:
            value = self._dataset_attr(dataset, name)
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
        return value

    def _status_text(self, dataset, run_metadata=None):
        if self._has_authoritative_run_state(run_metadata):
            return format_run_state(run_metadata)

        running = self._dataset_attr(dataset, "running")
        if running is True:
            return format_run_state({"is_completed": False})
        if running is False:
            return format_run_state({"is_completed": True})
        return ""

    def _has_authoritative_run_state(self, run_metadata):
        return run_metadata is not None and "is_completed" in run_metadata

    def _set_overview_value(self, field, value):
        row = self._overview_row(field)
        if row is None:
            row = self._overview_insert_row(field)
            self.overview.insertRow(row)
            self.overview.setItem(row, 0, self._table_item(field))
        self.overview.setItem(row, 1, self._table_item(value))
        self.overview.setRowHeight(row, 20)

    def _overview_row(self, field):
        for row in range(self.overview.rowCount()):
            item = self.overview.item(row, 0)
            if item is not None and item.text() == field:
                return row
        return None

    def _overview_insert_row(self, field):
        field_order = (
            "Status",
            "Data points",
            "Duration",
            "Measured parameters",
            "Setpoints",
            "Started",
            "Completed",
            "Experiment",
            "Sample",
            "Name",
            "GUID",
        )
        target_order = field_order.index(field)
        for row in range(self.overview.rowCount()):
            item = self.overview.item(row, 0)
            if item is None:
                continue
            try:
                current_order = field_order.index(item.text())
            except ValueError:
                continue
            if current_order > target_order:
                return row
        return self.overview.rowCount()

    def _has_value(self, value):
        return value is not None and value != ""
