"""Physical selections and accepted samples across real live plot updates."""

import xml.etree.ElementTree as ET
from contextlib import ExitStack, closing, contextmanager

import numpy as np
import pytest
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot.configuration.config import config
from qplot.windows._heatmap_viewport import AxisRanges
from qplot.windows._widgets.operations import OperationEntry, OperationsState
from qplot.windows.main import MainWindow
from tests._window_lifecycle import close_main_window
from tests.support.windows.native_averaging import click_average
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    configure_temp_qplot,
    csv_rows,
    export_real_plot_csv,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.sql_heatmap import idle, view


@contextmanager
def live_measurement(tmp_path, monkeypatch, points, *, heatmap=True, budget=200):
    configure_temp_qplot(monkeypatch, tmp_path)
    config().update_many({
        "user_preference.default_refresh_rate": 60.,
        "user_preference.confirm_close": False,
        "user_preference.confirm_close_all": False,
    })
    database = tmp_path / "growing.db"
    assert not database.exists()
    initialise_or_create_database_at(str(database), journal_mode="WAL")
    with closing(connect(str(database))) as writer, ExitStack() as run:
        exp = load_or_create_experiment("live", "synthetic", conn=writer)
        measurement = Measurement(exp=exp)
        measurement.register_custom_parameter("gate", label="Gate", unit="mV")
        if heatmap:
            measurement.register_custom_parameter("bias", label="Bias", unit="V")
        measurement.register_custom_parameter(
            "signal", label="Current", unit="nA", setpoints=("bias", "gate") if heatmap else ("gate",),
        )
        saver = run.enter_context(measurement.run(write_in_background=False))
        before = None

        def append(samples, *, finish=False):
            nonlocal before
            if before is not None:
                assert_database_artifacts_unchanged_except_trusted_shm(database, before)
            for x, y in samples:
                if heatmap:
                    saver.add_result(("bias", y), ("gate", x), ("signal", 100 * y + x))
                else:
                    saver.add_result(("gate", x), ("signal", 20 + 3 * x))
            saver.flush_data_to_database(block=True)
            if finish:
                run.close()
            trusted_database_artifact_state(database)
            before = trusted_database_artifact_state(database)

        append(points, finish=not heatmap)
        window = MainWindow()
        try:
            window.startupDatabaseTimer.stop()
            window.monitor.stop()
            window.config.config["runtime_settings"].update(
                max_full_heatmap_points=budget, max_heatmap_grid_cells=budget,
            )
            assert window.load_file(str(database))
            wait_for(lambda: window.run_selection.guid is not None and not window._database_load_active)
            window.openPlot(guid=saver.dataset.guid)
            wait_for(lambda: len(window.windows) == 1)
            plot = window.windows[0]
            if heatmap:
                idle(plot)
            else:
                wait_for(lambda: plot.display_synchronized)
            yield window, plot, append
        finally:
            close_main_window(window)
            assert_database_artifacts_unchanged_except_trusted_shm(database, before)


@pytest.mark.parametrize("direction", [1, -1])
def test_first_zoom_after_completion_covers_final_rows(tmp_path, monkeypatch, direction):
    def raster(rows):
        return [(x, direction * row) for row in rows
                for x in (range(12) if row % 2 == 0 else reversed(range(12)))]

    with live_measurement(tmp_path, monkeypatch, raster(range(12)), budget=36) as (window, plot, append):
        assert plot.monitor.isActive() and not plot.display_synchronized
        assert plot.worker.result.loaded_from_sql_heatmap
        updates = []
        plot.trace_updated.connect(lambda: updates.append(plot.dataGrid.copy()))
        # The descending scan ends part-way through its last row. All three
        # requested columns have still been acquired.
        final = raster([12, 13]) if direction > 0 else raster([12]) + [(x, -13) for x in range(6)]
        append(final, finish=True)
        area = AxisRanges((2.5, 5.5), (3.5, 16.5) if direction > 0 else (-16.5, -3.5))
        view(plot, area)
        plot.vb.sigRangeChangedManually.emit([True, True])
        idle(plot)
        plot.monitor.timeout.emit()
        idle(plot)
        expected_y = sorted(direction * row for row in range(4, 14))
        expected = [[100 * y + x for x in range(3, 6)] for y in expected_y]
        assert plot.display_synchronized and plot.display_uses_direct_sql
        assert not plot.monitor.isActive()
        np.testing.assert_array_equal(updates, [expected])
        np.testing.assert_array_equal(plot.axis_data["y"], expected_y)
        np.testing.assert_array_equal(plot.axis_data["x"], [3, 4, 5])
        sample = plot.heatmap_sample_at(4, direction * 13)
        assert sample is not None and sample[2:] == (4, direction * 13, direction * 1300 + 4)
        target = tmp_path / "terminal.csv"
        assert export_real_plot_csv(monkeypatch, plot, target)
        np.testing.assert_array_equal(
            np.array(csv_rows(target)[1:], dtype=float),
            [(x, y, 100 * y + x) for y in expected_y for x in range(3, 6)],
        )
        plot.show_hover_pixel_outline(*sample[:2])
        plot.openSweep("h")
        wait_for(lambda: len(window.windows) == 2 and window.windows[-1].display_synchronized)
        cut = window.windows[-1]
        np.testing.assert_array_equal(cut.line.getOriginalDataset()[1], direction * 1300 + np.arange(3, 6))


@pytest.mark.parametrize("horizontal", [True, False])
def test_menu_cut_keeps_physical_coordinate_during_descending_growth(tmp_path, monkeypatch, horizontal):
    def raster(rows):
        return [(x, y) if horizontal else (y, x) for y in rows for x in range(5)]

    with live_measurement(tmp_path, monkeypatch, raster([4, 3, 2, 1])) as (window, plot, append):
        view(plot, AxisRanges((-.5, 4.5), (-.5, 4.5)))
        qtw.QApplication.processEvents()
        sample = plot.heatmap_sample_at(*((2, 3) if horizontal else (3, 2)))
        assert sample is not None and sample[-1] == (302 if horizontal else 203)
        plot.show_hover_pixel_outline(*sample[:2])
        plot.vbMenu.popup(QtCore.QPoint(20, 20))
        plot.hide_hover_pixel_outline()
        append(raster([0]), finish=True)
        plot.refresh_plot_data()
        idle(plot)
        assert plot.vbMenu.isVisible()
        plot.vbMenu.hide()
        label = "Horizontal cut" if horizontal else "Vertical cut"
        next(a for a in plot.vbMenu.actions() if a.text() == label).trigger()
        wait_for(lambda: len(window.windows) == 2 and window.windows[-1].display_synchronized)
        cut = window.windows[-1]
        assert cut.fixed_indep == ("bias" if horizontal else "gate")
        assert cut.fixed_value == 3
        expected = 300 + np.arange(5) if horizontal else 100 * np.arange(5) + 3
        np.testing.assert_array_equal(cut.line.getOriginalDataset()[1], expected)
        target = tmp_path / "cut.csv"
        assert export_real_plot_csv(monkeypatch, cut, target)
        headers, *records = csv_rows(target)
        np.testing.assert_array_equal([float(row[1]) for row in records], expected)
        assert all(row[headers.index("fixed_parameter")] == cut.fixed_indep for row in records)
        assert all(float(row[headers.index("fixed_value")]) == 3 for row in records)


@pytest.mark.parametrize("refresh_parent", [False, True], ids=["cut-read", "menu-open"])
def test_pending_cut_declines_a_displaced_bin_centre(tmp_path, monkeypatch, refresh_parent):
    points = [(x, y) for y in range(12) for x in range(12)]
    with live_measurement(tmp_path, monkeypatch, points, budget=36) as (window, plot, append):
        selected = plot.axis_data["y"][2]
        plot.show_hover_pixel_outline(1, 2)
        plot.vbMenu.popup(QtCore.QPoint(20, 20))
        plot.hide_hover_pixel_outline()
        append([(x, y) for y in [12, 13] for x in range(12)], finish=True)
        if refresh_parent:
            plot.refresh_plot_data()
            idle(plot)
            assert selected not in plot.axis_data["y"]
        plot.vbMenu.hide()
        next(a for a in plot.vbMenu.actions() if a.text() == "Horizontal cut").trigger()
        if refresh_parent:
            assert len(window.windows) == 1
            assert "coordinate" in plot.plot_status.message
        else:
            # The cut reads its own data, which could have changed even if
            # the parent still displays exactly the selected centre.
            wait_for(lambda: len(window.windows) == 2 and not window.windows[-1].worker.running)
            cut = window.windows[-1]
            assert cut.fixed_value == selected
            assert not cut.display_synchronized
            assert cut.plot_retry_required
            assert "coordinate" in cut.plot_status.message
            assert not plot.sweep_lines


@pytest.mark.parametrize("failure", [False, True], ids=["cancel", "error"])
def test_interrupted_axis_labels_restore_accepted_display_and_exports(tmp_path, monkeypatch, failure):
    points = [(x, 0) for x in range(8)]
    with live_measurement(tmp_path, monkeypatch, points, heatmap=False) as (_, plot, _append):
        axis = plot.plot.getAxis("left")
        assert axis.labelUnits == "nA"
        previous = 20 + 3 * np.arange(8)
        plot.oper_widget.restore_state(OperationsState((OperationEntry("line_derivative", None),), 1))
        set_label = plot.plot.setLabel
        interrupted = []
        refusals = []

        def after_label(*args, **kwargs):
            if interrupted and kwargs.get("axis") == "left" and axis.labelUnits == requested_units:
                # Restoring accepted units can itself trigger nested export.
                try:
                    plot.require_stable_display()
                except ValueError as error:
                    refusals.append(str(error))
            result = set_label(*args, **kwargs)
            if kwargs.get("axis") == "left" and axis.labelUnits == requested_units:
                interrupted.append(plot.worker)
                # Re-entrant callbacks can fire while the old curve and
                # prospective labels coexist, before rollback starts.
                for capture in (plot._plot_svg_bytes, lambda: plot._plot_image_at_size(QtCore.QSize(800, 600))):
                    try:
                        capture()
                    except ValueError as error:
                        refusals.append(str(error))
                if failure:
                    raise RuntimeError("injected label failure")
                plot.worker.cancel()
            return result

        slope = np.full(8, 3.)
        for name, label, units, requested_units, accepted, retry in (
            ("current", "Current", "nA", "nA/mV", previous, slope),
            ("derivative", "d(Current)/d(Gate)", "nA/mV", "nA", slope, previous),
        ):
            interrupted.clear()
            refusals.clear()
            with monkeypatch.context() as fault:
                fault.setattr(plot.plot, "setLabel", after_label)
                plot.refresh_plot_data()
                wait_for(lambda: interrupted and not plot.worker.running)
            assert len(refusals) == 3 and all("finish drawing" in reason for reason in refusals)
            assert plot.plot_retry_required is failure
            assert plot.plot_update_failed
            if not failure:
                assert "cancelled" in plot.plot_status.message
            np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], accepted)
            assert plot.display_param.unit == units
            assert (axis.labelText, axis.labelUnits) == (label, units)
            assert f"({units})" in axis.label.toPlainText()
            svg = ET.fromstring(plot._plot_svg_bytes())
            text = "".join("".join(node.itertext()) for node in svg.iter("{http://www.w3.org/2000/svg}text"))
            assert label in text and f"({units})" in text and f"({requested_units})" not in text
            assert plot._plot_image_at_size(QtCore.QSize(800, 600)).save(str(tmp_path / f"{name}.png"))
            target = tmp_path / f"{name}.csv"
            assert export_real_plot_csv(monkeypatch, plot, target)
            np.testing.assert_array_equal(np.array(csv_rows(target)[1:], dtype=float)[:, 1], accepted)
            plot.refresh_plot_data()
            wait_for(lambda: plot.display_synchronized and not plot.worker.running)
            assert not plot.plot_update_failed
            assert axis.labelUnits == plot.display_param.unit == requested_units
            np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], retry)
            plot.oper_widget.restore_state(OperationsState((), 0))


def test_cancel_from_average_source_restores_the_generated_curve(tmp_path, monkeypatch):
    with live_measurement(tmp_path, monkeypatch, [(x, 0) for x in range(8)], heatmap=False) as (_, plot, _):
        click_average(plot)
        seen = []

        def mean():
            plot.require_stable_display()
            count, curve = next(iter(plot.plot.avgCurves.values()))
            assert count == 1 and curve.isVisible()
            return curve.getOriginalDataset()[1].copy()

        def cancel(*args):
            if not seen:
                seen.append(None)
                plot.cancel_plot_refresh()
                seen.append(mean())

        plot.oper_widget.restore_state(OperationsState((OperationEntry("line_derivative", None),), 1))
        plot.line.sigPlotChanged.connect(cancel)
        plot.refresh_plot_data()
        wait_for(lambda: seen and not plot.worker.running)
        for actual in (seen[1], mean()):
            np.testing.assert_array_equal(actual, 20 + 3 * np.arange(8))


def test_cancel_reduced_map_preserves_resolution_warning(tmp_path, monkeypatch):
    points = [(x, y) for y in range(12) for x in range(12)]
    with live_measurement(tmp_path, monkeypatch, points, heatmap=True, budget=36) as (_, plot, append):
        warning = plot.heatmap_downsample_button
        assert warning.isVisible()
        previous = plot.dataGrid.copy()
        assert previous.shape == (6, 6)
        append([(x, y) for y in (12, 13) for x in range(12)], finish=True)
        seen = []

        def cancel(*args):
            if not seen:
                seen.append(None)
                plot.cancel_plot_refresh()
                seen.append(warning.isVisible())

        plot.image.sigImageChanged.connect(cancel)
        plot.refresh_plot_data()
        wait_for(lambda: seen and not plot.worker.running)
        np.testing.assert_array_equal(plot.image.image, previous)
        assert seen[1] and warning.isVisible()
