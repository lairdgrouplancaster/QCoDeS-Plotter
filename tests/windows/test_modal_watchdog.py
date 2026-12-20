"""An unanswered modal window must fail its test instead of hanging the worker."""

import time

import pytest
from PyQt6 import QtCore, QtWidgets, sip

from qplot.windows._error_dialog import ErrorDialog
from tests.support.modal_watchdog import ModalWatchdog, UnexpectedErrorDialogs

SAFETY_NET_MS = 10_000


def _run_with_safety_net(block):
    """Answer any window after a bound so a regression fails instead of hanging."""
    rescued = []

    def rescue():
        for widget in (QtWidgets.QApplication.activePopupWidget(),
                       QtWidgets.QApplication.activeModalWidget()):
            if widget is not None:
                rescued.append(widget.windowTitle())
                widget.close()

    safety_net = QtCore.QTimer()
    safety_net.setInterval(SAFETY_NET_MS)
    safety_net.timeout.connect(rescue)
    safety_net.start()
    try:
        started = time.monotonic()
        result = block()
        return result, time.monotonic() - started, rescued
    finally:
        safety_net.stop()


@pytest.mark.modal_dialogs
@pytest.mark.parametrize("parented", [False, True], ids=["top-level", "parented"])
def test_watchdog_closes_unanswered_error_dialog(parented):
    # A worker error reaching show_error opens this dialog with exec().
    parent = QtWidgets.QMainWindow() if parented else None
    dialog = ErrorDialog("Database Refresh Failed", "injected refresh failure", "detail", parent=parent)
    watchdog = ModalWatchdog(0.2, interval_ms=20)
    watchdog.start()
    try:
        result, elapsed, rescued = _run_with_safety_net(dialog.exec)
    finally:
        watchdog.stop()
        if parent is not None:
            parent.deleteLater()
    assert rescued == []
    assert result == QtWidgets.QDialog.DialogCode.Rejected
    assert elapsed < SAFETY_NET_MS / 1000
    [closed] = watchdog.closed
    assert (closed.kind, closed.type_name) == ("modal", "ErrorDialog")
    assert "Database Refresh Failed" in closed.text and "injected refresh failure" in closed.text


def test_watchdog_closes_static_message_box_and_popup_menu():
    # Static QMessageBox helpers create their dialog in C++, beyond Python patches.
    watchdog = ModalWatchdog(0.2, interval_ms=20)
    watchdog.start()
    try:
        menu = QtWidgets.QMenu()
        menu.addAction("Horizontal cut")
        _result, elapsed, rescued = _run_with_safety_net(lambda: (
            QtWidgets.QMessageBox.critical(None, "Could not apply plot settings", "injected"),
            menu.exec(QtCore.QPoint(5, 5)),
        ))
    finally:
        watchdog.stop()
    assert rescued == []
    assert elapsed < SAFETY_NET_MS / 1000
    assert [(closed.kind, closed.type_name) for closed in watchdog.closed] == [
        ("modal", "QMessageBox"), ("popup", "QMenu"),
    ]
    assert "injected" in watchdog.closed[0].text
    assert "Horizontal cut" in watchdog.closed[1].text


def test_answered_dialog_is_not_reported():
    watchdog = ModalWatchdog(5, interval_ms=20)
    dialog = QtWidgets.QDialog()
    QtCore.QTimer.singleShot(50, dialog.accept)
    watchdog.start()
    try:
        assert dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted
    finally:
        watchdog.stop()
    assert watchdog.closed == []


def test_integration_tests_run_under_the_modal_watchdog(modal_watchdog):
    assert modal_watchdog.active
    # CI stops a test after 90 s; the watchdog must report first.
    assert modal_watchdog.limit_seconds == 30


def test_unexpected_error_dialog_is_answered_at_once_with_its_text(unexpected_error_dialogs):
    # The hung workers were blocked in MainWindow.show_error's ErrorDialog.exec().
    dialog = ErrorDialog("Refresh Failed", "A terminal trusted-reader failure", "TrustedReadSessionFailedError")
    try:
        result, elapsed, rescued = _run_with_safety_net(dialog.exec)
        assert rescued == []
        assert result == QtWidgets.QDialog.DialogCode.Rejected
        assert elapsed < 1
        assert unexpected_error_dialogs.recorded == [
            "Refresh Failed | A terminal trusted-reader failure | TrustedReadSessionFailedError"]
    finally:
        # This test expects the dialog; the guard must not fail it at teardown.
        unexpected_error_dialogs.clear()


def test_recovery_choice_is_not_taken_by_the_guard():
    guard = UnexpectedErrorDialogs()
    dialog = ErrorDialog("Database Load Failed", "Could not load this database.")
    dialog.add_recovery_action("Choose database…")
    assert guard.exec_replacement()(dialog) != ErrorDialog.RecoveryRequested
    assert guard.recorded == ["Database Load Failed | Could not load this database."]


def test_repeated_error_dialogs_keep_the_failure_message_short():
    # A failure repeated on every refresh tick reopens the same dialog.
    guard = UnexpectedErrorDialogs(keep=2)
    for attempt in range(50):
        dialog = ErrorDialog("Refresh Failed", f"Attempt {attempt}")
        guard.exec_replacement()(dialog)
        dialog.deleteLater()
    assert guard.count == 50
    assert guard.summary() == "Refresh Failed | Attempt 0; Refresh Failed | Attempt 1; and 48 more"


def test_answered_error_dialog_is_left_to_its_caller():
    # A real exec() does not delete the dialog; neither may the guard.
    guard = UnexpectedErrorDialogs()
    dialog = ErrorDialog("Refresh Failed", "A failure")
    destroyed = []
    dialog.destroyed.connect(lambda: destroyed.append(True))
    guard.exec_replacement()(dialog)
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete.value)
    QtWidgets.QApplication.processEvents()
    assert destroyed == [] and not sip.isdeleted(dialog)
    dialog.deleteLater()


@pytest.mark.modal_dialogs
def test_marked_tests_answer_real_error_dialogs(unexpected_error_dialogs):
    assert unexpected_error_dialogs is None
