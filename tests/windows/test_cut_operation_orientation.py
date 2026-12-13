"""A cut's applied operation keeps its physical meaning through appearance changes."""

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

from qplot.windows._plot_export import CSV_TRANSFORMED_VALUES
from tests.support.windows.differentiation_integration import operation_option
from tests.support.windows.native_transform_labels import (
    no_callback_errors as no_callback_errors,
)
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_csv_precision import (
    _export_from_dialog,
    _open_csv_dialog,
)
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)

pytestmark = pytest.mark.usefixtures("no_callback_errors")

_DELAY = (2., 5., 8., 17., 29.)


def _transport_volume(path):
    initialise_or_create_database_at(str(path), journal_mode="WAL")
    experiment = load_or_create_experiment("transport", "synthetic")
    try:
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("field", unit="T")
        measurement.register_custom_parameter("bias", unit="mV")
        measurement.register_custom_parameter("delay", unit="s")
        measurement.register_custom_parameter("current", unit="nA", setpoints=("field", "bias", "delay"))
        with measurement.run(write_in_background=False) as saver:
            for field, bias, delay in product((12., 4., 1.), (1., 3., 11.), reversed(_DELAY)):
                current = 1000 * field + 100 * bias + delay * (field + bias)
                saver.add_result(("field", field), ("bias", bias), ("delay", delay), ("current", current))
        guid = saver.dataset.guid
        saver.dataset.conn.close()
        return guid
    finally:
        experiment.conn.close()


def _idle(plot):
    return plot._qplot_display_synchronized and not plot._refresh_controller().busy


def _open(window, action):
    count = len(window.windows)
    action()
    wait_for(lambda: len(window.windows) == count + 1 and _idle(window.windows[-1]))
    plot = window.windows[-1]
    plot.spinBox.setValue(0)
    return plot


def _refresh(plot, action):
    previous = plot.worker
    action()
    wait_for(lambda: plot.worker is not previous and _idle(plot))


def _check_cut(cut, *, swapped, inverse=False):
    # At 4 T and 3 mV, current = 4300 + 7 * delay. Only explicitly
    # applying dy/dx with current on X should give 1/7 s/nA.
    if inverse:
        expected = np.column_stack((4300 + 7 * np.array(_DELAY), np.full(len(_DELAY), 1 / 7)))
        units = ("nA", "s/nA")
    else:
        expected = np.column_stack((_DELAY, np.full(len(_DELAY), 7.)))
        units = ("s", "nA/s")
    if swapped != inverse:
        expected = expected[:, ::-1]
        units = units[::-1]
    assert tuple(cut.axis_param[axis].unit for axis in ("x", "y")) == units
    np.testing.assert_array_equal(np.column_stack(cut.line.getOriginalDataset()), expected)
    return expected, units


def _check_export(cut, guid, path, monkeypatch, *, swapped, inverse):
    expected, units = _check_cut(cut, swapped=swapped, inverse=inverse)
    dialog = _open_csv_dialog(cut)
    dialog.currentExporter.params["separator"] = "comma"
    if not swapped:
        dialog.currentExporter.params["values"] = CSV_TRANSFORMED_VALUES
    header, *rows = _export_from_dialog(monkeypatch, cut, dialog, path, ",")
    dialog.close()
    np.testing.assert_array_equal(np.array([row[:2] for row in rows], dtype=float), expected)
    assert {row[header.index("run_guid")] for row in rows} == {guid}
    assert all("line_derivative" in row[header.index("cut_operations")] for row in rows)
    assert {row[header.index("cut_input_x")] for row in rows} == {"current" if inverse else "delay"}
    assert {(row[header.index("x_unit")], row[header.index("value_unit")]) for row in rows} == {units}


@pytest.mark.parametrize("frozen", [False, True], ids=["live", "frozen"])
def test_cut_derivative_survives_swap_cancel_and_swap_back(tmp_path, monkeypatch, main, frozen):
    window, errors = main
    path = tmp_path / "transport.db"
    guid = _transport_volume(path)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and window._selected_run_guid == guid)
    volume = _open(window, window.plotRunButton.click)
    _refresh(volume, lambda: volume.select_slice(1))
    assert volume.slice_frame.depth == 4
    source = _open(window, volume.freeze_slice) if frozen else volume
    point = QtCore.QPointF(8., 3.)
    wait_for(lambda: source.plot.sceneBoundingRect().contains(source.vb.mapViewToScene(point)))
    source.mouseMoved(source.vb.mapViewToScene(point))
    horizontal = next(action for action in source.vbMenu.actions() if action.text() == "Horizontal cut")
    assert horizontal.isEnabled()
    cut = _open(window, horizontal.trigger)
    operation_option(cut, "dy/dx").input.click()
    _refresh(cut, cut.oper_widget.apply_but.click)
    _check_cut(cut, swapped=False)

    # An unapplied draft belongs to the editor. Neither an appearance
    # change nor a manual refresh should remove the applied derivative.
    operation_option(cut, "dy/dx").input.click()
    assert not operation_option(cut, "dy/dx").input.isChecked()
    buttons = QtWidgets.QDialogButtonBox.StandardButton
    cut.appearance_action.trigger()
    dialog = cut._plot_appearance_dialog
    _refresh(cut, dialog.swap_axes.click)
    _check_cut(cut, swapped=True)
    _refresh(cut, cut.refresh_plot_data)
    _check_cut(cut, swapped=True)
    _refresh(cut, dialog.appearance_buttons.button(buttons.Cancel).click)
    _check_cut(cut, swapped=False)
    assert not operation_option(cut, "dy/dx").input.isChecked()

    # Round trip once without applying, then repeat with an explicit Apply
    # while swapped. The return swap must retain the newly chosen operation.
    for inverse, swapped in product((False, True), (True, False)):
        cut.appearance_action.trigger()
        dialog = cut._plot_appearance_dialog
        _refresh(cut, dialog.swap_axes.click)
        dialog.appearance_buttons.button(buttons.Ok).click()
        if inverse and swapped:
            _check_cut(cut, swapped=True)
            assert not operation_option(cut, "dy/dx").input.isChecked()
            operation_option(cut, "dy/dx").input.click()
            _refresh(cut, cut.oper_widget.apply_but.click)
        _check_export(cut, guid, tmp_path / f"cut-{inverse}-{swapped}.csv", monkeypatch,
                      swapped=swapped, inverse=inverse)

    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


def test_mean_cut_only_navigates_and_exports_counts_for_physical_depth(tmp_path, main):
    window, errors = main
    path = tmp_path / "mean.db"
    guid = _transport_volume(path)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and window._selected_run_guid == guid)
    source = _open(window, window.plotRunButton.click)
    source.marquee = QtCore.QRectF(0., 0., 30., 12.)
    cut = _open(window, lambda: source.openSweep("mean"))
    _refresh(cut, lambda: cut.set_plot_axes_swapped(True))
    assert cut.depth_marker.isVisible()
    assert "finite_cells" in cut._capture_line_csv(CSVExporter(cut.plot)).headers
    old_depth = source.slice_frame.depth

    # Even a non-binding limit produces a processed depth. Equal numeric
    # values do not prove that this is still the navigation coordinate.
    limit = operation_option(cut, "Limit Maximum")
    limit.input.click()
    limit.operation_row.input.setText("100")
    _refresh(cut, cut.oper_widget.apply_but.click)
    assert not cut.depth_marker.isVisible()
    assert "finite_cells" not in cut._capture_line_csv(CSVExporter(cut.plot)).headers
    cut._select_depth_at(12.)
    assert source.slice_frame.depth == old_depth and not source._refresh_controller().busy

    limit.input.click()
    _refresh(cut, cut.oper_widget.apply_but.click)
    assert cut.depth_marker.isVisible()
    assert "finite_cells" in cut._capture_line_csv(CSVExporter(cut.plot)).headers
    _refresh(source, lambda: cut._select_depth_at(12.))
    assert source.slice_frame.depth == 12.
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)
