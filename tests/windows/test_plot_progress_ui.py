import sqlite3
import threading
from types import SimpleNamespace

import pytest
from PyQt6 import QtCore, QtGui, QtTest, QtWidgets

from qplot.configuration.config import config
from qplot.datahandling import trusted_plot
from qplot.datahandling.plot_progress import PlotProgress
from qplot.windows._plot_chrome import install_plot_chrome
from qplot.windows._plot_feedback import PlotWindowFeedbackMixin
from qplot.windows._plot_refresh import PlotRefreshMixin
from qplot.windows._plot_state import PlotStateOverlay
from qplot.windows._plot_status import PlotStatusWidget
from qplot.windows._plotWin import plotWidget
from qplot.windows.main import MainWindow
from tests._window_lifecycle import close_main_window
from tests.support.datahandling.trusted_plot import make_run, prohibit_snapshots
from tests.support.windows.preferences import FakeConfig
from tests.support.windows.trusted_plot_launch import wait_for


def worker(progress):
    return SimpleNamespace(progress=progress, is_cancelled=lambda: False)


def test_main_status_persists_at_lower_right_with_update_tooltip(qapplication):
    window = MainWindow()
    window.startupDatabaseTimer.stop()
    try:
        window.show()
        message = 'Database loaded.'
        window.show_status(message, timeout=1)
        tooltip = window.status_label.toolTip()
        QtTest.QTest.qWait(20)
        assert window.status_label.text() == message
        assert tooltip.startswith(message + '\nLast updated: ')
        assert window.status_label.isVisible()
        assert window.status_label.alignment() & QtCore.Qt.AlignmentFlag.AlignRight
        assert window.status_label.parentWidget() is window.statusBar()
        QtWidgets.QApplication.sendEvent(window, QtGui.QStatusTipEvent('Menu hint'))
        assert window.status_label.isVisible()
        assert window.status_label.toolTip() == tooltip
        window.show_status('Ready again.', timeout=1)
        assert window.status_label.toolTip().startswith('Ready again.\nLast updated: ')
    finally:
        close_main_window(window)


def test_plot_status_reserves_visible_right_padding(qapplication):
    status = PlotStatusWidget()
    status.resize(600, 40)
    status.show()
    try:
        for progress in (False, True):
            if progress:
                status.show_progress()
            else:
                status.show_message("Loaded points.")
            qapplication.processEvents()
            displayed = status.stack.currentWidget()
            assert status.width() - (displayed.x() + displayed.width()) == 16
    finally:
        status.close()


@pytest.mark.parametrize('main_window', [False, True])
def test_open_status_tooltip_refreshes_with_message(qapplication, main_window):
    window = MainWindow() if main_window else PlotStatusWidget()
    if main_window:
        window.startupDatabaseTimer.stop()
    show_message = window.show_status if main_window else window.show_message
    try:
        window.show()
        show_message('First status')
        label = window.status_label
        position = label.rect().center()
        QtWidgets.QApplication.sendEvent(label, QtGui.QHelpEvent(
            QtCore.QEvent.Type.ToolTip, position, label.mapToGlobal(position)
        ))
        assert QtWidgets.QToolTip.text() == label.toolTip()
        show_message('Updated status')
        assert QtWidgets.QToolTip.text() == label.toolTip()
        assert 'Updated status' in QtWidgets.QToolTip.text()
        assert label.toolTip().startswith('Updated status\nLast updated: ')
        show_message('')
        assert label.text() == ''
        assert label.toolTip() == ''
    finally:
        QtWidgets.QToolTip.hideText()
        if main_window:
            close_main_window(window)
        else:
            window.close()


def test_stage_progress_unknown_work_and_stale_completion(qapplication, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr('qplot.windows._plot_state.perf_counter', lambda: clock[0])
    widget = QtWidgets.QWidget()
    widget.resize(600, 400)
    overlay = PlotStateOverlay(widget, PlotStatusWidget(widget))
    first = worker(PlotProgress('Scanning coordinates', 25, 100))
    first.started_at = 98.0  # Include time spent queued before tracking began.
    second = worker(PlotProgress('Processing plot data', stage=2))
    try:
        overlay.show('Loading measurement', kind='loading')
        overlay.track(first)
        assert overlay.progress_bar.value() == 250
        assert overlay.progress_bar.maximum() == 1000
        assert overlay.progress_bar.format() == '%p%'
        assert overlay.detail_label.text() == 'Stage 1/2: Scanning coordinates'
        assert overlay.feedback.stage_label.text() == 'Stage 1/2'
        assert 'Scanning coordinates' in overlay.feedback.progress_panel.toolTip()
        assert '25 / 100 (scan)' in overlay.feedback.progress_panel.toolTip()
        assert overlay.frame.isHidden()
        assert overlay.progress_timer.isActive()
        assert overlay.elapsed_label.text() == '2s'
        clock[0] = 163.0
        overlay._poll_progress()  # Elapsed time advances even without new progress.
        assert overlay.elapsed_label.text() == '1m 05s'
        first.progress = PlotProgress('Building heatmap', 50, 100, stage=2)
        overlay._poll_progress()
        assert overlay.elapsed_label.text() == '1m 05s'
        overlay.track(second)
        overlay.finish(first)
        assert overlay._worker is second
        assert overlay.feedback.stack.currentWidget() is overlay.feedback.status_label
        clock[0] += 0.201
        overlay._poll_progress()
        assert overlay.elapsed_label.text() == '0s'
        assert overlay.feedback.stack.currentWidget() is overlay.feedback.progress_panel
        assert overlay.detail_label.text() == 'Stage 2/2: Processing plot data'
        assert overlay.progress_bar.maximum() == 0
        overlay.rendering(second)
        assert overlay.detail_label.text() == 'Stage 2/2: Rendering plot'
        clock[0] += 3661
        overlay._poll_progress()
        assert overlay.elapsed_label.text() == '1h 01m 01s'
        assert overlay.detail_label.text() == 'Stage 2/2: Rendering plot'
        overlay.finish(second)
        assert overlay.feedback.message == 'Plot load complete.'
        assert overlay.frame.isHidden()
        assert overlay.elapsed_label.isHidden()
        assert not overlay.progress_timer.isActive()
    finally:
        widget.close()


def test_cancel_error_and_close_stop_progress(qapplication):
    widget = QtWidgets.QWidget()
    overlay = PlotStateOverlay(widget, PlotStatusWidget(widget))
    current = worker(PlotProgress('Reading plot data', 10, 100))
    try:
        overlay.show('Loading measurement', kind='loading')
        overlay.track(current)
        current.is_cancelled = lambda: True
        overlay._poll_progress()
        assert overlay.title_label.text() == 'Plot load cancelled'
        assert overlay.feedback.message == 'Plot load cancelled'
        assert overlay.progress_bar.isHidden()
        assert overlay.elapsed_label.isHidden()
        assert not overlay.progress_timer.isActive()
        overlay.track(current)  # An already-cancelled worker must not restart polling.
        assert not overlay.progress_timer.isActive()
        current.is_cancelled = lambda: False
        overlay.show('Loading measurement', kind='loading')
        overlay.track(current)
        overlay.show('Source changed', kind='error')
        overlay.finish(current)
        assert overlay.title_label.text() == 'Source changed'
        assert overlay.feedback.message == 'Source changed'
        assert not overlay.progress_timer.isActive()
        overlay.show('Loading measurement', kind='loading')
        overlay.track(current)
        overlay.hide()
        assert overlay._worker is None and not overlay.progress_timer.isActive()
    finally:
        widget.close()


@pytest.mark.parametrize('dimensions,arrays', [(1, False), (2, False), (2, True)])
def test_real_plot_keeps_progress_until_display_commit(tmp_path, monkeypatch, dimensions, arrays):
    path = tmp_path / 'display-progress.db'
    _, guid, _ = make_run(path, dimensions=dimensions, arrays=arrays)
    if arrays:
        for name in ('ARRAY', 'NUMERIC', 'COMPLEX'):
            monkeypatch.delitem(sqlite3.converters, name, raising=False)
    prohibit_snapshots(monkeypatch)
    monkeypatch.setattr(config, 'default_path', str(tmp_path / 'settings'))
    monkeypatch.setattr(config, 'default_file', str(tmp_path / 'settings' / config.config_file_name))
    monkeypatch.setattr(trusted_plot, 'PAGE_ROWS', 1)
    reached, release = threading.Event(), threading.Event()
    original = trusted_plot.plot_prefix
    committed = []
    original_commit = PlotRefreshMixin._commit_refresh_publication

    def suspend(executor, dataset, *args):
        steps = original(executor, dataset, *args)
        try:
            next(steps)
            reached.set()
            while not release.is_set():
                executor.check_cancelled()
                yield
            return (yield from steps)
        finally:
            steps.close()

    def commit(plot, current, **kwargs):
        overlay = plot.plot_state_overlay
        assert overlay._worker is current
        assert overlay.detail_label.text() == 'Stage 2/2: Rendering plot'
        assert overlay.progress_bar.maximum() == 0
        original_commit(plot, current, **kwargs)
        committed.append(current)

    monkeypatch.setattr(trusted_plot, 'plot_prefix', suspend)
    monkeypatch.setattr(PlotRefreshMixin, '_commit_refresh_publication', commit)
    window = MainWindow()
    try:
        window.startupDatabaseTimer.stop()
        window.config.config['user_preference']['confirm_close'] = False
        window.config.config['user_preference']['confirm_close_all'] = False
        window.close_database(status=False)
        window.load_file(str(path))
        wait_for(lambda: not window._database_load_active)
        window.monitor.stop()
        window.openPlot(guid, show=True)
        wait_for(lambda: reached.is_set() and window.windows)
        plot = window.windows[-1]
        plot.resize(1000, 600)
        qapplication = QtWidgets.QApplication.instance()
        qapplication.processEvents()
        overlay = plot.plot_state_overlay
        assert plot.plot_status.isVisible()  # This fixture is a completed run.
        assert plot.plot_status.isVisibleTo(plot)
        assert not hasattr(plot, "toolbarRef")
        assert plot.findChildren(QtWidgets.QStatusBar) == []
        wait_for(lambda: overlay.progress_bar.maximum() == 1000 and overlay.progress_bar.value() > 0)
        assert 0 < overlay.progress_bar.value() < 1000
        assert overlay.detail_label.text().startswith('Stage 1/2: Reading ')
        assert plot.worker.running
        assert overlay.frame.isHidden()
        assert plot.plot_status.progress_panel.isVisible()
        overlay._poll_progress()
        assert plot.plot_status.progress_panel.isVisible()
        release.set()
        wait_for(lambda: not plot.worker.running)
        assert committed == [plot.worker]
        assert overlay.frame.isHidden() and not overlay.progress_timer.isActive()
        assert plot.plot_status.isVisible()
        assert plot.plot_status.status_label.isVisible()
        expected_points = 12 if dimensions == 2 or arrays else 3
        assert plot.plot_status.message.startswith(f'Loaded {expected_points:,} points in ')
        assert plot.plot_status.message.endswith(' s')
        QtWidgets.QApplication.sendEvent(plot, QtGui.QStatusTipEvent('Menu hint'))
        assert plot.findChildren(QtWidgets.QStatusBar) == []
        assert plot.plot_status.message.startswith(f'Loaded {expected_points:,} points in ')

        # A renderer exception must also remove the busy indicator; exercise
        # the concrete callback directly so the exception stays in this test.
        monkeypatch.setattr(PlotRefreshMixin, '_commit_refresh_publication', original_commit)
        def fail_render(*args, **kwargs):
            raise RuntimeError('render failure')
        if dimensions == 2:
            monkeypatch.setattr(plot, '_render_heatmap', fail_render)
        else:
            monkeypatch.setattr(plot.line, 'setData', fail_render)
        overlay.show('Loading measurement', kind='loading')
        overlay.track(plot.worker)
        plot.worker.running = True
        with pytest.raises(RuntimeError, match='render failure'):
            plot.refreshPlot(True, worker=plot.worker)
        assert overlay.progress_bar.isHidden() and not overlay.progress_timer.isActive()
    finally:
        release.set()
        close_main_window(window)


def test_header_messages_persist_and_fit_narrow_windows(qapplication, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr('qplot.windows._plot_state.perf_counter', lambda: clock[0])

    class Window(PlotWindowFeedbackMixin, QtWidgets.QMainWindow):
        visible = True
        monitorIntervalChanged = lambda *args: None
        refreshWindow = lambda *args: None
        refresh_plot_data = lambda *args: None

    window = Window()
    window.monitor = QtCore.QTimer(window)
    window.config = FakeConfig()
    plotWidget.initRefresh(window, 1.0)
    feedback = window.plot_status
    install_plot_chrome(window, feedback)
    overlay = PlotStateOverlay(window, feedback)
    message = 'Loaded 135,751 points for a measurement with a very long name in 0.08 seconds.'
    try:
        window.resize(550, 120)
        window.show()
        window.show_status(message, timeout=1)
        QtTest.QTest.qWait(20)
        assert feedback.message == message
        assert feedback.status_label.toolTip().startswith(message + '\nLast updated: ')
        assert feedback.status_label.width() < feedback.status_label.fontMetrics().horizontalAdvance(message)
        assert feedback.isVisible()
        assert not window.spinBox.isVisible()
        assert not hasattr(window, "refreshPlotButton")
        assert window.width() == 550

        current = worker(PlotProgress('Reading coordinates', 1, 10))
        overlay.show('Loading measurement', kind='loading')
        overlay.track(current)
        assert feedback.stack.currentWidget() is feedback.status_label
        assert feedback.status_label.text() == message
        clock[0] = 0.199
        overlay._poll_progress()
        assert feedback.stack.currentWidget() is feedback.status_label
        clock[0] = 0.200
        overlay._poll_progress()
        assert feedback.stack.currentWidget() is feedback.progress_panel
        window.show_status('A new message', timeout=1)
        assert feedback.stack.currentWidget() is feedback.status_label
        overlay.rendering(current)
        assert feedback.stack.currentWidget() is feedback.progress_panel
        window.show_status('Loaded new data', timeout=1)
        overlay.finish(current)
        QtTest.QTest.qWait(20)
        assert feedback.message == 'Loaded new data'
        assert feedback.stack.currentWidget() is feedback.status_label
        assert window.findChildren(QtWidgets.QStatusBar) == []
    finally:
        overlay.hide()
        window.close()


def test_replaced_load_cannot_reveal_progress_for_new_slice(qapplication, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr('qplot.windows._plot_state.perf_counter', lambda: clock[0])
    widget = QtWidgets.QWidget()
    feedback = PlotStatusWidget(widget)
    overlay = PlotStateOverlay(widget, feedback)
    first = worker(PlotProgress('Reading first slice'))
    second = worker(PlotProgress('Reading second slice'))
    try:
        feedback.show_message('Previous slice loaded')
        overlay.track(first)
        clock[0] = 0.150
        overlay.track(second)
        clock[0] = 0.250
        overlay.rendering(first)
        overlay.finish(first)
        overlay.rendering(second)
        assert feedback.stack.currentWidget() is feedback.status_label
        assert feedback.status_label.text() == 'Previous slice loaded'
        clock[0] = 0.351
        overlay._poll_progress()
        assert feedback.stack.currentWidget() is feedback.progress_panel
        assert 'Rendering plot' in feedback.progress_panel.toolTip()
        assert feedback.progress_bar.maximum() == 0
        overlay.finish(second)
        assert feedback.message == 'Plot load complete.'
    finally:
        widget.close()
