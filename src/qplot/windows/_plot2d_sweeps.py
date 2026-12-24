from dataclasses import dataclass
from itertools import count
from typing import TYPE_CHECKING, Any, Literal

import numpy.typing as npt
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from ._commands import CUT_MOVEMENTS, create_action
from ._plot_host import PlotHost
from ._subplots.subplot2d import sweeper

_SweepAxis = Literal["x", "y"]


@dataclass(frozen=True)
class _CutPoint:
    """The displayed setpoint names and physical centres under the pointer."""

    x: tuple[str, float]
    y: tuple[str, float]


@dataclass(frozen=True)
class _CutMenu:
    """An open menu without a target must never fall back to a later hover."""

    point: _CutPoint | None


if TYPE_CHECKING:
    from qplot.tools.heatmap_geometry import HeatmapGeometry

    class _Plot2DSweepBase(PlotHost, qtw.QMainWindow):
        _dataset_key: Any
        active_sweep_line_id: int | None
        axis_param: dict[str, Any]
        axis_options: dict[str, str]
        close_sweeps_requested: Any
        dataGrid: npt.NDArray[Any]
        open_subplot: Any
        param: Any
        plot: Any
        rotate: bool | None
        sweep_lines: dict[int, Any]
        sweep_moved: Any
        widget: Any

        def change_axis(self, key: str) -> None: ...


        def hide_hover_pixel_outline(self) -> None: ...

        def _heatmap_geometry(self) -> HeatmapGeometry | None: ...

        def _required_heatmap_geometry(self) -> HeatmapGeometry: ...

        def _reset_heatmap_hover(self) -> None: ...

        @property
        def overlay_source_ready(self) -> bool: ...
else:
    class _Plot2DSweepBase(PlotHost):
        pass


_SWEEP_ID_COUNTER = count()


class Plot2DSweepMixin(_Plot2DSweepBase):
    """Sweep and cut interactions for 2D heatmap plot windows."""

    z_index: list[int] | None = None
    _cut_menu: _CutMenu | None = None

    def _bind_cut_menu(self, menu: qtw.QMenu) -> None:
        # Qt hides the popup before triggering the selected action.
        clear = QtCore.QTimer(self)
        clear.setSingleShot(True)
        clear.setInterval(0)

        def capture() -> None:
            clear.stop()
            self._cut_menu = _CutMenu(self._cut_point())

        def release() -> None:
            self._cut_menu = None

        clear.timeout.connect(release)
        menu.aboutToShow.connect(capture)
        menu.aboutToHide.connect(clear.start)

    def _cut_point(self, *, default_centre: bool = False) -> _CutPoint | None:
        geometry = self._heatmap_geometry()
        if geometry is None or not self.overlay_source_ready:
            return None
        if self.z_index is not None:
            i, j = self.z_index
        elif default_centre:
            i, j = geometry.x.count // 2, geometry.y.count // 2
        else:
            return None
        if not (0 <= i < geometry.x.count and 0 <= j < geometry.y.count):
            return None
        return _CutPoint(
            (self.axis_param["x"].name, geometry.x.centre(i)),
            (self.axis_param["y"].name, geometry.y.centre(j)),
        )

    def _resolve_cut(self, side: str, *, default_centre: bool = False) -> tuple[_SweepAxis, int] | None:
        """Resolve the fixed coordinate on the current grid, even after an axis swap."""
        point = self._cut_menu.point if self._cut_menu else self._cut_point(default_centre=default_centre)
        if point is None:
            return None
        if side not in ("h", "v"):
            raise KeyError(f"Invalid sweep side, {side=}, must be 'v' or 'h'.")
        fixed, sweep = (point.y, point.x) if side == "h" else (point.x, point.y)
        geometry = self._heatmap_geometry()
        if geometry is not None and self.overlay_source_ready:
            for role, other, axis in (("x", "y", geometry.x), ("y", "x", geometry.y)):
                if self.axis_param[role].name == fixed[0] and self.axis_param[other].name == sweep[0]:
                    index = axis.index_at(fixed[1])
                    if index is not None and axis.centre(index) == fixed[1]:
                        return ("x" if role == "x" else "y"), index
        self.show_status("The selected cut coordinate is no longer displayed. Select a new point.")
        return None

    def _init_cut_keyboard_shortcuts(self) -> None:
        for command, backwards in (
            ("heatmap.next_cut", False), ("heatmap.previous_cut", True),
        ):
            action = create_action(command, self.widget)
            action.triggered.connect(
                lambda _, backwards=backwards: self.cycle_selected_cut(backwards)
            )
            self.widget.addAction(action)
        for key, movement in CUT_MOVEMENTS.items():
            action = create_action(movement.command_id, self.widget)
            action.triggered.connect(
                lambda _, key=key: self._move_keyboard_selected_cut(key)
            )
            self.widget.addAction(action)

    def cycle_selected_cut(self, backwards: bool = False) -> None:
        """Select visible cursors in creation order, wrapping at either end."""
        ids = sorted(
            sweep_id for sweep_id, line in self.sweep_lines.items()
            if line.isVisible() and getattr(line, "sweep_index", None) is not None
        )
        if not ids:
            return
        selected = getattr(self, "_keyboard_selected_sweep_id", None)
        if selected in ids:
            index = (ids.index(selected) + (-1 if backwards else 1)) % len(ids)
        else:
            index = -1 if backwards else 0
        self.activate_sweep_line(self.sweep_lines[ids[index]])

    def _move_keyboard_selected_cut(self, key: QtCore.Qt.Key) -> None:
        if (getattr(self, "_keyboard_selected_sweep_id", None)
                == self.active_sweep_line_id and self.active_sweep_line_id is not None):
            self.move_sweep_with_arrow_key(key)

    @staticmethod
    def _reserve_sweep_id() -> int:
        """Return an application-session-unique identity for a heatmap cut."""

        return next(_SWEEP_ID_COUNTER)

    def openSweep(self, side: str) -> None:
        """
        Emits a signal to the Main window to open the sweep via 
        MainWindow.openWin()

        Parameters
        ----------
        side : str
            "h": horizontal, or "v": vertical. Along which axes the sweep will
            be performed.

        Raises
        ------
        KeyError
            Invalid side parameter.

        """
        selected = self._resolve_cut(side)
        if selected is None:
            return
        fixed_axis, fixed_index = selected
        fixed_var = self.axis_param[fixed_axis].name
        sweep_var = self.axis_param["y" if fixed_axis == "x" else "x"].name
        fixed_value = self.sweep_pixel_centre(fixed_axis, fixed_index)
        sweep_id = self._reserve_sweep_id()

        # Emit to Main window to open new window
        self.open_subplot.emit(
                sweeper,
                self._dataset_key,
                (
                sweep_id,
                sweep_var,
                fixed_var,
                fixed_value,
                self.param
                )
            )
        

    @QtCore.pyqtSlot(int, str, str, float, object)
    def update_sweep_line(
            self,
            sweep_id: int,
            sweep_param: str,
            fixed_param: str,
            fixed_value: float,
            line_col: Any,
            ) -> None:
        """
        Event handler for update to suplot sweep
        Updates the sweep cursor on the main plot in response to changes in the
        subplot

        Parameters
        ----------
        sweep_id : int
            The track of subplots to know which subplot cursor to edit.
        sweep_param : str
            The parameter over which the sweep subplot looks. Used to confirm
            that a cursor can be plotted
        fixed_param : str
            The static parameter and the parameter to place the line on.
        fixed_value : float
            Physical fixed-axis coordinate at which to place the line.
        line_col : QPen
            The plen color of the line.


        """
        # Check if display is possible on current axes
        if sweep_param not in self.axis_options.values() or fixed_param not in self.axis_options.values():
            return
        
        # get axis of fixed_param
        index = list(self.axis_options.values()).index(fixed_param)
        axis_name = list(self.axis_options.keys())[index]
        if axis_name not in ("x", "y"):
            return
        axis: _SweepAxis = "x" if axis_name == "x" else "y"

        is_new = sweep_id not in self.sweep_lines
    
        if not is_new:
            line = self.sweep_lines[sweep_id]
            
            # Update line data
            line.angle = (90 if axis == "x" else 0)
            line.pen = line_col
            line.hoverPen = line_col
            line.currentPen = line_col
            
            # refresh
            line.resetTransform()
            line.setRotation(line.angle)
            
    
        # Set up new line
        else:
            # Produce line
            if axis == "x":
                line = self.plot.addLine(
                    x=fixed_value,
                    pen=line_col, 
                    movable=True
                    )
            else:
                line = self.plot.addLine(
                    y=fixed_value,
                    pen=line_col, 
                    movable=True
                    )
                
                
            line.setZValue(1) # Move to top
            line.sigDragged.connect(self.moving_sweep)
            line.sigClicked.connect(self.activate_sweep_line)
            self.sweep_lines[sweep_id] = line # Track for update/delete
            line.sweep_id = sweep_id # give copy of id if needed
            primary_viewbox = getattr(self, "_primary_heatmap_viewbox", None)
            move_item = getattr(self, "_move_heatmap_item_to_viewbox", None)
            if callable(primary_viewbox) and callable(move_item):
                move_item(line, primary_viewbox())
        
        line.sweep_fixed_param = fixed_param
        self._place_cut_marker(line, fixed_value)
        self.set_sweep_line_cursor(line)
        if is_new and line.sweep_index is not None:
            self.activate_sweep_line(line)
    
    
    @QtCore.pyqtSlot(int)
    def remove_sweep(self, sweep_id: int) -> None:
        """
        Event handler for subplot closing.
        Removes line sweep display from plot

        Parameters
        ----------
        sweep_id : int
            Number Id of Sweep.

        """
        #check exists, then remove
        if self.sweep_lines.get(sweep_id, None) is None:
            return
        self.restore_sweep_line_hover_cursor(self.sweep_lines[sweep_id])
        self.restore_sweep_line_drag_cursor(self.sweep_lines[sweep_id])
        remove_item = getattr(self, "_remove_heatmap_render_item", None)
        if callable(remove_item):
            remove_item(self.sweep_lines[sweep_id])
        else:
            self.plot.removeItem(self.sweep_lines[sweep_id])
        self.sweep_lines.pop(sweep_id)
        
        
    @QtCore.pyqtSlot()
    def change_axis(self, key: str) -> None:
        self._reset_heatmap_hover()
        if self.__dict__.get("marquee") is not None:
            self.clear_marquee()
        
        # Rotate lines in case of duplciates
        options = self.axis_options
        if options["x"] == options["y"]:
            self.rotate = True
        else: # Otherwise delete them
            self.rotate = False
            
        super().change_axis(key)

    
    @QtCore.pyqtSlot()  
    def rotate_sweeps(self) -> None:
        """Align markers with published axes before restoring heatmap geometry."""
        if self.__dict__.get("rotate") is None:  # No pending axis change.
            return
        
        # remote lines as parameters have changed
        if not self.rotate:
            for key in list(self.sweep_lines.keys()):
                self.remove_sweep(key)
            self.__dict__["rotate"] = None
            return
            
        # A queued refresh may publish axes that a later UI request superseded.
        # Align markers with that publication, and keep the final rotation pending.
        selected_axes = self.axis_options
        axis_param = self.__dict__.get("axis_param", {})
        published_axes = {
            axis: getattr(axis_param.get(axis), "name", None)
            for axis in ("x", "y")
        }
        axes = published_axes if all(published_axes.values()) else selected_axes

        # Rotate lines as parameters switched
        for key, line in self.sweep_lines.items():
            line = self.sweep_lines[key]
            # Rotate
            pos = line.value()
            # Several swaps can share one refresh. Resolve the cut's fixed
            # parameter on the final axes rather than counting rotations.
            fixed_param = getattr(line, "sweep_fixed_param", None)
            if fixed_param in axes.values():
                line.angle = 90 if fixed_param == axes["x"] else 0
            else:
                line.angle = 90 if line.angle == 0 else 0
            
            line.resetTransform()
            line.setRotation(line.angle)
            line.setPos(pos) # force line placement into correct spot
            self.set_sweep_line_cursor(line)
            
        self.__dict__["rotate"] = None if axes == selected_axes else True
    
    
    def sweep_axis_count(self, axis: _SweepAxis) -> int:
        geometry = self._heatmap_geometry()
        if geometry is None:
            return 0
        return geometry.x.count if axis == "x" else geometry.y.count


    def sweep_pixel_centre(self, axis: _SweepAxis, index: int) -> float:
        """
        Return the plot coordinate at the centre of a heatmap pixel.

        """
        geometry = self._required_heatmap_geometry()
        axis_geometry = geometry.x if axis == "x" else geometry.y
        index = min(max(int(index), 0), axis_geometry.count - 1)
        return axis_geometry.centre(index)


    def sweep_index_at_value(
            self,
            axis: _SweepAxis,
            value: float,
            *,
            clamp: bool = True,
            ) -> int | None:
        """
        Return the heatmap pixel index containing a plot coordinate.

        """
        geometry = self._heatmap_geometry()
        if geometry is None:
            return None
        axis_geometry = geometry.x if axis == "x" else geometry.y
        return axis_geometry.index_at(value, clamp=clamp)


    def line_sweep_axis(self, line: Any) -> _SweepAxis:
        return "x" if line.angle == 90 else "y"


    def sweep_line_cursor_shape(self, line: Any) -> QtCore.Qt.CursorShape:
        if self.line_sweep_axis(line) == "x":
            return QtCore.Qt.CursorShape.SizeHorCursor
        return QtCore.Qt.CursorShape.SizeVerCursor


    def set_sweep_line_cursor(self, line: Any) -> None:
        if not getattr(line, "movable", False):
            self.restore_sweep_line_hover_cursor(line)
            self.restore_sweep_line_drag_cursor(line)
            line.unsetCursor()
            return

        line.setCursor(self.sweep_line_cursor_shape(line))
        self.install_sweep_line_hover_cursor(line)
        self.install_sweep_line_drag_cursor(line)
        self.update_sweep_line_hover_cursor(line)


    def install_sweep_line_drag_cursor(self, line: Any) -> None:
        if getattr(line, "_qplot_sweep_drag_cursor_installed", False):
            return

        previous_mouse_drag_event = getattr(line, "mouseDragEvent", None)
        if previous_mouse_drag_event is None:
            return

        def mouse_drag_event(event: Any) -> Any:
            if event.isStart() and event.button() == QtCore.Qt.MouseButton.LeftButton:
                self.activate_sweep_line(line)
            if self._sweep_line_drag_cursor_event_applies(line, event):
                self.set_sweep_line_drag_cursor(line)

            try:
                return previous_mouse_drag_event(event)
            finally:
                if event.isFinish():
                    self.restore_sweep_line_drag_cursor(line)

        line.mouseDragEvent = mouse_drag_event
        line._qplot_sweep_drag_cursor_installed = True


    def install_sweep_line_hover_cursor(self, line: Any) -> None:
        if getattr(line, "_qplot_sweep_hover_cursor_installed", False):
            return

        previous_hover_event = getattr(line, "hoverEvent", None)
        if previous_hover_event is None:
            return

        def hover_event(event: Any) -> None:
            previous_hover_event(event)
            if getattr(line, "mouseHovering", False):
                self.set_sweep_line_hover_cursor(line)
            else:
                self.restore_sweep_line_hover_cursor(line)

        line.hoverEvent = hover_event
        line._qplot_sweep_hover_cursor_installed = True


    def _sweep_line_drag_cursor_event_applies(self, line: Any, event: Any) -> bool:
        if not getattr(line, "movable", False):
            return False

        button = getattr(event, "button", lambda: None)()
        return button == QtCore.Qt.MouseButton.LeftButton


    def set_sweep_line_drag_cursor(self, line: Any) -> None:
        self.set_sweep_line_override_cursor(line, "drag")


    def restore_sweep_line_drag_cursor(self, line: Any) -> None:
        self.restore_sweep_line_override_cursor(line, "drag")


    def set_sweep_line_hover_cursor(self, line: Any) -> None:
        self.set_sweep_line_override_cursor(line, "hover")


    def restore_sweep_line_hover_cursor(self, line: Any) -> None:
        self.restore_sweep_line_override_cursor(line, "hover")


    def set_sweep_line_override_cursor(self, line: Any, reason: str) -> None:
        if qtw.QApplication.instance() is None:
            return

        active_attribute = f"_qplot_sweep_{reason}_cursor_override_active"
        shape_attribute = f"_qplot_sweep_{reason}_cursor_shape"
        cursor_shape = self.sweep_line_cursor_shape(line)
        cursor = QtGui.QCursor(cursor_shape)
        if getattr(line, active_attribute, False):
            if getattr(line, shape_attribute, None) != cursor_shape:
                qtw.QApplication.changeOverrideCursor(cursor)
                setattr(line, shape_attribute, cursor_shape)
            return

        qtw.QApplication.setOverrideCursor(cursor)
        setattr(line, active_attribute, True)
        setattr(line, shape_attribute, cursor_shape)


    def restore_sweep_line_override_cursor(self, line: Any, reason: str) -> None:
        active_attribute = f"_qplot_sweep_{reason}_cursor_override_active"
        if not getattr(line, active_attribute, False):
            return

        if qtw.QApplication.instance() is not None:
            qtw.QApplication.restoreOverrideCursor()
        setattr(line, active_attribute, False)
        setattr(line, f"_qplot_sweep_{reason}_cursor_shape", None)


    def update_sweep_line_hover_cursor(self, line: Any) -> None:
        if self.sweep_line_contains_global_cursor(line):
            self.set_sweep_line_hover_cursor(line)
        else:
            self.restore_sweep_line_hover_cursor(line)


    def sweep_line_contains_global_cursor(self, line: Any) -> bool:
        widget = self.__dict__.get("widget")
        if widget is None:
            return False

        try:
            cursor_pos = QtGui.QCursor.pos()
            view_pos = widget.mapFromGlobal(cursor_pos)
            scene_pos = widget.mapToScene(view_pos)
            return line.contains(line.mapFromScene(scene_pos))
        except (AttributeError, RuntimeError, TypeError):
            return False


    def activate_sweep_line(self, line: Any, event: Any = None) -> None:
        self.active_sweep_line_id = line.sweep_id
        if self.sweep_line_remove_requested(event):
            self.request_sweep_line_removal(line, event)
            if event is not None:
                event.accept()
            return

        self._keyboard_selected_sweep_id = line.sweep_id
        for candidate in self.sweep_lines.values():
            pen = QtGui.QPen(candidate.pen)
            pen.setWidthF(3.0 if candidate is line else 1.0)
            candidate.setPen(pen)
        widget = self.__dict__.get("widget")
        if widget is not None:
            widget.setFocus()
        self.set_sweep_line_hover_cursor(line)
        if event is not None:
            event.accept()


    def sweep_line_remove_requested(self, event: Any) -> bool:
        if event is None:
            return False

        button = getattr(event, "button", lambda: None)()
        double_clicked = getattr(event, "double", lambda: False)()
        return button == QtCore.Qt.MouseButton.LeftButton and double_clicked


    def handle_sweep_line_double_click(self, event: Any) -> bool:
        """Give a cut cursor priority over the heatmap's native Qt handler."""
        scene_position = getattr(event, "scenePos", lambda: None)()
        if scene_position is None:
            return False
        line = self._probe_at_scene_position(list(self.sweep_lines.values()), scene_position)
        if line is None:
            return False
        event.accept()
        self.request_sweep_line_removal(line, event)
        return True


    def _probe_at_scene_position(self, probes: list[Any], scene_position: QtCore.QPointF) -> Any | None:
        """Find the nearest visible probe within five extra viewport pixels."""
        viewport_transform = self.widget.viewportTransform()
        position = viewport_transform.map(scene_position)
        shapes = [
            (probe, probe.deviceTransform(viewport_transform).map(probe.shape()))
            for probe in reversed(probes)
            if probe.isVisible()
        ]
        for probe, shape in shapes:
            if shape.contains(position):
                return probe
        stroker = QtGui.QPainterPathStroker()
        # Expand in one-pixel steps so nearby probes win over more distant ones.
        # Equal-distance hits retain the existing most-recently-created priority.
        for margin in range(1, 6):
            stroker.setWidth(2. * margin)
            for probe, shape in shapes:
                if stroker.createStroke(shape).contains(position):
                    return probe
        return None


    def request_sweep_line_removal(self, line: Any, event: Any = None) -> None:
        if self.sweep_line_remove_all_requested(event):
            sweep_ids = tuple(sorted(self.sweep_lines.keys()))
        else:
            sweep_ids = (line.sweep_id,)

        self.close_sweeps_requested.emit(self, sweep_ids)


    def sweep_line_remove_all_requested(self, event: Any) -> bool:
        if event is None:
            return False

        modifiers = getattr(event, "modifiers", lambda: QtCore.Qt.KeyboardModifier.NoModifier)()
        return bool(modifiers & QtCore.Qt.KeyboardModifier.ShiftModifier)


    def set_sweep_line_index(self, line: Any, index: int, emit: bool = True) -> None:
        axis = self.line_sweep_axis(line)
        count = self.sweep_axis_count(axis)
        if count <= 0:
            return
        index = min(max(int(index), 0), count - 1)

        line.setBounds((
            self.sweep_pixel_centre(axis, 0),
            self.sweep_pixel_centre(axis, count - 1)
            ))
        line.setPos(self.sweep_pixel_centre(axis, index))
        line.sweep_index = index
        self.active_sweep_line_id = line.sweep_id

        if emit:
            self.sweep_moved.emit(line.sweep_id, float(line.value()))


    def _place_cut_marker(self, line: Any, fixed_value: float) -> None:
        """Show a cut only on the physical coordinate its samples represent."""
        axis = self.line_sweep_axis(line)
        index = self.sweep_index_at_value(axis, fixed_value, clamp=False)
        if index is None or self.sweep_pixel_centre(axis, index) != fixed_value:
            # A separately refreshed cut can be ahead of this grid. Release
            # the old drag bounds so the hidden line retains its new position
            # until that exact coordinate appears, even inside an old cell.
            line.setVisible(False)
            line.sweep_index = None
            line.setBounds((None, None))
            line.setPos(fixed_value)
            return
        self.set_sweep_line_index(line, index, emit=False)
        line.setVisible(True)


    def _snap_sweep_lines_to_pixel_centres(self) -> None:
        if self._heatmap_geometry() is None:
            return
        for line in self.__dict__.get("sweep_lines", {}).values():
            self._place_cut_marker(line, float(line.value()))


    def move_sweep_with_arrow_key(self, key: QtCore.Qt.Key) -> None:
        if self._heatmap_geometry() is None:
            return
        movement = CUT_MOVEMENTS.get(key)
        if movement is None:
            return

        axis, step = movement.axis, movement.step
        line = self.sweep_line_for_keyboard_move(axis)
        if line is None:
            return

        index = getattr(line, "sweep_index", None)
        if index is None:
            index = self.sweep_index_at_value(axis, line.value())
        if index is None:
            return

        self.set_sweep_line_index(line, index + step)


    def sweep_line_index(self, line: Any) -> int | None:
        index = getattr(line, "sweep_index", None)
        if index is not None:
            return index

        axis = self.line_sweep_axis(line)
        return self.sweep_index_at_value(axis, line.value())


    def sweep_line_for_keyboard_move(self, axis: _SweepAxis) -> Any | None:
        matching_lines = [
            line for line in self.sweep_lines.values()
            if self.line_sweep_axis(line) == axis and line.sweep_index is not None
            ]
        if not matching_lines:
            return None

        active_line = (
            self.sweep_lines.get(self.active_sweep_line_id)
            if self.active_sweep_line_id is not None
            else None
            )
        if active_line in matching_lines:
            return active_line

        return None


    def sweep_group_drag_requested(self) -> bool:
        if qtw.QApplication.instance() is None:
            return False

        return bool(qtw.QApplication.keyboardModifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier)


    def move_sweep_group(self, dragged_line: Any, dragged_index: int | None) -> None:
        """
        Move all same-orientation sweep lines by the dragged line's index delta.

        """
        axis = self.line_sweep_axis(dragged_line)
        previous_index = self.sweep_line_index(dragged_line)
        if previous_index is None or dragged_index is None:
            return

        requested_delta = dragged_index - previous_index
        try:
            group_lines = [
                line for line in self.sweep_lines.values()
                if self.line_sweep_axis(line) == axis and line.sweep_index is not None
                ]
        except (AttributeError, RuntimeError):
            # A drag can arrive while a plot is still being initialised or torn
            # down.  Treat the active cursor as a one-line group in that case.
            group_lines = []
        if dragged_line not in group_lines:
            group_lines.append(dragged_line)

        indexed_lines: list[tuple[Any, int]] = []
        for line in group_lines:
            index = self.sweep_line_index(line)
            if index is not None:
                indexed_lines.append((line, index))
        if not indexed_lines:
            return

        delta = self.bounded_sweep_group_delta(axis, indexed_lines, requested_delta)
        for line, index in indexed_lines:
            self.set_sweep_line_index(line, index + delta)

        self.active_sweep_line_id = dragged_line.sweep_id


    def bounded_sweep_group_delta(
            self,
            axis: _SweepAxis,
            indexed_lines: list[tuple[Any, int]],
            requested_delta: int,
            ) -> int:
        count = self.sweep_axis_count(axis)
        min_delta = max(-index for _line, index in indexed_lines)
        max_delta = min(count - 1 - index for _line, index in indexed_lines)
        return min(max(requested_delta, min_delta), max_delta)


    @QtCore.pyqtSlot(object)
    def moving_sweep(self, line: Any) -> None:
        """
        Event handler for dragging sweep cursor.
        
        Uses line possition to find index of fixed parameter and sends to 
        signal to subplot window to move sweep scan to new location.

        Parameters
        ----------
        line : pyqtgraph.graphicsItems.InfiniteLine
            The line being dragged.

        """        
        pos = line.value()
        axis = self.line_sweep_axis(line)
        index = self.sweep_index_at_value(axis, pos)

        if index is not None:
            if self.sweep_group_drag_requested():
                self.move_sweep_group(line, index)
            else:
                self.set_sweep_line_index(line, index)
