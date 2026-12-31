"""Editing one Appearance property preserves each selected dataset's others."""

from dataclasses import asdict, replace

import numpy as np
import pytest
from PyQt6 import QtCore, QtGui, QtTest
from PyQt6 import QtWidgets as qtw

from qplot.configuration.trace import TRACE_STYLE_KEY
from qplot.windows._plot_data_viewbox import coordinate_viewbox
from tests.support.windows.appearance_numeric_keyboard import (
    _replace_text,
    _select_line,
)
from tests.support.windows.appearance_numeric_keyboard import (
    trace_editor as _trace_editor,
)
from tests.support.windows.appearance_numeric_keyboard import (
    typed_run_window as _typed_run_window,
)
from tests.support.windows.mixed_plot_drops import _added, _drop, _wait_for
from tests.support.windows.mixed_plot_drops import mixed_plot as _mixed_plot
from tests.support.windows.plot_integration import export_real_plot_csv

trace_editor = _trace_editor
typed_run_window = _typed_run_window
mixed_plot = _mixed_plot


def test_relabelled_axes_still_assign_the_selected_side(mixed_plot):
    _window, host, _runs = mixed_plot
    [(kind, key)] = host.plot_item_order
    dialog = host.open_plot_appearance_dialog(key, kind=kind)
    controls = dialog if kind == "trace" else dialog.heatmap_controls
    original = host.dataset_style(kind, key)
    for combo in (controls.x_axis, controls.y_axis):
        combo.setItemText(0, "Primary")
        combo.setItemText(1, "Secondary")
    assert host.dataset_style(kind, key) == original
    controls.x_axis.setCurrentIndex(1)
    controls.y_axis.setCurrentIndex(1)
    assert host.dataset_style(kind, key) == replace(original, x_axis="Top", y_axis="Right")
    dialog.reject()
    assert host.dataset_style(kind, key) == original


def test_relabelled_drawing_choices_match_the_schema_and_rendered_trace(trace_editor):
    host, dialog, lines = trace_editor
    key = _select_line(host, dialog, lines[0])
    names = host.config.schema_for(TRACE_STYLE_KEY)["enum"]
    assert [dialog.line_style.itemData(i) for i in range(dialog.line_style.count())] == names
    # The first label deliberately collides with another option's key.
    dialog.line_style.setItemText(0, "Dot")
    pen_styles = (QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenStyle.DashLine,
                  QtCore.Qt.PenStyle.DotLine, QtCore.Qt.PenStyle.DashDotLine)
    for index, (name, pen) in enumerate(zip(names, pen_styles, strict=True)):
        dialog.line_style.setCurrentIndex(index)
        assert host.trace_style(key).line_style == dialog.line_style.currentData() == name
        assert lines[0].opts["pen"].style() == pen
    dialog.marker_enable.setChecked(True)
    dialog.marker_symbol.setItemText(0, "s")
    dialog.marker_symbol.setCurrentIndex(dialog.marker_symbol.findData("s"))
    assert dialog.marker_symbol.currentData() == lines[0].opts["symbol"] == "s"


def test_relabelled_trace_picker_uses_the_key_for_axis_and_custom_colour(trace_editor, monkeypatch):
    host, _dialog, lines = trace_editor
    key = next(key for key, line in host.lines.items() if line is lines[1])
    picker = next(row for row in host.option_boxes if row.option_box.currentData() == key)
    picker.axis_side.setItemText(1, "Secondary")
    picker.axis_side.setCurrentIndex(1)
    assert host.trace_style(key).y_axis == "Right"
    assert lines[1].side == "right"

    colour = picker.color_box
    calls = []

    def choose(**kwargs):
        calls.append(kwargs["parent"])
        return QtGui.QColor("#123456")

    monkeypatch.setattr(qtw.QColorDialog, "getColor", choose)
    custom = colour.findText("Custom")
    colour.setItemText(1, "Custom")
    colour.activated.emit(1)
    assert not calls
    assert host.trace_style(key).line_color == colour.itemData(1).name()
    colour.setItemText(custom, "Choose…")
    colour.activated.emit(custom)
    assert calls == [colour]
    assert host.trace_style(key).line_color == "#123456"


def test_mixed_feedback_and_revert_preserve_individual_styles(trace_editor, qapplication, tmp_path):
    host, dialog, lines = trace_editor
    initial = {key: host.trace_style(key) for key in host.lines}
    dialog.grab().save(str(tmp_path / "appearance.png"))
    keys = _prepare_traces(host, dialog, lines, "line_width", multiple=True)
    assert "Mixed" in dialog.selection_summary.text()
    assert dialog.selection_summary.text() == "<b>2 traces selected</b> · Mixed values"
    assert "Line width" in dialog.selection_summary.toolTip()
    assert dialog.line_width.lineEdit().text() == "—"
    assert "Mixed" in dialog.line_width.accessibleDescription()
    assert dialog.line_width.lineEdit().placeholderText() == "—"
    dialog.line_width.setValue(5.5)
    assert all(host.trace_style(key).line_width == 5.5 for key in keys)
    host.set_dataset_property("trace", keys[1], "visible", False)
    dialog.refresh_rows()
    hidden_row = next(row for row in range(dialog.table.rowCount())
                      if dialog._row_entry(row) == ("trace", keys[1]))
    hidden_name = dialog.table.item(hidden_row, dialog._COL_MEASUREMENT)
    assert hidden_name.font().strikeOut()
    assert "Hidden" in hidden_name.toolTip()
    assert hidden_name.flags() & QtCore.Qt.ItemFlag.ItemIsEnabled
    assert hidden_name.flags() & QtCore.Qt.ItemFlag.ItemIsSelectable
    assert dialog.visible.checkState() == QtCore.Qt.CheckState.PartiallyChecked
    dialog.visible.click()
    assert all(host.trace_style(key).visible for key in keys)
    assert all(not dialog.table.item(row, dialog._COL_MEASUREMENT).font().strikeOut()
               for row in range(dialog.table.rowCount()))
    dialog.reject()
    qapplication.processEvents()
    assert {key: host.trace_style(key) for key in host.lines} == initial
    host.open_export_dialog()
    exporter = host.widget.scene().exportDialog
    qapplication.processEvents()
    exporter.grab().save(str(tmp_path / "export.png"))
    assert exporter.currentExporter.parameters().opts["title"] == "Export options"
    assert exporter.currentExporter.parameters().child("width").opts["title"] == "Width (px)"
    exporter.close()


_TRACE_EDITS = [
    ("line_enable", "line_enabled", False),
    ("line_color", "line_color", "#2ca02c"),
    ("line_width", "line_width", 4.5),
    ("line_style", "line_style", "Dot"),
    ("marker_enable", "markers_enabled", True),
    ("marker_color", "markers_color", "#2ca02c"),
    ("marker_symbol", "markers_symbol", "s"),
    ("marker_size", "markers_size", 14.5),
    ("x_axis", "x_axis", "Bottom"),
    ("y_axis", "y_axis", "Left"),
    ("visible", "visible", False),
    ("opacity", "opacity", .61),
]


def _prepare_traces(host, dialog, lines, field, multiple):
    keys = [next(key for key, item in host.lines.items() if item is line) for line in lines]
    markers = field.startswith("marker_") and field != "marker_enable"
    host.set_trace_style(keys[0], replace(
        host.trace_style(keys[0]), line_color="#1f77b4", line_width=2., line_style="Solid",
        markers_enabled=markers, markers_color="#1f77b4", markers_size=10., markers_symbol="o",
        x_axis="Bottom", y_axis="Left", opacity=1., visible=True,
    ))
    host.set_trace_style(keys[1], replace(
        host.trace_style(keys[1]), line_color="#ff7f0e", line_width=7.5, line_style="Dash",
        markers_enabled=markers, markers_color="#d62728", markers_size=12.5, markers_symbol="+",
        x_axis="Top", y_axis="Right", opacity=.37, visible=True,
    ))
    dialog.refresh_rows()
    if multiple:
        _select_line(host, dialog, lines[0])
        _select_line(host, dialog, lines[1], QtCore.Qt.KeyboardModifier.ControlModifier)
    else:
        _select_line(host, dialog, lines[1])
    assert len(dialog.table.selectionModel().selectedRows()) == (2 if multiple else 1)
    return keys


def _edit_widget(widget, value):
    ancestor = widget.parentWidget()
    while ancestor is not None:
        if isinstance(ancestor, qtw.QScrollArea):
            ancestor.ensureWidgetVisible(widget)
            qtw.QApplication.processEvents()
            break
        ancestor = ancestor.parentWidget()
    if isinstance(widget, qtw.QCheckBox):
        assert widget.isChecked() != value
        QtTest.QTest.mouseClick(widget, QtCore.Qt.MouseButton.LeftButton)
    elif isinstance(widget, qtw.QComboBox):
        index = widget.findData(value)
        assert index >= 0
        assert widget.currentIndex() != index
        widget.setFocus()
        QtTest.QTest.keyClick(widget, QtCore.Qt.Key.Key_Home)
        for _ in range(index):
            QtTest.QTest.keyClick(widget, QtCore.Qt.Key.Key_Down)
    else:
        editor = _replace_text(widget, value)
        QtTest.QTest.keyClick(editor, QtCore.Qt.Key.Key_Return)
    qtw.QApplication.processEvents()


@pytest.mark.parametrize("multiple", [False, True], ids=["single", "multiple"])
@pytest.mark.parametrize("field,property_name,value", _TRACE_EDITS)
def test_trace_edit_preserves_unedited_properties(
    trace_editor, field, property_name, value, multiple,
):
    host, dialog, lines = trace_editor
    keys = _prepare_traces(host, dialog, lines, field, multiple)
    before = [asdict(host.trace_style(key)) for key in keys]
    _edit_widget(getattr(dialog, field), round(value * 100) if field == "opacity" else value)
    for index, (key, original) in enumerate(zip(keys, before, strict=True)):
        expected = dict(original)
        if multiple or index == 1:
            expected[property_name] = value
        style = host.trace_style(key)
        assert asdict(style) == expected
        assert coordinate_viewbox(lines[index].getViewBox()) is host.axis_pair_viewbox(style.x_axis, style.y_axis)


@pytest.mark.parametrize("accept", [False, True], ids=["cancel", "accept"])
@pytest.mark.parametrize("multiple", [False, True], ids=["single", "multiple"])
def test_custom_trace_color_preserves_other_properties_and_csv(
    trace_editor, multiple, accept, tmp_path, monkeypatch,
):
    host, dialog, lines = trace_editor
    keys = _prepare_traces(host, dialog, lines, "line_color", multiple)
    before = [asdict(host.trace_style(key)) for key in keys]
    before_csv = tmp_path / "before.csv"
    after_csv = tmp_path / "after.csv"
    assert export_real_plot_csv(monkeypatch, host, before_csv)
    state = {}
    timer = QtCore.QTimer()
    deadline = QtCore.QTimer()

    def choose():
        chooser = qtw.QApplication.activeModalWidget()
        if not isinstance(chooser, qtw.QColorDialog):
            return
        timer.stop()
        state["opened"] = True
        chooser.setCurrentColor(QtGui.QColor("#123456"))
        button = chooser.findChild(qtw.QDialogButtonBox).button(
            qtw.QDialogButtonBox.StandardButton.Ok if accept
            else qtw.QDialogButtonBox.StandardButton.Cancel
        )
        QtTest.QTest.mouseClick(button, QtCore.Qt.MouseButton.LeftButton)

    def abort():
        state["timeout"] = True
        chooser = qtw.QApplication.activeModalWidget()
        if isinstance(chooser, qtw.QDialog):
            chooser.reject()

    timer.timeout.connect(choose)
    deadline.setSingleShot(True)
    deadline.timeout.connect(abort)
    try:
        timer.start(10)
        deadline.start(10_000)
        dialog.line_color.setCurrentIndex(dialog.line_color.findText("Custom"))
    finally:
        timer.stop()
        deadline.stop()
    assert state == {"opened": True}
    for index, (key, original) in enumerate(zip(keys, before, strict=True)):
        expected = dict(original)
        if accept and (multiple or index == 1):
            expected["line_color"] = "#123456"
        assert asdict(host.trace_style(key)) == expected
    assert export_real_plot_csv(monkeypatch, host, after_csv)
    assert before_csv.read_bytes() == after_csv.read_bytes()


def _select_heatmap(dialog, key, modifier=QtCore.Qt.KeyboardModifier.NoModifier):
    row = next(row for row in range(dialog.table.rowCount())
               if dialog._row_entry(row) == ("heatmap", key))
    item = dialog.table.item(row, 0)
    dialog.table.scrollToItem(item)
    qtw.QApplication.processEvents()
    QtTest.QTest.mouseClick(dialog.table.viewport(), QtCore.Qt.MouseButton.LeftButton,
                           modifier, dialog.table.visualItemRect(item).center())
    qtw.QApplication.processEvents()


@pytest.mark.parametrize("field,value", [("visible", False), ("opacity", .61),
                                        ("x_axis", "Bottom"), ("y_axis", "Left")])
@pytest.mark.parametrize("multiple", [False, True], ids=["single", "multiple"])
def test_heatmap_edit_preserves_unedited_properties(
    mixed_plot, monkeypatch, field, value, multiple,
):
    window, host, runs = mixed_plot
    assert window._database_access_mode == "trusted_live"
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    if host.operation_kind == "plot1d":
        _drop(host, runs["heatmap"])
        first = _added(host, runs["heatmap"])
    else:
        first = host
    _drop(host, runs["other_heatmap"])
    second = _added(host, runs["other_heatmap"])
    _wait_for(lambda: not second.from_win.worker.running)
    layers = [first, second]
    keys = [next(key for key, item in host.heatmaps.items() if item is layer) for layer in layers]
    grids = [np.array(layer.dataGrid if layer is host else layer.data_grid, copy=True)
             for layer in layers]
    # Opacity edits must not also reveal a separately hidden layer.
    host.set_heatmap_style(keys[0], replace(
        host.heatmap_style(keys[0]), x_axis="Bottom", y_axis="Left", opacity=1., visible=field != "opacity",
    ))
    host.set_heatmap_style(keys[1], replace(
        host.heatmap_style(keys[1]), x_axis="Top", y_axis="Right", opacity=.37, visible=True,
    ))
    dialog = host.open_plot_appearance_dialog()
    if multiple:
        _select_heatmap(dialog, keys[0])
        _select_heatmap(dialog, keys[1], QtCore.Qt.KeyboardModifier.ControlModifier)
    else:
        _select_heatmap(dialog, keys[1])
    before = [asdict(host.heatmap_style(key)) for key in keys]
    _edit_widget(getattr(dialog.heatmap_controls, field),
                 round(value * 100) if field == "opacity" else value)
    for index, (layer, original) in enumerate(zip(layers, before, strict=True)):
        expected = dict(original)
        if multiple or index == 1:
            expected[field] = value
        assert asdict(host.heatmap_style(keys[index])) == expected
        actual = layer.dataGrid if layer is host else layer.data_grid
        np.testing.assert_array_equal(actual, grids[index])
