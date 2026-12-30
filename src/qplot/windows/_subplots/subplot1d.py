from collections.abc import Callable

from PyQt6 import QtCore
from PyQt6.QtGui import QColor

from .._native_transforms import NativePlotDataItem
from .._plot_axes import displayed_axis_names
from .._plot_data_viewbox import LinkedViewBox
from .._plot_drop_axes import DroppedAxisMapping
from .._plot_export import CutCsvMetadata
from .._plot_refresh import (
    PlotRefreshMixin,
    overlay_waiting_for_worker,
    plot_refresh_required,
)
from .._refresh_interval import refresh_interval_value
from .._source_consumer import SourceConsumerRegistration


def _subplot_axis_order(
        parent_options: dict[str, str],
        source_options: dict[str, str],
        *,
        source_is_cut: bool = False,
        shared_parameter: str | None = None,
        ) -> tuple[str, str] | None:
    """Map source data axes onto a host plot, or reject incompatible axes."""

    if shared_parameter:
        parent_axes = [
            axis for axis in ("x", "y")
            if parent_options.get(axis) == shared_parameter
        ]
        source_axes = [
            axis for axis in ("x", "y")
            if source_options.get(axis) == shared_parameter
        ]
        if len(parent_axes) != 1 or len(source_axes) != 1:
            return None

        parent_axis = parent_axes[0]
        source_axis = source_axes[0]
        # A cut's axis_options['y'] is its fixed setpoint selection, while its
        # axis_data['y'] remains the dependent cut values. It therefore cannot
        # act as the shared coordinate.
        if source_is_cut and source_axis != "x":
            return None
        return ("x", "y") if parent_axis == source_axis else ("y", "x")

    shared_x = parent_options.get("x")
    if not shared_x:
        return None
    if shared_x == source_options.get("x"):
        return "x", "y"
    if not source_is_cut and shared_x == source_options.get("y"):
        return "y", "x"

    return None


def _subplot_shared_parameter(parent) -> str | None:
    """Return the host plot's canonical 1D independent parameter name."""

    default_names = getattr(parent, "_default_plot_axis_names", None)
    if callable(default_names):
        names = default_names()
        if names is not None:
            return names[0]

    independent = tuple(getattr(getattr(parent, "param", None), "depends_on_", ()))
    if len(independent) == 1:
        return str(independent[0])
    return None


class subplot1d(NativePlotDataItem):
    """
    Class for handling secondary line plots on plot1d
    """
    def __init__(self, parent, from_win, *args, axis_order=None, **kargs):
        kargs.setdefault("connect", "finite")
        super().__init__(*args, **kargs)
        
        self.label = from_win.label
        self.param_dict = from_win.param_dict
        self.running = plot_refresh_required(from_win)
        
        self.parent = parent
        self.from_win = from_win
        self._dropped_axis_mapping = (
            DroppedAxisMapping(parent, from_win, axis_order)
            if axis_order is not None else None
        )
        self._source_consumer = SourceConsumerRegistration(from_win)

        self.choose_from: tuple[str, str] | None = None
        self.axis_param = {}
        self._cut_csv_metadata: CutCsvMetadata | None = None
        self.processing_description = ""
        self._source_update_signal = getattr(from_win, "trace_updated", None)
        self._source_compatibility_signal = getattr(from_win, "merge_compatibility_changed", None)
        self.side = "left"
        try:
            if self._source_update_signal is not None:
                self._source_update_signal.connect(self._source_trace_updated)
            if self._source_compatibility_signal is not None:
                self._source_compatibility_signal.connect(self._source_compatibility_changed)
            self.refresh()
            self.parent.plot.addItem(self)
            self._register_source_consumer()
        except BaseException:
            self.discard_unregistered_line()
            raise

    def discard_unregistered_line(self) -> None:
        """Undo a partial attachment before the host takes ownership."""
        try:
            self.disconnect_source_updates()
        finally:
            self.parent.plot.removeItem(self)
            
            
    def refresh(self, *, source_ready: bool = False):
        """
        Fetches data from source window and updates view on parent window

        """
        from_win = self.from_win

        self._disconnect_pending_update()

        # Update live state
        self.running = plot_refresh_required(from_win)
        
        if isinstance(from_win, PlotRefreshMixin) and not from_win.overlay_source_ready:
            return
        self.choose_from = self.source_axis_order()
        if self.choose_from is None:
            self.setData(x=[], y=[])
            return

        if overlay_waiting_for_worker(from_win, source_ready=source_ready):
            if self._source_update_signal is None:
                from_win.end_wait.connect(self.call_update)
            return

        self.call_update()


    @property
    def cut_csv_metadata(self) -> CutCsvMetadata | None:
        return self._cut_csv_metadata


    def source_axis_order(self):
        if self._dropped_axis_mapping is not None:
            return self._dropped_axis_mapping.axis_order()
        return _subplot_axis_order(
            displayed_axis_names(self.parent),
            displayed_axis_names(self.from_win),
            source_is_cut=hasattr(self.from_win, "sweep_id"),
            shared_parameter=_subplot_shared_parameter(self.parent),
            )


    @QtCore.pyqtSlot()
    def _source_trace_updated(self):
        """Refresh immediately after the source publishes ready-to-use data."""

        self.refresh(source_ready=True)


    @QtCore.pyqtSlot()
    def _source_compatibility_changed(self):
        """Clear old cut data until the changed axes publish replacement data."""

        self._disconnect_pending_update()
        self.choose_from = self.source_axis_order()
        self.setData(x=[], y=[])


    def _disconnect_pending_update(self):
        try:
            self.from_win.end_wait.disconnect(self.call_update)
        except (TypeError, RuntimeError):  # Signal was absent or already gone.
            pass


    def _register_source_consumer(self):
        if not self._source_consumer.register(self.parent):
            return
        source = self.from_win

        if (
                getattr(source, "_closed", False)
                and plot_refresh_required(source)
                and not source.monitor.isActive()
                ):
            source.monitorIntervalChanged(refresh_interval_value(source.spinBox))


    def _release_source_consumer(self):
        remaining = self._source_consumer.release()
        if remaining is None:
            return
        source = self.from_win

        if remaining == 0 and not getattr(source, "visible", True):
            self._source_consumer.stop_refresh()


    def disconnect_source_updates(self):
        """Release source-update connections when a trace is removed."""

        if self._source_update_signal is not None:
            try:
                self._source_update_signal.disconnect(self._source_trace_updated)
            except (TypeError, RuntimeError):  # Signal was absent or already gone.
                pass
            self._source_update_signal = None
        if self._source_compatibility_signal is not None:
            try:
                self._source_compatibility_signal.disconnect(
                    self._source_compatibility_changed
                    )
            except (TypeError, RuntimeError):  # Signal was absent or already gone.
                pass
            self._source_compatibility_signal = None
        self._disconnect_pending_update()
        self._release_source_consumer()
    
    @QtCore.pyqtSlot()
    def call_update(self):
        """
        Event handler for self.refresh/from_win.worker finish
        Updates the subplot line data.

        """
        choose_from = self.choose_from
        if choose_from is None:
            self.setData(x=[], y=[])
            self._disconnect_pending_update()
            return

        # A first load can fail before either axis exists. A later failure
        # leaves the accepted samples available for a host axis swap.
        axes = getattr(self.from_win, "axis_data", None)
        if axes is None or not all(axis in axes for axis in choose_from):
            self._disconnect_pending_update()
            return
        x, y = (axes[axis] for axis in choose_from)
        source_params = getattr(self.from_win, "axis_param", {})
        previous_description = self.processing_description
        previous_params, previous_cut = self.axis_param, self._cut_csv_metadata
        cut = getattr(self.from_win, "cut_csv_metadata", None)
        previous_x, _ = self.getOriginalDataset()
        # setData emits sigPlotChanged synchronously after installing the
        # samples. Its observers must already see the corresponding units.
        self.axis_param = {
            axis: source_params[source_axis]
            for axis, source_axis in zip(("x", "y"), choose_from, strict=True)
            if source_axis in source_params
            }
        self._cut_csv_metadata = cut
        self.processing_description = getattr(self.from_win, "processing_description", "")
        try:
            self.setData(x=x, y=y)
        except Exception:
            # PyQtGraph may fail either before or after replacing its dataset.
            if self.getOriginalDataset()[0] is previous_x:
                self.axis_param, self._cut_csv_metadata = previous_params, previous_cut
                self.processing_description = previous_description
            raise
        sync_labels = getattr(self.parent, "_sync_trace_axis_labels", None)
        if callable(sync_labels):
            sync_labels()
        
        self._disconnect_pending_update()
    
    @QtCore.pyqtSlot(QColor)
    def set_color(self, col):
        """
        Event handler connect to qplot.windows._widgets.dropbox.picker_1d.color_box
        Updates the display color of line based on color_box selection

        Parameters
        ----------
        col : PyQt6.QtGui.QColor
            The color to change line to.

        """
        self.setPen(col)
     
        
    @QtCore.pyqtSlot(str)
    def set_side(self, side):
        """
        Event handler connect to qplot.windows._widgets.dropbox.picker_1d.axis_side
        Changes the axis the line is attached to on axis_side selection
        
        Parameters
        ----------
        side : str
            'left' or 'right', connects plot display to the corresponding y axis.

        """
        side = side.lower()
        parent = self.parent
        
        # Change cancelled
        if self.side == side:
            return
        
        # Use the same registration-preserving path as Trace appearance.
        parent._set_trace_y_axis(parent._window_trace_key(self.from_win), side)
            
        parent.vb.enableAutoRange()
        self.side = side
        
        
class custom_viewbox(LinkedViewBox):
    """
    A custom view box used in qplot.windows.plotWin.PlotWidget which builds on
    the default viewbox of the plotItem
    
    The additional functions allow the main (left) viewbox to control the right
    viewbox and scale by the same relative amount.
    
    Each function emits a signal which tells qplot.windows.plot1d.plot1d.right_vb
    to do the same.
    """
    main_moved = QtCore.pyqtSignal([object])
    autoRange_triggered = QtCore.pyqtSignal()

    def __init__(self, *args, **kargs):
        super().__init__(*args, **kargs)
        self._marquee_owner = None
        self._auto_range_handler: Callable[[], None] | None = None
        self._shift_pan_axis_constraint = True
        self._shift_pan_axis = None
        self._main_moved_axis = None
        self._space_pan = False
        self.setAcceptHoverEvents(True)


    @property
    def drag_axis(self) -> int | None:
        """Axis constraint while relaying a gesture to secondary views."""
        return self._main_moved_axis

    def set_marquee_owner(self, owner):
        self._marquee_owner = owner
        widget = getattr(owner, "widget", None)
        if widget is not None:
            widget.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
            widget.installEventFilter(self)

    def eventFilter(self, source, event):
        if event.type() in (QtCore.QEvent.Type.KeyPress, QtCore.QEvent.Type.KeyRelease):
            if event.key() == QtCore.Qt.Key.Key_Space and not event.isAutoRepeat():
                self._space_pan = event.type() == QtCore.QEvent.Type.KeyPress
                self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor if self._space_pan
                               else QtCore.Qt.CursorShape.CrossCursor)
                return True
        if event.type() == QtCore.QEvent.Type.FocusOut:
            self._space_pan = False
            self.unsetCursor()
        return super().eventFilter(source, event)

    def set_auto_range_handler(self, handler: Callable[[], None] | None) -> None:
        """Let a line-plot owner validate full-view requests before mutation."""
        self._auto_range_handler = handler


    def set_shift_pan_axis_constraint(self, enabled):
        """Enable Shift-drag axis locking for panning in this view box."""

        self._shift_pan_axis_constraint = bool(enabled)
        self._shift_pan_axis = None


    def _shift_pan_axis_for_event(self, ev):
        """Return the axis selected by a Shift-pan drag, if applicable."""

        if (
                not self._shift_pan_axis_constraint
                or ev.button() not in {
                    QtCore.Qt.MouseButton.LeftButton,
                    QtCore.Qt.MouseButton.MiddleButton,
                    }
                ):
            return None

        if not ev.modifiers() & QtCore.Qt.KeyboardModifier.ShiftModifier:
            self._shift_pan_axis = None
            return None

        if ev.isStart():
            self._shift_pan_axis = None

        if self._shift_pan_axis is None:
            drag = ev.pos() - ev.buttonDownPos(ev.button())
            if drag.x() == 0 and drag.y() == 0:
                return None
            self._shift_pan_axis = 0 if abs(drag.x()) >= abs(drag.y()) else 1

        return self._shift_pan_axis


    def _handle_marquee_mouse_drag(self, ev):
        owner = self._marquee_owner
        if owner is None or ev.button() != QtCore.Qt.MouseButton.LeftButton:
            return False

        if ev.isStart():
            mode = owner.marquee_drag_mode_at(ev.buttonDownScenePos())
            if mode is None and owner.marquee_contains_scene_pos(ev.buttonDownScenePos()):
                mode = "move"
            if self._space_pan:
                return False

            owner.begin_marquee_drag(
                owner._marquee_viewbox().mapSceneToView(ev.buttonDownScenePos()),
                mode,
                )

        if not owner.is_marquee_dragging():
            return False

        self._update_marquee_cursor(ev.scenePos(), ev.modifiers())
        owner.drag_marquee_to(
            owner._marquee_viewbox().mapSceneToView(ev.scenePos()),
            ev.modifiers(),
            )
        if ev.isFinish():
            owner.finish_marquee_drag()
            self._update_marquee_cursor(ev.scenePos(), ev.modifiers())

        ev.accept()
        return True


    def _update_marquee_cursor(self, scene_pos, modifiers=QtCore.Qt.KeyboardModifier.NoModifier):
        if self._space_pan:
            self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
            return
        owner = self._marquee_owner
        if owner is None:
            self.unsetCursor()
            return

        cursor_shape = owner.marquee_cursor_shape_at(scene_pos, modifiers)
        if cursor_shape is None:
            self.setCursor(QtCore.Qt.CursorShape.CrossCursor)
        else:
            self.setCursor(cursor_shape)
    

    def hoverMoveEvent(self, ev):
        self._update_marquee_cursor(ev.scenePos(), ev.modifiers())
        super().hoverMoveEvent(ev)


    def hoverLeaveEvent(self, ev):
        owner = self._marquee_owner
        if owner is None or not owner.is_marquee_dragging():
            self.unsetCursor()
        super().hoverLeaveEvent(ev)


    def mouseDoubleClickEvent(self, ev):
        owner = self._marquee_owner
        if owner is not None and getattr(owner, "marquee", None) is not None:
            owner.clear_marquee()
            self.unsetCursor()
            ev.accept()
            return

        super().mouseDoubleClickEvent(ev)


    def mouseClickEvent(self, ev):
        owner = self._marquee_owner
        if (
                owner is not None
                and ev.button() == QtCore.Qt.MouseButton.RightButton
                and owner.open_marquee_context_menu(
                    ev.scenePos(),
                    self._mouse_event_global_pos(ev),
                    )
                ):
            ev.accept()
            return

        super().mouseClickEvent(ev)


    def _mouse_event_global_pos(self, ev):
        for attr_name in ("screenPos", "globalPos"):
            attr = getattr(ev, attr_name, None)
            if attr is None:
                continue
            pos = attr() if callable(attr) else attr
            if isinstance(pos, QtCore.QPointF):
                return pos.toPoint()
            if isinstance(pos, QtCore.QPoint):
                return pos

        return None


    def mouseDragEvent(self, ev, axis=None):
        if axis is None and ev.button() == QtCore.Qt.MouseButton.RightButton:
            ev.accept()
            return
        if axis is None and self._handle_marquee_mouse_drag(ev):
            return

        constrained_axis = axis
        if axis is None:
            constrained_axis = self._shift_pan_axis_for_event(ev)

        previous_mode = self.state["mouseMode"]
        self.state["mouseMode"] = self.PanMode
        try:
            super().mouseDragEvent(ev, axis=constrained_axis)
        finally:
            self.state["mouseMode"] = previous_mode

        if axis is None:
            self._main_moved_axis = constrained_axis
            try:
                self.main_moved.emit(ev)
            finally:
                self._main_moved_axis = None

        if ev.isFinish():
            self._shift_pan_axis = None
         
    def wheelEvent(self, ev, axis=None):
        super().wheelEvent(ev, axis=axis)
        
        if axis is None:
            self.main_moved.emit(ev)
       
    def autoRange(self, padding=None, items=None, item=None):
        if (
                self._auto_range_handler is not None
                and padding is None and items is None and item is None
                ):
            self._auto_range_handler()
            self.autoRange_triggered.emit()
            return
        super().autoRange(padding=padding, items=items, item=item)
        
        self.autoRange_triggered.emit()
