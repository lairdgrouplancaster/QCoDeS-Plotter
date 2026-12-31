"""Dependent views use the physical axes of the published heatmap."""

from dataclasses import replace

import numpy as np
import pytest
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QFileDialog
from pyqtgraph.exporters import ImageExporter

from qplot.windows._plot_drop_axes import plan_drop_axes
from qplot.windows._plot_refresh_ui import PlotRefreshUi
from tests.support.windows.differentiation_integration import (
    apply_operations,
    held_load,
    operation_option,
)
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_integration import (
    csv_rows,
    export_real_plot_csv,
    wait_for,
)
from tests.support.windows.refresh_interval_precision import (
    live_view,
    wait_for_plot_load,
)
from tests.support.windows.svg_export_integration import select_exporter


@pytest.mark.parametrize("heatmap", [False, True])
def test_one_swap_control_tracks_the_request_before_and_after_publication(tmp_path, monkeypatch, heatmap):
    with live_view(tmp_path, monkeypatch, 0., heatmap=heatmap) as (_, open_plot):
        plot = open_plot("signal_a")
        editor = plot.open_plot_appearance_dialog()
        swap = editor.swap_axes
        assert editor.heatmap_controls.swap_axes is swap
        assert swap.isEnabled() and not swap.isChecked()
        # A mixed editor has one control. Each synchronisation should ask its
        # current owner for the capability once, regardless of the selected row.
        checks = []
        can_swap = plot.can_swap_plot_axes

        def observe():
            checks.append(can_swap())
            return checks[-1]

        with monkeypatch.context() as watching:
            watching.setattr(plot, "can_swap_plot_axes", observe)
            editor.sync_swap_axes_control()
        assert checks == [True]

        with held_load(plot, monkeypatch, False):
            swap.click()
            assert plot.plot_axes_swapped() and swap.isChecked()
            assert plot.axis_options == {"x": "y" if heatmap else "signal_a", "y": "x"}
            if heatmap:
                np.testing.assert_array_equal(plot.dataGrid, [[1, 2], [3, 4]])
                assert plot.axis_param["x"].name == "x"
            else:
                np.testing.assert_array_equal(plot.line.getOriginalDataset(), [[1, 2, 3, 4], [0, 1, 0, 1]])
        if heatmap:
            np.testing.assert_array_equal(plot.dataGrid, [[1, 3], [2, 4]])
            assert plot.axis_param["x"].name == "y"
        else:
            np.testing.assert_array_equal(plot.line.getOriginalDataset(), [[1, 2, 3, 4], [0, 1, 0, 1]])
        assert swap.isChecked()
        previous = plot.worker
        assert plot.set_plot_axes_swapped(True)
        assert plot.worker is previous
        editor.accept()


def _apply_derivative_limit(plot):
    operation_option(plot, "dz/dx").input.click()
    maximum = operation_option(plot, "Limit Maximum")
    maximum.input.click()
    maximum.operation_row.input.setText("4")
    assert apply_operations(plot)[1:] == ([True], [])


def _check_exported_marker(plot, path, monkeypatch, *, vertical, fraction):
    dialog = select_exporter(plot, ImageExporter)
    source = dialog.currentExporter.getSourceRect()
    box = plot.vb.sceneBoundingRect()
    with monkeypatch.context() as save:
        save.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(path), ""))
        dialog.ui.exportBtn.click()
    dialog.close()
    image = QImage(str(path)).convertToFormat(QImage.Format.Format_RGBA8888)
    assert not image.isNull()
    rgba = np.frombuffer(image.constBits().asstring(image.sizeInBytes()), dtype=np.uint8)
    r, g, b, alpha = rgba.reshape(-1, image.width(), 4).transpose(2, 0, 1)
    # Allow for antialiasing against the viridis plot and the margin.
    y, x = np.where((r > g.astype(int) + 25) & (r > b.astype(int) + 25) & (alpha > 160))
    along, across = (y, x) if vertical else (x, y)
    assert along.size > 100 and np.ptp(along) > 100 and np.ptp(across) < 5
    # Locate the line against the ruler, independently of its drawing view.
    if vertical:
        expected = (box.left() + fraction * box.width() - source.left()) * image.width() / source.width()
    else:
        expected = (box.bottom() - fraction * box.height() - source.top()) * image.height() / source.height()
    assert np.median(across) == pytest.approx(expected, abs=2)


def test_refused_swap_keeps_cut_and_figure_on_the_original_grid(tmp_path, monkeypatch):
    x = np.arange(10., 14.)
    rows = [dict(x=x, slow=np.full(4, y), signal=(x - 10)**2 + 6*y) for y in (1., 2., 3.)]
    with array_plot(tmp_path, monkeypatch, rows, heatmap=True) as (window, plot):
        plot.resize(850, 600)
        _apply_derivative_limit(plot)
        accepted = plot.worker
        plot.vb.setRange(xRange=(9., 14.), yRange=(0., 4.), padding=0)
        dialog = plot.open_plot_appearance_dialog()
        dialog.swap_axes.click()
        dialog.accept()
        assert plot.worker is accepted and "Apply/Refresh" in plot.plot_status.message
        assert plot.axis_options["x"] == "slow"
        plot.show_hover_pixel_outline(1, 1)
        plot.openSweep("h")
        wait_for(lambda: len(window.windows) == 2 and window.windows[-1].display_synchronized)
        cut = window.windows[-1]
        cut.picker.slider.setValue(2)
        wait_for(lambda: cut.fixed_value == 3.)
        marker = plot.sweep_lines[cut.sweep_id]
        target = tmp_path / "cut.csv"
        assert export_real_plot_csv(monkeypatch, cut, target)
        headers, *samples = csv_rows(target)
        np.testing.assert_array_equal(np.array([row[:2] for row in samples], float).T,
                                      [x, [18., 19., 22., 27.]])
        assert all(float(row[headers.index("fixed_value")]) == 3. for row in samples)
        for swapped in (False, True):
            name = "slow" if swapped else "x"
            if swapped:
                assert apply_operations(plot)[1:] == ([True], [])
                np.testing.assert_allclose(plot.dataGrid, np.full((4, 3), 4.))
            else:
                np.testing.assert_allclose(plot.dataGrid, np.tile([1., 2., 4., 4.], (3, 1)))
            assert plot.plot.getAxis("bottom").labelText == name
            assert plot.axis_param["x"].name == name
            assert "dz/dx" in plot.source_annotation.text
            bounds = [[9., 14.], [0., 4.]]
            assert plot.vb.viewRange() == (bounds[::-1] if swapped else bounds)
            _check_exported_marker(plot, tmp_path / f"plot_{name}.png", monkeypatch, vertical=swapped, fraction=3/4)
            assert marker.isVisible() and marker.value() == 3. and marker.angle == (90 if swapped else 0)


def test_top_heatmap_cut_aligns_with_the_left_ruler_after_appearance_change(tmp_path, monkeypatch):
    x = np.arange(10., 14.)
    rows = [dict(x=x, slow=np.full(4, y), signal=(x - 10)**2 + 6*y) for y in (31., 32., 33.)]
    with array_plot(tmp_path, monkeypatch, rows, heatmap=True) as (window, plot):
        plot.resize(850, 600)
        _apply_derivative_limit(plot)
        original_top = plot.vb.sceneBoundingRect().top()
        dialog = plot.open_plot_appearance_dialog()
        dialog.table.selectRow(0)
        dialog.heatmap_controls.x_axis.setCurrentText("Top")
        dialog.accept()
        wait_for(lambda: plot.vb.sceneBoundingRect().top() > original_top)
        plot.vb.setRange(yRange=(30., 35.), padding=0)
        plot.top_vb.setRange(xRange=(9., 14.), padding=0)
        plot.show_hover_pixel_outline(1, 1)
        plot.openSweep("h")
        wait_for(lambda: len(window.windows) == 2 and window.windows[-1].display_synchronized)
        cut = window.windows[-1]
        assert cut.fixed_value == 32.
        assert plot.set_plot_axes_swapped(True)
        assert "Apply/Refresh" in plot.plot_status.message
        _check_exported_marker(plot, tmp_path / "top.png", monkeypatch, vertical=False, fraction=2/5)
        np.testing.assert_allclose(plot.top_vb.viewRange()[1], plot.plot.getAxis("left").range)


@pytest.mark.parametrize("dropped", [False, True])
def test_refusal_keeps_secondary_grid_until_reapplication(tmp_path, monkeypatch, dropped):
    with live_view(tmp_path, monkeypatch, 0., heatmap=True) as (_, open_plot):
        host, source = open_plot("signal_a"), open_plot("signal_b")
        _apply_derivative_limit(host)
        assert host.add_heatmap(source, axis_plan=plan_drop_axes(host, source) if dropped else None)
        layer, = (item for item in host.heatmaps.values() if item is not host)
        original = np.array([[11., 12.], [13., 14.]])
        assert host.set_plot_axes_swapped(True)
        source.refresh_plot_data()
        wait_for(lambda: not source.worker.running)
        np.testing.assert_array_equal(layer.data_grid, original)
        assert layer.csv_metadata.names[:2] == ("x", "y")
        with held_load(source, monkeypatch, True):
            assert apply_operations(host)[1:] == ([True], [])
            np.testing.assert_array_equal(layer.data_grid, original.T)
            assert layer.csv_metadata.names[:2] == ("y", "x")


@pytest.mark.parametrize("outcome", ["cancel", "start_failure"])
def test_failed_or_pending_swap_keeps_physical_sides(tmp_path, monkeypatch, outcome):
    with live_view(tmp_path, monkeypatch, 0., heatmap=True) as (_, open_plot):
        plot = open_plot("signal_a")
        key, = plot.heatmap_keys
        original = replace(plot.heatmap_style(key), x_axis="Top")
        plot.set_heatmap_style(key, original)
        if outcome == "cancel":
            with held_load(plot, monkeypatch, False):
                assert plot.set_plot_axes_swapped(True)
                assert plot.heatmap_style(key) == original
                plot.worker.cancel()
        else:
            def fail(_ui, _request):
                raise RuntimeError("Plot loader unavailable")

            with monkeypatch.context() as fault:
                fault.setattr(PlotRefreshUi, "create_worker", fail)
                assert plot.set_plot_axes_swapped(True)
            assert plot.plot_retry_required
        assert plot.heatmap_style(key) == original
        assert plot.axis_param["x"].name == "x"
        plot.refresh_plot_data()
        wait_for(lambda: plot.axis_param["x"].name == "y")
        assert plot.heatmap_style(key) == replace(original, x_axis="Bottom", y_axis="Right")


@pytest.mark.parametrize("interrupt", ["cancel", "error"])
def test_interrupted_layer_update_does_not_exchange_sides_twice(tmp_path, monkeypatch, interrupt):
    with live_view(tmp_path, monkeypatch, 0., heatmap=True) as (window, open_plot):
        host, source = open_plot("signal_a"), open_plot("signal_b")
        key, = host.heatmap_keys
        original = replace(host.heatmap_style(key), x_axis="Top")
        host.set_heatmap_style(key, original)
        assert host.add_heatmap(source)
        layer, = (item for item in host.heatmaps.values() if item is not host)
        grid = layer.data_grid.copy()
        refresh = host.refresh_secondary_heatmaps
        interrupted = []

        def interrupt_once():
            refresh()
            if not interrupted:
                interrupted.append(host.worker)
                if interrupt == "cancel":
                    host.cancel_plot_refresh()
                else:
                    raise RuntimeError("Layer unavailable")

        with monkeypatch.context() as fault:
            fault.setattr(host, "refresh_secondary_heatmaps", interrupt_once)
            assert host.set_plot_axes_swapped(True)
            wait_for_plot_load(window, host)
        assert interrupted == [host.worker]
        assert host.heatmap_style(key) == original
        assert host.axis_param["x"].name == "x"
        np.testing.assert_array_equal(layer.data_grid, grid)
        host.refresh_plot_data()
        wait_for_plot_load(window, host)
        assert host.heatmap_style(key) == replace(original, x_axis="Bottom", y_axis="Right")
        np.testing.assert_array_equal(layer.data_grid, grid.T)
