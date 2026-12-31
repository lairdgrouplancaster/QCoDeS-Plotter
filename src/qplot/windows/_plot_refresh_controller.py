"""Own plot jobs and queued refreshes independently of Qt and rendering."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum, auto
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

from qplot.tools.heatmap_geometry import HeatmapPrecisionError

from ._fenced_work import DeferredCompletion, WorkFence, quietly, run_startup

if TYPE_CHECKING:
    from qplot.tools.operation_registry import OperationCall
    from qplot.tools.worker import loader

    from ._heatmap_viewport import HeatmapOverview
    from ._widgets.operations import OperationsState


@dataclass(frozen=True)
class PlotRefreshRequest:
    operations: tuple[OperationCall, ...]
    force_sql_heatmap: bool = False
    heatmap_axis_ranges: Mapping[str, tuple[float, float]] | None = None
    status_message: str | None = None
    heatmap_overview: HeatmapOverview | None = None
    automatic: bool = False
    operation_state: OperationsState | None = None
    complex_mode: str | None = None

    def __post_init__(self) -> None:
        if self.heatmap_axis_ranges is not None:
            object.__setattr__(self, "heatmap_axis_ranges", MappingProxyType(dict(self.heatmap_axis_ranges)))


class _Phase(Enum):
    STARTING = auto()
    SUBMITTED = auto()
    PUBLISHING = auto()
    RETIRED = auto()


class _UpdateState(Enum):
    """Failure feedback survives an attempted retry until display commit."""

    CURRENT = auto()
    STALE = auto()
    RETRY_REQUIRED = auto()


@dataclass(eq=False, slots=True)
class PlotRefreshSession:
    """The event sequence for one job, independent of whether it still owns the plot."""

    generation: int
    request: PlotRefreshRequest
    applying: bool = False
    display_limitation: str | None = field(default=None, init=False)
    _worker: loader | None = field(default=None, init=False)
    _phase: _Phase = field(default=_Phase.STARTING, init=False)
    _completion: DeferredCompletion[bool] = field(default_factory=DeferredCompletion, init=False)

    @property
    def worker(self) -> loader | None:
        return self._worker

    @property
    def phase(self) -> _Phase:
        return self._phase

    def create(self, host: PlotRefreshHost) -> None:
        self._worker = host.create_worker(self.request)

    def submitted(self, deliver: Callable[[bool], None]) -> None:
        self._phase = _Phase.SUBMITTED
        self._completion.release(deliver)

    def begin_publication(self, finished: bool) -> bool:
        if self._phase is _Phase.STARTING:
            self._completion.hold(finished)
        if self._phase is not _Phase.SUBMITTED:
            return False
        self._phase = _Phase.PUBLISHING
        return True

    def retire(self) -> bool:
        if self._phase is _Phase.RETIRED:
            return False
        self._phase = _Phase.RETIRED
        return True


class PlotRefreshHost(Protocol):
    @property
    def has_pending_workers(self) -> bool: ...
    def create_worker(self, request: PlotRefreshRequest) -> loader: ...
    def prepare_worker(self, worker: Any) -> None: ...
    def connect_worker(self, session: PlotRefreshSession) -> None: ...
    def show_loading(self, session: PlotRefreshSession, request: PlotRefreshRequest) -> None: ...
    def submit_worker(self, worker: Any) -> None: ...
    def release_worker(self, worker: Any) -> None: ...
    def can_refresh(self) -> bool: ...
    def refresh_required(self) -> bool: ...
    def refresh(self, force: bool) -> None: ...
    def apply_operations(self, state: OperationsState) -> None: ...
    def schedule(self, callback: Callable[[], None]) -> None: ...
    def publish(self, worker: Any, finished: bool) -> None: ...
    def failed(self, error: Exception, *, startup: bool) -> None: ...
    def settled(self, session: PlotRefreshSession) -> None: ...
    def end_wait(self, session: PlotRefreshSession) -> None: ...
    def status(self, worker: Any, message: str) -> None: ...
    def error(self, worker: Any, error: Exception) -> None: ...


class PlotRefreshController:
    def __init__(self, host: PlotRefreshHost) -> None:
        self.host = host
        self._fence = WorkFence()
        self._callback_depth = 0
        self._session: PlotRefreshSession | None = None
        # Closing a plot can forget its retired worker inside completion
        # feedback. Only a new start can take over the outstanding wait.
        self._wait_generation: int | None = None
        # None: no request; False: automatic; True: explicitly forced.
        self._pending: bool | None = None
        self._pending_apply: OperationsState | None = None
        self._scheduled: object | None = None
        self._update = _UpdateState.CURRENT

    @property
    def request(self) -> PlotRefreshRequest | None:
        """The last admitted request, including during concrete publication."""
        return self._session.request if self._session is not None else None

    @property
    def display_limitation(self) -> str | None:
        return self._session.display_limitation if self._session is not None else None

    @property
    def pending(self) -> bool | None:
        return self._pending

    @property
    def pending_apply(self) -> OperationsState | None:
        """Latest click still eligible for transfer to a replacement load."""
        if self._pending_apply is not None:
            return self._pending_apply
        session = self._session
        if session is None or not session.applying or not self.accepts(session):
            return None
        worker = session.worker
        if worker is not None and worker.is_cancelled():
            return None
        return session.request.operation_state

    def retain_apply(self, *, transpose_plane: bool = False) -> None:
        """Preserve the latest click before navigation cancels the current read."""
        state = self.pending_apply
        if state is not None:
            self.queue(submission=state.transposed("plot2d") if transpose_plane else state)

    @property
    def retry_required(self) -> bool:
        return self._update is _UpdateState.RETRY_REQUIRED

    @property
    def update_failed(self) -> bool:
        return self._update is not _UpdateState.CURRENT

    def record_display_outcome(self, worker: Any, *, committed: bool) -> None:
        """Read failures and cancellations permit polling until a fresh commit."""
        if self._session is not None and self.current_worker(worker):
            self._session.applying = False
            self._update = _UpdateState.CURRENT if committed else _UpdateState.STALE

    def allows_refresh(self, *, automatic: bool) -> bool:
        """A failed job waits for an explicit retry, including a queued one."""
        return not automatic or not self.retry_required

    @property
    def generation(self) -> int:
        return self._fence.generation

    @property
    def worker(self) -> Any:
        return self._session.worker if self._session is not None else None

    @property
    def blocks_retirement(self) -> bool:
        return bool(self._callback_depth or self.host.has_pending_workers)

    @contextmanager
    def worker_callback(self) -> Iterator[None]:
        """Protect nested startup and feedback even after a session has retired."""
        self._callback_depth += 1
        try:
            yield
        finally:
            self._callback_depth -= 1

    @property
    def busy(self) -> bool:
        session = self._session
        # A cancelled read can have stopped on its worker thread before the
        # GUI has handled completion. Only the session may release queued work.
        return session is not None and self.accepts(session)

    def current_worker(self, worker: Any) -> bool:
        return self._session is not None and self.owns(self._session) and self._session.worker is worker

    @property
    def scheduled(self) -> bool:
        return self._scheduled is not None

    def owns(self, session: PlotRefreshSession) -> bool:
        return self._session is session and self._fence.current(session.generation)

    def accepts(self, session: PlotRefreshSession) -> bool:
        return self.owns(session) and session.phase is not _Phase.RETIRED

    def publishing(self, worker: Any) -> bool:
        session = self._session
        return bool(session is not None and session.worker is worker and session.phase is _Phase.PUBLISHING)

    def can_refine(self, worker: Any, generation: int) -> bool:
        """A cancelled publication can still be unwinding on the GUI thread."""
        return (
            generation == self.generation and self.current_worker(worker)
            and self.publishing(worker) and not worker.is_cancelled()
        )

    @staticmethod
    def _cancel(worker: Any) -> None:
        cancel = getattr(worker, "cancel", None)
        if not callable(cancel):
            return

        def request() -> None:
            # Abandoning startup can follow cancellation in a setup callback.
            cancelled = getattr(worker, "is_cancelled", None)
            if not callable(cancelled) or not cancelled():
                cancel()

        quietly(request, "Plot worker cancellation failed", __name__)

    def _retire(self, session: PlotRefreshSession, *, abandon: bool = False) -> None:
        if not session.retire():
            return
        if abandon:
            self._cancel(session.worker)
        self._release(session.worker)

    def _release(self, worker: Any) -> None:
        if worker is None:
            return
        quietly(
            lambda: self.host.release_worker(worker),
            "Plot worker registration cleanup failed", __name__,
        )

    def finish_direct(self, worker: Any) -> None:
        """Retire a direct refreshPlot call outside the Qt completion callback."""
        session = self._session
        if session is None or session.worker is not worker:
            self._release(worker)
        elif session.phase is _Phase.SUBMITTED:
            self._retire(session)

    def _failed(self, error: Exception, *, startup: bool) -> None:
        if self._session is not None:
            self._session.applying = False
        self._update = _UpdateState.RETRY_REQUIRED
        self.discard_automatic()
        quietly(
            lambda: self.host.failed(error, startup=startup),
            "Plot failure feedback failed", __name__,
        )

    def _end_wait(self, session: PlotRefreshSession) -> None:
        if self._wait_generation == session.generation:
            self._wait_generation = None
            quietly(lambda: self.host.end_wait(session), "Plot wait notification failed", __name__)

    def _settled(self, session: PlotRefreshSession) -> None:
        if self.owns(session):
            quietly(lambda: self.host.settled(session), "Plot completion feedback failed", __name__)
        self._end_wait(session)
        if self.owns(session):
            self.schedule_pending()

    def _start_failure(self, session: PlotRefreshSession, error: Exception) -> None:
        if self.owns(session):
            self._failed(error, startup=True)
        self._settled(session)

    def submission_failed(self, session: PlotRefreshSession, error: Exception) -> None:
        """Retire a trusted worker rejected by its pool after broker capture."""
        if session.phase is _Phase.PUBLISHING:
            return
        if not self.accepts(session):
            self._retire(session)
            return
        self._retire(session, abandon=True)
        self._start_failure(session, error)

    def start(self, request: PlotRefreshRequest, *, applying: bool = False) -> bool:
        with self.worker_callback():
            return self._start(request, applying=applying)

    def _start(self, request: PlotRefreshRequest, *, applying: bool) -> bool:
        # A rejected start must not invalidate the failed job or a queued retry.
        if not self.allows_refresh(automatic=request.automatic):
            return False
        previous = self._session if self.busy else None
        session = PlotRefreshSession(self._fence.advance(), request=request, applying=applying)
        self._session = session
        self._wait_generation = session.generation
        self._scheduled = None
        if self.retry_required:
            self._update = _UpdateState.STALE
        if previous is not None:
            self._cancel(previous.worker)
        if not self.accepts(session):
            self._retire(session)
            return False

        if not run_startup(
            (
                lambda: session.create(self.host),
                lambda: self.host.prepare_worker(session.worker),
                lambda: self.host.connect_worker(session),
                lambda: self.host.show_loading(session, request),
                lambda: self.host.submit_worker(session.worker),
            ),
            current=lambda: self.accepts(session),
            abandon=lambda: self._retire(session, abandon=True),
            failed=lambda error: self._start_failure(session, error),
        ):
            return False
        if session.phase is _Phase.RETIRED:
            return False
        # A synchronous completion may have been held before cancellation
        # during submission. Drain it even if another session now owns the UI.
        accepted = self.accepts(session)
        session.submitted(lambda finished: self.finish(session, finished))
        return accepted

    def cancel(self) -> None:
        session = self._session
        was_active = self.busy
        self._fence.advance()
        self.restore_pending(False)
        if session is not None and was_active:
            self._cancel(session.worker)
            # Keep the last worker available to display/export observations.
            # Its eventual completion releases the pool registry entry.
            self._end_wait(session)

    def forget_worker(self) -> None:
        session = self._session
        self.cancel()
        if self._session is session:
            self._session = None

    def request_cancel(self, worker: Any) -> None:
        """Stop a read while retaining its terminal callback and queued refresh."""
        self._cancel(worker)

    def finish(self, session: PlotRefreshSession, finished: bool) -> None:
        if session.phase in (_Phase.PUBLISHING, _Phase.RETIRED):
            return
        if not self.accepts(session):
            self._retire(session)
            return
        if not session.begin_publication(finished):
            return
        try:
            if self.host.can_refresh() and self.accepts(session):
                if not finished:
                    self.record_display_outcome(session.worker, committed=False)
                self.host.publish(session.worker, finished)
        except Exception as error:
            if self.accepts(session):
                self._failed(error, startup=False)
        finally:
            self._retire(session)
            self._settled(session)

    def status(self, session: PlotRefreshSession, message: str) -> None:
        if self.accepts(session):
            self.host.status(session.worker, message)

    def error(self, session: PlotRefreshSession, error: Exception) -> None:
        if self.accepts(session):
            session.applying = False
            if isinstance(error, HeatmapPrecisionError):
                # Keep this expected limitation with the failed request.
                # Its completion supplies the persistent plot feedback.
                session.display_limitation = str(error)
            else:
                self.host.error(session.worker, error)

    def queue(self, *, force: bool = False, submission: OperationsState | None = None) -> None:
        self._pending = bool(self._pending or force or submission is not None)
        if submission is not None:
            self._pending_apply = submission

    def restore_pending(self, pending: bool, force: bool = False) -> None:
        self._pending = force if pending else None
        self._pending_apply = None
        self._scheduled = None

    def discard_automatic(self) -> None:
        if self._pending is False:
            self.restore_pending(False)

    def schedule_pending(self) -> None:
        if self._pending is None or self._scheduled is not None:
            return
        token = object()
        self._scheduled = token
        generation = self.generation

        def run() -> None:
            if self._scheduled is token and self._fence.current(generation):
                self._scheduled = None
                self.run_pending()

        try:
            self.host.schedule(run)
        except Exception:
            if self._scheduled is token:
                self._scheduled = None
            raise

    def run_pending(self) -> None:
        if self._pending is None:
            return
        generation = self.generation
        allowed = self.host.can_refresh()
        if not self._fence.current(generation):
            return
        if not allowed:
            self.restore_pending(False)
            return
        if self.busy:
            # Completion schedules the retained request; never spin a zero timer.
            return
        force, submission = self._pending, self._pending_apply
        self.restore_pending(False)
        if submission is not None:
            self.host.apply_operations(submission)
            return
        if not self.allows_refresh(automatic=not force):
            return
        required = force or self.host.refresh_required()
        if required and self._fence.current(generation):
            self.host.refresh(force)
