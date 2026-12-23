"""Shared lifecycle helpers for tests that create a real qPlot main window."""

import time

from PyQt6 import QtCore, QtWidgets, sip
from pytest import MonkeyPatch


def wait_for_exports(window, timeout_ms=12_000):
    """Wait for worker serialization and GUI publication, reporting failures."""
    manager = window._export_task_manager
    deadline = time.monotonic() + timeout_ms / 1000
    while manager.tasks:
        if time.monotonic() >= deadline:
            raise AssertionError("CSV exports did not finish before the deadline")
        QtWidgets.QApplication.processEvents()
        time.sleep(0.01)
    assert not [task.error for task in manager.history if task.error is not None]


def close_main_window(window, timeout_ms=12_000):
    """Close via the real coordinator, then release the test's Qt objects."""

    from qplot.windows import main
    from qplot.windows._plotWin import plotWidget

    # Closing a plot intentionally retains it when another plot uses its data.
    # Once the entire test window shuts down, delete even those hidden sources.
    plots = [
        widget for widget in QtWidgets.QApplication.topLevelWidgets()
        if isinstance(widget, plotWidget)
        and getattr(widget, "threadPool", None) is window.threadPool
    ]
    app = QtWidgets.QApplication.instance()
    assert app is not None
    deadline = time.monotonic() + timeout_ms / 1000
    # Answer confirmation and contain process-wide exit requests. Other
    # windows can belong to the same test and share this QApplication.
    with MonkeyPatch.context() as patch:
        patch.setattr(main, "ask_confirmation_with_dont_ask_again",
                      lambda *args, **kwargs: QtWidgets.QMessageBox.StandardButton.Yes)
        patch.setattr(main, "confirm_action", lambda *args, **kwargs: True)
        patch.setattr(QtWidgets.QApplication, "closeAllWindows", lambda: None)
        patch.setattr(app, "quit", lambda: None)
        window.close()
        while not window._shutdown_ready or window._shutdown_background_work_active():
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"Window background work did not stop: {window._shutdown.state.diagnostics}"
                )
            app.processEvents()
            time.sleep(0.01)
    # Deferred deletion below can destroy even a plot that never received
    # its close event. Verify owner release separately from Qt disposal.
    registered = len(window.windows)
    shutdown = window._shutdown.state
    assert window.run_selection.dataset is None
    assert window.dataset_holder == {}
    for plot in plots:
        if not sip.isdeleted(plot):
            plot.deleteLater()
    window.deleteLater()
    app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    app.processEvents()
    assert not shutdown.deadline_exhausted, shutdown.final_diagnostics
    assert not shutdown.diagnostics, shutdown.diagnostics
    assert registered == 0, f"{registered} plot windows still registered after shutdown"
    assert all(sip.isdeleted(plot) for plot in plots)
