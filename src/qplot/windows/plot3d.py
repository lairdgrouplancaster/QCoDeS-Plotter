"""A coordinate-preserving 3D slice viewer built on the normal heatmap UI."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.datahandling.plot_progress import PlotProgress
from qplot.diagnostics import log_exception
from qplot.tools.plot_csv import HeatmapCsv
from qplot.tools.volume_cuts import CutSelection
from qplot.tools.volume_worker import VolumeLoader, VolumeTask, processed_plane

from ._commands import command_spec, create_action
from ._complex_plots import set_cursor_value
from ._fenced_work import quietly
from ._plot_transform_labels import statistics_row
from ._range_controls import RangeState
from ._signal_blocking import blocked_signals
from ._source_consumer import SourceConsumerRegistration
from ._volume_publication import DisplayedPlane, VolumePublication, VolumeSnapshot
from ._widgets.operations import OperationsState
from .plot2d import plot2d

if TYPE_CHECKING:
    from ._volume_cut import VolumeCut


@dataclass(frozen=True, slots=True)
class _PlaneAxis:
    """One physical parameter's view within a particular slice plane."""

    bounds: RangeState
    selection: tuple[float, float] | None


class plot3d(plot2d):
    """One volume and one independently selectable, processed viewing plane."""

    cursor_has_depth = True
    cut_commands = (*plot2d.cut_commands, ("slice.depth_cut", "d"))
    # Slice workers read full-resolution planes from their private index.
    _uses_heatmap_viewport = False
    plane_changed = QtCore.pyqtSignal()
    _initial_load_message = "3D viewer ready; indexing recorded coordinates..."
    _display_snapshot = VolumeSnapshot

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._planes = VolumePublication()
        self._requested_depth: tuple[int, float | None] | None = None
        self._navigation_only = False
        self._selected_coordinates = {}
        self._plane_operations: dict[tuple[str, str], OperationsState] = {}
        self._plane_views: dict[str, dict[str, _PlaneAxis]] = {}
        self._range_task = None
        self._prefetch_task = None
        self._range_key = None
        self._range_complete = False
        self._shared_levels = None
        self._cuts: dict[VolumeCut, SourceConsumerRegistration] = {}
        self._active_volume_cut: VolumeCut | None = None
        self._color_mode = "volume"
        self._last_auto_mode = "volume"
        self._frozen = False

    @property
    def volume(self):
        plane = self._planes.rendering
        return plane.volume if plane is not None else None

    @property
    def slice_frame(self):
        plane = self._planes.rendering
        return plane.frame if plane is not None else None

    @property
    def _applied_operation_state(self):
        plane = self._planes.rendering
        return plane.operation_state if plane is not None else OperationsState((), 0)

    @property
    def _depth_index(self):
        if self._requested_depth is not None:
            return self._requested_depth[0]
        frame = self.slice_frame
        return frame.index if frame is not None else 0

    @property
    def _depth_value(self):
        if self._requested_depth is not None:
            return self._requested_depth[1]
        frame = self.slice_frame
        return frame.depth if frame is not None else None

    def initAxes(self):
        super().initAxes()
        for axis, name in zip(("x", "y"), self.param.depends_on_[-1:-3:-1], strict=True):
            with QtCore.QSignalBlocker(self.axis_dropdown[axis]):
                self.axis_dropdown[axis].setCurrentText(name)
        self._axis_selection = self.axis_options

    def initOperations(self):
        super().initOperations()
        self.oper_dock.setWindowTitle("Slice operations")
        action = self.oper_dock.toggleViewAction()
        assert action is not None
        self._slice_operations_action = action
        self.closed.connect(lambda _plot: action.setEnabled(False))
        self.oper_widget.main_layout.itemAt(0).widget().setText("Slice operations")
        self.oper_widget.setToolTip("Applied to each full 2D plane, independently of zoom and selection.")
        self._update_operation_labels()

    def _update_operation_labels(self):
        self.oper_widget.set_derivative_labels(self.param.label or self.param.name, self.axis_options)

    def initFrame(self):
        super().initFrame()
        self.setMinimumHeight(560)
        self.addToolBarBreak(QtCore.Qt.ToolBarArea.TopToolBarArea)
        self.slice_toolbar = qtw.QToolBar("3D slice", self)
        self.slice_toolbar.setObjectName("sliceControls")
        self.slice_toolbar.setMovable(True)
        self.slice_toolbar.setAllowedAreas(
            QtCore.Qt.ToolBarArea.TopToolBarArea | QtCore.Qt.ToolBarArea.BottomToolBarArea)
        self.addToolBar(QtCore.Qt.ToolBarArea.TopToolBarArea, self.slice_toolbar)
        self.slice_panel = qtw.QGroupBox()
        self.slice_panel.setAccessibleName("3D slice controls")
        self.slice_panel.setObjectName("slicePanel")
        self.slice_panel.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Preferred)
        panel_layout = qtw.QVBoxLayout(self.slice_panel)
        panel_layout.setContentsMargins(8, 6, 8, 6)
        panel_layout.setSpacing(4)
        controls = qtw.QGridLayout()
        controls.setHorizontalSpacing(6)
        controls.setVerticalSpacing(4)
        for column in (1, 3):
            controls.addItem(qtw.QSpacerItem(
                20, 0, qtw.QSizePolicy.Policy.Preferred, qtw.QSizePolicy.Policy.Minimum,
            ), 0, column, 2, 1)
        controls.setColumnStretch(4, 1)
        panel_layout.addLayout(controls)
        axis_controls = qtw.QGridLayout()
        axis_controls.setHorizontalSpacing(6)
        axis_controls.setVerticalSpacing(4)
        controls.addLayout(axis_controls, 0, 0, 2, 1)
        self.slice_toolbar.addWidget(self.slice_panel)
        for row, axis in enumerate(("x", "y")):
            self.axis_dropdown[axis].setMinimumContentsLength(12)
            self.axis_dropdown[axis].setMinimumWidth(85)
            self.axis_dropdown[axis].setSizeAdjustPolicy(
                qtw.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            axis_controls.addWidget(qtw.QLabel(f"{axis.upper()}:"), row, 0)
            axis_controls.addWidget(self.axis_dropdown[axis], row, 1)
        self.depth_label = qtw.QLabel()
        self.follow_latest = qtw.QCheckBox("Follow latest")
        self.follow_latest.setToolTip("Follow the last acquired depth coordinate; manual navigation turns this off.")
        self.follow_latest.toggled.connect(self._follow_latest_changed)
        self.color_mode = qtw.QComboBox()
        self.color_mode.setMinimumContentsLength(10)
        self.color_mode.setMinimumWidth(85)
        self.color_mode.setSizeAdjustPolicy(
            qtw.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        for label, mode in (("Whole volume", "volume"), ("Current slice", "slice"), ("Manual", "locked")):
            self.color_mode.addItem(label, mode)
        self.color_mode.setToolTip("Use the whole volume or current slice for automatic colour limits. "
                                   "Manual keeps the chosen limits.")
        self.color_mode.currentIndexChanged.connect(self._color_mode_changed)
        color_row = qtw.QHBoxLayout()
        color_row.setSpacing(6)
        controls.addLayout(color_row, 0, 2, 2, 1, QtCore.Qt.AlignmentFlag.AlignTop)
        color_row.addWidget(qtw.QLabel("Colour:"))
        color_row.addWidget(self.color_mode)
        self.navigator = qtw.QGridLayout()
        self.navigator.setHorizontalSpacing(6)
        self.navigator.setVerticalSpacing(4)
        self.navigator.addItem(qtw.QSpacerItem(
            12, 0, qtw.QSizePolicy.Policy.Preferred, qtw.QSizePolicy.Policy.Minimum,
        ), 0, 3, 2, 1)
        self.navigator.setColumnStretch(4, 1)
        controls.addLayout(self.navigator, 0, 4, 2, 1)
        self.slice_slider = qtw.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slice_slider.setMinimumWidth(60)
        self.slice_slider.setTracking(True)
        self.slice_slider.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        self.slice_slider.setToolTip("Slice index")
        self.slice_slider.sliderPressed.connect(
            lambda: self.slice_slider.setCursor(QtCore.Qt.CursorShape.ClosedHandCursor))
        self.slice_slider.sliderReleased.connect(
            lambda: self.slice_slider.setCursor(QtCore.Qt.CursorShape.OpenHandCursor))
        self.slice_slider.valueChanged.connect(self.select_slice)
        self.navigator.addWidget(self.slice_slider, 0, 4)
        label_alignment = QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter
        self.navigator.addWidget(qtw.QLabel("Slice:"), 0, 0, label_alignment)
        self.slice_index = qtw.QSpinBox()
        self.slice_index.setToolTip("Slice index")
        self.slice_index.setKeyboardTracking(False)
        self.slice_index.valueChanged.connect(self.select_slice)
        self.slice_index.setMaximumWidth(120)
        self.navigator.addWidget(self.slice_index, 0, 1)
        self.navigator.addWidget(self.depth_label, 1, 0, label_alignment)
        self.depth_entry = qtw.QLineEdit()
        self.depth_entry.setMinimumWidth(85)
        self.depth_entry.setMaximumWidth(120)
        self.depth_entry.setToolTip("Enter a coordinate; select the nearest recorded plane.")
        self.depth_entry.returnPressed.connect(self._select_coordinate)
        self.navigator.addWidget(self.depth_entry, 1, 1)
        self.depth_unit = qtw.QLabel()
        self.navigator.addWidget(self.depth_unit, 1, 2)
        self.navigator.addWidget(self.follow_latest, 1, 4)
        self.volume_status = qtw.QToolBar("Volume status", self.slice_panel)
        self.volume_status.setObjectName("volumeStatus")
        self.volume_status.setMovable(False)
        self.volume_status.setStyleSheet("QToolBar#volumeStatus { border: none; padding: 0; }")
        panel_layout.addWidget(self.volume_status)
        self.slice_status = qtw.QLabel(" Waiting for coordinates")
        self.volume_status.addWidget(self.slice_status)
        self.range_status = qtw.QLabel()
        self.range_status.setToolTip("Progress of the scan used to determine colour limits across the volume.")
        self.range_status.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Preferred)
        self.volume_status.addWidget(self.range_status)
        self.stop_range = QtGui.QAction("Stop colour scan", self)
        self.stop_range.setToolTip("Cancel the background scan for whole-volume colour limits.")
        self.stop_range.triggered.connect(self._stop_color_scan)
        self.volume_status.addAction(self.stop_range)
        self.stop_range.setVisible(False)
        self._range_timer = QtCore.QTimer(self)
        self._range_timer.setInterval(100)
        self._range_timer.timeout.connect(self._range_progress)
        self.slice_slider.installEventFilter(self)
        self._sync_depth_controls()
        self._update_depth_label()

    def initLabels(self):
        super().initLabels()
        self._update_cursor_tooltip()

    def update_theme(self, config):
        super().update_theme(config)
        if "_cursor_values" in self.__dict__:
            self._update_cursor_tooltip()

    def _plot_layout_controls(self):
        return super()._plot_layout_controls() + tuple(
            control for name in ("slice_toolbar", "volume_status")
            if (control := self.__dict__.get(name)) is not None)

    def apply_cursor_label_widths(self):
        super().apply_cursor_label_widths()
        labels = self.__dict__.get("pos_labels", {})
        for label in labels.values():
            label.setAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter)

    def _update_cursor_tooltip(self):
        if "cursor_readout" not in self.__dict__:
            return
        plane = self._planes.rendering
        axes = (plane.result.axis_param if plane is not None else
                {role: self.param_dict[name] for role, name in self.axis_options.items()})
        parameters = (("X", axes["x"]), ("Y", axes["y"]),
                      ("Depth", plane.depth_parameter if plane is not None else self.param_dict[self._depth_name()]),
                      ("Value", plane.result.display_param if plane is not None else self.param))
        lines = ["Indices: [X, Y, depth] (zero-based).", "Values: (X, Y, depth, value).",
                 "— means no finite value is available at this position."]
        for role, parameter in parameters:
            label = parameter.name
            if parameter.label and parameter.label != parameter.name:
                label += f" — {parameter.label}"
            if parameter.unit:
                label += f" ({parameter.unit})"
            lines.append(f"{role}: {label}")
        values = [self.pos_labels[role].text().strip() for role in ("x", "y", "depth", "z")]
        if any(values):
            lines.append(f"Current: {self.pos_labels['index'].text()} ({', '.join(values)})")
        self.cursor_readout.setToolTip("\n".join(lines))

    def format_cursor_number(self, value):
        return super().format_cursor_number(value) if np.isfinite(value) else "—"

    def _update_depth_readout(self):
        """The displayed slice coordinate is known independently of the cursor."""
        depth_label = self.pos_labels.get("depth")
        if depth_label is None:
            return
        visible = not self.pos_labels["z"].isHidden()
        depth_label.setVisible(visible)
        self._cursor_depth_separator.setVisible(visible)
        value = self.slice_frame.depth if self.slice_frame is not None else None
        if visible and value is not None:
            set_cursor_value(self, "depth", value)
        else:
            depth_label.setText("")

    def _retire_cursor_values(self) -> None:
        super()._retire_cursor_values()
        self._update_depth_readout()
        self._update_cursor_tooltip()

    def mouseMoved(self, pos):
        super().mouseMoved(pos)
        self._update_depth_readout()
        inside = self.plot.sceneBoundingRect().contains(pos)
        if inside:
            for role in ("x", "y", "depth", "z"):
                label = self.pos_labels[role]
                if not label.isHidden() and not label.text().strip():
                    label.setText("—")
        self._update_cursor_tooltip()

    def initContextMenu(self):
        super().initContextMenu()
        self._slice_action("slice.previous", lambda: self.step_slice(-1))
        self._slice_action("slice.next", lambda: self.step_slice(1))
        self._slice_action("slice.first", lambda: self.select_slice(0))
        self._slice_action("slice.last", lambda: self.select_slice(self.slice_index.maximum()))
        self.freeze_slice_action = QtGui.QAction("Freeze slice as 2D plot", self)
        self.freeze_slice_action.setEnabled(False)
        self.freeze_slice_action.triggered.connect(self.freeze_slice)
        self.vbMenu.insertAction(self.savePlotPdfAction, self.freeze_slice_action)
        self.vbMenu.insertSeparator(self.savePlotPdfAction)
        self.end_wait.connect(self._sync_freeze_slice_action)
        self.vbMenu.aboutToShow.connect(self._sync_freeze_slice_action)

    def _slice_action(self, name, callback):
        action = create_action(name, self)
        self.register_shortcut(action, command_spec(name))
        def invoke():
            if isinstance(qtw.QApplication.focusWidget(), (qtw.QLineEdit, qtw.QAbstractSpinBox, qtw.QComboBox)):
                return
            callback()
        action.triggered.connect(invoke)
        self.vbMenu.insertAction(self.savePlotPdfAction, action)

    def _depth_name(self):
        return next(name for name in self.param.depends_on_ if name not in self.axis_options.values())

    def _update_depth_label(self):
        name = self._displayed_depth_name()
        self.depth_label.setText(f"  {name}: ")
        self.depth_label.setToolTip(f"Depth: {self.param_dict[name].label or name}")
        self.depth_unit.setText(f" {self.param_dict[name].unit} ")

    def _depth_text(self, value, name):
        if value is None:
            return ""
        # Keep routine floating-point tails out of the controls, but retain
        # enough digits that accepting the displayed value selects this plane.
        for digits in (8, 12, 17):
            text = format(value, f".{digits}g")
            if self.volume is None or self.volume.nearest_index(name, float(text)) == self.volume.nearest_index(name, value):
                return text
        return repr(value)

    def _create_plot_loader(self, *args, operation_state, **kwargs):
        reuse = self.volume if (self._navigation_only or self._frozen or
                                self.volume is not None and self.volume.completed) else None
        worker = VolumeLoader(*args, volume=reuse, depth_value=self._depth_value,
                              depth_index=self._depth_index,
                              follow_latest=self.follow_latest.isChecked(), **kwargs)
        worker.operation_state = operation_state
        return worker

    def _navigate(self):
        if self._closed or not self._plot_setup_complete:
            return
        # Navigation replaces the active worker. If that worker is rebuilding
        # the index, keep its refresh as well as the new slice choice. Its
        # volume is either still None or a new, as yet unpublished index.
        controller = self._refresh_controller()
        worker = controller.worker
        refreshing = (controller.busy and worker is not None
                      and worker.volume is not self.volume and not worker.is_cancelled())
        self._navigation_only = not refreshing
        try:
            self._load_navigation()
        finally:
            self._navigation_only = False

    def _navigation_plane(self):
        # While changing axes, a coordinate typed under the previous depth
        # label must never be interpreted in the requested axis's units.
        plane = self._planes.accepted
        if plane is None or self._frozen or plane.depth_parameter.name != self._depth_name():
            return None
        return plane

    def _sync_depth_controls(self):
        plane = self._navigation_plane()
        enabled = plane is not None and bool(plane.volume.axes[plane.depth_parameter.name].size)
        for widget in (self.slice_slider, self.slice_index, self.depth_entry):
            widget.setEnabled(enabled)

    def select_slice(self, index):
        plane = self._navigation_plane()
        if plane is None:
            return
        values = plane.volume.axes[plane.depth_parameter.name]
        if not values.size:
            return
        index = min(max(0, int(index)), len(values) - 1)
        with QtCore.QSignalBlocker(self.follow_latest):
            self.follow_latest.setChecked(False)
        self._requested_depth = index, float(values[index])
        self._navigate()

    def step_slice(self, delta):
        self.select_slice(self._depth_index + delta)

    def _select_coordinate(self):
        plane = self._navigation_plane()
        if plane is None:
            return
        try:
            value = float(self.depth_entry.text())
            if not np.isfinite(value):
                raise ValueError()
        except ValueError:
            self.show_status("Enter a finite depth coordinate.", 5000)
            return
        self.select_slice(plane.volume.nearest_index(plane.depth_parameter.name, value))

    def _follow_latest_changed(self, enabled):
        if enabled:
            self._navigate()

    def eventFilter(self, source, event):
        if source is self.__dict__.get("slice_slider") and event.type() == QtCore.QEvent.Type.Wheel:
            delta = event.angleDelta().y()
            if delta:
                self.step_slice(1 if delta > 0 else -1)
            event.accept()
            return True
        return super().eventFilter(source, event)

    def change_axis(self, key):
        if not self._plot_setup_complete:
            return
        previous = self._axis_selection
        old_pair = (previous["x"], previous["y"])
        other = "y" if key == "x" else "x"
        if self.axis_dropdown[key].currentText() == self.axis_dropdown[other].currentText():
            with QtCore.QSignalBlocker(self.axis_dropdown[other]):
                self.axis_dropdown[other].setCurrentText(previous[key])
        current = self.axis_options
        pair = (current["x"], current["y"])
        if pair == old_pair:
            return
        if pair != old_pair[::-1] and self._axis_change_blocked_by_apply():
            with blocked_signals(self.axis_dropdown[key]):
                self.axis_dropdown[key].setCurrentText(previous[key])
            return
        self._change_slice_plane(old_pair, pair)

    def _change_slice_plane(self, old_pair, pair):
        # The operation editor follows the selectors immediately. The view and
        # marquee still belong to the displayed plane until a worker publishes.
        self._plane_operations[old_pair] = self.oper_widget.capture_state()
        state = self._plane_operations.pop(pair, None)
        if state is None:
            reverse = self._plane_operations.pop(pair[::-1], OperationsState((), 0))
            state = reverse.transposed("plot2d")
        if pair == old_pair[::-1]:
            self._refresh_controller().retain_apply(transpose_plane=True)
        self.oper_widget.restore_state(state)
        self._update_operation_labels()
        self._axis_selection = self.axis_options
        self._sync_depth_controls()
        depth = self._selected_coordinates.get(self._depth_name())
        if depth is None and self.volume is not None:
            depths = self.volume.axes[self._depth_name()]
            depth = float(depths[len(depths)//2]) if depths.size else None
        self._requested_depth = 0, depth
        self._invalidate_volume_range()
        self._navigate()

    def _default_heatmap_axis_names(self):
        # Appearance's Swap X/Y works within whichever plane is selected.
        names = [name for name in self.param.depends_on_ if name != self._depth_name()]
        return names[1], names[0]

    def set_plot_axes_swapped(self, swapped):
        if swapped != self.plot_axes_swapped():
            self.axis_dropdown["x"].setCurrentText(self.axis_options["y"])
        return True

    def _set_param_axis_labels(self) -> None:
        # The base loader installs its candidate fields before rendering. A
        # skipped refresh must keep the old axes on the still-visible plane.
        publication = self._refresh_publication
        if publication is None or publication.completing:
            super()._set_param_axis_labels()

    def _remember_plane_view(self, plane: DisplayedPlane) -> None:
        # Capture here, after any further navigation on the retained slice and
        # before the renderer can fit new geometry or snap the marquee to it.
        x, y = self._primary_heatmap_semantic_axes()
        rect = self.marquee
        names = plane.axes
        self._plane_views[plane.depth_parameter.name] = {
            names["x"]: _PlaneAxis(self._axis_range_state(x), (rect.x(), rect.width()) if rect else None),
            names["y"]: _PlaneAxis(self._axis_range_state(y), (rect.y(), rect.height()) if rect else None),
        }

    def _plane_view_updates(self, plane: DisplayedPlane, *, exchange: bool) -> Iterator[Callable[[], None]]:
        saved = self._plane_views.get(plane.depth_parameter.name, {})
        names = plane.axes
        # A direct exchange already moves the side settings, including pending
        # edits and links. On rollback or after a clear we need the saved view.
        if not exchange:
            for axis, role in zip(self._primary_heatmap_semantic_axes(), ("x", "y"), strict=True):
                prior = saved.get(names[role])
                bounds = prior.bounds if prior else RangeState()
                yield partial(self._restore_axis_range, axis, bounds)
        if saved:
            x = saved[names["x"]].selection
            y = saved[names["y"]].selection
            if x is not None and y is not None:
                rect = QtCore.QRectF(x[0], y[0], x[1], y[1])
                if self._marquee_intersects_heatmap(rect):
                    yield partial(self.set_marquee_rect, rect)
                    return
        yield self.clear_marquee

    def _prepare_plot_publication(self, worker, result):
        if result.slice_volume is not None:
            previous = self._planes.accepted
            if previous is not None:
                self._remember_plane_view(previous)
            old_unit = previous.result.display_param.unit if previous is not None else None
            changed_operations = previous is None or previous.operation_state.entries != worker.operation_state.entries
            changed_volume = previous is None or previous.volume is not result.slice_volume
            if changed_operations:
                self._shared_levels = None
            if changed_operations or changed_volume:
                self._range_key = None
                self._range_complete = False
            if self._color_mode == "locked" and old_unit is not None and old_unit != result.display_param.unit:
                # Keep controls and the previous range scan untouched until
                # the new units actually belong to the committed plane.
                self._color_mode = self._last_auto_mode = "volume"
            if self._color_mode != "locked":
                self.release_colour_limits()

    def _complete_plot_publication(self, worker):
        result = worker.result
        publication = self._refresh_publication_for(worker)
        if (publication is None or result.slice_volume is None or result.slice_frame is None
                or not self._can_process_refresh()):
            return
        depth = result.slice_volume.depth_name(result.axis_param["x"].name, result.axis_param["y"].name)
        plane = DisplayedPlane(
            publication.generation, result, self._heatmap_geometry(), tuple(worker.operations),
            worker.operation_state, worker.complex_mode, self.param_dict[depth], self._guid,
        )
        previous = self._planes.accepted
        self._planes.stage(publication, plane)
        # A failed renderer clears the accepted plane but leaves the view
        # history intact. Retry must also recover the destination's bounds.
        if self._plane_views and (previous is None or previous.axes != plane.axes):
            exchange = previous is not None and self._axes_exchanged(publication)
            for update in self._plane_view_updates(plane, exchange=exchange):
                if not self._publication_step(worker, update):
                    return
        # Finish the slice's dependent views while rollback state is retained.
        for update in (self._set_param_axis_labels, self._update_coordinate_context,
                       self._update_navigator, self._update_plot_annotation, self.apply_cursor_label_widths,
                       self._update_depth_readout, self._update_cursor_tooltip):
            if not self._publication_step(worker, update):
                return
        position = self.__dict__.get("_last_cursor_scene_pos")
        if position is not None:
            if not self._publication_step(worker, lambda: self.mouseMoved(position)):
                return
        if plane.frame.values.size and not np.any(numeric_isfinite(plane.frame.values)):
            if not self._publication_step(worker, lambda: self.show_plot_state(
                    "No finite data in this slice", self._slice_description(), kind="empty")):
                return

    def _commit_refresh_publication(self, worker, *, preview_ready=False, clear_display=None):
        publication = self._refresh_publication_for(worker)
        super()._commit_refresh_publication(worker, preview_ready=preview_ready, clear_display=clear_display)
        plane = self._planes.accepted
        if (publication is None or not self._committed_display(publication) or plane is None
                or plane.generation != self._qplot_publication_generation):
            return
        # Never launch work for a plane that a dependent view rejected. A
        # callback can synchronously start a newer refresh or close this plot.
        session = self._refresh_controller().session
        assert session is not None
        automatic = session.request.automatic
        self._requested_depth = None
        if not self._publication_step(worker, self._sync_depth_controls):
            return
        # The publication snapshot survives a cleared image and distinguishes
        # a new physical plane from a transpose or a depth change.
        previous = publication.plot.axis_param
        if isinstance(previous, dict) and any(p.name == plane.depth_parameter.name for p in previous.values()):
            if not self._publication_step(worker, self.plane_changed.emit):
                return
        self._selected_coordinates[plane.depth_parameter.name] = plane.frame.depth
        updates: tuple[Callable[[], None], ...] = (
            self._commit_colour_mode, self._start_volume_range, self._prefetch_neighbours,
            *(partial(cut.source_updated, automatic=automatic) for cut in self._cuts),
        )
        for update in updates:
            if not self._publication_step(worker, update):
                return

    def _commit_colour_mode(self) -> None:
        if self.color_mode.currentData() != self._color_mode:
            self._sync_colour_mode_selector()
            self._sync_color_mode_controls()

    def _restore_heatmap_controls(self) -> None:
        super()._restore_heatmap_controls()
        plane = self._planes.accepted
        if plane is not None:
            for update in self._plane_view_updates(plane, exchange=False):
                if self._planes.rendering is not plane:
                    return
                update()
            if self._planes.rendering is not plane:
                return
            with blocked_signals(self.depth_entry):
                self._update_navigator()
            self._update_depth_readout()
            self._update_plot_annotation()

    def _update_navigator(self):
        plane = self._planes.rendering
        assert plane is not None
        frame = plane.frame
        depth = plane.depth_parameter
        depths = plane.volume.axes[depth.name]
        for widget in (self.slice_slider, self.slice_index):
            with QtCore.QSignalBlocker(widget):
                widget.setRange(0, max(0, len(depths) - 1))
                widget.setValue(frame.index)
        index_range = f"Slice index: 0-{len(depths) - 1}" if depths.size else "No recorded slices"
        self.slice_slider.setToolTip(index_range)
        self.slice_index.setToolTip(index_range)
        self.depth_entry.setText(self._depth_text(frame.depth, depth.name))
        if self._planes.rendering is not plane:
            return
        self.depth_entry.setToolTip(
            f"Depth: {depth.label or depth.name}\n"
            f"Recorded coordinate: {frame.depth!r} {depth.unit}\n"
            "Enter a coordinate to select the nearest recorded plane.")
        for name in plane.axes.values():
            values = plane.volume.axes[name]
            if values.size:
                self._selected_coordinates.setdefault(name, float(values[len(values)//2]))
        filled = int(np.count_nonzero(frame.counts))
        missing = frame.counts.size - filled
        repeats = int(np.sum(np.maximum(frame.counts - 1, 0)))
        details = []
        if missing:
            details.append(f"{missing:,} {'cell' if missing == 1 else 'cells'} missing")
        if repeats:
            details.append(f"{repeats:,} repeats (finite mean)")
        if plane.volume.invalid_coordinates:
            details.append(f"{plane.volume.invalid_coordinates:,} samples lack finite coordinates")
        if plane.volume.planned_shape:
            planned = plane.volume.planned_shape[plane.volume.names.index(depth.name)]
            details.append(f"{planned} slices planned")
        self.slice_status.setText(" · ".join(details))
        self.slice_status.setToolTip(f"{filled:,} of {frame.counts.size:,} cells contain finite measured data.")
        self._sync_volume_status()
        self._update_depth_label()

    def _sync_volume_status(self):
        range_text = self.range_status.text().lstrip(" ·")
        self.range_status.setText((" · " if self.slice_status.text() and range_text else "") + range_text)
        self.volume_status.setVisible(bool(self.slice_status.text() or self.range_status.text()))

    def _set_range_status(self, text):
        self.range_status.setText(text)
        self._sync_volume_status()

    def _invalidate_heatmap_geometry(self):
        rect = self.__dict__.get("marquee")
        failed = self._refresh_publication is None
        if failed:
            # The renderer clears a failed publication after rolling back
            # its data fields. No old image remains to export or freeze.
            self._planes.clear()
        super()._invalidate_heatmap_geometry()
        if failed:
            self._sync_depth_controls()
            self._update_depth_readout()
            self._update_cursor_tooltip()
            for cut in tuple(self._cuts):
                cut.source_cleared()
        if rect is not None and self.slice_frame is not None:
            self.set_marquee_rect(rect)

    def _invalidate_volume_range(self):
        if self._range_task is not None:
            self._range_task.cancel()
        self._range_key = None
        self._range_complete = False
        self._shared_levels = None

    def _submit_volume_task(self, task, *, done=None, failed=None) -> bool:
        """Optional work must never block publication to linked cuts."""
        registry = getattr(self.threadPool, "plot_workers", None)
        try:
            if registry is not None:
                registry.retain(task)
            if done is not None:
                task.emitter.finished.connect(done)
            if failed is not None:
                task.emitter.error.connect(failed)
            task.check()
            self.threadPool.start(task, -1)
            return True
        except Exception as error:
            if registry is not None:
                registry.release(task)
            task.abandon_submission()
            log_exception("Optional volume processing could not start", error, __name__)
            return False

    def _prefetch_neighbours(self):
        if self._prefetch_task is not None:
            self._prefetch_task.cancel()
        plane = self._planes.accepted
        if plane is None or self._closed:
            return
        volume = plane.volume
        x, y = plane.axes["x"], plane.axes["y"]
        indices = (plane.frame.index - 1, plane.frame.index + 1)
        def prefetch(task):
            for index in indices:
                if 0 <= index < len(volume.depths(x, y)):
                    task.check()
                    volume.plane(x, y, index, check=task.check)
        task = VolumeTask(prefetch)
        self._prefetch_task = task
        if not self._submit_volume_task(task) and self._prefetch_task is task:
            self._prefetch_task = None

    def _stop_color_scan(self):
        if self._range_task is not None:
            self._range_task.cancel()
        self._range_timer.stop()
        self.stop_range.setVisible(False)
        self._set_range_status("Provisional range (scan stopped)")

    def _range_progress(self):
        task = self._range_task
        if task is None or not task.running:
            self._range_timer.stop()
            self.stop_range.setVisible(False)
        elif self._effective_colour_scope() == "volume":
            progress = task.progress
            self._set_range_status(f"Provisional range · {progress.completed}/{progress.total or '?'} slices")

    def _create_colour_source_controls(self) -> qtw.QWidget:
        row = qtw.QWidget()
        layout = qtw.QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        self.colour_source_buttons = {}
        for scope in ("slice", "volume"):
            button = qtw.QRadioButton(self.color_mode.itemText(self.color_mode.findData(scope)), row)
            button.setChecked(scope == self._effective_colour_scope())
            button.clicked.connect(partial(self._colour_scope_changed, scope))
            layout.addWidget(button)
            self.colour_source_buttons[scope] = button
        layout.addStretch()
        row.setFocusProxy(self.colour_source_buttons[self._effective_colour_scope()])
        return row

    def _colour_scope_changed(self, scope):
        if scope == self._effective_colour_scope():
            return
        if self._color_mode == "locked":
            self._last_auto_mode = scope
            self._color_mode_changed()
        else:
            self.color_mode.setCurrentIndex(self.color_mode.findData(scope))

    def _sync_colour_mode_selector(self) -> None:
        """Reflect a selected mode without starting another scan or fit."""
        with blocked_signals(self.color_mode):
            self.color_mode.setCurrentIndex(self.color_mode.findData(self._color_mode))

    def _resume_automatic_colour_scope(self) -> None:
        self._color_mode = self._last_auto_mode
        self._sync_colour_mode_selector()

    def _sync_color_mode_controls(self):
        entry = self.__dict__.get("colorbar_range_entry")
        if entry is not None:
            button = self.colour_source_buttons[self._effective_colour_scope()]
            button.setChecked(True)
            self._sync_colour_filter_controls()
            self._sync_colorbar_scale_mode()

    def _colour_filters_enabled(self) -> bool:
        return self._effective_colour_scope() == "slice"

    def _effective_colour_scope(self):
        return self._last_auto_mode if self._color_mode == "locked" else self._color_mode

    def _colour_fit_options(self):
        if self._effective_colour_scope() == "volume":
            return False, 100
        return super()._colour_fit_options()

    def _capture_colour_range_settings(self):
        return super()._capture_colour_range_settings(), self._color_mode, self._last_auto_mode

    def _restore_colour_range_settings(self, saved):
        settings, self._color_mode, self._last_auto_mode = saved
        self._sync_colour_mode_selector()
        self._sync_color_mode_controls()
        super()._restore_colour_range_settings(settings)
        self._start_volume_range()

    def _apply_colour_range_state(self, state):
        if state.automatic and self._color_mode == "locked":
            self._resume_automatic_colour_scope()
        super()._apply_colour_range_state(state)
        self._sync_color_mode_controls()
        self._start_volume_range()

    def _color_mode_changed(self):
        mode = self.color_mode.currentData()
        self._color_mode = mode
        if self._range_complete:
            self._set_range_status("")
        if mode == "locked":
            if "bar" in self.__dict__:
                self.retain_colour_limits(tuple(self.bar.levels()))
        else:
            self._last_auto_mode = mode
            self.release_colour_limits()
            self._sync_color_mode_controls()
            self.scaleColorbar()
        self._start_volume_range()
        self._sync_color_mode_controls()

    def _sync_heatmap_colorbar_items(self, *, rescale=False):
        super()._sync_heatmap_colorbar_items(rescale=rescale or self._color_mode != "locked")

    def _finite_data_colorbar_range(self):
        levels = super()._finite_data_colorbar_range()
        if self._effective_colour_scope() != "volume" or not self._heatmap_is_visible(self):
            return levels
        if self._shared_levels is None:
            # Keep the provisional volume range independent of overlays so
            # removing an overlay can shrink the shared colour scale again.
            data = self.__dict__.get("dataGrid")
            if data is not None:
                values = np.asarray(data, dtype=float)
                finite = values[np.isfinite(values)]
                if finite.size:
                    self._shared_levels = float(finite.min()), float(finite.max())
        if self._shared_levels is None:
            return levels
        if levels is None:
            return self._shared_levels
        return min(levels[0], self._shared_levels[0]), max(levels[1], self._shared_levels[1])

    def scaleColorbar(self, event=None):
        if self._color_mode == "locked":
            self._resume_automatic_colour_scope()
        super().scaleColorbar(event)
        self._sync_color_mode_controls()

    def autoscale_color(self, event=None):
        """An explicit autoscale may tighten live limits or retry a stopped scan."""
        if self._effective_colour_scope() == "volume":
            self._invalidate_volume_range()
        self.scaleColorbar(event)
        self._start_volume_range()

    def setColorbarAuto(self):
        self.release_colour_limits()
        self._resume_automatic_colour_scope()
        self.autoscale_color()

    def setColorbarManualRange(self, vmin, vmax):
        success = super().setColorbarManualRange(vmin, vmax)
        if success:
            self.lock_displayed_colour_limits()
        return success

    def _colorbar_interactive_levels_finished(self, bar):
        super()._colorbar_interactive_levels_finished(bar)
        self.lock_displayed_colour_limits()

    def lock_displayed_colour_limits(self) -> None:
        """Keep the current bar limits across slice changes."""
        self._color_mode = "locked"
        self._sync_colour_mode_selector()
        self._color_mode_changed()

    def _start_volume_range(self):
        plane = self._planes.accepted
        if plane is None or self._closed:
            return
        if self._effective_colour_scope() != "volume":
            # Only a completed scan can be reused after leaving this scope.
            # A stopped worker may already have exited before the switch.
            if not self._range_complete:
                if self._range_task is not None:
                    self._range_task.cancel()
                self._range_key = None
            self._range_timer.stop()
            self.stop_range.setVisible(False)
            self._set_range_status("")
            return
        axes = plane.axes
        complex_mode = plane.complex_mode
        key = (plane.volume, tuple(axes.items()), plane.operation_state.entries, complex_mode)
        if self._range_key == key:
            return
        if self._range_task is not None:
            self._range_task.cancel()
        self._range_key = key
        self._range_complete = False
        self._set_range_status("Provisional colour range; scanning volume…")
        volume, operations = plane.volume, plane.operations
        param = self.param
        params = {role: self.param_dict[name] for role, name in axes.items()}
        def scan(task):
            lower = upper = None
            depths = volume.depths(axes["x"], axes["y"])
            for index in range(len(depths)):
                task.check()
                task.progress = PlotProgress("Calculating whole-volume colour range", index, len(depths), stage=2)
                frame = volume.plane(axes["x"], axes["y"], index, check=task.check)
                frame, _ = processed_plane(frame, operations, param, params, check=task.check,
                                          cancelled=task.is_cancelled, complex_mode=complex_mode)
                values = frame.values[numeric_isfinite(frame.values)]
                if values.size:
                    lo, hi = float(np.min(values)), float(np.max(values))
                    if not np.isfinite(lo) or not np.isfinite(hi):
                        raise ValueError("Processed volume values exceed the colour display range.")
                    lower = lo if lower is None else min(lo, lower)
                    upper = hi if upper is None else max(hi, upper)
            return (lower, upper)
        task = VolumeTask(scan)
        self._range_task = task
        self._range_timer.start()
        self.stop_range.setVisible(True)
        def done(levels):
            if task is not self._range_task or task.is_cancelled() or self._closed:
                return
            self._range_timer.stop()
            self.stop_range.setVisible(False)
            if not self._source_database_is_current() or self._range_key != key:
                return
            if levels is not None and levels[0] is not None:
                if not volume.completed and self._shared_levels is not None:
                    levels = (min(levels[0], self._shared_levels[0]), max(levels[1], self._shared_levels[1]))
                self._shared_levels = levels
                self._range_complete = True
                if self._color_mode == "volume":
                    self.scaleColorbar()
                self._set_range_status("")
            elif levels is not None:
                self._set_range_status("No finite volume values")
        def failed(error):
            if task is self._range_task and not self._closed:
                self._set_range_status("Provisional range (scan failed)")
                self.range_status.setToolTip(str(error))
        if not self._submit_volume_task(task, done=done, failed=failed) and self._range_task is task:
            self._range_task = self._range_key = None
            self._range_timer.stop()
            self.stop_range.setVisible(False)
            if not self._closed and self._range_task is None:
                self._set_range_status("Provisional range (scan failed to start)")

    def _slice_description(self):
        plane = self._planes.rendering
        if plane is None:
            return "3D slice"
        depth = plane.depth_parameter
        value = self._depth_text(plane.frame.depth, depth.name)
        return f"{depth.name} = {value} {depth.unit} · slice index {plane.frame.index}"

    def _displayed_axes(self):
        """Controls and the newest worker can already target an unpublished plane."""
        plane = self._planes.rendering
        return plane.axes if plane is not None else self.axis_options

    def _displayed_depth_name(self):
        plane = self._planes.rendering
        return plane.depth_parameter.name if plane is not None else self._depth_name()

    def heatmap_sample_at(self, x_value, y_value):
        plane = self._planes.rendering
        if plane is None:
            return None
        return self._sample_heatmap(
            plane.geometry, plane.result.complex_samples, plane.frame.values, x_value, y_value,
        )

    def show_hover_pixel_outline(self, i, j):
        super().show_hover_pixel_outline(i, j)
        if self.slice_frame is not None:
            axes = self._displayed_axes()
            self._selected_coordinates[axes["x"]] = float(self.slice_frame.x[i])
            self._selected_coordinates[axes["y"]] = float(self.slice_frame.y[j])

    def _set_cursor_index_label(self, text):
        if text and self.slice_frame is not None:
            text = f"{text[:-1]},{self.slice_frame.index}]"
        super()._set_cursor_index_label(text)

    def _marquee_stats_text(self):
        text = super()._marquee_stats_text()
        return f"Slice: {statistics_row(self._slice_description())}\n{text}" if text else text

    def _add_marquee_color_context_action(self, menu):
        action = super()._add_marquee_color_context_action(menu)
        self._add_marquee_context_action(menu, "Mean within selection versus depth", lambda: self.openSweep("mean"))
        return action

    def _primary_heatmap_axis_items(self) -> list[Any]:
        """Move live probes with the slice, including hidden pinned cuts."""
        items = super()._primary_heatmap_axis_items()
        items.extend(cut.marker for cut in self._cuts if cut.marker is not None)
        return items

    def attach_volume_cut(self, cut: "VolumeCut") -> None:
        """Retain the source once for each profile, including markerless means."""
        if cut in self._cuts:
            return
        registration = SourceConsumerRegistration(self)
        self._cuts[cut] = registration
        try:
            registration.register(cut)
            if self._cuts.get(cut) is not registration or cut.marker is None:
                return
            marker = cut.marker
            self._add_plot_overlay(marker)
            if self._cuts.get(cut) is registration:
                self.activate_volume_cut(cut)
            else:
                # A scene callback closed the cut while the item was being added.
                self._remove_plot_overlay(marker)
        except Exception:
            if self._cuts.get(cut) is registration:
                self.detach_volume_cut(cut)
            raise

    def detach_volume_cut(self, cut: "VolumeCut") -> None:
        """Retire selection before scene callbacks and release the source even on failure."""
        registration = self._cuts.pop(cut, None)
        if registration is None:
            return
        if self._active_volume_cut is cut:
            self._active_volume_cut = None
        marker = cut.marker
        if marker is not None:
            quietly(lambda: self._remove_plot_overlay(marker), "Volume marker removal failed", __name__)
        registration.release()
        if self._closed and not self._merged_trace_users:
            self.cancel_plot_refresh()
            self._release_volume()

    def displays_cut_plane(self, selection: CutSelection) -> bool:
        """A depth probe crosses every depth of this pair of axes."""
        plane = self._planes.accepted
        return (plane is not None and plane.axes == {"x": selection.x, "y": selection.y}
                and (selection.kind == "d" or plane.frame.depth == selection.depth_value))

    def openSweep(self, side):
        plane = self._planes.accepted
        if plane is None or self._refresh_controller().busy:
            return
        from ._volume_cut import VolumeCut
        axes = plane.axes
        x, y = axes["x"], axes["y"]
        if not plane.volume.axes[x].size or not plane.volume.axes[y].size:
            return
        x_value = self._selected_coordinates.get(x, float(plane.volume.axes[x][0]))
        y_value = self._selected_coordinates.get(y, float(plane.volume.axes[y][0]))
        rect = self.marquee.normalized() if side == "mean" and self.marquee is not None else None
        if side == "mean" and rect is None:
            return
        selection = CutSelection(side, x, y, plane.depth_parameter.name, x_value, y_value,
                                 plane.frame.depth,
                                 None if rect is None else (rect.left(), rect.right(), rect.top(), rect.bottom()))
        self.open_subplot.emit(VolumeCut, self._dataset_key, (self.param, self, selection))

    def move_sweep_with_arrow_key(self, key):
        cut = self._active_volume_cut
        if cut is not None:
            cut.move_marker(key)

    def _move_keyboard_selected_cut(self, key):
        self.move_sweep_with_arrow_key(key)

    def activate_volume_cut(self, cut: "VolumeCut") -> None:
        if cut not in self._cuts or cut.marker is None:
            return
        self._active_volume_cut = cut
        for candidate in tuple(self._cuts):
            if self._active_volume_cut is not cut:
                return
            if candidate.marker is not None:
                width = 3 if candidate is cut else (1 if candidate.selection.kind == "d" else 2)
                candidate.marker.setPen(pg.mkPen(candidate.cut_color, width=width))
        self.widget.setFocus()

    def cycle_selected_cut(self, backwards=False):
        cuts = sorted(
            (cut for cut in self._cuts if cut.marker is not None and cut.marker.isVisible()),
            key=lambda cut: cut.cut_id,
        )
        if not cuts:
            return
        selected = self._active_volume_cut
        if selected in cuts:
            index = (cuts.index(selected) + (-1 if backwards else 1)) % len(cuts)
        else:
            index = -1 if backwards else 0
        self.activate_volume_cut(cuts[index])

    def handle_sweep_line_double_click(self, event):
        cuts = [cut for cut in self._cuts if cut.marker is not None]
        marker = self._probe_at_scene_position([cut.marker for cut in cuts], event.scenePos())
        if marker is None:
            return False
        event.accept()
        selected = next(cut for cut in cuts if cut.marker is marker)
        closing = tuple(self._cuts) if self.sweep_line_remove_all_requested(event) else (selected,)
        for cut in closing:
            cut.close()
        return True

    def _capture_heatmap_csv(self, layer: Any = None, *, descriptive: bool = False) -> HeatmapCsv:
        if layer is not None and layer is not self:
            return super()._capture_heatmap_csv(layer, descriptive=descriptive)
        plane = self._planes.accepted
        if plane is None:
            raise ValueError("No slice is ready to export.")
        return plane.csv()

    def _can_freeze_slice(self):
        plane = self._planes.accepted
        return (not self._closed and plane is not None and plane.frame.values.size > 0
                and not self._refresh_controller().busy)

    def refresh_worker_will_start(self, worker):
        action = self.__dict__.get("freeze_slice_action")
        if action is not None:
            action.setEnabled(False)

    def _sync_freeze_slice_action(self):
        self.freeze_slice_action.setEnabled(self._can_freeze_slice())

    def freeze_slice(self):
        if not self._can_freeze_slice():
            return
        from ._volume_cut import FrozenSlice
        self.open_subplot.emit(FrozenSlice, self._dataset_key, FrozenSlice.capture_snapshot(self.param, self))

    def closeEvent(self, event):
        if self._range_task is not None:
            self._range_task.cancel()
        if self._prefetch_task is not None:
            self._prefetch_task.cancel()
        if self.__dict__.get("_range_timer") is not None:
            self._range_timer.stop()
        super().closeEvent(event)
        self._release_volume()

    def _release_volume(self):
        # Cancellation can transfer ownership to a new consumer.
        if self._merged_trace_users:
            return
        self._planes.clear()
        self._refresh_controller().forget_worker()
        for name in ("_range_task", "_range_key", "_prefetch_task"):
            self.__dict__[name] = None
