"""A plot whose start fails waits for an explicit retry instead of polling."""

import time

import numpy as np
import pytest
from PyQt6 import QtWidgets

from qplot.datahandling.complex_data import COMPLEX_1D_KEY
from qplot.windows import _plot_refresh_ui
from qplot.windows._error_dialog import ErrorDialog
from qplot.windows._plot_refresh_ui import PlotRefreshUi
from qplot.windows._refresh_interval import (
    DEFAULT_REFRESH_RATE_KEY,
    refresh_interval_value,
    set_refresh_interval,
)
from tests.support.windows.complex_plots import complex_window as complex_window
from tests.support.windows.complex_plots import open_plot
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.refresh_interval_precision import (
    live_view,
    wait_for_plot_load,
)

STAGES = ["create_worker", "submit_worker"]
INTERVAL = 0.1
RETRY_HINT = "Refresh the plot to retry."


class StartFault:
    """A persistent startup fault at one real stage, counting each attempt."""

    def __init__(self, monkeypatch, stage):
        self.stage = stage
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
    overlay = plot.plot_state_overlay
    assert overlay.title_label.text() == "Plot could not start"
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
    fault = StartFault(monkeypatch, stage)
    plot.refresh_plot_data()
    return plot, fault


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("when", ["opening", "reloading"])
def test_failed_start_is_reported_once_and_not_retried(complex_window, monkeypatch, stage, when):
    window, guid, params, values = complex_window
    use_positive_interval(window)
    if when == "opening":
        fault = StartFault(monkeypatch, stage)
        window.openPlot(guid, params=[params["S11"]], show=True)
        wait_for(lambda: window.windows and window.windows[-1]._plot_setup_complete)
        plot = window.windows[-1]
    else:
        plot, fault = fail_existing_plot(window, guid, params, monkeypatch, stage)
    assert refresh_interval_value(plot.spinBox) == INTERVAL

    run_refresh_intervals(plot)

    assert fault.attempts == 1
    assert fault.failures == [(plot, True)]
    assert fault.dialogs == []
    assert_stopped(plot, fault)

    fault.active = False
    plot.refresh_plot_data()
    wait_for(lambda: plot._qplot_display_synchronized and not plot._refresh_controller().busy)
    np.testing.assert_allclose(plot.axis_data["y"], values.imag)
    assert plot.plot_state_overlay.title_label.text() != "Plot could not start"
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
    assert retried.plot_state_overlay.title_label.text() != "Plot could not start"
    # A completed run needs no further polling once its display is current.
    run_refresh_intervals(retried)
    assert not retried.monitor.isActive()
    assert fault.attempts == 1
    assert fault.dialogs == []


@pytest.mark.parametrize("stage", STAGES)
def test_failed_start_of_a_live_plot_waits_for_explicit_refresh(tmp_path, monkeypatch, stage):
    with live_view(tmp_path, monkeypatch, INTERVAL) as (window, open_plot_live):
        plot = open_plot_live("signal_a")
        assert plot.ds.running and plot.monitor.isActive()
        fault = StartFault(monkeypatch, stage)
        plot.refresh_plot_data()

        run_refresh_intervals(plot)

        assert fault.attempts == 1
        assert fault.failures == [(plot, True)]
        assert fault.dialogs == []
        assert_stopped(plot, fault)

        fault.active = False
        plot.refresh_plot_data()
        wait_for_plot_load(window, plot)
        assert plot.worker.result is not None
        assert plot.plot_state_overlay.title_label.text() != "Plot could not start"
        # A successful explicit retry resumes live polling.
        assert plot.monitor.isActive()
