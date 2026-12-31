"""Real heatmap warnings follow committed images, failures and source lifetime."""

import gc
import weakref

import pytest
from PyQt6 import QtWidgets as qtw

from qplot.tools.heatmap_resolution import (
    HEATMAP_GRID_CELLS_KEY,
    resolution_details,
    resolution_summary,
)
from tests.support.windows.sql_heatmap import (
    idle,
    reject_next_source_observation,
    sql_heatmap,
    subset,
    view,
)


def test_single_bin_preserves_both_extents_across_automatic_reload(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=1, show=True) as (_window, plot):
        assert plot.heatmap_resolution_report.aggregated_rows == 35
        assert plot._viewport_state.displayed is None
        # The five bias values span -0.6 to 0.6 and the seven gates -1 to 1.
        # The single cell includes half a source step at each end.
        for axis in ("x", "y"):
            radius = 0.75 if plot.axis_param[axis].name == "bias" else 7 / 6
            geometry = getattr(plot.heatmap_geometry, axis)
            assert geometry.centres == pytest.approx((0.,))
            assert geometry.edges == pytest.approx((-radius, radius))
            assert getattr(plot._viewport_state.full_view, axis) == pytest.approx(geometry.edges)
        plot._zoom_large_heatmap_to_all()
        idle(plot)
        assert plot.heatmap_resolution_report.aggregated_rows == 35


@pytest.mark.parametrize("grid_cells, expected", [(4, HEATMAP_GRID_CELLS_KEY), (1000, None)])
def test_published_report_identifies_the_adjustable_limit(tmp_path, monkeypatch, grid_cells, expected):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=grid_cells) as (_window, plot):
        report = plot.heatmap_resolution_report
        if expected is None:
            # A grouped query with 35 distinct cells still preserves all 35 readings.
            assert plot.dataGrid.size == 35
            assert report is None
        else:
            assert report.limiting_preference == expected
            assert "display grid is limited to 4 cells" in resolution_summary(report)


def test_hidden_source_releases_completed_publication_snapshot(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=4) as (_window, plot):
        assert "_heatmap_resolution_ui" not in plot.__dict__
        owner = plot._publication_owner()
        original = owner.begin
        publications = []

        def begin(*args, **kwargs):
            publication = original(*args, **kwargs)
            publications.append(weakref.ref(publication))
            return publication

        monkeypatch.setattr(owner, "begin", begin)
        assert plot.load_data(force_sql_heatmap=True)
        idle(plot)
        gc.collect()
        # The committed report must not retain the worker and rollback arrays,
        # even when no warning widget or preview ever observes that report.
        assert publications
        assert all(reference() is None for reference in publications)
        assert plot.heatmap_resolution_report is not None


@pytest.mark.parametrize("failure_stage", ["_render_heatmap", "_complete_plot_publication"])
def test_failed_render_hides_report_and_open_dialog_then_retry_publishes(tmp_path, monkeypatch, failure_stage):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=4, show=True) as (_window, plot):
        old = plot.heatmap_resolution_report
        assert old is not None
        assert old.displayed.cells == plot.dataGrid.size
        ui = plot.__dict__["_heatmap_resolution_ui"]
        dialog = ui.new_dialog()
        dialog.show()
        original = getattr(plot, failure_stage)
        before_commit = []

        def fail(*args):
            original(*args)
            before_commit.append(plot.heatmap_resolution_report)
            raise RuntimeError("Injected resolution publication failure")

        zoom = subset(plot._viewport_state.full, .2, .8)
        view(plot, zoom)
        try:
            with monkeypatch.context() as fault:
                fault.setattr(plot, failure_stage, fail)
                plot._reload_visible_heatmap_data()
                idle(plot)
            assert before_commit == [old]
            assert plot._heatmap_geometry() is None
            assert plot.heatmap_resolution_report is None
            assert plot.heatmap_downsample_button.isHidden()
            assert not dialog.isVisible()

            plot.refresh_plot_data()
            idle(plot)
            report = plot.heatmap_resolution_report
            assert report is not None
            assert report is not old
            assert plot._heatmap_geometry() is not None
            assert not plot.heatmap_downsample_button.isHidden()
            assert report.displayed.cells == plot.dataGrid.size
            assert report.x_range == zoom.x
            assert report.y_range == zoom.y
        finally:
            dialog.deleteLater()


def test_newer_nested_publication_owns_report_and_preview(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=4, show=True) as (_window, plot):
        older_report = plot.heatmap_resolution_report
        original = plot._complete_plot_publication
        replaced = []
        previews = []

        def replace(worker):
            original(worker)
            if replaced:
                return
            replaced.append(worker)
            plot.config.config["runtime_settings"]["max_heatmap_grid_cells"] = 9
            view(plot, plot._viewport_state.full)
            assert plot.load_data(wait_on_thread=True, force_sql_heatmap=True)

        monkeypatch.setattr(plot, "_complete_plot_publication", replace)
        monkeypatch.setattr(_window, "publish_displayed_plot_preview",
                            lambda key, param, result: previews.append(plot.heatmap_resolution_report))
        view(plot, subset(plot._viewport_state.full, .2, .8))
        plot._reload_visible_heatmap_data()
        idle(plot)
        report = plot.heatmap_resolution_report
        assert report is not None
        assert report.displayed.cells == plot.dataGrid.size
        assert report.displayed.cells > older_report.displayed.cells
        assert previews == [report]
        assert not plot.heatmap_downsample_button.isHidden()


def test_open_report_updates_on_commit_and_closes_for_full_resolution(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=4, show=True) as (_window, plot):
        ui = plot.__dict__["_heatmap_resolution_ui"]
        dialog = ui.new_dialog()
        dialog.show()
        summary = dialog.findChild(qtw.QLabel, "heatmapResolutionSummary")
        details = dialog.findChild(qtw.QPlainTextEdit, "heatmapResolutionDetails")
        dialog.findChild(qtw.QToolButton, "heatmapResolutionDetailsButton").click()
        width = dialog.width()
        try:
            plot.config.config["runtime_settings"]["max_heatmap_grid_cells"] = 9
            assert plot.load_data(force_sql_heatmap=True)
            idle(plot)
            report = plot.heatmap_resolution_report
            assert dialog.isVisible()
            assert summary.text() == resolution_summary(report)
            assert details.toPlainText() == resolution_details(report)
            assert details.isVisible()
            assert dialog.width() == width

            plot.config.config["runtime_settings"]["max_heatmap_grid_cells"] = 100
            plot.config.config["runtime_settings"]["max_full_heatmap_points"] = 100
            assert plot.load_data()
            idle(plot)
            assert plot.heatmap_resolution_report is None
            assert plot.heatmap_downsample_button.isHidden()
            assert not dialog.isVisible()
        finally:
            dialog.deleteLater()


def test_source_rejection_during_completion_clears_warning(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, grid_cells=4, show=True) as (_window, plot):
        assert plot.heatmap_resolution_report is not None
        original = plot._complete_plot_publication
        rejected = []
        plot.database_replaced.disconnect()
        plot.database_replaced.connect(rejected.append)

        def reject(worker):
            original(worker)
            reject_next_source_observation(monkeypatch)

        monkeypatch.setattr(plot, "_complete_plot_publication", reject)
        assert plot.load_data(force_sql_heatmap=True)
        idle(plot)
        assert rejected == [plot._dataset_key.database_path]
        assert plot.heatmap_resolution_report is None
        assert plot.heatmap_downsample_button.isHidden()


def test_cached_sparse_heatmap_zoom_recovers_original_readings(tmp_path, monkeypatch, qapplication):
    import numpy as np

    from qplot.windows._heatmap_viewport import AxisRanges
    from tests.support.windows.numeric_sample_preservation import array_plot
    from tests.support.windows.plot_integration import wait_for

    diagonal = np.arange(2000, dtype=float)
    records = [{"x": diagonal, "slow": diagonal, "signal": diagonal}]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_window, plot):
        assert not plot.worker.result.loaded_from_sql_heatmap
        assert plot.dataGrid.shape == (500, 500)
        assert plot.dataGrid[0, 0] == 1.5
        for _ in range(2):
            view(plot, AxisRanges((0., 3.), (0., 3.)))
            plot.vb.sigRangeChangedManually.emit([True, True])
            wait_for(lambda: plot.dataGrid.shape == (4, 4))
            idle(plot)
            np.testing.assert_array_equal(plot.dataGrid.diagonal(), [0, 1, 2, 3])
            assert plot.heatmap_downsample_button.isHidden()
            plot.vb.autoRange_triggered.emit()
            wait_for(lambda: plot.dataGrid.shape == (500, 500))
            idle(plot)
            assert plot.dataGrid[0, 0] == 1.5
