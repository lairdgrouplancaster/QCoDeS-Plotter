"""Do not paint distinct integer measurements as identical float coordinates."""

import csv
from contextlib import closing

import numpy as np
import pytest
from pyqtgraph.exporters import CSVExporter
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot.windows._native_transforms import NativePlotDataItem
from qplot.windows._plot1d_snap import _line_snap_data
from tests.support.windows.export_tasks import export_window as export_window
from tests.support.windows.native_integer_transforms import (
    integer_plots as _integer_plots_fixture,
)
from tests.support.windows.native_transform_labels import click_control
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)

integer_plots = _integer_plots_fixture


def test_numeric_integer_readings_trigger_display_guard_and_export_exactly(tmp_path, export_window):
    window, errors = export_window
    source = tmp_path / "counts.db"
    initialise_or_create_database_at(str(source), journal_mode="WAL")
    counts = [2**60 + index for index in range(4)]
    with closing(connect(str(source))) as writer:
        experiment = load_or_create_experiment("integer counts", "test", conn=writer)
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("x")
        measurement.register_custom_parameter("signal", setpoints=("x",))
        with measurement.run(write_in_background=False) as saver:
            saver.add_result(("x", np.arange(4)), ("signal", np.array(counts, dtype=np.int64)))
        guid = saver.dataset.guid
        before = trusted_database_artifact_state(source)
        try:
            assert window.load_file(str(source))
            wait_for(lambda: not window._database_load_active and window._selected_run_guid == guid)
            window.openPlot(guid=guid, show=True)
            wait_for(lambda: len(window.windows) == 1)
            plot = window.windows[0]
            wait_for(lambda: hasattr(plot, "axis_data") and not plot.worker.running)
            plot.monitor.stop()
            assert not errors
            assert plot.line.getData()[0].size == 0
            assert "display precision" in plot.plot_state_overlay.detail_label.text()
            target = tmp_path / "original.csv"
            assert plot._write_line_csv_stage(str(target), CSVExporter(plot.plot))
            with target.open(newline="") as stream:
                assert [row[1] for row in list(csv.reader(stream))[1:]] == list(map(str, counts))
            click_control(plot, "subtractMeanCheck")
            np.testing.assert_array_equal(plot.line.getData()[1], [-1.5, -.5, .5, 1.5])
        finally:
            assert_database_artifacts_unchanged_except_trusted_shm(source, before)


@pytest.mark.parametrize("axis", ["x", "y"])
def test_native_line_rejects_collapsing_render_coordinates(axis):
    exact = np.array([2**63 + index for index in range(4)], dtype=np.uint64)
    ordinary = np.arange(4.)
    x, y = (exact, ordinary) if axis == "x" else (ordinary, exact)
    line = NativePlotDataItem(x=x, y=y)
    assert line.getData()[0].size == 0
    assert "display precision" in line._qplot_precision_error
    assert _line_snap_data(line) is None
    for actual, original in zip(line.getOriginalDataset(), (x, y), strict=True):
        np.testing.assert_array_equal(actual, original)
    if axis == "x":
        line.setSubtractMeanMode(True)
        assert line.getData()[0].size == 0
    line.setFftMode(True) if axis == "x" else line.setSubtractMeanMode(True)
    assert line.getData()[0].size > 0
    assert line._qplot_precision_error is None
    assert _line_snap_data(line) is not None
    if axis == "y":
        np.testing.assert_array_equal(line.getData()[1], [-1.5, -.5, .5, 1.5])


def test_mean_subtraction_cannot_rescue_collapsed_integer_x_with_boolean_y():
    line = NativePlotDataItem(
        x=np.array([2**63, 2**63 + 1, 2**63 + 2], dtype=np.uint64),
        y=np.array([False, True, False]), subtractMeanMode=True,
    )
    assert line.getData()[0].size == 0
    assert "display precision" in line._qplot_precision_error


@pytest.mark.parametrize("values", [np.array([1, 2, 3], dtype=np.int64),
                                    np.array([2**63, 2**63 + 4096, 2**63 + 8192], dtype=np.uint64),
                                    np.full(3, 2**63 + 1, dtype=np.uint64)])
def test_distinguishable_or_constant_integer_lines_still_render(values):
    line = NativePlotDataItem(x=np.arange(3.), y=values)
    np.testing.assert_array_equal(line.getData()[1], values)
    assert getattr(line, "_qplot_precision_error", None) is None


@pytest.mark.parametrize("integer_plots", [("adjacent_uint_y", False)], indirect=True)
def test_real_integer_line_precision_message_recovery_and_raw_export(integer_plots, tmp_path):
    _window, (plot, _source), x, y, _slopes = integer_plots
    assert plot.line.getData()[0].size == 0
    assert "display precision" in plot.plot_state_overlay.detail_label.text()
    assert plot.plot_state_overlay.frame.isVisible()
    target = tmp_path / "original.csv"
    assert plot._write_line_csv_stage(str(target), CSVExporter(plot.plot))
    with target.open(newline="") as stream:
        rows = list(csv.reader(stream))[1:]
    assert [int(row[1]) for row in rows] == list(map(int, y))
    click_control(plot, "subtractMeanCheck")
    np.testing.assert_array_equal(plot.line.getData()[0], x)
    np.testing.assert_array_equal(plot.line.getData()[1], [1.5, .5, -.5, -1.5])
    assert not plot.plot_state_overlay.frame.isVisible()
    click_control(plot, "subtractMeanCheck")
    assert plot.line.getData()[0].size == 0
    assert plot.plot_state_overlay.frame.isVisible()


@pytest.mark.parametrize("integer_plots", [("adjacent_uint_y", False)], indirect=True)
def test_precision_overlay_tracks_secondary_visibility_and_removal(integer_plots):
    from tests.support.windows.merged_trace_metadata import merge

    window, (plot, source), x, _y, _slopes = integer_plots
    # Keep a representable primary and an exact, rejected secondary trace.
    plot.line.setData(x=x, y=np.arange(len(x), dtype=float))
    key, secondary = merge(window, plot, source, x_axis="Top", y_axis="Right")
    assert plot.plot_state_overlay.frame.isVisible()
    style = plot._trace_styles[key]
    style.visible = False
    plot._apply_trace_style(key, secondary)
    assert not plot.plot_state_overlay.frame.isVisible()
    style.visible = True
    plot._apply_trace_style(key, secondary)
    assert plot.plot_state_overlay.frame.isVisible()
    plot.remove_line(plot._trace_display_label(key, secondary), key)
    assert not plot.plot_state_overlay.frame.isVisible()


@pytest.mark.parametrize("integer_plots", [("adjacent_uint_y", False)], indirect=True)
def test_precision_recovery_preserves_newer_unrelated_error(integer_plots):
    (plot, _) = integer_plots[1]
    plot.show_plot_state("Source read failed", "A newer error", kind="error")
    plot.line.setVisible(False)
    plot._update_native_precision_status()
    assert plot.plot_state_overlay.frame.isVisible()
    assert plot.plot_state_overlay.title_label.text() == "Source read failed"
