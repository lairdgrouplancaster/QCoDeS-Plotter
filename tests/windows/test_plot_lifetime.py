"""Closed plots release native widgets while retained sources remain usable."""

import pytest
from PyQt6 import QtCore, QtWidgets, sip

from qplot.windows._plot_lifetime import PlotLifetime
from qplot.windows._source_consumer import SourceConsumerRegistration
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.refresh_interval_precision import assert_interval, live_view


def deleted(plot):
    # These integration tests pump events without QApplication.exec().
    QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    return sip.isdeleted(plot)


def test_external_native_destruction_retires_remaining_attachments(qapplication):
    window = QtCore.QObject()
    lifetime = PlotLifetime()
    release = lifetime.retain()
    lifetime.retire_after_close(window, lambda: False)
    window.deleteLater()
    assert deleted(window)
    assert release() == release() == 0
    with pytest.raises(RuntimeError, match="retired"):
        lifetime.retain()


def test_consumer_claimed_during_retirement_check_delays_deletion(qapplication):
    window = QtCore.QObject()
    lifetime = PlotLifetime()
    consumers = []

    def blocked():
        if not consumers:
            consumers.append(lifetime.retain())
        return False

    lifetime.retire_after_close(window, blocked)
    timer, = window.findChildren(QtCore.QTimer)
    timer.timeout.emit()
    assert not deleted(window)
    assert consumers[0]() == 0
    timer.timeout.emit()
    assert deleted(window)


@pytest.mark.parametrize("heatmap", [False, True])
def test_closed_plot_releases_native_widgets(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (window, open_plot):
        plot = open_plot("signal_a")
        monitor = plot.monitor
        plot.close()
        assert plot not in window.windows
        wait_for(lambda: deleted(plot))
        assert sip.isdeleted(monitor)
        assert not window.active_plot_workers
        with pytest.raises(RuntimeError, match="retired"):
            SourceConsumerRegistration(plot).register(window)
        assert not plot.has_source_owner


@pytest.mark.parametrize("heatmap", [False, True])
def test_closed_source_survives_until_final_consumer_release(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (window, open_plot):
        plot = open_plot("signal_a")
        consumer = SourceConsumerRegistration(plot)
        assert consumer.register(window)
        plot.close()
        QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        QtWidgets.QApplication.processEvents()
        assert not sip.isdeleted(plot)
        assert plot.source_lifetime.consumer_count == 1
        assert consumer.release() == 0
        wait_for(lambda: deleted(plot))


def test_closed_hidden_source_can_refresh_while_a_trace_retains_it(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (_window, open_plot):
        source = open_plot("signal_a", show=False)
        host = open_plot("signal_b")
        consumer = SourceConsumerRegistration(source)
        assert consumer.register(host)
        try:
            source.close()
            assert source.is_closed and source.can_refresh_source()
            host.close()
            assert source.has_source_owner and not source.can_refresh_source()
        finally:
            consumer.release()
        assert not source.can_refresh_source()


def test_closed_source_rejects_callbacks_from_unrelated_dataset_user(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (_window, open_plot):
        source = open_plot("signal_a")
        other = open_plot("signal_b")
        source.close()
        assert source.dataset_key == other.dataset_key
        assert other.can_refresh_source()
        assert not source.can_refresh_source()


@pytest.mark.parametrize("already_running", [False, True])
def test_closing_retained_live_source_keeps_its_monitor_running(tmp_path, monkeypatch, already_running):
    with live_view(tmp_path, monkeypatch, 0.2) as (_window, open_plot):
        host = open_plot("signal_b")
        source = open_plot("signal_a")
        consumer = SourceConsumerRegistration(source)
        assert consumer.register(host)
        if not already_running:
            source.monitor.stop()
        timer_id = source.monitor.timerId()
        try:
            source.close()
            assert source.is_closed and not source.visible
            assert source.can_refresh_source()
            assert_interval(source, 0.2)
            if already_running:
                assert source.monitor.timerId() == timer_id
        finally:
            consumer.release()
            source.cancel_plot_refresh()


@pytest.mark.parametrize("step", ["warning", "interval"])
def test_release_during_attachment_cannot_leave_interval_or_warning(tmp_path, monkeypatch, step):
    with live_view(tmp_path, monkeypatch, 0.) as (_window, open_plot):
        source = open_plot("signal_a", show=False)
        host = open_plot("signal_b")
        consumer = SourceConsumerRegistration(source)
        calls = []

        def sync(seconds):
            calls.append(seconds)
            if step == "interval":
                consumer.release()

        def attach(warning):
            add_warning(warning)
            consumer.release()

        add_warning = host.add_source_warning
        if step == "warning":
            monkeypatch.setattr(host, "add_source_warning", attach)
        monkeypatch.setattr(source, "monitorIntervalChanged", sync)
        accepted = consumer.register(host)
        host.spinBox.setValue(0.5)
        assert calls == ([] if step == "warning" else [0.])
        assert not accepted
        assert consumer.release() is None
        QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        assert not host.findChildren(QtWidgets.QLabel, "plotSourceStartFailure")


def test_replaced_registration_during_sync_owns_the_only_interval_callback(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (_window, open_plot):
        source = open_plot("signal_a", show=False)
        host = open_plot("signal_b")
        consumer = SourceConsumerRegistration(source)
        calls = []

        def replace_once(seconds):
            calls.append(seconds)
            if len(calls) == 1:
                assert consumer.release() == 0
                assert consumer.register(host)

        monkeypatch.setattr(source, "monitorIntervalChanged", replace_once)
        try:
            assert not consumer.register(host)
            host.spinBox.setValue(0.5)
            assert calls == [0., 0., 0.5]
            assert source.source_lifetime.consumer_count == 1
        finally:
            consumer.release()
        host.spinBox.setValue(0.75)
        assert calls == [0., 0., 0.5]


def test_warning_cleanup_failure_cannot_keep_interval_or_closed_source(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (_window, open_plot):
        source = open_plot("signal_a", show=False)
        host = open_plot("signal_b")
        consumer = SourceConsumerRegistration(source)
        calls = []
        monkeypatch.setattr(source, "monitorIntervalChanged", calls.append)
        assert consumer.register(host)
        warning, = host.findChildren(QtWidgets.QLabel, "plotSourceStartFailure")
        source.close()
        calls.clear()

        def fail():
            raise RuntimeError("warning cleanup failed")

        monkeypatch.setattr(warning, "hide", fail)
        assert consumer.release() == 0
        host.spinBox.setValue(0.5)
        assert not calls
        wait_for(lambda: deleted(source))
        assert sip.isdeleted(warning)


def test_retain_during_release_keeps_replacement_connected(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (_window, open_plot):
        source = open_plot("signal_a", show=False)
        host = open_plot("signal_b")
        first, successor = SourceConsumerRegistration(source), SourceConsumerRegistration(source)
        calls = []
        monkeypatch.setattr(source, "monitorIntervalChanged", calls.append)
        assert first.register(host)
        source.close()
        warning, = host.findChildren(QtWidgets.QLabel, "plotSourceStartFailure")
        monkeypatch.setattr(warning, "hide", lambda: successor.register(host))
        try:
            assert first.release() == 1
            calls.clear()
            host.spinBox.setValue(0.5)
            assert calls == [0.5]
        finally:
            successor.release()
        wait_for(lambda: deleted(source))


def test_close_inside_publication_waits_for_callback_to_unwind(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        plot = open_plot("signal_a")
        original = plot._complete_plot_publication
        checked = []

        def close_during_publication(worker):
            plot.close()
            # Enter a nested event loop long enough to run the retirement timer.
            loop = QtCore.QEventLoop()
            QtCore.QTimer.singleShot(75, loop.quit)
            loop.exec()
            assert not sip.isdeleted(plot)
            checked.append(True)
            return original(worker)

        monkeypatch.setattr(plot, "_complete_plot_publication", close_during_publication)
        assert plot.load_data()
        wait_for(lambda: deleted(plot))
        assert checked == [True]
        assert not window.active_plot_workers


def test_close_inside_completion_feedback_waits_for_callback_to_unwind(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (_window, open_plot):
        plot = open_plot("signal_a")
        observations = []

        def close_on_completion():
            if observations:
                return
            observations.append("closing")
            plot.close()
            loop = QtCore.QEventLoop()
            QtCore.QTimer.singleShot(75, loop.quit)
            loop.exec()
            observations.append(sip.isdeleted(plot))

        plot.end_wait.connect(close_on_completion)
        assert plot.load_data()
        wait_for(lambda: len(observations) == 2)
        assert observations == ["closing", False]
        wait_for(lambda: deleted(plot))
