"""Refresh scheduling must yield while another worker owns the plot."""

from threading import Event
from types import SimpleNamespace

import pytest
from PyQt6 import QtCore, QtWidgets, sip

from qplot.windows._plot_refresh import PlotRefreshMixin
from qplot.windows._shutdown_resources import ShutdownResources
from tests.support.plot_refresh import set_plot_worker
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.refresh_interval_precision import live_view


def test_cancel_queued_refresh_releases_callbacks_and_plot(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        plot = open_plot("signal_a")
        pool = window.threadPool
        pool.setMaxThreadCount(1)
        entered, release = Event(), Event()

        def occupy():
            entered.set()
            release.wait(12)

        pool.start(occupy)
        submitted = []
        start = pool.start

        def observe(job, *args):
            submitted.append(job)
            start(job, *args)

        try:
            assert entered.wait(4)
            monkeypatch.setattr(pool, "start", observe)
            plot.refresh_plot_data()
            worker = plot.worker
            wait_for(lambda: worker in submitted)
            ShutdownResources(window).cancel_plot_work()
            plot.close()
        finally:
            release.set()
        assert pool.waitForDone(4000)
        wait_for(lambda: worker not in window.active_plot_workers, timeout=3)

        def retired():
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            return sip.isdeleted(plot)

        wait_for(retired, timeout=3)


class _RefreshHarness(PlotRefreshMixin, QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        set_plot_worker(self, SimpleNamespace(running=False))
        self.refreshes = []
        self.callbacks = 0
        run = self._refresh_controller().run_pending

        def counted():
            self.callbacks += 1
            run()

        self._refresh_controller().run_pending = counted

    def refreshWindow(self, force=False):
        self.refreshes.append(force)


def test_fixture_replacement_cancels_previous_work_through_real_admission(qapplication):
    window = _RefreshHarness()
    calls = []
    try:
        set_plot_worker(window, SimpleNamespace(running=True, cancel=lambda: calls.append("cancel")))
        successor = SimpleNamespace(running=False)
        set_plot_worker(window, successor)
        assert calls == ["cancel"]
        assert window.worker is successor
        set_plot_worker(window, None)
        with pytest.raises(AttributeError):
            _ = window.worker
    finally:
        window.deleteLater()


def test_queued_refresh_waits_for_replacement_worker_without_busy_polling(qapplication):
    window = _RefreshHarness()
    window._queue_pending_refresh(force=True)
    # Completion queues a refresh, but another action starts a load before
    # the zero-delay callback runs (for example a viewport heatmap reload).
    window._schedule_pending_refresh()
    set_plot_worker(window, SimpleNamespace(running=True))
    for _ in range(25):
        QtCore.QCoreApplication.processEvents()
    try:
        assert window.callbacks == 0
        assert window._refresh_pending
        assert window.refreshes == []
    finally:
        # A worker completion invokes this scheduler, including after errors.
        window._refresh_controller().finish_direct(window.worker)
        window._schedule_pending_refresh()
        QtCore.QCoreApplication.processEvents()
    assert window.refreshes == [True]
    assert window.callbacks == 1
    assert not window._refresh_pending
    window.deleteLater()


def test_destroyed_window_discards_queued_refresh_timer(qapplication):
    window = _RefreshHarness()
    refreshes = window.refreshes
    window._queue_pending_refresh(force=True)
    window._schedule_pending_refresh()
    sip.delete(window)
    QtCore.QCoreApplication.processEvents()
    assert refreshes == []


def test_shutdown_invalidates_queued_refreshes_for_retained_sources(qapplication):
    visible, hidden, volume = (_RefreshHarness() for _ in range(3))
    visible.lines = {"trace": SimpleNamespace(from_win=hidden)}
    visible.source = volume
    windows = (visible, hidden, volume)
    try:
        for window in windows:
            set_plot_worker(window, None)
            window._queue_pending_refresh(force=True)
            window._schedule_pending_refresh()
        ShutdownResources(SimpleNamespace(windows=[visible], active_plot_workers=())).cancel_plot_work()
        QtCore.QCoreApplication.processEvents()
        for window in windows:
            assert not window._refresh_pending
            assert not window.refreshes
    finally:
        for window in windows:
            sip.delete(window)


@pytest.mark.parametrize("replace", [False, True])
def test_failed_view_cleanup_retires_only_the_original_worker(qapplication, replace):
    cancellations = []

    class Window(_RefreshHarness):
        def _reset_refresh_views(self):
            if replace:
                set_plot_worker(self, SimpleNamespace(
                    running=True, cancel=lambda: cancellations.append("replacement"),
                ))
            raise RuntimeError("view cleanup failed")

    plot = Window()
    try:
        set_plot_worker(plot, SimpleNamespace(running=True, cancel=lambda: cancellations.append("old")))
        with pytest.raises(RuntimeError, match="view cleanup failed"):
            plot.cancel_plot_refresh()
        assert cancellations == ["old"]
        assert plot._refresh_controller().busy is replace
    finally:
        set_plot_worker(plot, None)
        plot.deleteLater()
