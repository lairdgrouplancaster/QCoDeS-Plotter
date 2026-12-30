import math
from typing import TYPE_CHECKING, Any

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore

from qplot.tools.display_precision import coarse_display_scale

from ._colorbar import (
    FALLBACK_COLOUR_MAP,
    _colorbar_colormap_for_name,
    _colorbar_colormaps,
    _config_value,
)
from ._display_precision import colour_loses_distinctions
from ._plot2d_colorbar_dialog import ColorbarScaleDialogMixin
from ._plot_axis_scaling import (
    _axis_scale_power_text,
    _install_flush_axis_draw_specs,
)
from ._signal_blocking import blocked_signals

_DEFAULT_HIDDEN_COLORBAR_PREFIXES = ("gist",)
_DEFAULT_HIDDEN_COLORBAR_SUFFIXES = ("_r",)
_DEFAULT_HIDDEN_COLORBAR_NAMES = ("gray", "grey", "Grays")


BAR_COLOUR_KEY = "user_preference.bar_colour"
COLORBAR_WIDTH_KEY = "user_preference.colorbar_width"
DEFAULT_COLORBAR_WIDTH = 15


class _ColorbarHandleHover(QtCore.QObject):
    """Reveal both handles over the colour strip and throughout a left drag."""

    def __init__(self, bar):
        super().__init__(bar)
        self.view = bar.getViewWidget()
        self.strip = bar.getViewBox()
        self.pens = [(line, line.pen, line.hoverPen) for line in bar.region.lines]
        self.transparent = pg.mkPen((0, 0, 0, 0))
        self.dragging = False
        self.handles_visible = True
        self.set_handles_visible(False)
        # Observe the raw pointer before pyqtgraph rate-limits scene hover events.
        self.view.viewport().installEventFilter(self)

    def set_handles_visible(self, visible: bool) -> None:
        if visible == self.handles_visible:
            return
        self.handles_visible = visible
        for line, pen, hover_pen in self.pens:
            line.setPen(pen if visible else self.transparent)
            line.setHoverPen(hover_pen if visible else self.transparent)

    def eventFilter(self, source, event):
        kind = event.type()
        types = QtCore.QEvent.Type
        if kind in (types.MouseMove, types.MouseButtonPress, types.MouseButtonRelease):
            scene_pos = self.view.mapToScene(event.position().toPoint())
            inside = self.strip.isVisible() and self.strip.rect().contains(
                self.strip.mapFromScene(scene_pos)
            )
            left = QtCore.Qt.MouseButton.LeftButton
            if kind == types.MouseButtonPress and event.button() == left:
                self.dragging = inside
            elif not event.buttons() & left:
                self.dragging = False
            self.set_handles_visible(inside or self.dragging)
        elif kind == types.Leave:
            self.set_handles_visible(self.dragging)
        elif kind in (types.Hide, types.WindowDeactivate, types.UngrabMouse):
            self.dragging = False
            self.set_handles_visible(False)
        return False


class Plot2DColorbarMixin(ColorbarScaleDialogMixin):
    """
    Heatmap colorbar controls for plot2d windows.

    This mixin owns color autoscaling, colorbar interaction handlers, color-map
    filtering, and the color scale dialog.
    """

    _colorbar_colormap_name: str | None = None
    _colorbar_last_levels: tuple[float, float] | None = None

    colour_projection: tuple[np.ndarray, np.ndarray] | None = None

    def _colour_values(self, data: np.ndarray) -> np.ndarray:
        # Axis canonicalisation can replace a grid after publication.
        if self.colour_projection is not None and data is self.colour_projection[0]:
            return self.colour_projection[1]
        return np.asarray(data, dtype=float)

    def _accept_colour_precision(self, levels: tuple[float, float]) -> bool:
        """Refuse a proposed range before changing the accepted colour controls."""
        if coarse_display_scale(*levels) and any(
            colour_loses_distinctions(values, levels, self._colour_values(values))
            for values in self._heatmap_colorbar_data_arrays(for_fit=False)
        ):
            self.show_status("This colour range merges distinct values at display precision. "
                             "Choose a wider range.", 10_000)
            return False
        return True

    def _configured_colorbar_width(self):
        """Return the configured heatmap colour-scale width in pixels."""

        return int(_config_value(
            self.__dict__.get("config"),
            COLORBAR_WIDTH_KEY,
            DEFAULT_COLORBAR_WIDTH,
            ))

    def apply_colorbar_width_preference(self):
        """Apply the configured width to an existing colour bar, if present."""

        bar = self.__dict__.get("bar")
        layout = getattr(bar, "layout", None)
        if layout is None:
            return

        width = self._configured_colorbar_width()
        if getattr(bar, "horizontal", False):
            layout.setRowFixedHeight(1, width)
        else:
            layout.setColumnFixedWidth(1, width)

    if TYPE_CHECKING:
        plot: Any

        def _heatmap_colorbar_data_arrays(self, *, for_fit: bool = True) -> list[np.ndarray]: ...
        def _reset_heatmap_hover(self) -> None: ...
        def _set_sweep_lines_visible(self, visible: bool) -> None: ...

    def _add_heatmap_colorbar(self, items, rounding):
        bar = self.plot.addColorBar(
            items, colorMap=self._colorbar_colormap(), rounding=rounding,
            width=self._configured_colorbar_width(), colorMapMenu=False,
        )
        _ColorbarHandleHover(bar)
        return bar

    @QtCore.pyqtSlot(bool)
    def scaleColorbar(self, event = None):
        """
        Sets colorbar range to match heatmap value range, giving effect of
        rescaling color bar

        Parameters
        ----------
        Unused but required by slot

        """
        levels = self._data_colorbar_levels()
        if levels is None:
            self._sync_colorbar_scale_mode()
            return

        if not self._accept_colour_precision(levels):
            return
        self.release_colour_limits()
        minimum, maximum = levels
        self._set_colorbar_levels(minimum, maximum)

    def _data_colorbar_levels(self):
        """Calculate the automatic fit, preserving a held value across updates."""
        target = self._colour_fit_target()
        self._colour_fit_error = ""
        state = self.__dict__.get("_colour_range_state")
        entry = self.__dict__.get("colorbar_range_entry")
        if state is None or entry is None:
            return target
        if target is None or state.lock:
            try:
                return state.fit(target).limits
            except ValueError as exc:
                self._colour_fit_error = str(exc)
                entry.show_error(self._colour_fit_error)
                return state.limits if self.__dict__.get("bar") is not None else None
        return target

    def _colour_fit_target(self):
        """Provide a drawable interval even for a single finite colour value."""
        data_range = self._finite_data_colorbar_range()
        if data_range is None:
            return None

        vmin, vmax = data_range
        if vmin == vmax:
            state = self.__dict__.get("_colour_range_state")
            if state is not None and state.lock:
                return vmin, vmax
            return self._constant_colorbar_levels(vmin)
        if vmin > vmax:
            return None

        return vmin, vmax

    @staticmethod
    def _constant_colorbar_levels(value):
        """Return a small finite range containing one constant data value."""

        value = float(value)
        if not np.isfinite(value):
            return None

        if value == 0.0:
            padding = 1e-6
        else:
            padding = abs(value) * 1e-6

        with np.errstate(over="ignore", under="ignore", invalid="ignore"):
            low = value - padding
            high = value + padding
            if np.isfinite(low) and np.isfinite(high) and low < high:
                return float(low), float(high)

            low = float(np.nextafter(value, -np.inf))
            high = float(np.nextafter(value, np.inf))
        if not np.isfinite(low):
            low = value
        if not np.isfinite(high):
            high = value
        if low < high:
            return low, high
        return None

    def _finite_data_colorbar_range(self):
        """Return the finite range across every heatmap sharing the colorbar."""

        data_provider = getattr(self, "_heatmap_colorbar_data_arrays", None)
        if callable(data_provider):
            arrays = data_provider()
        else:
            data = getattr(self, "dataGrid", None)
            arrays = () if data is None else (data,)

        _, percent = self._colour_fit_options()
        samples = []
        lower = None
        upper = None
        for data in arrays:
            values = self._colour_values(data)
            finite_values = values[np.isfinite(values)]
            if finite_values.size == 0:
                continue
            if percent < 100:
                samples.append(finite_values)
                continue
            data_lower = float(np.min(finite_values))
            data_upper = float(np.max(finite_values))
            lower = data_lower if lower is None else min(lower, data_lower)
            upper = data_upper if upper is None else max(upper, data_upper)

        if samples:
            values = samples[0] if len(samples) == 1 else np.concatenate(samples)
            # Partition the eligible displayed samples once. Interpolate across
            # opposite signs without overflowing their difference.
            tail = (100 - percent) / 200
            positions = [(values.size - 1) * q for q in (tail, 1 - tail)]
            indices = [math.floor(position) for position in positions]
            values.partition([*indices, *(math.ceil(position) for position in positions)])
            bounds = []
            for index, position in zip(indices, positions, strict=True):
                left = float(values[index])
                right = float(values[math.ceil(position)])
                weight = position - index
                if left < 0 < right:
                    bounds.append(left * (1 - weight) + right * weight)
                else:
                    bounds.append(left + (right - left) * weight)
            return tuple(bounds)
        if lower is None or upper is None:
            return None
        return lower, upper

    def _data_colorbar_rounding(self):
        """Return a finite, positive colorbar interaction step."""

        levels = self._data_colorbar_levels()
        if levels is None:
            return 1e-5

        return self._colorbar_rounding_for_levels(*levels)

    @staticmethod
    def _colorbar_rounding_for_levels(vmin, vmax):
        """Return an interaction step appropriate for specific levels."""

        with np.errstate(over="ignore", invalid="ignore"):
            span = float(vmax) - float(vmin)
        if not np.isfinite(span) or span <= 0:
            span = max(abs(vmin), abs(vmax))
        if not np.isfinite(span) or span <= 0:
            span = 1.0

        rounding = span / 1e5
        minimum_rounding = np.nextafter(0.0, 1.0)
        if not np.isfinite(rounding) or rounding < minimum_rounding:
            return float(minimum_rounding)
        return float(rounding)

    def _set_colorbar_levels(self, vmin: float, vmax: float) -> bool:
        """
        Apply levels to the colorbar and mirror them in the menu fields.

        """
        if not np.isfinite(float(vmax) - float(vmin)):
            self._reject_heatmap_color_range()
            return False

        bar = self.__dict__.get("bar")
        if bar is not None:
            bar.rounding = self._colorbar_rounding_for_levels(vmin, vmax)
            finite_limit = np.finfo(float).max
            bar.lo_lim = -finite_limit
            bar.hi_lim = finite_limit
            with np.errstate(over="ignore", invalid="ignore"):
                span = float(vmax) - float(vmin)
            interaction_enabled = bool(np.isfinite(span) and span > 0)
            region = getattr(bar, "region", None)
            if region is not None:
                region.setEnabled(interaction_enabled)
                bar.region_changed_enable = interaction_enabled
            bar.setLevels((vmin, vmax))
            self._sync_colorbar_axis_scaling()

        self._colorbar_last_levels = (vmin, vmax)
        self._sync_colorbar_level_fields(vmin, vmax)
        return True

    def _reject_heatmap_color_range(self, *, message=None, title="Unsupported heatmap colour range"):
        """Hide an unusable color display while retaining measured samples."""
        self._heatmap_color_range_rejected = True
        for item in self._heatmap_colorbar_items():
            item.hide()
        bar = self.__dict__.get("bar")
        if bar is not None:
            bar.hide()
        self._reset_heatmap_hover()
        self._set_sweep_lines_visible(False)
        message = message or (
            "The heatmap colour range is too wide to display safely. "
            "Recorded samples remain available for CSV export and operations."
        )
        self.show_status(message, 10_000)
        self.show_plot_state(title, message, kind="error")

    def _set_colorbar_tick_formatter(self):
        """
        Use plain scaled tick labels and show the scale in the colorbar title.

        """
        bar = self.__dict__.get("bar")
        axis = getattr(bar, "axis", None)
        if axis is None:
            return

        layout = getattr(bar, "layout", None)
        get_margins = getattr(layout, "getContentsMargins", None)
        set_margins = getattr(layout, "setContentsMargins", None)
        if callable(get_margins) and callable(set_margins):
            left, _top, right, _bottom = get_margins()
            set_margins(left, 0, right, 0)

        get_axis = getattr(bar, "getAxis", None)
        if callable(get_axis):
            for side in ("left", "right", "top", "bottom"):
                _install_flush_axis_draw_specs(get_axis(side))

        self._restore_colorbar_default_tick_formatter(axis)
        axis.autoSIPrefix = False
        # Release ColorBarItem's fixed width. AxisItem measures the actual tick
        # strings and rotated label as the range and plot font change.
        axis.setWidth(None)
        self._set_colorbar_label_direction(bar)
        self._install_colorbar_axis_scale_sync(bar)
        self._install_colorbar_mirrored_ticks(bar)
        self._sync_colorbar_axis_scaling()
        self._install_colorbar_scale_bar_handlers(bar)
        self._install_colorbar_scale_axis_handlers(axis)

    def _restore_colorbar_default_tick_formatter(self, axis):
        try:
            del axis.tickStrings
        except AttributeError:
            pass

    def _install_colorbar_axis_scale_sync(self, bar):
        axis = getattr(bar, "axis", None)
        if axis is None or getattr(axis, "_qplot_colorbar_scale_sync_installed", False):
            return

        previous_set_range = getattr(axis, "setRange", None)
        if previous_set_range is None:
            return

        def set_range(low, high, previous_set_range=previous_set_range):
            previous_set_range(low, high)
            self._sync_colorbar_axis_scaling()

        axis.setRange = set_range
        axis._qplot_colorbar_scale_sync_installed = True

    def _install_colorbar_mirrored_ticks(self, bar):
        """Mirror vertical colour-bar ticks on the left without their labels."""

        if getattr(bar, "horizontal", False):
            return

        get_axis = getattr(bar, "getAxis", None)
        axis = getattr(bar, "axis", None)
        if not callable(get_axis) or axis is None:
            return

        mirror = get_axis("left")
        if mirror is None:
            return

        mirror.unlinkFromView()
        mirror.setStyle(showValues=False)

        def sync_ticks():
            low, high = axis.range
            mirror.setRange(low, high)
            length = max(1, int(axis.height()))
            tick_values = axis.tickValues(low, high, length)
            mirror.setTicks([
                [(value, "") for value in values]
                for _spacing, values in tick_values
                ])

        sync_ticks()
        if getattr(axis, "_qplot_colorbar_mirrored_ticks_installed", False):
            return

        previous_set_range = axis.setRange

        def set_range(low, high, previous_set_range=previous_set_range):
            previous_set_range(low, high)
            sync_ticks()

        previous_resize_event = getattr(axis, "resizeEvent", None)

        def resize_event(event=None, previous_handler=previous_resize_event):
            if previous_handler is not None:
                previous_handler(event)
            sync_ticks()

        axis.setRange = set_range
        axis.resizeEvent = resize_event
        axis._qplot_colorbar_mirrored_ticks_installed = True

    def _sync_colorbar_axis_scaling(self):
        bar = self.__dict__.get("bar")
        axis = getattr(bar, "axis", None)
        if axis is None:
            return

        scale = self._colorbar_axis_display_scale(bar, axis)
        axis.autoSIPrefixScale = scale
        axis.labelUnitPrefix = ""
        axis.picture = None
        axis.update()
        self._set_colorbar_scaled_label(bar, scale)

    def _colorbar_axis_display_scale(self, bar, axis):
        levels = self._colorbar_levels_from_bar(bar)
        if levels is None:
            levels = getattr(axis, "range", None)
        if levels is None:
            return 1.0

        low, high = levels
        scale_value = max(abs(low), abs(high))
        if not np.isfinite(scale_value):
            return 1.0

        scale, _prefix = pg.functions.siScale(scale_value, allowUnicode=False)
        return scale

    def _set_colorbar_scaled_label(self, bar, scale):
        provider = getattr(self, "_colorbar_display_parameter", None)
        param = provider() if callable(provider) else self.__dict__.get("display_param", self.__dict__.get("param"))
        if param is None or not hasattr(bar, "setLabel"):
            return

        label = getattr(param, "label", "")
        unit = getattr(param, "unit", "")
        unit_scale = 1.0 / scale if scale else 1.0
        scale_text = _axis_scale_power_text(unit_scale)

        if unit and scale_text:
            unit_text = f"{scale_text} {unit}"
        elif unit:
            unit_text = unit
        else:
            unit_text = scale_text

        text = f"{label} ({unit_text})" if unit_text else label
        axis = "bottom" if getattr(bar, "horizontal", False) else "right"
        bar.setLabel(axis, text)
        self._set_colorbar_label_direction(bar)

    def _set_colorbar_label_direction(self, bar):
        if getattr(bar, "horizontal", False):
            return

        axis = getattr(bar, "axis", None)
        label = getattr(axis, "label", None)
        if axis is None or label is None or not hasattr(label, "setRotation"):
            return

        label.setRotation(90)
        if not getattr(axis, "_qplot_downward_colorbar_label_installed", False):
            previous_resize_event = getattr(axis, "resizeEvent", None)

            def resize_event(event=None, previous_handler=previous_resize_event):
                if previous_handler is not None:
                    previous_handler(event)
                self._position_downward_colorbar_label(bar)

            axis.resizeEvent = resize_event
            axis._qplot_downward_colorbar_label_installed = True

        self._position_downward_colorbar_label(bar)

    def _position_downward_colorbar_label(self, bar):
        axis = bar.axis
        label = getattr(axis, "label", None)
        if label is None or not all(
                hasattr(label, name) for name in ("boundingRect", "setPos")
                ):
            return

        bounds = label.boundingRect()
        size = axis.size()
        # AxisItem reserves 80% of the label height beside its tick text.
        # Keep the rest of the rotated title inside the colour bar as well.
        nudge = math.ceil(bounds.height() * 0.2) + 1
        left, top, right, bottom = bar.layout.getContentsMargins()
        if right != nudge:
            bar.layout.setContentsMargins(left, top, nudge, bottom)
        position = QtCore.QPointF(
            int(size.width() + nudge),
            int(size.height() / 2 - bounds.width() / 2),
            )
        label.setPos(position)
        axis.picture = None

    def _install_colorbar_scale_bar_handlers(self, bar):
        """
        Open the color-scale dialog from colorbar interactions.

        """
        self._install_colorbar_scale_double_click_handler(bar)
        self._suppress_colorbar_right_click_menu(bar)
        self._install_colorbar_level_sync_handlers(bar)
        self._install_colorbar_alt_range_drag_handler(bar)

    def _install_colorbar_scale_axis_handlers(self, axis):
        """
        Open the color-scale dialog from direct colorbar axis interactions.

        """
        self._install_colorbar_scale_double_click_handler(axis)

    def _install_colorbar_scale_double_click_handler(self, item):
        """
        Open the color-scale dialog when a colorbar item is double-clicked.

        """
        if getattr(item, "_qplot_colorbar_scale_handlers_installed", False):
            return

        previous_double_click_handler = getattr(item, "mouseDoubleClickEvent", None)

        def mouse_double_click(event, previous_handler=previous_double_click_handler):
            if event.button() == QtCore.Qt.MouseButton.LeftButton:
                self.open_colorbar_scale_dialog()
                event.accept()
                return

            if previous_handler is not None:
                previous_handler(event)

        item.mouseDoubleClickEvent = mouse_double_click
        item._qplot_colorbar_scale_handlers_installed = True

    def _suppress_colorbar_right_click_menu(self, bar):
        """
        Prevent pyqtgraph's colorbar right-click menu from opening.

        """
        if getattr(bar, "_qplot_colorbar_right_click_suppressed", False):
            return

        previous_mouse_click_handler = getattr(bar, "mouseClickEvent", None)

        def mouse_click(event, previous_handler=previous_mouse_click_handler):
            if event.button() == QtCore.Qt.MouseButton.RightButton:
                event.accept()
                return

            if previous_handler is not None:
                previous_handler(event)

        bar.mouseClickEvent = mouse_click
        bar._qplot_colorbar_right_click_suppressed = True

    def _install_colorbar_level_sync_handlers(self, bar):
        """
        Treat direct colorbar handle adjustment as a manual color range.

        """
        if getattr(bar, "_qplot_colorbar_level_sync_installed", False):
            return

        changed = getattr(bar, "sigLevelsChanged", None)
        if changed is not None:
            changed.connect(self._colorbar_interactive_levels_changed)

        finished = getattr(bar, "sigLevelsChangeFinished", None)
        if finished is not None:
            finished.connect(self._colorbar_interactive_levels_finished)

        bar._qplot_colorbar_level_sync_installed = True

    def _install_colorbar_alt_range_drag_handler(self, bar):
        """
        Add outside-bar drag on colorbar regions to widen or narrow levels.

        """
        region = getattr(bar, "region", None)
        if region is None:
            return

        if getattr(region, "_qplot_colorbar_alt_range_drag_installed", False):
            return

        previous_bounding_rect = getattr(region, "boundingRect", None)
        previous_paint = getattr(region, "paint", None)
        previous_mouse_drag_handler = getattr(region, "mouseDragEvent", None)
        previous_hover_handler = getattr(region, "hoverEvent", None)

        def bounding_rect(previous_handler=previous_bounding_rect):
            rect = self._colorbar_full_region_rect(region)
            if rect is not None:
                return rect
            if previous_handler is not None:
                return previous_handler()
            return QtCore.QRectF()

        def paint(painter, *args, previous_handler=previous_paint):
            mode = getattr(region, "_qplot_colorbar_drag_visual_area", "inside")
            if mode in ("inside", "outside"):
                rects = self._colorbar_drag_visual_rects(region, mode)
                if rects:
                    painter.setBrush(region.currentBrush)
                    painter.setPen(pg.mkPen(None))
                    for rect in rects:
                        painter.drawRect(rect)
                    return

            if previous_handler is not None:
                previous_handler(painter, *args)

        def mouse_drag(event, previous_handler=previous_mouse_drag_handler):
            active = getattr(region, "_qplot_colorbar_alt_range_drag_source", None)
            source, direction = self._colorbar_alt_range_drag_source_at(
                bar,
                region,
                event.buttonDownPos(),
                )
            if (
                    event.button() == QtCore.Qt.MouseButton.LeftButton
                    and (
                        active is not None
                        or (
                            source is not None
                            and getattr(region, "movable", True)
                            )
                        )
                    ):
                if active is not None:
                    source = active
                    direction = active[1]
                self._colorbar_alt_range_drag_event(
                    bar,
                    region,
                    event,
                    source,
                    direction,
                    region,
                    )
                return

            if previous_handler is not None:
                previous_handler(event)

        def hover(event, previous_handler=previous_hover_handler):
            if previous_handler is not None:
                previous_handler(event)

            if event.isExit():
                region._qplot_colorbar_drag_visual_area = None
            else:
                source, _direction = self._colorbar_alt_range_drag_source_at(
                    bar,
                    region,
                    event.pos(),
                    )
                region._qplot_colorbar_drag_visual_area = (
                    "outside" if source is not None else "inside"
                )
            region.update()

        region.boundingRect = bounding_rect
        region.paint = paint
        region.mouseDragEvent = mouse_drag
        region.hoverEvent = hover
        region._qplot_colorbar_drag_visual_area = None

        region._qplot_colorbar_alt_range_drag_installed = True

    def _install_colorbar_alt_handle_drag_handler(self, bar, region, line, index):
        """
        Patch one pyqtgraph colorbar handle for symmetric Alt/Option-drag.

        """
        if index not in (0, 1):
            return

        if getattr(line, "_qplot_colorbar_alt_range_drag_installed", False):
            return

        previous_mouse_drag_handler = getattr(line, "mouseDragEvent", None)
        source = ("line", index)
        direction = -1.0 if index == 0 else 1.0

        def mouse_drag(event, previous_handler=previous_mouse_drag_handler):
            modifiers = event.modifiers()
            active = getattr(region, "_qplot_colorbar_alt_range_drag_source", None)
            if (
                    event.button() == QtCore.Qt.MouseButton.LeftButton
                    and (
                        active == source
                        or (
                            modifiers & QtCore.Qt.KeyboardModifier.AltModifier
                            and getattr(line, "movable", True)
                            and getattr(region, "movable", True)
                            )
                        )
                    ):
                self._colorbar_alt_range_drag_event(
                    bar,
                    region,
                    event,
                    source,
                    direction,
                    line,
                    )
                return

            if previous_handler is not None:
                previous_handler(event)

        line.mouseDragEvent = mouse_drag
        line._qplot_colorbar_alt_range_drag_installed = True

    def _colorbar_full_region_rect(self, region):
        """
        Return the full colorbar interaction rectangle in region coordinates.

        """
        try:
            rect = QtCore.QRectF(region.viewRect())
        except (AttributeError, RuntimeError, TypeError):
            return None

        span = getattr(region, "span", (0, 1))
        orientation = getattr(region, "orientation", None)
        if orientation in ("vertical", 0):
            length = rect.height()
            rect.setBottom(rect.top() + length * span[1])
            rect.setTop(rect.top() + length * span[0])
        else:
            length = rect.width()
            rect.setRight(rect.left() + length * span[1])
            rect.setLeft(rect.left() + length * span[0])

        return rect.normalized()

    def _colorbar_drag_visual_rects(self, region, mode) -> tuple[QtCore.QRectF, ...]:
        """
        Return shaded rectangles for colorbar range-slide or outside-scale zones.

        This is a collection of zero, one, or two rectangles, not a fixed record.
        """
        rect = self._colorbar_full_region_rect(region)
        if rect is None:
            return ()

        levels = self._colorbar_region_line_positions(region)
        if levels is None:
            return ()
        low, high = levels

        orientation = getattr(region, "orientation", None)
        if orientation in ("vertical", 0):
            inside = QtCore.QRectF(rect)
            inside.setLeft(low)
            inside.setRight(high)
            outside_low = QtCore.QRectF(
                rect.left(),
                rect.top(),
                low - rect.left(),
                rect.height(),
                )
            outside_high = QtCore.QRectF(
                high,
                rect.top(),
                rect.right() - high,
                rect.height(),
                )
        else:
            inside = QtCore.QRectF(rect)
            inside.setTop(low)
            inside.setBottom(high)
            outside_low = QtCore.QRectF(
                rect.left(),
                rect.top(),
                rect.width(),
                low - rect.top(),
                )
            outside_high = QtCore.QRectF(
                rect.left(),
                high,
                rect.width(),
                rect.bottom() - high,
                )

        if mode == "inside":
            return (inside.normalized(),)

        return tuple(
            outside.normalized()
            for outside in (outside_low, outside_high)
            if outside.width() > 0 and outside.height() > 0
            )

    def _colorbar_region_line_positions(self, region):
        """
        Return sorted colorbar handle positions in region coordinates.

        """
        lines = getattr(region, "lines", None)
        if lines is None or len(lines) != 2:
            return None

        positions = []
        for line in lines:
            value = getattr(line, "value", None)
            if callable(value):
                positions.append(float(value()))
            else:
                position = getattr(line, "position", None)
                if position is None:
                    return None
                positions.append(float(position))

        if not all(np.isfinite(position) for position in positions):
            return None

        return tuple(sorted(positions))

    def _colorbar_alt_range_drag_source_at(self, bar, region, position):
        """
        Return the outside-bar range-scale drag source and direction at a point.

        """
        levels = self._colorbar_region_line_positions(region)
        if levels is None:
            return None, 0.0

        axis_position = self._colorbar_alt_range_drag_axis_position(
            bar,
            position,
            region,
            )
        low, high = levels
        if axis_position < low:
            return ("bar", -1.0), -1.0
        if axis_position > high:
            return ("bar", 1.0), 1.0
        return None, 0.0

    def _colorbar_alt_range_drag_event(
            self,
            bar,
            region,
            event,
            source,
            direction,
            event_item,
            ):
        """
        Expand or contract the color range around its midpoint during Alt-drag.

        """
        event.accept()

        if event.isStart():
            levels = self._colorbar_levels_from_bar(bar)
            if levels is None:
                region._qplot_colorbar_alt_range_drag_active = False
                region._qplot_colorbar_alt_range_drag_source = None
                return

            region._qplot_colorbar_alt_range_drag_active = True
            region._qplot_colorbar_alt_range_drag_source = source
            region._qplot_colorbar_alt_range_drag_levels = levels
            region._qplot_colorbar_alt_range_drag_start_pos = (
                self._colorbar_alt_range_drag_axis_position(
                    bar,
                    event.buttonDownPos(),
                    event_item,
                    )
                )
            region._qplot_colorbar_drag_visual_area = "outside"

        if (
                not getattr(region, "_qplot_colorbar_alt_range_drag_active", False)
                or getattr(region, "_qplot_colorbar_alt_range_drag_source", None) != source
                ):
            return

        start_levels = region._qplot_colorbar_alt_range_drag_levels
        start_pos = region._qplot_colorbar_alt_range_drag_start_pos
        current_pos = self._colorbar_alt_range_drag_axis_position(
            bar,
            event.pos(),
            event_item,
            )
        axis_delta = (current_pos - start_pos) * direction
        self._set_colorbar_alt_range_drag_visual(region, axis_delta)
        levels = self._colorbar_alt_range_drag_levels(
            bar,
            start_levels,
            axis_delta,
            )
        if levels is not None:
            bar.setLevels(levels)
            self._colorbar_interactive_levels_changed(bar)

        if event.isFinish():
            region._qplot_colorbar_alt_range_drag_active = False
            region._qplot_colorbar_alt_range_drag_source = None
            region._qplot_colorbar_drag_visual_area = None
            self._set_colorbar_alt_range_drag_visual(region, 0.0)
            self._colorbar_interactive_levels_finished(bar)

    def _colorbar_alt_range_drag_axis_position(self, bar, position, item=None):
        """
        Return the colorbar-axis coordinate from a region mouse position.

        """
        if item is not None:
            try:
                position = item.mapToParent(position)
            except (AttributeError, RuntimeError):
                # If parent-coordinate mapping is unavailable, continue with the
                # existing local-position fallback.
                pass

        if getattr(bar, "horizontal", False):
            return position.x()

        return position.y()

    def _set_colorbar_alt_range_drag_visual(self, region, axis_delta):
        """
        Move pyqtgraph's range markers apart or together during Alt-drag.

        """
        lines = getattr(region, "lines", None)
        if lines is None or len(lines) != 2:
            return

        axis_delta = min(max(axis_delta, -63.0), 63.0)
        previous_block = getattr(region, "blockLineSignal", False)
        region.blockLineSignal = True
        try:
            lines[0].setPos(63.0 - axis_delta)
            lines[1].setPos(191.0 + axis_delta)
            region.prepareGeometryChange()
        finally:
            region.blockLineSignal = previous_block

    def _colorbar_alt_range_drag_levels(self, bar, start_levels, axis_delta):
        """
        Return levels widened or narrowed symmetrically by an Alt-drag delta.

        """
        low, high = start_levels
        span = high - low
        if not np.isfinite(span) or span <= 0:
            return None

        rounding = getattr(bar, "rounding", 0.0)
        try:
            rounding = float(rounding)
        except (TypeError, ValueError):
            rounding = 0.0
        if not np.isfinite(rounding) or rounding <= 0:
            rounding = 0.0

        drag_units = axis_delta / 64.0
        signed_drag = math.copysign(drag_units * drag_units, drag_units)
        scale = span + 2 * rounding
        center = (low + high) / 2.0
        half_span = span / 2.0 + scale * signed_drag
        min_span = rounding if rounding > 0 else max(abs(span) * 1e-9, 1e-300)
        half_span = max(half_span, min_span / 2.0)

        lo_lim = getattr(bar, "lo_lim", None)
        hi_lim = getattr(bar, "hi_lim", None)
        if lo_lim is not None and np.isfinite(lo_lim):
            half_span = min(half_span, center - lo_lim)
        if hi_lim is not None and np.isfinite(hi_lim):
            half_span = min(half_span, hi_lim - center)
        if half_span <= 0:
            return None

        low = center - half_span
        high = center + half_span

        if rounding > 0:
            low = rounding * round(low / rounding)
            high = rounding * round(high / rounding)

        if lo_lim is not None and np.isfinite(lo_lim):
            low = max(low, lo_lim)
        if hi_lim is not None and np.isfinite(hi_lim):
            high = min(high, hi_lim)
        if not np.isfinite(low) or not np.isfinite(high) or low >= high:
            return None

        return float(low), float(high)

    def _colorbar_levels_from_bar(self, bar):
        """
        Return validated numeric levels from a pyqtgraph colorbar.

        """
        try:
            low, high = bar.levels()
        except (AttributeError, TypeError, ValueError):
            return None

        try:
            low = float(low)
            high = float(high)
        except (TypeError, ValueError):
            return None

        if not np.isfinite(low) or not np.isfinite(high) or low >= high:
            return None

        return low, high

    def _colorbar_interactive_levels_changed(self, bar):
        """
        Mirror interactively adjusted levels into the scale dialog.

        """
        levels = self._colorbar_levels_from_bar(bar)
        if levels is None:
            return

        state = self.__dict__.get("_colour_range_state")
        if state is not None and state.lock:
            target = levels
            if state.lock == "centre":
                changed = [v for v, old in zip(levels, state.limits, strict=True) if v != old]
                if len(changed) == 1:
                    target = (changed[0], changed[0])
            try:
                levels = state.fit(target).limits
            except ValueError:
                levels = state.limits
            with blocked_signals(bar):
                bar.setLevels(levels)
        if self._colorbar_last_levels is not None and not self._accept_colour_precision(levels):
            # Keep the start of the drag as the committed value, including
            # its automatic/manual mode, until the user releases the handle.
            levels = self._colorbar_last_levels
            with blocked_signals(bar):
                bar.setLevels(levels)
        self._sync_colorbar_axis_scaling()
        self._sync_colorbar_level_fields(*levels)

    def _colorbar_interactive_levels_finished(self, bar):
        """
        Persist interactively adjusted colorbar levels as manual scaling.

        """
        state = self.__dict__.get("_colour_range_state")
        if state is not None and state.lock:
            self._colorbar_interactive_levels_changed(bar)
        levels = self._colorbar_levels_from_bar(bar)
        if levels is None or levels == self._colorbar_last_levels:
            return

        self._colorbar_last_levels = levels
        self.retain_colour_limits(levels)
        self._sync_colorbar_level_fields(*levels)

    def _current_colorbar_levels(self):
        """
        Return the currently displayed colorbar levels for menu synchronisation.

        """
        bar = self.__dict__.get("bar")
        if bar is not None:
            return bar.levels()

        manual_levels = self.manual_colour_limits
        if manual_levels is not None:
            return manual_levels

        return self._data_colorbar_levels()

    @property
    def colour_map_name(self) -> str | None:
        """Observe an existing choice without initialising a map for a line plot."""
        return self._colorbar_colormap_name

    def _accept_colour_map(self, name: str) -> bool:
        if name not in self.available_colour_maps():
            return False
        self._colorbar_colormap_name = name
        return True

    def current_colour_map_name(self) -> str:
        """Resolve a drawable choice, keeping the bundled-map fast path."""
        name = self.colour_map_name
        if name is not None and name in self.available_colour_maps(requested=name):
            return name

        name = _config_value(
            self.__dict__.get("config"),
            BAR_COLOUR_KEY,
            FALLBACK_COLOUR_MAP,
        )

        if name not in self.available_colour_maps(requested=name):
            name = self._fallback_colorbar_colormap_name()

        self._colorbar_colormap_name = name
        return name

    def available_colour_maps(self, *, requested: str | None = None) -> tuple[str, ...]:
        """List usable maps independently of picker filters.

        Passing a bundled map requests only its availability, so drawing a
        plot can skip discovering the full catalogue.
        """
        config_obj = self.__dict__.get("config")
        excluded_names = set(_config_value(
            config_obj,
            "user_preference.bar_colour_excluded",
            [],
        ))
        excluded_prefixes = tuple(_config_value(
            config_obj,
            "user_preference.bar_colour_excluded_prefixes",
            [],
        ))

        available = []
        for name in _colorbar_colormaps(requested=requested):
            if name in _DEFAULT_HIDDEN_COLORBAR_NAMES:
                continue
            if name.startswith(_DEFAULT_HIDDEN_COLORBAR_PREFIXES):
                continue
            if name.endswith(_DEFAULT_HIDDEN_COLORBAR_SUFFIXES):
                continue
            if name in excluded_names:
                continue
            if excluded_prefixes and name.startswith(excluded_prefixes):
                continue

            available.append(name)

        return tuple(available)

    def _fallback_colorbar_colormap_name(self) -> str:
        """
        Choose a usable map when the saved preference is filtered out.

        """
        available_colormaps = self.available_colour_maps()
        if not available_colormaps or FALLBACK_COLOUR_MAP in available_colormaps:
            return FALLBACK_COLOUR_MAP
        return available_colormaps[0]

    def _colorbar_colormap(self, name=None):
        """
        Return a pyqtgraph color map or built-in map name for the colorbar.

        """
        if name is None:
            name = self.current_colour_map_name()

        return _colorbar_colormap_for_name(name)

###############################################################################
# Subplot control
