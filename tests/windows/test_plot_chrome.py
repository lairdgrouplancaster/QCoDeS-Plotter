"""Status stays clear of menus and native title controls as windows resize."""

import pytest
from PyQt6 import QtCore, QtTest, QtWidgets

from qplot.configuration.themes import dark, light
from qplot.windows._plot_chrome import _MacTitleArea, _MenuStatus
from qplot.windows._plot_status import PlotStatusWidget


@pytest.mark.parametrize("width", [460, 800, 1200])
def test_menu_status_reserves_all_menu_titles(qapplication, width):
    window = QtWidgets.QMainWindow()
    menu = window.menuBar()
    menu.setNativeMenuBar(False)
    for name in ("File", "Edit", "View", "Settings", "Window", "Help"):
        menu.addMenu(name)
    status = PlotStatusWidget(window)
    controller = _MenuStatus(window, status)
    window.resize(width, 400)
    window.show()
    try:
        for busy in (False, True):
            if busy:
                status.show_progress()
            else:
                status.show_message("Loaded data " * 100)
            qapplication.processEvents()
            controller._layout()
            QtTest.QTest.qWait(20)
            assert menu.cornerWidget() is status
            assert status.isVisible()
            for action in menu.actions():
                assert not menu.actionGeometry(action).intersects(status.geometry())
            assert status.geometry().right() <= menu.width()
            assert menu.height() < 50
    finally:
        window.close()
        window.deleteLater()


def test_menu_status_centres_messages_and_progress_on_menu_items(qapplication):
    window = QtWidgets.QMainWindow()
    # Reproduce a tall Windows menu row even with the offscreen Qt style.
    window.setStyleSheet(light.main + "QMenuBar::item { padding: 12px 5px; }")
    menu = window.menuBar()
    menu.setNativeMenuBar(False)
    action = menu.addMenu("File").menuAction()
    status = PlotStatusWidget(window)
    _MenuStatus(window, status)

    def assert_centred(*widgets):
        QtTest.QTest.qWait(20)
        centre = menu.actionGeometry(action).center().y()
        for widget in widgets:
            assert abs(widget.mapTo(menu, widget.rect().center()).y() - centre) <= 1

    window.resize(600, 400)
    window.show()
    try:
        status.show_message("Plot load complete.")
        assert_centred(status.status_label)

        status.progress_bar.setValue(0)
        status.elapsed_label.setText("3s")
        status.stage_label.setText("Stage 1/2")
        status.show_progress()
        window.resize(800, 400)
        assert_centred(status.progress_bar, status.elapsed_label, status.stage_label)
        action.setEnabled(False)
        assert_centred(status.progress_bar, status.elapsed_label, status.stage_label)
    finally:
        window.close()
        window.deleteLater()


@pytest.mark.parametrize("theme, percent", [(light, 28), (dark, 100)])
def test_plot_progress_leaves_vertical_space_for_the_percentage(qapplication, theme, percent):
    status = PlotStatusWidget()
    status.setStyleSheet(theme.main)
    bar = status.progress_bar
    bar.setValue(percent)
    status.show_progress()
    status.show()
    try:
        qapplication.processEvents()
        assert bar.isTextVisible() and bar.text() == f"{percent}%"
        assert bar.fontMetrics().height() <= bar.height() < bar.fontMetrics().height() + 8
        assert bar.y() >= 3
        assert status.progress_panel.height() - bar.geometry().bottom() - 1 >= 3
    finally:
        status.close()
        status.deleteLater()


@pytest.mark.parametrize("theme", [light, dark])
def test_mac_status_avoids_centred_title_and_reserves_header(qapplication, theme):
    window = QtWidgets.QMainWindow()
    window.setStyleSheet(theme.main)
    window.setWindowTitle("Plot 12")
    central = QtWidgets.QLabel("Plot area")
    window.setCentralWidget(central)
    status = PlotStatusWidget(window)
    header = _MacTitleArea(window, status)
    window.show()
    try:
        for width in (460, 800, 1200):
            window.resize(width, 400)
            qapplication.processEvents()
            assert status.isVisibleTo(window)
            assert status.x() > window.width() // 2
            assert status.geometry().right() < window.width()
            assert central.y() >= header.height()
            assert window.contentsMargins().top() == header.height()
            assert window.windowTitle() == "Plot 12"
            assert header.palette().window() == qapplication.palette().window()
            assert status.stage_label.palette().windowText() == qapplication.palette().windowText()
            assert not window.windowFlags() & QtCore.Qt.WindowType.FramelessWindowHint
            assert window.windowFlags() & QtCore.Qt.WindowType.WindowTitleHint
    finally:
        window.close()
        window.deleteLater()
