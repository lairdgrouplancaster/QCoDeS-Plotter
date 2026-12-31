from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from time import perf_counter
from typing import TYPE_CHECKING, Any

from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw

from qplot.datahandling.qcodes_cache import (
    cache_has_no_written_data,
    cache_is_live,
    set_cache_dataset_completed,
    set_cache_parameter_synchronized,
    update_cache_parameter_data,
)
from qplot.datahandling.trusted_live_service import trusted_reader_unavailable
from qplot.datahandling.trusted_plot import TrustedPlotDataset
from qplot.diagnostics import log_exception
from qplot.tools.heatmap_resolution import planned_binning_status
from qplot.tools.operation_registry import OperationQuantity, OperationValidationError
from qplot.tools.plot_result import PlotLoadResult

from ._complex_plots import configured_complex_mode, sync_complex_axes
from ._dataset_handle import DatasetKey, dataset_key_change_notice
from ._plot_host import PlotHost
from ._plot_lifetime import PlotLifetime
from ._plot_publication import (
    DisplaySamples,
    DisplaySync,
    PlotPublicationOwner,
    PlotSnapshot,
    RefreshPublication,
    RefreshSkipped,
)
from ._plot_refresh_controller import PlotRefreshController, PlotRefreshRequest
from ._refresh_interval import refresh_interval_value, set_refresh_interval
from ._source_consumer import attached_plot_sources

if TYPE_CHECKING:
    from qplot.datahandling.complex_data import ComplexSamples

    from ._dataset_registry import DatasetView
    from ._plot_refresh_ui import PlotWorkerRegistry
    from ._widgets.operations import OperationsState

    class _PlotRefreshBase(PlotHost, qtw.QMainWindow):
        _dataset_holder: Mapping[DatasetKey, DatasetView]
        _dataset_key: DatasetKey
        _last_error_text: str | None
        _requested_complex_mode: Any
        _live: bool
        axis_data: dict[str, Any]
        axis_param: dict[str, Any]
        config: Any
        dataGrid: Any
        display_param: Any
        ds: Any
        end_wait: Any
        last_ds_len: int
        lines: dict[Any, Any]
        monitor: QtCore.QTimer
        oper_widget: Any
        param: Any
        param_dict: dict[str, Any]
        spinBox: qtw.QDoubleSpinBox
        threadPool: QtCore.QThreadPool
        visible: bool

        @property
        def axis_options(self) -> dict[str, str]: ...

        def _bind_viewport_request(
            self, request: PlotRefreshRequest, full: dict[str, tuple[float, float]],
        ) -> PlotRefreshRequest: ...

        def _set_param_axis_labels(self) -> None: ...
        def monitorIntervalChanged(self, interval: float) -> None: ...
else:
    class _PlotRefreshBase(PlotHost):
        pass


def _automatic_reader_issue(dataset: Any) -> str | None:
    # A retained plot can belong to a different reader from the run table.
    if isinstance(dataset, TrustedPlotDataset):
        if trusted_reader_unavailable(dataset.service):
            return "Trusted reader unavailable. Reopen the database and plot."
        return dataset.service.monitoring_issue
    return None


def plot_refresh_required(source: Any) -> bool:
    """Return whether a source plot still needs live/final refresh work."""

    predicate = getattr(source, "_refresh_monitor_required", None)
    if callable(predicate):
        return bool(predicate())

    dataset = getattr(source, "ds", None)
    return bool(getattr(dataset, "running", False))


def overlay_waiting_for_worker(source: Any, *, source_ready: bool) -> bool:
    """A retained source can outlive its worker and still have accepted data."""
    # A host can change axes while its source is loading a replacement.
    # Reorient its stable, already published samples until the new ones arrive.
    if isinstance(source, PlotRefreshMixin) and source.overlay_source_ready and source.displayed_operations is not None:
        return False
    worker = getattr(source, "worker", None)
    return not source_ready and bool(getattr(worker, "running", False))


class PlotRefreshMixin(_PlotRefreshBase):
    """
    Worker-backed plot refresh orchestration shared by plot windows.

    """

    complex_samples: "ComplexSamples | None" = None
    is_frozen_plot = False
    _display_snapshot: type[PlotSnapshot] = PlotSnapshot
    # Standalone plots have a Qt pool but no main-window lifetime to track.
    plot_workers: "PlotWorkerRegistry | None" = None
    preview_sink: Callable[[PlotLoadResult], None] | None = None
    _plot_refresh_controller: PlotRefreshController | None = None
    _plot_publication_owner: PlotPublicationOwner | None = None

    _source_lifetime: PlotLifetime | None = None

    @property
    def source_lifetime(self) -> PlotLifetime:
        if self._source_lifetime is None:
            self._source_lifetime = PlotLifetime()
        return self._source_lifetime

    @property
    def has_source_owner(self) -> bool:
        """Closure releases the window's interest, but may leave dependent plots."""
        return not self.is_closed or self.source_lifetime.consumer_count > 0

    def _publication_owner(self) -> PlotPublicationOwner:
        if self._plot_publication_owner is None:
            self._plot_publication_owner = PlotPublicationOwner()
        return self._plot_publication_owner

    @property
    def _refresh_publication(self) -> RefreshPublication | None:
        return self._publication_owner().current

    @property
    def _qplot_publication_generation(self) -> int:
        return self._publication_owner().generation

    @property
    def display_synchronized(self) -> bool:
        return self._publication_owner().display is not DisplaySync.PENDING

    @property
    def display_uses_direct_sql(self) -> bool:
        return self._publication_owner().display is DisplaySync.DIRECT_SQL

    def refresh_loading(self) -> None:
        if not getattr(self.ds, "running", False):
            self._publication_owner().await_display()

    def _refresh_controller(self) -> PlotRefreshController:
        if self._plot_refresh_controller is None:
            from ._plot_refresh_ui import PlotRefreshUi

            self._plot_refresh_controller = PlotRefreshController(PlotRefreshUi(self))
        return self._plot_refresh_controller

    @property
    def refresh_blocks_retirement(self) -> bool:
        """Keep a closed Qt receiver alive through startup and nested feedback."""
        controller = self._plot_refresh_controller
        return controller is not None and controller.blocks_retirement

    @property
    def plot_retry_required(self) -> bool:
        """Automatic updates are paused until the user retries the plot."""
        return self._refresh_controller().retry_required

    @property
    def plot_update_failed(self) -> bool:
        """A source update failed without a subsequent accepted display."""
        return self._refresh_controller().update_failed

    @property
    def worker(self) -> Any:
        worker = self._refresh_controller().worker
        if worker is None:
            raise AttributeError("This plot has no refresh worker.")
        return worker

    @property
    def _refresh_pending(self) -> bool:
        return self._refresh_controller().pending is not None

    @property
    def _refresh_pending_force(self) -> bool:
        return self._refresh_controller().pending is True

    @property
    def _refresh_pending_scheduled(self) -> bool:
        return self._refresh_controller().scheduled

    def _reset_refresh_views(self) -> None:
        """Stop any dependent timers and reset their presentation."""

    def cancel_plot_refresh(self) -> None:
        """Stop the monitor and retire only the job that owned it on entry."""
        monitor = self.__dict__.get("monitor")
        if monitor is not None:
            monitor.stop()
        controller = self._refresh_controller()
        worker = controller.worker
        generation = controller.generation
        try:
            self._reset_refresh_views()
        finally:
            if generation == controller.generation:
                controller.cancel()
                if worker is not None:
                    self._rollback_refresh_publication(worker)


    def _refresh_publication_for(self, worker: Any) -> RefreshPublication | None:
        return self._publication_owner().for_worker(worker)

    def _can_process_refresh(self) -> bool:
        """Return whether this window still has an active dataset owner."""

        if not self.__dict__.get("_plot_setup_complete", True) or not self.has_source_owner:
            return False
        if not self.is_closed:
            return True
        # A retained plot also needs a matching, still-owned dataset lease.
        handle = self._dataset_holder.get(self._dataset_key)
        return handle is not None and handle.users > 0


    def can_refresh_source(self) -> bool:
        """Require a retained plot owner before checking the selected source."""
        return self._can_process_refresh() and self._source_database_is_current()

    def _source_database_change(self) -> tuple[str, str] | None:
        """Retain the affected path and reason even if a callback restores the source."""
        dataset_key = self.__dict__.get("_dataset_key")
        if not isinstance(dataset_key, DatasetKey) or not dataset_key.database_path:
            return None
        reason = dataset_key_change_notice(dataset_key)
        return None if reason is None else (dataset_key.database_path, reason)


    def _source_database_is_current(self) -> bool:
        """Stop before a replaced main, WAL, or SHM can back this plot."""

        change = self._source_database_change()
        if change is None:
            return True
        self._retire_changed_source(*change)
        return False


    def _retire_changed_source(self, database_path: str, reason: str) -> None:
        self.cancel_plot_refresh()
        self.show_status(f"{reason}. Closing affected plots.", 5000)
        self.show_plot_state(
            reason,
            "qPlot is closing affected plots to avoid mixing data.",
            kind="info",
        )
        replacement_signal = getattr(self, "database_replaced", None)
        emit = getattr(replacement_signal, "emit", None)
        if callable(emit):
            emit(str(database_path))


    def _begin_refresh_publication(self, worker: Any) -> RefreshPublication:
        return self._publication_owner().begin(
            worker, self.__dict__, cache=getattr(self.ds, "cache", None),
            parameter_name=self.param.name,
            snapshot=self._display_snapshot,
        )

    def supersede_pending_display(self) -> None:
        self._publication_owner().supersede(self.__dict__)

    def refresh_settled(self, worker: Any) -> None:
        """Finish dependent transactions even if admission failed after startup."""

    @property
    def _display_stable(self) -> bool:
        return self._publication_owner().display_stable

    @property
    def overlay_source_ready(self) -> bool:
        """Even a synchronous trace_updated can arrive mid-render during an axis swap."""
        return self._display_stable

    def require_stable_display(self) -> None:
        if not self._display_stable:
            raise ValueError("Wait for the plot to finish drawing before exporting.")

    def _restore_display_labels(self) -> None:
        if "axis_param" in self.__dict__:
            self._set_param_axis_labels()
            self._update_coordinate_context()
        if "complex_samples" in self.__dict__ and self.complex_samples is not None:
            sync_complex_axes(self)

    def _record_refresh_cache_publication(self, worker: Any) -> None:
        self._publication_owner().record_cache(worker)

    def _rollback_refresh_publication(self, worker: Any, *, replaced: bool = False) -> None:
        # A label or cursor callback may abort after the new units have
        # reached Qt, even before the concrete renderer starts drawing.
        owner = self._publication_owner()
        publication = owner.for_worker(worker)
        if publication is None:
            return
        rolled_back = owner.rollback(worker, self._refresh_controller().worker, self.__dict__, restore=not replaced)
        if replaced and rolled_back and publication.restore_renderer is not None:
            try:
                owner.restore_display(self._restore_display_labels)
            except Exception as error:
                if self._source_database_change() is None:
                    raise
                # The replacement guard must still retire the invalid source.
                # Capture remains disabled until the next accepted publication.
                log_exception("Cannot restore labels after database replacement", error, __name__)

    def _refresh_publication_source_is_current(
            self,
            worker: Any,
            *,
            clear_display=None,
            ) -> bool:
        """Guard one cache/display publication boundary and fail closed."""

        controller = self._refresh_controller()
        if not controller.current_worker(worker) or getattr(worker, "is_cancelled", lambda: False)():
            self._rollback_refresh_publication(worker)
            # The owner has restored the last accepted renderer or a
            # replacement already owns it. Neither may be cleared here.
            if controller.current_worker(worker):
                controller.record_display_outcome(worker, committed=False)
                self.show_plot_state("Plot load cancelled")
            return False

        change = self._source_database_change()
        if change is None:
            return True
        self._rollback_refresh_publication(worker, replaced=True)
        if worker is controller.worker and callable(clear_display):
            clear_display()
        if worker is controller.worker:
            self._retire_changed_source(*change)
        return False


    def _committed_display(self, publication: RefreshPublication | None) -> bool:
        """A dependent view may observe only the latest accepted job and display."""
        return (publication is not None and self._publication_owner().committed(publication)
                and self._refresh_controller().current_worker(publication.worker)
                and not getattr(publication.worker, "is_cancelled", lambda: False)())

    def _commit_refresh_publication(
            self, worker: Any, *, preview_ready: bool = False,
            clear_display: Callable[[], None] | None = None,
            ) -> None:
        """Release rollback state after the concrete display committed."""

        publication = self._refresh_publication_for(worker)
        if publication is None or publication.completing:
            return
        if not self._refresh_publication_source_is_current(worker, clear_display=clear_display):
            return
        publication.completing = True
        self._complete_plot_publication(worker)
        if not self._refresh_publication_source_is_current(worker, clear_display=clear_display):
            return
        controller = self._refresh_controller()
        request = controller.request
        assert request is not None
        state = request.operation_state
        previous = self.displayed_operations
        if not self._publication_owner().commit(publication, controller.worker, state):
            return
        if state is not None:
            self.oper_widget.accept_state(state)
        controller.record_display_outcome(worker, committed=True)
        if not self._committed_display(publication):
            return
        self._display_committed(publication)
        if not self._committed_display(publication):
            return
        if "source_annotation" in self.__dict__ and state != previous:
            # The renderer can signal while the previous processing is still
            # authoritative. Publish the new description only after commit.
            self._update_plot_annotation()
        publish_preview = self.preview_sink
        result = getattr(worker, "result", None)
        if (
            preview_ready
            and self._committed_display(publication)
            and result is not None
            and publish_preview is not None
            and not getattr(worker, "operations", None)
            and getattr(worker, "heatmap_axis_ranges", None) is None
            and self._source_database_change() is None
        ):
            try:
                publish_preview(result)
            except Exception as error:
                # A supplementary image must never turn a successful plot
                # publication into a plot load failure.
                log_exception("Plot preview reuse failed", error, __name__)

    def _publication_step(self, worker: Any, callback: Callable[[], Any]) -> bool:
        """Fence a dependent-view callback that can replace the current job."""
        if not self._refresh_publication_source_is_current(worker):
            return False
        callback()
        return self._refresh_publication_source_is_current(worker)

    def refresh_worker_will_start(self, worker: Any) -> None:
        """Bind dependent controls after successful setup, before submission."""

    def _prepare_plot_publication(self, worker: Any, result: PlotLoadResult) -> None:
        """Stage dependent state before the renderer sees new samples."""

    def _update_coordinate_context(self, label: Any = None) -> None:
        """Update coordinate feedback when the plot has a cursor toolbar."""

    def _complete_plot_publication(self, worker: Any) -> None:
        """Renderer-specific dependent views finish before the publication commits."""

    def _display_committed(self, publication: RefreshPublication) -> None:
        """Synchronise linked controls before publishing previews or overlays."""

    @contextmanager
    def _render_publication(
            self, worker: Any, clear_display: Callable[[], None], notify: Callable[[], None],
            *, restore_renderer: Callable[[], None],
            finish_renderer: Callable[[], bool] | None = None,
            ) -> Iterator[None]:
        """Separate accepted display outcomes from interrupted rendering.

        A normal early return may display an empty or unsupported-data message.
        An exception must not commit that partial renderer. Source rejection
        keeps its stronger cache rollback and replacement-recovery behaviour.
        """
        controller = self._refresh_controller()
        direct = not controller.publishing(worker)
        publication = self._refresh_publication_for(worker)
        if publication is not None:
            publication.restore_renderer = restore_renderer
        try:
            yield
            if self._refresh_publication_for(worker) is not None:
                preview_ready = finish_renderer() if finish_renderer is not None else False
                self._commit_refresh_publication(worker, preview_ready=preview_ready, clear_display=clear_display)
            # Overlays can synchronously export a cut or start another refresh.
            # Only announce a fully committed, still current display.
            if (self._publication_owner().committed(publication)
                    and self._refresh_publication_source_is_current(worker)):
                notify()
        except Exception:
            if self._refresh_publication_source_is_current(worker, clear_display=clear_display):
                if self._publication_owner().render_failed(worker, controller.worker, self.__dict__):
                    clear_display()
            raise
        finally:
            if publication is not None:
                publication.restore_renderer = None
            overlay = self.__dict__.get("plot_state_overlay")
            if overlay is not None:
                overlay.finish(worker)
            if direct:
                controller.finish_direct(worker)
                if controller.current_worker(worker):
                    self._ensure_refresh_monitor()

    def _refresh_monitor_required(self, dataset: Any | None = None) -> bool:
        """Keep polling until this plot has committed its terminal display."""

        # A running measurement must also wait for an explicit retry.
        if not self._refresh_controller().allows_refresh(automatic=True):
            return False
        if dataset is None:
            dataset = self.ds
        if _automatic_reader_issue(dataset):
            return False
        if getattr(dataset, "running", False):
            return True

        display = self._publication_owner().display
        if display is DisplaySync.PENDING:
            return True
        cache = getattr(dataset, "cache", None)
        # Both committed paths required a bound parameter at publication.
        return cache is not None and not display.current(cache, self.param.name)

    def _ensure_refresh_monitor(self) -> None:
        """Restart polling when a terminal worker/display remains pending."""

        if not self._can_process_refresh():
            return
        try:
            dataset = self.ds
        except (AttributeError, KeyError, RuntimeError):
            return
        if not self._refresh_monitor_required(dataset):
            return

        state = self.__dict__
        monitor = state.get("monitor")
        spin_box = state.get("spinBox")
        if monitor is None or spin_box is None:
            return
        is_active = getattr(monitor, "isActive", None)
        if callable(is_active) and is_active():
            return
        self.monitorIntervalChanged(refresh_interval_value(spin_box))

    def show_operation_error(self, message: str) -> None:
        self.show_status(message, 10_000)
        self.show_plot_state("Operations not applied", message, kind="error")

    def _axis_change_blocked_by_apply(self, *, swap_grid: Mapping[str, str] | None = None) -> bool:
        """Keep incompatible selectors on the input the calculation still needs."""
        state = self._refresh_controller().pending_apply
        if state is None or state.cut_input_x is not None:
            return False
        # An ordinary cut changes its varying coordinate. A direct signal
        # limit survives, but a cut or fixed operation would change input.
        if self.oper_widget.operation_kind == "sweeper" and state == state.transposed("sweeper"):
            return False
        if swap_grid is not None:
            # Ordinary heatmaps recalculate in screen coordinates. Check
            # that any limit would still operate on the original quantity.
            try:
                self._bind_operation_input(state, configured_complex_mode(self), axes=swap_grid)
            except OperationValidationError:
                pass
            else:
                return False
        self.show_status("Wait for Apply/Refresh to finish before changing axes.", 10_000)
        return True

    @property
    def displayed_operations(self) -> "OperationsState | None":
        """Read the accepted calculation, including during a pending replacement."""
        return self._publication_owner().operations

    @property
    def processing_description(self) -> str:
        state = self.displayed_operations
        return state.description(self.oper_widget.operation_kind) if state and state.entries else ""

    def operation_quantity(
        self, state: "OperationsState", mode: str, result: PlotLoadResult | None = None,
    ) -> OperationQuantity | None:
        """Use actual array samples to identify a projected measurement."""
        samples = result.complex_samples if result is not None else self.complex_samples
        if self.param.type == "array" and result is None and self.displayed_operations is None:
            # A promoted setpoint limit cannot tell us whether the other
            # axis contains complex samples. Validate on the returned data.
            if state.limit_quantity is not None:
                return None
            if self.oper_widget.protects_quantity(state):
                raise OperationValidationError("Wait for the first plot before applying a limit.")
        complex_input = self.param.type == "complex" or samples is not None
        return OperationQuantity(self.param.name, mode if complex_input else None)

    def _bind_operation_input(
        self, state: "OperationsState", mode: str, result: PlotLoadResult | None = None,
        *, axes: Mapping[str, str] | None = None,
    ) -> "OperationsState":
        if not state.entries:
            return state
        measured = self.operation_quantity(state, mode, result)
        if measured is None:
            return state
        return state.for_input(self.oper_widget.operation_kind, self.axis_options if axes is None else axes, measured)

    def submit_operations(self, state: "OperationsState") -> None:
        """Queue the validated click, retaining its physical input until admission."""
        if not self.can_refresh_source():
            return
        controller = self._refresh_controller()
        if controller.busy:
            try:
                state = self._bind_operation_input(state, configured_complex_mode(self))
            except OperationValidationError as error:
                self.show_operation_error(str(error))
                return
            controller.queue(submission=state)
            self.show_status("Refresh queued after the current load.", 3000)
            return
        controller.restore_pending(False)
        self.monitor.stop()
        self.load_data(submission=state)

    def _load_navigation(self, *, automatic: bool = False) -> None:
        """Redirect a pending click, leaving ordinary passive reads on published data."""
        controller = self._refresh_controller()
        submission = controller.pending_apply
        if submission is not None:
            controller.restore_pending(False)
        self.load_data(automatic=automatic, submission=submission)

    def load_data(
            self,
            wait_on_thread: bool = False,
            *,
            automatic: bool = False,
            submission: "OperationsState | None" = None,
            force_sql_heatmap: bool = False,
            heatmap_axis_ranges: dict[str, tuple[float, float]] | None = None,
            heatmap_full_axis_ranges: dict[str, tuple[float, float]] | None = None,
            status_message: str | None = None,
            ) -> bool:
        """
        Produces a worker for loading/refreshing the dataset.
        Then adds the worker to the threadPool queue to work.

        Can use wait_on_thread=True to force main thread to wait for callback.
        Recommend to avoid where possible, as effects all windows.

        Parameters
        ----------
        wait_on_thread : bool, optional
            If true uses an QEventLoop to stop main code from running until
            worker has finished its task. The default is False.

        """
        if not self.can_refresh_source():
            return False

        controller = self._refresh_controller()
        applying = submission is not None
        try:
            if submission is not None:
                operations = self.oper_widget.get_data(submission)
            else:
                operations = self.oper_widget.get_data()
                submission = self.oper_widget.applied_state
            mode = configured_complex_mode(self)
            state = self._bind_operation_input(submission, mode) if submission is not None else None
        except OperationValidationError as error:
            if controller.busy:
                # A redirected cut can change quantity before the previous
                # calculation finishes. Neither request may now publish.
                self.cancel_plot_refresh()
            self.show_operation_error(str(error))
            return False

        request = PlotRefreshRequest(
            tuple(operations), force_sql_heatmap, heatmap_axis_ranges,
            status_message=status_message, automatic=automatic,
            operation_state=state, complex_mode=mode,
        )
        if heatmap_full_axis_ranges is not None:
            request = self._bind_viewport_request(request, heatmap_full_axis_ranges)
        # Connect before submission, and do not enter a nested loop when a
        # synchronous completion or failed startup already settled the job.
        hold_up = QtCore.QEventLoop() if wait_on_thread else None
        if hold_up is not None:
            self.end_wait.connect(hold_up.quit)
        try:
            launched = controller.start(request, applying=applying)
            if hold_up is not None and launched and controller.busy:
                hold_up.exec()
            return launched
        finally:
            if hold_up is not None:
                self.end_wait.disconnect(hold_up.quit)


    def set_shared_refresh_interval(self, interval: float) -> None:
        """Apply a main-window change without withdrawing a manual refresh or Apply."""
        set_refresh_interval(self.spinBox, interval)
        if interval <= 0:
            self._refresh_controller().discard_automatic()
        self.monitorIntervalChanged(interval)

    @QtCore.pyqtSlot()
    def refresh_plot_data(self) -> None:
        """Manually reload each source whose data is shown in this plot."""
        if not self._can_process_refresh():
            return
        for source in (self, *attached_plot_sources(self)):
            source.refreshWindow(force=True)


    @QtCore.pyqtSlot()
    def refreshWindow(self, force: bool = False) -> None:
        """
        Event handler for monitor timeout and other refresh sources.

        Check whether refresh should be done and attempts to refresh plot.

        Parameters
        ----------
        force : bool, optional
            Forces a refresh regarless of checks. The default is False.

        """
        self.monitor.stop()
        if not self.can_refresh_source():
            return

        if not self._refresh_controller().allows_refresh(automatic=not force):
            return
        if not force and (issue := _automatic_reader_issue(self.ds)):
            self.show_status(issue, 0)
            return

        retry = False
        dataset = None

        try:
            dataset = self.ds
            current_ds_len = dataset.number_of_results

            if self._refresh_controller().busy:
                self._queue_pending_refresh(force=force)
                if force:
                    self.show_status("Refresh queued after the current load.", 3000)
                return

            # Retry the initial read without rebuilding existing renderers.
            if self._refresh_controller().worker is None:
                self.load_data(automatic=not force)
                retry = True
                return

            # Check if new data has been added to the dataset
            if current_ds_len != self.last_ds_len or force:
                self.load_data(automatic=not force)

            elif self._refresh_monitor_required(dataset):
                # Source completion is global, but this parameter/cache/display
                # may still need its own successful terminal refresh.
                self.load_data(automatic=True)

        except Exception:
            retry = True
            raise

        finally:  # Ran after return or otherwise

            # restart monitor
            if retry or (
                    dataset is not None
                    and self._refresh_monitor_required(dataset)
                    ):
                self.monitorIntervalChanged(refresh_interval_value(self.spinBox))

            # restard monitor if any subplots are live
            elif dataset is not None:
                lines = self.__dict__.get("lines")
                if isinstance(lines, dict) and lines:
                    main_line = self.__dict__.get("line")
                    for subplot in lines.values():
                        if subplot is main_line:
                            continue
                        source = getattr(subplot, "from_win", None)
                        running = (
                            plot_refresh_required(source)
                            if source is not None
                            else bool(getattr(subplot, "running", False))
                            )
                        subplot.running = bool(running)
                        if running:
                            self.monitorIntervalChanged(refresh_interval_value(self.spinBox))
                            break


    def _schedule_pending_refresh(self) -> None:
        self._refresh_controller().schedule_pending()

    def _queue_pending_refresh(self, *, force: bool = False) -> None:
        self._refresh_controller().queue(force=force)

    def _run_pending_refresh(self) -> None:
        self._refresh_controller().run_pending()


    @QtCore.pyqtSlot(bool)
    def refreshPlot(
            self,
            finished: bool = True,
            worker: Any | None = None,
            ) -> bool | None:
        """
        Produces a shallow copy of data produced by worker.
        This is inhertited by plot<1/2>d to actually use the loaded data.

        Parameters
        ----------
        finished : bool
            In the event the worker had to abort, finished is False and refresh
            is not ran.

        """
        controller = self._refresh_controller()
        if worker is None:
            worker = controller.worker
        if worker is None:
            return False
        if not controller.current_worker(worker):
            controller.finish_direct(worker)
            return False

        direct = not controller.publishing(worker)
        if not self.can_refresh_source() or not controller.current_worker(worker):
            if direct:
                controller.finish_direct(worker)
                if controller.current_worker(worker):
                    self.end_wait.emit()
            return False

        try:
            if getattr(worker, "is_cancelled", lambda: False)():
                self.show_plot_state("Plot load cancelled")
                return False

            if not finished:  # error in worker
                limitation = controller.display_limitation
                self.show_plot_state(
                    "Cannot display heatmap" if limitation else "Plot load failed",
                    limitation or "Check the diagnostic log for details.",
                    kind="error",
                    )
                return False

            result: PlotLoadResult | None = worker.result
            if result is None:
                raise RuntimeError("The completed plot worker has no result.")
            if (result.complex_samples is not None
                    and not self.is_frozen_plot
                    and worker.complex_mode != configured_complex_mode(self)):
                controller.queue(force=True, submission=controller.pending_apply)
                return False
            request = controller.request
            state = request.operation_state if request is not None else None
            if state is not None and state.limit_quantity is not None and self.param.type == "array":
                try:
                    self._bind_operation_input(state, worker.complex_mode, result)
                except OperationValidationError as error:
                    self.show_operation_error(str(error))
                    return False
            publication = self._begin_refresh_publication(worker)
            # Update qcodes dataset variables if db read happened
            cache_update = result.cache_update
            if cache_update is not None:
                cache = self.ds.cache
                name = self.param.name

                cache_updated = update_cache_parameter_data(
                    cache,
                    name,
                    cache_update.read_status,
                    cache_update.write_status,
                    cache_update.data,
                    dataset_completed=result.dataset_completed,
                    )
                if not cache_updated:
                    controller.queue(submission=controller.pending_apply)
                    raise RefreshSkipped("A newer refresh finished first. Synchronising this plot...")

                self._record_refresh_cache_publication(worker)
                if not self._refresh_publication_source_is_current(worker):
                    return False

                if not cache_has_no_written_data(cache):
                    self._live = False

            if (
                    result.dataset_completed is True
                    and cache_is_live(self.ds.cache)
                    ):
                # An in-memory live cache is already authoritative; no database
                # cache commit is needed before its terminal display refresh.
                set_cache_parameter_synchronized(
                    self.ds.cache,
                    self.param.name,
                    True,
                    )

            elapsed = perf_counter() - worker.started_at

            binning_status = planned_binning_status(
                getattr(result, "heatmap_planned_binning", None),
                getattr(result, "heatmap_downsample_info", None),
            )
            if result.loaded_from_sql_heatmap:
                loaded_points = result.loaded_point_count
                reduction = result.heatmap_downsample_info or {}
                # A grouped read can return one reading per cell. A buffered
                # read can load all readings before reducing the display.
                if result.aggregated_heatmap_source and reduction.get("source_aggregated"):
                    point_text = (
                        f"{loaded_points:,} aggregated cells"
                        if loaded_points is not None
                        else "aggregated cells"
                        )
                else:
                    sampled = result.sampled_heatmap_source or bool(reduction.get("source_sampled"))
                    point_kind = "sampled points" if sampled else "points"
                    point_text = (
                        f"{loaded_points:,} {point_kind}"
                        if loaded_points is not None
                        else point_kind
                        )
                self.show_status(
                    f"Loaded {point_text} in {elapsed:.2f} s"
                    + binning_status,
                    5000,
                    )
            else:
                loaded_points = result.loaded_point_count
                if loaded_points is None:
                    loaded_points = result.dataset_length_at_start
                if loaded_points is None:
                    loaded_points = self.ds.number_of_results
                self.show_status(
                    f"Loaded {loaded_points:,} points in {elapsed:.2f} s"
                    + binning_status,
                    5000,
                    )
            if not self._refresh_publication_source_is_current(worker):
                return False
            dataset_length = result.dataset_length_at_start
            if dataset_length is None:
                dataset_length = self.ds.number_of_results
            self.last_ds_len = dataset_length
            if isinstance(self.ds, TrustedPlotDataset):
                self.ds.number_of_results = max(self.ds.number_of_results, dataset_length)
            overlay = self.__dict__.get("plot_state_overlay")
            if overlay is not None:
                overlay.rendering(worker)
            else:
                self.hide_plot_state()
            if not self._refresh_publication_source_is_current(worker):
                return False
            # Loading feedback can export the displayed plot or decline a
            # candidate. Keep the previous samples and units together until
            # those callbacks have returned.
            self._prepare_plot_publication(worker, result)
            if not self._refresh_publication_source_is_current(worker):
                return False
            DisplaySamples.from_result(result, self.param).install(self.__dict__)
            # Label changes can synchronously export or start another read
            # before a concrete renderer has even touched the graphics item.
            publication.restore_renderer = self._restore_display_labels
            self._set_param_axis_labels()
            if not self._refresh_publication_source_is_current(worker):
                return False
            self._update_coordinate_context()
            if not self._refresh_publication_source_is_current(worker):
                return False
            sync_complex_axes(self)
            if not self._refresh_publication_source_is_current(worker):
                return False
            if (
                    result.loaded_from_sql_heatmap
                    and result.dataset_completed is True
                ):
                # Direct SQL heatmaps intentionally bypass the QCoDeS cache.
                # Publish the global source observation here; the concrete
                # heatmap publishes its per-plot state only after rendering.
                set_cache_dataset_completed(self.ds.cache, True)
            publication.prepare_display(result)
            self._record_refresh_cache_publication(worker)
            if not self._refresh_publication_source_is_current(worker):
                return False
            return True

        except RefreshSkipped as err:
            # Retire the candidate before feedback can trigger a nested refresh.
            if not self._refresh_publication_source_is_current(worker):
                return False
            self._rollback_refresh_publication(worker)
            self.show_status(f"Refresh skipped: {err}", 10_000)
            if not self._refresh_publication_source_is_current(worker):
                return False
            self.show_plot_state("Refresh skipped", str(err), kind="info")
            if not self._refresh_publication_source_is_current(worker):
                return False
            return None

        except Exception:
            # The concrete 1D/2D callback is not entered when the base
            # publication raises.  Roll back an owned partial publication here;
            # a source mismatch performs the same rollback and recovery inside
            # the guard, while lost ownership leaves the newer callback alone.
            if self._refresh_publication_for(worker) is not None:
                if not self._refresh_publication_source_is_current(worker):
                    return False
                self._rollback_refresh_publication(worker)
            if direct and controller.current_worker(worker):
                self.show_plot_state("Plot display failed", kind="error")
            raise

        finally:
            if direct:
                controller.finish_direct(worker)
                if controller.current_worker(worker):
                    self.end_wait.emit()
                    if controller.current_worker(worker):
                        if self._refresh_publication_for(worker) is None:
                            self._ensure_refresh_monitor()
                        self._schedule_pending_refresh()


    @QtCore.pyqtSlot(Exception)
    def err_raiser(self, err: Exception, worker: Any | None = None) -> None:
        if not self._can_process_refresh():
            return
        if worker is not None and (not self._refresh_controller().current_worker(worker)
                                   or getattr(worker, "is_cancelled", lambda: False)()):
            return

        if worker is not None and getattr(worker, "database_replaced", False):
            # A transient writer journal may already have disappeared when
            # the GUI checks the retained source again. Keep the diagnostic.
            log_exception("Plot source changed during read", err, __name__)
            self._source_database_is_current()
            return

        message = f"{type(err).__name__}: {err}"
        log_exception("Plot worker error", err, __name__)
        self.show_status(f"Worker error: {message}", 10_000)
        self.show_plot_state("Plot load failed", message, kind="error")

        if message == self._last_error_text:
            return

        self._last_error_text = message
        self.show_error("Plot Error", "A plot worker failed.", message)


    @QtCore.pyqtSlot(str)
    def worker_printer(self, fstr: str, worker: Any | None = None) -> None:
        if not self._can_process_refresh():
            return

        if worker is not None and worker is not self.worker:
            return

        # Worker print() often does not work, so done through event handlers
        self.show_status(fstr, 5000)
        print(fstr)
