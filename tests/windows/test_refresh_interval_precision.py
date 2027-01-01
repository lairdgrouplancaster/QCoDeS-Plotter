"""Valid configured intervals remain live despite rounded Qt control text."""


import numpy as np
import pytest
from PyQt6 import QtCore, QtTest
from PyQt6 import QtWidgets as qtw

from qplot.configuration.config import config
from qplot.datahandling.trusted_live_supervisor import (
    TrustedLiveHelperExitedError,
    TrustedLiveReaderSupervisor,
)
from qplot.windows._preferences import PreferencesDialog
from qplot.windows._refresh_interval import (
    connect_refresh_interval_edits,
    refresh_interval_value,
    remember_refresh_interval,
    set_refresh_interval,
)
from qplot.windows.plot1d import plot1d
from tests.support.windows.refresh_interval_precision import (
    assert_interval as assert_interval,
)
from tests.support.windows.refresh_interval_precision import (
    live_view as live_view,
)
from tests.support.windows.refresh_interval_precision import (
    wait_for_plot_load as wait_for_plot_load,
)


def test_live_controls_and_preferences_follow_the_same_schema(tmp_path, monkeypatch):
    schema_for = config.schema_for

    def shorter_range(settings, key):
        schema = schema_for(settings, key)
        if key == "user_preference.default_refresh_rate":
            return {**schema, "maximum": 31.5}
        return schema

    monkeypatch.setattr(config, "schema_for", shorter_range)
    with live_view(tmp_path, monkeypatch, .149) as (window, open_plot):
        plot = open_plot("signal_a")
        dialog = PreferencesDialog(window.config, window)
        try:
            for spin in (window.spinBox, plot.spinBox, dialog.refreshRateSpin):
                assert (spin.minimum(), spin.maximum()) == (0., 31.5)
                assert (spin.decimals(), spin.singleStep(), spin.suffix()) == (1, .1, " s")
            assert_interval(window, .149)
            assert_interval(plot, .149)
        finally:
            dialog.close()
            dialog.deleteLater()


def test_plain_spin_box_edits_before_and_after_precise_interval_load():
    spin = qtw.QDoubleSpinBox()
    spin.setDecimals(1)
    accepted = []

    def accept(interval):
        accepted.append(interval)
        remember_refresh_interval(spin, interval)

    connect_refresh_interval_edits(spin, accept)
    try:
        # Connecting before a settings load must not swallow ordinary edits.
        spin.setValue(.2)
        assert accepted == [.2]
        assert refresh_interval_value(spin) == .2

        set_refresh_interval(spin, .049)
        assert accepted == [.2]
        assert spin.value() == 0
        assert refresh_interval_value(spin) == .049
        # An unedited Return can emit the displayed value on some Qt styles.
        spin.valueChanged.emit(0.)
        spin.editingFinished.emit()
        assert accepted == [.2]

        spin.lineEdit().textEdited.emit("0.0")
        spin.editingFinished.emit()
        assert accepted == [.2, 0.]
        assert refresh_interval_value(spin) == 0.
        spin.editingFinished.emit()
        assert accepted == [.2, 0.]
    finally:
        spin.deleteLater()


def test_new_precision_load_discards_an_unfinished_text_edit():
    spin = qtw.QDoubleSpinBox()
    spin.setDecimals(1)
    accepted = []
    connect_refresh_interval_edits(spin, accepted.append)
    try:
        set_refresh_interval(spin, .049)
        spin.lineEdit().textEdited.emit("0.0")
        set_refresh_interval(spin, .149)
        spin.editingFinished.emit()
        assert accepted == []
        assert refresh_interval_value(spin) == .149
    finally:
        spin.deleteLater()


@pytest.mark.parametrize("rate", [0.049, 0.149, 0.0001, np.nextafter(0., 1.)])
def test_live_main_and_new_plot_keep_configured_rate_after_unrelated_apply(
    tmp_path, monkeypatch, rate,
):
    with live_view(tmp_path, monkeypatch, rate) as (window, open_plot):
        plot = open_plot("signal_a")
        assert_interval(window, rate)
        assert_interval(plot, rate)
        plot.monitor.stop()
        plot._ensure_refresh_monitor()
        assert_interval(plot, rate)
        dialog = PreferencesDialog(window.config, window)
        dialog.preferencesApplied.connect(window.apply_current_settings)
        try:
            dialog.themeCombo.setCurrentIndex(dialog.themeCombo.findData("dark"))
            dialog.buttonBox.button(qtw.QDialogButtonBox.StandardButton.Apply).click()
            assert window.config.get("user_preference.default_refresh_rate") == rate
            assert_interval(window, rate)
            assert_interval(plot, rate)
            window.config.update("user_preference.default_refresh_rate", 1.049)
            window.apply_current_settings()
            assert_interval(window, 1.049)
            assert_interval(plot, 1.049)
        finally:
            dialog.close()
            dialog.deleteLater()


def test_initial_load_fence_keeps_live_timers_and_restores_timeout_delivery(
    tmp_path, monkeypatch,
):
    publications = []
    original_refresh = plot1d.refreshPlot

    def publish_then_due_timeout(plot, *args, **kwargs):
        result = original_refresh(plot, *args, **kwargs)
        publications.append((plot.monitor.isActive(), plot.monitor.interval(),
                             plot.monitor.signalsBlocked()))
        # Deliver a due timeout in the publication's event batch instead of
        # depending on the runner's speed to reproduce the polling race.
        plot.monitor.timeout.emit()
        return result

    monkeypatch.setattr(plot1d, "refreshPlot", publish_then_due_timeout)
    with live_view(tmp_path, monkeypatch, .0001) as (window, open_plot):
        plot = open_plot("signal_a")
        assert publications == [(True, 1, True)]
        for owner in (window, plot):
            assert_interval(owner, .0001)
            assert not owner.monitor.signalsBlocked()
        np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], [1., 2., 3., 4.])
        timeouts = []
        plot.monitor.timeout.connect(lambda: timeouts.append(True))
        first_worker = plot.worker
        plot.monitor.timeout.emit()
        assert timeouts == [True]
        assert plot.worker is not first_worker
        wait_for_plot_load(window, plot)
        assert publications == [(True, 1, True), (True, 1, True)]
        assert not plot.monitor.signalsBlocked()
        assert_interval(plot, .0001)
        np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], [1., 2., 3., 4.])


def type_zero(spin):
    editor = spin.lineEdit()
    editor.setFocus()
    QtTest.QTest.keyClick(editor, QtCore.Qt.Key.Key_A,
                        QtCore.Qt.KeyboardModifier.ControlModifier)
    QtTest.QTest.keyClicks(editor, "0.0")
    QtTest.QTest.keyClick(editor, QtCore.Qt.Key.Key_Return)


def test_unedited_return_preserves_rate_and_typing_same_display_zero_disables(
    tmp_path, monkeypatch,
):
    with live_view(tmp_path, monkeypatch, .049) as (window, open_plot):
        plot = open_plot("signal_a")
        assert window.spinBox.value() == 0
        assert "0.049" in window.spinBox.toolTip()
        QtTest.QTest.keyClick(window.spinBox.lineEdit(), QtCore.Qt.Key.Key_Return)
        assert_interval(window, .049)
        assert_interval(plot, .049)
        type_zero(window.spinBox)
        assert_interval(window, 0.)
        assert_interval(plot, 0.)
        assert window.config.get("user_preference.default_refresh_rate") == 0
        window.spinBox.stepUp()
        assert_interval(window, .1)
        assert_interval(plot, .1)
        assert window.config.get("user_preference.default_refresh_rate") == .1


def test_failed_setting_write_restores_precise_interval_and_timer(
    tmp_path, monkeypatch,
):
    with live_view(tmp_path, monkeypatch, .049) as (window, _open_plot):
        errors = []
        monkeypatch.setattr(window, "show_error", lambda *args: errors.append(args))
        def fail_save(_path):
            raise OSError("settings unavailable")
        with monkeypatch.context() as failure:
            failure.setattr(window.config, "save_config", fail_save)
            window.spinBox.setValue(.1)
        assert len(errors) == 1
        assert window.config.get("user_preference.default_refresh_rate") == .049
        assert_interval(window, .049)
        window.spinBox.setValue(.2)
        assert_interval(window, .2)


@pytest.mark.parametrize("heatmap", [False, True], ids=["line", "heatmap"])
def test_hidden_live_sources_follow_and_rearm_the_exact_shared_rate(
    tmp_path, monkeypatch, heatmap,
):
    with live_view(tmp_path, monkeypatch, .149, heatmap=heatmap) as (window, open_plot):
        target = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        window.config.update("user_preference.default_refresh_rate", .049)
        window._sync_refresh_interval()
        source.monitor.stop()
        assert window.add_trace_to_plot(
            target, source._dataset_key, source.param.name, param=source.param,
        )
        assert source._closed
        assert source.source_lifetime.consumer_count == 1
        assert_interval(source, .049)
        QtTest.QTest.keyClick(window.spinBox.lineEdit(), QtCore.Qt.Key.Key_Return)
        assert_interval(target, .049)
        assert_interval(source, .049)
        source.monitor.stop()
        if heatmap:
            target.refresh_secondary_heatmaps()
        else:
            target.refresh_secondary_lines()
        assert_interval(source, .049)
        type_zero(window.spinBox)
        assert_interval(target, 0.)
        assert_interval(source, 0.)


@pytest.mark.parametrize("edit_interval", [False, True])
def test_failed_read_warns_live_plot_after_run_list_tick(tmp_path, monkeypatch, edit_interval):
    with live_view(tmp_path, monkeypatch, 30.) as (window, open_plot):
        plot = open_plot("signal_a")
        service = window.committed_reader
        assert "Loaded" in plot.plot_status.status_label.text()
        assert window.monitor.isActive() and plot.monitor.isActive()

        def lose_helper(*args, **kwargs):
            raise TrustedLiveHelperExitedError("Reader exited during the version check")

        monkeypatch.setattr(TrustedLiveReaderSupervisor, "submit_data_version", lose_helper)
        with pytest.raises(TrustedLiveHelperExitedError):
            service.submit_refresh().wait(5)
        assert service.wait_closed(5)
        window.monitor.timeout.emit()
        assert not window.monitor.isActive()
        if edit_interval:
            window.spinBox.setValue(20.)
        else:
            assert plot.monitor.isActive()
            plot.monitor.timeout.emit()
        assert "Trusted reader unavailable" in plot.plot_status.status_label.text()
        assert not plot.monitor.isActive()


def test_idle_reader_replacement_keeps_run_list_and_live_plots_polling(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 30.) as (window, open_plot):
        plots = [open_plot(name) for name in ("signal_a", "signal_b")]
        service = window.committed_reader
        assert service.monitoring_mode == "wal"
        previous = [plot.worker for plot in plots]
        # Deliver all three timeouts inside the interval between helpers.
        with monkeypatch.context() as restart:
            restart.setattr(TrustedLiveReaderSupervisor, "monitoring_mode", property(lambda self: None))
            for owner in (window, *plots):
                owner.monitor.timeout.emit()
                assert_interval(owner, 30.)
        for plot, worker in zip(plots, previous, strict=True):
            wait_for_plot_load(window, plot)
            assert plot.worker is not worker
        assert service.monitoring_issue is None
    assert service.monitoring_issue == "Trusted reader unavailable."
