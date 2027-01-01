"""Closed plots release native widgets while retained sources remain usable."""

import pytest
from PyQt6 import QtCore, QtWidgets, sip

from qplot.windows._plot_drop_axes import approved_drop_axes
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


@pytest.mark.parametrize("heatmap", [False, True])
@pytest.mark.parametrize("action", ["close", "duplicate"])
def test_overlay_admission_owns_one_lease_during_warning_setup(tmp_path, monkeypatch, heatmap, action):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        initial = dataset.users
        plan = approved_drop_axes(host, source)
        assert plan is not None
        nested = []

        def attach():
            if heatmap:
                return host.add_heatmap(source, axis_plan=plan)
            return host.add_preview_trace(source, plan)

        install = host.add_source_warning

        def interrupt(warning):
            install(warning)
            if not nested:
                nested.append(None)
                nested[0] = host.close() if action == "close" else attach()

        monkeypatch.setattr(host, "add_source_warning", interrupt)
        attached = attach()
        if action == "close":
            assert nested == [True]
            assert not attached
        else:
            assert nested == [False]
            assert attached
            assert source.source_lifetime.consumer_count == 1
            assert dataset.users == initial + 1
            host.close()
        assert source.source_lifetime.consumer_count == 0
        assert dataset.users == initial - 1
        source.close()
        wait_for(lambda: deleted(source) and deleted(host))
        assert dataset.users == 0


@pytest.mark.parametrize("heatmap", [False, True])
def test_rejected_dialog_cannot_attach_to_closing_plot(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        plan = approved_drop_axes(host, source)
        assert plan is not None
        attached = []

        def rejected():
            if heatmap:
                attached.append(host.add_heatmap(source, axis_plan=plan))
            else:
                attached.append(host.add_preview_trace(source, plan))

        dialog = QtWidgets.QDialog(host)
        dialog.rejected.connect(rejected)
        host.close()
        assert attached == [False]
        assert source.source_lifetime.consumer_count == 0
        source.close()
        wait_for(lambda: deleted(source) and deleted(host))
        assert dataset.users == 0


@pytest.mark.parametrize("fail", [False, True])
def test_removed_layer_cannot_commit_or_release_twice(tmp_path, monkeypatch, fail):
    with live_view(tmp_path, monkeypatch, 0., heatmap=True) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        initial = dataset.users
        key = host.window_trace_key(source)
        released = []
        host.remove_dataset.connect(released.append)
        sync = host.sync_plot_item_order

        def remove_layer():
            sync()
            if key in host.heatmaps:
                assert host.remove_heatmap(trace_key=key)
                if fail:
                    raise RuntimeError("removed during ordering")

        monkeypatch.setattr(host, "sync_plot_item_order", remove_layer)
        if fail:
            with pytest.raises(RuntimeError, match="removed during ordering"):
                host.add_heatmap(source)
        else:
            assert not host.add_heatmap(source)
        assert key not in host.heatmaps
        assert released == [source.dataset_key]
        assert source.source_lifetime.consumer_count == 0
        assert dataset.users == initial
        source.close()
        host.close()
        wait_for(lambda: deleted(source) and deleted(host))
        assert dataset.users == 0


def test_nested_line_removal_during_close_releases_one_lease(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        key = host.window_trace_key(source)
        assert host.add_preview_trace(source, None)
        source.close()
        warning, = host.findChildren(QtWidgets.QLabel, "plotSourceStartFailure")
        released, observed = [], []
        host.remove_dataset.connect(released.append)

        def remove_again():
            observed.append(key in host.lines)
            host.remove_line(source.label, key)

        monkeypatch.setattr(warning, "hide", remove_again)
        host.close()
        assert released == [source.dataset_key]
        assert observed == [False]
        assert source.source_lifetime.consumer_count == 0
        wait_for(lambda: deleted(source) and deleted(host))
        assert dataset.users == 0


def test_line_replaced_during_warning_cleanup_keeps_its_lease(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        key = host.window_trace_key(source)
        assert host.add_preview_trace(source, None)
        original = host.lines[key]
        source.close()
        warning, = host.findChildren(QtWidgets.QLabel, "plotSourceStartFailure")
        added = []
        monkeypatch.setattr(warning, "hide", lambda: added.append(host.add_preview_trace(source, None)))
        host.remove_line(source.label, key)
        assert added == [True]
        assert host.lines[key] is not original
        assert original not in host.plot.listDataItems()
        assert host.lines[key] in host.plot.listDataItems()
        assert source.source_lifetime.consumer_count == 1
        assert dataset.users == 2
        host.remove_line(source.label, key)
        wait_for(lambda: deleted(source))
        host.close()
        assert dataset.users == 0


@pytest.mark.parametrize("failure", ["cancel", "picker", "picker-deleted"])
def test_line_removal_releases_renderer_and_lease_if_cleanup_fails(tmp_path, monkeypatch, failure):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        key = host.window_trace_key(source)
        curves = tuple(host.plot.listDataItems())
        assert host.add_preview_trace(source, None)
        source.close()
        attempted = []

        def fail_cleanup(*_args):
            attempted.append(failure)
            raise RuntimeError("line cleanup failed")

        picker, = (box for box in host.option_boxes if box.option_box.currentData() == key)
        if failure == "cancel":
            monkeypatch.setattr(source, "cancel_plot_refresh", fail_cleanup)
        elif failure == "picker":
            monkeypatch.setattr(picker, "setParent", fail_cleanup)
        else:
            # The picker's Remove button posts deletion before signalling.
            picker.deleteLater()
            warning, = host.findChildren(QtWidgets.QLabel, "plotSourceStartFailure")

            def flush_deletion():
                if deleted(picker):
                    attempted.append(failure)

            monkeypatch.setattr(warning, "hide", flush_deletion)
        host.remove_line(source.label)
        assert attempted == [failure]
        assert dataset.users == 1
        assert key not in host.lines
        assert ("trace", key) not in host.plot_item_order
        assert tuple(host.plot.listDataItems()) == curves
        assert source.source_lifetime.consumer_count == 0
        wait_for(lambda: deleted(source))
        host.close()
        assert dataset.users == 0


@pytest.mark.parametrize("remove", [False, True])
def test_failed_line_ordering_rolls_back_only_its_own_attachment(tmp_path, monkeypatch, remove):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        initial = dataset.users
        key = host.window_trace_key(source)
        curves = tuple(host.plot.listDataItems())
        order = host.plot_item_order
        picker_count = len(host.option_boxes)
        released = []
        host.remove_dataset.connect(released.append)
        sync = host.sync_plot_item_order

        def fail_ordering():
            sync()
            if key in host.lines:
                if remove:
                    host.remove_line(source.label, key)
                raise RuntimeError("line ordering failed")

        with monkeypatch.context() as setup:
            setup.setattr(host, "sync_plot_item_order", fail_ordering)
            with pytest.raises(RuntimeError, match="line ordering failed"):
                host.add_preview_trace(source, None)
        assert key not in host.lines
        assert host.plot_item_order == order
        assert len(host.option_boxes) == picker_count
        assert tuple(host.plot.listDataItems()) == curves
        assert released == [source.dataset_key]
        assert source.source_lifetime.consumer_count == 0
        assert dataset.users == initial
        assert host.add_preview_trace(source, None)
        assert source.source_lifetime.consumer_count == 1
        host.close()
        source.close()
        wait_for(lambda: deleted(source) and deleted(host))
        assert dataset.users == 0


@pytest.mark.parametrize("heatmap", [False, True])
@pytest.mark.parametrize("stage", ["warning", "ordering"])
def test_reject_settings_during_overlay_setup_releases_source(tmp_path, monkeypatch, heatmap, stage):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        initial = dataset.users
        plan = approved_drop_axes(host, source)
        assert plan is not None
        opening = host.plot_item_order
        dialog = host.open_plot_appearance_dialog()
        key = host.window_trace_key(source)
        sync = host.sync_plot_item_order
        install = host.add_source_warning

        def reject(warning):
            install(warning)
            dialog.reject()

        def reject_before_ordering():
            if key in (host.heatmaps if heatmap else host.lines) and dialog.isVisible():
                dialog.reject()
            sync()

        if stage == "warning":
            monkeypatch.setattr(host, "add_source_warning", reject)
        else:
            monkeypatch.setattr(host, "sync_plot_item_order", reject_before_ordering)
        if heatmap:
            assert not host.add_heatmap(source, axis_plan=plan)
        else:
            assert not host.add_preview_trace(source, plan)
        assert host.appearance_session is None
        assert host.plot_item_order == opening
        assert source.source_lifetime.consumer_count == 0
        assert dataset.users == initial
        monkeypatch.setattr(host, "add_source_warning", install)
        monkeypatch.setattr(host, "sync_plot_item_order", sync)
        if heatmap:
            assert host.add_heatmap(source, axis_plan=plan)
        else:
            assert host.add_preview_trace(source, plan)
        assert dataset.users == initial + 1
        host.close()
        source.close()
        wait_for(lambda: deleted(source) and deleted(host))
        assert dataset.users == 0


@pytest.mark.parametrize("failure", ["plot", "view", "signal"])
@pytest.mark.parametrize("limited", [False, True])
def test_failed_renderer_removal_excludes_retired_trace_from_mean(tmp_path, monkeypatch, failure, limited):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        dataset = window.dataset_holder[source.dataset_key]
        initial = dataset.users
        key = host.window_trace_key(source)
        assert host.add_preview_trace(source, None)
        secondary = host.lines[key]
        host.plot.ctrl.averageGroup.setChecked(True)

        def mean():
            (count, curve), = host.plot.avgCurves.values()
            return count, list(curve.getData()[1])

        assert mean() == (2, [6., 7., 8., 9.])
        host.plot.ctrl.forgetTracesCheck.setChecked(False)
        if limited:
            host.plot.ctrl.maxTracesSpin.setValue(1)
            host.plot.ctrl.maxTracesCheck.setChecked(True)
            assert mean() == (1, [11., 12., 13., 14.])
        owner = host.vb if failure == "view" else host.plot
        remove = owner.removeItem
        attempts = []

        def fail(item):
            if item is secondary:
                attempts.append(item)
                raise RuntimeError("renderer removal failed")
            remove(item)

        if failure == "signal":
            secondary.sigPlotChanged.disconnect(host.plot.recomputeAverages)
        else:
            monkeypatch.setattr(owner, "removeItem", fail)
        host.remove_line(source.label, key)
        if failure != "signal":
            assert attempts == [secondary]
        assert key not in host.lines
        assert dataset.users == initial
        assert not source.source_lifetime.consumer_count
        assert mean() == (1, [1., 2., 3., 4.])
        # Max Traces re-shows the contents of PyQtGraph's curve registry.
        host.plot.ctrl.maxTracesSpin.setValue(10)
        host.plot.ctrl.maxTracesCheck.setChecked(True)
        host.plot.recomputeAverages()
        assert mean() == (1, [1., 2., 3., 4.])
        assert not secondary.isVisible() or secondary.scene() is None
        assert secondary not in host.plot.listDataItems()


def test_label_only_picker_adopts_the_resolved_source_key(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (_window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b")
        host.update_line_picker([source])
        picker = host.option_boxes[-1]
        picker.reset_box([source.label])
        picker.option_box.setCurrentIndex(0)
        key = host.window_trace_key(source)
        assert picker.option_box.currentData() == key
        assert key in host.lines
        host.update_line_picker([source])
        assert host.option_boxes[-1].option_box.count() == 0
        picker.del_box.click()
        assert key not in host.lines
        assert source.source_lifetime.consumer_count == 0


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


@pytest.mark.parametrize("limit_first", [True, False])
def test_trace_limit_respects_selected_sources_and_their_average(tmp_path, monkeypatch, limit_first):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b")
        assert host.add_preview_trace(source, None)
        key = host.window_trace_key(source)
        ctrl = host.plot.ctrl
        ctrl.averageGroup.setChecked(True)
        ctrl.maxTracesSpin.setValue(1)
        if limit_first:
            ctrl.maxTracesCheck.setChecked(True)
        host.set_dataset_property("trace", key, "visible", False)
        for limited in (True, False):
            ctrl.maxTracesCheck.setChecked(limited)
            host.refreshWindow(force=True)
            wait_for(lambda: not host.worker.running)
            assert host.line.isVisible() and not host.lines[key].isVisible()
            (count, curve), = host.plot.avgCurves.values()
            assert count == 1 and list(curve.getData()[1]) == [1, 2, 3, 4]
        assert ctrl.forgetTracesCheck.isHidden()
        ctrl.forgetTracesCheck.setChecked(True)
        ctrl.maxTracesCheck.setChecked(True)
        ctrl.maxTracesCheck.setChecked(False)
        ctrl.subtractMeanCheck.setChecked(True)
        for line in host.lines.values():
            assert line.scene() is host.plot.scene()
            assert list(line.curve.getData()[1]) == [-1.5, -.5, .5, 1.5]
