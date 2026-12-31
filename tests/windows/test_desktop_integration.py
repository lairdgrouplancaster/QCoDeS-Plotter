from unittest.mock import Mock

import pytest
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw

from qplot.windows import _desktop_integration as desktop_ui
from qplot.windows._help import show_about
from qplot.windows.main import MainWindow
from tests._window_lifecycle import close_main_window
from tests.support.windows.plot_integration import configure_temp_qplot


@pytest.fixture
def dialog(qapplication, monkeypatch, tmp_path):
    monkeypatch.setattr(desktop_ui, "default_destination", lambda: tmp_path / "qPlot.app")
    widget = desktop_ui.DesktopIntegrationDialog()
    monkeypatch.setattr(widget.process, "start", Mock())
    yield widget
    widget._set_busy(False)
    widget.close()
    widget.deleteLater()


def test_install_options_and_environment(dialog):
    dialog.shortcut.setChecked(False)
    dialog._start("setup")
    args = dialog.process.start.call_args.args[1]
    assert args[:3] == ["-m", "qplot.desktop", "setup"]
    assert "--file-associations" in args
    assert "--no-desktop-shortcut" in args
    assert not dialog.close_button.isEnabled()
    assert not any(key.startswith(("QPLOT_", "_QPLOT_"))
                   for key in dialog.process.processEnvironment().keys())
    dialog._finished(0, QtCore.QProcess.ExitStatus.NormalExit)
    assert dialog.close_button.isEnabled()
    assert "installed" in dialog.output.toPlainText()


@pytest.mark.parametrize("remove_exit", [0, 1])
def test_update_only_installs_after_successful_removal(dialog, remove_exit):
    location = desktop_ui.Path(dialog.destination.text())
    resources = location / "Contents/Resources" if desktop_ui.sys.platform == "darwin" else location
    resources.mkdir(parents=True)
    (resources / "installation.json").write_text('{"marker":"qplot-desktop-launcher-v1"}')
    dialog._start("setup")
    assert dialog.process.start.call_args.args[1][2] == "remove"
    dialog._finished(remove_exit, QtCore.QProcess.ExitStatus.NormalExit)
    if remove_exit:
        assert dialog.process.start.call_count == 1
        assert not dialog._busy
        assert "failed" in dialog.output.toPlainText()
    else:
        assert dialog.process.start.call_count == 2
        assert dialog.process.start.call_args.args[1][2] == "setup"
        dialog._finished(0, QtCore.QProcess.ExitStatus.NormalExit)


def test_failed_start_allows_retry(dialog):
    dialog._start("setup")
    dialog._error(QtCore.QProcess.ProcessError.FailedToStart)
    assert not dialog._busy
    assert dialog.install_button.isEnabled()
    assert "Could not start" in dialog.output.toPlainText()


def test_settings_and_about_offer_dialog(qapplication, monkeypatch, tmp_path):
    from qplot.windows import _help

    configure_temp_qplot(monkeypatch, tmp_path)
    opened = Mock()
    monkeypatch.setattr(_help, "show_desktop_integration", opened)
    add_menu = qtw.QMenuBar.addMenu

    def rename_settings(bar, title, *args):
        menu = add_menu(bar, title, *args)
        if title == "&Settings":
            menu.setTitle("&Options")
        return menu

    monkeypatch.setattr(qtw.QMenuBar, "addMenu", rename_settings)
    window = MainWindow()
    window.startupDatabaseTimer.stop()
    try:
        menu = next(a.menu() for a in window.menuBar().actions() if a.text() == "&Options")
        next(a for a in menu.actions() if a.objectName() == "desktopIntegrationAction").trigger()
        opened.assert_called_once_with(window)
        about = show_about(window)
        about.findChild(qtw.QPushButton, "desktopIntegrationButton").click()
        assert opened.call_args.args == (about,)
        about.close()
    finally:
        close_main_window(window)


def test_unowned_location_cannot_be_removed_or_overwritten(dialog):
    assert dialog.remove_button.isHidden()
    assert dialog.output.isHidden()
    location = desktop_ui.Path(dialog.destination.text())
    location.mkdir()
    dialog._update_status()
    assert dialog.remove_button.isHidden()
    assert not dialog.install_button.isEnabled()
    dialog._start("setup")
    dialog._start("remove")
    dialog.process.start.assert_not_called()
