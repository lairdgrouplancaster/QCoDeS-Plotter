"""GUI shutdown policy, separate from the process-level termination backstop."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from time import monotonic
from typing import TYPE_CHECKING, Protocol

from PyQt6 import QtGui
from PyQt6 import QtWidgets as qtw

from ._database_detail_state import detail_controller
from ._shutdown_resources import ShutdownResources, shutdown_error, shutdown_step

if TYPE_CHECKING:
    from .main import MainWindow


class DiagnosticPersistence(Protocol):
    def __call__(
        self,
        *,
        started_at: float,
        total_timeout: float,
        diagnostics: tuple[str, ...],
    ) -> None: ...


class ShutdownPhase(Enum):
    RUNNING = auto()
    WAITING = auto()
    READY = auto()


@dataclass
class ShutdownState:
    phase: ShutdownPhase = ShutdownPhase.RUNNING
    started_at: float | None = None
    diagnostic_deadline: float | None = None
    hard_deadline: float | None = None
    cleanup_escalated: bool = False
    escalation_diagnostics: tuple[str, ...] = ()
    liveness_diagnostics: tuple[str, ...] = ()
    final_diagnostics: tuple[str, ...] = ()
    deadline_exhausted: bool = False

    @property
    def diagnostics(self) -> tuple[str, ...]:
        return (*self.escalation_diagnostics, *self.liveness_diagnostics)


class ShutdownCoordinator:
    """Cancel in the established order and poll against one fixed deadline."""

    def __init__(
        self,
        window: MainWindow,
        *,
        timeout_seconds: float,
        diagnostic_grace_seconds: float,
        persist_diagnostics: DiagnosticPersistence,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.window = window
        self.resources = ShutdownResources(window)
        self.state = ShutdownState()
        self.timeout_seconds = timeout_seconds
        self.diagnostic_grace_seconds = diagnostic_grace_seconds
        self.persist_diagnostics = persist_diagnostics
        self.clock = clock

    @property
    def waiting(self) -> bool:
        return self.state.phase is ShutdownPhase.WAITING

    @property
    def ready(self) -> bool:
        return self.state.phase is ShutdownPhase.READY

    def begin(self, event: QtGui.QCloseEvent) -> None:
        """Start only after the main window has confirmed the user's request."""
        window = self.window
        self._arm_deadline()
        diagnostics: list[str] = []
        with shutdown_step(diagnostics, "column width save"):
            run_table = getattr(window, "RunList", None)
            if run_table is not None:
                run_table.finish_pending_column_width_save()
        self._cancel_background_work(diagnostics)
        diagnostics.extend(self._invalidate_database_publications())
        with shutdown_step(diagnostics, "plot close"):
            window.close_plot_windows(confirm=False, status=False)
        with shutdown_step(diagnostics, "database close"):
            window.finish_database_shutdown()
        self.state.escalation_diagnostics += tuple(diagnostics)

        if self.background_work_active():
            event.ignore()
            window.hide()
            window._shutdown_timer.start()
            return

        self.state.phase = ShutdownPhase.READY
        event.accept()
        qtw.QApplication.closeAllWindows()

    def _arm_deadline(self) -> None:
        # Diagnostic persistence gets a grace inside the total bound, never
        # after it. The independent process fail-safe retains its own deadline.
        started_at = self.clock()
        timeout = max(0.0, self.timeout_seconds)
        grace = min(self.diagnostic_grace_seconds, timeout * 0.25)
        hard_deadline = started_at + timeout
        self.state = ShutdownState(
            # Cancellation callbacks can re-enter closeEvent and dispatch queued results.
            phase=ShutdownPhase.WAITING,
            started_at=started_at,
            diagnostic_deadline=hard_deadline - grace,
            hard_deadline=hard_deadline,
        )
        process_fail_safe = getattr(self.window, "_shutdown_process_fail_safe", None)
        if process_fail_safe is not None:
            diagnostic = process_fail_safe.arm(
                started_at=started_at,
                diagnostic_deadline=self.state.diagnostic_deadline,
                hard_deadline=hard_deadline,
            )
            if diagnostic:
                self.state.escalation_diagnostics = (diagnostic,)
                self._publish_diagnostics()

    def _cancel_background_work(self, diagnostics: list[str]) -> None:
        from ._statistics_task import cancel_statistics

        window = self.window
        with shutdown_step(diagnostics, "launch update check"):
            retire = getattr(window, "retire_launch_check", None)
            if callable(retire):
                retire()
        with shutdown_step(diagnostics, "statistics cancellation"):
            cancel_statistics(window)
        # Fence queued refresh timeouts before asking any worker to cancel.
        with shutdown_step(diagnostics, "automatic refresh shutdown"):
            stop = getattr(window, "shutdown_automatic_refresh", None)
            if callable(stop):
                stop()
            else:
                window.monitor.stop()
        with shutdown_step(diagnostics, "trusted derived shutdown"):
            derived_bridge = getattr(window, "_trusted_derived_bridge", None)
            if derived_bridge is not None:
                derived_bridge.shutdown()
        with shutdown_step(diagnostics, "preview shutdown"):
            preview = getattr(getattr(window, "infoBox", None), "preview", None)
            if preview is not None:
                preview.shutdown()
        with shutdown_step(diagnostics, "startup timer stop"):
            window.startupDatabaseTimer.stop()
        diagnostics.extend(self.resources.cancel_database_workers())
        with shutdown_step(diagnostics, "plot cancellation"):
            self.resources.cancel_plot_work(diagnostics=diagnostics)

    def _invalidate_database_publications(self) -> tuple[str, ...]:
        window = self.window
        diagnostics: list[str] = []
        with shutdown_step(diagnostics, "load invalidation"):
            window._database_loader.invalidate(cancel=False)
        with shutdown_step(diagnostics, "detail invalidation"):
            detail_controller(window).invalidate(cancel=False)
        with shutdown_step(diagnostics, "refresh invalidation"):
            window._database_refresher.invalidate(cancel=False)
        with shutdown_step(diagnostics, "selection invalidation"):
            window.run_selection.invalidate_publication()
        return tuple(diagnostics)

    def _publish_diagnostics(self) -> None:
        process_fail_safe = getattr(self.window, "_shutdown_process_fail_safe", None)
        if process_fail_safe is not None:
            process_fail_safe.update_diagnostics(self.state.diagnostics)

    def background_work_active(self) -> bool:
        try:
            status = self.resources.inspect()
        except BaseException as error:
            # An incomplete inventory is never evidence that Qt can be destroyed.
            self.state.liveness_diagnostics = (f"inventory raised {shutdown_error(error)}",)
            self._publish_diagnostics()
            return True
        self.state.liveness_diagnostics = status.diagnostics
        self._publish_diagnostics()
        return status.active

    def _escalate_cleanup(self) -> None:
        if self.state.cleanup_escalated:
            return
        self.state.cleanup_escalated = True
        diagnostics: list[str] = []
        with shutdown_step(diagnostics, "cleanup escalation"):
            diagnostics.extend(self.resources.escalate_cleanup())
        if diagnostics:
            self.state.escalation_diagnostics += tuple(diagnostics)
            self._publish_diagnostics()

    def poll(self) -> None:
        if not self.waiting:
            return
        active = self.background_work_active()
        if active and not self.state.cleanup_escalated:
            self._escalate_cleanup()
            active = self.background_work_active()
        deadline = self.state.diagnostic_deadline
        assert deadline is not None, "Shutdown must be armed before polling"
        if active and self.clock() < deadline:
            return
        self._complete(deadline_exhausted=active)

    def _complete(self, *, deadline_exhausted: bool) -> None:
        """Stop GUI polling; the process entry point still verifies quiescence."""
        window = self.window
        window._shutdown_timer.stop()
        window.reader_retirement.stop_polling()
        if deadline_exhausted:
            diagnostics = self.state.diagnostics or (
                "background work remained active without diagnostics",
            )
            self.state.final_diagnostics = diagnostics
            process_fail_safe = getattr(window, "_shutdown_process_fail_safe", None)
            if process_fail_safe is not None:
                process_fail_safe.update_diagnostics(diagnostics)
                process_fail_safe.persist_async()
            else:
                started_at = self.state.started_at
                assert started_at is not None, (
                    "Shutdown must be armed before completion"
                )
                self.persist_diagnostics(
                    started_at=started_at,
                    total_timeout=self.timeout_seconds,
                    diagnostics=diagnostics,
                )
        self.state.deadline_exhausted = deadline_exhausted
        self.state.phase = ShutdownPhase.READY
        qtw.QApplication.closeAllWindows()
        application = qtw.QApplication.instance()
        if application is not None and isinstance(window, qtw.QWidget):
            application.quit()
