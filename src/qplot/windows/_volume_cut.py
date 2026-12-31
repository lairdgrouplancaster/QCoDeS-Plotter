"""Live coordinate-bound volume cuts and independent frozen 2D snapshots."""

from copy import copy
from dataclasses import dataclass, replace
from html import escape
from math import isfinite
from typing import Any

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw
from qcodes.dataset.descriptions.param_spec import ParamSpec

from qplot.datahandling.complex_data import ComplexSamples
from qplot.datahandling.plot_progress import PlotProgress
from qplot.tools.operation_registry import OperationQuantity
from qplot.tools.plot_csv import CsvColumns
from qplot.tools.plot_result import PlotLoadResult, capture_plot_result
from qplot.tools.volume_cuts import CutSelection, extract_cut
from qplot.tools.worker import loader

from ._commands import CUT_MOVEMENTS, bind_panel_toggle
from ._plot_annotation import SHOW_SOURCE_ANNOTATION_KEY
from ._plot_export import CutCsvMetadata
from ._plot_host import PlotHost
from ._plot_publication import Absent, PlotSnapshot, StagedDisplay
from ._signal_blocking import blocked_signals
from ._small_dialogs import close_default, dialog_layout, resize_dialog
from ._source_consumer import SourceConsumerRegistration
from ._volume_publication import (
    PlaneProcessing,
    component_metadata,
    plane_processing_description,
)
from ._widgets import CopyableTableWidget
from .plot1d import plot1d
from .plot2d import plot2d


def _process_cut_line(worker, coordinate, values, coordinate_param, value_param, input_x):
    """Operate on physical inputs, then put the result on the requested axes."""
    reversed_inputs = input_x == value_param.name
    if reversed_inputs:
        coordinate, values = values, coordinate
        coordinate_param, value_param = value_param, coordinate_param
    worker.axis_data = {"x": coordinate, "y": values}
    worker.axis_param = {"x": coordinate_param, "y": copy(value_param)}
    worker.display_param = worker.axis_param["y"]
    worker.processing.apply_operations()
    if worker.axes_dict["x"] != coordinate_param.name:
        for mapping in (worker.axis_data, worker.axis_param):
            mapping["x"], mapping["y"] = mapping["y"], mapping["x"]
    worker.display_param = worker.axis_param["y"]


class CutLoader(loader):
    def __init__(self, *args, volume, selection, slice_operations, source_param,
                 source_params, cut_input_x=None, source_complex_mode="magnitude", **kwargs):
        kwargs["read_data"] = False
        super().__init__(*args, **kwargs)
        self.volume = volume
        self.selection = selection
        self.slice_operations = slice_operations
        self.source_param = source_param
        self.source_params = source_params
        self.source_complex_mode = source_complex_mode
        self.cut_input_x = cut_input_x
        self.source_signature: tuple[Any, ...] = ()
        self.cut_description = ""
        self.cut_metadata: tuple[tuple[str, object], ...] = ()

    def _run(self):
        try:
            self._check_cancelled()
            self._require_expected_source_current()
            self.region_sizes: list[int] = []
            x, y, counts, value_param = extract_cut(
                self.volume, self.selection, self.slice_operations, self.source_param, self.source_params,
                check=self._check_cancelled, cancelled=self.is_cancelled,
                complex_mode=self.source_complex_mode, region_sizes=self.region_sizes,
                progress=lambda n, total: setattr(self, "_progress", PlotProgress(
                    "Extracting cut through slices", n, total, stage=2)),
            )
            if self.volume.has_complex_samples and self.selection.kind != "mean":
                raw_x, raw_values, _, _ = extract_cut(
                    self.volume, self.selection, (), self.source_param, self.source_params,
                    check=self._check_cancelled, cancelled=self.is_cancelled, recorded_samples=True,
                )
                self.complex_samples = ComplexSamples(
                    (raw_x,), (self.source_params[self.selection.varying],),
                    raw_values, self.source_complex_mode,
                )
            _process_cut_line(self, x, y, self.source_params[self.selection.varying], value_param,
                              self.cut_input_x)
            self.dataset_completed = self.volume.completed
            self.loaded_from_sql_heatmap = True
            self.dataset_length_at_start = self.volume.revision
            self.loaded_point_count = len(x)
            self._check_cancelled()
            self._require_expected_source_current()
            self.counts = counts
            self._emit_finished(True, replace(capture_plot_result(self), slice_volume=self.volume))
        except Exception as error:
            if self.is_cancelled():
                self._finish_cancelled()
            else:
                self.emitter.errorOccurred.emit(error)
                self._emit_finished(False)


class _CutTargetItem(pg.TargetItem):
    sigClicked = QtCore.pyqtSignal(object, object)

    def mouseClickEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.sigClicked.emit(self, event)
            event.accept()
        else:
            super().mouseClickEvent(event)


@dataclass(frozen=True, slots=True, eq=False)
class DisplayedCut:
    """The provenance and coverage of one accepted line, independent of navigation."""

    refresh_generation: int
    selection: CutSelection
    metadata: tuple[tuple[str, object], ...]
    description: str
    depth_is_output: bool
    counts: np.ndarray
    depths: np.ndarray
    sizes: tuple[int, ...]

    def with_coverage(self, capture: CsvColumns, y_param: Any) -> CsvColumns:
        if (self.selection.kind == "mean" and not self.depth_is_output and len(capture.columns) == 2
                and np.array_equal(capture.columns[1 if y_param.name == self.selection.depth else 0], self.depths)):
            return replace(capture, headers=(*capture.headers, "finite_cells"),
                           columns=(*capture.columns, self.counts.copy()))
        return capture


class VolumeCut(plot1d):
    _requires_volume_source = True
    bind_cut_operations = True

    def __init__(self, dataset_key, param, source, selection, config, threadPool,
                 dataset_holder, **kwargs):
        self.source = source
        self.source_param = param
        self.selection = selection
        plane = source._planes.accepted
        if plane is None:
            raise ValueError("No slice is ready for a cut.")
        self.volume = plane.volume
        self.slice_operations = plane.operations
        self.slice_operation_state = plane.operation_state
        self.source_complex_mode = plane.complex_mode
        self._registration = SourceConsumerRegistration(source)
        self._cut = StagedDisplay[DisplayedCut]()
        self.marker = None
        self.depth_marker = None
        synthetic = ParamSpec(param.name, "numeric", label=param.label, unit=param.unit,
                              depends_on=[selection.varying])
        super().__init__(dataset_key, synthetic, config, threadPool, dataset_holder, **kwargs)
        self.end_wait.connect(self._cut_settled)
        self.cut_id = source._reserve_sweep_id()
        self.cut_color = pg.intColor(self.cut_id, hues=12)
        self._plot_source_info = (dataset_key.database_path, self.ds.run_id, f"{param.label or param.name} · cut {self.cut_id + 1}")

    def initAxes(self):
        super().initAxes()
        self.axes_dock.hide()
        self.axes_dock.toggleViewAction().setVisible(False)

    def change_axis(self, key):
        # A cut's named varying coordinate is fixed by its definition.
        with QtCore.QSignalBlocker(self.axis_dropdown[key]):
            self.axis_dropdown[key].setCurrentText(self._axis_selection[key])

    def initFrame(self):
        super().initFrame()
        self.setMinimumSize(600, 420)
        self.line.setData(connect="finite")
        self.line.setPen(pg.mkPen(self.cut_color, width=2))
        self.cut_toolbar = qtw.QToolBar(self)
        bind_panel_toggle(self, self.cut_toolbar, "toolbar.axis_control")
        self.addToolBarBreak()
        self.addToolBar(self.cut_toolbar)
        self.raw_data = qtw.QCheckBox("Raw data")
        self.raw_data.setToolTip("Use measured values before the source slice operations are applied.")
        self.raw_data.toggled.connect(lambda _: self._reload_cut())
        self.cut_toolbar.addWidget(self.raw_data)
        self.pin_slice = qtw.QCheckBox("Pin to this slice")
        self.pin_slice.setToolTip("Keep this cut at the current depth when navigating the source volume.")
        self.pin_slice.toggled.connect(lambda _: self.source_updated())
        pin_action = self.cut_toolbar.addWidget(self.pin_slice)
        assert pin_action is not None
        pin_action.setVisible(self.selection.kind in ("h", "v"))
        self.position_controls = {}
        names = [self.selection.y] if self.selection.kind == "h" else [self.selection.x] if self.selection.kind == "v" else [self.selection.x, self.selection.y]
        if self.selection.kind == "mean":
            names = []
        for name in names:
            self.cut_toolbar.addWidget(qtw.QLabel(f" Requested {name}: "))
            entry = qtw.QLineEdit()
            entry.setToolTip("Enter the fixed coordinate and press Return. "
                             "The cut annotation identifies the displayed data.")
            entry.setMaximumWidth(120)
            entry.setText(repr(self.selection.x_value if name == self.selection.x else self.selection.y_value))
            entry.returnPressed.connect(lambda name=name: self._position_entered(name))
            self.cut_toolbar.addWidget(entry)
            self.position_controls[name] = entry
        self.coverage_label = qtw.QLabel()
        self.coverage_label.setToolTip("Coverage of measured data contributing to this cut.")
        self.cut_toolbar.addWidget(self.coverage_label)
        self.coverage_action = QtGui.QAction("Coverage…", self)
        self.coverage_action.setToolTip("Show how many measured cells contribute at each depth.")
        self.coverage_action.triggered.connect(self.show_coverage)
        self.cut_toolbar.addAction(self.coverage_action)
        self.coverage_action.setVisible(self.selection.kind == "mean")
        self._registration.register(self)
        self.source._cuts.append(self)
        self.source.plane_changed.connect(self._plane_changed)
        self._create_marker()
        if self.marker is not None:
            self.source.activate_volume_cut(self)

    def _create_marker(self):
        s = self.selection
        if s.kind in ("h", "v"):
            self.marker = pg.InfiniteLine(pos=s.y_value if s.kind == "h" else s.x_value,
                                          angle=0 if s.kind == "h" else 90, movable=True,
                                          pen=pg.mkPen(self.cut_color, width=2),
                                          label=str(self.cut_id + 1))
            self.marker.sigPositionChangeFinished.connect(self._marker_moved)
        elif s.kind == "d":
            self.marker = _CutTargetItem(pos=(s.x_value, s.y_value), movable=True,
                                        pen=pg.mkPen(self.cut_color), label=str(self.cut_id + 1))
            self.marker.sigPositionChangeFinished.connect(self._marker_moved)
        if self.marker is not None:
            self.marker.hide()
            self.source._add_plot_overlay(self.marker)
            self.marker.sigClicked.connect(lambda *_: self.source.activate_volume_cut(self))
        if s.kind in ("d", "mean"):
            self.depth_marker = pg.InfiniteLine(pos=s.depth_value or 0, movable=True,
                                               pen=pg.mkPen(self.cut_color, style=QtCore.Qt.PenStyle.DashLine))
            self._add_plot_overlay(self.depth_marker)
            self.depth_marker.sigPositionChangeFinished.connect(self._depth_moved)
            self.plot.scene().sigMouseClicked.connect(self._curve_clicked)

    def _position_entered(self, name):
        try:
            value = float(self.position_controls[name].text())
            if not np.isfinite(value):
                raise ValueError()
        except ValueError:
            self.show_status("Enter a finite coordinate.", 5000)
            return
        index = self.volume.nearest_index(name, value)
        values = self.volume.axes[name]
        if values.size:
            self.selection = replace(self.selection, **{
                "x_value" if name == self.selection.x else "y_value": float(values[index])})
            self._reload_cut()

    def _marker_moved(self):
        if self.marker is None:
            return
        self.source.activate_volume_cut(self)
        s = self.selection
        if s.kind == "d":
            positions = {s.x: self.marker.pos().x(), s.y: self.marker.pos().y()}
        else:
            positions = {s.y if s.kind == "h" else s.x: self.marker.value()}
        changes = {}
        for name, value in positions.items():
            values = self.volume.axes[name]
            index = self.volume.nearest_index(name, value)
            if values.size:
                changes["x_value" if name == s.x else "y_value"] = float(values[index])
        self.selection = replace(s, **changes)
        self._reload_cut()

    def _sync_marker(self):
        """Only the published cut can supply a position for the source figure."""
        if self.marker is None:
            return
        cut = self._cut.accepted
        if self._closed or self.plot_retry_required or cut is None or not self.source.displays_cut_plane(cut.selection):
            self.marker.hide()
            return
        s = cut.selection
        with blocked_signals(self.marker):
            if s.kind == "d":
                self.marker.setPos(s.x_value, s.y_value)
            else:
                self.marker.setAngle(0 if s.kind == "h" else 90)
                self.marker.setValue(s.y_value if s.kind == "h" else s.x_value)
        self.marker.show()

    def move_marker(self, key):
        # A following cut can still edit its new position while its previous
        # samples belong to another depth. Pinned cuts there cannot move.
        if self.marker is None or self._closed or not self.source.displays_cut_plane(self.selection):
            return False
        s = self.selection
        movement = CUT_MOVEMENTS.get(key)
        if movement is None:
            return False
        horizontal = movement.axis == "x"
        if s.kind == "h" and horizontal or s.kind == "v" and not horizontal:
            return False
        name = s.x if horizontal else s.y
        values = self.volume.axes[name]
        value = s.x_value if horizontal else s.y_value
        index = min(max(0, self.volume.nearest_index(name, value) + movement.step), len(values) - 1)
        self.selection = replace(s, **{"x_value" if horizontal else "y_value": float(values[index])})
        self._reload_cut()
        return True

    def _depth_moved(self):
        if self.depth_marker is not None:
            self._select_depth_at(self.depth_marker.value())

    def _depth_dimension(self):
        vertical = self.__dict__.get("axis_param", {}).get("y")
        return "y" if getattr(vertical, "name", None) == self.selection.depth else "x"

    def _depth_navigation_available(self):
        cut = self._cut.rendering
        if cut is not None and cut.depth_is_output:
            return False
        mapped_vertical_depth = self._depth_dimension() == "y" and (
            self.line.opts.get("derivativeMode") or self.line.opts.get("subtractMeanMode")
        )
        plane = self.source._planes.accepted
        return (plane is not None and plane.depth_parameter.name == self.selection.depth
                and not self.line.opts.get("fftMode") and not self.line.opts.get("phasemapMode")
                and not mapped_vertical_depth)

    def _select_depth_at(self, position):
        if (self._closed or self.source._closed or not self._depth_navigation_available()
                or self.source._depth_name() != self.selection.depth):
            return
        axis = self._axis_scale_axis_for_line(self.line, self._depth_dimension())
        physical = self.view_to_data(axis, position)
        if not isfinite(physical):
            return
        depths = self.volume.axes[self.selection.depth]
        index = self.volume.nearest_index(self.selection.depth, physical)
        if self._axis_scale_log_mode(axis):
            index = max(index, int(np.searchsorted(depths, 0., side="right")))
        if index < len(depths):
            self.source.select_slice(index)

    def _sync_depth_marker(self):
        marker = self.depth_marker
        if marker is None or self._closed:
            return
        target = self._marquee_viewbox()
        current = marker.getViewBox()
        if current is not target:
            if current is not None:
                current.removeItem(marker)
            self._add_plot_overlay(marker, target)
        dimension = self._depth_dimension()
        axis = self._axis_scale_axis_for_line(self.line, dimension)
        plane = self.source._planes.accepted
        depth = plane.frame.depth if plane is not None else None
        position = self.data_to_view(axis, depth) if depth is not None else np.nan
        visible = self._depth_navigation_available() and isfinite(position)
        marker.setVisible(visible)
        if visible:
            angle = 90 if dimension == "x" else 0
            with QtCore.QSignalBlocker(marker):
                if marker.angle != angle:
                    marker.setAngle(angle)
                marker.setValue(position)

    def _sync_axis_scale_line_log_mode(self, trace_key, line):
        super()._sync_axis_scale_line_log_mode(trace_key, line)
        if line is self.line:
            self._sync_depth_marker()

    def _curve_clicked(self, event):
        if self.depth_marker is None:
            return
        if event.button() == QtCore.Qt.MouseButton.LeftButton and self.plot.sceneBoundingRect().contains(event.scenePos()):
            point = self._marquee_viewbox().mapSceneToView(event.scenePos())
            self._select_depth_at(point.x() if self._depth_dimension() == "x" else point.y())

    def _plane_changed(self):
        if self.selection.kind in ("h", "v"):
            self.pin_slice.setChecked(True)

    def source_updated(self, *, automatic=False):
        plane = self.source._planes.accepted
        if self._closed or plane is None:
            return
        self.volume = plane.volume
        self.source_complex_mode = plane.complex_mode
        s = self.selection
        axes = plane.axes
        if axes == {"x": s.y, "y": s.x}:
            self.selection = replace(s, x=s.y, y=s.x, x_value=s.y_value, y_value=s.x_value,
                                     kind={"h": "v", "v": "h"}.get(s.kind, s.kind),
                                     bounds=None if s.bounds is None else (*s.bounds[2:], *s.bounds[:2]))
        same_plane = axes == {"x": self.selection.x, "y": self.selection.y}
        if same_plane:
            self.slice_operations = plane.operations
            self.slice_operation_state = plane.operation_state
            if self.selection.kind in ("h", "v") and not self.pin_slice.isChecked():
                self.selection = replace(self.selection, depth_value=plane.frame.depth)
        # Keep the latest inputs for a manual retry, without showing a marker
        # for data that the cut has not displayed.
        self._sync_depth_marker()
        self._sync_marker()
        controller = self._refresh_controller()
        if not controller.allows_refresh(automatic=automatic):
            return
        # Coalesce a matching in-flight cut, but only reuse a settled request
        # if its publication succeeded. A failed request must remain retryable.
        worker = controller.worker
        if (worker is None or worker.source_signature != self._requested_source_signature()
                or not controller.busy and not self._cut_is_current()):
            self._reload_cut(automatic=automatic)

    def _requested_source_signature(self):
        return (self.volume, self.selection, self.slice_operation_state.entries,
                self.source_complex_mode, self.raw_data.isChecked())

    def _cut_is_current(self) -> bool:
        cut = self._cut.accepted
        return cut is not None and cut.refresh_generation == self._refresh_controller().generation

    def _cut_settled(self):
        controller = self._refresh_controller()
        if self._closed or controller.busy:
            return
        cut = self._cut.accepted
        self.coverage_label.setText(
            f" Valid cells per depth: {cut.counts.min()}–{cut.counts.max()}"
            if cut is not None and cut.selection.kind == "mean" and cut.counts.size else "")
        self._sync_marker()

    def _reload_cut(self, *, automatic=False):
        if not self._plot_setup_complete or self._closed:
            return
        s = self.selection
        for name, entry in self.position_controls.items():
            entry.setText(repr(s.x_value if name == s.x else s.y_value))
        # A drag already moved the marker. Restore it before admission, since
        # refusing a changed physical input need not start or settle a worker.
        self._sync_marker()
        self._load_navigation(automatic=automatic)

    def operation_quantity(self, state, mode, result=None):
        component = self.source_complex_mode if self.volume.has_complex_samples else None
        quantity = OperationQuantity(self.source_param.name, component)
        if not self.raw_data.isChecked():
            axes = {"x": OperationQuantity(self.selection.x), "y": OperationQuantity(self.selection.y)}
            for call in self.slice_operations:
                quantity = quantity.after(call, axes)
        return quantity

    def _create_plot_loader(self, *args, operation_state, **kwargs):
        state = operation_state
        worker = CutLoader(*args, volume=self.volume, selection=self.selection,
                           slice_operations=() if self.raw_data.isChecked() else self.slice_operations,
                           source_param=self.source_param, source_params=self.source.param_dict,
                           source_complex_mode=self.source_complex_mode, cut_input_x=state.cut_input_x, **kwargs)
        worker.source_signature = self._requested_source_signature()
        worker.cut_description = self._requested_description()
        worker.cut_metadata = (
            ("cut", worker.cut_description), ("database", self._dataset_key.database_path),
            ("run_guid", self._guid), ("source_revision", self.volume.revision),
            ("slice_operations", "raw" if self.raw_data.isChecked() else str(self.slice_operation_state.entries)),
            ("cut_operations", str(state.entries)),
            *component_metadata(self.volume, self.source_complex_mode),
        )
        if state.entries:
            worker.cut_metadata += (("cut_input_x", state.cut_input_x or self.selection.varying),)
        return worker

    def _prepare_plot_publication(self, worker, result):
        publication = self._refresh_publication_for(worker)
        assert publication is not None
        self._cut.stage(publication, DisplayedCut(
            self._refresh_controller().generation, worker.selection,
            worker.cut_metadata, worker.cut_description,
            worker.cut_input_x == self.source_param.name,
            worker.counts, worker.volume.axes[worker.selection.depth], tuple(worker.region_sizes),
        ))

    def refreshWindow(self, force=False):
        if not self._plot_setup_complete or self._closed:
            return
        if force:
            self._reload_cut()
        # The retained parent owns the acquisition clock. Each accepted parent
        # revision calls source_updated; cut navigation never opens a database.

    def _ensure_refresh_monitor(self):
        self.monitor.stop()

    def _complete_plot_publication(self, worker):
        if not self._publication_step(worker, self._update_plot_annotation):
            return
        self._sync_depth_marker()

    def _display_committed(self, publication):
        # A trace_updated observer may export the parent before end_wait.
        self._sync_marker()

    def _requested_description(self):
        s = self.selection
        if s.kind == "mean":
            fixed = f"{s.x}, {s.y} region {s.bounds}"
        else:
            fixed = ", ".join(f"{name}={value} {self.source.param_dict[name].unit}" for name, value in
                              ((s.x, s.x_value), (s.y, s.y_value), (s.depth, s.depth_value)) if name != s.varying)
        if self.raw_data.isChecked():
            source = "raw"
        elif self.slice_operation_state.entries:
            source = f"processed slices ({self.slice_operation_state.description('plot2d')})"
        else:
            source = "no slice operations"
        return f"Cut {self.cut_id + 1}: {fixed} · {source}"

    def _update_plot_annotation(self):
        super()._update_plot_annotation()
        if self.__dict__.get("raw_data") is not None:
            cut = self._cut.rendering
            _append_annotation(self, cut.description if cut is not None else self._requested_description())

    def _marquee_cut_description(self) -> str | None:
        cut = self._cut.accepted
        return cut.description if cut is not None else None

    @property
    def overlay_source_ready(self) -> bool:
        # A cancelled retry can leave restored buffers without a displayed cut.
        return super().overlay_source_ready and self._cut.accepted is not None

    @property
    def cut_csv_metadata(self) -> CutCsvMetadata:
        cut = self._cut.accepted
        if cut is None:
            raise ValueError("No cut is ready to export.")
        return CutCsvMetadata(cut.metadata, cut.description, unit_columns=(("x_unit", "x"), ("value_unit", "y")),
                              coverage=cut.with_coverage)

    def show_coverage(self):
        cut = self._cut.accepted
        if cut is None:
            return
        selection = cut.selection
        if selection.kind != "mean" or selection.bounds is None:
            return
        dialog = qtw.QDialog(self)
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("Mean-cut coverage by depth")
        layout = dialog_layout(dialog)
        params = self.source.param_dict
        left, right, bottom, top = selection.bounds
        run = self._plot_source_info[1]
        heading = qtw.QLabel(
            f"Run {run} · {self.source_param.label or self.source_param.name} · Cut {self.cut_id + 1}\n"
            f"{selection.x}: {left:g} to {right:g} {params[selection.x].unit}   "
            f"{selection.y}: {bottom:g} to {top:g} {params[selection.y].unit}"
        )
        heading.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        layout.addWidget(heading)
        table = CopyableTableWidget(len(cut.counts), 3)
        table.setAccessibleName("Mean-cut coverage by depth")
        depth = params[selection.depth]
        depth_name = depth.label or depth.name
        table.setHorizontalHeaderLabels([
            f"{depth_name} ({depth.unit})" if depth.unit else depth_name, "Finite cells", "Selected cells",
        ])
        horizontal_header, vertical_header = table.horizontalHeader(), table.verticalHeader()
        assert horizontal_header is not None and vertical_header is not None
        horizontal_header.setSectionResizeMode(qtw.QHeaderView.ResizeMode.Stretch)
        vertical_header.hide()
        table.setEditTriggers(qtw.QAbstractItemView.EditTrigger.NoEditTriggers)
        for row, (coordinate, count, total) in enumerate(zip(
            cut.depths, cut.counts, cut.sizes, strict=True,
        )):
            table.setItem(row, 0, qtw.QTableWidgetItem(str(coordinate)))
            table.setItem(row, 1, qtw.QTableWidgetItem(str(count)))
            table.setItem(row, 2, qtw.QTableWidgetItem(str(total)))
        layout.addWidget(table)
        buttons = qtw.QDialogButtonBox(qtw.QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)
        close_default(buttons)
        resize_dialog(dialog, 400, 360)
        dialog.show()

    def _native_transform_labels_changed(self, _value=None):
        super()._native_transform_labels_changed(_value)
        self._sync_depth_marker()

    def closeEvent(self, event):
        if self in self.source._cuts:
            self.source._cuts.remove(self)
        if self.source.__dict__.get("_active_volume_cut") is self:
            self.source._active_volume_cut = None
        if self.marker is not None:
            self.source._remove_plot_overlay(self.marker)
            self.marker = None
        remaining = self._registration.release()
        try:
            self.source.plane_changed.disconnect(self._plane_changed)
        except (TypeError, RuntimeError):
            pass
        if remaining == 0 and self.source._closed:
            self.source.cancel_plot_refresh()
            self.source._release_volume()
        super().closeEvent(event)
        self.volume = None
        self._refresh_controller().forget_worker()


def _append_annotation(window, text):
    label = window.__dict__.get("source_annotation")
    if label is not None:
        window._set_plot_annotation_visible(True)
        show_source = window.config.get(SHOW_SOURCE_ANNOTATION_KEY)
        prefix = label.text + "\n" if show_source else ""
        rich_prefix = (label.rich_text or "") + "<br>" if show_source else ""
        label.set_source_text(prefix + text, label.item.font(), label.item.defaultTextColor(),
                              rich_text=rich_prefix + escape(text), background=label.background)


class FrozenLoader(loader):
    def __init__(self, *args, frozen_result, operation_state, **kwargs):
        kwargs["read_data"] = False
        super().__init__(*args, **kwargs)
        self.frozen_result = frozen_result
        self.operation_state = operation_state
        self.cut_input_x = operation_state.cut_input_x

    def _process_plane(self, original):
        transposed = self.axes_dict["x"] != original.axis_param["x"].name
        order = ("y", "x") if transposed else ("x", "y")
        axes = dict(zip(("x", "y"), order, strict=True))
        self.axis_data = {axis: original.axis_data[other].copy() for axis, other in axes.items()}
        self.axis_param = {axis: original.axis_param[other] for axis, other in axes.items()}
        self.display_param = copy(original.display_param)
        if self.complex_samples is not None and transposed:
            self.complex_samples = replace(
                self.complex_samples,
                coordinates=self.complex_samples.coordinates[::-1],
                parameters=self.complex_samples.parameters[::-1],
            )
        self.dataGrid = (original.dataGrid.T if transposed else original.dataGrid).copy()
        self.processing.apply_operations()
        if self.complex_samples is not None:
            self.complex_samples = self.complex_samples.bind_grid(
                self.axis_data["x"], self.axis_data["y"], check=self._check_cancelled,
            )

    def _run(self):
        try:
            self._check_cancelled()
            self._require_expected_source_current()
            original = self.frozen_result
            self.complex_samples = original.complex_samples
            if original.dataGrid is None:
                _process_cut_line(
                    self, original.axis_data["x"].copy(), original.axis_data["y"].copy(),
                    original.axis_param["x"], original.axis_param["y"], self.cut_input_x,
                )
            else:
                self._process_plane(original)
            self.dataset_completed = True
            self.loaded_from_sql_heatmap = True
            self.heatmap_full_resolution = True
            self.dataset_length_at_start = original.dataset_length_at_start
            self.loaded_point_count = original.loaded_point_count
            self._check_cancelled()
            self._emit_finished(True, capture_plot_result(self))
        except Exception as error:
            self.emitter.errorOccurred.emit(error)
            self._emit_finished(False)


@dataclass(frozen=True, eq=False)
class FrozenSnapshot(PlotSnapshot):
    _displayed_frozen_metadata: tuple[tuple[str, object], ...] | Absent


def _transpose_metadata(fields: tuple[tuple[str, object], ...]) -> tuple[tuple[str, object], ...]:
    return tuple((name, value.transposed() if isinstance(value, PlaneProcessing) else value)
                 for name, value in fields)


class _FrozenPlotMixin(PlotHost):
    """Publish post-freeze operations with the values they produced."""

    _display_snapshot: type[PlotSnapshot] = FrozenSnapshot
    _operation_column: str
    _frozen_result: PlotLoadResult
    _frozen_description: str
    _frozen_metadata: tuple[tuple[str, object], ...]
    _displayed_frozen_metadata: tuple[tuple[str, object], ...] = ()
    oper_widget: Any

    @property
    def processing_description(self) -> str:
        return plane_processing_description(self._displayed_frozen_metadata)

    def operation_quantity(self, state, mode, result=None):
        # The component and inherited processing are fixed at freeze time.
        return OperationQuantity(self._frozen_result.display_param.name)

    def _create_plot_loader(self, *args, **kwargs):
        return FrozenLoader(*args, frozen_result=self._frozen_result, **kwargs)

    def _prepare_plot_publication(self, worker, result):
        # Keep inherited provenance immutable across reapplication and removal.
        plane = self._frozen_result.dataGrid is not None
        fields = self._frozen_metadata
        if plane and result.axis_param["x"].name != self._frozen_result.axis_param["x"].name:
            fields = _transpose_metadata(fields)
        self._displayed_frozen_metadata = fields
        state = worker.operation_state
        if state.entries:
            value = PlaneProcessing(state) if plane else str(state.entries)
            self._displayed_frozen_metadata += ((self._operation_column, value),)
            if not plane:
                name = worker.cut_input_x or self._frozen_result.axis_param["x"].name
                self._displayed_frozen_metadata += (("cut_input_x", name),)

    def _refresh_monitor_required(self, dataset=None):
        return False

    def _update_plot_annotation(self):
        super()._update_plot_annotation()
        _append_annotation(self, self._frozen_description)


class FrozenSlice(_FrozenPlotMixin, plot2d):
    """A detached, already processed plane with normal 2D appearance/export."""

    _uses_heatmap_viewport = False
    _operation_column = "frozen_operations"

    def _prepare_heatmap_swap(self) -> bool:
        # Match the live volume. The frozen result stays in its original frame.
        controller = self._refresh_controller()
        controller.retain_apply(transpose_plane=True)
        if controller.busy:
            # The normal 2D refresh waits for completion. Prevent a late
            # publication in the old orientation replacing the new controls.
            controller.request_cancel(controller.worker)
        self.oper_widget.restore_state(self.oper_widget.capture_state(transpose=True))
        return True

    @staticmethod
    def capture_snapshot(param, source):
        plane = source._planes.accepted
        if plane is None:
            raise ValueError("No slice is ready to freeze.")
        axes = plane.axes
        result = plane.detached_result()
        synthetic = ParamSpec(param.name, "numeric", label=result.display_param.label,
                              unit=result.display_param.unit, depends_on=[axes["y"], axes["x"]])
        levels = tuple(source.bar.levels()) if "bar" in source.__dict__ else None
        return synthetic, result, "Frozen · " + source._slice_description(), plane.metadata(), levels

    def _frozen_plot_args(self):
        return self.param, self._frozen_result, self._frozen_description, self._frozen_metadata, self._frozen_levels

    def __init__(self, dataset_key, param, result, description, metadata, levels, config,
                 threadPool, dataset_holder, **kwargs):
        self._frozen_result = result
        self._frozen_description = description
        self._frozen_metadata = metadata
        self._frozen_levels = levels
        super().__init__(dataset_key, param, config, threadPool, dataset_holder, **kwargs)
        if self._frozen_levels is not None:
            self.retain_colour_limits(self._frozen_levels)

    def _heatmap_csv_metadata(self, order):
        fields = self._displayed_frozen_metadata
        if order[0] == "y":
            fields = _transpose_metadata(fields)
        return (*fields, ("x_unit", self.axis_param[order[0]].unit),
                ("y_unit", self.axis_param[order[1]].unit), ("value_unit", self.display_param.unit))

    def _cut_complex_samples(self, role, fixed_index):
        samples = self.complex_samples
        if samples is None or samples.grid_indices is None:
            return None
        axis = 0 if role == "x" else 1
        indices = samples.grid_indices[fixed_index, :] if axis == 0 else samples.grid_indices[:, fixed_index]
        acquired = indices >= 0
        source_indices = indices[acquired]
        coordinates = self.axis_data[role].copy()
        coordinates[acquired] = samples.coordinates[axis][source_indices]
        # Processing can fill a displayed cell that has no recorded value.
        values = np.full(indices.shape, np.nan, dtype=samples.values.dtype)
        values[acquired] = samples.values[source_indices]
        return ComplexSamples((coordinates,), (samples.parameters[axis],), values, samples.mode)

    def openSweep(self, side):
        if self.__dict__.get("dataGrid") is None or not self.dataGrid.size:
            return
        # A popup can clear hover before the chosen action runs. Only a
        # non-menu invocation without a pointer defaults to the centre.
        selected = self._resolve_cut(side, default_centre=True)
        if selected is None:
            return
        fixed_axis, index = selected
        role = "x" if fixed_axis == "y" else "y"
        values = self.dataGrid[index, :] if role == "x" else self.dataGrid[:, index]
        fixed = self.axis_param[fixed_axis]
        coordinate = self.axis_data[fixed_axis][index]
        param = ParamSpec(self.param.name, "numeric", label=self.display_param.label,
                         unit=self.display_param.unit, depends_on=[self.axis_param[role].name])
        result = replace(self._frozen_result, dataGrid=None, display_param=copy(self.display_param),
                         complex_samples=self._cut_complex_samples(role, index),
                         axis_data={"x": self.axis_data[role].copy(), "y": values.copy()},
                         axis_param={"x": self.axis_param[role], "y": copy(self.display_param)})
        description = f"{self._frozen_description} · {fixed.name} = {coordinate} {fixed.unit}"
        metadata = (*self._displayed_frozen_metadata, (f"{fixed.name} ({fixed.unit})", coordinate))
        self.open_subplot.emit(FrozenLine, self._dataset_key,
                               (param, result, description, metadata))


class FrozenLine(_FrozenPlotMixin, plot1d):
    bind_cut_operations = True
    _operation_column = "cut_operations"

    @property
    def processing_description(self) -> str:
        state = self.displayed_operations
        cut = state.description("plot1d") if state and state.entries else ""
        return " then ".join(stage for stage in (super().processing_description, cut) if stage)

    def _frozen_plot_args(self):
        return self.param, self._frozen_result, self._frozen_description, self._frozen_metadata

    def __init__(self, dataset_key, param, result, description, metadata, config,
                 threadPool, dataset_holder, **kwargs):
        self._frozen_result = result
        self._frozen_description = description
        self._frozen_metadata = metadata
        super().__init__(dataset_key, param, config, threadPool, dataset_holder, **kwargs)

    def initFrame(self):
        super().initFrame()
        self.line.setData(connect="finite")

    @property
    def cut_csv_metadata(self) -> CutCsvMetadata:
        return CutCsvMetadata(self._displayed_frozen_metadata, self._frozen_description,
                              unit_columns=(("x_unit", "x"), ("y_unit", "y"), ("value_unit", "y")))
