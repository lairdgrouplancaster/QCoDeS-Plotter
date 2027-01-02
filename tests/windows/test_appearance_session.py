"""OK commits and Cancel restores the complete live appearance preview."""

import threading
from weakref import ref

import pytest
from PyQt6 import QtCore, QtTest, sip
from PyQt6 import QtWidgets as qtw

from qplot.windows._export_tasks import start_export_task
from qplot.windows._preferences import PreferencesDialog
from tests.support.windows.heatmap_layer_integration import (
    _assert_reader_artifact_invariant,
    _database_artifact_state,
)
from tests.support.windows.mixed_plot_drops import _added, _wait_for
from tests.support.windows.mixed_plot_drops import mixed_plot as _mixed_plot
from tests.support.windows.plot3d import build_mixed_volume, loaded
from tests.support.windows.plot3d import main as _volume_main
from tests.support.windows.preferences_value_preservation import (
    precise_config as _precise_config,
)

mixed_plot = _mixed_plot
precise_config = _precise_config
volume_main = _volume_main


def test_plot_settings_pages_preview_and_restore_axis_edits(mixed_plot):
    _window, plot, _runs = mixed_plot
    plot.open_axis_scale_dialog("x")
    editor = plot._axis_scale_dialog
    assert editor is plot._plot_appearance_dialog and editor.pages.currentWidget() is editor.axes_page
    controls = plot._axis_scale_controls["x"]
    initial = plot.capture_axis_settings("x")
    controls.invertCheck.click()
    controls.mouseCheck.click()
    controls.manualRadio.click()
    for field, value in ((controls.minText, "-6"), (controls.maxText, "10")):
        field.setFocus()
        field.selectAll()
        QtTest.QTest.keyClicks(field, value)
        QtTest.QTest.keyClick(field, QtCore.Qt.Key.Key_Return)
    controls.rangeEntry.locks["max"].click()
    assert controls.rangeEntry.state.lock == "max"
    assert editor.isVisible()
    assert plot.vb.state["targetRange"][0] == [-6, 10]
    plot.open_plot_appearance_dialog()
    assert editor.pages.currentIndex() == 0
    editor.reject()
    restored = plot.capture_axis_settings("x")
    assert controls.rangeEntry.state.lock is None
    assert restored.mouse == initial.mouse and restored.inverted == initial.inverted
    assert restored.auto == initial.auto and restored.filtered_auto == initial.filtered_auto
    if initial.auto is False and not initial.filtered_auto:
        assert restored.limits == initial.limits
    plot.open_axis_scale_dialog("x")
    controls.invertCheck.click()
    keep = editor.appearance_buttons.button(qtw.QDialogButtonBox.StandardButton.Ok)
    keep.setFocus()
    QtTest.QTest.keyClick(keep, QtCore.Qt.Key.Key_Return)
    assert not editor.isVisible()
    assert plot.capture_axis_settings("x").inverted != initial.inverted


def test_keep_changes_returns_to_invalid_range(mixed_plot, qapplication):
    _main, plot, _runs = mixed_plot
    plot.open_axis_scale_dialog("x")
    dialog = plot._plot_appearance_dialog
    if plot.operation_kind == "plot1d":
        entry = plot._axis_scale_controls["x"].rangeEntry
    else:
        dialog.show_page("Colour scale")
        entry = plot.colorbar_range_entry
    dialog.activateWindow()
    qapplication.processEvents()
    keep = dialog.appearance_buttons.button(qtw.QDialogButtonBox.StandardButton.Ok)
    span = entry.fields["span"]
    initial = entry.state
    span.setFocus()
    span.selectAll()
    QtTest.QTest.keyClicks(span, "-1")
    QtTest.QTest.mouseClick(keep, QtCore.Qt.MouseButton.LeftButton)
    qapplication.processEvents()
    assert dialog.isVisible() and span.hasFocus() and span.selectedText() == "-1"
    assert entry.error_label.isVisible() and "greater than zero" in entry.error_label.text()
    assert entry.state.limits == initial.limits
    QtTest.QTest.keyClick(span, QtCore.Qt.Key.Key_Escape)
    assert entry.state.automatic == initial.automatic and not entry.error_label.isVisible()
    span.selectAll()
    QtTest.QTest.keyClicks(span, "oops")
    keep.setFocus()
    QtTest.QTest.keyClick(keep, QtCore.Qt.Key.Key_Return)
    assert dialog.isVisible() and span.selectedText() == "oops"
    keep.setFocus()
    entry.fields["max"].setFocus()
    assert entry.state.automatic == initial.automatic and span.text() == "oops"
    if plot.operation_kind == "plot1d":
        plot.open_axis_scale_dialog("y")
    dialog.show_page("Datasets")
    QtTest.QTest.mouseClick(keep, QtCore.Qt.MouseButton.LeftButton)
    assert dialog.isVisible() and span.isVisible() and span.hasFocus()
    assert span.selectedText() == "oops" and entry.error_label.isVisible()
    span.setFocus()
    span.selectAll()
    QtTest.QTest.keyClicks(span, "3")
    QtTest.QTest.mouseClick(keep, QtCore.Qt.MouseButton.LeftButton)
    assert not dialog.isVisible() and entry.state.value("span") == pytest.approx(3)
    dialog.show()
    dialog.activateWindow()
    qapplication.processEvents()
    span.setFocus()
    span.selectAll()
    QtTest.QTest.keyClicks(span, "-1")
    cancel = dialog.appearance_buttons.button(qtw.QDialogButtonBox.StandardButton.Cancel)
    QtTest.QTest.mouseClick(cancel, QtCore.Qt.MouseButton.LeftButton)
    assert not dialog.isVisible() and entry.state.value("span") == pytest.approx(3)


def test_mixed_selection_applies_shared_controls_and_reorders(mixed_plot):
    _window, plot, runs = mixed_plot
    primary = plot.plot_item_order[0]
    foreign = runs["heatmap" if plot.operation_kind == "plot1d" else "line"]
    plot.open_plot_appearance_dialog()
    editor = plot._plot_appearance_dialog
    add(editor, foreign, "heatmap" if plot.operation_kind == "plot1d" else "trace")
    _added(plot, foreign)
    before = plot.plot_item_order
    table = editor.table
    table.setFocus()
    table.clearSelection()
    QtTest.QTest.keyClick(table, QtCore.Qt.Key.Key_Up, QtCore.Qt.KeyboardModifier.AltModifier)
    assert plot.plot_item_order == before
    table.selectRow(1)
    for key, expected_order in (
        (QtCore.Qt.Key.Key_Down, before),
        (QtCore.Qt.Key.Key_Up, before[::-1]),
        (QtCore.Qt.Key.Key_Up, before[::-1]),
        (QtCore.Qt.Key.Key_Down, before),
    ):
        QtTest.QTest.keyClick(table, key, QtCore.Qt.KeyboardModifier.AltModifier)
        assert plot.plot_item_order == expected_order
        assert editor._selected_entries() == [before[1]]
    table.selectAll()
    assert editor.controls_stack.currentWidget() is editor.trace_controls_panel
    assert "Line and marker styles affect 1 trace" in editor.selection_summary.text()
    assert editor.x_axis.parentWidget().title() == "Dataset axes"
    editor.opacity.setValue(43)
    assert all(style.opacity == .43 for style in plot._trace_styles.values())
    assert all(plot._heatmap_opacity(layer) == .43 for layer in plot.heatmaps.values())
    editor.visible.click()
    assert not any(style.visible for style in plot._trace_styles.values())
    assert not any(plot._heatmap_is_visible(layer) for layer in plot.heatmaps.values())
    for row in range(table.rowCount()):
        name = table.item(row, editor._COL_MEASUREMENT)
        assert name.data(QtCore.Qt.ItemDataRole.CheckStateRole) is None
        assert not (name.flags() & QtCore.Qt.ItemFlag.ItemIsUserCheckable)
        assert name.font().strikeOut()
        assert name.data(QtCore.Qt.ItemDataRole.AccessibleDescriptionRole) == "Hidden"

    added_row = next(row for row in range(table.rowCount()) if editor._row_entry(row) != primary)
    name = table.item(added_row, editor._COL_MEASUREMENT)
    QtTest.QTest.mouseClick(table.viewport(), QtCore.Qt.MouseButton.LeftButton,
                            pos=table.visualItemRect(name).center())
    assert editor._selected_entries() == [editor._row_entry(added_row)]
    controls = editor if editor._row_entry(added_row)[0] == "trace" else editor.heatmap_controls
    assert controls.visible.isVisible() and not controls.visible.isChecked()
    controls.visible.click()
    for row in range(table.rowCount()):
        assert table.item(row, editor._COL_MEASUREMENT).font().strikeOut() == (row != added_row)
    editor.reject()
    assert plot.plot_item_order == (primary,)
    assert all(style.visible for style in plot._trace_styles.values())
    assert all(plot._heatmap_is_visible(layer) for layer in plot.heatmaps.values())


def add(dialog, run, kind):
    index = next(index for index in range(dialog.add_item_combo.count())
                 if (entry := dialog.add_item_combo.itemData(index)) is not None
                 and entry[0] == kind and entry[1].parameter_name == run.name)
    dialog.add_item_combo.setCurrentIndex(index)
    dialog.add_item_button.click()


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_remove_first_of_two_separately_added_traces(mixed_plot, monkeypatch):
    _main, plot, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    original = list(plot.lines)
    keys = []
    for name in ("other_line", "third_line"):
        editor = plot.open_plot_appearance_dialog()
        add(editor, runs[name], "trace")
        keys.append(_added(plot, runs[name]).from_win._trace_key)
        editor.accept()

    editor = plot.open_plot_appearance_dialog()
    assert editor.select_trace(keys[0])
    editor.remove_item_button.click()
    editor.accept()
    assert not editor.isVisible()
    assert list(plot.lines) == [*original, keys[1]]
    assert plot._trace_controls[keys[1]].option_box.currentData() == keys[1]


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
@pytest.mark.parametrize("automatic, swap", [(False, True), (True, True), (True, False)])
def test_cancel_restores_vacated_right_axis(mixed_plot, qapplication, monkeypatch, automatic, swap):
    _main, plot, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    editor = plot.open_plot_appearance_dialog()
    add(editor, runs["other_line"], "trace")
    right = _added(plot, runs["other_line"]).from_win._trace_key
    assert editor.select_trace(right)
    editor.x_axis.setCurrentText("Bottom")
    editor.accept()
    if not automatic:
        plot.right_vb.setYRange(-5, 25, padding=0)
    qapplication.processEvents()
    assert plot._trace_styles[right].y_axis == "Right"
    assert plot._axis_range_state("y2").automatic == automatic
    before = list(plot.right_vb.viewRange()[1])

    editor = plot.open_plot_appearance_dialog()
    add(editor, runs["third_line"], "trace")
    preview = _added(plot, runs["third_line"]).from_win._trace_key
    assert plot._trace_styles[preview].x_axis == "Top"
    assert editor.select_trace(right)
    editor.y_axis.setCurrentText("Left")
    if swap:
        editor.swap_axes.click()
        _wait_for(lambda: not plot.worker.running)
        assert plot.plot_axes_swapped()
    editor.reject()
    _wait_for(lambda: not plot.worker.running)
    assert preview not in plot.lines
    assert not plot.plot_axes_swapped()
    assert plot._trace_styles[right].y_axis == "Right"
    assert plot._axis_range_state("y2").automatic == automatic
    if automatic:
        # Native padding depends on the current plot geometry.
        low, high = plot.right_vb.viewRange()[1]
        assert low <= 0 and high >= 2
    else:
        assert plot.right_vb.viewRange()[1] == pytest.approx(before)


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_only_trace_on_right_stays_aligned_with_bottom_axis(mixed_plot, qapplication):
    _main, plot, _runs = mixed_plot
    plot.resize(900, 640)
    qapplication.processEvents()
    editor = plot.open_plot_appearance_dialog()
    editor.table.selectRow(0)
    editor.y_axis.setCurrentText("Right")
    editor.accept()
    qapplication.processEvents()
    plot.plot.layout.activate()
    qapplication.processEvents()
    host = plot.line.getViewBox()
    assert host is plot.right_vb
    assert host.sceneBoundingRect() == plot.vb.sceneBoundingRect()
    point = QtCore.QPointF(1, 1)
    assert host.mapViewToScene(point).x() == pytest.approx(plot.vb.mapViewToScene(point).x(), abs=1)


def _enter_limit(field, value):
    field.setFocus()
    field.selectAll()
    QtTest.QTest.keyClicks(field, str(value))
    QtTest.QTest.keyClick(field, QtCore.Qt.Key.Key_Return)


def _link_bottom(plot, peer):
    plot.open_axis_scale_dialog("x")
    combo = plot._axis_scale_controls["x"].linkCombo
    combo.setCurrentIndex(combo.findData(ref(peer.vb)))
    assert plot.vb.linkedView(0) is peer.vb


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
@pytest.mark.parametrize("action", ["cancel", "move-back", "navigate-peer"])
def test_cancel_heatmap_axis_move_preserves_linked_zoom_and_lock(mixed_plot, action):
    main, plot, runs = mixed_plot
    main.openPlot(guid=runs["line"].guid)
    _wait_for(lambda: len(main.windows) == 2 and loaded(main.windows[-1]))
    peer = main.windows[-1]
    peer.vb.setXRange(1, 7, padding=0)
    peer.open_axis_scale_dialog("x")
    entry = peer._axis_scale_controls["x"].rangeEntry
    entry.locks["max"].click()
    peer._plot_appearance_dialog.accept()
    _link_bottom(plot, peer)
    plot._plot_appearance_dialog.accept()
    assert peer.vb.viewRange()[0] == [1, 7] and entry.state.held == 7

    dialog = plot.open_plot_appearance_dialog()
    dialog.table.selectRow(0)
    dialog.heatmap_controls.x_axis.setCurrentText("Top")
    assert plot.uses_axis("x2")
    if action == "move-back":
        dialog.heatmap_controls.x_axis.setCurrentText("Bottom")
    if action == "navigate-peer":
        peer.vb.setXRange(2, 5, padding=0)
    dialog.reject()
    qtw.QApplication.processEvents()
    assert plot.uses_axis("x") and not plot.uses_axis("x2")
    assert plot.vb.linkedView(0) is peer.vb
    expected = [2, 5] if action == "navigate-peer" else [1, 7]
    assert peer.vb.viewRange()[0] == expected
    assert entry.state.lock == "max" and entry.state.held == expected[1]


def test_cancel_restores_axes_changed_by_a_heatmap_preview(mixed_plot):
    _main, plot, runs = mixed_plot
    line = plot.operation_kind == "plot1d"
    plot.open_axis_scale_dialog("x")
    dialog = plot._plot_appearance_dialog
    controls = plot._axis_scale_controls["x"]
    if line:
        controls.logCheck.click()
    _enter_limit(controls.maxText, 10)
    _enter_limit(controls.minText, 0.5)
    controls.rangeEntry.locks["min"].click()
    dialog.accept()
    assert plot._axis_range_state("x").limits == pytest.approx((0.5, 10))
    assert plot._axis_scale_log_mode("x") == line

    plot.open_plot_appearance_dialog()
    if line:
        add(dialog, runs["heatmap"], "heatmap")
        _added(plot, runs["heatmap"])
        assert not plot.line.opts["logMode"][0]
    else:
        dialog.table.selectRow(0)
        dialog.heatmap_controls.x_axis.setCurrentText("Top")
        assert plot.uses_axis("x2")
    dialog.reject()

    assert plot.uses_axis("x")
    assert not plot.uses_axis("x2")
    state = plot._axis_range_state("x")
    assert state.limits == pytest.approx((0.5, 10))
    assert not state.automatic and state.lock == "min" and state.held == 0.5
    assert plot._axis_scale_log_mode("x") == line
    if line:
        assert not plot.heatmaps and plot.line.opts["logMode"][0]


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_cancel_discards_colour_limits_created_with_first_heatmap(mixed_plot):
    _main, plot, runs = mixed_plot
    dialog = plot.open_plot_appearance_dialog()
    add(dialog, runs["heatmap"], "heatmap")
    _added(plot, runs["heatmap"])
    plot.colorbar_scale_action.trigger()
    entry = plot.colorbar_range_entry
    entry.percent.setValue(72)
    _enter_limit(entry.fields["max"], 200)
    _enter_limit(entry.fields["min"], 100)
    assert plot._current_colorbar_levels() == (100, 200)
    dialog.reject()
    assert not plot.heatmaps and not plot.colorbar_scale_action.isVisible()

    plot.open_plot_appearance_dialog()
    add(dialog, runs["heatmap"], "heatmap")
    _added(plot, runs["heatmap"])
    plot.colorbar_scale_action.trigger()
    assert entry.state.automatic and entry.percent.value() == 100
    assert plot._current_colorbar_levels() == pytest.approx((10, 22))
    dialog.accept()


@pytest.mark.parametrize("exit_action", ["cancel", "escape", "close"])
def test_cancel_restores_membership_order_styles_and_axes(mixed_plot, monkeypatch, exit_action):
    _main, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    before_order = target.plot_item_order
    before_styles = [target.dataset_style(*entry) for entry in before_order]
    before_axes = dict(target.axis_options)
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    if dialog.swap_axes.isEnabled():
        dialog.swap_axes.click()
    for name, kind in (("other_line", "trace"), ("other_heatmap", "heatmap")):
        add(dialog, runs[name], kind)
        _added(target, runs[name])
    dialog._move_rows_to_position([dialog.table.rowCount() - 1], 0)
    row = next(row for row in range(dialog.table.rowCount()) if dialog._row_entry(row) == before_order[0])
    dialog.table.selectRow(row)
    dialog.remove_item_button.click()
    assert dialog.table.rowCount() == 2
    if exit_action == "cancel":
        dialog.appearance_buttons.button(qtw.QDialogButtonBox.StandardButton.Cancel).click()
    elif exit_action == "escape":
        QtTest.QTest.keyClick(dialog, QtCore.Qt.Key.Key_Escape)
    else:
        dialog.close()
    assert not dialog.isVisible()
    assert dialog.result() == qtw.QDialog.DialogCode.Rejected
    assert target.plot_item_order == before_order
    assert [target.dataset_style(*entry) for entry in target.plot_item_order] == before_styles
    assert target.axis_options == before_axes
    assert not target._closed
    _wait_for(lambda: not target.worker.running)


def test_ok_commits_added_and_removed_datasets(mixed_plot, monkeypatch):
    main, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    primary = target.plot_item_order[0]
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    add(dialog, runs["other_line"], "trace")
    _added(target, runs["other_line"])
    dialog.table.selectRow(next(row for row in range(dialog.table.rowCount()) if dialog._row_entry(row) == primary))
    dialog.remove_item_button.click()
    assert not target._closed
    dialog.appearance_buttons.button(qtw.QDialogButtonBox.StandardButton.Ok).click()
    replacement = main.windows[-1]
    _wait_for(lambda: not replacement.worker.running)
    assert target._closed
    assert len(replacement.plot_item_order) == 1
    assert replacement.param.name == runs["other_line"].name
    assert not replacement.__dict__.get("_plot_appearance_dialog")


def test_default_colour_map_is_a_staged_preference(precise_config):
    cfg = precise_config
    original = cfg.get("user_preference.bar_colour")
    dialog = PreferencesDialog(cfg)
    dialog.defaultColourMapButton.setValue("plasma")
    assert cfg.get("user_preference.bar_colour") == original
    dialog.reject()
    assert cfg.get("user_preference.bar_colour") == original
    dialog = PreferencesDialog(cfg)
    dialog.defaultColourMapButton.setValue("plasma")
    dialog.buttonBox.button(qtw.QDialogButtonBox.StandardButton.Ok).click()
    assert cfg.get("user_preference.bar_colour") == "plasma"


def test_cancel_prevents_deferred_addition_from_publishing(mixed_plot, monkeypatch):
    main, target, runs = mixed_plot
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    before = target.plot_item_order
    resumes = []

    def defer(_target, resume, **_kwargs):
        resumes.append(resume)
        return True

    monkeypatch.setattr(main, "_defer_trusted_plot_action", defer)
    add(dialog, runs["other_line"], "trace")
    assert resumes
    dialog.reject()
    for resume in list(resumes):
        resume()
    assert len(resumes) == 1
    assert target.plot_item_order == before


def test_default_colour_preference_keeps_existing_plot_map(mixed_plot):
    main, target, runs = mixed_plot
    original = target.current_colour_map_name()
    preferences = PreferencesDialog(target.config)
    preferences.preferencesApplied.connect(main.apply_current_settings)
    preferences.defaultColourMapButton.setValue("plasma")
    assert preferences.defaultColourMapButton.text() == "Plasma"
    assert preferences.apply_preferences()
    assert target.current_colour_map_name() == original
    main.openPlot(runs["other_heatmap"].guid)
    _wait_for(lambda: main.windows[-1] is not target and not main.windows[-1].worker.running)
    assert main.windows[-1].current_colour_map_name() == "plasma"
    preferences.close()


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
@pytest.mark.parametrize("navigation", ["pan", "auto"])
def test_heatmap_navigation_between_layout_passes(mixed_plot, navigation):
    _main, plot, _runs = mixed_plot
    plot.vb.setXRange(10, 15, padding=0)
    qtw.QApplication.processEvents()
    plot.toolbarCo_ord.toggleViewAction().trigger()
    qtw.QApplication.processEvents()
    assert plot.vb.viewRange()[0] == [10, 15]
    if navigation == "auto":
        plot.vb.autoRange()
    else:
        plot.vb.setXRange(1, 3, padding=0)
        plot.vb.sigRangeChangedManually.emit([True, False])
    changed = plot.vb.viewRange()[0]
    assert changed != [10, 15]
    qtw.QApplication.processEvents()
    assert plot.vb.viewRange()[0] == changed


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("x_side", "y_side", "axis"), [
    ("Bottom", "Left", 0), ("Top", "Left", 0), ("Bottom", "Right", 1),
    ("Top", "Right", 0), ("Top", "Right", 1),
])
def test_heatmap_link_between_layout_passes(mixed_plot, x_side, y_side, axis, reverse):
    main, plot, runs = mixed_plot
    main.openPlot(guid=runs["line"].guid)
    _wait_for(lambda: len(main.windows) == 2 and loaded(main.windows[-1]))
    peer = main.windows[-1]
    # Non-overlapping views replicate the range without a screen offset.
    peer.move(plot.x() + plot.width() + 100, plot.y() + plot.height() + 100)
    dialog = plot.open_plot_appearance_dialog()
    dialog.table.selectRow(0)
    dialog.heatmap_controls.x_axis.setCurrentText(x_side)
    dialog.heatmap_controls.y_axis.setCurrentText(y_side)
    dialog.accept()
    target = plot.axis_pair_viewbox(x_side, y_side)
    owner = plot.axis_pair_viewbox(x_side, "Left") if axis == 0 else plot.axis_pair_viewbox("Bottom", y_side)
    source, follower = (owner, peer.vb) if reverse else (peer.vb, owner)
    source.setRange(xRange=(10, 15), yRange=(10, 15), padding=0)
    follower.linkView(axis, source)
    qtw.QApplication.processEvents()
    plot.toolbarCo_ord.toggleViewAction().trigger()
    qtw.QApplication.processEvents()
    assert target.viewRange()[axis] == [10, 15]
    # The paired view converts the span to units per pixel and back. Use
    # endpoints that stay exact across different window sizes.
    peer.vb.setRange(xRange=(6, 8), yRange=(6, 8), padding=0)
    assert target.viewRange()[axis] == [6, 8]
    qtw.QApplication.processEvents()
    assert target.viewRange()[axis] == [6, 8]
    assert peer.vb.viewRange()[axis] == [6, 8]


@pytest.mark.parametrize("action", ["inherited", "layout", "new-link", "navigate-peer", "close-preview", "keep"])
def test_volume_preview_tracks_linked_range_edits(volume_main, tmp_path, monkeypatch, action):
    from qplot.windows._plot_drop_axes import DropAxisPlan

    window, errors = volume_main
    monkeypatch.setattr(DropAxisPlan, "approve", lambda *args: True)
    path = tmp_path / "linked-volume.db"
    runs = build_mixed_volume(path)
    original_files = _database_artifact_state(path)
    window.load_file(str(path))
    _wait_for(lambda: not window._database_load_active)
    window.openPlot(runs[1][0])
    _wait_for(lambda: len(window.windows) == 1 and loaded(window.windows[0]))
    window.openPlot(runs[2][0])
    _wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    original, peer = window.windows
    for plot in (original, peer):
        plot.vb.setXRange(1, 5, padding=0)
    if action != "new-link":
        _link_bottom(original, peer)
        original._plot_appearance_dialog.accept()
    dialog = original.open_plot_appearance_dialog()
    add(dialog, type("Volume", (), {"name": runs[3][1]})(), "heatmap")
    _wait_for(lambda: dialog.owner is not original and loaded(dialog.owner))
    preview = dialog.owner
    if action == "new-link":
        _link_bottom(preview, peer)
    preview.open_axis_scale_dialog("x")
    assert preview.vb.linkedView(0) is peer.vb
    assert peer.vb.viewRange()[0] == [1, 5]
    if action == "layout":
        # A toolbar can disappear when the volume colour scan completes.
        # Commit before the first deferred layout pass gets its turn.
        _wait_for(lambda: not preview.range_status.text())
        qtw.QApplication.processEvents()
        preview.toolbarCo_ord.setVisible(not preview.toolbarCo_ord.isVisible())
    _enter_limit(preview._axis_scale_controls["x"].maxText, 22)
    assert preview.vb.viewRange()[0][1] == 22
    qtw.QApplication.processEvents()
    # PyQtGraph aligns positions on screen, so unequal plot widths need
    # not produce identical limits on the two linked axes.
    changed = peer.vb.viewRange()[0]
    assert changed != [1, 5]
    if action == "navigate-peer":
        peer.vb.setXRange(3, 7, padding=0)
    if action == "keep":
        dialog.accept()
        assert original._closed and preview.vb.linkedView(0) is peer.vb
    else:
        if action == "close-preview":
            preview.close()
        else:
            dialog.reject()
        assert preview._closed and original.isVisible()
        assert original.vb.linkedView(0) is (None if action == "new-link" else peer.vb)
    qtw.QApplication.processEvents()
    assert not errors
    _assert_reader_artifact_invariant(path, original_files)
    expected = [3, 7] if action == "navigate-peer" else [1, 5]
    assert peer.vb.viewRange()[0] == (changed if action == "keep" else expected)


def test_volume_preview_keeps_approved_demoted_heatmap(volume_main, tmp_path, monkeypatch):
    from qplot.windows._plot_drop_axes import DropAxisPlan
    from tests.support.windows.differentiation_integration import (
        apply_operations,
        operation_option,
    )

    window, errors = volume_main
    monkeypatch.setattr(DropAxisPlan, "approve", lambda *args: True)
    path = tmp_path / "preview-units.db"
    runs = build_mixed_volume(path)
    window.load_file(str(path))
    _wait_for(lambda: not window._database_load_active)
    window.openPlot(runs[2][0])
    _wait_for(lambda: bool(window.windows) and loaded(window.windows[-1]))
    original = window.windows[-1]
    operation_option(original, "dz/dx").input.click()
    assert apply_operations(original)[1:] == ([True], [])
    assert original.display_param.unit == "A/V"
    editor = original.open_plot_appearance_dialog()
    add(editor, type("Volume", (), {"name": runs[3][1]})(), "heatmap")
    _wait_for(lambda: editor.owner is not original and loaded(editor.owner))
    replacement = editor.owner
    editor.accept()
    replacement.refresh_secondary_heatmaps()
    layer, = (item for item in replacement.heatmaps.values() if item is not replacement)
    assert layer.compatibility_error is None
    assert layer.geometry is not None
    assert not errors


def test_keep_volume_preview_after_original_source_retires(volume_main, tmp_path, monkeypatch):
    from qplot.windows._plot_drop_axes import DropAxisPlan

    window, errors = volume_main
    monkeypatch.setattr(DropAxisPlan, "approve", lambda *args: True)
    path = tmp_path / "retired-preview.db"
    runs = build_mixed_volume(path)
    window.load_file(str(path))
    _wait_for(lambda: not window._database_load_active)
    window.openPlot(runs[1][0])
    _wait_for(lambda: bool(window.windows) and loaded(window.windows[-1]))
    original = window.windows[-1]
    editor = original.open_plot_appearance_dialog()
    add(editor, type("Volume", (), {"name": runs[3][1]})(), "heatmap")
    _wait_for(lambda: editor.owner is not original and loaded(editor.owner))
    replacement = editor.owner
    replacement.detach_secondary_sources(lambda key: key == original.dataset_key)
    original.close()

    def retired():
        qtw.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        return sip.isdeleted(original)

    _wait_for(retired)
    editor.accept()
    assert replacement.isVisible()
    assert not editor.isVisible()
    assert not errors


def test_volume_preview_keeps_distinct_cuts_of_one_measurement(volume_main, tmp_path, monkeypatch):
    from qplot.windows._plot_drop_axes import DropAxisPlan, plan_drop_axes

    window, errors = volume_main
    monkeypatch.setattr(DropAxisPlan, "approve", lambda *args: True)
    path = tmp_path / "preview-cuts.db"
    runs = build_mixed_volume(path)
    window.load_file(str(path))
    _wait_for(lambda: not window._database_load_active)
    window.openPlot(runs[2][0])
    _wait_for(lambda: bool(window.windows) and loaded(window.windows[-1]))
    host = window.windows[-1]
    cuts = []
    for index in range(2):
        host.z_index = [index, 0]
        host.openSweep("h")
        cut = window.windows[-1]
        _wait_for(lambda cut=cut: loaded(cut))
        assert host.add_preview_trace(cut, plan_drop_axes(host, cut))
        cuts.append(host.plot_item_order[0])
    assert cuts[0] != cuts[1]
    editor = host.open_plot_appearance_dialog()
    assert editor.select_trace(cuts[0][1])
    editor.remove_item_button.click()
    add(editor, type("Volume", (), {"name": runs[3][1]})(), "heatmap")
    _wait_for(lambda: editor.owner is not host and loaded(editor.owner))
    replacement = editor.owner
    editor.accept()
    assert cuts[0] not in replacement.plot_item_order
    assert cuts[1] in replacement.plot_item_order
    assert not errors


@pytest.mark.parametrize(("name", "kind"), [("other_line", "trace"), ("other_heatmap", "heatmap")])
def test_cancel_during_axis_approval_abandons_overlay(mixed_plot, monkeypatch, name, kind):
    from qplot.windows._plot_drop_axes import DropAxisPlan

    _window, original, runs = mixed_plot
    before = original.plot_item_order
    dialog = original.open_plot_appearance_dialog()
    approvals = []

    def approve(_plan, _target, source):
        approvals.append(source)
        dialog.reject()
        return True

    monkeypatch.setattr(DropAxisPlan, "approve", approve)
    add(dialog, runs[name], kind)
    _wait_for(lambda: bool(approvals))
    assert original.plot_item_order == before
    assert not dialog.isVisible()


@pytest.mark.parametrize("stage", ["before_volume", "during_approval"])
def test_volume_preview_keeps_intervening_addition_and_original_edit(volume_main, tmp_path, monkeypatch, stage):
    from qplot.windows._plot_drop_axes import DropAxisPlan

    window, errors = volume_main
    path = tmp_path / "overlapping.db"
    runs = build_mixed_volume(path)
    window.load_file(str(path))
    _wait_for(lambda: not window._database_load_active)
    for count, dimension in enumerate((2, 1), start=1):
        window.openPlot(runs[dimension][0])
        _wait_for(lambda count=count: len(window.windows) == count and loaded(window.windows[-1]))
    original, line = window.windows
    opening = original.plot_item_order
    dialog = original.open_plot_appearance_dialog()
    requests = []
    submit = window.add_heatmap_to_plot

    def delay(*args, **kwargs):
        requests.append(lambda: submit(*args, **kwargs))

    def approve(_plan, _target, source):
        if stage == "during_approval" and source.param.name == runs[3][1]:
            add(dialog, type("Line", (), {"name": runs[1][1]})(), "trace")
        return True

    monkeypatch.setattr(window, "add_heatmap_to_plot", delay)
    monkeypatch.setattr(DropAxisPlan, "approve", approve)
    add(dialog, type("Volume", (), {"name": runs[3][1]})(), "heatmap")
    assert len(requests) == 1
    if stage == "before_volume":
        add(dialog, type("Line", (), {"name": runs[1][1]})(), "trace")
        assert len(original.plot_item_order) == 2
    requests[0]()
    _wait_for(lambda: any(plot not in (original, line) and loaded(plot) for plot in window.windows))
    assert dialog.owner is not original
    assert len(dialog.owner.plot_item_order) == 3
    dialog.reject()
    assert window.windows == [original, line]
    assert original.isVisible()
    assert original.plot_item_order == opening
    assert not errors


@pytest.mark.parametrize("editor", ["open", "accept", "cancel", "absent"])
def test_grouped_drop_follows_volume_while_settings_finish(volume_main, tmp_path, monkeypatch, editor):
    from qplot.windows._plot_drop_axes import DropAxisPlan

    window, errors = volume_main
    monkeypatch.setattr(DropAxisPlan, "approve", lambda *args: True)
    path = tmp_path / "grouped.db"
    runs = build_mixed_volume(path)
    window.load_file(str(path))
    _wait_for(lambda: window.run_selection.run_id is not None)
    window.openPlot(runs[2][0])
    _wait_for(lambda: bool(window.windows) and loaded(window.windows[-1]))
    original = window.windows[-1]
    before = original.plot_item_order
    dialog = original.open_plot_appearance_dialog() if editor != "absent" else None
    window.add_dropped_previews_to_plot(original, [
        {"guid": runs[dimension][0], "parameter": runs[dimension][1]} for dimension in (3, 1)
    ])
    if editor == "cancel":
        dialog.reject()
    elif editor == "accept":
        dialog.accept()
    _wait_for(lambda: not window.plot_launches.pending)
    assert not errors
    if editor != "cancel":
        successor = original.drop_target()
        assert successor is not None and successor is not original
        _wait_for(lambda: loaded(successor))
        assert {successor.plot_source(*entry).param.name for entry in successor.plot_item_order} == {
            runs[dimension][1] for dimension in (1, 2, 3)
        }
        if editor == "open":
            assert dialog.owner is successor
            dialog.reject()
        else:
            assert original.is_closed
            assert window.windows == [successor]
            return
    assert original.isVisible()
    assert original.plot_item_order == before
    assert window.windows == [original]


def test_cancel_during_axis_approval_abandons_volume_preview(volume_main, tmp_path, monkeypatch):
    from qplot.windows._plot_drop_axes import DropAxisPlan

    window, errors = volume_main
    runs = build_mixed_volume(tmp_path / "approval.db")
    window.load_file(str(tmp_path / "approval.db"))
    _wait_for(lambda: not window._database_load_active)
    window.openPlot(runs[1][0])
    _wait_for(lambda: bool(window.windows) and loaded(window.windows[-1]))
    original = window.windows[-1]
    original_order = original.plot_item_order
    dialog = original.open_plot_appearance_dialog()
    approvals = []

    def approve(_plan, _owner, replacement):
        approvals.append(replacement)
        dialog.reject()
        return True

    monkeypatch.setattr(DropAxisPlan, "approve", approve)
    add(dialog, type("Volume", (), {"name": runs[3][1]})(), "heatmap")
    _wait_for(lambda: bool(approvals))
    assert window.windows == [original]
    assert original.isVisible()
    assert original.plot_item_order == original_order
    assert not dialog.isVisible()
    assert not errors


@pytest.mark.parametrize("commit", [False, True])
def test_volume_addition_is_a_cancellable_preview(volume_main, tmp_path, monkeypatch, commit):
    from qplot.windows._plot_drop_axes import DropAxisPlan

    window, errors = volume_main
    monkeypatch.setattr(DropAxisPlan, "approve", lambda *args: True)
    runs = build_mixed_volume(tmp_path / "appearance-volume.db")
    window.load_file(str(tmp_path / "appearance-volume.db"))
    _wait_for(lambda: not window._database_load_active)
    window.openPlot(runs[1][0])
    _wait_for(lambda: bool(window.windows) and loaded(window.windows[-1]))
    original = window.windows[-1]
    original_order = original.plot_item_order
    original.open_plot_appearance_dialog()
    dialog = original._plot_appearance_dialog
    add(dialog, type("Volume", (), {"name": runs[3][1]})(), "heatmap")
    _wait_for(lambda: dialog.owner is not original)
    replacement = dialog.owner
    assert replacement is not original
    _wait_for(lambda: loaded(replacement))
    assert not original._closed
    assert not original.isVisible()
    release = threading.Event()
    retiring = original if commit else replacement
    task = start_export_task(retiring, title="Plot data", destination=tmp_path / "preview.csv",
                             writer=lambda *_args: release.wait(20))
    confirmations = []
    def confirm(_parent, _title, message, *, affirmative):
        confirmations.append((affirmative, message))
        return len(confirmations) == 2
    monkeypatch.setattr("qplot.windows._mixed_appearance.confirm_action", confirm)
    finish = dialog.accept if commit else dialog.close
    try:
        finish()
        assert dialog.isVisible() and not retiring._closed and not task.cancelled
        finish()
        assert task.cancelled and len(confirmations) == 2
        assert all("1 unfinished export." in message for _action, message in confirmations)
    finally:
        release.set()
        _wait_for(lambda: task.done)
    if commit:
        assert original._closed
        assert window.windows == [replacement]
    else:
        assert not original._closed
        assert original.isVisible()
        assert original.plot_item_order == original_order
        assert window.windows == [original]
        assert replacement._closed
    assert not dialog.isVisible()
    assert not errors


@pytest.mark.parametrize("mode", ["volume", "slice", "locked"])
def test_cancel_restores_volume_colour_scope(volume_main, tmp_path, mode):
    window, errors = volume_main
    runs = build_mixed_volume(tmp_path / "appearance-scope.db")
    window.load_file(str(tmp_path / "appearance-scope.db"))
    _wait_for(lambda: not window._database_load_active)
    window.openPlot(runs[3][0])
    _wait_for(lambda: bool(window.windows) and loaded(window.windows[-1]) and window.windows[-1]._range_complete)
    plot = window.windows[-1]
    plot.color_mode.setCurrentIndex(plot.color_mode.findData("slice"))
    plot.colorbar_range_entry.percent.setValue(91)
    plot.color_mode.setCurrentIndex(plot.color_mode.findData(mode))
    last_auto = plot._last_auto_mode
    plot.open_plot_appearance_dialog()
    dialog = plot._plot_appearance_dialog
    plot.open_colorbar_scale_dialog()
    plot.colour_source_buttons["slice"].click()
    plot.colorbar_range_entry.percent.setValue(74)
    plot.colour_source_buttons["volume"].click()
    dialog.reject()
    assert plot._color_mode == mode
    assert plot._last_auto_mode == last_auto
    assert plot.color_mode.currentData() == mode
    assert plot.colour_source_buttons[last_auto].isChecked()
    plot.colour_source_buttons["slice"].click()
    assert plot.colorbar_range_entry.percent.value() == 91
    assert not plot.colorbar_scale_dialog.isVisible()
    assert not errors
