"""Session-owned Auto-plot requests, independent of row selection/refresh jobs."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from PyQt6 import QtCore

from qplot.datahandling.trusted_live_service import (
    TrustedLiveReadService,
    TrustedReadRequest,
)
from qplot.datahandling.trusted_plot import TrustedPlotDataset
from qplot.diagnostics import log_exception

from ._dataset_handle import DatasetKey
from ._fenced_work import quietly
from ._window_controls import sync_close_all_plots_actions

if TYPE_CHECKING:
    from ._run_controls import RunControlsMixin

RETRY_DELAYS = (1, 2, 4, 8, 16, 30, 30)


def _revision(metadata: Mapping[str, object]) -> str:
    # Counts/timestamps of database writes are deliberately excluded: an
    # unrelated acquisition must not repeatedly retry a broken description.
    return repr(tuple(metadata.get(name) for name in (
        "run_description", "parameters", "measure_parameters",
        "preview_dimensions", "run_timestamp", "is_completed",
    )))


@dataclass
class _Run:
    key: DatasetKey
    revision: str
    attempts: int = 0
    due: float = 0


def cancel_auto_plot(window: RunControlsMixin) -> None:
    queue = getattr(window, "auto_plot_queue", None)
    if queue is not None:
        window.auto_plot_queue = None
        queue.cancel()
        queue.deleteLater()


def update_auto_plot(window: RunControlsMixin, runs) -> None:
    queue = getattr(window, "auto_plot_queue", None)
    if queue is not None and runs:
        queue.update(runs)


def enqueue_auto_plot(window: RunControlsMixin, guids: Iterable[str]) -> None:
    if not window.trusted_live:
        # A synchronous launch may run nested events, including a switch to
        # another snapshot (where neither database has a committed reader).
        load_generation = window.database_load_generation
        launch_generation = window.plot_launches.generation
        for guid in guids:
            if (load_generation != window.database_load_generation
                    or launch_generation != window.plot_launches.generation
                    or not window.autoPlotBox.isChecked()
                    or not window.run_action_allowed(notify=False)):
                return
            window.openPlot(guid)
        return
    service = window.active_trusted_service_for_instance()
    queue = getattr(window, "auto_plot_queue", None)
    if queue is not None and queue.service is not service:
        cancel_auto_plot(window)
        queue = None
    if service is None:
        return
    if queue is None:
        queue = window.auto_plot_queue = AutoPlotQueue(window, service)
    queue.enqueue(guids)


class AutoPlotQueue(QtCore.QObject):
    """One bounded broker request at a time; every detected GUID stays owned.

    Metadata retries stop after eight attempts per observed run revision. A
    later description/start/completion update wakes dormant work. Successful
    GUIDs stay remembered until disable or source retirement, so refresh replay
    cannot reopen windows the user has already closed.
    """

    def __init__(self, window: RunControlsMixin, service: TrustedLiveReadService) -> None:
        super().__init__(window)
        self.window = window
        self.service = service
        self._runs: dict[str, _Run] = {}
        self._finished: set[str] = set()
        self._active: tuple[str, TrustedReadRequest[TrustedPlotDataset]] | None = None
        self._cancelled = False
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.poll)
        self._polling = False

    @property
    def pending(self) -> int:
        return len(self._runs)

    @property
    def finished(self) -> frozenset[str]:
        return frozenset(self._finished)

    @property
    def waiting_for_metadata(self) -> bool:
        return bool(self._runs) and not self._timer.isActive()

    def cancel(self) -> None:
        self._cancelled = True
        self.discard_pending()
        self._finished.clear()

    def discard_pending(self) -> None:
        """Close queued plots without replaying them or disabling Auto-plot."""
        self._timer.stop()
        active, self._active = self._active, None
        self._finished.update(self._runs)
        self._runs.clear()
        if active is not None:
            quietly(active[1].cancel, "Cancelling automatic plot metadata", __name__)
        sync_close_all_plots_actions(self.window)

    def enqueue(self, guids: Iterable[str]) -> None:
        for guid in guids:
            if not guid or guid in self._runs or guid in self._finished:
                continue
            self._runs[guid] = _Run(
                self.window._current_dataset_key(guid),
                _revision(self.window.RunList.metadata_for_guid(guid)),
            )
        if self._runs:
            self._timer.start()
        sync_close_all_plots_actions(self.window)

    def update(self, runs):
        for run_id, metadata in runs.items():
            run = self._runs.get(metadata.get("guid"))
            if run is None:
                continue
            # Use the merged table record, never a partial publication, to
            # avoid oscillation between cheap/expensive metadata updates.
            merged = self.window.RunList.metadata_for_id(run_id)
            revision = _revision(merged)
            if revision != run.revision:
                run.revision = revision
                run.attempts = 0
                run.due = 0
                self._timer.start()

    def _current(self) -> bool:
        window = self.window
        return (not self._cancelled
                and not window.shutdown_started
                and window.autoPlotBox.isChecked()
                and self.service is window.active_trusted_service_for_instance())

    def _failed(self, guid: str, error: Exception) -> None:
        run = self._runs[guid]
        if run.attempts == 0:
            # A newer metadata publication arrived during this attempt.
            run.due = 0
        elif run.attempts <= len(RETRY_DELAYS):
            run.due = monotonic() + RETRY_DELAYS[run.attempts - 1]
        else:
            run.due = float("inf")
            log_exception("Auto-plot metadata unavailable", error, __name__)
            self.window.show_status(
                "Auto-plot is waiting for updated run metadata. "
                "You can also open the run manually.", 8000,
            )

    def poll(self) -> None:
        if self._polling:
            return
        self._polling = True
        try:
            self._advance()
        finally:
            self._polling = False

    def _advance(self) -> None:
        if self._cancelled:
            return
        # addRuns can pump events while another database is staged. Preserve
        # the old requests until the controller either commits or rolls back.
        if (not self.window.run_action_allowed(notify=False)
                and not self.window.shutdown_started
                and self.window.autoPlotBox.isChecked()):
            return
        if not self._current():
            cancel_auto_plot(self.window)
            return
        if self._active is not None:
            guid, request = self._active
            run = self._runs[guid]
            if not self.window.plot_source_current(run.key):
                cancel_auto_plot(self.window)
                return
            if not request.done:
                return
            try:
                dataset = request.wait(0)
            except Exception as error:
                if self._runs.get(guid) is run:
                    self._active = None
                    self._failed(guid, error)
            else:
                if self._runs.get(guid) is not run or not self.window.run_action_allowed(notify=False):
                    return
                if not self._current() or not self.window.plot_source_current(run.key):
                    cancel_auto_plot(self.window)
                    return
                self._active = None
                # Retire before opening: nested Qt events must not replay it.
                del self._runs[guid]
                self._finished.add(guid)
                try:
                    with self.window.plot_launches.prepared(run.key, dataset):
                        self.window.openPlot(guid)
                finally:
                    sync_close_all_plots_actions(self.window)
            return
        now = monotonic()
        for guid, run in self._runs.items():
            if run.due > now:
                continue
            if not self.window.plot_source_current(run.key):
                cancel_auto_plot(self.window)
                return
            run.attempts += 1
            try:
                request = self.service.submit_plot_dataset(guid)
            except Exception as error:
                if self._runs.get(guid) is run:
                    self._failed(guid, error)
            else:
                if self._runs.get(guid) is not run:
                    quietly(request.cancel, "Cancelling superseded Auto-plot request", __name__)
                else:
                    self._active = (guid, request)
            return
        if all(run.due == float("inf") for run in self._runs.values()):
            self._timer.stop()
