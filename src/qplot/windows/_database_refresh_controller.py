"""Own refresh workers, coalesced requests and bounded page publication."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

from qplot.datahandling.file_identity import DatabaseInstance, logical_database_path
from qplot.datahandling.readonly import DatabaseInstanceChangedError
from qplot.diagnostics import log_exception

from ._export_sources import database_observations
from ._fenced_work import (
    DeferredCompletion,
    WorkFence,
    cancel_quietly,
    quietly,
    run_startup,
)

if TYPE_CHECKING:
    from qplot.datahandling.database import DatabaseRefreshWorker

RunMetadata = dict[int, dict[str, Any]]
RunStatuses = dict[str, dict[str, Any]]


class RefreshPublicationAborted(RuntimeError):
    """A callback no longer owns the refresh being published."""


@dataclass
class RefreshSession:
    generation: int
    path: str
    instance: DatabaseInstance | None
    automatic: bool = False
    worker: DatabaseRefreshWorker | None = None
    pending_automatic: bool | None = None
    staged_runs: RunMetadata = field(default_factory=dict)
    deferred_completion: DeferredCompletion[Callable[[], None]] = field(
        default_factory=DeferredCompletion,
    )
    publication_error: Exception | None = None

    @property
    def publication_instance(self) -> DatabaseInstance | None:
        """The worker advances the initial source at each page and completion."""
        return getattr(self.worker, "database_instance", self.instance)


class DatabaseRefreshHost(Protocol):
    def create_worker(self, session: RefreshSession) -> DatabaseRefreshWorker | None: ...
    def connect_worker(self, worker: DatabaseRefreshWorker) -> None: ...
    def submit_worker(self, worker: DatabaseRefreshWorker) -> None: ...
    def show_status(self, message: str, timeout: int) -> None: ...
    def failed(self, error: Exception) -> None: ...
    def can_refresh(self, path: str) -> bool: ...
    def refresh(self, *, automatic: bool) -> None: ...
    def reload(self, path: str) -> None: ...
    def begin_publication(self) -> str: ...
    def end_publication(self, selected_guid: str) -> None: ...
    def publish_page(
        self, session: RefreshSession, runs: RunMetadata, is_current: Callable[[], bool],
    ) -> None: ...
    def finish(
        self, session: RefreshSession, runs: RunMetadata, statuses: RunStatuses,
        error: object, is_current: Callable[[], bool],
    ) -> None: ...


class DatabaseRefreshController:
    def __init__(
        self, host: DatabaseRefreshHost, *, schedule: Callable[[Callable[[], None]], None],
    ) -> None:
        self.host = host
        self.schedule = schedule
        self._fence = WorkFence()
        self._session: RefreshSession | None = None
        self._publication_active = False
        self._finishing_session: RefreshSession | None = None

    def protected_database_instances(self) -> tuple[DatabaseInstance, ...]:
        return tuple(
            instance
            for session in (self._session, self._finishing_session)
            if session is not None
            for instance in database_observations(session.instance, session.worker, path=session.path)
        )

    @property
    def generation(self) -> int:
        return self._fence.generation

    @property
    def session(self) -> RefreshSession | None:
        return self._session

    @property
    def active(self) -> bool:
        return self.session is not None

    @property
    def worker(self) -> DatabaseRefreshWorker | None:
        return self.session.worker if self.session else None

    @property
    def instance(self) -> DatabaseInstance | None:
        return self.session.instance if self.session else None

    @property
    def pending(self) -> bool:
        return self.session is not None and self.session.pending_automatic is not None

    @property
    def staged_runs(self) -> Mapping[int, dict[str, Any]]:
        return MappingProxyType(self.session.staged_runs if self.session else {})

    @property
    def publication_active(self) -> bool:
        return self._publication_active

    def _current(self, session: RefreshSession) -> bool:
        return self.session is session and self._fence.current(session.generation)

    def _can_publish(self, session: RefreshSession) -> bool:
        return self._current(session) and self.host.can_refresh(session.path)

    def _callback_session(
        self, generation: int, path: str, worker: DatabaseRefreshWorker | None,
    ) -> RefreshSession | None:
        session = self.session
        if session is None or not self._fence.current(generation):
            return None
        if worker is not None and worker is not session.worker:
            return None
        if logical_database_path(path) != logical_database_path(session.path):
            return None
        return session

    @staticmethod
    def _cancel(worker: DatabaseRefreshWorker | None) -> None:
        cancel_quietly(worker, "Database refresh cancellation failed", __name__)

    def cancel_worker(self) -> None:
        if self.worker is not None:
            self.worker.cancel()

    def invalidate(self, *, cancel: bool = True) -> None:
        worker = self.worker
        self._fence.advance()
        self._session = None
        if cancel:
            self._cancel(worker)

    def start(self, path: str, instance: DatabaseInstance, *, automatic: bool = False) -> bool:
        if self.session is not None:
            # A timer tick must neither become a manual retry nor displace one.
            if self.session.pending_automatic is None or not automatic:
                self.session.pending_automatic = automatic
            self.host.show_status("Database refresh queued.", 3000)
            return False
        if self.publication_active:
            return False
        session = RefreshSession(self._fence.advance(), path, instance, automatic=automatic)
        self._session = session
        missing_worker = False

        def current() -> bool:
            # A host that declines to create a worker stops startup explicitly.
            return not missing_worker and self._current(session)

        def create() -> None:
            nonlocal missing_worker
            session.worker = self.host.create_worker(session)
            missing_worker = session.worker is None
            if missing_worker and self._current(session):
                self.invalidate()

        def worker() -> DatabaseRefreshWorker:
            if session.worker is None:
                raise TypeError("Refresh startup continued without a worker.")
            return session.worker

        def abandon() -> None:
            if self._current(session):
                self.invalidate()
            else:
                self._cancel(session.worker)

        def failed(error: Exception) -> None:
            log_exception("Database refresh startup failed", error, __name__)
            self.host.failed(error)

        return run_startup(
            (
                lambda: self.host.show_status("Checking for new runs...", 0),
                create,
                lambda: self.host.connect_worker(worker()),
                lambda: self.host.submit_worker(worker()),
            ),
            current=current,
            abandon=abandon,
            failed=failed,
        )

    def publish_page(
        self, generation: int, path: str, runs: RunMetadata | None,
        worker: DatabaseRefreshWorker | None = None,
    ) -> None:
        session = self._callback_session(generation, path, worker)
        if session is None or self.publication_active or self._finishing_session is session:
            if worker is not None:
                worker.reject_new_runs_publication(RefreshPublicationAborted(
                    "The trusted refresh page no longer owns UI publication.",
                ))
            return
        self._publication_active = True
        # Only this page can change the staging map. Keep replaced entries
        # until the host accepts the page, including a repeated run ID.
        page = runs or {}
        previous = {key: session.staged_runs[key] for key in page if key in session.staged_runs}
        selected_guid = ""
        error = None
        try:
            selected_guid = self.host.begin_publication()
            session.staged_runs.update(page)
            self.host.publish_page(
                session, page,
                lambda: self._can_publish(session),
            )
        except Exception as caught:
            error = caught
            session.publication_error = caught
            for key in page:
                session.staged_runs.pop(key, None)
            session.staged_runs.update(previous)
            log_exception("Trusted refresh basic-row publication failed", caught, __name__)
        finally:
            self._publication_active = False
            try:
                quietly(
                    lambda: self.host.end_publication(selected_guid),
                    "Refresh selection reconciliation failed", __name__,
                )
            finally:
                if worker is not None:
                    if error is None:
                        worker.acknowledge_new_runs_published()
                    else:
                        worker.reject_new_runs_publication(error)
            session.deferred_completion.release(self.schedule)
        if isinstance(error, DatabaseInstanceChangedError) and self._current(session):
            self.invalidate()
            self.host.reload(path)

    def finish(
        self, generation: int, path: str, runs: RunMetadata | None,
        statuses: RunStatuses | None, error: object,
        worker: DatabaseRefreshWorker | None = None,
    ) -> None:
        session = self._callback_session(generation, path, worker)
        if session is None or self._finishing_session is session:
            return
        if self.publication_active:
            # A nested Qt event must not finalise a partially published page.
            session.deferred_completion.hold(lambda: self.finish(
                generation, path, runs, statuses, error, worker,
            ))
            return
        previous_finishing = self._finishing_session
        self._finishing_session = session
        try:
            effective_runs = {**session.staged_runs, **(runs or {})}
            self.host.finish(
                session, effective_runs, statuses or {}, session.publication_error or error,
                lambda: self._can_publish(session),
            )
        except Exception as caught:
            log_exception("Database refresh completion failed", caught, __name__)
            self.host.failed(caught)
        finally:
            self._finishing_session = previous_finishing
            # Nested events may have cancelled this session or installed another.
            if self._current(session):
                self._session = None
                if session.pending_automatic is not None:
                    self.schedule(lambda: self._retry_if_current(session))

    def _retry_if_current(self, session: RefreshSession) -> None:
        if (session.pending_automatic is not None and self._fence.current(session.generation) and not self.active
                and not self.publication_active and self.host.can_refresh(session.path)):
            self.host.refresh(automatic=session.pending_automatic)
