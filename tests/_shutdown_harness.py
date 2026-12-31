"""Construct the real shutdown coordinator around focused window doubles."""

from time import monotonic

from PyQt6 import QtCore

from qplot import _process_shutdown as process_shutdown
from qplot.windows import main as main_window
from qplot.windows._reader_retirement import ReaderRetirement
from qplot.windows._shutdown_coordinator import (
    ShutdownCoordinator,
    ShutdownPhase,
    ShutdownState,
)
from tests._database_load_fakes import seed_load
from tests._database_refresh_fakes import seed_refresh
from tests.support.windows.run_selection import run_selection


def attach_shutdown(window, *, waiting=False):
    """Register only the pools/workers supplied by this test's window double."""
    if not hasattr(window, "active_plot_workers"):
        window.active_plot_workers = ()
    if not hasattr(window, "reader_retirement"):
        window.reader_retirement = ReaderRetirement(lambda _: False, QtCore.QTimer())
    if not hasattr(window, "database_read_services"):
        window.database_read_services = lambda: set(window.reader_retirement.services)
    if "_database_loader" not in window.__dict__:
        seed_load(window, generation=getattr(window, "database_load_generation", 0))
    seed_refresh(window)
    run_selection(window)
    if not hasattr(window, "_shutdown"):
        window._shutdown = ShutdownCoordinator(
            window,
            timeout_seconds=main_window._APPLICATION_SHUTDOWN_TIMEOUT_SECONDS,
            diagnostic_grace_seconds=main_window._APPLICATION_SHUTDOWN_DIAGNOSTIC_GRACE_SECONDS,
            persist_diagnostics=process_shutdown.persist_shutdown_diagnostics,
        )
        resources = window._shutdown.resources
        for name in dir(window):
            if name == "threadPool" or name.endswith("ThreadPool"):
                resources.register_pool(name, getattr(window, name))
            if name.startswith(("_database_", "_test_database_")) and name.endswith("_worker"):
                resources.watch_worker(name)
    if waiting:
        now = monotonic()
        window._shutdown.state = ShutdownState(
            phase=ShutdownPhase.WAITING,
            started_at=now,
            diagnostic_deadline=now + 1.0,
            hard_deadline=now + 1.25,
        )
    return window._shutdown
