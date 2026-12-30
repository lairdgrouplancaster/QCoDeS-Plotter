"""Frozen slice and cut exports retain their physical coordinates and units."""

import csv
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

from qplot.windows._export_tasks import owner_export_tasks
from qplot.windows._plot_csv_selection import csv_measurements
from qplot.windows._plot_drop_axes import DropAxisPlan
from qplot.windows._plot_export import (
    CSV_TRANSFORMED_VALUES,
    capture_heatmap_csv_metadata,
)
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.svg_export_integration import select_exporter

DELAYS = (-3., 0., 3.)
BIASES = (1., 4., 9.)


def signal(field, bias, delay):
    return 100 * field + bias * (2 + delay**2)


def next_plot(window, action):
    count = len(window.windows)
    action()
    wait_for(lambda: len(window.windows) == count + 1 and window.windows[-1].display_synchronized)
    return window.windows[-1]


def menu_action(plot, label):
    return next(action for action in plot.vbMenu.actions() if action.text() == label)


def write_volume(path, *, names=("field", "bias", "delay", "signal")):
    initialise_or_create_database_at(str(path), journal_mode="WAL")
    experiment = load_or_create_experiment("slice CSV", "sample")
    try:
        measurement = Measurement(exp=experiment)
        for name, unit in zip(names[:3], ("T", "mV", "s"), strict=True):
            measurement.register_custom_parameter(name, unit=unit)
        measurement.register_custom_parameter(names[3], unit="nA", setpoints=names[:3])
        with measurement.run(write_in_background=False) as saver:
            for field, bias, delay in product((2., 7.), BIASES, DELAYS):
                values = (field, bias, delay, signal(field, bias, delay))
                saver.add_result(*zip(names, values, strict=True))
        guid = saver.dataset.guid
        saver.dataset.conn.close()
    finally:
        experiment.conn.close()
    return guid


@pytest.fixture
def slices(main, tmp_path):
    path = tmp_path / "measurement.db"
    guid = write_volume(path)
    protected = trusted_database_artifact_state(path)
    window, errors = main
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and window.run_selection.guid == guid)
    live = next_plot(window, window.plotRunButton.click)
    frozen = next_plot(window, menu_action(live, "Freeze slice as 2D plot").trigger)
    yield window, live, frozen, guid
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)
    assert not errors


def export_csv(plot, path, monkeypatch, *, source_guid=None, transformed=False):
    dialog = select_exporter(plot, CSVExporter)
    if source_guid:
        choices = dialog.currentExporter._qplot_csv_measurements
        token = next(key for key, entry in choices.items() if entry.source._dataset_key.guid == source_guid)
        combo = dialog.controls.fields["measurements"]
        combo.setCurrentIndex(combo.findData(token))
    if transformed:
        dialog.currentExporter.params["values"] = CSV_TRANSFORMED_VALUES
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(path), ""))
    dialog.ui.exportBtn.click()
    wait_for(lambda: path.exists() and not owner_export_tasks(plot))
    dialog.close()
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        assert len(reader.fieldnames) == len(set(reader.fieldnames))
        return list(reader)


def apply_operation(plot, key):
    options = plot.oper_widget.list_options
    option = next(options.item(i) for i in range(options.count())
                  if options.item(i).operation_row.spec.key == key)
    option.input.click()
    old = plot.worker
    plot.oper_widget.apply_but.click()
    wait_for(lambda: plot.worker is not old and plot.display_synchronized)
    return option


def swap_axes(plot):
    plot.appearance_action.trigger()
    dialog = plot._plot_appearance_dialog
    dialog.swap_axes.click()
    dialog.appearance_buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).click()
    wait_for(lambda: plot.display_synchronized and plot.axis_param["x"].name == "bias")


def test_slice_csv_keeps_measurement_names_when_provenance_headers_collide(main, tmp_path, monkeypatch):
    path = tmp_path / "names.db"
    guid = write_volume(path, names=("field", "slice_index", "run_guid_2", "run_guid"))
    protected = trusted_database_artifact_state(path)
    window, errors = main
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active and window.run_selection.guid == guid)
    live = next_plot(window, window.plotRunButton.click)
    frozen = next_plot(window, live.freeze_slice)
    for plot, filename in ((live, "live.csv"), (frozen, "frozen.csv")):
        rows = export_csv(plot, tmp_path / filename, monkeypatch)
        assert {(r["run_guid_3"], r["slice_index_2"]) for r in rows} == {(guid, "0")}
        assert [(float(r["run_guid_2"]), float(r["slice_index"]), float(r["run_guid"])) for r in rows] == [
            (delay, bias, signal(2., bias, delay)) for bias, delay in product(BIASES, DELAYS)
        ]
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)
    assert not errors


@pytest.mark.parametrize("horizontal", [True, False])
def test_frozen_menu_uses_captured_cell_after_hover_clears(slices, horizontal):
    window, _, frozen, _ = slices
    frozen.show_hover_pixel_outline(0, 2)
    frozen.vbMenu.popup(QtCore.QPoint(20, 20))
    frozen.hide_hover_pixel_outline()
    frozen.vbMenu.hide()
    action = menu_action(frozen, "Horizontal cut" if horizontal else "Vertical cut")
    cut = next_plot(window, action.trigger)
    expected = frozen.dataGrid[2, :] if horizontal else frozen.dataGrid[:, 0]
    np.testing.assert_array_equal(cut.axis_data["y"], expected)
    key, value = ("bias (mV)", BIASES[2]) if horizontal else ("delay (s)", DELAYS[0])
    assert dict(cut._displayed_frozen_metadata)[key] == value


def test_frozen_swap_preserves_the_physical_operation_and_draft(slices):
    _window, _live, frozen, _guid = slices
    row = apply_operation(frozen, "row_mean")
    before = frozen.dataGrid.copy()
    row.input.click()
    swap_axes(frozen)
    np.testing.assert_allclose(frozen.dataGrid, before.T)
    state = frozen.oper_widget.capture_state()
    assert [entry.key for entry in state.entries] == ["column_mean"]
    assert state.draft == ()
    assert frozen.set_plot_axes_swapped(False)
    wait_for(lambda: frozen.display_synchronized and frozen.axis_param["x"].name == "delay")
    np.testing.assert_allclose(frozen.dataGrid, before)


def test_swapped_frozen_slice_derivative_csv_matches_display(slices, tmp_path, monkeypatch):
    _window, live, frozen, guid = slices
    control = export_csv(live, tmp_path / "live.csv", monkeypatch)
    np.testing.assert_allclose(
        [(float(row["delay"]), float(row["bias"]), float(row["signal"])) for row in control],
        [(delay, bias, signal(2., bias, delay)) for bias, delay in product(BIASES, DELAYS)],
    )
    assert {(r["x_unit"], r["y_unit"], r["value_unit"]) for r in control} == {("s", "mV", "nA")}

    swap_axes(frozen)
    apply_operation(frozen, "derivative_x")

    rows = export_csv(frozen, tmp_path / "derivative.csv", monkeypatch)
    expected = [(bias, delay, 2 + delay**2) for delay, bias in product(DELAYS, BIASES)]
    assert tuple(rows[0])[:3] == ("bias", "delay", "signal")
    np.testing.assert_array_equal(frozen.axis_data["x"], BIASES)
    np.testing.assert_array_equal(frozen.axis_data["y"], DELAYS)
    np.testing.assert_allclose([(float(r["bias"]), float(r["delay"]), float(r["signal"])) for r in rows], expected)
    np.testing.assert_allclose(frozen.dataGrid, np.asarray(expected)[:, 2].reshape(len(DELAYS), len(BIASES)))
    units = (frozen.axis_param["x"].unit, frozen.axis_param["y"].unit, frozen.display_param.unit)
    assert units == ("mV", "s", "nA/mV")
    assert {(r["x_unit"], r["y_unit"], r["value_unit"]) for r in rows} == {units}
    assert all("derivative_x" in r["frozen_operations"] and r["slice_operations"] == "()" for r in rows)
    assert {(float(r["field (T)"]), r["run_guid"], r["source_revision"]) for r in rows} == {
        (2., guid, control[0]["source_revision"]),
    }


def test_frozen_csv_preserves_each_applied_stage_and_ignores_pending_edits(slices, tmp_path, monkeypatch):
    window, live, original, guid = slices
    before = export_csv(original, tmp_path / "plain.csv", monkeypatch)
    assert {"frozen_operations", "cut_operations"}.isdisjoint(before[0])
    apply_operation(live, "row_mean")
    frozen = next_plot(window, menu_action(live, "Freeze slice as 2D plot").trigger)
    column_mean = apply_operation(frozen, "column_mean")
    column_mean.input.click()  # Pending removal must not change the exported calculation.
    rows = export_csv(frozen, tmp_path / "centred.csv", monkeypatch)
    # Subtracting row means leaves bias * (delay**2 - 6). Removing column
    # means then replaces bias with bias - mean([1, 4, 9]).
    expected = [(bias - 14/3) * (delay**2 - 6) for bias, delay in product(BIASES, DELAYS)]
    np.testing.assert_allclose([float(row["signal"]) for row in rows], expected)
    assert all("row_mean" in row["slice_operations"] and "column_mean" in row["frozen_operations"]
               and "cut_operations" not in row for row in rows)

    frozen.show_hover_pixel_outline(1, 0)
    cut = next_plot(window, menu_action(frozen, "Horizontal cut").trigger)
    apply_operation(cut, "line_derivative").input.click()
    # Applying the pending removal to the parent must not rewrite the cut.
    old = frozen.worker
    frozen.oper_widget.apply_but.click()
    wait_for(lambda: frozen.worker is not old and frozen.display_synchronized)
    assert "frozen_operations" not in dict(frozen._capture_heatmap_csv().constants)
    cut_rows = export_csv(cut, tmp_path / "profile.csv", monkeypatch)
    x, y = tuple(cut_rows[0])[:2]
    np.testing.assert_allclose([(float(row[x]), float(row[y])) for row in cut_rows],
                               [(-3, 11), (0, 0), (3, -11)], atol=1e-12)
    for row in cut_rows:
        assert row["run_guid"] == guid and row["value_unit"] == "nA/s"
        assert row["slice_operations"] == rows[0]["slice_operations"]
        assert row["frozen_operations"] == rows[0]["frozen_operations"]
        assert "line_derivative" in row["cut_operations"]


@pytest.mark.parametrize("swapped", [False, True], ids=["vertical", "horizontal-after-swap"])
def test_equal_frozen_cuts_export_both_fixed_coordinates(slices, tmp_path, monkeypatch, swapped):
    window, live, frozen, guid = slices
    if swapped:
        swap_axes(frozen)
    exports = []
    for parent in (live, frozen):
        horizontal = parent is frozen and swapped
        action = menu_action(parent, "Horizontal cut" if horizontal else "Vertical cut")
        for index in (0, 2):
            pixel = (1, index) if horizontal else (index, 1)
            parent.show_hover_pixel_outline(*pixel)
            cut = next_plot(window, action.trigger)
            path = tmp_path / f"{len(exports)}.csv"
            rows = export_csv(cut, path, monkeypatch)
            x, y = tuple(rows[0])[:2]
            np.testing.assert_allclose([(float(r[x]), float(r[y])) for r in rows],
                                       [(bias, signal(2., bias, DELAYS[index])) for bias in BIASES])
            assert all(r["run_guid"] == guid for r in rows)
            exports.append(rows)

    for delay, live_rows, frozen_rows in zip((DELAYS[0], DELAYS[2]), exports[:2], exports[2:], strict=True):
        assert all(f"delay={delay} s" in r["cut"] and "field=2.0 T" in r["cut"] for r in live_rows)
        assert {(float(r["delay (s)"]), float(r["field (T)"])) for r in frozen_rows} == {(delay, 2.)}
        assert {(r["x_unit"], r["value_unit"]) for r in frozen_rows} == {("mV", "nA")}
        assert {"frozen_operations", "cut_operations"}.isdisjoint(frozen_rows[0])


def test_combined_csv_does_not_label_other_samples_with_frozen_cut_coordinates(main, tmp_path, monkeypatch):
    window, errors = main
    path = tmp_path / "comparison.db"
    first = write_volume(path)
    other = write_volume(path, names=("field", "bias", "delay", "reference"))
    protected = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)

    def vertical_cut(guid, column):
        live = next_plot(window, lambda: window.openPlot(guid))
        frozen = next_plot(window, live.freeze_slice)
        frozen.show_hover_pixel_outline(column, 1)
        return next_plot(window, menu_action(frozen, "Vertical cut").trigger)

    cut = vertical_cut(first, 0)
    reference = vertical_cut(other, 1)
    assert cut.add_preview_trace(reference, axis_plan=None)

    rows = export_csv(cut, tmp_path / "both-traces.csv", monkeypatch)
    columns = list(rows[0])
    assert len(columns) == 4
    assert all("Run 1" in name for name in columns[:2])
    assert all("Run 2" in name for name in columns[2:])
    assert "bias" in columns[2] and "reference" in columns[3]
    assert {"field (T)", "delay (s)", "run_guid", "value_unit"}.isdisjoint(columns)
    np.testing.assert_allclose([[float(r[key]) for key in columns] for r in rows], [
        [bias, signal(2., bias, -3.), bias, signal(2., bias, 0.)] for bias in BIASES
    ])

    dialog = select_exporter(cut, CSVExporter)
    exporter = dialog.currentExporter
    token, overlay = next((key, entry.item) for key, entry in csv_measurements(cut).items()
                          if entry.source is reference)
    combo = dialog.controls.fields["measurements"]
    combo.setCurrentIndex(combo.findData(token))
    prior = cut._capture_line_csv(exporter)
    attempts = []
    reference.line.sigPlotChanged.connect(lambda *_: attempts.append(cut._capture_line_csv(exporter)))
    # Let the source publish before testing a rejected overlay redraw.
    with monkeypatch.context() as defer:
        defer.setattr(overlay, "refresh", lambda **kwargs: None)
        apply_operation(reference, "line_derivative")

    def reject(**kwargs):
        raise RuntimeError("rejected overlay")

    with monkeypatch.context() as fault:
        fault.setattr(overlay, "setData", reject)
        with pytest.raises(RuntimeError, match="rejected overlay"):
            overlay.refresh()
    assert attempts
    for snapshot in (*attempts, cut._capture_line_csv(exporter)):
        np.testing.assert_array_equal(snapshot.columns[1], prior.columns[1])
        assert snapshot.constants == prior.constants
    overlay.refresh()
    published = cut._capture_line_csv(exporter)
    np.testing.assert_allclose(published.columns[1], [2., 2., 2.])
    assert dict(published.constants)["value_unit"] == "nA/mV"
    assert "line_derivative" in dict(published.constants)["cut_operations"]
    dialog.close()
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)
    assert not errors


@pytest.mark.parametrize("kind", ["frozen-plane", "frozen-cut", "mean-cut"])
def test_selected_overlay_keeps_its_own_csv_metadata_after_adding_volume(main, tmp_path, monkeypatch, kind):
    path = tmp_path / "comparison.db"
    guid = write_volume(path)
    other = write_volume(path)
    protected = trusted_database_artifact_state(path)
    window, errors = main
    monkeypatch.setattr(DropAxisPlan, "approve", lambda *_args: True)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    live = next_plot(window, lambda: window.openPlot(guid))
    if kind == "mean-cut":
        live.set_marquee_rect(QtCore.QRectF(-3, 1, 6, 8))
        source = next_plot(window, lambda: live.openSweep("mean"))
        assert source.set_plot_axes_swapped(True)
        wait_for(lambda: source.display_synchronized and source.axis_param["y"].name == "field")
    else:
        frozen = next_plot(window, live.freeze_slice)
        if kind == "frozen-plane":
            swap_axes(frozen)
            apply_operation(frozen, "column_mean")
            source = frozen
        else:
            apply_operation(frozen, "row_mean")
            frozen.show_hover_pixel_outline(1, 1)
            source = next_plot(window, menu_action(frozen, "Horizontal cut").trigger)

    original = export_csv(source, tmp_path / "original.csv", monkeypatch)
    dialog = source.open_plot_appearance_dialog()
    combo = dialog.add_item_combo
    combo.setCurrentIndex(next(i for i in range(combo.count()) if (entry := combo.itemData(i))
                               and entry[1].dataset_key.guid == other))
    dialog.add_item_button.click()
    wait_for(lambda: errors or (dialog.owner is not source and dialog.owner.display_synchronized))
    assert not errors
    host = dialog.owner
    dialog.accept()
    wait_for(lambda: source._closed and host.display_synchronized)
    primary = export_csv(host, tmp_path / "host.csv", monkeypatch, source_guid=other)
    assert {row["run_guid"] for row in primary} == {other}
    assert {"frozen_operations", "cut", "finite_cells"}.isdisjoint(primary[0])
    rows = export_csv(host, tmp_path / "overlay.csv", monkeypatch, source_guid=guid)
    assert {row["run_guid"] for row in rows} == {guid}
    assert rows == original
    x, y = tuple(rows[0])[:2]
    if kind == "frozen-plane":
        assert (x, y, rows[0]["x_unit"], rows[0]["y_unit"]) == ("bias", "delay", "mV", "s")
        np.testing.assert_allclose([float(row["signal"]) for row in rows],
                                   [bias * (delay**2 - 6) for delay, bias in product(DELAYS, BIASES)])
    elif kind == "mean-cut":
        assert [int(row["finite_cells"]) for row in rows] == [9, 9]
        assert (rows[0]["x_unit"], rows[0]["value_unit"]) == ("nA", "T")
        np.testing.assert_allclose([[float(row[x]), float(row[y])] for row in rows],
                                   [[200 + 112/3, 2], [700 + 112/3, 7]])
    else:
        assert "row_mean" in rows[0]["frozen_operations"]
        assert (float(rows[0]["bias (mV)"]), float(rows[0]["field (T)"])) == (4, 2)
        host.plot.ctrl.phasemapCheck.setChecked(True)
        mapped = export_csv(host, tmp_path / "phase.csv", monkeypatch, source_guid=guid, transformed=True)
        x, y = tuple(mapped[0])[:2]
        assert (mapped[0]["x_unit"], mapped[0]["value_unit"]) == ("nA", "nA/s")
        np.testing.assert_allclose([[float(row[x]), float(row[y])] for row in mapped],
                                   [[12, -12], [-24, 12]])
        host.plot.ctrl.phasemapCheck.setChecked(False)

    # Only detached plots can take over the window. They must be rebuilt
    # from the snapshot even if the original volume moves to another plane.
    live.select_slice(1)
    wait_for(lambda: live.display_synchronized and live.slice_frame.index == 1)
    dialog = host.open_plot_appearance_dialog()
    dialog.select_heatmap(host._primary_heatmap_key)
    if kind == "mean-cut":
        assert not dialog.remove_item_button.isEnabled()
        assert "cuts cannot be its primary source" in dialog.remove_item_button.toolTip()
        dialog.reject()
    else:
        assert dialog.remove_item_button.isEnabled()
        dialog.remove_item_button.click()
        dialog.accept()
        wait_for(lambda: host not in window.windows and window.windows[-1].display_synchronized)
        restored = window.windows[-1]
        assert type(restored) is type(source)
        assert export_csv(restored, tmp_path / "restored.csv", monkeypatch) == original
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


def test_swapped_frozen_csv_orients_operations_from_before_and_after_freeze(slices, tmp_path, monkeypatch):
    window, live, _, _ = slices
    apply_operation(live, "row_mean")
    frozen = next_plot(window, live.freeze_slice)
    apply_operation(frozen, "derivative_x")
    original = frozen.dataGrid.copy()
    swap_axes(frozen)
    np.testing.assert_allclose(frozen.dataGrid, original.T)
    row = export_csv(frozen, tmp_path / "swapped.csv", monkeypatch)[0]
    assert "column_mean" in row["slice_operations"] and "derivative_y" in row["frozen_operations"]
    assert "Subtract Column Mean then dz/dy" in frozen.source_annotation.text
    overlay = capture_heatmap_csv_metadata(frozen, ("y", "x"))
    assert overlay.processing == "Subtract Row Mean then dz/dx"
    fields = dict(overlay.constants)
    assert "row_mean" in str(fields["slice_operations"]) and "derivative_x" in str(fields["frozen_operations"])
    assert frozen.set_plot_axes_swapped(False)
    wait_for(lambda: frozen.display_synchronized and frozen.axis_param["x"].name == "delay")
    row = export_csv(frozen, tmp_path / "restored.csv", monkeypatch)[0]
    assert "row_mean" in row["slice_operations"] and "derivative_x" in row["frozen_operations"]


def test_combined_traces_distinguish_identical_run_numbers_and_file_names(main, tmp_path, monkeypatch):
    window, errors = main
    paths = [tmp_path / name / "measurement.db" for name in ("first", "second")]
    traces = []
    protected = []
    for path in paths:
        path.parent.mkdir()
        guid = write_volume(path)
        protected.append(trusted_database_artifact_state(path))
        assert window.load_file(str(path))
        wait_for(lambda guid=guid: not window._database_load_active and window.run_selection.guid == guid)
        live = next_plot(window, window.plotRunButton.click)
        frozen = next_plot(window, live.freeze_slice)
        frozen.show_hover_pixel_outline(0, 1)
        traces.append(next_plot(window, menu_action(frozen, "Horizontal cut").trigger))
    host, overlay = traces
    assert host.add_preview_trace(overlay, axis_plan=None)
    columns = list(export_csv(host, tmp_path / "combined.csv", monkeypatch)[0])
    assert len(columns) == 4
    for path, state, headers in zip(paths, protected, (columns[:2], columns[2:]), strict=True):
        assert all("Run 1" in label and str(path).lower() in label.lower() for label in headers)
        assert_database_artifacts_unchanged_except_trusted_shm(path, state)
    assert not errors
