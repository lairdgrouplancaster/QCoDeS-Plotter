from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from typing import Any

import numpy as np
import numpy.typing as npt
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from qplot.datahandling.complex_data import quantity_of
from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.tools.heatmap_geometry import (
    DEFAULT_SINGLETON_SPANS,
    NO_SPATIAL_EDGES,
    AxisGeometry,
    HeatmapGeometry,
    SpatialEdges,
    canonicalize_heatmap_data,
)
from qplot.tools.heatmap_resolution import (
    FULL_HEATMAP_POINTS_KEY,
    GridSize,
    HeatmapResolutionReport,
    explicit_resolution,
    resolution_report,
    source_grid_size,
    supports_viewport,
)
from qplot.tools.plot_result import PlotLoadResult

from ._commands import command_spec, create_action
from ._display_precision import (
    HEATMAP_DISPLAY_RANGE_MESSAGE,
    HEATMAP_PRECISION_MESSAGE,
    colour_loses_distinctions,
    heatmap_display_range_is_finite,
)
from ._heatmap_image import HeatmapImage, HeatmapMesh
from ._heatmap_resolution_state import HeatmapResolutionState
from ._heatmap_resolution_ui import HeatmapResolutionUi
from ._heatmap_viewport import (
    AxisRanges,
    HeatmapOverview,
    HeatmapViewportController,
    HeatmapViewportState,
)
from ._heatmap_viewport_ui import HeatmapViewportUi
from ._mixed_plots import MixedPlotMixin
from ._plot1d_snap import Plot1DSnapMixin
from ._plot2d_sweeps import Plot2DSweepMixin
from ._plot_axes import displayed_axis_names
from ._plot_axis_scaling import _install_flush_axis_draw_specs
from ._plot_data_viewbox import LinkedViewBox
from ._plot_marquee import _snapped_span
from ._plot_publication import RefreshPublication
from ._plot_refresh_controller import PlotRefreshRequest
from ._plotWin import plotWidget
from ._signal_blocking import blocked_signals


class plot2d(
        Plot1DSnapMixin,
        Plot2DSweepMixin,
        MixedPlotMixin,
        plotWidget,
        ):
    """
    Plot window for 2d and higher plots, aka Heatmaps.
    Inherits and wraps several functions from qplot.windows._plotWin.plotWidget.
    PlotWidget handles majority of set up, recommend to view first.
    
    Key functions to see in plot2d:
        initFrame
        refreshPlot
        
    """
    operation_kind = "plot2d"
    _cut_commands: tuple[tuple[str, str], ...] = (
        ("heatmap.horizontal_cut", "h"),
        ("heatmap.vertical_cut", "v"),
    )
    _uses_heatmap_viewport = True
    _heatmap_color_range_rejected = False
    _plot_control_layout_restore: dict[str, Any] | None = None
    _initial_load_message = "Heatmap ready; loading data..."
    get_mergables = QtCore.pyqtSignal()
    open_subplot = QtCore.pyqtSignal([object, object, tuple])
    sweep_moved = QtCore.pyqtSignal([int, float])
    close_sweeps_requested = QtCore.pyqtSignal([object, object])
    remove_dataset = QtCore.pyqtSignal([object])
    
    def __init__(
            self,
            *args: Any,
            **kargs: Any,
            ) -> None:
        super().__init__(*args, **kargs)
        self.sweep_lines: dict[int, Any] = {}
        self.active_sweep_line_id = None
        self.__dict__["_colorbar_manual_levels"] = None

        
    @QtCore.pyqtSlot(object)
    def mouseMoved(self, pos):
        """Use snap-to-trace readout before the base plot's free cursor."""
        super().mouseMoved(pos)


    def _displayed_axes(self) -> dict[str, str]:
        return displayed_axis_names(self, self._axis_selection)

    def _prepare_heatmap_swap(self) -> bool:
        previous = self._axis_selection
        return not self._axis_change_blocked_by_apply(swap_grid={"x": previous["y"], "y": previous["x"]})

    def set_plot_axes_swapped(self, swapped: bool) -> bool:
        if (self.can_swap_plot_axes() and self.plot_axes_swapped() != swapped
                and not self._prepare_heatmap_swap()):
            return False
        return super().set_plot_axes_swapped(swapped)

    @QtCore.pyqtSlot()
    def change_axis(self, key: str) -> None:
        """Keep heatmap cut rotation coupled to the axis change."""
        if self.axis_options["x"] == self.axis_options["y"] and not self._prepare_heatmap_swap():
            with blocked_signals(self.axis_dropdown[key]):
                self.axis_dropdown[key].setCurrentText(self._axis_selection[key])
            return
        super().change_axis(key)


    def initAxes(self) -> None:
        """Keep axis-selection state; expose swaps through Appearance."""
        super().initAxes()
        self.axes_dock.toggleViewAction().setVisible(False)


    def initFrame(self) -> None:
        """
        Create heatmap renderers and controls before the initial data read.

        """
        self.vb.set_shift_pan_axis_constraint(True)
        self._viewport_controller()
        self._resolution_state()
        self._connect_heatmap_range_controls()
        self._install_plot_control_view_range_preserver()

        for side in ("left", "right", "top", "bottom"):
            _install_flush_axis_draw_specs(self.plot.getAxis(side))

        self.image = HeatmapImage()
        self.image.hide()
        self.image.setZValue(0) # Like *Send to back*
        self.heatmap_mesh = HeatmapMesh()
        self.heatmap_mesh.setZValue(0)
        self.heatmap_mesh.hide()

        self.plot.addItem(self.image)
        self.plot.addItem(self.heatmap_mesh)
        self.hover_pixel_outline = qtw.QGraphicsRectItem()
        self.hover_pixel_outline.setPen(
            pg.mkPen((255, 255, 255, 190), width=1.5, cosmetic=True)
        )
        self.hover_pixel_outline.setBrush(QtGui.QBrush(QtCore.Qt.BrushStyle.NoBrush))
        self.hover_pixel_outline.setZValue(10)
        self.hover_pixel_outline.hide()
        self._add_plot_overlay(self.hover_pixel_outline)
        self._init_heatmap_layers()

    def can_reload_viewport(self) -> bool:
        """A deferred zoom must not restart a plot while it awaits a retry."""
        return self._can_process_refresh() and self._refresh_controller().allows_refresh(automatic=True)

    def _viewport_controller(self) -> HeatmapViewportController:
        controller = self.__dict__.get("_heatmap_viewport_controller")
        if controller is None:
            ui = HeatmapViewportUi(self)
            self.__dict__["_heatmap_viewport_ui"] = ui
            controller = self.__dict__["_heatmap_viewport_controller"] = HeatmapViewportController(ui)
        return controller

    @property
    def _viewport_state(self) -> HeatmapViewportState:
        controller = self.__dict__.get("_heatmap_viewport_controller")
        return controller.accepted if controller is not None else HeatmapViewportState()

    @property
    def _large_heatmap_sql_mode(self) -> bool:
        return self._viewport_state.enabled

    @property
    def _heatmap_full_axis_ranges(self) -> dict[str, tuple[float, float]] | None:
        ranges = self._viewport_state.full
        return ranges.as_dict() if ranges is not None else None

    @property
    def _heatmap_full_view_ranges(self) -> dict[str, tuple[float, float]] | None:
        ranges = self._viewport_state.full_view
        return ranges.as_dict() if ranges is not None else None

    @property
    def _heatmap_last_view_ranges(self) -> dict[str, tuple[float, float]] | None:
        ranges = self._viewport_state.displayed
        return ranges.as_dict() if ranges is not None else None

    @property
    def _heatmap_view_reload_timer(self) -> QtCore.QTimer:
        return self.__dict__["_heatmap_viewport_ui"].timer

    def _reset_refresh_views(self) -> None:
        controller = self.__dict__.get("_heatmap_viewport_controller")
        if self._refresh_publication is not None:
            # Cancelling an in-flight publication will restore the old image.
            # Retain its accepted extent and resolution until it is retired.
            if controller is not None:
                controller.cancel_pending()
            return
        if controller is not None:
            controller.reset()
        state = self.__dict__.get("_heatmap_resolution_state")
        if state is not None:
            state.reset()
            self._sync_heatmap_resolution_warning()

    def _connect_heatmap_range_controls(self) -> None:
        self.plot.sigRangeChangedManually.connect(self._heatmap_view_navigated)
        self.vb.linked_range_changed.connect(self._heatmap_view_navigated)
        self.vb.autoRange_triggered.connect(self._zoom_large_heatmap_to_all)
        self.plot.autoBtn.clicked.connect(
            lambda _button: self._zoom_large_heatmap_to_all()
            )

    def _new_axis_view(self) -> LinkedViewBox:
        view = super()._new_axis_view()
        # Overlay range changes already schedule their own reload. Only a
        # navigation, not the resize itself, supersedes the layout restore.
        view.sigRangeChangedManually.connect(self._discard_layout_restore)
        view.linked_range_changed.connect(self._discard_layout_restore)
        return view


    def _plot_layout_controls(self) -> tuple[Any, ...]:
        """Return controls whose visibility changes resize the plot canvas."""

        return tuple(
            control
            for name in (
                "axes_dock",
                "oper_dock",
                "toolbarCo_ord",
                )
            if (control := self.__dict__.get(name)) is not None
            )


    def _install_plot_control_view_range_preserver(self) -> None:
        """Watch every dock and toolbar that can resize the heatmap canvas."""

        installed = self.__dict__.setdefault(
            "_plot_control_view_range_filters",
            set(),
            )
        for control in self._plot_layout_controls():
            control_id = id(control)
            if control_id in installed:
                continue
            control.installEventFilter(self)
            installed.add(control_id)


    def _preserve_heatmap_view_range_after_control_layout(self) -> None:
        """Restore a loaded heatmap's viewport after controls are relaid out."""

        worker = getattr(self, "worker", None)
        if worker is None or getattr(worker, "running", False):
            # Never restore a pre-refresh range over a newly published heatmap.
            return
        try:
            if not self._has_plottable_heatmap_data():
                return
        except (AttributeError, TypeError, ValueError):
            return

        try:
            viewbox = self._primary_heatmap_viewbox()
            publication_generation = getattr(self, "_qplot_publication_generation", 0)
            pending = self.__dict__.get("_plot_control_layout_restore")
            if (
                    isinstance(pending, dict)
                    and pending.get("viewbox") is viewbox
                    and pending.get("worker") is worker
                    and pending.get("publication_generation")
                    == publication_generation
                    ):
                saved_range = pending["view_range"]
            else:
                # A completed render can still have its initial auto-range
                # queued for the next paint. Do not preserve the empty viewport
                # over that newly loaded data when a control becomes visible.
                if getattr(viewbox, "_autoRangeNeedsUpdate", False):
                    viewbox.updateAutoRange()
                view_range = viewbox.viewRange()
                saved_range = (
                    tuple(float(value) for value in view_range[0]),
                    tuple(float(value) for value in view_range[1]),
                    )
        except (AttributeError, IndexError, TypeError, ValueError):
            return

        request = {
            "publication_generation": publication_generation,
            "view_range": saved_range,
            "viewbox": viewbox,
            "worker": worker,
            }
        self._plot_control_layout_restore = request

        def restore(final_pass: bool = False) -> None:
            if self._plot_control_layout_restore is not request:
                return
            if (
                    getattr(self, "worker", None) is not worker
                    or getattr(worker, "running", False)
                    or getattr(self, "_qplot_publication_generation", 0)
                    != publication_generation
                    ):
                self._plot_control_layout_restore = None
                return
            try:
                if getattr(viewbox, "_autoRangeNeedsUpdate", False):
                    # Consume the auto-range queued by ViewBox.resizeEvent so
                    # it cannot run later and overwrite the saved viewport.
                    viewbox.updateAutoRange()
                current_range = viewbox.viewRange()
            except (AttributeError, TypeError):
                if self._plot_control_layout_restore is request:
                    self._plot_control_layout_restore = None
                return
            if self._plot_control_layout_restore is not request:
                return
            if not np.allclose(
                    current_range,
                    saved_range,
                    rtol=1e-12,
                    atol=1e-12,
                    ):
                viewbox.setRange(
                    xRange=saved_range[0],
                    yRange=saved_range[1],
                    padding=0,
                    disableAutoRange=False,
                    )
                self._sync_secondary_heatmap_view_ranges()

            if self._plot_control_layout_restore is not request:
                return
            if final_pass:
                self._plot_control_layout_restore = None
            else:
                # A dock and its canvas resize can arrive in adjacent event-loop
                # turns. Recheck once after both layout passes have settled.
                QtCore.QTimer.singleShot(0, lambda: restore(True))

        QtCore.QTimer.singleShot(0, restore)


    def _view_range_changed_programmatically(self) -> None:
        self._heatmap_view_navigated()

    def _heatmap_view_navigated(self, *_args: Any) -> None:
        self._discard_layout_restore()
        self._schedule_visible_heatmap_reload()

    def _discard_layout_restore(self, *_args: Any) -> None:
        """A newer viewport takes precedence over both queued layout passes."""
        self._plot_control_layout_restore = None


    def _emit_heatmap_trace_updated(self) -> None:
        """Publish a completed heatmap render when Qt is fully initialised."""

        try:
            self.trace_updated.emit()
        except RuntimeError:
            # A few focused geometry tests construct plot2d with ``__new__``
            # and deliberately omit QMainWindow initialisation.
            return


    def initContextMenu(self) -> None:
        super().initContextMenu()
        self._bind_cut_menu(self.vbMenu)

        autoColor = create_action("heatmap.autoscale_color", self)
        self.register_shortcut(autoColor, command_spec("heatmap.autoscale_color"))
        autoColor.triggered.connect(self.autoscale_color)
        self.vbMenu.insertAction(self.autoscaleSep, autoColor)

        after_cuts = self.vbMenu.insertSeparator(self.savePlotPdfAction)
        for command, side in self._cut_commands:
            cut = create_action(command, self)
            self.register_shortcut(cut, command_spec(command))
            cut.triggered.connect(lambda _checked, side=side: self.openSweep(side))
            self.vbMenu.insertAction(after_cuts, cut)

        self._init_colorbar_scale_controls()

        self._init_cut_keyboard_shortcuts()

    def autoscale_color(self, event: bool = False) -> None:
        """Apply an explicit colour autoscale request from the plot menu."""
        self.scaleColorbar(event)
        
        
    def initLabels(self) -> None:
        super().initLabels()
        self._install_plot_control_view_range_preserver()
        self.__dict__["z_index"] = None
        
        self._init_heatmap_downsample_warning_button()
        
###############################################################################
    
    def _axes_exchanged(self, publication: RefreshPublication | None) -> bool:
        previous = publication.plot.axis_param if publication is not None else None
        return (isinstance(previous, dict)
                and self.axis_param["x"].name == previous["y"].name
                and self.axis_param["y"].name == previous["x"].name)

    def refreshPlot(self, finished: bool = True, worker: Any = None) -> None:
        """
        Updates plot based on data produced by the thread worker. Data is 
        assigned in plotWidget.refreshPlot, then all plot items are produced
        here.

        Parameters
        ----------
        finished : bool
            In the event the worker had to abort, finished is False and refresh
            is not ran.
        """
        plot_worker = worker if worker is not None else self.worker
        if finished and self._viewport_state.enabled and self._refine_heatmap_refresh(plot_worker):
            return
        if not super().refreshPlot(finished, worker=worker):
            return

        overview_refresh = bool(
            supports_viewport(plot_worker.result)
            and plot_worker.result.heatmap_axis_ranges is None
        )
        publication = self._refresh_publication_for(plot_worker)
        exchanged = self._axes_exchanged(publication)
        prior_orientation = self._axis_scale_transposed if exchanged else None
        sides_changed = False
        preview_ready = False

        def transpose_sides():
            nonlocal sides_changed
            # Change both sets of assignments before moving any graphics item.
            # Either move can synchronously cancel or supersede this worker.
            self._transpose_heatmap_sides()
            self._transpose_trace_sides()
            sides_changed = not sides_changed

        def linked_updates():
            return (self._apply_heatmap_axis_assignments, self._apply_trace_axis_assignments,
                    self.refresh_secondary_heatmaps, self.refresh_secondary_lines)

        def finish_heatmap():
            # A secondary trace can synchronously request an automatic fit.
            # Wait for matching geometry, but retain rollback and export fences.
            if exchanged and self._refresh_publication_source_is_current(plot_worker):
                with self._transposing_axis_scales(exchanged=lambda: sides_changed):
                    if not self._refresh_publication_source_is_current(plot_worker):
                        return False
                    transpose_sides()
                    for update in linked_updates():
                        if not self._publication_step(plot_worker, update):
                            return False
                if self._publication_step(plot_worker, self.refresh_auto_ranges):
                    self._publication_step(plot_worker, self._sync_secondary_heatmap_view_ranges)
            return preview_ready

        def restore_sides():
            if not sides_changed:
                return
            # During a nested cancellation the outer context still owns the
            # original ranges. Only undo an exchange which already finished.
            moved = self._axis_scale_transposed != prior_orientation
            with self._transposing_axis_scales(exchanged=lambda: True) if moved else nullcontext():
                transpose_sides()
                for update in linked_updates():
                    update()

        def clear_display():
            self._invalidate_heatmap_geometry()
            restore_sides()
            bar = self.__dict__.get("bar")
            hide = getattr(bar, "hide", None)
            if callable(hide):
                hide()

        prior_geometry = self._heatmap_geometry()
        prior_levels = self.bar.levels() if "bar" in self.__dict__ else None
        prior_rejected = self._heatmap_color_range_rejected

        def restore_heatmap():
            if prior_geometry is None:
                clear_display()
                return
            self._install_heatmap_geometry(prior_geometry)
            restore_sides()
            self._heatmap_color_range_rejected = prior_rejected
            self._heatmap_publication_color_levels = prior_levels
            try:
                with blocked_signals(self.image, self.heatmap_mesh):
                    self._render_heatmap()
            finally:
                self.__dict__.pop("_heatmap_publication_color_levels", None)
            if prior_levels is not None:
                self._set_colorbar_levels(*prior_levels)
            self._restore_display_labels()
            self._restore_heatmap_controls()

        try:
            with self._render_publication(plot_worker, clear_display, self._emit_heatmap_trace_updated,
                                          restore_renderer=restore_heatmap, finish_renderer=finish_heatmap):
                self._stage_heatmap_resolution(plot_worker.result)
                if not self._refresh_publication_source_is_current(
                        plot_worker,
                        clear_display=clear_display,
                        ):
                    return
                # Marker orientation must follow the newly published parameter
                # axes before geometry restoration clamps their coordinates.
                if exchanged:
                    self.rotate_sweeps()
                if not self._refresh_publication_source_is_current(
                        plot_worker, clear_display=clear_display):
                    return
                self._update_large_heatmap_state(plot_worker.result)
                if not self._refresh_publication_source_is_current(
                        plot_worker,
                        clear_display=clear_display,
                        ):
                    return
                if not exchanged:
                    for refresh in (self.refresh_secondary_heatmaps, self.refresh_secondary_lines):
                        refresh()
                        if not self._refresh_publication_source_is_current(plot_worker, clear_display=clear_display):
                            return
                if not self._has_plottable_heatmap_data():
                    self._invalidate_heatmap_geometry()
                    if not self._refresh_publication_source_is_current(
                            plot_worker,
                            clear_display=clear_display,
                            ):
                        return
                    self.show_status(
                        f"Waiting for plottable data for {self.param.name}...",
                        5000,
                        )
                    self.show_plot_state(
                        "Waiting for plottable data",
                        f"{self.param.name} has no finite heatmap data yet.",
                        kind="empty",
                    )
                    return

                try:
                    geometry = self._update_heatmap_geometry(plot_worker.result)
                except (TypeError, ValueError) as error:
                    self._invalidate_heatmap_geometry()
                    if not self._refresh_publication_source_is_current(
                            plot_worker,
                            clear_display=clear_display,
                            ):
                        return
                    # Invalid geometry remains retryable, unlike a deliberate
                    # unsupported range or precision message.
                    if publication is not None:
                        publication.defer_display()
                    self.show_status(f"Cannot display heatmap: {error}", 10_000)
                    self.show_plot_state(
                        "Invalid heatmap geometry",
                        str(error),
                        kind="error",
                        )
                    return

                viewbox = self._primary_heatmap_viewbox()
                if not heatmap_display_range_is_finite(geometry, (viewbox.width(), viewbox.height())):
                    # No Qt range can represent this grid. Keep explicit reads
                    # available, but never refine it from an empty ViewBox.
                    if publication is not None:
                        self._viewport_controller().stage(publication, HeatmapViewportState())
                    self._reject_heatmap_color_range(
                        message=HEATMAP_DISPLAY_RANGE_MESSAGE,
                        title="Unsupported heatmap coordinate range",
                    )
                    return

                color_levels = self._colorbar_manual_levels
                if color_levels is None:
                    color_levels = self._data_colorbar_levels()
                if colour_loses_distinctions(self.dataGrid, color_levels, self._colour_values(self.dataGrid)):
                    self._reject_heatmap_color_range(
                        message=HEATMAP_PRECISION_MESSAGE,
                        title="Unsupported heatmap display precision",
                    )
                    return
                if color_levels is not None and not np.isfinite(float(color_levels[1]) - float(color_levels[0])):
                    self._reject_heatmap_color_range()
                    return
                self._heatmap_color_range_rejected = False
                self._heatmap_publication_color_levels = color_levels
                try:
                    self._render_heatmap()
                finally:
                    self.__dict__.pop("_heatmap_publication_color_levels", None)
                if not self._refresh_publication_source_is_current(
                        plot_worker,
                        clear_display=clear_display,
                        ):
                    return

                # A trace dropped before this first image can already have put
                # the shared axes into qPlot-managed Auto with empty image bounds.
                if not exchanged:
                    self.refresh_auto_ranges()

                # Produce color bar on first run
                if not hasattr(self, "bar"):
                    colorbar_items = self._heatmap_colorbar_items()
                    self.bar = self._add_heatmap_colorbar(
                        colorbar_items,
                        self._colorbar_rounding_for_levels(*color_levels) if color_levels else 1e-5,
                        )
                    self._heatmap_colorbar_item_ids = tuple(
                        id(item) for item in colorbar_items
                        )
                    self._set_colorbar_tick_formatter()
                    # The colour bar is created after the initial plot theme has
                    # been applied, so style its axes immediately as well.
                    self.config.theme.style_plotItem(self)
                    self.apply_axis_major_tick_count_preference()
                self._sync_colour_visibility()
                if color_levels is not None:
                    self._set_colorbar_levels(*color_levels)
                else:
                    self._sync_colorbar_axis_scaling()

                self._restore_heatmap_interactions()
                if not self._refresh_publication_source_is_current(
                        plot_worker,
                        clear_display=clear_display,
                        ):
                    return
                preview_ready = True
        finally:
            viewport = self.__dict__.get("_heatmap_viewport_controller")
            if viewport is not None:
                viewport.finish(publication)
            self._sync_heatmap_resolution_warning()
            if self._committed_display(publication) and overview_refresh:
                if self._heatmap_color_range_rejected:
                    self._restore_refused_overview()
                elif viewport is None or not viewport.pending:
                    self._schedule_visible_heatmap_reload()

    def _restore_refused_overview(self) -> None:
        """Give automatic axes bounds even when there is no visible image."""
        bounds = self._viewport_state.full_view
        if bounds is None:
            return
        x = bounds.x if self._axis_automatic("x") else None
        y = bounds.y if self._axis_automatic("y") else None
        if x is not None or y is not None:
            self._discard_layout_restore()
            self._primary_heatmap_viewbox().setRange(
                xRange=x, yRange=y, padding=0, disableAutoRange=False,
            )


    def heatmap_fit_bounds(self, *, cell_edges: bool, rendering: bool) -> dict[str, tuple[float, float]] | None:
        """Only the primary renderer fits a candidate. Layers still show the accepted grid."""
        state = self._viewport_controller().rendering if rendering else self._viewport_state
        bounds = state.full_view if cell_edges else state.full
        return bounds.as_dict() if state.enabled and bounds is not None else None

    def _bind_viewport_request(
        self, request: PlotRefreshRequest, full: dict[str, tuple[float, float]],
    ) -> PlotRefreshRequest:
        """Translate a viewport on the retained image into the next worker's axes."""
        shown, target = self._displayed_axes(), self.axis_options

        def remap(bounds: dict[str, tuple[float, float]]) -> dict[str, tuple[float, float]]:
            by_name = {shown[axis]: values for axis, values in bounds.items()}
            return {axis: by_name[name] for axis, name in target.items() if name in by_name}

        visible = request.heatmap_axis_ranges
        state = self._viewport_state
        edges = AxisRanges(**remap(state.full_view.as_dict())) if state.full_view is not None else None
        return replace(
            request, heatmap_axis_ranges=remap(visible) if visible is not None else None,
            heatmap_overview=HeatmapOverview(
                AxisRanges(**remap(full)), edges, state.full_completed, (target["x"], target["y"]),
            ),
        )

    def _refine_heatmap_refresh(self, worker: Any) -> bool:
        """Keep the committed zoom on screen until its replacement is ready.

        Monitor ticks must rediscover the full extent of a growing scan. Do
        not expose that intermediate grid to the renderer, cuts or CSV export.
        A direct zoom can be the first read to see completion. Its limits
        were clipped before the read, possibly against a shorter live scan.
        """
        controller = self._refresh_controller()
        session = controller.session
        if (session is None or not controller.publishing(worker)
                or worker.is_cancelled()):
            return False
        request = session.request
        result = worker.result
        if result is None or not supports_viewport(result):
            return False
        overview = request.heatmap_overview
        if result.heatmap_axis_ranges is not None:
            # Both a monitor refinement and a direct zoom must use an extent
            # observed after completion before this plot can stop polling.
            final_bounds = overview.completed if overview is not None else self._viewport_state.full_completed
            if result.dataset_completed and not final_bounds:
                controller.start(PlotRefreshRequest(
                    request.operations, automatic=request.automatic,
                    operation_state=request.operation_state, complex_mode=request.complex_mode,
                ))
                return True
            return False
        if request.force_sql_heatmap:  # Explicit return to the full scan.
            return False
        if any(result.axis_param[k].name != self.axis_param[k].name for k in ("x", "y")):
            return False
        full = (AxisRanges.normalise(result.heatmap_source_axis_ranges)
                or AxisRanges.normalise(self._axis_ranges_from_data(result.axis_data)))
        edges = AxisRanges.normalise(self._axis_view_ranges_from_data(
            result.heatmap_singleton_spans, result.axis_data, result.heatmap_spatial_edges,
        ))
        if full is None or edges is None:
            return False

        # Read the current view, not the previous query's clipped limits. A
        # manual axis may extend into new rows while Auto follows the scan.
        x, y = self._primary_heatmap_viewbox().viewRange()
        visible = AxisRanges.normalise({
            "x": full.x if self._axis_range_state("x").automatic else tuple(x),
            "y": full.y if self._axis_range_state("y").automatic else tuple(y),
        })
        ranges = visible.visible_within(full) if visible is not None else None
        if ranges is None or not controller.accepts(session) or worker.is_cancelled():
            return False
        controller.start(replace(
            request, force_sql_heatmap=True, heatmap_axis_ranges=ranges.as_dict(),
            heatmap_overview=HeatmapOverview(
                full, edges, bool(result.dataset_completed), (result.axis_param["x"].name, result.axis_param["y"].name),
            ),
            status_message=f"Loading visible data for {self.param.name}...",
        ))
        return True


    def _update_large_heatmap_state(self, worker: Any) -> None:
        publication = self._refresh_publication
        if publication is None:
            return
        controller = self._viewport_controller()
        state = HeatmapViewportState()
        if self._uses_heatmap_viewport and supports_viewport(worker):
            displayed = AxisRanges.normalise(getattr(worker, "heatmap_axis_ranges", None))
            accepted = controller.accepted
            full, full_view = accepted.full, accepted.full_view
            full_completed = accepted.full_completed
            session = self._refresh_controller().session
            request = session.request if session is not None else None
            overview = request.heatmap_overview if request is not None else None
            if displayed is not None and overview is not None:
                full, full_view = overview.full, overview.full_view
                full_completed = overview.completed
            elif displayed is None or full is None:
                full_completed = displayed is None and bool(worker.dataset_completed)
                full = (AxisRanges.normalise(getattr(worker, "heatmap_source_axis_ranges", None))
                        or AxisRanges.normalise(self._axis_ranges_from_data(self.axis_data)))
                spans = getattr(worker, "heatmap_singleton_spans", DEFAULT_SINGLETON_SPANS)
                edges = getattr(worker, "heatmap_spatial_edges", NO_SPATIAL_EDGES)
                full_view = AxisRanges.normalise(self._axis_view_ranges_from_data(spans, self.axis_data, edges))
            state = HeatmapViewportState(True, full, full_view, displayed, full_completed)
        controller.stage(publication, state)


    def _resolution_state(self) -> HeatmapResolutionState:
        state = self.__dict__.get("_heatmap_resolution_state")
        if state is None:
            state = self.__dict__["_heatmap_resolution_state"] = HeatmapResolutionState()
        return state

    @property
    def heatmap_resolution_report(self) -> HeatmapResolutionReport | None:
        state = self.__dict__.get("_heatmap_resolution_state")
        return state.accepted if state is not None else None

    def _stage_heatmap_resolution(self, result: Any) -> None:
        publication = self._refresh_publication
        if publication is None:
            return
        state = self._resolution_state()
        state.stage(publication, None)
        settled, report = explicit_resolution(result)
        if settled:
            state.stage(publication, report)
            return
        try:
            dataset = self.ds
        except (AttributeError, KeyError):
            dataset = None
        cache = getattr(dataset, "cache", None)
        shapes = getattr(getattr(cache, "rundescriber", None), "shapes", None)
        param = getattr(self, "param", None)
        source = source_grid_size(shapes, getattr(param, "name", ""),
                                  getattr(param, "depends_on_", ()),
                                  getattr(self, "axis_options", {}))
        config = self.__dict__.get("config")
        limit = getattr(result, "max_full_heatmap_points", None)
        if limit is None and config is not None:
            limit = config.get(FULL_HEATMAP_POINTS_KEY)
        report = resolution_report(
            result, source=source,
            displayed=GridSize.from_shape(getattr(self.__dict__.get("dataGrid"), "shape", None)),
            source_rows=getattr(dataset, "number_of_results", None),
            full_resolution_limit=limit,
        )
        if self._refresh_publication is publication:
            state.stage(publication, report)

    def _init_heatmap_downsample_warning_button(self) -> None:
        ui = HeatmapResolutionUi(self)
        self.__dict__["_heatmap_resolution_ui"] = ui
        self.heatmap_downsample_button = ui.button
        self._sync_heatmap_resolution_warning()

    def _sync_heatmap_resolution_warning(self) -> None:
        # Hidden overlay sources have no warning widget. Settle their report
        # too, so completed publications release workers and rollback arrays.
        report = self.heatmap_resolution_report
        ui = self.__dict__.get("_heatmap_resolution_ui")
        if ui is not None:
            ui.sync(report)

    def show_heatmap_downsample_dialog(self) -> None:
        self._sync_heatmap_resolution_warning()
        self.__dict__["_heatmap_resolution_ui"].show()

    def eventFilter(self, source, event):
        if (any(source is control for control in self._plot_layout_controls())
                and event.type() in {QtCore.QEvent.Type.Show, QtCore.QEvent.Type.Hide}):
            self._preserve_heatmap_view_range_after_control_layout()
        return super().eventFilter(source, event)


    @staticmethod
    def _axis_ranges_from_data(axis_data: Mapping[str, Any]) -> dict[str, tuple[float, float]] | None:
        ranges = {}
        for axis in ("x", "y"):
            values = np.asarray(axis_data.get(axis, []), dtype=float)
            finite = values[np.isfinite(values)]
            if finite.size == 0:
                return None

            low = float(np.nanmin(finite))
            high = float(np.nanmax(finite))
            if low == high:
                return None

            ranges[axis] = (low, high)

        return ranges


    @staticmethod
    def _axis_view_ranges_from_data(
            spans: tuple[float, float],
            axis_data: Mapping[str, Any],
            spatial_edges: SpatialEdges = NO_SPATIAL_EDGES,
            ) -> dict[str, tuple[float, float]] | None:
        try:
            geometry = HeatmapGeometry.from_centres(
                axis_data.get("x", []),
                axis_data.get("y", []),
                x_singleton_span=spans[0],
                y_singleton_span=spans[1],
                spatial_edges=spatial_edges,
                )
        except (TypeError, ValueError):
            return None

        return {
            "x": (float(geometry.x.edges[0]), float(geometry.x.edges[-1])),
            "y": (float(geometry.y.edges[0]), float(geometry.y.edges[-1])),
            }


    def _zoom_large_heatmap_to_all(self) -> None:
        self._discard_layout_restore()
        if not self._large_heatmap_sql_mode:
            self._sync_secondary_heatmap_view_ranges()
            return

        full_axis_ranges = self._heatmap_full_axis_ranges
        if full_axis_ranges is None:
            self._sync_secondary_heatmap_view_ranges()
            return

        self._viewport_controller().cancel_pending()
        view_ranges = self._heatmap_full_view_ranges or full_axis_ranges
        self._primary_heatmap_viewbox().setRange(
            xRange=view_ranges["x"],
            yRange=view_ranges["y"],
            padding=0,
            )

        self._reload_full_heatmap_data()
        self._sync_secondary_heatmap_view_ranges()


    def _reload_full_heatmap_data(self) -> bool:
        return self._viewport_controller().reload(full=True)


    def _schedule_visible_heatmap_reload(self, *_args: Any) -> None:
        if not self.__dict__.get("_heatmap_layer_view_sync_active", False):
            self._sync_secondary_heatmap_view_ranges()
        # An empty region between measured coordinates is still navigable.
        # The controller retains the full scan bounds across these loads.
        if self._large_heatmap_sql_mode:
            self._viewport_controller().schedule_visible()


    def _reload_visible_heatmap_data(self) -> None:
        self._viewport_controller().reload()


    def _visible_heatmap_axis_ranges(self) -> dict[str, tuple[float, float]] | None:
        full_ranges = self._heatmap_full_axis_ranges
        if full_ranges is None:
            return None

        try:
            viewbox = self._primary_heatmap_viewbox()
            # The reload timer may run before the first paint, especially for
            # hidden plots. Resolve pending auto-range before treating the
            # initial empty viewport as a user-selected subset of the data.
            if getattr(viewbox, "_autoRangeNeedsUpdate", False):
                viewbox.updateAutoRange()
            view_x, view_y = viewbox.viewRange()
        except Exception:
            return None

        ranges = AxisRanges.normalise({"x": tuple(view_x), "y": tuple(view_y)})
        full = AxisRanges.normalise(full_ranges)
        visible = ranges.visible_within(full) if ranges is not None and full is not None else None
        return visible.as_dict() if visible is not None else None


    def _has_plottable_heatmap_data(self) -> bool:
        x_data = np.asarray(self.axis_data.get("x", []), dtype=float)
        y_data = np.asarray(self.axis_data.get("y", []), dtype=float)
        z_data = self._colour_values(self.dataGrid)

        return bool(
            x_data.size > 0
            and y_data.size > 0
            and z_data.size > 0
            and np.any(np.isfinite(z_data))
            )


    def _update_heatmap_geometry(self, result: PlotLoadResult | None = None) -> HeatmapGeometry:
        """Build and install geometry from the current setpoint centres."""

        self.__dict__.pop("heatmap_geometry", None)
        self.__dict__.pop("rect", None)
        self._reset_heatmap_hover()
        spans = result.heatmap_singleton_spans if result is not None else DEFAULT_SINGLETON_SPANS
        spatial_edges = result.heatmap_spatial_edges if result is not None else NO_SPATIAL_EDGES
        x_centres, y_centres, data_grid = canonicalize_heatmap_data(
            self.axis_data["x"],
            self.axis_data["y"],
            self.dataGrid,
            singleton_spans=spans,
            spatial_edges=spatial_edges,
            )
        geometry = HeatmapGeometry.from_centres(
            x_centres, y_centres, x_singleton_span=spans[0], y_singleton_span=spans[1],
            spatial_edges=spatial_edges,
        )

        axis_data = dict(self.axis_data)
        axis_data["x"] = x_centres
        axis_data["y"] = y_centres
        self.__dict__["axis_data"] = axis_data
        self.__dict__["dataGrid"] = data_grid
        self._install_heatmap_geometry(geometry)
        return geometry

    def _install_heatmap_geometry(self, geometry: HeatmapGeometry) -> None:
        self.__dict__["heatmap_geometry"] = geometry
        if heatmap_display_range_is_finite(geometry):
            self.__dict__["rect"] = QtCore.QRectF(*geometry.rect)
        else:
            self.__dict__.pop("rect", None)


    def _heatmap_geometry(self) -> HeatmapGeometry | None:
        geometry = self.__dict__.get("heatmap_geometry")
        if isinstance(geometry, HeatmapGeometry):
            return geometry
        return None


    def _required_heatmap_geometry(self) -> HeatmapGeometry:
        geometry = self._heatmap_geometry()
        if geometry is None:
            raise RuntimeError("Heatmap geometry is not available.")
        return geometry


    def _restore_heatmap_controls(self) -> None:
        self.rotate_sweeps()
        self._restore_heatmap_interactions()

    def _render_heatmap(self) -> None:
        """Render uniform grids as images and rectilinear grids as meshes."""

        if (
                self._heatmap_color_range_rejected
                or not self.__dict__.get("_primary_heatmap_visible", True)
                ):
            self._hide_heatmap_renderers()
            return

        geometry = self._required_heatmap_geometry()
        # Render a float view; operations, raw cuts and CSV use the exact grid.
        data_grid = self._colour_values(self.dataGrid)
        color_levels = self.__dict__.get("_heatmap_publication_color_levels")
        if color_levels is None:
            color_levels = self._current_colorbar_levels()
        if geometry.is_uniform:
            image_options: dict[str, Any] = {"autoLevels": False}
            if color_levels is not None:
                image_options["levels"] = color_levels
            self.image.setImage(data_grid, quantity=quantity_of(self.display_param), **image_options)
            if geometry is not self._heatmap_geometry():
                return
            self.image.setRect(QtCore.QRectF(*geometry.rect))
            self.heatmap_mesh.hide()
            self.image.show()
            self._schedule_heatmap_view_validation()
            return

        mesh_data = np.asarray(data_grid, dtype=float).copy()
        mesh_data[~np.isfinite(mesh_data)] = np.nan
        x_vertices, y_vertices = np.meshgrid(
            geometry.x.edges,
            geometry.y.edges,
            indexing="xy",
            )
        if color_levels is not None:
            self.heatmap_mesh.setLevels(color_levels, update=False)
        self.heatmap_mesh.setData(
            x_vertices,
            y_vertices,
            mesh_data,
            autoLevels=False,
            )
        if geometry is not self._heatmap_geometry():
            return
        self.image.hide()
        self.heatmap_mesh.show()
        self._schedule_heatmap_view_validation()


    def _hide_heatmap_renderers(self) -> None:
        for item_name in ("image", "heatmap_mesh"):
            item = self.__dict__.get(item_name)
            if item is not None:
                item.hide()


    def _reset_heatmap_hover(self) -> None:
        self.hide_hover_pixel_outline()
        labels = self.__dict__.get("pos_labels")
        if not isinstance(labels, dict):
            return
        index_label = labels.get("index")
        if index_label is not None:
            index_label.setText("")
        z_label = labels.get("z")
        if z_label is not None:
            z_label.setText("")


    def _invalidate_heatmap_geometry(self) -> None:
        self.__dict__.pop("heatmap_geometry", None)
        self.__dict__.pop("rect", None)
        self._hide_heatmap_renderers()
        self._reset_heatmap_hover()
        if self.__dict__.get("marquee") is not None:
            self.clear_marquee()
        self._set_sweep_lines_visible(False)


    def _restore_heatmap_interactions(self) -> None:
        self._set_sweep_lines_visible(True)
        marquee = self.__dict__.get("marquee")
        if isinstance(marquee, QtCore.QRectF):
            if self._marquee_intersects_heatmap(marquee):
                self.set_marquee_rect(marquee)
            else:
                self.clear_marquee()
        self._snap_sweep_lines_to_pixel_centres()


    def _set_sweep_lines_visible(self, visible: bool) -> None:
        for line in self.__dict__.get("sweep_lines", {}).values():
            set_visible = getattr(line, "setVisible", None)
            if callable(set_visible):
                set_visible(visible)


    def _marquee_intersects_heatmap(self, rect: QtCore.QRectF) -> bool:
        geometry = self._heatmap_geometry()
        if geometry is None:
            return False
        normalised = rect.normalized()
        left, bottom, right, top = geometry.bounds
        return bool(
            normalised.right() > left
            and normalised.left() < right
            and normalised.bottom() > bottom
            and normalised.top() < top
            )


    def heatmap_scene_sample(
        self, view: pg.ViewBox, point: QtCore.QPointF,
    ) -> tuple[int, int, float, float, float | complex] | None:
        """Look up the same cell whose transformed boundaries are painted."""
        geometry = self._heatmap_geometry()
        if geometry is None:
            return None
        # Qt composes the item transform before painting. Projecting via
        # the ViewBox instead rounds differently at large absolute offsets.
        image = geometry.is_uniform
        transform = (self.image if image else self.heatmap_mesh).sceneTransform()

        def x_edge(index: int) -> float:
            return transform.map(QtCore.QPointF(index if image else geometry.x.edges[index], 0.)).x()

        def y_edge(index: int) -> float:
            return transform.map(QtCore.QPointF(0., index if image else geometry.y.edges[index])).y()

        i = geometry.x.index_at(point.x(), project_edge=x_edge)
        j = geometry.y.index_at(point.y(), project_edge=y_edge)
        if i is None or j is None:
            return None
        return self.heatmap_sample_at(geometry.x.centre(i), geometry.y.centre(j))

    def heatmap_sample_at(
            self,
            x_value: float,
            y_value: float,
            ) -> tuple[int, int, float, float, float | complex] | None:
        """Return index, recorded coordinates, and value under a point."""

        return self._sample_heatmap(
            self._heatmap_geometry(), self.__dict__.get("complex_samples"),
            self.__dict__.get("dataGrid"), x_value, y_value,
        )

    @staticmethod
    def _sample_heatmap(geometry, samples, grid, x_value, y_value):
        if geometry is None:
            return None
        index = geometry.index_at(x_value, y_value)
        if index is None:
            return None

        x_index, y_index = index
        if samples is not None:
            point = samples.cell_index(x_index, y_index)
            if point is None:
                return None
            value = samples.values[point]
            return (x_index, y_index, float(samples.coordinates[0][point]),
                    float(samples.coordinates[1][point]), value.item() if isinstance(value, np.generic) else value)
        return (
            x_index,
            y_index,
            geometry.x.centre(x_index),
            geometry.y.centre(y_index),
            float(grid[y_index, x_index]),
            )


    def show_hover_pixel_outline(self, i: int, j: int) -> None:
        """
        Move the hover outline to the heatmap pixel at the given data indices.

        Parameters
        ----------
        i : int
            Column index within the heatmap data grid.
        j : int
            Row index within the heatmap data grid.
        """
        self.__dict__["z_index"] = [i, j]
        self._update_hover_pixel_outline_from_index()


    def hide_hover_pixel_outline(self) -> None:
        """
        Hide the heatmap hover outline and clear the saved hover index.

        """
        self.__dict__["z_index"] = None
        outline = self.__dict__.get("hover_pixel_outline")
        if outline is not None:
            outline.hide()


    def _update_hover_pixel_outline_from_index(self) -> None:
        geometry = self._heatmap_geometry()
        z_index = self.__dict__.get("z_index")
        if (
                not hasattr(self, "hover_pixel_outline")
                or geometry is None
                or not isinstance(z_index, list)
                or len(z_index) != 2
                ):
            if hasattr(self, "hover_pixel_outline"):
                self.hover_pixel_outline.hide()
            return

        i, j = z_index
        try:
            cell_rect = geometry.cell_rect(i, j)
        except (IndexError, TypeError):
            self.__dict__["z_index"] = None
            self.hover_pixel_outline.hide()
            return

        # Match heatmap_scene_sample and the painted item. Converting image
        # edges back to absolute coordinates first can move them by pixels.
        outline = self.hover_pixel_outline
        if geometry.is_uniform:
            outline.setTransform(self.image.transform())
            outline.setRect(QtCore.QRectF(i, j, 1, 1))
        else:
            outline.resetTransform()
            outline.setRect(QtCore.QRectF(*cell_rect))
        outline.show()


    def _marquee_move_edges(self) -> tuple[tuple[float, ...] | None, tuple[float, ...] | None]:
        geometry = self._heatmap_geometry()
        return (geometry.x.edges, geometry.y.edges) if geometry is not None else (None, None)


    def _snap_marquee_rect(self, rect: QtCore.QRectF) -> QtCore.QRectF:
        """
        Snap marquee edges to heatmap pixel boundaries.

        """
        geometry = self._heatmap_geometry()
        if geometry is None:
            return rect

        try:
            left, right = geometry.x.snap_interval(rect.left(), rect.right())
            bottom, top = geometry.y.snap_interval(rect.top(), rect.bottom())
        except ValueError:
            return rect

        return QtCore.QRectF(left, bottom, _snapped_span(left, right), _snapped_span(bottom, top))


    def _snap_translated_marquee_rect(
            self,
            rect: QtCore.QRectF,
            original: QtCore.QRectF,
            handle: Any,
            ) -> None:
        """Preserve selected cell counts during Shift-drag translation."""

        geometry = self._heatmap_geometry()
        if geometry is None:
            super()._snap_translated_marquee_rect(rect, original, handle)
            return

        original = original.normalized()
        snapped = self._snap_marquee_rect(QtCore.QRectF(rect).normalized())
        adjusted = QtCore.QRectF(snapped)
        try:
            if "w" in handle or "e" in handle:
                left, right = self._translated_marquee_axis_bounds(
                    geometry.x,
                    original.left(),
                    original.right(),
                    snapped.left(),
                    snapped.right(),
                    anchor_low="w" in handle,
                    )
                adjusted.setLeft(left)
                adjusted.setWidth(_snapped_span(left, right))
            if "n" in handle or "s" in handle:
                bottom, top = self._translated_marquee_axis_bounds(
                    geometry.y,
                    original.top(),
                    original.bottom(),
                    snapped.top(),
                    snapped.bottom(),
                    anchor_low="s" in handle,
                    )
                adjusted.setTop(bottom)
                adjusted.setHeight(_snapped_span(bottom, top))
        except ValueError:
            super()._snap_translated_marquee_rect(rect, original, handle)
            return

        rect.setRect(
            adjusted.left(),
            adjusted.top(),
            adjusted.width(),
            adjusted.height(),
            )


    @staticmethod
    def _translated_marquee_axis_bounds(
            axis: AxisGeometry,
            original_low: float,
            original_high: float,
            snapped_low: float,
            snapped_high: float,
            *,
            anchor_low: bool,
            ) -> tuple[float, float]:
        original_cells = axis.slice_for_interval(original_low, original_high)
        target_cells = axis.slice_for_interval(snapped_low, snapped_high)
        cell_count = original_cells.stop - original_cells.start

        if anchor_low:
            start = target_cells.start
            stop = min(start + cell_count, axis.count)
            start = max(0, stop - cell_count)
        else:
            stop = target_cells.stop
            start = max(0, stop - cell_count)
            stop = min(axis.count, start + cell_count)

        return axis.edges[start], axis.edges[stop]


    def _add_marquee_color_context_action(self, menu: qtw.QMenu) -> QtGui.QAction:
        action = self._add_marquee_context_action(
            menu,
            "Fit colour range to selection",
            self.zoom_marquee_color,
            )
        if self._marquee_color_levels() is None:
            action.setEnabled(False)
            action.setToolTip("Select cells containing at least two distinct finite values.")
        return action


    def zoom_marquee_color(self) -> bool:
        levels = self._marquee_color_levels()
        if levels is None:
            return False

        return self.setColorbarManualRange(*levels)


    def _marquee_stats_text(self) -> str | None:
        selected = self._marquee_selected_data()
        if selected is None:
            return None

        values = selected[numeric_isfinite(selected)]
        if values.size == 0:
            return None

        if self.marquee is None:
            return None

        rows, cols = selected.shape
        rect = self._snap_marquee_rect(self.marquee.normalized())
        return self._format_marquee_stats_text(
            f"Selected grid: {cols} × {rows}", values, rect, heatmap=True,
            contribution=f"{values.size} of {selected.size} selected "
                         f"{'cells' if selected.size != 1 else 'cell'} contributed "
                         "finite values from the displayed primary heatmap.",
        )


    def _marquee_color_levels(self) -> tuple[float, float] | None:
        selected = self._marquee_selected_data()
        if selected is None:
            return None

        values = selected[numeric_isfinite(selected)]
        if values.size == 0:
            return None

        vmin = float(values.min())
        vmax = float(values.max())
        if not np.isfinite(vmin) or not np.isfinite(vmax) or vmin >= vmax:
            return None

        return vmin, vmax


    def _marquee_selected_data(self) -> npt.NDArray[np.float64] | None:
        if (
                self.__dict__.get("marquee") is None
                or self._heatmap_geometry() is None
                or "dataGrid" not in self.__dict__
                ):
            return None

        slices = self._marquee_cell_slices()
        if slices is None:
            return None

        row_slice, col_slice = slices
        selected = np.asarray(self.dataGrid[row_slice, col_slice])
        if selected.size == 0:
            return None

        return selected


    def _marquee_cell_slices(self) -> tuple[slice, slice] | None:
        geometry = self._heatmap_geometry()
        if geometry is None or self.marquee is None:
            return None

        rect = self._snap_marquee_rect(self.marquee.normalized())
        try:
            col_slice = geometry.x.slice_for_interval(rect.left(), rect.right())
            row_slice = geometry.y.slice_for_interval(rect.top(), rect.bottom())
        except ValueError:
            return None

        return row_slice, col_slice
