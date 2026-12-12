"""Dismissed menus and confirmations release their widgets while the owner stays open."""

import pytest
from PyQt6 import QtCore, QtGui, QtTest, sip
from PyQt6 import QtWidgets as qtw

from qplot.windows._small_dialogs import confirm_action
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.typed_run_keyboard_launch import (
    typed_run_window as typed_run_window,
)


@pytest.mark.parametrize("kind", ["columns", "dock", "close-all", "confirm"])
def test_dismissed_transient_widget_retires(typed_run_window, qapplication, kind):
    main, runs = typed_run_window
    main.open_run_preview_plot(runs[0][1], "signal")
    wait_for(lambda: len(main.windows) == 1 and hasattr(main.windows[0], "axis_data")
             and not main.windows[0].worker.running)
    plot = main.windows[0]
    main.config.config["user_preference"]["confirm_close_all"] = True

    expected = qtw.QMenu if kind in ("columns", "dock") else qtw.QMessageBox
    seen = []
    timer = QtCore.QTimer()
    timeout = QtCore.QTimer()
    timeout.setSingleShot(True)

    def dismiss():
        widget = qapplication.activePopupWidget() or qapplication.activeModalWidget()
        if isinstance(widget, expected):
            timer.stop()
            seen.append(widget)
            QtTest.QTest.keyClick(widget, QtCore.Qt.Key.Key_Escape)

    def abort():
        for owner in (plot, main):
            for widget in owner.findChildren(expected):
                if widget.isVisible():
                    widget.close()

    timer.timeout.connect(dismiss)
    timeout.timeout.connect(abort)
    for _ in range(2):
        timer.start(10)
        timeout.start(15_000)
        try:
            if kind == "columns":
                main.RunList._open_header_menu(QtCore.QPoint(18, 6))
            elif kind == "dock":
                dock = plot.axes_dock
                point = dock.rect().center()
                event = QtGui.QContextMenuEvent(
                    QtGui.QContextMenuEvent.Reason.Mouse, point, dock.mapToGlobal(point),
                )
                qapplication.sendEvent(dock, event)
            elif kind == "close-all":
                main.closeAll()
            else:
                assert not confirm_action(plot, "Close plot?", "Close this plot?", affirmative="Close plot")
            assert timeout.isActive()
        finally:
            timer.stop()
            timeout.stop()
        qapplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        assert plot.isVisible() and plot in main.windows
    assert len(seen) == 2
    assert all(sip.isdeleted(widget) for widget in seen)
