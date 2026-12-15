"""A live overview is provisional until its matching zoom commits."""

import sys
from contextlib import ExitStack, closing

import numpy as np
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot.windows._heatmap_viewport import AxisRanges
from qplot.windows.main import MainWindow
from tests._window_lifecycle import close_main_window
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    configure_temp_qplot,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.sql_heatmap import idle, view


def test_final_append_between_overview_and_zoom_refreshes_bounds_and_samples(tmp_path, monkeypatch):
    configure_temp_qplot(monkeypatch, tmp_path)
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: errors.append(args))
    database = tmp_path / "growing.db"
    assert not database.exists()
    initialise_or_create_database_at(str(database), journal_mode="WAL")
    with closing(connect(str(database))) as writer, ExitStack() as run:
        exp = load_or_create_experiment("viewport", "synthetic", conn=writer)
        measurement = Measurement(exp=exp)
        measurement.register_custom_parameter("slow")
        measurement.register_custom_parameter("fast")
        measurement.register_custom_parameter("signal", setpoints=("slow", "fast"))
        saver = run.enter_context(measurement.run(write_in_background=False))

        def append(start, stop):
            for y in range(start, stop):
                for x in range(12):
                    saver.add_result(("slow", y), ("fast", x), ("signal", 100 * y + x))
            saver.flush_data_to_database(block=True)

        append(0, 12)
        before = trusted_database_artifact_state(database)
        window = MainWindow()
        try:
            window.startupDatabaseTimer.stop()
            window.monitor.stop()
            window.config.config["user_preference"].update(confirm_close=False, confirm_close_all=False)
            window.config.config["runtime_settings"].update(max_full_heatmap_points=36, max_heatmap_grid_cells=36)
            assert window.load_file(str(database))
            wait_for(lambda: not window._database_load_active and window._selected_run_guid is not None)
            window.openPlot(guid=saver.dataset.guid, show=False)
            wait_for(lambda: len(window.windows) == 1)
            plot = window.windows[0]
            plot.monitor.stop()
            monkeypatch.setattr(plot, "monitorIntervalChanged", lambda _interval: None)
            idle(plot)
            view(plot, AxisRanges((2.5, 5.5), (3.5, 16.5)))
            plot._reload_visible_heatmap_data()
            idle(plot)
            assert plot._viewport_state.full.y == (0., 11.)
            assert plot.dataGrid.shape == (8, 3)

            # Finish the real writer after the first read, before qPlot can
            # issue its detail query. No sleeps or concurrent timer required.
            publish = plot.refreshPlot
            baselines = []
            committed = []
            complete = plot._complete_plot_publication

            def finish_run(finished, worker):
                if not baselines:
                    assert finished and not worker.result.dataset_completed
                    assert worker.result.heatmap_axis_ranges is None
                    assert_database_artifacts_unchanged_except_trusted_shm(database, before)
                    append(12, 14)
                    run.close()
                    baselines.append(trusted_database_artifact_state(database))
                publish(finished, worker=worker)

            def observe(worker):
                complete(worker)
                committed.append(plot.dataGrid.shape)

            monkeypatch.setattr(plot, "refreshPlot", finish_run)
            monkeypatch.setattr(plot, "_complete_plot_publication", observe)
            plot.refreshWindow()
            idle(plot)
            assert baselines and not errors
            assert committed == [(10, 3)]
            np.testing.assert_array_equal(plot.dataGrid, 100 * np.arange(4, 14)[:, None] + np.arange(3, 6))
            assert plot._viewport_state.full.y == (0., 13.)
            assert plot._viewport_state.full_view.y[1] > 13.
            assert not plot._refresh_monitor_required()
            plot._zoom_large_heatmap_to_all()
            idle(plot)
            assert plot._viewport_state.displayed is None
            assert plot._viewport_state.full.y == (0., 13.)
        finally:
            close_main_window(window)
        assert not errors
        assert_database_artifacts_unchanged_except_trusted_shm(database, baselines[0])
