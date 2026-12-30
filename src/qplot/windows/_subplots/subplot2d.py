from dataclasses import dataclass
from typing import Any

import numpy as np
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw

from qplot.tools.heatmap_resolution import resolution_report
from qplot.windows._commands import bind_panel_toggle
from qplot.windows._dataset_handle import DatasetKey, TraceKey
from qplot.windows._native_transforms import NativePlotDataItem
from qplot.windows._plot1d_snap import Plot1DSnapMixin
from qplot.windows._plot_export import CutCsvMetadata
from qplot.windows._plot_publication import Absent, PlotSnapshot
from qplot.windows._plot_title import INDEPENDENT_CUT_SOURCE, update_plot_title
from qplot.windows._plotWin import plotWidget
from qplot.windows._signal_blocking import blocked_signals
from qplot.windows._widgets import (
    expandingComboBox,
    picker_1d,
)


@dataclass(frozen=True, eq=False)
class _SweepSnapshot(PlotSnapshot):
    """The fixed coordinate and provenance describe the same accepted row."""

    sweep_indep: str
    fixed_indep: str
    _axis_selection: dict[str, str] | Absent
    fixed_index: int
    fixed_value: float
    fixed_indep_data: np.ndarray | Absent
    _cut_grid: str


@dataclass(frozen=True)
class _OverlayState:
    visible: bool
    title: str
    detail: str
    detail_visible: bool
    stylesheet: str


@dataclass(frozen=True)
class _CutAxisState:
    """Controls changed on request, before a publication has started."""

    slider_range: tuple[int, int]
    slider_index: int
    slider_enabled: bool
    text: str
    overlay: _OverlayState | None
    pending: bool | None


@dataclass
class _AxisChangeTransaction:
    """A requested axis pair plus the coherent state it supersedes."""

    identifier: int
    prior: _CutAxisState
    requested_sweep: str
    requested_fixed: str
    requested_index: int = 0
    worker: Any | None = None
    owns_pending_refresh: bool = False
    finalized: bool = False


class sweeper(Plot1DSnapMixin, plotWidget):
    """
    A plotWidget which displays a 1d sweep on an 2d plot.
    Produced throught he context menu of the plotItem in plot2d.
    
    Produces a cursor on its source plot2d to display the location of the sweep.
    Both plots become linked, any changes to the cursor or sweep will update
    their counterpart.
    """
    operation_kind = "sweeper"
    _display_snapshot = _SweepSnapshot
    _initial_load_message = "Cut plot ready; loading data..."
    sweep_moved = QtCore.pyqtSignal([int, str, str, float, object])
    merge_compatibility_changed = QtCore.pyqtSignal()
    remove_sweep = QtCore.pyqtSignal([int])
    
    def __init__(self,
                 dataset_key: DatasetKey,  # Had to handle separately to *args
                 sweep_id : int,
                 sweep_indep : str,
                 fixed_indep : str, 
                 fixed_value : float,
                 *args, 
                 **kargs
                 ):
        self.sweep_id = sweep_id
        self.sweep_indep = sweep_indep
        self.fixed_indep = fixed_indep
        self.fixed_value = float(fixed_value)
        self.fixed_index = 0
        self._cut_region: dict[str, tuple[float, float]] = {}
        self._cut_grid = ""
        self._axis_change_serial = 0
        self._axis_change_transaction: _AxisChangeTransaction | None = None
        
        self.line: Any = None
        
        super().__init__(dataset_key, *args, **kargs)

    def inherit_grid_region(self, source: Any) -> None:
        """Keep the loaded region the user picked, independent of later zooms."""
        ranges = source._heatmap_last_view_ranges
        if ranges:
            self._cut_region = {source.axis_param[axis].name: limits for axis, limits in ranges.items()}

    @property
    def cut_csv_metadata(self) -> CutCsvMetadata:
        unit = self.param_dict[self.fixed_indep].unit
        fixed = f"{self.fixed_indep} = {self.fixed_value} {unit}".rstrip()
        label = f"cut {self.sweep_id + 1} · {fixed} · {INDEPENDENT_CUT_SOURCE}"
        constants = (
            ("cut_source", INDEPENDENT_CUT_SOURCE), ("fixed_parameter", self.fixed_indep),
            ("fixed_value", self.fixed_value), ("fixed_unit", unit),
        )
        if self._cut_grid:
            return CutCsvMetadata((("cut_grid", self._cut_grid), *constants), f"{label} · {self._cut_grid}")
        return CutCsvMetadata(constants, label)


    def _set_cut_trace_identity(self) -> None:
        """Give this cut a unique internal key and a distinguishable label."""

        self.label = f"{self.label} [cut {self.sweep_id + 1}]"
        self._trace_key = TraceKey(
            self._dataset_key,
            self.param.name,
            sweep_id=self.sweep_id,
            )


    @QtCore.pyqtSlot(object)
    def mouseMoved(self, pos):
        """Use snap-to-trace readout before the base plot's free cursor."""
        super().mouseMoved(pos)


    def initAxes(self):
        """
        Adds to left toolbar to allow for sweep parameter control

        """
        self._set_cut_trace_identity()

        # Got back to default before line picker
        super().initAxes()
        bind_panel_toggle(self, self.axes_dock, "toolbar.axis_control")
        
        # Set correct display on axis picker
        with blocked_signals(self.axis_dropdown["x"]):
            self.axis_dropdown["x"].setCurrentIndex(
                self.axis_dropdown["x"].findText(self.sweep_indep)
                )
        
        # Disable y axis box, for display only
        with blocked_signals(self.axis_dropdown["y"]):
            self.axis_dropdown["y"].setEditable(True)
            y_axis_line_edit = self.axis_dropdown["y"].lineEdit()
            if y_axis_line_edit is not None:
                y_axis_line_edit.setReadOnly(True)
            self.axis_dropdown["y"].setDisabled(True)
            self.axis_dropdown["y"].setCurrentText(self.param.name)
        
        # Add cut-axis controls to the cut dock.
        main_line = picker_1d(self, self.config, [self.label])
        main_line.option_box.setCurrentIndex(0)
        main_line.option_box.setDisabled(True)
        main_line.del_box.setDisabled(True)
        main_line.axis_side.setDisabled(True)
        main_line.color_box.setColor(self.config.theme.colors[0])
        main_line.color_box.selectedColor.connect(self._change_cut_color)
        self.axes_dock.addWidget(main_line)
        main_line.adjustSize()
        
        # Add picker for changing sweep location using x axis options since
        # y param is not in that
        self.picker = fixed_var_picker(
            self, 
            [self.axis_dropdown["x"].itemText(i) for i in range(self.axis_dropdown["x"].count())],
            )
        self.axes_dock.addWidget(self.picker)
        
        # Set up picker options
        self.picker.option_box.setCurrentIndex(
            self.picker.option_box.findText(self.fixed_indep)
            )
        self._axis_selection = {
            "x": self.sweep_indep,
            "y": self.fixed_indep,
            }
        self.picker.option_box.currentIndexChanged.connect(self.change_fixed_param)
        self.picker.slider.valueChanged.connect(self.change_index)
        self.picker.slider.setEnabled(False)
        
        # Push all widgets to top
        self.axes_dock.content_layout.addStretch()
        
        
    def _change_cut_color(self, color: Any) -> None:
        """Recolor the committed cut without reading or republishing samples."""
        self.line.setPen(color)
        if not getattr(self, "fixed_indep_data", np.asarray([])).size:
            return
        # A pending request changes the selectors that merged traces consult.
        # Do not advertise a sample publication until that request commits.
        if self.__dict__.get("_axis_change_transaction") is None:
            self.trace_updated.emit()
        # Selectors may already describe a pending axis request. The existing
        # trace and its marker still belong to the last committed axis pair.
        self._announce_marker()

    def _announce_marker(self) -> None:
        self.sweep_moved.emit(
            self.sweep_id, self.sweep_indep, self.fixed_indep, self.fixed_value, self.line.opts["pen"],
        )


    def initFrame(self):
        """
        Create the cut renderer before setup submits the initial data read.

        """
        self.line = NativePlotDataItem(connect="finite")
        self.plot.addItem(self.line)
        self._install_axis_scale_trace_handler(self.line)

    def _capture_overlay_state(self) -> _OverlayState | None:
        overlay = self.__dict__.get("plot_state_overlay")
        if overlay is None:
            return None
        return _OverlayState(
            visible=not overlay.frame.isHidden(),
            title=overlay.title_label.text(),
            detail=overlay.detail_label.text(),
            detail_visible=not overlay.detail_label.isHidden(),
            stylesheet=overlay.frame.styleSheet(),
            )


    def _capture_axis_state(self) -> _CutAxisState:
        slider = self.picker.slider
        return _CutAxisState(
            slider_range=(slider.minimum(), slider.maximum()),
            slider_index=slider.value(),
            slider_enabled=slider.isEnabled(),
            text=self.picker.text_box.text(),
            overlay=self._capture_overlay_state(),
            pending=self._refresh_controller().pending,
            )


    @staticmethod
    def _set_combo_text(combo: Any, text: str) -> None:
        with blocked_signals(combo):
            index = combo.findText(text)
            if index >= 0:
                combo.setCurrentIndex(index)
            else:
                combo.setCurrentText(text)


    def _set_axis_controls(self, sweep_indep: str, fixed_indep: str) -> None:
        self._set_combo_text(self.axis_dropdown["x"], sweep_indep)
        self._set_combo_text(self.picker.option_box, fixed_indep)


    def _set_slider_state(
            self,
            slider_range: tuple[int, int],
            index: int,
            enabled: bool,
            ) -> None:
        slider = self.picker.slider
        with blocked_signals(slider):
            slider.setRange(*slider_range)
            set_value = getattr(slider, "setValue", None)
            if callable(set_value):
                set_value(index)
            slider.setEnabled(enabled)


    def _restore_overlay_state(self, state: _OverlayState | None) -> None:
        if state is None:
            return
        overlay = self.__dict__.get("plot_state_overlay")
        if overlay is None:
            return
        overlay.title_label.setText(state.title)
        overlay.detail_label.setText(state.detail)
        overlay.detail_label.setVisible(state.detail_visible)
        overlay.frame.setStyleSheet(state.stylesheet)
        if state.visible:
            overlay.frame.show()
            overlay.frame.raise_()
        else:
            overlay.frame.hide()


    def _restore_axis_state(
            self,
            transaction: _AxisChangeTransaction,
            *,
            preserve_overlay: bool,
            ) -> None:
        state = transaction.prior
        self._set_axis_controls(self.sweep_indep, self.fixed_indep)
        self._set_slider_state(
            state.slider_range,
            state.slider_index,
            state.slider_enabled,
            )
        self.picker.text_box.setText(state.text)

        if not preserve_overlay:
            self._restore_overlay_state(state.overlay)

        if transaction.owns_pending_refresh and transaction.worker is None:
            self._refresh_controller().restore_pending(state.pending is not None, state.pending is True)


    def _commit_axis_controls(self, transaction: _AxisChangeTransaction) -> None:
        self._set_axis_controls(
            transaction.requested_sweep,
            transaction.requested_fixed,
            )
        self.sweep_indep = transaction.requested_sweep
        self.fixed_indep = transaction.requested_fixed
        self._axis_selection = {
            "x": transaction.requested_sweep,
            "y": transaction.requested_fixed,
            }


    def _draw_cut(self, transaction: _AxisChangeTransaction | None, worker: Any) -> bool:
        """Select a row from the candidate grid without announcing it yet."""
        x_data = np.asarray(self.axis_data["x"])
        fixed_data = np.asarray(self.axis_data["y"])
        grid = np.asarray(self.dataGrid)
        rows = min(fixed_data.size, grid.shape[0]) if grid.ndim == 2 else 0
        columns = min(x_data.size, grid.shape[1]) if grid.ndim == 2 else 0
        if transaction is not None:
            self._commit_axis_controls(transaction)
        self.axis_param["y"] = self.display_param
        if not rows or not columns:
            self.fixed_indep_data = np.asarray([])
            self.axis_data = {"x": np.asarray([]), "y": np.asarray([])}
            self.dataGrid = np.empty((0, 0))
            self.fixed_index = 0
            if transaction is not None:
                self.fixed_value = 0.
            self._set_slider_state((0, 0), 0, False)
            self.picker.text_box.setText("")
            self.line.setData([], [])
            self._publication_step(worker, self._set_param_axis_labels)
            return False

        self.fixed_indep_data = fixed_data[:rows]
        self.dataGrid = grid[:rows, :columns]
        self.fixed_index = (min(transaction.requested_index, rows - 1) if transaction is not None
                            else self._fixed_index_for_value(self.fixed_value))
        # A cut reads independently. An intervening rebin can move every
        # centre even after the menu target was revalidated. Only an explicit
        # axis change requests a new fixed parameter and an initial index.
        if transaction is None and self.fixed_indep_data[self.fixed_index] != self.fixed_value:
            raise ValueError(
                "The selected cut coordinate is unavailable. Refresh the heatmap and select a new point."
            )
        self._draw_row(x_data[:columns])
        if not self._refresh_publication_source_is_current(worker):
            return False
        self._set_slider_state((0, rows - 1), self.fixed_index, True)
        self.picker.text_box.setText(self.formatNum(self.fixed_value))
        self._set_param_axis_labels()
        return True


    def _draw_row(self, x_data: np.ndarray) -> None:
        self.fixed_value = float(self.fixed_indep_data[self.fixed_index])
        self.axis_data = {"x": x_data, "y": self.dataGrid[self.fixed_index, :]}
        self.line.setData(**self.axis_data)


    def _finalize_axis_change(
            self,
            transaction: _AxisChangeTransaction,
            outcome: str,
            *,
            preserve_overlay: bool = False,
            ) -> bool:
        """Commit or roll back the current transaction exactly once."""

        if transaction.finalized:
            return False
        if self.__dict__.get("_axis_change_transaction") is not transaction:
            return False

        transaction.finalized = True
        self._axis_change_transaction = None
        if outcome == "failure":
            self._restore_axis_state(transaction, preserve_overlay=preserve_overlay)
        return True


    def _active_transaction_for_worker(
            self,
            worker: Any,
            ) -> _AxisChangeTransaction | None:
        transaction = self.__dict__.get("_axis_change_transaction")
        if transaction is None or transaction.worker is not worker:
            return None
        return transaction


    def refresh_settled(self, worker: Any) -> None:
        transaction = self._active_transaction_for_worker(worker)
        if transaction is not None:
            self._finalize_axis_change(transaction, "failure", preserve_overlay=True)

    def supersede_pending_display(self) -> None:
        super().supersede_pending_display()
        transaction = self._axis_change_transaction
        if transaction is not None and transaction.worker is not None:
            self._finalize_axis_change(transaction, "failure")

    def refresh_worker_will_start(self, worker: Any) -> None:
        transaction = self.__dict__.get("_axis_change_transaction")
        if transaction is not None and transaction.worker is None:
            transaction.worker = worker


    def load_data(self, *args: Any, **kwargs: Any) -> bool:
        transaction = self.__dict__.get("_axis_change_transaction")
        try:
            region = self.__dict__.get("_cut_region")
            if region:
                kwargs["heatmap_axis_ranges"] = {axis: region[name] for axis, name in self.axis_options.items()}
                kwargs["force_sql_heatmap"] = True
            launched = super().load_data(*args, **kwargs)
        except Exception:
            if transaction is not None:
                self._finalize_axis_change(transaction, "failure")
            raise

        if (
                not launched
                and transaction is not None
                and self.__dict__.get("_axis_change_transaction") is transaction
                ):
            self._finalize_axis_change(
                transaction,
                "failure",
                preserve_overlay=True,
                )
        return launched


    def _source_database_is_current(self) -> bool:
        is_current = super()._source_database_is_current()
        if not is_current:
            transaction = self.__dict__.get("_axis_change_transaction")
            if transaction is not None:
                self._finalize_axis_change(
                    transaction,
                    "failure",
                    preserve_overlay=True,
                    )
        return is_current


    def err_raiser(self, err: Exception, worker: Any | None = None) -> None:
        transaction = self._active_transaction_for_worker(worker)
        cancelled = bool(
            worker is not None
            and getattr(worker, "is_cancelled", lambda: False)()
            )
        try:
            super().err_raiser(err, worker=worker)
        finally:
            if transaction is not None:
                self._finalize_axis_change(
                    transaction,
                    "failure",
                    preserve_overlay=not cancelled,
                    )


    @QtCore.pyqtSlot(bool)
    def refreshPlot(self, finished : bool = True, worker=None):
        """
        Event handler for worker callback
        Fetches values from data from worker in super().refreshPlot
        
        Updates display (see self.update_sweep) and slider as needed

        Parameters
        ----------
        finished : bool
            In the event the worker had to abort, finished is False and refresh
            is not ran.

        """
        plot_worker = worker if worker is not None else self.worker
        transaction = self._active_transaction_for_worker(plot_worker)
        try:
            refreshed = super().refreshPlot(finished, worker=worker)
        except Exception:
            if transaction is not None:
                self._finalize_axis_change(transaction, "failure")
            raise

        if not refreshed:
            if transaction is not None:
                cancelled = bool(
                    getattr(plot_worker, "is_cancelled", lambda: False)()
                    )
                self._finalize_axis_change(
                    transaction,
                    "failure",
                    preserve_overlay=bool(not cancelled and not finished),
                    )
            return

        previous_title = self.windowTitle()

        def restore_cut() -> None:
            # The publication owner has already restored the accepted row and
            # fixed coordinate. Rebuild the cut controls without new signals.
            if transaction is not None:
                self._finalize_axis_change(transaction, "failure")
            elif "fixed_indep_data" in self.__dict__ and self.fixed_indep_data.size:
                self._set_slider_state((0, self.fixed_indep_data.size - 1), self.fixed_index, True)
                self.picker.text_box.setText(self.formatNum(self.fixed_value))
            else:
                self._set_slider_state((0, 0), 0, False)
                self.picker.text_box.setText("")
            self.setWindowTitle(previous_title)
            self._restore_line_display(
                self.line, has_data="axis_data" in self.__dict__ and {"x", "y"}.issubset(self.axis_data),
            )

        def notify() -> None:
            if transaction is not None:
                if not self._finalize_axis_change(transaction, "success"):
                    return
                if not self._publication_step(plot_worker, self.merge_compatibility_changed.emit):
                    return
            if self._publication_step(plot_worker, self.trace_updated.emit) and has_cut_data:
                self._announce_marker()

        with self._render_publication(plot_worker, restore_cut, notify, restore_renderer=restore_cut):
            if not self._refresh_publication_source_is_current(plot_worker, clear_display=restore_cut):
                return
            has_cut_data = self._draw_cut(transaction, plot_worker)
            if not self._refresh_publication_source_is_current(plot_worker, clear_display=restore_cut):
                return
            if not has_cut_data:
                self.show_status(f"Waiting for plottable data for {self.param.name}...", 5000)
                self.show_plot_state(
                    "Waiting for plottable cut data",
                    f"{self.param.name} has no cut data yet.",
                    kind="empty",
                )
                if not self._refresh_publication_source_is_current(plot_worker, clear_display=restore_cut):
                    return

            report = resolution_report(plot_worker.result)
            labels = []
            if self.__dict__.get("_cut_region"):
                labels.append("Zoomed")
            if report is not None and report.grid_label:
                labels.append(report.grid_label)
            self._cut_grid = ", ".join(labels)
            update_plot_title(self)
            self._refresh_publication_source_is_current(plot_worker, clear_display=restore_cut)


    @property
    def axis_options(self) -> dict:
        """
        Alter axis_options for correct data fetch from worker

        Returns
        -------
        dict
            The required axes data.

        """
        return {"x": self.axis_dropdown["x"].currentText(), "y": self.picker.option_box.currentText()}
        
    
    @QtCore.pyqtSlot(bool)
    def closeEvent(self, event):
        """
        Post close admin, emits to 2d main plot  to remove sweep cursor

        Parameters
        ----------
        unused byt reauired by slot
        
        """
        transaction = self.__dict__.get("_axis_change_transaction")
        if transaction is not None:
            self._finalize_axis_change(transaction, "failure")
        super().closeEvent(event)
        self.remove_sweep.emit(self.sweep_id)
        
###############################################################################
# Events/Slots
    
    def update_sweep(self, emit = True):
        """
        Refresh 1d plot when there is a change in parameter or value
        
        Parameters
        ----------
        emit : bool, optional
            Whether to emit a signal to parent 2d plot. The default is True.

        """
        self._draw_row(self.axis_data["x"])
        self.trace_updated.emit()
        if emit:
            self._announce_marker()


    @QtCore.pyqtSlot(int)
    def change_index(self, index):
        """
        Event handler for picker.slider changing value
        Changes index value of the fixed parameter and refreshes plot.

        Parameters
        ----------
        index : int
            Value slider was changed to.

        """
        # Update display box
        self.picker.text_box.setText(
            self.formatNum(self.fixed_indep_data[index])
            )
        
        # Update plot
        self.fixed_index = index
        self.update_sweep()
        
        self._set_param_axis_labels()


    def _cancel_current_refresh(self) -> None:
        worker = getattr(self, "worker", None)
        if worker is None or not getattr(worker, "running", False):
            return
        if getattr(worker, "is_cancelled", lambda: False)():
            return
        self._refresh_controller().request_cancel(worker)


    def _supersede_axis_change(self) -> None:
        transaction = self.__dict__.get("_axis_change_transaction")
        if transaction is None:
            return
        worker = transaction.worker
        self._finalize_axis_change(transaction, "failure")
        if worker is not None and getattr(worker, "running", False):
            controller = self._refresh_controller()
            controller.retain_apply()
            controller.request_cancel(worker)


    def _begin_axis_change(
            self,
            requested_sweep: str,
            requested_fixed: str,
            ) -> None:
        if self._axis_change_blocked_by_apply():
            current = self._axis_change_transaction
            if current is None:
                self._set_axis_controls(self.sweep_indep, self.fixed_indep)
            else:
                self._set_axis_controls(current.requested_sweep, current.requested_fixed)
            return
        if self._refresh_publication is not None:
            self.supersede_pending_display()
        self._supersede_axis_change()
        try:
            prior = self._capture_axis_state()
        except Exception:
            self._set_axis_controls(self.sweep_indep, self.fixed_indep)
            raise
        self._axis_change_serial += 1
        transaction = _AxisChangeTransaction(
            identifier=self._axis_change_serial,
            prior=prior,
            requested_sweep=requested_sweep,
            requested_fixed=requested_fixed,
            )
        self._axis_change_transaction = transaction
        try:
            self._set_axis_controls(requested_sweep, requested_fixed)
            with blocked_signals(self.picker.slider):
                self.picker.slider.setEnabled(False)
            self.show_plot_state(
                "Updating cut axes",
                f"Loading {requested_sweep} at fixed {requested_fixed}.",
                kind="loading",
                )
            if self._refresh_controller().pending_apply is not None:
                self._load_navigation()
            else:
                self._cancel_current_refresh()
                self.refreshWindow(force=True)
        except Exception:
            self._finalize_axis_change(transaction, "failure")
            raise

        if self.__dict__.get("_axis_change_transaction") is not transaction:
            return
        if transaction.worker is not None:
            return
        if self._refresh_pending:
            transaction.owns_pending_refresh = prior.pending is None
            return
        self._finalize_axis_change(transaction, "failure")
            
    
    @QtCore.pyqtSlot(int)
    def change_fixed_param(self, index):
        """
        Event handler for fixed parameter dropdown selector. (picker.option_box)
        Updates the parameter on the x axis of the sweep and resets fixed 
        parameter index to 0.
        If the parameter changed to is the current sweep parameter, switches 
        them.

        Parameters
        ----------
        Unused but required by slot

        """
        del index
        requested_fixed = self.picker.option_box.currentText()
        requested_sweep = self.axis_dropdown["x"].currentText()
        transaction = self.__dict__.get("_axis_change_transaction")
        previous_fixed = (
            transaction.requested_fixed
            if transaction is not None
            else self.fixed_indep
            )
        if requested_fixed == requested_sweep:
            requested_sweep = previous_fixed
        self._begin_axis_change(requested_sweep, requested_fixed)
            
    
    @QtCore.pyqtSlot()
    def change_axis(self, key : str):
        """
        Event handler for x axis dropdown selector.
        Updates the parameter on the x axis of the sweep and resets fixed 
        parameter index to 0.
        If the parameter changed to is the current fixed parameter, switches 
        them.
        

        Parameters
        ----------
        key : str
            The key of which box to change. Will be x in all cases but required
            by definition in parent

        """
        del key
        requested_sweep = self.axis_dropdown["x"].currentText()
        requested_fixed = self.picker.option_box.currentText()
        transaction = self.__dict__.get("_axis_change_transaction")
        previous_sweep = (
            transaction.requested_sweep
            if transaction is not None
            else self.sweep_indep
            )
        if requested_sweep == requested_fixed:
            requested_fixed = previous_sweep
        self._begin_axis_change(requested_sweep, requested_fixed)
            
            
    @QtCore.pyqtSlot(int, float)
    def update_sweep_line(self, sweep_id, fixed_value):
        """
        Event handler for moving sweep cursor on source plot.

        Parameters
        ----------
        sweep_id : int
            The sweep id of the line moved. Confirms that this is the intened
            plot to adjust
        fixed_value : float
            The physical fixed-axis coordinate selected on the source plot.

        """
        if sweep_id != self.sweep_id:
            return

        if self.__dict__.get("_axis_change_transaction") is not None:
            # The cut slider is disabled while its axes load, but the parent
            # heatmap can still move the marker. Restore its committed position
            # without publishing old samples against the requested selectors.
            self._announce_marker()
            return

        self.fixed_value = float(fixed_value)
        if not getattr(self, "fixed_indep_data", np.asarray([])).size:
            return
        self.fixed_index = self._fixed_index_for_value(self.fixed_value)
        
        with blocked_signals(self.picker.slider):
            self.picker.slider.setValue(self.fixed_index)
        self.picker.text_box.setText(
            self.formatNum(self.fixed_indep_data[self.fixed_index])
            )
        
        # An independently refreshed heatmap may offer a coordinate this
        # cut has not loaded. Return the actual nearest sample to its marker.
        self.update_sweep(emit=float(self.fixed_indep_data[self.fixed_index]) != self.fixed_value)


    def _fixed_index_for_value(self, value: float) -> int:
        values = np.asarray(self.fixed_indep_data, dtype=float)
        finite = np.flatnonzero(np.isfinite(values))
        if finite.size == 0:
            return 0
        nearest = int(np.argmin(np.abs(values[finite] - float(value))))
        return int(finite[nearest])

    
class fixed_var_picker(qtw.QWidget):
    """
    A custom QWidget which contains other widgets to interact with and control
    the static/fixed parameter of the heat map while viewing the 1d sweep.
    
    Contains:
        self.option_box: Changing the fixed parameter
        self.slider: change which value the plot is looking at
        self.text_box: visual display of current sweep value
        
    Note, uses custom HBoxLayout to set up context menu within dock widget.
    See qplot.windows._widgets.toolbar
    """
    
    
    def __init__(self, main, items):
        super().__init__()
        
        layout = qtw.QVBoxLayout(self)
        
        # Set up layouts with customised context menus
        row_1 = main.axes_dock.HBox_context(main.axes_dock.event_filter)
        row_2 = main.axes_dock.HBox_context(main.axes_dock.event_filter)
        
        row_1.addWidget(qtw.QLabel("Fixed Variable: "))
        
        # Create box to change paramater
        self.option_box = expandingComboBox()
        self.option_box.setToolTip("Choose the coordinate held fixed while viewing a cut through the heatmap.")
        self.option_box.addItems(items)
        row_1.addWidget(self.option_box)
        
        # Switches fixed parameter
        self.slider = qtw.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider.setToolTip("Move through the recorded values of the fixed coordinate.")
        self.slider.setTickPosition(qtw.QSlider.TickPosition.TicksBelow)
        row_2.addWidget(self.slider)
        
        # Update user to change
        self.text_box = qtw.QLineEdit()
        self.text_box.setToolTip("Recorded value of the fixed coordinate for the displayed cut.")
        self.text_box.setReadOnly(True)
        self.text_box.setMaximumWidth(main._label_width)
        row_2.addWidget(self.text_box)

        layout.addLayout(row_1)
        layout.addLayout(row_2)
