"""Qt connections and presentation for the plot-refresh controller."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from time import perf_counter
from typing import TYPE_CHECKING, Any

from PyQt6 import QtCore

from qplot.diagnostics import log_exception
from qplot.tools import loader
from qplot.tools.heatmap_resolution import (
    FULL_HEATMAP_POINTS_KEY,
    HEATMAP_GRID_CELLS_KEY,
)
from qplot.tools.worker import retire_plot_worker

from ._complex_plots import configured_complex_mode
from ._export_sources import DatabaseSourceOwner
from ._plot_refresh_controller import PlotRefreshRequest, PlotRefreshSession

if TYPE_CHECKING:
    from ._plot_refresh import PlotRefreshMixin
    from ._widgets.operations import OperationsState

START_RETRY_HINT = "Refresh the plot to retry."


class PlotWorkerRegistry:
    """Retain submitted work independently of the initiating Qt window."""

    def __init__(self) -> None:
        self._workers: set[DatabaseSourceOwner] = set()

    def __iter__(self) -> Iterator[DatabaseSourceOwner]:
        return iter(self._workers)

    def __len__(self) -> int:
        return len(self._workers)

    def retain(self, worker: Any) -> None:
        worker.emitter.finished.connect(lambda _finished: self.release(worker))
        self._workers.add(worker)

    def release(self, worker: Any) -> None:
        self._workers.discard(worker)


class _WorkerCallbacks(QtCore.QObject):
    """Keep callbacks on the window's thread, including trusted-reader completion."""

    def __init__(self, ui: PlotRefreshUi, session: PlotRefreshSession) -> None:
        super().__init__(ui.window)
        self.session = session
        self.controller = ui.window._refresh_controller()

    @QtCore.pyqtSlot(Exception)
    def submission_failed(self, error: Exception) -> None:
        with self.controller.worker_callback():
            self.controller.submission_failed(self.session, error)

    @QtCore.pyqtSlot(bool)
    def finished(self, finished: bool) -> None:
        with self.controller.worker_callback():
            self.controller.finish(self.session, finished)

    @QtCore.pyqtSlot(Exception)
    def error(self, error: Exception) -> None:
        with self.controller.worker_callback():
            self.controller.error(self.session, error)

    @QtCore.pyqtSlot(str)
    def status(self, message: str) -> None:
        with self.controller.worker_callback():
            self.controller.status(self.session, message)


class PlotRefreshUi:
    def __init__(self, window: PlotRefreshMixin) -> None:
        self.window = window
        self._callbacks: dict[int, _WorkerCallbacks] = {}

    @property
    def has_pending_workers(self) -> bool:
        return bool(self._callbacks)

    def create_worker(self, request: PlotRefreshRequest) -> loader:
        window = self.window
        # A replacement can be admitted inside a display callback. Its result
        # may arrive much later, after the older callback has lost ownership.
        window.supersede_pending_display()
        # The overview binds the axes and extent together. A newer selection
        # may already be queued by the time this viewport read starts.
        overview = request.heatmap_overview
        axes = window.axis_options if overview is None else overview.axis_options()
        kwargs = {
            "read_data": True,
            "operations": list(request.operations),
            "force_sql_heatmap": request.force_sql_heatmap,
            "max_full_heatmap_points": window.config.get(FULL_HEATMAP_POINTS_KEY),
            "max_heatmap_grid_cells": window.config.get(HEATMAP_GRID_CELLS_KEY),
            "heatmap_axis_ranges": (
                dict(request.heatmap_axis_ranges) if request.heatmap_axis_ranges is not None else None
            ),
            "heatmap_full_axis_ranges": overview.full.as_dict() if overview is not None else None,
            "complex_mode": request.complex_mode or configured_complex_mode(window),
        }
        window._requested_complex_mode = kwargs["complex_mode"]
        identity = getattr(getattr(window, "_dataset_key", None), "database_identity", None)
        if identity is not None:
            kwargs["database_identity"] = identity
        factory = getattr(window, "_create_plot_loader", None)
        if factory is None:
            factory = loader
        else:
            kwargs["operation_state"] = request.operation_state
        return factory(window.ds.cache, window.param, window.param_dict, axes, **kwargs)

    def prepare_worker(self, worker: Any) -> None:
        window = self.window
        key = getattr(window, "_dataset_key", None)
        if key is not None:
            worker.expected_database_path = key.database_path
            worker.expected_resolved_database_path = key.resolved_database_path
            worker.expected_sidecar_identities = key.sidecar_identities
            worker.sidecar_identities = key.sidecar_identities
        worker.dataset_length_at_start = window.ds.number_of_results
        worker.started_at = perf_counter()

    def connect_worker(self, session: PlotRefreshSession) -> None:
        worker = session.worker
        assert worker is not None
        callbacks = _WorkerCallbacks(self, session)
        self._callbacks[id(worker)] = callbacks
        worker.emitter.finished.connect(callbacks.finished)
        worker.emitter.submissionFailed.connect(callbacks.submission_failed)
        worker.emitter.errorOccurred.connect(callbacks.error)
        worker.emitter.printer.connect(callbacks.status)
        registry = getattr(getattr(self.window, "threadPool", None), "plot_workers", None)
        if registry is not None:
            registry.retain(worker)

    def show_loading(self, session: PlotRefreshSession, request: PlotRefreshRequest) -> None:
        window = self.window
        controller = window._refresh_controller()
        worker = session.worker
        message = (request.status_message if request.status_message is not None
                   else f"Loading data for {window.param.name}...")
        window.show_plot_state(message, kind="loading")
        if not controller.accepts(session):
            return
        window.refresh_loading()
        overlay = window.__dict__.get("plot_state_overlay")
        if overlay is not None:
            overlay.track(worker)
        else:
            window.show_status(message, 0)
        if not controller.accepts(session):
            return
        window.refresh_worker_will_start(worker)

    def submit_worker(self, worker: Any) -> None:
        worker.start(self.window.threadPool)

    def release_worker(self, worker: Any) -> None:
        retire_plot_worker(worker)
        callbacks = self._callbacks.pop(id(worker), None)
        try:
            registry = getattr(getattr(self.window, "threadPool", None), "plot_workers", None)
            if registry is not None:
                registry.release(worker)
        finally:
            if callbacks is not None:
                callbacks.deleteLater()

    def can_refresh(self) -> bool:
        return self.window.can_refresh_source()

    def refresh_required(self) -> bool:
        return self.window._refresh_monitor_required()

    def refresh(self, force: bool) -> None:
        self.window.refreshWindow(force=force)

    def apply_operations(self, state: OperationsState) -> None:
        self.window.submit_operations(state)

    def schedule(self, callback: Callable[[], None]) -> None:
        timer = QtCore.QTimer(self.window)
        timer.setSingleShot(True)

        def run() -> None:
            timer.deleteLater()
            callback()

        timer.timeout.connect(run)
        timer.start(0)

    def publish(self, worker: Any, finished: bool) -> None:
        self.window.refreshPlot(finished, worker=worker)

    def failed(self, error: Exception, *, startup: bool) -> None:
        message = "Plot could not start" if startup else "Plot display failed"
        log_exception(message, error, __name__)
        window = self.window
        generation = window._refresh_controller().generation
        detail = str(error)
        # Deferred submission and rendering can fail with the timer already armed.
        window.monitor.stop()
        if detail and not detail.endswith((".", "!", "?")):
            detail += "."
        detail = f"{detail} {START_RETRY_HINT}".lstrip()
        window.show_status(f"{message}: {detail}", 10_000)
        if generation == window._refresh_controller().generation:
            window.show_plot_state(message, detail, kind="error")

    def settled(self, session: PlotRefreshSession) -> None:
        self.window.refresh_settled(session.worker)

    def end_wait(self, session: PlotRefreshSession) -> None:
        window = self.window
        controller = window._refresh_controller()
        signal = getattr(window, "end_wait", None)
        if signal is not None:
            signal.emit()
        if controller.owns(session):
            window._ensure_refresh_monitor()

    def status(self, worker: Any, message: str) -> None:
        self.window.worker_printer(message, worker=worker)

    def error(self, worker: Any, error: Exception) -> None:
        self.window.err_raiser(error, worker=worker)
