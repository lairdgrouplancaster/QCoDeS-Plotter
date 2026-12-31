
from PyQt6 import QtCore, QtTest

from qplot.windows._plot2d_layers import (
    _HeatmapAppearanceDialog,
)
from tests.support.windows.heatmap_appearance import (
    _Host as _Host,
)
from tests.support.windows.heatmap_appearance import (
    _key as _key,
)
from tests.support.windows.heatmap_appearance import (
    _Layer as _Layer,
)
from tests.support.windows.heatmap_appearance import (
    _retire_appearance_widgets as _retire_appearance_widgets,
)
from tests.support.windows.native_transform_labels import (
    no_callback_errors as _no_callback_errors_fixture,
)

no_callback_errors = _no_callback_errors_fixture


def test_heatmap_appearance_matches_trace_dialog_structure_with_image_preview(no_callback_errors):
    host = _Host()
    overlay_key = _key("overlay-guid", "overlay")
    overlay = _Layer(overlay_key)
    host.heatmaps[overlay_key] = overlay
    dialog = _HeatmapAppearanceDialog(host)
    try:
        dialog.refresh_rows()

        assert dialog.windowTitle() == "Heatmap appearance"
        assert dialog.table.columnCount() == 3
        assert [
            dialog.table.horizontalHeaderItem(index).text()
            for index in range(3)
        ] == ["ID", "Preview", "Measurement"]
        assert dialog.table.rowCount() == 2
        assert not dialog.table.item(0, dialog._COL_PREVIEW).icon().isNull()
        assert not dialog.table.item(1, dialog._COL_PREVIEW).icon().isNull()
        assert dialog.color_scale_button.text() == "Viridis"
        assert "Choose colour map" in dialog.color_scale_button.accessibleName()
        assert dialog.x_axis.currentText() == "Bottom"
        assert dialog.y_axis.currentText() == "Left"
        assert dialog.x_axis.isEnabled()
        assert dialog.y_axis.isEnabled()

        dialog.color_scale_button.click()
        chooser = dialog.colour_map_dialog
        assert chooser.isVisible()
        assert chooser.windowTitle() == "Choose colour map"
        chooser.picker.table.selectRow(chooser.picker.row_for_name("plasma"))
        assert host.current_colour_map_name() == "plasma"
        chooser.accept()
        assert dialog.color_scale_button.text() == "Plasma"
    finally:
        _retire_appearance_widgets(host, dialog)


def test_heatmap_appearance_applies_visibility_opacity_order_and_axis_swap(no_callback_errors):
    host = _Host()
    overlay_key = _key("overlay-guid", "overlay")
    overlay = _Layer(overlay_key)
    host.heatmaps[overlay_key] = overlay
    dialog = _HeatmapAppearanceDialog(host)
    try:
        dialog.refresh_rows()
        assert dialog.select_heatmap(overlay_key)

        dialog.opacity_slider.setValue(37)
        dialog.visible.setChecked(False)

        assert overlay.opacity == 0.37
        assert not overlay.visible

        QtTest.QTest.keyClick(dialog.opacity, QtCore.Qt.Key.Key_Up)
        assert dialog.opacity_slider.value() == 38
        assert overlay.opacity == 0.38
        QtTest.QTest.keyClick(dialog.opacity, QtCore.Qt.Key.Key_Down)
        assert dialog.opacity_slider.value() == 37
        assert overlay.opacity == 0.37

        dialog.x_axis.setItemText(dialog.x_axis.findText("Top"), "Upper")
        dialog.y_axis.setItemText(dialog.y_axis.findText("Right"), "Outer")
        dialog.x_axis.setCurrentText("Upper")
        dialog.y_axis.setCurrentText("Outer")
        assert host.heatmap_style(overlay_key).x_axis == "Top"
        assert host.heatmap_style(overlay_key).y_axis == "Right"

        dialog._move_rows_to_position([0], 2)
        assert list(host.heatmaps) == [overlay_key, host._trace_key]
        assert overlay.image.zValue() < host.image.zValue()

        dialog.swap_axes.setChecked(True)
        assert host.axis_options == {"x": "gate", "y": "field"}
        assert host._heatmap_axis_sides(overlay) == ("Top", "Right")
        assert host.refreshes == [True]
    finally:
        _retire_appearance_widgets(host, dialog)


def test_heatmap_appearance_add_and_remove_use_owner_lifecycle_hooks(no_callback_errors, monkeypatch):
    host = _Host()
    candidate_key = _key("candidate-guid", "candidate")
    monkeypatch.setattr(host, "available_heatmap_candidates", lambda: [("ID:3 candidate", candidate_key)])
    added = []
    removed = []

    def add_heatmap(label, key):
        added.append((label, key))
        host.heatmaps[key] = _Layer(key, label)
        return True

    def remove_heatmap(label="", trace_key=None):
        removed.append((label, trace_key))
        host.heatmaps.pop(trace_key)
        return True

    host.add_heatmap_from_dialog = add_heatmap
    host.remove_heatmap = remove_heatmap
    dialog = _HeatmapAppearanceDialog(host)
    try:
        dialog.refresh_rows()
        dialog.add_heatmap_combo.setCurrentIndex(
            dialog.add_heatmap_combo.findData(candidate_key)
        )
        dialog.add_heatmap_button.click()

        assert added == [("ID:3 candidate", candidate_key)]
        assert dialog._selected_keys() == [candidate_key]
        assert dialog.remove_heatmap_button.isEnabled()

        dialog.remove_heatmap_button.click()

        assert removed == [("ID:3 candidate", candidate_key)]
        assert candidate_key not in host.heatmaps
        assert dialog.table.rowCount() == 1
    finally:
        _retire_appearance_widgets(host, dialog)
