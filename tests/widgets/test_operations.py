import unittest
from dataclasses import replace
from decimal import Decimal
from typing import get_args
from unittest.mock import patch

import numpy as np
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from qplot.tools.operation_registry import (
    COMMON_OPERATION_SPECS,
    PLOT_OPERATION_SPECS,
    OperationKind,
    OperationSpec,
    OperationValidationError,
    operation_specs_for,
)
from qplot.windows._widgets.operations import (
    draggableListWidget,
    operations_options_1d,
    operations_options_2d,
    operations_widget,
    rowItem,
)
from qplot.windows._widgets.toolbar import QDock_context


class OperationsPanelTestCase(unittest.TestCase):
    def test_limits_reject_group_separators(self):
        for spec in COMMON_OPERATION_SPECS:
            row = rowItem(spec)
            row.input.setText("1,000")
            with self.assertRaises(OperationValidationError):
                row.validated_output()
            self.assertFalse(row.input.hasAcceptableInput())

    def _panel(self, panel_type):
        main = qtw.QMainWindow()
        main.oper_dock = QDock_context("Data operations", main)
        panel = panel_type(main)
        # Stand in for a display which immediately accepts every valid request.
        panel.requested.connect(panel.accept_state)
        return main, panel

    def _option(self, widget, label):
        for index in range(widget.list_options.count()):
            item = widget.list_options.item(index)
            if item.label == label:
                return item
        raise self.failureException(f"Operation option not found: {label}")

    def test_internal_drag_uses_viewport_coordinates_and_preserves_the_last_row(self):
        operations = draggableListWidget()
        self.addCleanup(operations.deleteLater)
        operations.addItems(["Limit Maximum", "Differentiate"])
        operations.setCurrentRow(1)
        operations.show()
        first = operations.visualItemRect(operations.item(0)).center()
        below = operations.viewport().rect().bottomLeft()
        self.assertIs(operations.itemAt(first), operations.item(0))
        self.assertIsNone(operations.itemAt(below))
        mime = QtCore.QMimeData()

        def drag_at(point):
            event = QtGui.QDragMoveEvent(
                point, QtCore.Qt.DropAction.MoveAction, mime,
                QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier,
            )
            event.accept()
            operations.dragMoveEvent(event)
            return event

        with patch.object(qtw.QListWidget, "dragMoveEvent") as forward:
            allowed_move = drag_at(first)
            forward.assert_called_once_with(allowed_move)
            forward.reset_mock()
            self.assertFalse(drag_at(below).isAccepted())
            forward.assert_not_called()

    def test_drag_below_the_following_operation_allows_moving_down(self):
        operations = draggableListWidget()
        self.addCleanup(operations.deleteLater)
        # Constructed events have no native drag source. Use the standard Qt
        # list MIME data so the view still calculates its actual drop indicator.
        operations.setDragDropMode(qtw.QAbstractItemView.DragDropMode.DragDrop)
        operations.addItems(["Limit Maximum", "Differentiate", "Limit Minimum"])
        operations.setCurrentRow(0)
        operations.show()
        mime = operations.mimeData([operations.currentItem()])
        drag = (QtCore.Qt.DropAction.MoveAction, mime, QtCore.Qt.MouseButton.LeftButton,
                QtCore.Qt.KeyboardModifier.NoModifier)
        successor = operations.visualItemRect(operations.item(1))
        below = QtCore.QPoint(successor.center().x(), successor.bottom() - 1)
        above = QtCore.QPoint(below.x(), successor.top() + 1)
        enter = QtGui.QDragEnterEvent(below, *drag)
        operations.viewportEvent(enter)
        self.assertTrue(enter.isAccepted())

        move_down = QtGui.QDragMoveEvent(below, *drag)
        operations.viewportEvent(move_down)
        self.assertTrue(move_down.isAccepted())
        self.assertEqual(operations.dropIndicatorPosition(), operations.DropIndicatorPosition.BelowItem)

        stay_in_place = QtGui.QDragMoveEvent(above, *drag)
        operations.viewportEvent(stay_in_place)
        self.assertFalse(stay_in_place.isAccepted())

    def test_operations_panel_layout_is_installed_once(self):
        messages = []

        def handler(_mode, _context, message):
            messages.append(message)

        main = qtw.QMainWindow()
        main.oper_dock = QDock_context("Data operations", main)

        previous = QtCore.qInstallMessageHandler(handler)
        try:
            widget = operations_options_1d(main)
            main.oper_dock.addWidget(widget)
        finally:
            QtCore.qInstallMessageHandler(previous)
            main.deleteLater()

        layout_warnings = [
            message for message in messages
            if "Attempting to add QLayout" in message
            ]
        self.assertEqual(layout_warnings, [])

    def test_operations_options_reserve_space_for_overlay_scrollbar(self):
        main, widget = self._panel(operations_options_2d)
        try:
            scrollbar_extent = max(
                widget.list_options.verticalScrollBar().sizeHint().width(),
                widget.style().pixelMetric(
                    qtw.QStyle.PixelMetric.PM_ScrollBarExtent,
                    ),
                )

            self.assertGreaterEqual(
                widget.list_options.viewportMargins().right(),
                scrollbar_extent,
                )
        finally:
            main.deleteLater()

    def test_operations_widget_uses_inherited_plot_kind(self):
        class Plot2DWindow(qtw.QMainWindow):
            operation_kind = "plot2d"

            def __init__(self):
                super().__init__()
                self.oper_dock = QDock_context("Data operations", self)

        class TimedPlot2D(Plot2DWindow):
            pass

        window = TimedPlot2D()
        try:
            widget = operations_widget(window)

            self.assertIsInstance(widget, operations_options_2d)
        finally:
            window.deleteLater()

    def test_operation_registry_lists_common_and_plot_specific_options(self):
        names = [spec.name for spec in operation_specs_for("plot2d")]

        self.assertEqual(names[:2], ["Limit Maximum", "Limit Minimum"])
        self.assertIn("Subtract Row Mean", names)
        self.assertIn("Fill Below", names)

    def test_every_registered_surface_exposes_exactly_its_supported_operations(self):
        self.assertEqual(set(get_args(OperationKind)), set(PLOT_OPERATION_SPECS))
        for kind in PLOT_OPERATION_SPECS:
            with self.subTest(kind=kind):
                window = qtw.QMainWindow()
                self.addCleanup(window.deleteLater)
                window.operation_kind = kind
                window.oper_dock = QDock_context("Data operations", window)
                panel = operations_widget(window)
                self.addCleanup(panel.deleteLater)
                specs = operation_specs_for(kind)
                rows = panel.list_options
                self.assertEqual([rows.item(i).spec for i in range(rows.count())], list(specs))
                for i, spec in enumerate(specs):
                    rows.item(i).input.setChecked(True)
                    if spec.input_type is Decimal:
                        rows.item(i).operation_row.input.setText("1.25")
                self.assertEqual([call.name for call in panel.bind_draft()], [spec.name for spec in specs])

    def test_derivative_axis_drives_both_samples_and_metadata_for_every_surface(self):
        expected = {
            "line_derivative": ("x", 2),
            "derivative_x": ("x", 2),
            "derivative_y": ("y", -3),
            "cut_derivative": ("x", 2),
            "fixed_derivative": ("y", -3),
        }
        for surface, specs in PLOT_OPERATION_SPECS.items():
            for spec in specs:
                if spec.key not in expected:
                    continue
                with self.subTest(surface=surface, operation=spec.key):
                    axis, slope = expected.pop(spec.key)
                    call = spec.bind(None, label="Renamed")
                    self.assertEqual(call.derivative_axis, axis)
                    data = {"x": np.array([1., 3., 6.]), "y": np.array([1., 5.]),
                            "z": np.array([[-1., 3., 9.], [-13., -9., -3.]])}
                    key = "z"
                    if surface == "plot1d":
                        data.update(y=np.array([2., 6., 12.]), z=None)
                        key = "y"
                    np.testing.assert_allclose(call(data)[key], slope)
        self.assertFalse(expected)

    def test_registry_and_editor_resolve_the_same_inputs_after_relabelling(self):
        main, panel = self._panel(operations_options_2d)
        self.addCleanup(main.deleteLater)
        self.addCleanup(panel.deleteLater)
        self.assertFalse(panel.has_enabled_operations())
        fill = self._option(panel, "Fill Right")
        fill.set_label("Renamed")
        fill.input.setChecked(True)
        for text, first_gap, second_gap in (("", 1., np.nan), ("11", 1., 3.), ("0", np.nan, np.nan)):
            fill.operation_row.input.setText(text)
            data = {"z": np.array([[1.] + [np.nan] * 10 + [3.] + [np.nan] * 11 + [5.]])}
            expected = [[1.] + [first_gap] * 10 + [3.] + [second_gap] * 11 + [5.]]
            for operation in (fill.spec.bind(text, label=fill.label), panel.bind_draft()[0]):
                self.assertEqual(operation.name, "Renamed")
                np.testing.assert_array_equal(operation(data)["z"], expected)
        panel.hide_all()
        self.assertFalse(panel.has_enabled_operations())
        limit = self._option(panel, "Limit Maximum")
        limit.set_label("Renamed")
        limit.input.setChecked(True)
        self.assertTrue(panel.has_enabled_operations())
        with self.assertRaisesRegex(OperationValidationError, "Renamed: a value is required"):
            limit.spec.bind("", label=limit.label)
        with self.assertRaisesRegex(OperationValidationError, "Renamed: a value is required"):
            panel.bind_draft()

    def test_derivative_labels_remain_presentation_only(self):
        main, panel = self._panel(operations_options_2d)
        self.addCleanup(main.deleteLater)
        self.addCleanup(panel.deleteLater)
        self._option(panel, "dz/dx").input.setChecked(True)
        state = panel.capture_state()
        panel.set_derivative_labels("Signal", {"x": "Time", "y": "Bias"})
        self.assertEqual(panel.capture_state(), state)
        self.assertEqual(panel.bind_draft()[0].name, "d(Signal)/d(Time)")
        self.assertEqual(self._option(panel, "d(Signal)/d(Bias)").spec.key, "derivative_y")
        self.assertEqual(self._option(panel, "Fill Right").spec.key, "fill_right")

    def test_registered_choices_are_independent_of_the_supplied_list(self):
        choices = ["first", "second"]
        spec = OperationSpec("choice", "Choice", lambda data: data, choices)
        choices.clear()
        row = rowItem(spec)
        self.addCleanup(row.row_widget.deleteLater)
        self.assertEqual([row.input.itemText(i) for i in range(row.input.count())], ["first", "second"])

    def test_registered_operations_have_unique_keys_and_reciprocal_pairs(self):
        all_specs = [*COMMON_OPERATION_SPECS]
        for surface, operations in PLOT_OPERATION_SPECS.items():
            all_specs.extend(operations)
            by_key = {spec.key: spec for spec in operation_specs_for(surface)}
            for spec in by_key.values():
                with self.subTest(surface=surface, key=spec.key):
                    self.assertTrue(spec.key)
                    self.assertIn(spec.derivative_axis, (None, "x", "y"))
                    self.assertIn(spec.input_type, (None, Decimal, int))
                    if spec.default != "":
                        self.assertIsInstance(spec.default, spec.input_type)
                    if spec.transposed_key is not None:
                        other = by_key[spec.transposed_key]
                        self.assertEqual(other.transposed_key, spec.key)
                        self.assertEqual(other.input_type, spec.input_type)
                        self.assertEqual(other.default, spec.default)
        self.assertEqual(len(all_specs), len({spec.key for spec in all_specs}))

    def test_label_changes_do_not_select_different_input_help(self):
        main, panel = self._panel(operations_options_2d)
        self.addCleanup(main.deleteLater)
        original = self._option(panel, "Fill Below").operation_row
        renamed = rowItem(replace(original.spec, name="Fill vertically"))
        self.addCleanup(renamed.row_widget.deleteLater)
        self.assertIn("down each column", renamed.input.toolTip())
        self.assertEqual(renamed.input.toolTip(), original.input.toolTip())

    def test_placeholder_text_cannot_change_the_default_or_make_a_required_input_optional(self):
        main, panel = self._panel(operations_options_2d)
        self.addCleanup(main.deleteLater)
        fill = self._option(panel, "Fill Right")
        fill.input.setChecked(True)
        fill.operation_row.input.setPlaceholderText("1")
        data = {"z": np.array([[1., np.nan, np.nan, 4.]])}
        np.testing.assert_array_equal(panel.bind_draft()[0](data)["z"], [[1., 1., 1., 4.]])

        limit = self._option(panel, "Limit Maximum")
        limit.input.setChecked(True)
        limit.operation_row.input.setPlaceholderText("42")
        with self.assertRaisesRegex(OperationValidationError, "a value is required"):
            panel.bind_draft()

    def test_invalid_integer_operation_input_is_reported(self):
        main, widget = self._panel(operations_options_2d)
        try:
            option = self._option(widget, "Fill Below")
            option.input.setChecked(True)
            operation = option.operation_row
            operation.input.setText("1.5")
            self.assertIsInstance(operation.input.validator(), QtGui.QIntValidator)
            self.assertFalse(operation.input.hasAcceptableInput())
            with self.assertRaisesRegex(
                    OperationValidationError,
                    "Fill Below: enter a valid value",
                    ):
                widget.bind_draft()
        finally:
            main.deleteLater()

    def test_float_operation_input_preserves_scientific_notation(self):
        main, widget = self._panel(operations_options_1d)
        try:
            option = self._option(widget, "Limit Maximum")
            option.input.setChecked(True)
            option.operation_row.input.setText("1e1")

            operations = widget.bind_draft()

            self.assertEqual(len(operations), 1)
            self.assertEqual(operations[0].name, "Limit Maximum")
            result = operations[0]({
                "x": np.array([0.0, 1.0]),
                "y": np.array([5.0, 15.0]),
                "z": None,
            })
            np.testing.assert_array_equal(result["y"], [5.0, 10.0])
        finally:
            main.deleteLater()

    def test_disabled_fill_discards_text_and_reuses_registered_default(self):
        main, widget = self._panel(operations_options_2d)
        try:
            option = self._option(widget, "Fill Below")
            row = option.operation_row
            option.input.setChecked(True)
            self.assertEqual(row.output(), "")
            self.assertEqual(row.validated_output(), 10)
            row.input.setText("23")
            self.assertEqual(row.validated_output(), 23)

            option.input.setChecked(False)
            self.assertEqual(widget.bind_draft(), [])
            option.input.setChecked(True)
            self.assertEqual(row.editor_value(), "")
            self.assertEqual(row.validated_output(), 10)
        finally:
            main.deleteLater()

    def test_missing_input_is_reported_without_changing_editor_text(self):
        main, widget = self._panel(operations_options_1d)
        try:
            option = self._option(widget, "Limit Maximum")
            option.input.setChecked(True)
            with self.assertRaisesRegex(
                OperationValidationError, "Limit Maximum: a value is required"
            ):
                widget.bind_draft()
            self.assertEqual(option.operation_row.editor_value(), "")
        finally:
            main.deleteLater()

    def test_compiled_operations_keep_each_parsed_value_after_editor_changes(self):
        main, widget = self._panel(operations_options_1d)
        try:
            maximum = self._option(widget, "Limit Maximum")
            minimum = self._option(widget, "Limit Minimum")
            maximum.input.setChecked(True)
            minimum.input.setChecked(True)
            maximum.operation_row.input.setText("2.25")
            minimum.operation_row.input.setText("1.125")
            operations = widget.bind_draft()
            maximum.operation_row.input.setText("100")
            minimum.operation_row.input.setText("-100")

            data = {"x": np.arange(3), "y": np.array([0., 2., 3.]), "z": None}
            for operation in operations:
                data.update(operation(data))
            np.testing.assert_array_equal(data["y"], [1.125, 2., 2.25])
        finally:
            main.deleteLater()

    def test_row_editors_keep_raw_output_and_reset_contracts(self):
        for input_type, default, edited, expected, cleared, resolved in (
            (bool, True, False, False, False, False),
            (
                Decimal, "1.25", "9007199254740993.125",
                Decimal("9007199254740993.125"), "", Decimal("1.25"),
            ),
            (["first", "second"], "first", "second", "second", "", "first"),
            (None, "", None, None, None, None),
        ):
            with self.subTest(input_type=input_type):
                row = rowItem(OperationSpec("custom", "Custom", lambda data: data, input_type, default))
                try:
                    row.restore_editor_value(edited)
                    self.assertEqual(row.output(), expected)
                    row.reset()
                    self.assertEqual(row.output(), cleared)
                    self.assertEqual(row.validated_output(), resolved)
                finally:
                    row.row_widget.deleteLater()

    def test_only_successful_apply_changes_the_calculation_on_refresh(self):
        main, panel = self._panel(operations_options_1d)
        self.addCleanup(main.deleteLater)
        maximum = self._option(panel, "Limit Maximum")
        maximum.input.setChecked(True)
        editor = maximum.operation_row.input
        editor.setText("5")
        self.assertEqual(panel.get_data(), [])
        panel.apply_but.click()
        for text in ["1", "1e"]:
            editor.setText(text)
            if not editor.hasAcceptableInput():
                panel.apply_but.click()
            self.assertEqual(panel.capture_state().apply_generation, 1)
            data = {"x": np.array([1]), "y": np.array([8.]), "z": None}
            np.testing.assert_array_equal(panel.get_data()[0](data)["y"], [5.])
        panel.hide_all()
        self.assertEqual(len(panel.get_data()), 1)
        panel.apply_but.click()
        self.assertEqual(panel.get_data(), [])

    def test_promotion_transposes_committed_calculation_and_unfinished_draft_separately(self):
        main, panel = self._panel(operations_options_2d)
        self.addCleanup(main.deleteLater)
        self._option(panel, "Subtract Row Mean").input.setChecked(True)
        panel.apply_but.click()
        panel.hide_all()
        fill = self._option(panel, "Fill Below")
        fill.input.setChecked(True)
        fill.operation_row.input.setText("-")
        panel.restore_state(panel.capture_state(transpose=True))
        self.assertEqual([call.name for call in panel.get_data()], ["Subtract Column Mean"])
        self.assertEqual(self._option(panel, "Fill Right").operation_row.input.text(), "-")

    def test_promotion_state_uses_keys_and_preserves_order_text_and_apply_generation(self):
        source_main, source = self._panel(operations_options_2d)
        target_main, target = self._panel(operations_options_2d)
        try:
            for label, text in (
                ("Fill Right", ""),
                ("Limit Maximum", "9007199254740993.125"),
                ("Subtract Row Mean", None),
                ("dz/dx", None),
            ):
                option = self._option(source, label)
                option.input.setChecked(True)
                if text is not None:
                    option.operation_row.input.setText(text)
                option.set_label("A changed display label")
            source.apply_but.click()
            # Restoration must also replace pre-existing enabled/hidden order.
            old = self._option(target, "Limit Minimum")
            old.input.setChecked(True)
            old.operation_row.input.setText("-1e2")
            state = source.capture_state(transpose=True)
            target.restore_state(state)

            self.assertEqual(target.capture_state(), state)
            self.assertEqual(
                [entry.key for entry in state.entries],
                ["fill_below", "limit_maximum", "column_mean", "derivative_y"],
            )
            self.assertEqual(
                [operation.name for operation in target.bind_draft()],
                ["Fill Below", "Limit Maximum", "Subtract Column Mean", "dz/dy"],
            )
            self.assertEqual(self._option(target, "Limit Maximum").operation_row.input.text(),
                             "9007199254740993.125")
            self.assertEqual(self._option(target, "Fill Below").operation_row.input.text(), "")
            self.assertEqual(target.capture_state().apply_generation, 1)
            self.assertFalse(self._option(target, "Limit Minimum").input.isChecked())
            self.assertEqual(target.capture_state(transpose=True), source.capture_state())

            source.hide_all()
            target.restore_state(source.capture_state())
            self.assertEqual(target.bind_draft(), [])
            self.assertEqual(len(target.get_data()), 4)
        finally:
            source_main.deleteLater()
            target_main.deleteLater()
