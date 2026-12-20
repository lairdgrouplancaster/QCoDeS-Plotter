"""Compare complex slices, cut cursors and exported projections with the acquisition."""

import csv
import io
from itertools import product

import numpy as np
import pytest
from PyQt6 import QtCore, QtWidgets
from pyqtgraph.exporters import CSVExporter
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)

from qplot.datahandling.complex_data import COMPLEX_ND_KEY
from qplot.windows._refresh_interval import DEFAULT_REFRESH_RATE_KEY
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.svg_export_integration import select_exporter

DELAYS = (-2., 1., 6.)
BIASES = (-3., 4.)
FIELDS = (5., 8.)


def write_volume(path, precisions, reverse, *, missing=None, revisit=None):
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    experiment = load_or_create_experiment("complex volume", "synthetic")
    expected = {}
    records = []
    try:
        measurement = Measurement(exp=experiment)
        for name, unit in (("field", "T"), ("bias", "V"), ("delay", "s")):
            measurement.register_custom_parameter(name, unit=unit, paramtype="array" if precisions else "numeric")
        measurement.register_custom_parameter("signal", unit="A", paramtype="array" if precisions else "complex",
                                              setpoints=("field", "bias", "delay"))
        with measurement.run(write_in_background=False, in_memory_cache=False) as saver:
            for field, bias in product(FIELDS, reversed(BIASES) if reverse else BIASES):
                delays = np.array(DELAYS[::-1] if bias < 0 else DELAYS)
                values = (10 * field + bias - 2 * delays) + 1j * (3 * bias - field + delays)
                if bias == BIASES[1]:
                    # Both components differ from their binary32 rounding at this cell.
                    values[-1] += (1 - 1j) * 2.**-28
                if missing is not None and missing[:2] == (field, bias):
                    kept = delays != missing[2]
                    delays, values = delays[kept], values[kept]
                if precisions:
                    values = values.astype(precisions[BIASES.index(bias)])
                    saver.add_result(("field", np.full(delays.size, field)), ("bias", np.full(delays.size, bias)),
                                     ("delay", delays), ("signal", values))
                    records.append(values)
                else:
                    for delay, value in zip(delays, values, strict=True):
                        saver.add_result(("field", field), ("bias", bias), ("delay", delay), ("signal", value))
                expected.update(((field, bias, d), v) for d, v in zip(delays, values, strict=True))
            if revisit is not None:
                field, bias, delay, value = revisit
                for reading in (value, complex(np.nan, np.nan)):
                    saver.add_result(("field", field), ("bias", bias), ("delay", delay), ("signal", reading))
        dataset = saver.dataset
        try:
            if records:
                blobs = dataset.conn.execute(f'SELECT CAST(signal AS BLOB) FROM "{dataset.table_name}" ORDER BY id')
                for (blob,), record in zip(blobs, records, strict=True):
                    stored = np.load(io.BytesIO(blob), allow_pickle=False)
                    np.testing.assert_array_equal(stored, record, strict=True)
            return dataset.guid, expected
        finally:
            dataset.conn.close()
    finally:
        experiment.conn.close()


def hover(plot, x, y):
    plot.mouseMoved(plot.vb.mapViewToScene(QtCore.QPointF(x, y)))


@pytest.mark.parametrize("close_source", [False, True], ids=["visible-volume", "retained-volume"])
def test_projection_change_updates_live_cut_but_preserves_frozen_snapshot(main, tmp_path, close_source):
    path = tmp_path / "projection.db"
    guid, readings = write_volume(path, ("complex64", "complex128"), True)
    protected = trusted_database_artifact_state(path)
    window, errors = main
    window.config.update(COMPLEX_ND_KEY, "real")
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and window.run_selection.guid == guid)
    window.plotRunButton.click()
    wait_for(lambda: len(window.windows) == 1 and window.windows[0]._qplot_display_synchronized)
    volume = window.windows[0]
    volume.freeze_slice()
    wait_for(lambda: len(window.windows) == 2 and window.windows[-1]._qplot_display_synchronized)
    frozen = window.windows[-1]
    for frozen_buffer, live_buffer in (
        (frozen.complex_samples.values, volume.complex_samples.values),
        (frozen.complex_samples.grid_indices, volume.complex_samples.grid_indices),
        *zip(frozen.complex_samples.coordinates, volume.complex_samples.coordinates, strict=True),
    ):
        np.testing.assert_array_equal(frozen_buffer, live_buffer)
        assert not np.shares_memory(frozen_buffer, live_buffer)
    volume.show_hover_pixel_outline(1, 1)
    volume.openSweep("h")
    wait_for(lambda: len(window.windows) == 3 and window.windows[-1]._qplot_display_synchronized)
    cut = window.windows[-1]
    recorded = np.array([readings[FIELDS[0], BIASES[1], delay] for delay in DELAYS])
    np.testing.assert_array_equal(cut.axis_data["y"], recorded.real)
    if close_source:
        volume.close()
        wait_for(lambda: volume not in window.windows)
    window.config.update(COMPLEX_ND_KEY, "phase")
    window.apply_current_settings()
    wait_for(lambda: all(not plot._refresh_controller().busy for plot in (volume, cut, frozen)))
    assert not errors
    assert cut.display_param.unit == "°"
    np.testing.assert_allclose(cut.line.getOriginalDataset()[1], np.angle(recorded, deg=True))
    np.testing.assert_array_equal(cut.complex_samples.values, recorded)
    np.testing.assert_array_equal(frozen.dataGrid[1], recorded.real)
    assert frozen.display_param.unit == "A"
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


@pytest.mark.parametrize("stage", ["create_worker", "submit_worker"])
def test_failed_projection_keeps_colour_range_and_cuts_on_displayed_component(main, tmp_path, monkeypatch, stage):
    path = tmp_path / "projection.db"
    guid, readings = write_volume(path, None, False)
    protected = trusted_database_artifact_state(path)
    window, errors = main
    window.config.update(COMPLEX_ND_KEY, "real")
    # apply_current_settings restores every plot's interval from the
    # configuration. A failed submission leaves the display unsynchronised, so
    # a positive interval would retry the projection while the cut loads.
    window.config.update(DEFAULT_REFRESH_RATE_KEY, 0)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    window.openPlot(guid)
    wait_for(lambda: window.windows and window.windows[0]._range_complete)
    volume = window.windows[0]
    volume.show_hover_pixel_outline(1, 1)
    recorded = np.array([readings[FIELDS[0], BIASES[1], delay] for delay in DELAYS])
    all_values = np.array(list(readings.values()))

    def fail(_request):
        raise RuntimeError("injected projection startup failure")

    with monkeypatch.context() as fault:
        fault.setattr(volume._refresh_controller().host, stage, fail)
        window.config.update(COMPLEX_ND_KEY, "imag")
        window.apply_current_settings()
    assert volume.plot_state_overlay.title_label.text() == "Plot could not start"
    assert volume.spinBox.value() == 0. and not volume.monitor.isActive()
    np.testing.assert_array_equal(volume.dataGrid[1], recorded.real)
    volume.autoscale_color()
    wait_for(lambda: volume._range_complete)
    assert tuple(volume.bar.levels()) == (all_values.real.min(), all_values.real.max())
    volume.openSweep("h")
    wait_for(lambda: len(window.windows) == 2 and window.windows[-1]._qplot_display_synchronized)
    cut = window.windows[-1]
    np.testing.assert_array_equal(cut.line.getOriginalDataset()[1], recorded.real)

    volume.refresh_plot_data()
    wait_for(lambda: volume._range_complete and not any(
        plot._refresh_controller().busy for plot in (volume, cut)))
    assert tuple(volume.bar.levels()) == (all_values.imag.min(), all_values.imag.max())
    np.testing.assert_array_equal(volume.dataGrid[1], recorded.imag)
    np.testing.assert_array_equal(cut.line.getOriginalDataset()[1], recorded.imag)
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


def cursor_value(plot, role):
    return complex(plot.pos_labels[role].text().replace(" ", "").replace("−", "-").replace("i", "j"))


def check_planes(plot, expected, mode):
    assert (plot.axis_param["x"].name, plot.axis_param["y"].name, plot._depth_name()) == ("delay", "bias", "field")
    for index, field in enumerate(FIELDS):
        plot.select_slice(index)
        wait_for(lambda field=field: plot._qplot_display_synchronized and plot.slice_frame.depth == field)
        np.testing.assert_array_equal(plot.axis_data["x"], DELAYS)
        np.testing.assert_array_equal(plot.axis_data["y"], BIASES)
        plane = np.array([[expected[field, bias, delay] for delay in DELAYS] for bias in BIASES])
        np.testing.assert_array_equal(plot.dataGrid, getattr(plane, mode))


def check_csv(cut, target, guid, coordinates, projected, monkeypatch):
    dialog = select_exporter(cut, CSVExporter)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(target), ""))
    dialog.ui.exportBtn.click()
    wait_for(lambda: target.exists() and not cut._export_tasks)
    dialog.close()
    with target.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    x_column, y_column = tuple(rows[0])[:2]
    assert {row["run_guid"] for row in rows} == {guid}
    np.testing.assert_array_equal([float(row[x_column]) for row in rows], coordinates)
    np.testing.assert_array_equal([float(row[y_column]) for row in rows], projected)


@pytest.mark.parametrize(("precisions", "reverse"), [
    (("complex64", "complex128"), False),
    (("complex64", "complex128"), True),
    (("complex64", "complex64"), False),
    (("complex128", "complex128"), False),
    (None, False),
], ids=["64-128", "128-64", "64-64", "128-128", "scalar"])
@pytest.mark.parametrize(("mode", "cut_action"), [("imag", "Horizontal cut"), ("real", "Vertical cut")])
def test_complex_volume_projection_cursor_and_export(main, tmp_path, monkeypatch, precisions, reverse, mode, cut_action):
    path = tmp_path / "acquisition.db"
    guid, expected = write_volume(path, precisions, reverse)
    window, errors = main
    window.config.update(COMPLEX_ND_KEY, mode)
    window.show()
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and window.run_selection.guid == guid)
    window.plotRunButton.click()
    wait_for(lambda: len(window.windows) == 1)
    plot = window.windows[0]
    wait_for(lambda: plot._qplot_display_synchronized or errors)
    assert not errors
    check_planes(plot, expected, mode)

    # Both the parent and child cursors should identify the acquired sample.
    field, bias, delay = FIELDS[-1], BIASES[1], DELAYS[1]
    value = expected[field, bias, delay]
    hover(plot, delay, bias)
    assert tuple(float(plot.pos_labels[role].text()) for role in ("x", "y", "depth")) == (delay, bias, field)
    assert cursor_value(plot, "z") == value
    next(action for action in plot.vbMenu.actions() if action.text() == cut_action).trigger()
    wait_for(lambda: len(window.windows) == 2 and window.windows[-1]._qplot_display_synchronized)
    cut = window.windows[-1]
    horizontal = cut_action == "Horizontal cut"
    coordinates = DELAYS if horizontal else BIASES
    values = [expected[field, bias, x] if horizontal else expected[field, x, delay] for x in coordinates]
    projected = getattr(np.asarray(values), mode)
    assert cut.axis_param["x"].name == ("delay" if horizontal else "bias")
    x_data, y_data = cut.line.getData()
    np.testing.assert_array_equal(x_data, coordinates)
    np.testing.assert_array_equal(y_data, projected)
    cut.force_all_axes_autoscale()
    coordinate = delay if horizontal else bias
    hover(cut, coordinate, getattr(value, mode))
    assert float(cut.pos_labels["x"].text()) == coordinate
    shown = cursor_value(cut, "y")

    check_csv(cut, tmp_path / "cut.csv", guid, coordinates, projected, monkeypatch)
    assert shown == value


@pytest.mark.parametrize("swapped", [False, True], ids=["original-axes", "swapped-axes"])
@pytest.mark.parametrize("horizontal", [False, True], ids=["vertical", "horizontal"])
def test_frozen_complex_cut_cursor_identifies_only_acquired_cells(main, tmp_path, swapped, horizontal):
    field, bias, delay = FIELDS[0], BIASES[1], DELAYS[1]
    path = tmp_path / "incomplete.db"
    guid, expected = write_volume(path, ("complex64", "complex128"), True, missing=(field, bias, delay))
    window, errors = main
    window.config.update(COMPLEX_ND_KEY, "imag")
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and window.run_selection.guid == guid)
    window.plotRunButton.click()
    wait_for(lambda: len(window.windows) == 1 and window.windows[0]._qplot_display_synchronized)
    live = window.windows[0]
    live.freeze_slice()
    wait_for(lambda: len(window.windows) == 2 and window.windows[1]._qplot_display_synchronized)
    frozen = window.windows[1]
    if swapped:
        frozen.set_plot_axes_swapped(True)
        wait_for(lambda: frozen._qplot_display_synchronized and frozen.axis_param["x"].name == "bias")
    assert np.isnan(frozen.dataGrid[1, 1])
    fill_key = "fill_below" if swapped else "fill_right"
    options = frozen.oper_widget.list_options
    fill = next(options.item(i) for i in range(options.count())
                if options.item(i).operation_row.spec.key == fill_key)
    fill.input.click()
    fill.operation_row.input.setText("1")
    frozen.oper_widget.apply_but.click()
    filled = expected[field, bias, DELAYS[0]].imag
    wait_for(lambda: frozen._qplot_display_synchronized and frozen.dataGrid[1, 1] == filled)
    frozen.show_hover_pixel_outline(1, 1)
    frozen.openSweep("h" if horizontal else "v")
    wait_for(lambda: len(window.windows) == 3 and window.windows[-1]._qplot_display_synchronized)
    cut = window.windows[-1]
    cut.force_all_axes_autoscale()
    varies_delay = horizontal != swapped
    coordinates = DELAYS if varies_delay else BIASES
    source = expected[field, bias, DELAYS[0]] if varies_delay else expected[field, BIASES[0], delay]
    hover(cut, coordinates[0], source.imag)
    assert float(cut.pos_labels["x"].text()) == coordinates[0]
    assert cursor_value(cut, "y") == source
    assert cut.axis_data["y"][1] == filled
    hover(cut, coordinates[1], filled)
    assert [cut.pos_labels[axis].text() for axis in ("x", "y")] == ["—", "—"]
    assert cut.complex_samples.values.shape == (len(coordinates),)
    assert not np.shares_memory(cut.complex_samples.values, frozen.complex_samples.values)
    assert not errors


def test_duplicate_complex_cursor_and_region_mean(main, tmp_path):
    field, bias, delay = FIELDS[0], BIASES[1], DELAYS[1]
    last = -17 - 24j
    path = tmp_path / "revisits.db"
    guid, source = write_volume(path, None, True, revisit=(field, bias, delay, last))
    window, errors = main
    window.config.update(COMPLEX_ND_KEY, "imag")
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and window.run_selection.guid == guid)
    window.plotRunButton.click()
    wait_for(lambda: len(window.windows) == 1 and window.windows[0]._qplot_display_synchronized)
    live = window.windows[0]
    displayed = (source[field, bias, delay].imag + last.imag) / 2
    assert live.slice_frame.depth == field and live.slice_frame.counts[1, 1] == 2
    live.freeze_slice()
    wait_for(lambda: len(window.windows) == 2 and window.windows[-1]._qplot_display_synchronized)
    frozen = window.windows[-1]
    for parent in (live, frozen):
        assert parent.dataGrid[1, 1] == displayed
        hover(parent, delay, bias)
        assert cursor_value(parent, "z") == last
        for kind in (("h", "v", "d") if parent is live else ("h", "v")):
            hover(parent, delay, bias)
            before = len(window.windows)
            parent.openSweep(kind)
            wait_for(lambda before=before: len(window.windows) == before + 1 and window.windows[-1]._qplot_display_synchronized)
            cut = window.windows[-1]
            coordinate = {"h": delay, "v": bias, "d": field}[kind]
            index, = np.flatnonzero(cut.axis_data["x"] == coordinate)
            assert cut.axis_data["y"][index] == displayed
            cut.force_all_axes_autoscale()
            hover(cut, coordinate, displayed)
            assert cursor_value(cut, "y") == last
    live.set_marquee_rect(QtCore.QRectF(DELAYS[0], BIASES[0], DELAYS[-1]-DELAYS[0], BIASES[-1]-BIASES[0]))
    before = len(window.windows)
    live.openSweep("mean")
    wait_for(lambda: len(window.windows) == before + 1 and window.windows[-1]._qplot_display_synchronized)
    region = window.windows[-1]
    expected = np.mean([displayed if (b, d) == (bias, delay) else source[field, b, d].imag
                        for b, d in product(BIASES, DELAYS)])
    assert region.axis_data["y"][0] == pytest.approx(expected)
    region.force_all_axes_autoscale()
    hover(region, field, expected)
    assert "recorded complex value" not in region.cursor_readout.toolTip()
    assert region.complex_samples is None
    assert not errors
