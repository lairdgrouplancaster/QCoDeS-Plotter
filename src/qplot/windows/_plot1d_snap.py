from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
import numpy.typing as npt
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from ._commands import command_spec, command_with_status, create_action
from ._complex_plots import set_cursor_value, show_complex_line_readout
from ._native_averaging import draws_pen, visible_trace
from ._native_transforms import log_coordinates, physical_trace_samples
from ._plot_host import PlotHost
from ._plot_transform_labels import displays_spectrum
from ._trace_snap_geometry import TraceSnapGeometry

if TYPE_CHECKING:
    class _Plot1DSnapBase(PlotHost, qtw.QMainWindow):
        toolbarCo_ord: qtw.QToolBar
        snap_to_trace_action: QtGui.QAction | None
        trace_label: qtw.QLabel | None
        lines: dict[Any, Any]
        axis_param: dict[str, Any]
        pos_labels: dict[str, qtw.QLabel]
        plot: Any
        right_vb: Any
        snap_marker: Any
        _snap_marker_view: Any
        ds: Any
        param: Any

        def initLabels(self) -> None: ...

        def mouseMoved(self, pos: object) -> None: ...


else:
    class _Plot1DSnapBase(PlotHost):
        pass


SNAP_TO_TRACE_COMMAND = command_spec("plot.snap_to_trace")
# Qt scene coordinates use logical pixels, so the capture radius stays the
# same size when zooming data or moving between display pixel densities.
SNAP_RADIUS_PIXELS = 12.0


@dataclass(frozen=True)
class _SnapTraceSample:
    x_value: float
    y_value: float
    point_number: int
    x_view_value: float = float("nan")
    y_view_value: float = float("nan")


@dataclass(frozen=True)
class _LineData:
    x_view: npt.ArrayLike
    y_view: npt.ArrayLike
    x_raw: npt.ArrayLike
    y_raw: npt.ArrayLike


@dataclass(frozen=True)
class _NearestTracePoint:
    label: Any
    x_value: float
    y_value: float
    viewbox: Any
    point_number: int
    x_view_value: float
    y_view_value: float

    def __iter__(self):
        """Retain the historical five-value private-method unpacking API."""

        yield self.label
        yield self.x_value
        yield self.y_value
        yield self.viewbox
        yield self.point_number


def _nearest_trace_sample(
        x_data: npt.ArrayLike,
        y_data: npt.ArrayLike,
        cursor_x: float,
        cursor_y: float | None = None,
        ) -> _SnapTraceSample | None:
    """
    Return the finite plotted sample nearest to a cursor X coordinate.

    """
    x_data = np.asarray(x_data, dtype=float)
    y_data = np.asarray(y_data, dtype=float)
    count = min(x_data.size, y_data.size)
    if count == 0:
        return None

    x_data = x_data[:count]
    y_data = y_data[:count]
    finite = np.isfinite(x_data) & np.isfinite(y_data)
    if not np.any(finite):
        return None

    finite_indices = np.flatnonzero(finite)
    x_values = x_data[finite]
    y_values = y_data[finite]
    if cursor_y is None:
        distances = np.abs(x_values - cursor_x)
    else:
        distances = np.square(x_values - cursor_x) + np.square(y_values - cursor_y)
    index = int(np.argmin(distances))

    return _SnapTraceSample(
        x_value=float(x_values[index]),
        y_value=float(y_values[index]),
        point_number=int(finite_indices[index]) + 1,
        )


def _line_snap_data(line: object | None) -> _LineData | None:
    """
    Return full trace samples with aligned physical and view coordinates.

    Downsampling, clipping and dynamic range limiting only change rendering.
    Neither display positions nor peak/mean aggregates identify raw samples.
    Apply native processing before log mapping, keeping the resulting arrays
    aligned for snapping and selection statistics.

    """
    if (line is None or not visible_trace(line)
            or getattr(line, "_qplot_precision_error", None)):
        return None

    get_data = getattr(line, "getData", None)
    if not callable(get_data):
        return None

    view_data = get_data()
    if view_data is None or view_data[0] is None or view_data[1] is None:
        return None

    get_original = getattr(line, "getOriginalDataset", None)
    raw_data = get_original() if callable(get_original) else view_data
    if raw_data is None or raw_data[0] is None or raw_data[1] is None:
        raw_data = view_data
    if callable(get_original):
        opts = getattr(line, "opts", {})
        # Precision admission belongs to the original renderer. A second
        # graphics item without the log mask can reject hidden collisions.
        if any(opts.get(key) for key in (
            "subtractMeanMode", "fftMode", "derivativeMode", "phasemapMode",
        )):
            try:
                raw_data = physical_trace_samples(raw_data[0], raw_data[1], opts)
            except ValueError:
                # Invalid FFT coordinates cannot supply physical snap points.
                return None
            # Native log-X drops DC within the FFT stage. Phase map runs later
            # and replaces both coordinates with full input-derived samples,
            # so that FFT slice must not remove a valid phase-map point here.
            if displays_spectrum(opts) and opts.get("logMode", (False, False))[0]:
                raw_data = (raw_data[0][1:], raw_data[1][1:])
        view_data = tuple(np.asarray(values, dtype=float) for values in raw_data)
        log_mode = opts.get("logMode", (False, False))
        mapped = []
        for values, logarithmic in zip(view_data, log_mode, strict=True):
            if logarithmic:
                values = log_coordinates(values)
            mapped.append(values)
        view_data = tuple(mapped)
    return _LineData(
        x_view=view_data[0],
        y_view=view_data[1],
        x_raw=raw_data[0],
        y_raw=raw_data[1],
    )


def _scene_distance_squared(
        first: QtCore.QPointF,
        second: QtCore.QPointF,
        ) -> float:
    """
    Return squared distance between two scene points.

    """
    return (first.x() - second.x()) ** 2 + (first.y() - second.y()) ** 2


@dataclass
class _LineSnapCache:
    source: Any
    settings: tuple
    connection: Any
    geometry: TraceSnapGeometry


def _line_snap_geometry(line):
    """Reuse preparation until samples or native processing settings change."""
    if (line is None or not visible_trace(line)
            or getattr(line, "_qplot_precision_error", None)):
        return None
    source = getattr(line, "_dataset", None)
    opts = getattr(line, "opts", {})
    settings = tuple(opts.get(key, False) for key in (
        "subtractMeanMode", "fftMode", "derivativeMode", "phasemapMode",
    )) + tuple(opts.get("logMode", (False, False)))
    connection = opts.get("connect", "all")
    cached = getattr(line, "_qplot_snap_cache", None)
    # PlotDataItem replaces its source dataset on setData, including live
    # publication of an array which was modified in place. Keep the source
    # itself, rather than its id, so object-id reuse cannot produce stale hits.
    if (source is not None and cached is not None and cached.source is source
            and cached.settings == settings and cached.connection is connection):
        return cached.geometry
    data = _line_snap_data(line)
    if data is None:
        if cached is not None:
            line._qplot_snap_cache = None
        return None
    geometry = TraceSnapGeometry(data.x_view, data.y_view, data.x_raw, data.y_raw, connection)
    if source is not None:
        line._qplot_snap_cache = _LineSnapCache(source, settings, connection, geometry)
    return geometry


class _RunCaption(qtw.QLabel):
    """Give coordinates priority over the description, keeping the run visible."""

    def setText(self, text):
        super().setText(text)
        self.setMinimumWidth(self.fontMetrics().horizontalAdvance(text.partition(":")[0] + "…") + 4)

    def sizeHint(self):
        return QtCore.QSize(self.minimumWidth(), super().sizeHint().height())

    def minimumSizeHint(self):
        return self.sizeHint()

    def display_text(self):
        return self.fontMetrics().elidedText(self.text(), QtCore.Qt.TextElideMode.ElideRight, self.width())

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setPen(self.palette().windowText().color())
        painter.drawText(self.rect(), self.alignment(), self.display_text())


class Plot1DSnapMixin(_Plot1DSnapBase):
    """Snap-to-trace cursor readout for line and mixed plot windows."""

    def __init__(self, *args, **kwargs):
        self.snap_to_trace_action = None
        self.trace_label = None
        self.snap_marker = None
        self._snap_marker_view = None
        super().__init__(*args, **kwargs)

    def initLabels(self):
        """
        Sets up coordinate labels and the trace snapping command.

        """
        super().initLabels()

        self.trace_label = _RunCaption()
        self.trace_label.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Preferred)
        self.trace_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        self.toolbarCo_ord.addWidget(self.trace_label)
        self._update_coordinate_context()

        self.snap_to_trace_action = create_action(
            SNAP_TO_TRACE_COMMAND,
            self,
            status_tip="Toggle snap-to-trace cursor readout",
            checkable=True,
            )
        self.snap_to_trace_action.setToolTip(
            f"Snap within {SNAP_RADIUS_PIXELS:g} screen pixels of a line or scatter point. "
            "Coordinates show a measured sample."
            )
        self.register_shortcut(
            self.snap_to_trace_action,
            command_with_status(
                "plot.snap_to_trace",
                "Toggle snap-to-trace cursor readout",
                )
            )
        self.snap_to_trace_action.toggled.connect(self._snap_to_trace_toggled)
        self.snap_to_trace_action.setChecked(True)


    @QtCore.pyqtSlot(bool)
    def _snap_to_trace_toggled(self, enabled):
        """
        Handles the snap-to-trace toggle state.

        """
        if not enabled:
            self._hide_snap_marker()
            self._clear_snap_report()
        if "_hover_highlight" in self.__dict__:
            self._refresh_cursor_hover()


    @QtCore.pyqtSlot(object)
    def mouseMoved(self, pos):
        """
        Updates the coordinate readout, optionally snapping to a 1d trace.

        """
        self._last_cursor_scene_pos = pos
        readout = self.__dict__.get("cursor_readout")
        default_tooltip = self.__dict__.get("_cursor_readout_default_tooltip")
        if readout is not None and default_tooltip is not None:
            readout.setToolTip(default_tooltip)
        snapping = bool(
            self.snap_to_trace_action is not None
            and self.snap_to_trace_action.isChecked()
        )
        complex_lines = self.__dict__.get("complex_samples") is not None or any(
            getattr(line, "from_win", self).__dict__.get("complex_samples") is not None
            for line in self.__dict__.get("lines", {}).values()
        )
        if not snapping and not complex_lines:
            super().mouseMoved(pos)
            return

        if not self.plot.sceneBoundingRect().contains(pos):
            self._clear_cursor_hover()
            self._set_cursor_index_label("")
            return

        nearest = self._nearest_trace_point(pos)
        if nearest is None:
            self._hide_snap_marker()
            self._update_coordinate_context()
            super().mouseMoved(pos)
            return

        if "z" in self.pos_labels:
            self.hide_hover_pixel_outline()
            self.pos_labels["z"].setText("")
            self.pos_labels["z"].hide()
            self._cursor_z_separator.hide()
        self._set_cursor_index_label(f"[{nearest.point_number - 1}]")
        set_cursor_value(self, "x", nearest.x_value)
        set_cursor_value(self, "y", nearest.y_value)
        line = self.__dict__.get("lines", {}).get(nearest.label, self.__dict__.get("line"))
        is_complex = show_complex_line_readout(self, line, nearest.point_number - 1)
        if not snapping and not is_complex:
            super().mouseMoved(pos)
            return
        self._show_snap_report(nearest.label)
        self._highlight_cursor_trace(line)
        if snapping:
            self._show_snap_marker(
                nearest.x_view_value, nearest.y_view_value, nearest.viewbox,
            )


    def _show_snap_report(self, label):
        """
        Shows the active run and plotted axes.

        """
        self._update_coordinate_context(label)


    def _clear_snap_report(self):
        """
        Restores the persistent run and axis relationship message.

        """
        self._update_coordinate_context()
        highlight = self.__dict__.get("_hover_highlight")
        if highlight is not None:
            highlight.clear()


    def _update_coordinate_context(self, label=None):
        """Show the active measurement against its plotted setpoints."""

        trace_label = self.__dict__.get("trace_label")
        if trace_label is None:
            return

        run_id, vertical, horizontal, tooltip = self._coordinate_context_parts(label)
        message = f"Run {run_id}: {vertical} vs {horizontal}"
        # Keep a primary sample available for precision changes on leave,
        # but retire a secondary sample before restoring the primary caption.
        if label is None and self._inspecting_secondary_trace():
            self._retire_cursor_values()
        trace_label.setText(message)
        trace_label.setToolTip(f"{message}\n{tooltip}")
        trace_label.updateGeometry()
        self.toolbarCo_ord.updateGeometry()


    def _coordinate_context_parts(self, label=None):
        """Return run and human-readable plotted-axis names for the message."""

        line = self.__dict__.get("lines", {}).get(label) if label is not None else None
        if line is None:
            line = self.__dict__.get("line")
        source = getattr(line, "from_win", self)
        try:
            dataset = source.ds
        except (AttributeError, RuntimeError):
            dataset = None
        run_id = getattr(dataset, "run_id", "?")
        options = getattr(line, "opts", {})
        samples = source.__dict__.get("complex_samples")
        if samples is not None and len(samples.coordinates) == 1 and not displays_spectrum(options):
            return (run_id, source.param.label or source.param.name,
                    samples.parameters[0].label or samples.parameters[0].name,
                    str(getattr(source, "label", "")))

        if any(options.get(mode) for mode in ("fftMode", "derivativeMode", "phasemapMode", "subtractMeanMode")):
            axes = {axis: self._trace_axis_parameter(line, axis) for axis in ("x", "y")}
            return run_id, axes["y"].label, axes["x"].label, str(getattr(source, "label", ""))

        displayed_axes = getattr(type(self), "_displayed_axes", None)
        host_options = displayed_axes(self) if callable(displayed_axes) else self.__dict__.get("_axis_selection", {})
        if not host_options:
            try:
                host_options = self.axis_options
            except RuntimeError:
                host_options = {}
        horizontal_source = self
        horizontal_axis = "x"
        source_axis = "y"
        if source is not self:
            axis_order = getattr(line, "choose_from", None)
            if axis_order is not None and len(axis_order) == 2:
                horizontal_axis = axis_order[0]
                source_axis = axis_order[1]
            horizontal_source = source
        source_options = (
            host_options
            if source is self
            else getattr(source, "axis_options", {})
            )
        horizontal_name = source_options.get(horizontal_axis)
        if horizontal_name is None:
            horizontal_name = host_options.get("x", "x")
            horizontal_source = self
            horizontal_axis = "x"
        horizontal = self._parameter_display_name(
            horizontal_source,
            horizontal_name,
            horizontal_axis,
            )
        vertical_name = source_options.get(source_axis)
        if getattr(source, "operation_kind", None) == "sweeper" and source_axis == "y":
            vertical_name = source.param.name
        if vertical_name is None:
            try:
                source_param = source.param
            except (AttributeError, RuntimeError):
                source_param = None
            vertical_name = getattr(source_param, "name", "y")
        vertical = self._parameter_display_name(
            source,
            vertical_name,
            source_axis,
            )

        if source is self and self.operation_kind == "plot2d":
            horizontal = f"{horizontal} and {vertical}"
            vertical = self._parameter_display_name(
                source, source_options.get("z", source.param.name), "z",
                )

        display_label = getattr(self, "_trace_display_label", None)
        if label is not None and callable(display_label):
            tooltip = str(display_label(label, line))
        else:
            tooltip = str(getattr(source, "label", ""))
        return run_id, vertical, horizontal, tooltip


    @staticmethod
    def _parameter_display_name(source, name, axis):
        """Resolve a parameter label without discarding a useful name."""

        param = getattr(source, "param_dict", {}).get(name)
        if param is None:
            axis_param = getattr(source, "axis_param", {})
            candidate = axis_param.get(axis) if isinstance(axis_param, dict) else None
            if getattr(candidate, "name", name) == name:
                param = candidate
        if param is None:
            candidate = getattr(source, "param", None)
            if getattr(candidate, "name", None) == name:
                param = candidate
        return str(getattr(param, "label", None) or getattr(param, "name", None) or name)

    def _nearest_trace_point(self, scene_pos):
        """
        Find the nearest plotted data point within the screen-space snap radius.

        """
        nearest = None
        nearest_distance = None

        lines = self.__dict__.get("lines")
        if lines is None:
            lines = {self.label: self.__dict__.get("line")}
        for label, line in lines.items():
            geometry = _line_snap_geometry(line)
            if geometry is None:
                continue

            viewbox = self._viewbox_for_line(line)
            pen = getattr(line, "opts", {}).get("pen")
            segments = draws_pen(pen)
            result = geometry.nearest(scene_pos, viewbox, SNAP_RADIUS_PIXELS, segments=segments)
            if result is None:
                continue
            index, distance = result

            if nearest_distance is None or distance < nearest_distance:
                view_index = int(np.searchsorted(geometry.indices, index))
                nearest = _NearestTracePoint(
                    label=label,
                    x_value=float(geometry.raw_x[index]),
                    y_value=float(geometry.raw_y[index]),
                    viewbox=viewbox,
                    point_number=index + 1,
                    x_view_value=float(geometry.x[view_index]),
                    y_view_value=float(geometry.y[view_index]),
                    )
                nearest_distance = distance

        return nearest


    @staticmethod
    def _nearest_scene_trace_sample(
            x_data,
            y_data,
            scene_pos,
            viewbox,
            raw_x_data=None,
            raw_y_data=None,
            ):
        """Return the nearest full trace sample with aligned physical values."""

        x_data = np.asarray(x_data, dtype=float)
        y_data = np.asarray(y_data, dtype=float)
        if raw_x_data is None:
            raw_x_data = x_data
        if raw_y_data is None:
            raw_y_data = y_data
        raw_x_data = np.asarray(raw_x_data, dtype=float)
        raw_y_data = np.asarray(raw_y_data, dtype=float)
        count = min(
            x_data.size,
            y_data.size,
            raw_x_data.size,
            raw_y_data.size,
        )
        if count == 0:
            return None, None

        x_data = x_data[:count]
        y_data = y_data[:count]
        raw_x_data = raw_x_data[:count]
        raw_y_data = raw_y_data[:count]
        finite = (
            np.isfinite(x_data)
            & np.isfinite(y_data)
            & np.isfinite(raw_x_data)
            & np.isfinite(raw_y_data)
        )
        if not np.any(finite):
            return None, None

        finite_indices = np.flatnonzero(finite)
        x_values = x_data[finite]
        y_values = y_data[finite]
        raw_x_values = raw_x_data[finite]
        raw_y_values = raw_y_data[finite]
        # Read the affine coefficients directly: subtracting mapped unit
        # points loses precision when a narrow sweep is far from zero.
        # childTransform also updates the matrix after a range/geometry change.
        transform = viewbox.childTransform() * viewbox.sceneTransform()
        origin = viewbox.mapSceneToView(scene_pos)
        scene_origin = viewbox.mapViewToScene(origin)
        x_offsets = x_values - origin.x()
        y_offsets = y_values - origin.y()
        # Work near the pointer so neither the large absolute data coordinates
        # nor the transform's large translation enter the vectorized mapping.
        scene_dx = (
            (scene_origin.x() - scene_pos.x())
            + x_offsets * transform.m11()
            + y_offsets * transform.m21()
            )
        scene_dy = (
            (scene_origin.y() - scene_pos.y())
            + x_offsets * transform.m12()
            + y_offsets * transform.m22()
            )
        distances = np.square(scene_dx) + np.square(scene_dy)
        index = int(np.argmin(distances))
        sample = _SnapTraceSample(
            x_value=float(raw_x_values[index]),
            y_value=float(raw_y_values[index]),
            point_number=int(finite_indices[index]) + 1,
            x_view_value=float(x_values[index]),
            y_view_value=float(y_values[index]),
            )
        return sample, float(distances[index])


    def _viewbox_for_line(self, line):
        """
        Returns the viewbox that owns a plotted line.

        """
        get_viewbox = getattr(line, "getViewBox", None)
        if callable(get_viewbox):
            viewbox = get_viewbox()
            if viewbox is not None:
                return viewbox
        if getattr(line, "side", "left") == "right" and self.right_vb is not None:
            return self.right_vb

        return self.plot.vb


    def _show_snap_marker(self, x_value, y_value, viewbox):
        """
        Places a small marker on the snapped data point.

        """
        if self.snap_marker is None:
            self.snap_marker = pg.ScatterPlotItem(
                symbol="s",
                size=3,
                pen=pg.mkPen("k", width=1),
                brush=pg.mkBrush("w"),
                )
            # The marker follows the pointer and is often directly over the
            # trace. Keep it behind plot lines so the line receives a
            # double-click before the marker can consume it.
            self.snap_marker.setZValue(-1)

        if self._snap_marker_view is not viewbox:
            self._hide_snap_marker()
            viewbox.addItem(self.snap_marker, ignoreBounds=True)
            self._snap_marker_view = viewbox

        self.snap_marker.setData([x_value], [y_value])


    def _hide_snap_marker(self):
        """
        Removes the snap marker from whichever viewbox currently owns it.

        """
        if self.snap_marker is None or self._snap_marker_view is None:
            return

        self._snap_marker_view.removeItem(self.snap_marker)
        self._snap_marker_view = None
