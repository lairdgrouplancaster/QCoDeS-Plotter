"""Shared trace and heatmap ownership for plots containing both data types."""

from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pyqtgraph as pg
from PyQt6 import QtGui, sip

from qplot.diagnostics import log_exception

from ._dataset_handle import DatasetKey
from ._mixed_appearance import PlotAppearanceDialog
from ._plot1d_traces import Plot1DTraceMixin, TraceStyle
from ._plot2d_colorbar import Plot2DColorbarMixin
from ._plot2d_layers import HeatmapStyle, Plot2DLayerMixin
from ._plot_appearance import PlotAppearance, PlotEntry, install_registry_order
from ._plot_axes import AXIS_SPECS, axis_pair
from ._plot_data_viewbox import PlotDataViewBox, coordinate_viewbox
from ._plot_drop_axes import (
    heatmap_colour_source,
    plot_axis_entries,
    window_display_unit,
)
from ._plot_host import PlotHost
from ._plot_source_promotion import plan_removal
from ._plot_transform_labels import AxisQuantity

if TYPE_CHECKING:
    from ._axis_edit_session import AxisEditSession
    from ._plot_axis_scaling import PlotAxisScalingMixin

    class _MixedPlotBase(PlotAxisScalingMixin):
        operation_kind: str

        def _init_native_transform_labels(self) -> None: ...

else:
    class _MixedPlotBase(PlotHost):
        pass


def _restored_order[Key](saved: Sequence[Key], current: Collection[Key]) -> tuple[Key, ...]:
    """Keep surviving entries in opening order, then any later additions."""
    remaining = set(current)
    previous = set(saved)
    return tuple(key for key in saved if key in remaining) + tuple(key for key in current if key not in previous)


class MixedPlotMixin(Plot1DTraceMixin, Plot2DLayerMixin, Plot2DColorbarMixin, _MixedPlotBase):
    _appearance_preview_hidden: bool = False
    _appearance_closing: bool = False
    _plot_item_order: tuple[PlotEntry, ...] = ()
    _plot_appearance_dialog: PlotAppearanceDialog | None = None

    def _init_native_transform_labels(self):
        self.plot.average_units = self._average_units
        self.plot.average_quantity = lambda trace: self._trace_axis_parameter(trace, "y").qplot_quantity
        self.plot.averageChanged.connect(self.sync_plot_item_order)
        self.plot.sourceVisibilityChanged.connect(self._sync_trace_axis_labels)
        super()._init_native_transform_labels()

    def initMenu(self):
        self._ensure_colorbar_scale_action()
        self._open_plot_settings_page = self.open_plot_appearance_dialog
        self.appearance_action = QtGui.QAction("Plot settings…", self)
        self.appearance_action.triggered.connect(lambda _checked: self.open_plot_appearance_dialog())
        super().initMenu()

    @property
    def appearance_session(self) -> "AxisEditSession | None":
        dialog = self._plot_appearance_dialog
        return dialog.axis_edits if dialog is not None else None

    @property
    def appearance_available(self) -> bool:
        """A preview can outlive both its source and the source's native widgets."""
        return not sip.isdeleted(self) and not self._appearance_closing

    def bind_appearance_dialog(self, dialog: PlotAppearanceDialog | None) -> None:
        if dialog is None:
            if self._axis_scale_dialog is self._plot_appearance_dialog:
                self._axis_scale_dialog = None
            if self.colorbar_scale_dialog is self._plot_appearance_dialog:
                self.colorbar_scale_dialog = None
        self._plot_appearance_dialog = dialog
        self._trace_appearance_dialog = dialog
        self._heatmap_appearance_dialog = dialog

    def suspend_appearance(self) -> None:
        """Move the editor to a temporary volume without releasing its source."""
        self._appearance_preview_hidden = True
        self.hide()

    def finish_preview(self, *, restore: bool) -> None:
        if not self._appearance_preview_hidden:
            return
        self._appearance_preview_hidden = False
        if restore:
            self.__dict__.pop("_preview_drop_replacement", None)
            self.show()

    def open_plot_appearance_dialog(self, key=None, *, kind=None, page="Datasets"):
        dialog = self._plot_appearance_dialog
        if dialog is None:
            if "heatmaps" not in self.__dict__:
                self._init_heatmap_layers()
            dialog = PlotAppearanceDialog(self)
            self.bind_appearance_dialog(dialog)
        self.get_mergables.emit()
        dialog.refresh_rows()
        if key is not None:
            if kind == "heatmap":
                dialog.select_heatmap(key)
            else:
                dialog.select_trace(key)
        dialog.show_page(page)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def open_trace_appearance_dialog(self, trace_key=None):
        self.open_plot_appearance_dialog(trace_key, kind="trace")

    def open_heatmap_appearance_dialog(self, heatmap_key=None):
        self.open_plot_appearance_dialog(heatmap_key, kind="heatmap")

    def add_line(self, label, trace_key=None, *, axis_plan=None):
        super().add_line(label, trace_key, axis_plan=axis_plan)
        self.sync_plot_item_order()
        dialog = self._plot_appearance_dialog
        if dialog is not None:
            dialog.refresh_rows()

    @property
    def plot_item_order(self) -> tuple[PlotEntry, ...]:
        """Front to back, independent of the renderer type."""
        return self._plot_item_order

    def is_primary(self, kind: str, key: Any) -> bool:
        if kind == "trace":
            line = self.__dict__.get("line")
            return line is not None and self.lines.get(key) is line
        return self.__dict__.get("heatmaps", {}).get(key) is self

    def plot_source(self, kind: str, key: Any) -> Any:
        if self.is_primary(kind, key):
            return self
        return (self.lines if kind == "trace" else self.heatmaps)[key].from_win

    def plot_item_identity(self, entry: PlotEntry) -> PlotEntry:
        """A primary can become an overlay. Keep the source key including any cut ID."""
        return entry[0], self._window_trace_key(self.plot_source(*entry))

    def detach_secondary_sources(self, matches: Callable[[DatasetKey], bool]) -> None:
        """Release matching overlays before the main window evicts their handles."""
        self.sync_plot_item_order()
        for entry in self.plot_item_order:
            # An earlier removal can rebuild the registries through a signal.
            if entry not in self.plot_item_order or self.is_primary(*entry):
                continue
            source = self.plot_source(*entry)
            if matches(source.dataset_key):
                try:
                    self.remove_plot_items([entry])
                except Exception as error:
                    log_exception("Replaced database secondary-plot cleanup failed", error, __name__)

    def remove_line(self, label, trace_key=None):
        key = trace_key if trace_key is not None else label
        line = self.__dict__.get("lines", {}).get(key)
        if self.is_primary("trace", key):
            self.remove_plot_items([("trace", key)])
            return
        if line is not None:
            self._restore_data_coordinate_parent(line)
        super().remove_line(label, trace_key)
        self.sync_plot_item_order()
        self._sync_mixed_axis_labels()

    def remove_heatmap(self, label="", trace_key=None):
        key = trace_key
        if key is None and label == self.__dict__.get("label"):
            key = self.__dict__.get("_primary_heatmap_key")
        if self.is_primary("heatmap", key):
            return self.remove_plot_items([("heatmap", key)]) is not self
        return super().remove_heatmap(label, trace_key)

    def remove_plot_items(self, selected: Sequence[PlotEntry]) -> Any:
        self.sync_plot_item_order()
        plan = plan_removal(self, selected)
        if plan.error:
            self.show_status(plan.error, 5000)
            return self
        if plan.replacement is not None:
            return self.__dict__["_plot_source_replacement_request"](selected)
        for kind, key in dict.fromkeys(selected):
            if kind == "trace":
                self.remove_line(self._trace_display_label(key, self.lines[key]), key)
            else:
                self.remove_heatmap(trace_key=key)
        return self

    def plot_item_removal_error(self, selected: Collection[PlotEntry]) -> str | None:
        return plan_removal(self, selected).error

    def capture_appearance(self) -> PlotAppearance:
        return replace(
            super().capture_appearance(), order=self.plot_item_order,
            heatmaps=tuple((key, self.heatmap_style(key)) for key in self.heatmap_keys),
            colour=self._current_colorbar_colormap_name(),
            colour_scale=self._capture_colour_range_settings() if "colorbar_range_entry" in self.__dict__ else None,
        )

    def restore_appearance(self, saved: PlotAppearance) -> bool:
        if not super().restore_appearance(saved):
            return False
        # AxisEditSession restores linked views after assignments. Fitting
        # now would reset ranges in plots linked to the original sides.
        for key, style in saved.heatmaps:
            if key in self.heatmaps:
                self.set_heatmap_style(key, style, auto_range=False)
        if saved.colour is not None:
            self.setColorbarColorMap(saved.colour)
        if saved.colour_scale is not None:
            self._restore_colour_range_settings(saved.colour_scale)
        # New overlays draw at the front but append to their registry. Keep
        # the original axis/colour label priority independent of the Z order.
        self._install_plot_order(
            _restored_order(saved.order, self.plot_item_order),
            _restored_order([key for key, _ in saved.traces], self.lines),
            _restored_order([key for key, _ in saved.heatmaps], self.heatmap_keys),
        )
        return True

    def dataset_style(self, kind: str, key: Any) -> TraceStyle | HeatmapStyle:
        return self.trace_style(key) if kind == "trace" else self.heatmap_style(key)

    def set_dataset_property(self, kind: str, key: Any, name: str, value: Any) -> None:
        if kind == "trace":
            style = self.trace_style(key)
            if name in ("x_axis", "y_axis") and getattr(style, name) != value:
                # A later swap can overwrite the side vacated by the last trace.
                self._remember_axis_edit(self._axis_scale_normalise_axis(getattr(style, name)))
            self.set_trace_style(key, replace(style, **{name: value}))
        else:
            self.set_heatmap_style(key, replace(self.heatmap_style(key), **{name: value}))

    def set_plot_item_order(self, entries: Sequence[PlotEntry]) -> None:
        """Commit both projections before any dependent controls can observe them."""
        order = self._validated_order(entries)
        self._install_plot_order(
            order,
            [key for kind, key in order if kind == "trace"],
            [key for kind, key in order if kind == "heatmap"],
        )

    def _validated_order(self, entries: Sequence[PlotEntry]) -> tuple[PlotEntry, ...]:
        order = tuple(entries)
        if len(order) != len(self.plot_item_order) or set(order) != set(self.plot_item_order):
            raise ValueError("The order must include each dataset exactly once.")
        return order

    def _install_plot_order(
        self, order: tuple[PlotEntry, ...], traces: Sequence[Any], heatmaps: Sequence[Any],
    ) -> None:
        install_registry_order(self.lines, traces)
        if "heatmaps" in self.__dict__:
            install_registry_order(self.heatmaps, heatmaps)
        self._apply_drawing_order(order)

    def restore_drawing_order(self, entries: Sequence[PlotEntry]) -> None:
        """Retain the rebuilt sources' axis and colour priority during promotion."""
        self._apply_drawing_order(self._validated_order(entries))

    def _apply_drawing_order(self, order: tuple[PlotEntry, ...]) -> None:
        self._plot_item_order = order
        self.sync_plot_item_order()
        self._sync_mixed_axis_labels()
        self._sync_heatmap_colorbar_items()

    def set_trace_order(self, keys: Sequence[Any]) -> None:
        self._set_kind_order("trace", keys)

    def set_heatmap_order(self, keys: Sequence[Any]) -> None:
        self._set_kind_order("heatmap", keys)

    def _set_kind_order(self, kind: str, keys: Sequence[Any]) -> None:
        """A standalone editor can move only the rows of its own kind."""
        entries = list(self.plot_item_order)
        rows = [index for index, entry in enumerate(entries) if entry[0] == kind]
        for row, key in zip(rows, keys, strict=True):
            entries[row] = entries[row][0], key
        self.set_plot_item_order(entries)

    def sync_trace_order(self) -> None:
        self.sync_plot_item_order()

    def _add_plot_overlay(self, item, viewbox=None):
        if viewbox is None:
            viewbox = self._marquee_viewbox()
        super()._add_plot_overlay(item, coordinate_viewbox(viewbox))

    def sync_plot_item_order(self) -> None:
        lines = self.__dict__.get("lines", {})
        heatmaps = self.__dict__.get("heatmaps", {})
        existing: list[PlotEntry] = [("trace", key) for key in lines]
        existing.extend(("heatmap", key) for key in heatmaps)
        previous = set(self.plot_item_order)
        current = set(existing)
        if previous != current:
            added = [entry for entry in reversed(existing) if entry not in previous]
            retained = [entry for entry in self.plot_item_order if entry in current]
            self._plot_item_order = (*added, *retained)
        renderers: dict[PlotEntry, tuple[Any, list[Any]]] = {}
        for index, (kind, key) in enumerate(self.plot_item_order):
            z = len(self.plot_item_order) - index - 1
            if kind == "trace":
                line = lines[key]
                style = self._set_trace_z(key, line, z)
                if "vb" in self.__dict__ and line is not None:
                    renderers[(kind, key)] = (self._trace_axis_viewbox(style), [line])
            else:
                layer = heatmaps[key]
                items = self._heatmap_render_items(layer)
                for item in items:
                    item.setZValue(z)
                renderers[(kind, key)] = (self._heatmap_axis_viewbox(layer), items)
        self._sync_data_drawing_layers(renderers)
        self._update_plot_annotation()

    def _sync_data_drawing_layers(self, renderers):
        layers = self.__dict__.get("_plot_data_viewboxes", {})
        if not layers and not renderers:
            return
        # Coordinate owners can sit behind an opaque map. Give generated
        # curves the foremost drawing layers without adding editable rows.
        averages = {
            ("average", key): (coordinate_viewbox(curve.getViewBox()), [curve])
            for key, (_, curve) in self.plot.avgCurves.items() if curve.isVisible()
        }
        renderers = averages | renderers
        # A single axis pair already has a common graphics parent. Allocate
        # drawing layers only when independent axis pairs need to interleave.
        if not layers and len({owner for owner, _items in renderers.values()}) < 2:
            return
        self._plot_data_viewboxes = layers
        for entry in list(layers):
            if entry not in renderers or layers[entry].coordinate_owner is not renderers[entry][0]:
                layer = layers.pop(entry)
                # Axis reassignment may already have moved these items. Keep
                # any remaining renderers alive while replacing their layer.
                for item in list(layer.childGroup.childItems()):
                    item.setParentItem(layer.coordinate_owner.childGroup)
                layer.detach()
        count = len(renderers)
        for index, (entry, (owner, items)) in enumerate(renderers.items()):
            layer = layers.get(entry)
            if layer is None:
                layer = layers[entry] = PlotDataViewBox(self.vb, owner)
            layer.sync_view()
            # Negative Z keeps cursor/marquee decorations in the primary
            # childGroup above every data layer, regardless of item count.
            layer.setZValue(-1 + (count - index) / (count + 1))
            for item in items:
                if item.parentItem() is not layer.childGroup:
                    item.setParentItem(layer.childGroup)

    @staticmethod
    def _restore_data_coordinate_parent(item):
        get_viewbox = getattr(item, "getViewBox", None)
        current = get_viewbox() if callable(get_viewbox) else None
        if isinstance(current, PlotDataViewBox):
            item.setParentItem(current.coordinate_owner.childGroup)

    def _move_trace_to_axis_viewbox(self, line, target):
        current = line.getViewBox()
        if coordinate_viewbox(current) is target:
            return
        self._restore_data_coordinate_parent(line)
        super()._move_trace_to_axis_viewbox(line, target)

    def _move_heatmap_item_to_viewbox(self, item, target):
        get_viewbox = getattr(item, "getViewBox", None)
        current = get_viewbox() if callable(get_viewbox) else None
        if coordinate_viewbox(current) is target:
            return
        self._restore_data_coordinate_parent(item)
        super()._move_heatmap_item_to_viewbox(item, target)

    def _remove_heatmap_render_item(self, item):
        self._restore_data_coordinate_parent(item)
        super()._remove_heatmap_render_item(item)

    def _init_heatmap_layers(self):
        super()._init_heatmap_layers()
        self.sync_plot_item_order()

    def _sync_heatmap_layer_order(self):
        self.sync_plot_item_order()
        self._ensure_colorbar_scale_action()

    def _sync_colour_visibility(self) -> None:
        if "bar" in self.__dict__ and self.bar is not None:
            if any(self.heatmap_contributes(self.heatmaps[key]) for key in self.heatmap_keys):
                self.bar.show()
            else:
                self.bar.hide()

    def _set_layer_visibility(self, layer, visible):
        super()._set_layer_visibility(layer, visible)
        self._sync_colour_visibility()
        self._sync_colorbar_axis_scaling()
        self._sync_mixed_axis_labels()

    def _set_layer_opacity(self, layer, opacity):
        before = self.heatmap_contributes(layer)
        super()._set_layer_opacity(layer, opacity)
        if before != self.heatmap_contributes(layer):
            self._sync_heatmap_colorbar_items(rescale=True)
            self._sync_colorbar_axis_scaling()
        self._sync_mixed_axis_labels()

    def can_swap_plot_axes(self):
        mixin = Plot1DTraceMixin if self.operation_kind == "plot1d" else Plot2DLayerMixin
        return mixin.can_swap_plot_axes(self)

    def plot_axes_swapped(self):
        mixin = Plot1DTraceMixin if self.operation_kind == "plot1d" else Plot2DLayerMixin
        return mixin.plot_axes_swapped(self)

    def set_plot_axes_swapped(self, swapped):
        mixin = Plot1DTraceMixin if self.operation_kind == "plot1d" else Plot2DLayerMixin
        if not self.can_swap_plot_axes() or self.plot_axes_swapped() == swapped:
            return mixin.set_plot_axes_swapped(self, swapped)
        with self._transposing_axis_scales():
            result = mixin.set_plot_axes_swapped(self, swapped)
            if self.operation_kind == "plot1d":
                self._transpose_heatmap_axis_assignments()
            else:
                self._transpose_trace_axis_assignments()
            self.refresh_secondary_lines()
            self.refresh_secondary_heatmaps()
        return result

    def _sync_mixed_axis_labels(self):
        self._update_plot_annotation()
        plot = self.__dict__.get("plot")
        if plot is None:
            return
        if self.operation_kind == "plot1d" and not self.__dict__.get("heatmaps"):
            super()._sync_trace_axis_labels()
            self._sync_unused_plot_axes()
            self._refresh_appearance_axis_warnings()
            return
        parameters: dict[str, list[AxisQuantity]] = {}
        for side, _identity, parameter in plot_axis_entries(self, visible_only=True):
            parameters.setdefault(side, []).append(AxisQuantity.from_parameter(parameter))
        for spec in AXIS_SPECS:
            side = spec.assignment_side
            parameter = AxisQuantity.shared(parameters.get(side, []), combine_labels=True)
            axis = plot.getAxis(side.lower())
            axis.setStyle(showValues=side in parameters)
            label = getattr(parameter, "label", None) or getattr(parameter, "name", "")
            axis.setLabel(text=str(label), units=str(getattr(parameter, "unit", "") or ""))
        self._sync_unused_plot_axes()
        sync_choices = getattr(self, "_sync_axis_scale_choices", None)
        if callable(sync_choices):
            sync_choices()
        self._refresh_appearance_axis_warnings()

    def _sync_unused_plot_axes(self):
        """Keep unassigned axes linked to the opposite assigned coordinate range."""
        plot = self.__dict__.get("plot")
        primary = self.__dict__.get("vb")
        if plot is None or primary is None:
            return
        occupied = {side for side, _identity, _parameter in plot_axis_entries(self)}
        for spec in AXIS_SPECS:
            side = spec.assignment_side
            axis = plot.getAxis(spec.side)
            owner = self._axis_scale_viewbox(spec.name if side in occupied else spec.opposite)
            if axis.linkedView() is not owner:
                axis.linkToView(owner)
                axis.linkedViewChanged(owner)
            axis.setStyle(showValues=side in occupied)
            if side not in occupied:
                axis.setLabel(text="", units="")

    def _refresh_appearance_axis_warnings(self):
        dialog = self._plot_appearance_dialog
        if dialog is not None:
            dialog.refresh_axis_warnings()

    def _sync_trace_axis_labels(self):
        self._sync_mixed_axis_labels()

    def _sync_heatmap_axis_visibility(self):
        self._sync_mixed_axis_labels()

    def _sync_vertical_axis_visibility(self, side):
        if self.operation_kind == "plot1d" and not self.__dict__.get("heatmaps"):
            super()._sync_vertical_axis_visibility(side)
            self._sync_unused_plot_axes()
        else:
            self._sync_mixed_axis_labels()

    def _sync_top_axis_visibility(self):
        if self.operation_kind == "plot1d" and not self.__dict__.get("heatmaps"):
            super()._sync_top_axis_visibility()
            self._sync_unused_plot_axes()
        else:
            self._sync_mixed_axis_labels()

    def _apply_trace_style(self, label, line):
        displayed = isinstance(line, pg.PlotDataItem)
        current_view = line.getViewBox() if displayed else None
        visible = line.isVisible() if displayed else False
        super()._apply_trace_style(label, line)
        if displayed and (current_view is not line.getViewBox() or visible != line.isVisible()):
            self.refresh_auto_ranges()
        self.sync_plot_item_order()

    def _set_layer_axes(self, layer, x_axis, y_axis, *, auto_range=True):
        previous = self._heatmap_axis_sides(layer)
        if auto_range and previous != (x_axis, y_axis):
            # Moving a layer fits both destination axes, even if only one
            # side changed. A native fit also propagates to linked plots.
            for side in {*previous, x_axis, y_axis}:
                axis = self._axis_scale_normalise_axis(side)
                if self.uses_axis(axis):
                    self._remember_axis_edit(axis)
            x = self._axis_scale_normalise_axis(x_axis)
            y = self._axis_scale_normalise_axis(y_axis)
            with self._preview_linked_axis(x), self._preview_linked_axis(y):
                super()._set_layer_axes(layer, x_axis, y_axis)
        else:
            super()._set_layer_axes(layer, x_axis, y_axis, auto_range=auto_range)

    def _apply_heatmap_axis_assignment(self, layer, *, auto_range=True):
        super()._apply_heatmap_axis_assignment(layer, auto_range=auto_range)
        for axis in axis_pair(*self._heatmap_axis_sides(layer)):
            # Heatmap geometry uses physical coordinates. A shared axis must
            # stay linear, including when a heatmap is added to a log plot.
            if self._axis_scale_log_mode(axis):
                self._remember_axis_edit(axis)
                self._axis_scale_log_toggled(axis, False)
        self.sync_plot_item_order()

    def inherit_plot_display(self, source: "MixedPlotMixin") -> None:
        if source.colour_map_name is not None:
            self.setColorbarColorMap(source.colour_map_name)
        self.inherit_plot_axes(source)
        # Preserve shared controls while leaving volume-specific scope alone.
        colour = source.shared_colour_range()
        if colour is not None and "colorbar_range_entry" in self.__dict__:
            self.restore_shared_colour_range(colour)
        self._sync_heatmap_colorbar_items(rescale=True)

    def _colorbar_display_parameter(self):
        primary = self.__dict__.get("display_param", self.__dict__.get("param"))
        if not self.heatmap_keys and self.operation_kind == "plot2d":
            # The primary colour bar is formatted before layer registration.
            return primary
        quantities = []
        for key in self.heatmap_keys:
            layer = self.heatmaps[key]
            if not self.heatmap_contributes(layer):
                continue
            if layer is self:
                quantities.append(AxisQuantity.from_parameter(primary))
            else:
                quantities.append(layer.csv_metadata.quantity)
        return AxisQuantity.shared(quantities, combine_labels=True)

    def _sync_heatmap_colorbar_items(self, *, rescale=False):
        line_host = self.operation_kind == "plot1d"
        if line_host:
            layers = self.__dict__.get("heatmaps", {})
            if not layers:
                self._update_plot_annotation()
                bar = self.__dict__.get("bar")
                if bar is not None:
                    bar.hide()
                return
            # This window has no heatmap of its own. When the first source's
            # colour unit changes, its peers must recheck the shared scale.
            unit = window_display_unit(heatmap_colour_source(self))
            if unit != self.__dict__.get("_shared_heatmap_unit"):
                self._shared_heatmap_unit = unit
                # A change of reference can restore or clear entire layers.
                # Fit the resulting union, unless manual levels take priority.
                rescale = True
                for layer in layers.values():
                    layer.refresh(sync_colorbar=False)
        self._update_plot_annotation()
        if "bar" not in self.__dict__ and self._data_colorbar_levels() is not None:
            if line_host:
                self._colorbar_manual_levels = None
                self._init_colorbar_scale_controls()
                # The first heatmap can create these controls after Plot
                # settings opened. Cancel must also undo their preview edits.
                dialog = self._plot_appearance_dialog
                if dialog is not None:
                    dialog.capture_initial_colour_scale(self, self._capture_colour_range_settings())
            items = self._heatmap_colorbar_items()
            self.bar = self._add_heatmap_colorbar(items, self._data_colorbar_rounding())
            self._heatmap_colorbar_item_ids = tuple(id(item) for item in items)
            self._set_colorbar_tick_formatter()
            if line_host:
                for key, line in self.__dict__.get("lines", {}).items():
                    self._apply_trace_style(key, line)
            self.config.theme.style_plotItem(self)
            self.apply_axis_major_tick_count_preference()
            rescale = True
        self._sync_colour_visibility()
        super()._sync_heatmap_colorbar_items(rescale=rescale)
        self._refresh_appearance_axis_warnings()

    def _reset_heatmap_hover(self):
        # A line-primary plot has no heatmap hover/cut decorations.
        pass

    def _set_sweep_lines_visible(self, visible):
        pass

    def closeEvent(self, event: Any):
        self.close_secondary_heatmaps()
        super().closeEvent(event)
        for layer in self.__dict__.get("_plot_data_viewboxes", {}).values():
            for item in list(layer.childGroup.childItems()):
                item.setParentItem(layer.coordinate_owner.childGroup)
            layer.detach()
        self._plot_data_viewboxes = {}
