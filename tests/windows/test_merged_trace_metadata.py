"""Publish merged samples and axis metadata through real Qt/QCoDeS windows."""

import threading

import numpy as np
import pytest

from qplot.tools.operation_registry import OperationCall, OperationExecutionError
from tests.support.windows.differentiation_integration import (
    apply_operations,
    operation_option,
)
from tests.support.windows.merged_trace_metadata import (
    assert_axis as assert_axis,
)
from tests.support.windows.merged_trace_metadata import (
    assert_samples as assert_samples,
)
from tests.support.windows.merged_trace_metadata import (
    merge as merge,
)
from tests.support.windows.merged_trace_metadata import (
    merged_plots as merged_plots,
)
from tests.support.windows.plot_integration import wait_for


@pytest.mark.parametrize("swapped,x_axis,y_axis", [
    (False, "Bottom", "Right"),
    (False, "Top", "Right"),
    (True, "Top", "Right"),
])
def test_completed_merged_operations_publish_samples_and_metadata(
    merged_plots, swapped, x_axis, y_axis,
):
    window, (host, source, _other), x, y = merged_plots
    if swapped:
        assert host.set_plot_axes_swapped(True)
        wait_for(lambda: not host.worker.running)
        host.monitor.stop()
    key, line = merge(window, host, source, x_axis=x_axis, y_axis=y_axis)
    derivative = operation_option(source, "dy/dx")
    host_worker = host.worker

    for enabled in (True, False, True, False):
        derivative.input.setChecked(enabled)
        # Toggling controls alone must retain the displayed metadata.
        previous_label = "Signal" if enabled else "d(Signal)/d(Gate voltage)"
        previous_unit = "nA" if enabled else "nA/V"
        assert_axis(host, "top" if swapped else "right", previous_label, previous_unit)
        _worker, finished, errors = apply_operations(source)
        assert finished == [True]
        assert errors == []
        displayed_y = np.gradient(y, x) if enabled else y
        label = "d(Signal)/d(Gate voltage)" if enabled else "Signal"
        unit = "nA/V" if enabled else "nA"
        assert_samples(source.line, x, displayed_y)
        assert_axis(source, "left", label, unit)
        assert_samples(line, displayed_y if swapped else x, x if swapped else displayed_y)
        assert_axis(host, "top" if swapped else "right", label, unit)
        assert_axis(host, "right" if swapped else "bottom", "Gate voltage", "V")
        if not swapped and x_axis == "Top":
            assert_axis(host, "top", "Gate voltage", "V")
        assert host.worker is host_worker  # completed target needs no reload
        assert host._trace_styles[key].x_axis == x_axis
        assert host._trace_styles[key].y_axis == y_axis


@pytest.mark.parametrize("failure", ["interval", "picker"])
def test_failed_overlay_setup_releases_curve_and_lease(merged_plots, monkeypatch, failure):
    _window, (host, source, _other), x, y = merged_plots
    retained, released = [], []
    host.make_ds.connect(retained.append)
    host.remove_dataset.connect(released.append)
    host.update_line_picker([source])
    lines = dict(host.lines)
    curves = tuple(host.plot.listDataItems())
    options = tuple(host.option_boxes)

    def fail(*_args):
        raise RuntimeError("injected overlay setup failure")

    with monkeypatch.context() as setup:
        if failure == "interval":
            setup.setattr(source, "visible", False)
            setup.setattr(source, "monitorIntervalChanged", fail)
        else:
            add_picker = host.add_option_box

            def partial_picker():
                add_picker()
                fail()

            setup.setattr(host, "add_option_box", partial_picker)
        with pytest.raises(RuntimeError, match="injected overlay"):
            host.add_line(source.label)
    assert retained == released == [source._dataset_key]
    assert tuple(host.plot.listDataItems()) == curves
    assert tuple(host.option_boxes) == options
    assert host.mergable == [source]
    assert host.lines == lines
    key, line = merge(_window, host, source)
    assert_samples(line, x, y)
    host.remove_line(source.label, key)
    assert host.lines == lines
    assert retained == released


def test_queued_apply_retains_click_time_limit_and_blocks_wrong_quantity(merged_plots, monkeypatch):
    _window, (plot, _second, _other), x, y = merged_plots
    maximum = operation_option(plot, "Limit Maximum")
    maximum.input.setChecked(True)
    maximum.operation_row.input.setText("2")
    entered, release = threading.Event(), threading.Event()

    def delay(data):
        entered.set()
        if not release.wait(15):
            raise AssertionError("test did not release refresh")
        return data

    try:
        with monkeypatch.context() as guard:
            guard.setattr(plot.oper_widget, "get_data", lambda: [OperationCall("Delay", delay)])
            assert plot.load_data()
            wait_for(entered.is_set)
        first = plot.worker
        plot.oper_widget.apply_but.click()
        maximum.operation_row.input.setText("1e")
    finally:
        release.set()
    wait_for(lambda: plot.worker is not first and plot.display_synchronized)
    expected = np.minimum(y, 2.)
    assert_samples(plot.line, x, expected)
    plot.oper_widget.hide_all()
    plot.refresh_plot_data()
    wait_for(lambda: plot.display_synchronized)
    assert_samples(plot.line, x, expected)
    assert not plot.set_plot_axes_swapped(True)
    assert not plot.plot_axes_swapped()
    plot.axis_dropdown["x"].setCurrentText(plot.axis_options["y"])
    assert not plot.plot_axes_swapped()
    assert apply_operations(plot)[1:] == ([True], [])
    assert plot.set_plot_axes_swapped(True)
    wait_for(lambda: plot.display_synchronized)
    assert_samples(plot.line, y, x)


def test_shared_axis_identifies_unlike_units_and_uses_current_assignment(merged_plots):
    window, (host, source, other), x, y = merged_plots
    source_key, source_line = merge(window, host, source)
    other_key, other_line = merge(window, host, other)
    operation_option(other, "dy/dx").input.setChecked(True)
    assert apply_operations(other)[1:] == ([True], [])
    assert_samples(other_line, x, np.gradient(y, x))
    mixed = "Signal (nA), d(Signal)/d(Gate voltage) (nA/V)"
    assert_axis(host, "right", mixed, "")

    # Move the first trace after merging: publication follows its current side.
    host.set_trace_y_axis(source_key, "left")
    assert_axis(host, "right", "d(Signal)/d(Gate voltage)", "nA/V")
    operation_option(source, "dy/dx").input.setChecked(True)
    assert apply_operations(source)[1:] == ([True], [])
    assert_samples(source_line, x, np.gradient(y, x))
    assert_axis(host, "left", mixed, "")
    host.set_trace_y_axis(source_key, "right")
    assert_axis(host, "right", "d(Signal)/d(Gate voltage)", "nA/V")
    operation_option(other, "dy/dx").input.setChecked(False)
    assert apply_operations(other)[1:] == ([True], [])
    assert_samples(other_line, x, y)
    assert_axis(host, "right", "d(Signal)/d(Gate voltage) (nA/V), Signal (nA)", "")
    host.remove_line(source.label, trace_key=source_key)
    assert_axis(host, "right", "Signal", "nA")
    assert other_key in host.lines


@pytest.mark.parametrize("merged_plots", [[0, 1, 2, 1, 0]], indirect=True)
def test_failed_derivative_keeps_merged_samples_and_labels(merged_plots):
    window, (host, source, _other), x, y = merged_plots
    _key, line = merge(window, host, source, x_axis="Top")
    for _ in range(2):
        operation_option(source, "dy/dx").input.setChecked(True)
        _worker, finished, errors = apply_operations(source)
        assert finished == [False]
        assert len(errors) == 1 and isinstance(errors[0], OperationExecutionError)
        host.refresh_secondary_lines()
        assert_samples(source.line, x, y)
        assert_samples(line, x, y)
        assert_axis(source, "left", "Signal", "nA")
        assert_axis(host, "right", "Signal", "nA")
        assert_axis(host, "top", "Gate voltage", "V")
    operation_option(source, "dy/dx").input.setChecked(False)
    assert apply_operations(source)[1:] == ([True], [])
    assert_samples(line, x, y)
    assert_axis(host, "right", "Signal", "nA")


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "superseded"])
def test_unpublished_operations_retain_last_merged_publication(
    merged_plots, monkeypatch, outcome,
):
    window, (host, source, _other), x, y = merged_plots
    _key, line = merge(window, host, source)
    derivative = operation_option(source, "dy/dx")
    derivative.input.setChecked(True)
    assert apply_operations(source)[1:] == ([True], [])
    expected = np.gradient(y, x)
    entered, release = threading.Event(), threading.Event()
    finished, errors = [], []

    def delay_or_fail(data):
        entered.set()
        if not release.wait(10):
            raise AssertionError("test did not release operation")
        if outcome == "failed":
            raise ValueError("operation rejected")
        return data

    get_data = source.oper_widget.get_data
    monkeypatch.setattr(
        source.oper_widget, "get_data",
        lambda state=None: [*get_data(state), OperationCall("Delayed operation", delay_or_fail)],
    )
    derivative.input.setChecked(False)
    try:
        source.oper_widget.apply_but.click()
        pending = source.worker
        pending.emitter.finished.connect(finished.append)
        pending.emitter.errorOccurred.connect(errors.append)
        wait_for(entered.is_set)
        host.refresh_secondary_lines()
        assert_samples(line, x, expected)
        assert_axis(host, "right", "d(Signal)/d(Gate voltage)", "nA/V")
        if outcome == "cancelled":
            pending.cancel()
        elif outcome == "superseded":
            monkeypatch.setattr(source.oper_widget, "get_data", get_data)
            # Submit a replacement before the older operation finishes.
            assert source.load_data()
            wait_for(lambda: not source.worker.running)
            # A passive replacement must use the published derivative.
            assert_samples(line, x, expected)
            assert_axis(host, "right", "d(Signal)/d(Gate voltage)", "nA/V")
        release.set()
        wait_for(lambda: bool(finished) and not pending.running)
        source.monitor.stop()
        # A replacement now cancels the previous controller-owned job. Its
        # cancelled result must still leave the newer publication untouched.
        assert finished == [False]
        if outcome in {"cancelled", "superseded"}:
            assert pending.is_cancelled()
        assert len(errors) == (1 if outcome == "failed" else 0)
        host.refresh_secondary_lines()
        assert_samples(source.line, x, expected)
        assert_samples(line, x, expected)
        label = "d(Signal)/d(Gate voltage)"
        unit = "nA/V"
        assert_axis(source, "left", label, unit)
        assert_axis(host, "right", label, unit)
        monkeypatch.setattr(source.oper_widget, "get_data", get_data)
        source.refresh_plot_data()
        wait_for(lambda: not source.worker.running)
        assert_samples(line, x, expected)
        assert_axis(host, "right", label, unit)
    finally:
        release.set()


@pytest.mark.parametrize("close_target", [False, True], ids=["remove-trace", "close-target"])
def test_merged_source_connections_are_released(merged_plots, close_target):
    window, (host, source, _other), x, y = merged_plots
    key, line = merge(window, host, source)
    assert source.source_lifetime.consumer_count == 1
    if close_target:
        host.close()
    else:
        host.remove_line(source.label, trace_key=key)
    line.disconnect_source_updates()  # cleanup remains idempotent
    assert source.source_lifetime.consumer_count == 0
    operation_option(source, "dy/dx").input.setChecked(True)
    assert apply_operations(source)[1:] == ([True], [])
    assert_samples(source.line, x, np.gradient(y, x))
    assert_axis(source, "left", "d(Signal)/d(Gate voltage)", "nA/V")
    assert_samples(line, x, y)  # removed trace no longer receives signals
    assert line._source_update_signal is None
    assert line._source_compatibility_signal is None
    if not close_target:
        assert_axis(host, "right", "", "")


def test_closed_source_retains_publication_connection_until_trace_removal(merged_plots):
    window, (host, source, _other), x, y = merged_plots
    key, line = merge(window, host, source)
    source.close()
    assert source.is_closed and source.source_lifetime.consumer_count == 1
    operation_option(source, "dy/dx").input.setChecked(True)
    assert apply_operations(source)[1:] == ([True], [])
    assert_samples(line, x, np.gradient(y, x))
    assert_axis(host, "right", "d(Signal)/d(Gate voltage)", "nA/V")
    host.remove_line(source.label, trace_key=key)
    assert source.source_lifetime.consumer_count == 0
    assert line._source_update_signal is None
    assert_axis(host, "right", "", "")


def test_nested_picker_survives_outer_rollback(merged_plots, monkeypatch):
    _window, (host, first, second), _x, _y = merged_plots
    retained, released = [], []
    host.make_ds.connect(retained.append)
    host.remove_dataset.connect(released.append)
    host.update_line_picker([first, second])
    original = host.add_option_box
    started = []
    initial = len(host.option_boxes)

    def add_nested():
        original()
        if not started:
            started.append(True)
            assert host.add_preview_trace(second, None)
            raise RuntimeError("outer failed")

    with monkeypatch.context() as setup:
        setup.setattr(host, "add_option_box", add_nested)
        with pytest.raises(RuntimeError, match="outer failed"):
            host.add_preview_trace(first, None)
    for source in (second, first):
        if source is first:
            assert host.add_preview_trace(first, None)
        key = next(k for k, line in host.lines.items() if getattr(line, "from_win", None) is source)
        host.remove_line(source.label, key)
        assert len(host.option_boxes) == initial
    assert len(retained) == 3 and retained == released
