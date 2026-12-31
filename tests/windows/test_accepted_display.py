"""Observe a display through callbacks before the replacement has been drawn."""

import numpy as np
import pytest
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw
from pyqtgraph.exporters import CSVExporter

from qplot.windows import _plot_refresh
from qplot.windows._plot_publication import RefreshSkipped
from qplot.windows._widgets.operations import OperationEntry, OperationsState
from tests.support.windows.plot3d import build_volume, loaded
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.plot_overlay_integration import loaded_plot as loaded_plot
from tests.support.windows.refresh_interval_precision import live_view


@pytest.mark.parametrize("heatmap", [False, True])
def test_csv_capture_waits_for_samples_and_labels_to_agree(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (_, open_plot):
        plot = open_plot("signal_a")
        old = plot.axis_data
        attempts = []
        label = plot.plot.setLabel

        def capture():
            if heatmap:
                return plot._capture_heatmap_csv()
            return plot._capture_line_csv(CSVExporter(plot.plot))

        def observe(*args, **kwargs):
            if plot.axis_data is not old and not attempts:
                try:
                    attempts.append(capture())
                except ValueError as error:
                    attempts.append(str(error))
            return label(*args, **kwargs)

        monkeypatch.setattr(plot.plot, "setLabel", observe)
        plot.refresh_plot_data()
        wait_for(lambda: loaded(plot) and plot.axis_data is not old)
        assert attempts == ["Wait for the plot to finish drawing before exporting."]
        assert capture() is not None


@pytest.mark.parametrize("heatmap", [False, True])
def test_cancelled_replacement_restores_renderer_and_csv(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (_, open_plot):
        plot = open_plot("signal_a")
        previous = plot.dataGrid if heatmap else plot.axis_data["y"]
        replaced = []

        def replace(*args):
            if not replaced:
                replaced.append(plot.worker)
                plot.load_data()
                plot.worker.cancel()

        signal = plot.image.sigImageChanged if heatmap else plot.line.sigPlotChanged
        signal.connect(replace)
        op = OperationEntry("row_mean", None) if heatmap else OperationEntry("limit_maximum", "2")
        plot.oper_widget.restore_state(OperationsState((op,), 1))
        plot.refresh_plot_data()
        wait_for(lambda: replaced and plot.worker is not replaced[0] and not plot.worker.running)
        if heatmap:
            np.testing.assert_array_equal(plot.dataGrid, previous)
            np.testing.assert_array_equal(plot.image.image, previous)
            np.testing.assert_array_equal(plot._capture_heatmap_csv().grid, previous)
        else:
            np.testing.assert_array_equal(plot.axis_data["y"], previous)
            np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], previous)
            np.testing.assert_array_equal(plot._capture_line_csv(CSVExporter(plot.plot)).columns[1], previous)


@pytest.mark.parametrize(("scope", "levels"), [
    ("slice", (100., 155.)), ("volume", (100., 455.)),
])
def test_cancelled_slice_replacement_restores_navigator_mesh_and_csv(volume, scope, levels):
    _, plot = volume
    # The first plane can be visible while the independent volume scan
    # still shows provisional slice limits. Start from a settled colour scale.
    plot.color_mode.setCurrentIndex(plot.color_mode.findData(scope))
    wait_for(lambda: not plot.range_status.text())
    assert plot.bar.levels() == levels
    frame = plot.slice_frame
    depth = plot.depth_entry.text()
    tooltip = plot.depth_entry.toolTip()
    replaced = []

    def replace(*args):
        if not replaced:
            replaced.append(plot.worker)
            plot.load_data()
            plot.worker.cancel()

    plot.depth_entry.textChanged.connect(replace)
    plot.select_slice(2)
    wait_for(lambda: replaced and plot.worker is not replaced[0] and not plot.worker.running)
    assert plot.slice_frame is frame
    assert plot.slice_index.value() == plot.slice_slider.value() == frame.index
    assert plot.depth_entry.text() == depth
    assert plot.depth_entry.toolTip() == tooltip
    assert plot.color_mode.currentData() == scope
    assert plot.bar.levels() == levels
    np.testing.assert_array_equal(plot.heatmap_mesh.z, frame.values)
    np.testing.assert_array_equal(plot._capture_heatmap_csv().grid, frame.values)


@pytest.fixture
def volume(tmp_path, main):
    window, errors = main
    path = tmp_path / "accepted.db"
    guid = build_volume(path)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    window.openPlot(guid)
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    plot = window.windows[0]
    plot.spinBox.setValue(0.)
    yield window, plot
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


@pytest.fixture
def horizontal_cut(volume):
    window, plot = volume
    plot.show_hover_pixel_outline(1, 1)
    plot.openSweep("h")
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    return plot, window.windows[-1]


def test_cut_export_keeps_accepted_samples_and_provenance_until_drawing(horizontal_cut, monkeypatch):
    plot, cut = horizontal_cut

    def export():
        return cut._capture_line_csv(CSVExporter(cut.plot))

    previous = export()
    captures = []

    def interrupt(worker):
        captures.append(export())
        raise RefreshSkipped("deferred cut")

    with monkeypatch.context() as fault:
        fault.setattr(cut.plot_state_overlay, "rendering", interrupt)
        plot.select_slice(2)
        wait_for(lambda: loaded(plot) and loaded(cut) and captures)
    for capture in (*captures, export()):
        np.testing.assert_array_equal(capture.columns[1], [134, 130, 155])
        assert capture.constants == previous.constants
    cut.refresh_plot_data()
    wait_for(lambda: loaded(cut))
    current = export()
    np.testing.assert_array_equal(current.columns[1], [434, 430, 455])
    assert "field=4.0 V" in dict(current.constants)["cut"]


def apply_operation(plot, key="derivative_x"):
    options = plot.oper_widget.list_options
    option = next(options.item(i) for i in range(options.count())
                  if options.item(i).operation_row.spec.key == key)
    option.input.click()
    previous = plot.worker
    plot.oper_widget.apply_but.click()
    wait_for(lambda: plot.worker is not previous and loaded(plot))


def retain_coordinates(plot, x, y):
    plot.resize(1000, 700)
    qtw.QApplication.processEvents()
    plot.mouseMoved(plot.vb.mapViewToScene(QtCore.QPointF(x, y)))
    qtw.QApplication.sendEvent(plot.widget.viewport(), QtCore.QEvent(QtCore.QEvent.Type.Leave))
    assert plot.copy_coordinates()
    assert float(plot.pos_labels["x"].text()) == pytest.approx(x)
    assert float(plot.pos_labels["y"].text()) == pytest.approx(y)


def assert_coordinates_retired(plot):
    for name, label in plot.pos_labels.items():
        if name != "depth":
            assert not label.text()
    clipboard = qtw.QApplication.clipboard()
    clipboard.setText("unchanged")
    assert not plot.copy_coordinates()
    assert clipboard.text() == "unchanged"


@pytest.mark.parametrize("heatmap", [False, True])
def test_readout_after_leaving_then_swapping_axes(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (_, open_plot):
        plot = open_plot("signal_a")
        if not heatmap:
            plot.snap_to_trace_action.setChecked(True)
        retain_coordinates(plot, 1., 0. if heatmap else 2.)
        plot.set_plot_axes_swapped(True)
        wait_for(lambda: loaded(plot) and plot.plot_axes_swapped())
        assert_coordinates_retired(plot)


def test_readout_after_leaving_then_differentiating(loaded_plot):
    plot = loaded_plot
    plot.snap_to_trace_action.setChecked(True)
    x, y = plot.line.getData()
    retain_coordinates(plot, x[32], y[32])
    apply_operation(plot, "line_derivative")
    assert_coordinates_retired(plot)


def test_inactive_volume_readout_keeps_only_the_current_slice_depth(volume):
    _, plot = volume
    retain_coordinates(plot, 0., 3.)
    plot.set_plot_axes_swapped(True)
    wait_for(lambda: loaded(plot) and plot.axis_options["x"] == "bias")
    assert_coordinates_retired(plot)
    assert float(plot.pos_labels["depth"].text()) == plot.slice_frame.depth
    assert "X: bias" in plot.cursor_readout.toolTip()
    retain_coordinates(plot, 3., 0.)


@pytest.mark.parametrize("scope", ["slice", "volume"])
def test_unlocking_restores_the_chosen_automatic_scope(volume, scope):
    _, plot = volume
    plot.open_colorbar_scale_dialog()
    plot.colour_source_buttons[scope].click()
    assert plot.color_mode.currentData() == scope
    assert plot.setColorbarManualRange(-50., 700.)
    assert plot.color_mode.currentData() == "locked"
    assert plot.colour_source_buttons[scope].isChecked()
    assert plot.manual_colour_limits == (-50., 700.)
    plot.setColorbarAuto()
    assert plot.manual_colour_limits is None
    assert plot.color_mode.currentData() == scope
    assert plot.colour_source_buttons[scope].isChecked()
    assert plot.colorbar_range_entry.state.automatic


def test_skipped_unit_change_preserves_manual_colour_scale(volume, monkeypatch):
    _, plot = volume
    plot.setColorbarManualRange(-50., 700.)
    assert plot.color_mode.currentData() == "locked"
    prior_grid = plot.dataGrid

    def interrupt(host):
        assert host.display_param.unit == "A/V"
        raise RefreshSkipped("deferred unit change")

    with monkeypatch.context() as fault:
        fault.setattr(_plot_refresh, "sync_complex_axes", interrupt)
        apply_operation(plot)
    assert plot.plot_state_overlay.title_label.text() == "Refresh skipped"
    assert plot.manual_colour_limits == (-50., 700.)
    assert plot.dataGrid is prior_grid
    assert plot.color_mode.currentData() == "locked"
    assert tuple(plot.bar.levels()) == (-50., 700.)
    plot.refresh_plot_data()
    wait_for(lambda: loaded(plot))
    assert plot.color_mode.currentData() == "locked"
    assert tuple(plot.bar.levels()) == (-50., 700.)
    assert plot.display_param.unit == "A"
    # A skipped calculation stays in the editor until explicitly reapplied.
    previous = plot.worker
    plot.oper_widget.apply_but.click()
    wait_for(lambda: plot.worker is not previous and loaded(plot))
    assert plot.color_mode.currentData() == "volume"
    assert plot.manual_colour_limits is None
    assert plot.display_param.unit == "A/V"


@pytest.mark.parametrize("wait", [False, True], ids=["asynchronous", "nested"])
def test_nested_skip_restores_accepted_buffers_not_superseded_candidate(volume, monkeypatch, wait):
    _, plot = volume
    axes, grid = plot.axis_data, plot.dataGrid
    callbacks = []

    def replace_then_defer(host):
        callbacks.append(host.dataGrid)
        if len(callbacks) == 1:
            plot.load_data(wait_on_thread=wait)
        else:
            raise RefreshSkipped("deferred nested candidate")

    with monkeypatch.context() as fault:
        fault.setattr(_plot_refresh, "sync_complex_axes", replace_then_defer)
        plot.select_slice(2)
        wait_for(lambda: len(callbacks) == 2 and loaded(plot))
    assert all(candidate is not grid for candidate in callbacks)
    assert plot.axis_data is axes
    assert plot.dataGrid is grid
    np.testing.assert_array_equal(plot._capture_heatmap_csv().grid, grid)
    np.testing.assert_array_equal(plot.heatmap_mesh.z, grid)


@pytest.mark.parametrize("line", [False, True], ids=["plane", "profile"])
def test_frozen_csv_before_drawing_and_at_publication(volume, monkeypatch, line):
    window, plot = volume
    plot.freeze_slice()
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    if line:
        window.windows[-1].openSweep("h")
        wait_for(lambda: len(window.windows) == 3 and loaded(window.windows[-1]))
    frozen = window.windows[-1]

    def export():
        if line:
            data = frozen._capture_line_csv(CSVExporter(frozen.plot))
            return data.columns[1], data.constants
        data = frozen._capture_heatmap_csv()
        return data.grid, data.constants

    previous, metadata = export()
    before, after = [], []
    rendering = frozen.plot_state_overlay.rendering

    def observe(worker):
        before.append(export())
        rendering(worker)

    frozen.trace_updated.connect(lambda: after.append(export()))
    monkeypatch.setattr(frozen.plot_state_overlay, "rendering", observe)
    apply_operation(frozen, "line_derivative" if line else "derivative_x")
    (prior, constants), = before
    np.testing.assert_array_equal(prior, previous)
    assert constants == metadata
    (result, constants), = after
    assert dict(constants)["value_unit"] == "A/V"
    np.testing.assert_array_equal(result, frozen.axis_data["y"] if line else frozen.dataGrid)
    assert not np.array_equal(previous, result)


@pytest.mark.parametrize("transformed", [False, True])
def test_cut_notifies_observers_only_after_provenance_commits(horizontal_cut, transformed):
    plot, cut = horizontal_cut
    updates = []
    during_drawing = []

    def capture_during_drawing(*args):
        try:
            during_drawing.append(cut._capture_line_csv(CSVExporter(cut.plot), transformed=transformed))
        except ValueError as error:
            during_drawing.append(str(error))

    cut.line.sigPlotChanged.connect(capture_during_drawing)
    cut.trace_updated.connect(lambda: updates.append(cut._capture_line_csv(CSVExporter(cut.plot))))
    plot.select_slice(2)
    wait_for(lambda: loaded(plot) and loaded(cut) and updates)
    assert during_drawing
    assert all(message == "Wait for the plot to finish drawing before exporting." for message in during_drawing)
    published, = updates
    np.testing.assert_array_equal(published.columns[1], [434, 430, 455])
    assert "field=4.0 V" in dict(published.constants)["cut"]


def test_overlapping_cut_redraw_and_skip_keep_previous_line_and_selection(horizontal_cut, monkeypatch):
    plot, cut = horizontal_cut
    rendering = cut.plot_state_overlay.rendering
    replacements = []

    def replace(*args):
        if not replacements:
            replacements.append(cut.worker)
            cut.load_data()

    def defer_replacement(worker):
        if replacements:
            raise RefreshSkipped("deferred cut")
        rendering(worker)

    cut.line.sigPlotChanged.connect(replace)
    monkeypatch.setattr(cut.plot_state_overlay, "rendering", defer_replacement)
    plot.select_slice(2)
    wait_for(lambda: loaded(plot) and loaded(cut) and replacements)
    assert cut.worker is not replacements[0]
    assert cut.plot_state_overlay.title_label.text() == "Refresh skipped"
    current = cut._capture_line_csv(CSVExporter(cut.plot))
    np.testing.assert_array_equal(current.columns[1], [134, 130, 155])
    assert "field=1.0 V" in dict(current.constants)["cut"]


@pytest.mark.parametrize("heatmap", [False, True])
def test_hidden_source_renderer_failure_does_not_replace_overlay(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (window, open_plot):
        host = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        assert window.add_trace_to_plot(host, source._dataset_key, source.param.name, param=source.param)
        assert source not in window.windows
        layers = host.heatmaps if heatmap else host.lines
        overlay = next(layer for layer in layers.values() if getattr(layer, "from_win", None) is source)

        def displayed():
            return overlay.data_grid if heatmap else overlay.getOriginalDataset()[1]

        def fail():
            raise RuntimeError("interrupted display")

        previous = displayed().copy()
        with monkeypatch.context() as fault:
            if heatmap:
                fault.setattr(source.bar, "show", fail)
            else:
                fault.setattr(source, "refresh_secondary_lines", fail)
            operation = OperationEntry("row_mean", None) if heatmap else OperationEntry("limit_maximum", "12")
            source.oper_widget.restore_state(OperationsState((operation,), 1))
            source.refresh_plot_data()
            wait_for(lambda: loaded(source))
        assert source.plot_retry_required
        np.testing.assert_array_equal(displayed(), previous)
        host.refresh_plot_data()
        wait_for(lambda: loaded(host) and loaded(source))
        assert not source.plot_retry_required
        np.testing.assert_array_equal(displayed(), source.dataGrid if heatmap else source.axis_data["y"])
        assert not np.array_equal(displayed(), previous)


@pytest.mark.parametrize("heatmap", [False, True])
def test_nested_refresh_updates_each_dependent_view_once(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (_, open_plot):
        plot = open_plot("signal_a")
        first, second = "refresh_secondary_lines", "refresh_secondary_heatmaps"
        if heatmap:
            first, second = second, first
        originals = getattr(plot, first), getattr(plot, second)
        calls, completed, updates = [], [], []

        def replace():
            calls.append(plot.worker)
            originals[0]()
            if len(calls) == 1:
                plot.load_data(wait_on_thread=True)

        def observe():
            completed.append(plot.worker)
            originals[1]()

        monkeypatch.setattr(plot, first, replace)
        monkeypatch.setattr(plot, second, observe)
        plot.trace_updated.connect(lambda: updates.append(plot.worker))
        plot.refresh_plot_data()
        wait_for(lambda: len(calls) == 2 and loaded(plot))
        assert calls[0] is not calls[1]
        assert updates == completed == [calls[1]]


@pytest.mark.parametrize("heatmap", [False, True])
def test_cancellation_from_render_signal_restores_samples_before_return(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (_, open_plot):
        plot = open_plot("signal_a")
        snapshots = []
        accepted = (plot.dataGrid if heatmap else plot.axis_data["y"]).copy()

        def inspect():
            plot.require_stable_display()
            if heatmap:
                return plot.image.image.copy(), plot._capture_heatmap_csv().grid.copy()
            return (plot.line.getOriginalDataset()[1].copy(),
                    plot._capture_line_csv(CSVExporter(plot.plot)).columns[1].copy())

        def cancel(*args):
            if not snapshots:
                snapshots.append(None)
                plot.cancel_plot_refresh()
                snapshots.append(inspect())

        signal = plot.image.sigImageChanged if heatmap else plot.line.sigPlotChanged
        signal.connect(cancel)
        op = OperationEntry("row_mean", None) if heatmap else OperationEntry("limit_maximum", "2")
        plot.oper_widget.restore_state(OperationsState((op,), 1))
        plot.refresh_plot_data()
        wait_for(lambda: bool(snapshots) and not plot.worker.running)
        assert len(snapshots) == 2
        for actual in (*snapshots[1], *inspect()):
            np.testing.assert_array_equal(actual, accepted)
