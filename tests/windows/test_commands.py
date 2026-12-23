import unittest

from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from qplot.windows._commands import (
    COMMANDS,
    SHORTCUT_HELP_SECTIONS,
    bind_panel_toggle,
    command_spec,
    create_action,
    plot_measurement_command_spec,
    shortcut_help_html,
)


class CommandRegistryTestCase(unittest.TestCase):
    def test_create_action_applies_registered_metadata(self):
        window = qtw.QMainWindow()

        try:
            action = create_action("database.load", window)

            self.assertEqual(action.text(), "&Load database…")
            self.assertEqual(action.shortcut().toString(), "Ctrl+L")
            self.assertEqual(action.statusTip(), "Load a QCoDeS database")
            self.assertEqual(
                action.shortcutContext(),
                QtCore.Qt.ShortcutContext.WindowShortcut,
            )
            self.assertIn(
                command_spec("database.load").shortcut_display_text(),
                action.toolTip(),
            )
        finally:
            window.deleteLater()

    def test_database_close_and_platform_quit_commands_are_registered(self):
        close_action = command_spec("database.close")
        quit_action = command_spec("app.quit")
        resolved_shortcuts = quit_action.resolved_shortcuts()
        fallback = QtGui.QKeySequence("Ctrl+Q")

        self.assertEqual(close_action.text, "&Close database")
        self.assertEqual(close_action.object_name, "closeDatabaseAction")
        self.assertEqual(quit_action.help_row()[0], quit_action.shortcut_display_text())
        self.assertEqual(
            quit_action.shortcut_context,
            QtCore.Qt.ShortcutContext.ApplicationShortcut,
        )
        self.assertEqual(resolved_shortcuts[0], fallback)

        window = qtw.QMainWindow()
        try:
            action = create_action(quit_action, window)
            self.assertEqual(action.shortcut(), fallback)
            self.assertEqual(action.shortcuts(), resolved_shortcuts)
        finally:
            window.deleteLater()

        standard_bindings = QtGui.QKeySequence.keyBindings(
            QtGui.QKeySequence.StandardKey.Quit
        )
        if standard_bindings:
            for shortcut in standard_bindings:
                self.assertIn(shortcut, resolved_shortcuts)

    def test_dynamic_measurement_command_uses_expected_number(self):
        spec = plot_measurement_command_spec(2)

        self.assertEqual(spec.text, "Plot measurement 3 in selected run")
        self.assertEqual(spec.resolved_shortcuts()[0].toString(), "Ctrl+3")
        self.assertEqual(spec.status_tip, "Plot measurement 3 in the selected run")

    def test_panel_commands_are_bound_before_menus_and_survive_renaming(self):
        window = qtw.QMainWindow()
        self.addCleanup(window.deleteLater)
        for command, widget in (
            ("toolbar.operations", qtw.QDockWidget(window)),
            ("toolbar.axis_control", qtw.QDockWidget(window)),
            ("toolbar.coordinates", qtw.QToolBar(window)),
        ):
            with self.subTest(command=command):
                bind_panel_toggle(window, widget, command)
                widget.setWindowTitle("Renamed panel")
                action = widget.toggleViewAction()
                spec = command_spec(command)
                self.assertEqual(action.text(), "Renamed panel")
                self.assertEqual(action.property("qplotCommandId"), command)
                self.assertEqual(action.shortcuts(), spec.resolved_shortcuts())
                self.assertEqual(action.shortcutContext(), QtCore.Qt.ShortcutContext.WindowShortcut)
                self.assertEqual(window.actions().count(action), 1)
                self.assertIn(spec.shortcut_display_text(), shortcut_help_html())

    def test_operations_panel_has_one_canonical_shortcut(self):
        self.assertEqual(
            command_spec("plot.toggle_operations").resolved_shortcuts(), []
        )
        self.assertEqual(
            command_spec("toolbar.operations").resolved_shortcuts()[0].toString(),
            "Ctrl+Alt+O",
        )

    def test_print_plot_uses_platform_standard_shortcut(self):
        spec = command_spec("plot.print")

        self.assertEqual(spec.object_name, "printPlotAction")
        self.assertEqual(spec.resolved_shortcuts()[0].toString(), "Ctrl+P")
        self.assertEqual(spec.help_row()[0], spec.shortcut_display_text())
        self.assertTrue(
            any(
                shortcut in spec.resolved_shortcuts()
                for shortcut in QtGui.QKeySequence.keyBindings(
                    QtGui.QKeySequence.StandardKey.Print
                )
            )
        )

    def test_shortcut_help_is_generated_from_registered_commands(self):
        html = shortcut_help_html()

        self.assertIn(command_spec("database.load").status_tip, html)
        self.assertIn(command_spec("plot.export").help_text, html)
        self.assertIn(command_spec("plot.print").status_tip, html)
        self.assertIn(command_spec("heatmap.horizontal_cut").status_tip, html)
        first = plot_measurement_command_spec(0).shortcut_display_text()
        last = plot_measurement_command_spec(8).shortcut_display_text()
        self.assertIn(f"{first} to {last}", html)

    def test_every_shortcut_has_help_in_its_window_section(self):
        html = shortcut_help_html()
        for spec in COMMANDS.values():
            if spec.resolved_shortcuts() or spec.help_shortcut:
                self.assertIn(spec.help_section, SHORTCUT_HELP_SECTIONS, spec.command_id)

        for command_id, section in (
            ("database.load", "Main Window"),
            ("database.refresh", "Main Window"),
            ("copy.selection", "Main Window — Run Details Focused"),
            ("plot.refresh", "All Plot Windows"),
            ("plot.snap_to_trace", "All Plot Windows"),
            ("toolbar.axis_control", "Cut Windows"),
            ("heatmap.horizontal_cut", "2D Heatmap Windows"),
        ):
            spec = command_spec(command_id)
            self.assertEqual(spec.help_section, section)
            section_html = html.split(f"<h3>{section}</h3>")[1].split("</table>")[0]
            self.assertIn(spec.help_row()[0], section_html)
