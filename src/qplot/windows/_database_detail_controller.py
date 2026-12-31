"""Own independent snapshot metadata jobs and fence their UI publication."""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Protocol

from qplot.datahandling.file_identity import DatabaseInstance, logical_database_path
from qplot.datahandling.readonly import DatabaseInstanceChangedError
from qplot.diagnostics import log_exception

from ._database_detail_state import (
    BASIC_METADATA_COLUMNS,
    EXPENSIVE_METADATA_COLUMNS,
    EXPENSIVE_METADATA_FIELDS,
    DetailStatus,
    DetailWorker,
)
from ._export_sources import database_observations
from ._fenced_work import WorkFence, cancel_quietly, quietly, run_startup

RunMetadata = dict[int, dict[str, Any]]


class DatabaseDetailHost(Protocol):
    def create_worker(
        self, expensive: bool, generation: int, path: str, run_ids: list[Any],
        instance: DatabaseInstance | None,
    ) -> DetailWorker: ...
    def connect_worker(self, worker: DetailWorker, expensive: bool) -> None: ...
    def submit_worker(self, worker: DetailWorker, expensive: bool) -> None: ...
    def priority_run_ids(self, run_ids: Any = None) -> list[Any]: ...
    def set_loading(
        self, columns: tuple[str, ...], *, loading: bool,
        run_ids: list[Any] | None = None, guids: list[Any] | None = None,
    ) -> None: ...
    def can_publish(self, path: str) -> bool: ...
    def source_current(
        self, path: str, instance: DatabaseInstance | None, *, after_publication: bool = False,
    ) -> bool: ...
    def publish(self, runs: RunMetadata) -> None: ...
    def show_status(self, message: str, timeout: int) -> None: ...
    def reload(self, path: str) -> None: ...


@dataclass
class _Channel:
    # Private and set once, so the channel's generation can only move forward.
    _fence: WorkFence = field(default_factory=WorkFence, init=False, repr=False)
    worker: DetailWorker | None = None
    instance: DatabaseInstance | None = None
    path: str | None = None
    failed: bool = False
    publishing: bool = False
    pending_batches: deque[RunMetadata] = field(default_factory=deque)
    # An empty slot differs from a deferred successful completion (None,).
    deferred_completion: tuple[object] | None = None

    @property
    def active(self) -> bool:
        # Admission precedes worker construction, which can itself re-enter.
        return self.path is not None

    def current(self, generation: int) -> bool:
        return self._fence.current(generation)

    @property
    def generation(self) -> int:
        return self._fence.generation

    def invalidate(self) -> None:
        self._fence.advance()
        self.clear()

    def clear(self) -> None:
        self.worker = None
        self.instance = None
        self.path = None
        self.failed = False
        self.publishing = False
        self.pending_batches.clear()
        self.deferred_completion = None

    def accepts(self, generation: int) -> bool:
        return self.active and self.current(generation)

    def receiving(self, generation: int) -> bool:
        """An admitted batch may finish after a terminal signal, but no new ones may enter."""
        return self.accepts(generation) and self.deferred_completion is None

    def defer_completion(self, error: object) -> None:
        # Success cannot hide a publication failure. A changed source always
        # takes priority because recovery must invalidate both stages.
        if (self.deferred_completion is None or self.deferred_completion[0] is None
                or isinstance(error, DatabaseInstanceChangedError)):
            self.deferred_completion = (error,)


class DatabaseDetailController:
    def __init__(self, host: DatabaseDetailHost) -> None:
        self._host = host
        self._basic = _Channel()
        self._expensive = _Channel()

    def protected_database_instances(self) -> tuple[DatabaseInstance, ...]:
        return tuple(
            instance
            for channel in (self._basic, self._expensive)
            for instance in database_observations(channel.instance, channel.worker, path=channel.path)
        )

    def _channel(self, expensive: bool) -> _Channel:
        return self._expensive if expensive else self._basic

    def channel(self, expensive: bool = False) -> DetailStatus:
        channel = self._channel(expensive)
        return DetailStatus(channel.generation, channel.active)

    @property
    def active(self) -> bool:
        return self._basic.active or self._expensive.active

    @staticmethod
    def columns(expensive: bool) -> tuple[str, ...]:
        return EXPENSIVE_METADATA_COLUMNS if expensive else BASIC_METADATA_COLUMNS

    @staticmethod
    def _cancel(worker: DetailWorker | None) -> None:
        cancel_quietly(worker, "Database detail cancellation failed", __name__)

    def invalidate(self, *, cancel: bool = True, clear_loading: bool = False) -> None:
        retired = []
        for expensive in (False, True):
            channel = self._channel(expensive)
            worker = channel.worker
            channel.invalidate()
            retired.append((expensive, channel.generation, worker))
        # Both channels must reject queued callbacks before calling either worker.
        for _, _, worker in retired:
            if cancel:
                self._cancel(worker)
        if clear_loading:
            for expensive, generation, _ in retired:
                self._clear_loading(expensive, generation)

    def _clear_loading(self, expensive: bool, generation: int) -> None:
        if self._channel(expensive).current(generation):
            quietly(
                lambda: self._host.set_loading(self.columns(expensive), loading=False),
                "Database detail loading indicator recovery failed", __name__,
            )

    def cancel(self) -> None:
        self.invalidate(clear_loading=True)

    def _both_current(self, tokens: list[int]) -> bool:
        """Whether no nested event has advanced either channel beyond ``tokens``."""
        return all(
            self._channel(expensive).current(token)
            for expensive, token in zip((False, True), tokens, strict=True)
        )

    def _failed(self, expensive: bool, error: object) -> None:
        diagnostic = "Expensive database detail load failed" if expensive else "Database detail load failed"
        message = "Setpoint and size loading failed" if expensive else "Run detail loading failed"
        log_exception(diagnostic, error, __name__)
        self._host.show_status(f"{message}: {error}", 5000)

    def start_all(
        self, path: str, run_ids: list[Any], instance: DatabaseInstance | None,
    ) -> bool:
        expected = [self._channel(stage).generation for stage in (False, True)]
        for expensive in (False, True):
            expected[int(expensive)] += 1
            self.start(path, run_ids, instance, expensive=expensive)
            if not self._both_current(expected):
                # A nested selection/cancellation owns both stages from here.
                return False
        return True

    def start(
        self, path: str, run_ids: list[Any], instance: DatabaseInstance | None, *, expensive: bool,
    ) -> bool:
        channel = self._channel(expensive)
        previous = channel.worker
        channel.invalidate()
        generation = channel.generation
        channel.instance = instance
        channel.path = path
        self._cancel(previous)
        worker: DetailWorker | None = None
        priority: list[Any] = []

        def current() -> bool:
            return channel.accepts(generation)

        if not current():
            return False

        def create() -> None:
            nonlocal worker
            worker = self._host.create_worker(expensive, generation, path, run_ids, instance)

        def created() -> DetailWorker:
            assert worker is not None  # create() always returns a worker.
            return worker

        def install() -> None:
            nonlocal priority
            channel.worker = created()
            priority = self._host.priority_run_ids()

        def abandon() -> None:
            if current():
                channel.clear()
                channel.failed = True
            self._cancel(worker)

        def failed(error: Exception) -> None:
            self._clear_loading(expensive, generation)
            if channel.current(generation):
                self._failed(expensive, error)

        columns = self.columns(expensive)
        return run_startup(
            (
                create,
                install,
                lambda: created().prioritize_run_ids(priority),
                lambda: self._host.connect_worker(created(), expensive),
                lambda: self._host.set_loading(columns, loading=False),
                lambda: self._host.set_loading(columns, run_ids=run_ids, loading=True),
                lambda: self._host.submit_worker(created(), expensive),
            ),
            current=current, abandon=abandon, failed=failed,
        )

    def prioritize(self, run_ids: Any = None) -> None:
        # The view lookup and the first update can both replace the jobs.
        targets = [
            (channel, channel.generation)
            for channel in (self._basic, self._expensive) if channel.active
        ]
        if not targets:
            return
        priority = self._host.priority_run_ids(run_ids)
        for channel, generation in targets:
            if channel.receiving(generation) and channel.worker is not None:
                channel.worker.prioritize_run_ids(priority)

    def status(self, generation: int, message: str, *, expensive: bool) -> None:
        if self._channel(expensive).receiving(generation):
            self._host.show_status(message, 0)

    @staticmethod
    def _matches(channel: _Channel, generation: int, path: str) -> bool:
        return (
            channel.accepts(generation)
            and channel.path is not None
            and logical_database_path(path) == logical_database_path(channel.path)
        )

    def _accepts(self, channel: _Channel, generation: int, path: str) -> bool:
        return (
            self._matches(channel, generation, path)
            and self._host.can_publish(path)
            and channel.accepts(generation)
        )

    def publish(self, generation: int, path: str, runs: RunMetadata, *, expensive: bool) -> None:
        channel = self._channel(expensive)
        if not self._accepts(channel, generation, path) or not channel.receiving(generation):
            return
        nested = channel.publishing
        channel.publishing = True
        try:
            if nested:
                # The sender can reuse its rows before this publication unwinds.
                queued = deepcopy(runs)
                if channel.receiving(generation):
                    channel.pending_batches.append(queued)
                return
            self._publish_batch(generation, path, runs, expensive=expensive)
            while channel.accepts(generation) and channel.pending_batches:
                self._publish_batch(generation, path, channel.pending_batches.popleft(), expensive=expensive)
        except Exception as error:
            if channel.accepts(generation):
                # A cancel callback can deliver another batch or retire this job.
                channel.pending_batches.clear()
                channel.defer_completion(error)
                self._cancel(channel.worker)
        finally:
            if not nested and channel.accepts(generation):
                channel.publishing = False
                deferred = channel.deferred_completion
                channel.deferred_completion = None
                if deferred is not None:
                    self.finish(generation, path, deferred[0], expensive=expensive)

    def _publish_batch(self, generation: int, path: str, runs: RunMetadata, *, expensive: bool) -> None:
        channel = self._channel(expensive)
        instance = channel.instance
        if not self._accepts(channel, generation, path):
            return
        if not self._host.source_current(path, instance) or not channel.accepts(generation):
            return
        # The host receives mutable rows. Decide which indicators to clear
        # before handing them over, preserving independent shape and size updates.
        completed: list[tuple[tuple[str, ...], list[object]]]
        if expensive:
            completed = [
                ((name,), [row.get("guid") for row in runs.values() if fields.intersection(row)])
                for name, fields in EXPENSIVE_METADATA_FIELDS
            ]
        else:
            completed = [(BASIC_METADATA_COLUMNS, [row.get("guid") for row in runs.values()])]
        self._host.publish(runs)
        if not channel.accepts(generation):
            return
        if not self._host.source_current(path, instance, after_publication=True):
            return
        if not self._accepts(channel, generation, path):
            return
        for columns, guids in completed:
            if not channel.accepts(generation):
                return
            self._host.set_loading(columns, guids=guids, loading=False)

    def finish(self, generation: int, path: str, error: object, *, expensive: bool) -> None:
        channel = self._channel(expensive)
        if not self._matches(channel, generation, path):
            return
        if channel.publishing:
            channel.defer_completion(error)
            return
        instance = channel.instance
        channel.clear()
        channel.failed = error is not None
        # Retire a finished job even if its view has gone away; do not touch the
        # newly selected view's indicators or report errors against that view.
        if not self._host.can_publish(path) or not channel.current(generation):
            return
        if isinstance(error, DatabaseInstanceChangedError):
            expected = [self._channel(stage).generation + 1 for stage in (False, True)]
            self.cancel()
            if self._both_current(expected):
                self._host.reload(path)
            return
        if not self._host.source_current(path, instance) or not channel.current(generation):
            return
        self._host.set_loading(self.columns(expensive), loading=False)
        if not channel.current(generation):
            return
        if error is not None:
            self._failed(expensive, error)
        elif not any(self._channel(stage).active or self._channel(stage).failed for stage in (False, True)):
            self._host.show_status("Run details loaded.", 5000)
