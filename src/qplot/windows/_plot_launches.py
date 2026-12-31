"""Main-window ownership of deferred plot metadata and its publication scope."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from PyQt6 import QtCore, sip

from qplot.diagnostics import log_exception

from ._dataset_handle import DatasetKey, dataset_key_matches_current_source
from ._fenced_work import WorkFence, quietly

if TYPE_CHECKING:
    from qplot.datahandling.trusted_live_service import (
        TrustedLiveReadService,
        TrustedReadRequest,
    )
    from qplot.datahandling.trusted_plot import TrustedPlotDataset


MAX_PENDING_LAUNCHES = 16


def _retire_timer(timer: QtCore.QTimer) -> None:
    # A nested cancellation can run deferred deletion before submission returns.
    if not sip.isdeleted(timer):
        quietly(timer.stop, "Stopping plot launch timer", __name__)
        quietly(timer.deleteLater, "Retiring plot launch timer", __name__)


class PlotLaunches:
    """Independent requests share a Close All fence, never a selection token."""

    def __init__(self, parent: QtCore.QObject, changed: Callable[[], None]) -> None:
        self._parent = parent
        self._changed = changed
        self._pending: dict[QtCore.QTimer, TrustedReadRequest[TrustedPlotDataset]] = {}
        self._fence = WorkFence()
        self._prepared: dict[DatasetKey, tuple[DatasetKey, TrustedPlotDataset]] = {}

    @property
    def pending(self) -> int:
        return len(self._pending)

    @property
    def generation(self) -> int:
        return self._fence.generation

    def dataset(self, key: DatasetKey) -> TrustedPlotDataset | None:
        record = self._prepared.get(key)
        if record is None:
            return None
        # DatasetKey equality deliberately excludes sidecars. The caller has
        # validated its own key, also validate the broker's original baseline.
        accepted, dataset = record
        if not dataset_key_matches_current_source(accepted, allow_new_sidecars=True):
            return None
        return dataset

    @contextmanager
    def prepared(self, key: DatasetKey, dataset: TrustedPlotDataset) -> Iterator[None]:
        """Expose broker metadata only while resuming this action.

        A nested event loop can open the same run. Restore the outer action's
        metadata unless Close All retired both actions in the meantime.
        """
        previous = self._prepared.get(key)
        generation = self.generation
        self._prepared[key] = key, dataset
        try:
            yield
        finally:
            if self._fence.current(generation):
                if previous is None:
                    del self._prepared[key]
                else:
                    self._prepared[key] = previous

    def cancel(self) -> None:
        """Detach all requests before cleanup can start another launch."""
        self._fence.advance()
        self._prepared.clear()
        retired, self._pending = self._pending, {}
        for timer, request in retired.items():
            _retire_timer(timer)
            quietly(request.cancel, "Cancelling plot metadata", __name__)
        self._changed()

    def submit(
        self,
        service: TrustedLiveReadService,
        key: DatasetKey,
        *,
        current: Callable[[], bool],
        paused: Callable[[], bool],
        resume: Callable[[], None],
        failed: Callable[[Exception], None],
        superseded: Callable[[], None] | None = None,
    ) -> None:
        """Submit one manual launch and fence both submission and collection."""
        generation = self.generation

        def live() -> bool:
            # Checking the source can itself run callbacks, even after the
            # request has left the queue and before prepared() takes ownership.
            return self._fence.current(generation) and current() and self._fence.current(generation)

        def report_failure(error: Exception) -> None:
            # Submission and collection can retire the target without a
            # Close All. A broken source check is itself a reportable error.
            try:
                if not live():
                    return
            except Exception as check_error:
                if not self._fence.current(generation):
                    return
                error = check_error
            log_exception("Trusted plot launch failed", error, __name__)
            failed(error)

        timer = QtCore.QTimer(self._parent)

        def retire() -> None:
            self._pending.pop(timer, None)
            _retire_timer(timer)

        def discard() -> None:
            if timer not in self._pending:
                # A nested cancellation has already retired this request.
                return
            retire()
            quietly(request.cancel, "Cancelling superseded plot metadata", __name__)
            if self._fence.current(generation) and superseded is not None:
                superseded()

        def poll() -> None:
            if timer not in self._pending:
                return
            try:
                if paused() or (live() and not request.done):
                    return
                if not live():
                    discard()
                    return
                if timer not in self._pending:
                    return
                dataset = request.wait(0)
                if timer not in self._pending or paused():
                    return
                if not live():
                    discard()
                    return
                if timer not in self._pending:
                    return
                retire()
                if live():
                    with self.prepared(key, dataset):
                        resume()
            except Exception as error:
                if timer in self._pending:
                    retire()
                    quietly(request.cancel, "Retiring failed plot metadata", __name__)
                report_failure(error)
            finally:
                if timer not in self._pending:
                    self._changed()

        try:
            timer.timeout.connect(poll)
            request = service.submit_plot_dataset(key.guid)
            self._pending[timer] = request
            if not live():
                discard()
                return
            if timer in self._pending:
                timer.start(10)
        except Exception as error:
            submitted = self._pending.get(timer)
            retire()
            if submitted is not None:
                quietly(submitted.cancel, "Cancelling failed plot metadata", __name__)
            report_failure(error)
            return
        self._changed()
