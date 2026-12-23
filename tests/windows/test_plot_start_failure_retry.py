"""A plot whose start or display fails waits for an explicit retry instead of polling."""

import time

import numpy as np
import pytest
from PyQt6 import QtWidgets

from qplot.datahandling.complex_data import COMPLEX_1D_KEY
from qplot.windows import _plot_refresh, _plot_refresh_ui
from qplot.windows._error_dialog import ErrorDialog
from qplot.windows._plot_refresh_ui import PlotRefreshUi
from qplot.windows._refresh_interval import (
    DEFAULT_REFRESH_RATE_KEY,
    refresh_interval_value,
    set_refresh_interval,
)
from qplot.windows.plot1d import plot1d
from tests.support.windows.complex_plots import complex_window as complex_window
from tests.support.windows.complex_plots import open_plot
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.refresh_interval_precision import (
    live_view,
    wait_for_plot_load,
)

STAGES = ["create_worker", "submit_worker", "display"]
INTERVAL = 0.1
RETRY_HINT = "Refresh the plot to retry."


class PlotFault:
    """A persistent fault at one real stage, counting each attempt."""

    def __init__(self, monkeypatch, stage):
        self.stage = stage
        self.startup = stage != "display"
        self.title = "Plot could not start" if self.startup else "Plot display failed"
        self.active = True
        self.attempts = 0
        self.failures = []
        self.dialogs = []
        failed = PlotRefreshUi.failed

        def record_failure(ui, error, *, startup):
            self.failures.append((ui.window, startup))
            failed(ui, error, startup=startup)

        def exec_dialog(dialog):
            self.dialogs.append(dialog.windowTitle())
            return 0

        monkeypatch.setattr(PlotRefreshUi, "failed", record_failure)
        monkeypatch.setattr(ErrorDialog, "exec", exec_dialog)
        if stage == "create_worker":
            # Fail inside the real create_worker, where the loader is built.
            factory = _plot_refresh_ui.loader

            def create(*args, **kwargs):
                return self.attempt(lambda: factory(*args, **kwargs))

            monkeypatch.setattr(_plot_refresh_ui, "loader", create)
        elif stage == "display":
            draw = plot1d.refresh_secondary_lines

            monkeypatch.setattr(
                plot1d, "refresh_secondary_lines",
                lambda plot: self.attempt(lambda: draw(plot)),
            )
        else:
            submit = PlotRefreshUi.submit_worker
            monkeypatch.setattr(
                PlotRefreshUi, "submit_worker",
                lambda ui, worker: self.attempt(lambda: submit(ui, worker)),
            )

    def attempt(self, original):
        if not self.active:
            return original()
        self.attempts += 1
        raise RuntimeError(f"injected {self.stage} failure")


def run_refresh_intervals(plot, count=6):
    """Let several positive refresh intervals elapse, and tick the timer directly."""
    app = QtWidgets.QApplication.instance()
    deadline = time.monotonic() + count * INTERVAL
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    for _ in range(3):
        plot.monitor.timeout.emit()
        app.processEvents()


def assert_stopped(plot, fault):
    if not fault.startup:
        assert plot.worker.result is not None
        assert not plot._qplot_display_synchronized
    overlay = plot.plot_state_overlay
    assert overlay.title_label.text() == fault.title
    assert f"injected {fault.stage} failure" in overlay.detail_label.text()
    assert RETRY_HINT in overlay.detail_label.text()
    assert overlay.frame.isVisible() or not plot.isVisible()
    assert not plot.monitor.isActive()
    assert not plot._refresh_controller().busy


def use_positive_interval(window):
    window.config.update(DEFAULT_REFRESH_RATE_KEY, INTERVAL)
    set_refresh_interval(window.spinBox, INTERVAL)


def fail_existing_plot(window, guid, params, monkeypatch, stage):
    plot = open_plot(window, guid, params["S11"])
    plot.monitorIntervalChanged(INTERVAL)
    assert refresh_interval_value(plot.spinBox) == INTERVAL
    fault = PlotFault(monkeypatch, stage)
    plot.refresh_plot_data()
    wait_for(lambda: fault.failures)
    return plot, fault


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("when", ["opening", "reloading"])
def test_plot_failure_is_reported_once_and_not_retried(complex_window, monkeypatch, stage, when):
    window, guid, params, values = complex_window
    use_positive_interval(window)
    if when == "opening":
        fault = PlotFault(monkeypatch, stage)
        window.openPlot(guid, params=[params["S11"]], show=True)
        wait_for(lambda: window.windows and window.windows[-1]._plot_setup_complete)
        plot = window.windows[-1]
        wait_for(lambda: fault.failures)
    else:
        plot, fault = fail_existing_plot(window, guid, params, monkeypatch, stage)
    assert refresh_interval_value(plot.spinBox) == INTERVAL

    run_refresh_intervals(plot)

    assert fault.attempts == 1
    assert fault.failures == [(plot, fault.startup)]
    assert fault.dialogs == []
    assert_stopped(plot, fault)

    fault.active = False
    plot.refresh_plot_data()
    wait_for(lambda: plot._qplot_display_synchronized and not plot._refresh_controller().busy)
    np.testing.assert_allclose(plot.axis_data["y"], values.imag)
    assert plot.plot_state_overlay.title_label.text() != fault.title
    assert fault.dialogs == []


def retry_with_plot_refresh(window, plot, guid, params):
    plot.refresh_plot_data()
    return plot


def retry_with_refresh_all(window, plot, guid, params):
    window.refresh_all()
    return plot


def retry_with_complex_setting(window, plot, guid, params):
    window.config.update(COMPLEX_1D_KEY, "real")
    window.apply_current_settings()
    return plot


def retry_with_operations(window, plot, guid, params):
    plot.oper_widget.apply_but.click()
    return plot


def retry_by_reopening(window, plot, guid, params):
    assert plot.close()
    wait_for(lambda: plot not in window.windows)
    window.openPlot(guid, params=[params["S11"]], show=True)
    wait_for(lambda: window.windows and window.windows[-1] is not plot)
    return window.windows[-1]


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("route", [
    retry_with_plot_refresh, retry_with_refresh_all, retry_with_complex_setting,
    retry_with_operations, retry_by_reopening,
], ids=["plot-refresh", "refresh-all", "complex-setting", "operations", "reopen"])
def test_explicit_retry_restarts_a_stopped_plot(complex_window, monkeypatch, stage, route):
    window, guid, params, values = complex_window
    use_positive_interval(window)
    plot, fault = fail_existing_plot(window, guid, params, monkeypatch, stage)
    run_refresh_intervals(plot)
    assert fault.attempts == 1
    assert_stopped(plot, fault)

    fault.active = False
    retried = route(window, plot, guid, params)
    wait_for(lambda: retried._qplot_display_synchronized and not retried._refresh_controller().busy)
    assert retried.worker.result is not None
    expected = values.real if route is retry_with_complex_setting else values.imag
    np.testing.assert_allclose(retried.axis_data["y"], expected)
    assert retried.plot_state_overlay.title_label.text() != fault.title
    # A completed run needs no further polling once its display is current.
    run_refresh_intervals(retried)
    assert not retried.monitor.isActive()
    assert fault.attempts == 1
    assert fault.dialogs == []


@pytest.mark.parametrize("stage", STAGES)
def test_failed_live_plot_waits_for_explicit_refresh(tmp_path, monkeypatch, stage):
    with live_view(tmp_path, monkeypatch, INTERVAL) as (window, open_plot_live):
        plot = open_plot_live("signal_a")
        assert plot.ds.running and plot.monitor.isActive()
        fault = PlotFault(monkeypatch, stage)
        plot.refresh_plot_data()
        wait_for(lambda: fault.failures)

        run_refresh_intervals(plot)

        assert fault.attempts == 1
        assert fault.failures == [(plot, fault.startup)]
        assert fault.dialogs == []
        assert_stopped(plot, fault)

        fault.active = False
        plot.refresh_plot_data()
        wait_for_plot_load(window, plot)
        assert plot.worker.result is not None
        assert plot.plot_state_overlay.title_label.text() != fault.title
        # A successful explicit retry resumes live polling.
        assert plot.monitor.isActive()


@pytest.mark.parametrize("exception", [AttributeError, RuntimeError])
@pytest.mark.parametrize("stage", ["preparation", "feedback", "before_render", "render", "completion"])
def test_current_display_fault_pauses_live_refresh(tmp_path, monkeypatch, exception, stage):
    with live_view(tmp_path, monkeypatch, INTERVAL) as (window, open_plot_live):
        plot = open_plot_live("signal_a")
        previous = plot.axis_data
        attempts = []
        overlay = plot.plot_state_overlay
        original = plot.show_status

        def fail(*args, **kwargs):
            if stage == "feedback" and not args[0].startswith("Loaded "):
                return original(*args, **kwargs)
            attempts.append(True)
            raise exception("persistent display fault")

        target, method = {
            "preparation": (_plot_refresh, "sync_complex_axes"),
            "feedback": (plot, "show_status"),
            "before_render": (overlay, "rendering"),
            "render": (plot, "refresh_secondary_lines"),
            "completion": (overlay, "finish"),
        }[stage]
        with monkeypatch.context() as fault:
            fault.setattr(target, method, fail)
            plot.refresh_plot_data()
            wait_for_plot_load(window, plot)
            run_refresh_intervals(plot, count=3)
            assert plot.plot_retry_required
            assert not plot.monitor.isActive()
            assert overlay.title_label.text() == "Plot display failed"
            assert RETRY_HINT in overlay.detail_label.text()
            assert len(attempts) == 1
            assert not plot.load_data(automatic=True)
            if stage in ("preparation", "feedback", "before_render"):
                assert plot.axis_data is previous
                np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], [1., 2., 3., 4.])

        plot.refresh_plot_data()
        wait_for_plot_load(window, plot)
        assert not plot.plot_retry_required
        assert plot.monitor.isActive()
        np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], [1., 2., 3., 4.])


def test_lost_cache_race_keeps_display_and_schedules_another_read(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 60.) as (window, open_plot_live):
        plot = open_plot_live("signal_a")
        previous = plot.axis_data
        update = _plot_refresh.update_cache_parameter_data
        observations = []

        def race(*args, **kwargs):
            observations.append((plot.axis_data, plot.plot_retry_required, plot.worker))
            if len(observations) == 1:
                return False
            return update(*args, **kwargs)

        monkeypatch.setattr(_plot_refresh, "update_cache_parameter_data", race)
        plot.refresh_plot_data()
        wait_for(lambda: len(observations) >= 2)
        wait_for_plot_load(window, plot)
        assert observations[1][0] is previous
        assert not observations[1][1]
        assert observations[1][2] is not observations[0][2]
        assert plot.monitor.isActive()
        np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], [1., 2., 3., 4.])
