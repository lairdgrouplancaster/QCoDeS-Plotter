"""Default integration isolation, with an explicit lightweight pure-test scope."""

import os
import runpy
import sqlite3
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

# Shared assertions need the same detailed failure output as collected tests.
pytest.register_assert_rewrite("tests.support")

pytest_plugins = ["tests._ci_scheduling", "tests._ci_annotations"]

_TEST_LOG_DIRECTORY = pytest.StashKey[tuple[Path, object, pytest.MonkeyPatch]]()


def pytest_configure(config):
    """Keep pytest and its subprocesses out of the user's qPlot log."""
    from qplot import diagnostics
    from tests.support import log_directories

    directory = log_directories.create()
    # Subprocesses resolve the default log from their home. Windows uses
    # USERPROFILE and POSIX uses HOME, including when a child copies the environment.
    profile = pytest.MonkeyPatch()
    profile.setenv("HOME", str(directory))
    profile.setenv("USERPROFILE", str(directory))
    config.stash[_TEST_LOG_DIRECTORY] = (directory, diagnostics.default_log_file, profile)
    diagnostics.default_log_file = lambda: directory / diagnostics.LOG_FILE_NAME


def pytest_unconfigure(config):
    import shutil

    from qplot import diagnostics

    stashed = config.stash.get(_TEST_LOG_DIRECTORY, None)
    if stashed is not None:
        directory, original_default_log_file, profile = stashed
        diagnostics._reset_logging_for_tests()
        diagnostics.default_log_file = original_default_log_file
        profile.undo()
        shutil.rmtree(directory, ignore_errors=True)


def pytest_sessionstart(session):
    """CI must test the exact downloaded wheels in every pytest worker."""
    audit_path = os.environ.get("QPLOT_CI_WHEEL_AUDIT")
    if audit_path:
        runpy.run_path(audit_path)


def ensure_qapplication():
    """Return the process-wide QApplication, creating it for headless tests."""
    from PyQt6 import QtWidgets as qtw

    app = qtw.QApplication.instance()
    if app is None:
        app = qtw.QApplication([])
    return app


@pytest.fixture(scope="session")
def qapplication():
    return ensure_qapplication()


# Below CI's 90 s per-test timeout, so the watchdog's report comes first.
MODAL_LIMIT_SECONDS = 30


@pytest.fixture
def modal_watchdog(qapplication):
    """Fail, rather than hang, when a test leaves a modal window unanswered."""
    from tests.support.modal_watchdog import ModalWatchdog

    watchdog = ModalWatchdog(MODAL_LIMIT_SECONDS)
    watchdog.start()
    yield watchdog
    watchdog.stop()
    if watchdog.closed:
        pytest.fail(
            f"Closed modal or popup windows left unanswered for {MODAL_LIMIT_SECONDS} s: "
            + "; ".join(closed.describe() for closed in watchdog.closed),
            pytrace=False,
        )


@pytest.fixture
def unexpected_error_dialogs(request, qapplication):
    """Answer qPlot's error dialogs at once, then fail the test at teardown.

    Tests that answer a real error dialog themselves use the ``modal_dialogs``
    marker. Tests may also patch ``ErrorDialog.exec`` as before.
    """
    if request.node.get_closest_marker("modal_dialogs") is not None:
        yield None
        return
    from qplot.windows._error_dialog import ErrorDialog
    from tests.support.modal_watchdog import UnexpectedErrorDialogs

    guard = UnexpectedErrorDialogs()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ErrorDialog, "exec", guard.exec_replacement())
        yield guard
    if guard.count:
        pytest.fail(
            "Unexpected qPlot error dialog (answered automatically): "
            + guard.summary(),
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def integration_state(request):
    """Keep database isolation mandatory unless the test is explicitly pure."""
    if request.node.get_closest_marker("pure") is None:
        request.getfixturevalue("reset_keyboard_modifiers")
        # Set up before, and torn down after, the test's own window fixtures.
        request.getfixturevalue("modal_watchdog")
        request.getfixturevalue("unexpected_error_dialogs")
        request.getfixturevalue("restore_qcodes_database_location")
        request.getfixturevalue("assert_qcodes_snapshot_connections_closed")


@pytest.fixture
def reset_keyboard_modifiers(qapplication):
    """A synthetic mouse click can leave a modifier set for the next test."""
    from PyQt6 import QtCore, QtTest, QtWidgets

    yield
    if qapplication.keyboardModifiers() != QtCore.Qt.KeyboardModifier.NoModifier:
        # Deliver an unmodified release to an inert widget, never a plot.
        QtTest.QTest.mouseRelease(QtWidgets.QWidget(), QtCore.Qt.MouseButton.LeftButton)


@pytest.fixture
def restore_qcodes_database_location():
    """Keep QCoDeS's process-wide default database isolated per test."""
    import qcodes

    original_database_path = qcodes.config.core.db_location
    try:
        yield
    finally:
        qcodes.config.core.db_location = original_database_path


@pytest.fixture
def assert_qcodes_snapshot_connections_closed(monkeypatch):
    """Require every test-owned QCoDeS snapshot to be explicitly closed."""
    from qplot.datahandling import readonly as readonly_module

    snapshot_connections = []
    original_attach_snapshot_cleanup = readonly_module._attach_snapshot_cleanup

    def record_snapshot_connection(connection, snapshot):
        snapshot_directory = Path(snapshot.name)
        original_attach_snapshot_cleanup(connection, snapshot)
        snapshot_connections.append((connection, snapshot_directory))

    monkeypatch.setattr(
        readonly_module,
        "_attach_snapshot_cleanup",
        record_snapshot_connection,
    )
    yield

    for connection, snapshot_directory in snapshot_connections:
        with pytest.raises((sqlite3.ProgrammingError, RuntimeError)):
            connection.cursor()
        assert not snapshot_directory.exists()
