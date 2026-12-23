"""Range changes must keep the loaded grid, cuts and exports together."""

from weakref import ref

import numpy as np
import pytest
from pyqtgraph.exporters import CSVExporter

from qplot.windows._heatmap_viewport import AxisRanges
from qplot.windows._plot_publication import RefreshSkipped
from qplot.windows._subplots import subplot2d
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.sql_heatmap import (
    assert_source_values,
    idle,
    sql_heatmap,
    subset,
    view,
)


def test_linked_heatmaps_reload_in_both_directions(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=12, show=True) as (window, first):
        window.openWin(type(first), first._dataset_key, first.param)
        second = window.windows[-1]
        second.monitor.stop()
        idle(second)
        # Non-overlapping windows mirror ranges. Overlapping ones align
        # screen pixels, so different toolbar sizes can shift the bounds.
        second.move(first.x() + first.width() + 100, first.y() + first.height() + 100)
        second.open_axis_scale_dialog("x")
        for axis in ("x", "y"):
            combo = second._axis_scale_controls[axis].linkCombo
            index = combo.findData(ref(first.vb))
            assert index > 0
            combo.setCurrentIndex(index)
        second._plot_appearance_dialog.accept()
        full = first._viewport_state.full
        # A linked view can visit the gap between adjacent samples. Both
        # windows must still be able to load the next non-empty region.
        first.vb.setRange(xRange=(.1, .2), yRange=full.y, padding=0)
        first.vb.sigRangeChangedManually.emit([True, False])
        for plot in (first, second):
            idle(plot)
            assert not plot.dataGrid.size
            assert plot.heatmap_downsample_button.isHidden()
        for driver, follower, low, high in ((second, first, 0., .4), (first, second, .6, 1.)):
            area = subset(full, low, high)
            driver.vb.setRange(xRange=area.x, yRange=area.y, padding=0)
            driver.vb.sigRangeChangedManually.emit([True, True])
            idle(driver)
            idle(follower)
            assert follower._viewport_state.displayed is not None
            visible = AxisRanges.normalise(follower._visible_heatmap_axis_ranges())
            assert follower._viewport_state.displayed.matches(visible)
            assert_source_values(follower)
            assert follower.heatmap_downsample_button.isHidden()
            exported = follower._capture_heatmap_csv()
            np.testing.assert_array_equal(exported.grid, driver.dataGrid)
            np.testing.assert_array_equal(exported.x, driver.axis_data["x"])
            np.testing.assert_array_equal(exported.y, driver.axis_data["y"])


@pytest.mark.parametrize("change_axes", [False, True])
def test_declined_cut_reuses_last_display_and_controls(tmp_path, monkeypatch, change_axes):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=12, show=True, shaped=True) as (window, plot):
        plot.show_hover_pixel_outline(0, 0)
        plot.openSweep("h")
        cut = window.windows[-1]
        wait_for(lambda: cut.display_synchronized)
        cut.spinBox.setValue(0.)
        prior = cut._capture_line_csv(CSVExporter(cut.plot))
        axes, grid, fixed = cut.axis_data, cut.dataGrid, cut.fixed_indep_data
        options = cut.axis_options
        updates = []
        cut.trace_updated.connect(lambda: updates.append(cut.axis_options))

        def decline(worker):
            raise RefreshSkipped("deferred cut")

        with monkeypatch.context() as fault:
            fault.setattr(cut.plot_state_overlay, "rendering", decline)
            if change_axes:
                cut.axis_dropdown["x"].setCurrentText(options["y"])
            else:
                cut.refresh_plot_data()
            wait_for(lambda: not cut.worker.running)
        assert cut.axis_data is axes and cut.dataGrid is grid and cut.fixed_indep_data is fixed
        assert cut.axis_options == options and cut.picker.slider.isEnabled()
        assert not updates and not cut.plot_retry_required
        current = cut._capture_line_csv(CSVExporter(cut.plot))
        np.testing.assert_array_equal(current.columns[1], prior.columns[1])
        assert current.constants == prior.constants
        cut.refresh_plot_data()
        wait_for(lambda: not cut.worker.running)
        assert updates == [options]


@pytest.mark.parametrize("interruption", ["replace", "swap", "reject"])
def test_interrupted_axis_change_keeps_cut_consistent(tmp_path, monkeypatch, interruption):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=12, show=True, shaped=True) as (window, plot):
        plot.show_hover_pixel_outline(0, 0)
        plot.openSweep("v" if interruption == "swap" else "h")
        cut = window.windows[-1]
        wait_for(lambda: cut.display_synchronized)
        cut.spinBox.setValue(0.)
        original = cut.axis_options
        interrupted = []
        bounds = []

        def interrupt(*args):
            if not interrupted:
                interrupted.append(cut.worker)
                if interruption == "swap":
                    cut.axis_dropdown["x"].setCurrentText(original["x"])
                else:
                    cut.load_data()

        def observe():
            slider = cut.picker.slider
            if slider.isEnabled():
                bounds.append((slider.maximum(), cut.fixed_indep_data.size))

        cut.end_wait.connect(observe)
        if interruption == "reject":
            def reject(*args):
                raise RuntimeError("rejected submission")

            with monkeypatch.context() as fault:
                fault.setattr(cut.threadPool, "start", reject)
                cut.axis_dropdown["x"].setCurrentText(original["y"])
                wait_for(lambda: cut.plot_retry_required)
            cut.refresh_plot_data()
            wait_for(lambda: not cut.worker.running)
        else:
            cut.line.sigPlotChanged.connect(interrupt)
            cut.axis_dropdown["x"].setCurrentText(original["y"])
            wait_for(lambda: interrupted and cut.worker is not interrupted[0] and not cut.worker.running)

        assert bounds and all(maximum < size for maximum, size in bounds)
        capture = cut._capture_line_csv(CSVExporter(cut.plot))
        assert dict(capture.constants)["fixed_parameter"] == cut.fixed_indep == cut.axis_options["y"]
        np.testing.assert_array_equal(capture.columns[1], cut.axis_data["y"])
        cut.update_sweep_line(cut.sweep_id, cut.fixed_indep_data[-1])
        assert cut.fixed_value == cut.fixed_indep_data[-1]


def test_interrupted_cut_notifies_only_after_retry(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=12, show=True, shaped=True) as (window, plot):
        plot.show_hover_pixel_outline(0, 0)
        plot.openSweep("h")
        cut = window.windows[-1]
        wait_for(lambda: cut.display_synchronized)
        cut.spinBox.setValue(0.)
        slider = cut.picker.slider
        slider.setValue(slider.maximum())
        prior = cut._capture_line_csv(CSVExporter(cut.plot))
        marker = plot.sweep_lines[cut.sweep_id]
        previous_grid, options = cut.dataGrid, cut.axis_options
        updates = []
        cut.trace_updated.connect(lambda: updates.append(cut._capture_line_csv(CSVExporter(cut.plot))))

        def interrupt(window):
            raise RuntimeError("interrupted title update")

        with monkeypatch.context() as fault:
            fault.setattr(subplot2d, "update_plot_title", interrupt)
            cut.axis_dropdown["x"].setCurrentText(options["y"])
            wait_for(lambda: cut.plot_retry_required)
        assert cut.dataGrid is previous_grid and cut.axis_options == options
        assert slider.isEnabled() and slider.value() == slider.maximum() > 0
        assert marker.angle == 0 and marker.value() == cut.fixed_value
        restored = cut._capture_line_csv(CSVExporter(cut.plot))
        assert restored.constants == prior.constants
        np.testing.assert_array_equal(restored.columns[1], prior.columns[1])
        assert not updates
        cut.axis_dropdown["x"].setCurrentText(options["y"])
        wait_for(lambda: not cut.worker.running)
        published, = updates
        assert marker.angle == 90 and marker.value() == cut.fixed_value
        assert slider.isEnabled() and slider.value() == 0
        assert dict(published.constants)["fixed_parameter"] == options["x"]
        np.testing.assert_array_equal(published.columns[1], cut.axis_data["y"])


@pytest.mark.parametrize("side", ["h", "v"])
def test_cut_inherits_loaded_region_by_coordinate_name(tmp_path, monkeypatch, side):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=12, show=True, shaped=True) as (window, plot):
        area = subset(plot._viewport_state.full, .24, .76)
        view(plot, area)
        plot._reload_visible_heatmap_data()
        idle(plot)
        assert_source_values(plot)
        plot.z_index = [0, 0]
        plot.openSweep(side)
        cut = window.windows[-1]
        wait_for(lambda: cut.display_synchronized)
        sweep, fixed = ("x", "y") if side == "h" else ("y", "x")
        assert cut.fixed_value == plot.axis_data[fixed][0]
        np.testing.assert_array_equal(cut.axis_data["x"], plot.axis_data[sweep])
        expected = plot.dataGrid[0, :] if side == "h" else plot.dataGrid[:, 0]
        np.testing.assert_array_equal(cut.axis_data["y"], expected)
        assert "Zoomed" in cut.windowTitle()
        assert "Binned" not in cut.windowTitle()
        assert dict(cut._capture_line_csv(CSVExporter(cut.plot)).constants)["cut_grid"] == "Zoomed"
        assert plot.heatmap_downsample_button.isHidden()
        assert plot._heatmap_resolution_report is None
        assert plot.worker.result.heatmap_full_resolution
        assert "aggregated" not in plot.plot_status.message


@pytest.mark.parametrize("zoom", [False, True])
def test_binned_cut_discloses_averaging_in_window_and_csv(tmp_path, monkeypatch, zoom):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=12, show=True, shaped=True) as (window, plot):
        if zoom:
            view(plot, subset(plot._viewport_state.full, .1, .9))
            plot._reload_visible_heatmap_data()
            idle(plot)
        assert plot._heatmap_resolution_report.binned
        assert not plot.heatmap_downsample_button.isHidden()
        plot.z_index = [0, 0]
        plot.openSweep("h")
        cut = window.windows[-1]
        wait_for(lambda: cut.display_synchronized)
        assert "Binned" in cut.windowTitle()
        for transformed in (False, True):
            capture = cut._capture_line_csv(CSVExporter(cut.plot), transformed=transformed)
            assert dict(capture.constants)["cut_grid"] == ("Zoomed, Binned" if zoom else "Binned")


def test_zoomed_cut_overlay_keeps_the_fixed_value_of_its_displayed_row(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=12, show=True, shaped=True) as (window, plot):
        view(plot, subset(plot._viewport_state.full, .24, .76))
        plot._reload_visible_heatmap_data()
        idle(plot)
        plot.show_hover_pixel_outline(0, 0)
        plot.openSweep("h")
        cut = window.windows[-1]
        wait_for(lambda: cut.display_synchronized)
        assert plot.add_preview_trace(cut, axis_plan=None)
        exporter = CSVExporter(plot.plot)
        before = plot._capture_line_csv(exporter)
        assert dict(before.constants)["cut_grid"] == "Zoomed"
        attempts = []
        cut.line.sigPlotChanged.connect(lambda *_: attempts.append(plot._capture_line_csv(exporter)))
        cut.picker.slider.setValue(cut.picker.slider.maximum())
        assert attempts
        for capture in attempts:
            np.testing.assert_array_equal(capture.columns[1], before.columns[1])
            assert capture.constants == before.constants
        after = plot._capture_line_csv(exporter)
        assert dict(after.constants)["fixed_value"] == cut.fixed_value != dict(before.constants)["fixed_value"]
        np.testing.assert_array_equal(after.columns[1], cut.axis_data["y"])
