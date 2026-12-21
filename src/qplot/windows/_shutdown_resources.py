"""Live inventory of the background resources owned by a main window.

Pools are registered at creation. Worker attributes are resolved when cancelling,
and reader membership is observed on every scan: retirement can change it while
shutdown is in progress. This inventory never owns database connections itself.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from PyQt6 import QtCore

from ._auto_plot import cancel_auto_plot

if TYPE_CHECKING:
    from .main import MainWindow


class WorkerPool(Protocol):
    def activeThreadCount(self) -> int: ...
    def clear(self) -> None: ...


@dataclass(frozen=True)
class ResourceStatus:
    active: bool
    diagnostics: tuple[str, ...]


def shutdown_error(error: object) -> str:
    """A broken exception formatter must not interrupt cancellation or polling."""
    try:
        message = str(error)
    except BaseException:
        message = "message unavailable"
    return f"{type(error).__name__}: {message}"


@contextmanager
def shutdown_step(diagnostics: list[str] | None, name: str) -> Iterator[None]:
    """Keep later cleanup reachable during confirmed shutdown, even on interruption."""
    try:
        yield
    except BaseException as error:
        if diagnostics is None:
            # Database replacement also cancels plots. It must abort on failure.
            raise
        diagnostics.append(f"{name} raised {shutdown_error(error)}")


class ShutdownResources:
    """Enumerate, cancel, and inspect resources without waiting on the GUI thread."""

    def __init__(self, window: MainWindow) -> None:
        self.window = window
        self._pools: list[tuple[str, WorkerPool]] = []
        self._workers: list[tuple[str, Callable[[], None] | None]] = []

    def register_pool(self, name: str, pool: WorkerPool) -> None:
        self._pools.append((name, pool))

    @property
    def pools(self) -> tuple[tuple[str, WorkerPool], ...]:
        """A stable view of the pools whose lifetimes belong to this window."""
        return tuple(self._pools)

    def watch_worker(
        self,
        attribute: str,
        *,
        cancel: Callable[[], None] | None = None,
    ) -> None:
        self._workers.append((attribute, cancel))

    def create_pool(
        self,
        name: str,
        *,
        parent: QtCore.QObject | None = None,
        max_threads: int = 1,
    ) -> QtCore.QThreadPool:
        pool = QtCore.QThreadPool(parent)
        pool.setMaxThreadCount(max_threads)
        self.register_pool(name, pool)
        return pool

    def cancel_database_workers(self) -> tuple[str, ...]:
        # Registration order is the existing cancellation order. Resolve the
        # current worker, since each database action replaces it for a new job.
        diagnostics: list[str] = []
        for attribute, cancel in tuple(self._workers):
            with shutdown_step(diagnostics, f"{attribute} cancellation"):
                if cancel is not None:
                    cancel()
                else:
                    worker = getattr(self.window, attribute, None)
                    if worker is not None:
                        worker.cancel()
        return tuple(diagnostics)

    def read_services(self):
        """Include active, pending, and retired readers, without duplicate probes."""
        window = self.window
        services = set(getattr(window, "_retired_trusted_read_services", ()))
        active_service = getattr(window, "_trusted_read_service", None)
        if active_service is not None:
            services.add(active_service)
        services.update(getattr(window, "_pending_trusted_read_services", {}).values())
        return services

    def cancel_plot_work(self, *, diagnostics: list[str] | None = None) -> None:
        from ._shared_refresh import iter_plot_sources

        with shutdown_step(diagnostics, "auto-plot cancellation"):
            cancel_auto_plot(self.window)
        workers = set(getattr(self.window, "_plot_workers", ()))
        cancelled = set()
        with shutdown_step(diagnostics, "plot source traversal"):
            for window in iter_plot_sources(self.window):
                with shutdown_step(diagnostics, "plot refresh cancellation"):
                    worker = getattr(window, "worker", None)
                    if worker is not None:
                        workers.add(worker)
                    cancel_refresh = getattr(window, "_cancel_plot_refresh", None)
                    if callable(cancel_refresh):
                        cancel_refresh()
                        if worker is not None:
                            cancelled.add(worker)

        for worker in workers - cancelled:
            with shutdown_step(diagnostics, "plot worker cancellation"):
                cancel = getattr(worker, "cancel", None)
                if callable(cancel):
                    cancel()

        with shutdown_step(diagnostics, "plot queue clear"):
            pool = getattr(self.window, "threadPool", None)
            clear = getattr(pool, "clear", None)
            if callable(clear):
                clear()

    def inspect(self) -> ResourceStatus:
        diagnostics = []
        active = False
        for pool_name, pool in self.pools:
            try:
                count = pool.activeThreadCount()
            except BaseException as error:
                active = True
                diagnostics.append(
                    f"pool {pool_name}: liveness raised {shutdown_error(error)}"
                )
                continue
            if count > 0:
                active = True
                diagnostics.append(f"pool {pool_name}: active_threads={count}")

        exports = getattr(self.window, "_export_task_manager", None)
        if exports is not None:
            # A finished worker still owns a stage until GUI publication or
            # cancellation cleanup has run. Do not destroy that owner early.
            try:
                exports.poll()
                if exports.tasks:
                    active = True
                    diagnostics.append(f"pending_csv_exports={len(exports.tasks)}")
            except BaseException as error:
                active = True
                diagnostics.append(f"export poll raised {shutdown_error(error)}")

        reap_services = getattr(
            self.window, "_reap_retired_trusted_read_services", None
        )
        if callable(reap_services):
            try:
                reap_services()
            except BaseException as error:
                active = True
                diagnostics.append(
                    f"retired-service reaper raised {shutdown_error(error)}"
                )
        diagnostics.extend(
            getattr(self.window, "_retired_service_reap_diagnostics", {}).values()
        )
        for service in self.read_services():
            service_label = (
                f"{type(service).__module__}.{type(service).__qualname__}"
                f"@{id(service):x}"
            )
            service_errors = []
            for error_name in ("fatal_error", "close_error"):
                try:
                    service_error = getattr(service, error_name, None)
                except BaseException as error:
                    active = True
                    service_errors.append(
                        f"{error_name} probe raised {shutdown_error(error)}"
                    )
                    continue
                if service_error is not None:
                    service_errors.append(
                        f"{error_name}={shutdown_error(service_error)}"
                    )
            try:
                liveness = service.liveness()
            except BaseException as error:
                active = True
                diagnostics.append(
                    f"service {service_label}: liveness raised "
                    f"{shutdown_error(error)}"
                    + ("; " + "; ".join(service_errors) if service_errors else "")
                )
                continue
            field_names = (
                "dispatcher_alive",
                "control_alive",
                "helper_alive",
                "helper_pid",
                "receiver_alive",
                "open_supervisor_endpoints",
                "unreaped_incarnations",
                "resource_cleanup_pending",
                "outstanding_requests",
                "closing",
                "closed",
            )
            values = {
                field_name: getattr(liveness, field_name, None)
                for field_name in field_names
            }
            service_active = bool(
                values["dispatcher_alive"]
                or values["control_alive"]
                or values["helper_alive"]
                or values["receiver_alive"]
                or values["open_supervisor_endpoints"]
                or values["unreaped_incarnations"]
                or values["resource_cleanup_pending"]
                or values["outstanding_requests"]
                or not values["closed"]
            )
            if service_active:
                active = True
                diagnostics.append(
                    f"service {service_label}: "
                    + ", ".join(
                        f"{field_name}={values[field_name]!r}"
                        for field_name in field_names
                    )
                    + ("; " + "; ".join(service_errors) if service_errors else "")
                )

        preview = getattr(getattr(self.window, "infoBox", None), "preview", None)
        preview_workers = getattr(preview, "_workers", {})
        if preview_workers:
            active = True
            diagnostics.append(f"preview_workers={len(preview_workers)}")
        derived_bridge = getattr(self.window, "_trusted_derived_bridge", None)
        if derived_bridge is not None:
            try:
                if derived_bridge.background_active():
                    active = True
                    diagnostic = derived_bridge.shutdown_diagnostic()
                    if diagnostic:
                        diagnostics.append(diagnostic)
            except BaseException as error:
                active = True
                diagnostics.append(
                    "trusted derived bridge liveness raised "
                    f"{shutdown_error(error)}"
                )
        if not active and callable(reap_services):
            # A broker can finish after the initial reap but before its
            # liveness snapshot. Reap that newly closed reader before the
            # shutdown path stops the reaper timer and accepts the close.
            try:
                reap_services()
            except BaseException as error:
                active = True
                diagnostics.append(
                    f"final retired-service reap raised {shutdown_error(error)}"
                )
        return ResourceStatus(active, tuple(diagnostics))

    def escalate_cleanup(self) -> tuple[str, ...]:
        escalation_diagnostics: list[str] = []
        with shutdown_step(escalation_diagnostics, "plot cancellation"):
            self.cancel_plot_work(diagnostics=escalation_diagnostics)

        for pool_name, pool in self.pools:
            with shutdown_step(escalation_diagnostics, f"pool {pool_name} clear"):
                exports = getattr(self.window, "_export_task_manager", None)
                if pool is not getattr(exports, "pool", None):
                    pool.clear()

        with shutdown_step(escalation_diagnostics, "preview shutdown"):
            preview = getattr(getattr(self.window, "infoBox", None), "preview", None)
            shutdown = getattr(preview, "shutdown", None)
            if callable(shutdown):
                shutdown()

        with shutdown_step(escalation_diagnostics, "trusted derived cleanup"):
            derived_bridge = getattr(self.window, "_trusted_derived_bridge", None)
            if derived_bridge is not None:
                escalation_diagnostics.extend(derived_bridge.escalate_cleanup())

        with shutdown_step(escalation_diagnostics, "service inventory"):
            for service in self.read_services():
                with shutdown_step(escalation_diagnostics, "service cleanup escalation"):
                    escalate = getattr(service, "escalate_cleanup_async", None)
                    if not callable(escalate):
                        escalate = getattr(service, "close_async", None)
                    if callable(escalate):
                        escalate()

        with shutdown_step(escalation_diagnostics, "retired-service escalation reap"):
            reap_services = getattr(self.window, "_reap_retired_trusted_read_services", None)
            if callable(reap_services):
                reap_services()
        return tuple(escalation_diagnostics)
