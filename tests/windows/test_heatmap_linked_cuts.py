"""Range changes must keep the loaded grid, cuts and exports together."""

from weakref import ref

import numpy as np
import pytest
from pyqtgraph.exporters import CSVExporter

from qplot.windows._heatmap_viewport import AxisRanges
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
        wait_for(lambda: cut._qplot_display_synchronized)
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
        wait_for(lambda: cut._qplot_display_synchronized)
        assert "Binned" in cut.windowTitle()
        for transformed in (False, True):
            capture = cut._capture_line_csv(CSVExporter(cut.plot), transformed=transformed)
            assert dict(capture.constants)["cut_grid"] == ("Zoomed, Binned" if zoom else "Binned")
