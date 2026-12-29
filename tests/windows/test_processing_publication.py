"""Only a committed plot may change the processing used by other consumers."""

import numpy as np
import pytest
from pyqtgraph.exporters import CSVExporter

from qplot.datahandling.complex_data import COMPLEX_1D_KEY, COMPLEX_ND_KEY
from qplot.windows._complex_plots import apply_complex_preference
from qplot.windows._plot_refresh_ui import PlotRefreshUi
from tests.support.windows.differentiation_integration import (
    apply_operations,
    operation_option,
)
from tests.support.windows.merged_trace_metadata import merge, merged_plots  # noqa: F401
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_integration import (
    csv_rows,
    export_real_plot_csv,
    wait_for,
)
from tests.support.windows.svg_export_integration import select_exporter


def _limit(plot, value):
    limit = operation_option(plot, "Limit Maximum")
    limit.input.setChecked(True)
    limit.operation_row.input.setText(value)
    assert apply_operations(plot)[1:] == ([True], [])
    return limit


@pytest.mark.parametrize("merged_plots", [[0., 2., 4., 3.]], indirect=True)
def test_failed_apply_promotes_previous_limit_and_csv(merged_plots, tmp_path, monkeypatch):  # noqa: F811
    window, (host, source, _), _, _ = merged_plots
    _, overlay = merge(window, host, source)
    _limit(source, "5").input.setChecked(False)
    operation_option(source, "dy/dx").input.click()
    assert apply_operations(source)[1] == [False]
    assert max(overlay.getData()[1]) == 5
    primary = [entry for entry in host.plot_item_order if host.is_primary(*entry)]
    replacement = host.remove_plot_items(primary)
    wait_for(lambda: not replacement.worker.running and not replacement.refresh_blocks_retirement)
    assert host not in window.windows
    target = tmp_path / "selected.csv"
    assert export_real_plot_csv(monkeypatch, replacement, target)
    assert max(float(row[1]) for row in csv_rows(target)[1:]) == 5
    assert operation_option(replacement, "dy/dx").input.isChecked()
    replacement.refreshWindow(force=True)
    wait_for(lambda: not replacement.worker.running)
    np.testing.assert_array_equal(replacement.line.getData()[1], [0, 4, 5, 5])


def test_failed_heatmap_apply_never_retries_or_adopts_edits(tmp_path, monkeypatch):
    records = [dict(x=np.arange(3.), slow=np.full(3, 10.), signal=np.array([0., 1., 5.]))]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        monkeypatch.setattr(plot, "show_error", lambda *_: None)
        operation_option(plot, "Subtract Row Mean").input.click()
        assert apply_operations(plot)[1:] == ([True], [])
        operation_option(plot, "dz/dy").input.click()
        assert apply_operations(plot)[1] == [False]
        plot.oper_widget.hide_all()
        plot.refreshWindow(force=True)
        wait_for(lambda: not plot.worker.running)
        assert not plot.plot_update_failed
        np.testing.assert_array_equal(plot.dataGrid, [[-2., -1., 3.]])


@pytest.mark.parametrize("heatmap", [False, True])
@pytest.mark.parametrize("untick", [False, True])
def test_preference_change_needs_explicit_reapplication(tmp_path, monkeypatch, heatmap, untick):
    values = np.array([3+4j, -2+3j, -1-3j, 1+1j])
    records = [dict(x=np.arange(4.), signal=values)]
    if heatmap:
        records = [dict(records[0], slow=np.full(4, j)) for j in (1., 2.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=heatmap) as (window, plot):
        def displayed():
            return plot.dataGrid[0] if heatmap else plot.line.getData()[1]

        limit = _limit(plot, "2")
        previous = displayed().copy()
        if untick:
            limit.input.setChecked(False)
        window.config.update(COMPLEX_ND_KEY if heatmap else COMPLEX_1D_KEY, "phase")
        apply_complex_preference(plot)
        wait_for(lambda: not plot.worker.running)
        plot.refresh_plot_data()
        wait_for(lambda: not plot.worker.running)
        np.testing.assert_array_equal(displayed(), previous)
        assert "Apply/Refresh" in plot.plot_status.message
        target = tmp_path / "before.csv"
        assert export_real_plot_csv(monkeypatch, plot, target)
        np.testing.assert_allclose([float(row[2 if heatmap else 1]) for row in csv_rows(target)[1:5]], previous)
        assert apply_operations(plot)[1:] == ([True], [])
        phase = np.angle(values, deg=True)
        np.testing.assert_allclose(displayed(), phase if untick else np.minimum(phase, 2.))


def test_failed_restoration_keeps_original_host_and_leases(merged_plots, monkeypatch):  # noqa: F811
    window, (host, source, _), _, _ = merged_plots
    _, overlay = merge(window, host, source)
    _limit(source, "5")
    primary = [entry for entry in host.plot_item_order if host.is_primary(*entry)]
    original = list(window.windows)
    ownership = {key: handle.users for key, handle in window.dataset_holder.items()}
    requests = []

    def fail(ui, request):
        requests.append(request.operations)
        raise ValueError("injected startup failure")

    with monkeypatch.context() as fault:
        fault.setattr(PlotRefreshUi, "create_worker", fail)
        with pytest.raises(ValueError, match="could not be restored"):
            host.remove_plot_items(primary)
    assert len(requests) == 1 and [op.name for op in requests[0]] == ["Limit Maximum"]
    assert list(window.windows) == original
    assert ownership == {key: handle.users for key, handle in window.dataset_holder.items()}
    assert max(overlay.getData()[1]) == 5
    replacement = host.remove_plot_items(primary)
    assert max(replacement.line.getData()[1]) == 5


def test_axis_change_needs_new_limit_on_other_derivative(tmp_path, monkeypatch):
    x = np.arange(4.)
    records = [dict(x=x, slow=np.full(4, j), signal=x + 6*j) for j in (1., 2., 3.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        operation_option(plot, "dz/dx").input.click()
        _limit(plot, "2")
        np.testing.assert_allclose(plot.dataGrid, np.ones((3, 4)))
        plot.set_plot_axes_swapped(True)
        plot.refresh_plot_data()
        wait_for(lambda: not plot.worker.running)
        np.testing.assert_allclose(plot.dataGrid, np.ones((3, 4)))
        assert "Apply/Refresh" in plot.plot_status.message
        assert apply_operations(plot)[1:] == ([True], [])
        np.testing.assert_allclose(plot.dataGrid, np.full((4, 3), 2.))


def test_heatmap_processing_label_tracks_applied_screen_operation(tmp_path, monkeypatch):
    x = np.arange(4.)
    records = [dict(x=x, slow=np.full(4, j), signal=x + 6*j) for j in (1., 2., 3.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        raw = plot._capture_heatmap_csv().headers
        operation_option(plot, "Subtract Row Mean").input.click()
        assert apply_operations(plot)[1:] == ([True], [])
        np.testing.assert_allclose(plot.dataGrid, np.tile(x - 1.5, (3, 1)))
        plot.oper_widget.hide_all()
        assert plot.set_plot_axes_swapped(True)
        wait_for(lambda: plot.display_synchronized and plot.axis_param["x"].name == "slow")
        np.testing.assert_allclose(plot.dataGrid, np.tile([-6., 0., 6.], (4, 1)))
        assert plot._capture_heatmap_csv().headers == (raw[1], raw[0], raw[2])
        assert "Subtract Row Mean" in plot._capture_heatmap_csv(descriptive=True).headers[2]
        assert "Subtract Row Mean" in plot.windowTitle()
        assert "Subtract Row Mean" in plot.source_annotation.text
        assert apply_operations(plot)[1:] == ([True], [])
        assert "Subtract Row Mean" not in plot.windowTitle()
        assert "Subtract Row Mean" not in plot.source_annotation.text
        assert "Subtract Row Mean" not in plot._capture_heatmap_csv(descriptive=True).headers[2]


def test_two_cuts_export_independent_coordinates_and_processing(tmp_path, monkeypatch):
    x = np.arange(4.)
    records = [dict(x=x, slow=np.full(4, j), signal=x + 6*j) for j in (1., 2., 3.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (window, plot):
        def horizontal(i):
            plot.show_hover_pixel_outline(0, i)
            plot.openSweep("h")
            cut = window.windows[-1]
            wait_for(lambda: cut.display_synchronized)
            return cut

        first, second = horizontal(0), horizontal(1)
        assert (first.fixed_value, second.fixed_value) == (1., 2.)
        _limit(second, "13")
        assert plot.add_preview_trace(first, axis_plan=None)
        assert plot.add_preview_trace(second, axis_plan=None)
        dialog = select_exporter(plot, CSVExporter)
        exporter = dialog.currentExporter
        exporter.params["measurements"] = "all_traces"
        for transformed in (False, True):
            capture = plot._capture_line_csv(exporter, transformed=transformed)
            headers = (tuple(label for trace in capture.traces for label in trace.headers)
                       if transformed else capture.headers)
            assert all("slow = 1" in label and "Limit Maximum" not in label for label in headers[:2])
            assert all("slow = 2" in label and "Limit Maximum (13)" in label for label in headers[2:])
            assert not capture.constants
        exporter.params["descriptiveHeaders"] = False
        assert len(plot._capture_line_csv(exporter).headers) == 4
        dialog.close()
