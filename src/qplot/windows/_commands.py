from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from html import escape
from typing import Literal

from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw
from PyQt6.QtGui import QKeySequence

from ._shortcuts import key_sequences, platform_key_sequences, standard_key_sequences

COMMAND_ID_PROPERTY = "qplotCommandId"

ShortcutSource = (
    str
    | QKeySequence
    | Sequence[str | QKeySequence]
    | Callable[[], Sequence[str | QKeySequence]]
)


@dataclass(frozen=True)
class CommandSpec:
    """
    Shared metadata for a user-facing command.

    The registry keeps labels, shortcuts, status text, and shortcut-help text in
    one place so menus, tooltips, and help dialogs do not drift apart.

    """

    command_id: str
    text: str
    status_tip: str = ""
    shortcuts: ShortcutSource = ()
    shortcut_context: QtCore.Qt.ShortcutContext = (
        QtCore.Qt.ShortcutContext.WindowShortcut
    )
    object_name: str | None = None
    help_section: str | None = None
    help_shortcut: str | Callable[[], str] | None = None
    help_text: str | None = None
    show_shortcut_in_context_menu: bool = True

    def resolved_shortcuts(self) -> list[QKeySequence]:
        """
        Returns this command's active shortcuts for the current platform.

        """
        shortcuts = self.shortcuts() if callable(self.shortcuts) else self.shortcuts
        if isinstance(shortcuts, (str, QKeySequence)):
            return key_sequences([shortcuts])
        return key_sequences(shortcuts)

    def shortcut_display_text(self) -> str:
        """
        Returns a native display string for the active shortcuts.

        """
        return shortcut_display_text(self.resolved_shortcuts())

    def help_row(self) -> tuple[str, str] | None:
        """
        Returns a `(shortcut, description)` row for shortcut help.

        """
        shortcut: str | None
        if self.shortcuts:
            shortcut = self.shortcut_display_text()
        elif callable(self.help_shortcut):
            shortcut = self.help_shortcut()
        else:
            shortcut = self.help_shortcut
        if not shortcut:
            return None
        return shortcut, self.help_text or self.status_tip


def plot_measurement_command_spec(index: int) -> CommandSpec:
    """
    Returns the indexed run-measurement shortcut command.

    """
    number = index + 1
    return CommandSpec(
        f"run.plot_selected_measurement_{number}",
        f"Plot measurement {number} in selected run",
        f"Plot measurement {number} in the selected run",
        f"Ctrl+{number}",
    )


# The single-digit shortcuts are a subset of the measurements a run may contain.
MEASUREMENT_COMMANDS = tuple(plot_measurement_command_spec(index) for index in range(9))
_MEASUREMENT_RANGE = f"1 to {len(MEASUREMENT_COMMANDS)}"


def _measurement_range_shortcut() -> str:
    first = MEASUREMENT_COMMANDS[0].shortcut_display_text()
    last = MEASUREMENT_COMMANDS[-1].shortcut_display_text()
    return f"{first} to {last}"


def _standard_shortcuts(
        standard_key: QKeySequence.StandardKey,
        fallback: Sequence[str | QKeySequence],
        ) -> Callable[[], list[QKeySequence]]:
    return lambda: standard_key_sequences(standard_key, fallback)


def _platform_shortcuts(
        *,
        mac: Sequence[str | QKeySequence] | None = None,
        windows: Sequence[str | QKeySequence] | None = None,
        other: Sequence[str | QKeySequence] | None = None,
        ) -> Callable[[], list[QKeySequence]]:
    return lambda: platform_key_sequences(mac=mac, windows=windows, other=other)


@dataclass(frozen=True)
class CutMovement:
    """One keyboard step shared by heatmap and volume probes."""

    direction: Literal["left", "right", "up", "down"]
    axis: Literal["x", "y"]
    step: int

    @property
    def command_id(self) -> str:
        return f"heatmap.move_cut_{self.direction}"


CUT_MOVEMENTS = {
    QtCore.Qt.Key.Key_Left: CutMovement("left", "x", -1),
    QtCore.Qt.Key.Key_Right: CutMovement("right", "x", 1),
    QtCore.Qt.Key.Key_Up: CutMovement("up", "y", 1),
    QtCore.Qt.Key.Key_Down: CutMovement("down", "y", -1),
}


COMMANDS: dict[str, CommandSpec] = {
    "help.quick_start": CommandSpec(
        "help.quick_start",
        "&Quick start",
        "Show the basic qPlot workflow",
        "F1",
        object_name="quickStartHelpAction",
        help_section="Main and All Plot Windows",
    ),
    "database.load": CommandSpec(
        "database.load",
        "&Load database…",
        "Load a QCoDeS database",
        "Ctrl+L",
        help_section="Main Window",
    ),
    "database.close": CommandSpec(
        "database.close",
        "&Close database",
        "Close the current database and its plot windows",
        object_name="closeDatabaseAction",
    ),
    "database.refresh": CommandSpec(
        "database.refresh",
        "&Refresh runs and live plots",
        "Refresh the run list and all live plots",
        ["F5", "R"],
        help_section="Main Window",
    ),
    "window.close": CommandSpec(
        "window.close",
        "&Close window",
        "Close the current qPlot window",
        _standard_shortcuts(QKeySequence.StandardKey.Close, ["Ctrl+W"]),
        help_section="Main and All Plot Windows",
        help_text="Close this plot, or quit qPlot from the database window",
    ),
    "app.quit": CommandSpec(
        "app.quit",
        "&Quit qPlot",
        "Close the database and quit qPlot",
        _standard_shortcuts(QKeySequence.StandardKey.Quit, ["Ctrl+Q"]),
        QtCore.Qt.ShortcutContext.ApplicationShortcut,
        help_section="Main and All Plot Windows",
    ),
    "preferences.open": CommandSpec(
        "preferences.open",
        "&Preferences…",
        "Open qPlot preferences",
        "Ctrl+,",
        help_section="Main and All Plot Windows",
    ),
    "desktop.integration": CommandSpec(
        "desktop.integration",
        "Desktop integration…",
        object_name="desktopIntegrationAction",
    ),
    "window.minimize": CommandSpec(
        "window.minimize",
        "&Minimise",
        "Minimise this window",
        _platform_shortcuts(mac=["Ctrl+M"], windows=["Alt+Space, N"]),
        help_section="Main and All Plot Windows",
    ),
    "window.maximize_restore": CommandSpec(
        "window.maximize_restore",
        "Ma&ximise / restore",
        "Maximise or restore this window",
        _platform_shortcuts(windows=["Alt+Space, X", "Alt+Space, R"]),
        help_section="Main and All Plot Windows",
        help_text="Maximise or restore the current window on Windows",
    ),
    "window.full_screen": CommandSpec(
        "window.full_screen",
        "&Full screen",
        "Enter or leave full screen",
        lambda: standard_key_sequences(
            QKeySequence.StandardKey.FullScreen,
            platform_key_sequences(
                mac=["Ctrl+Meta+F"],
                windows=["F11", "Alt+Enter"],
            ),
        ),
        help_section="Main and All Plot Windows",
    ),
    "copy.selection": CommandSpec(
        "copy.selection",
        "Copy selection",
        "Copy selected cells or rows in the run details pane",
        _standard_shortcuts(QKeySequence.StandardKey.Copy, ["Ctrl+C"]),
        QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut,
        help_section="Main Window — Run Details Focused",
    ),
    "copy.cell": CommandSpec(
        "copy.cell",
        "Copy cell",
        "Copy the current cell or value in the run details pane",
        "Ctrl+Shift+C",
        QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut,
        help_section="Main Window — Run Details Focused",
    ),
    "context.show": CommandSpec(
        "context.show",
        "Show context menu",
        "Open the focused widget's context menu",
        "Shift+F10",
        help_section="Context Menus",
    ),
    "database.open_folder": CommandSpec(
        "database.open_folder",
        "Open database &folder",
        "Open the current database folder",
        "Ctrl+Shift+D",
        help_section="Main Window",
    ),
    "run.export_selected": CommandSpec(
        "run.export_selected",
        "Export &selected runs as CSV…",
        "Export raw measurements from selected runs, one CSV per run",
        object_name="exportSelectedRunsCsvAction",
    ),
    "database.export_selected": CommandSpec(
        "database.export_selected",
        "Export selected runs as &database…",
        "Create a standalone QCoDeS database containing all measurements and metadata "
        "from the selected runs",
        object_name="exportSelectedRunsDatabaseAction",
    ),
    "database.export_copy": CommandSpec(
        "database.export_copy",
        "Save &a copy of the database…",
        "Create a standalone QCoDeS database containing committed data, including "
        "data in the WAL. The original is unchanged.",
        object_name="exportDatabaseCopyAction",
    ),
    "exports.show": CommandSpec(
        "exports.show",
        "Show &exports",
        "Show background exports and cancellation controls",
        object_name="showCsvExportsAction",
    ),
    "testdata.open_bundled_folder": CommandSpec(
        "testdata.open_bundled_folder",
        "&Open template folder",
        "Open the folder containing the bundled CSV templates",
        object_name="openBundledTestdataFolderAction",
    ),
    "testdata.create_csv": CommandSpec(
        "testdata.create_csv",
        "Save &example CSV template…",
        "Save an example CSV template for generating a test database",
        object_name="createTestDatabaseCsvAction",
    ),
    "testdata.export_collection": CommandSpec(
        "testdata.export_collection",
        "Save &bundled CSV templates…",
        "Save copies of the bundled CSV templates in a folder you choose",
        object_name="exportTestDatabaseCsvCollectionAction",
    ),
    "testdata.generate_database": CommandSpec(
        "testdata.generate_database",
        "&Generate test database…",
        "Review a bundled template or your own CSV and generate a QCoDeS test database",
        object_name="generateTestDatabaseAction",
    ),
    "window.main_front_back": CommandSpec(
        "window.main_front_back",
        "Move main window to front/back",
        "Bring the main window to front, or behind the graph windows",
        "Ctrl+Shift+M",
        help_section="Main and All Plot Windows",
    ),
    "run.plot_entered": CommandSpec(
        "run.plot_entered",
        "Plot entered run and measurement",
        "Plot the requested run and measurement",
        "Ctrl+Return",
        help_section="Main Window",
    ),
    "run.plot_selected_all": CommandSpec(
        "run.plot_selected_all",
        "Plot all measurements in selected run",
        "Plot all measurements in the selected run",
        "Ctrl+Shift+Return",
        help_section="Main Window",
    ),
    "run.plot_selected_measurements": CommandSpec(
        "run.plot_selected_measurements",
        f"Plot measurements {_MEASUREMENT_RANGE} in selected run",
        f"Plot measurements {_MEASUREMENT_RANGE} in the selected run",
        help_section="Main Window",
        help_shortcut=_measurement_range_shortcut,
    ),
    "plots.close_all": CommandSpec(
        "plots.close_all",
        "Close all plot &windows",
        "Close all plot windows",
        "Ctrl+Shift+W",
        help_section="Main and All Plot Windows",
    ),
    "plot.refresh": CommandSpec(
        "plot.refresh",
        "&Refresh plot",
        "Refresh the data shown in this plot",
        ["F5", "R"],
        help_section="All Plot Windows",
    ),
    "plot.autoscale": CommandSpec(
        "plot.autoscale",
        "Autoscale axes",
        "Return all coordinate axes to automatic scaling",
        "Ctrl+0",
        help_section="All Plot Windows",
    ),
    "plot.copy_image": CommandSpec(
        "plot.copy_image",
        "Copy plot &image",
        "Copy the plot image using the selected copy format or resolution",
        _standard_shortcuts(QKeySequence.StandardKey.Copy, ["Ctrl+C"]),
        object_name="copyPlotImageAction",
        help_section="All Plot Windows",
    ),
    "plot.copy_coordinates": CommandSpec(
        "plot.copy_coordinates",
        "Copy coordinates",
        "Copy the current cursor indices and coordinates as text",
        "Ctrl+Shift+C",
        object_name="copyCoordinatesAction",
        help_section="All Plot Windows",
    ),
    "plot.print": CommandSpec(
        "plot.print",
        "&Print plot…",
        "Print the visible plot area",
        _standard_shortcuts(QKeySequence.StandardKey.Print, ["Ctrl+P"]),
        object_name="printPlotAction",
        help_section="All Plot Windows",
    ),
    "plot.export": CommandSpec(
        "plot.export",
        "&Export figure or plot data…",
        "Open the plot export dialog",
        "Ctrl+E",
        object_name="exportPlotAction",
        help_section="All Plot Windows",
        help_text="Export the plot",
    ),
    "plot.toggle_operations": CommandSpec(
        "plot.toggle_operations",
        "View data operations",
        "Show or hide the data operations panel",
    ),
    "toolbar.coordinates": CommandSpec(
        "toolbar.coordinates",
        "Coordinates",
        "Show or hide the coordinates toolbar",
        "Ctrl+Alt+C",
        help_section="All Plot Windows",
    ),
    "toolbar.axis_control": CommandSpec(
        "toolbar.axis_control",
        "Cut controls",
        "Show or hide the cut controls panel",
        "Ctrl+Alt+A",
        help_section="Cut Windows",
    ),
    "toolbar.operations": CommandSpec(
        "toolbar.operations",
        "Data operations",
        "Show or hide the operations panel",
        "Ctrl+Alt+O",
        help_section="All Plot Windows",
        help_text="Show or hide Data operations (Slice operations in a 3D plot)",
    ),
    "plot.snap_to_trace": CommandSpec(
        "plot.snap_to_trace",
        "Snap cursor to &trace",
        "Toggle snapping the coordinate readout to the nearest line-trace point (including overlays)",
        "S",
        help_section="All Plot Windows",
    ),
    "heatmap.autoscale_color": CommandSpec(
        "heatmap.autoscale_color",
        "Autoscale colour range",
        "Autoscale the colour range",
        "C",
        help_section="2D Heatmap Windows",
    ),
    "heatmap.horizontal_cut": CommandSpec(
        "heatmap.horizontal_cut",
        "Horizontal cut",
        "Open a horizontal cut",
        "H",
        help_section="2D Heatmap Windows",
    ),
    "heatmap.vertical_cut": CommandSpec(
        "heatmap.vertical_cut",
        "Vertical cut",
        "Open a vertical cut",
        "V",
        help_section="2D Heatmap Windows",
    ),
    "slice.depth_cut": CommandSpec(
        "slice.depth_cut", "Depth cut", "Open a cut versus the depth coordinate", "D",
        help_section="3D Slice Windows",
    ),
    "slice.previous": CommandSpec(
        "slice.previous", "Previous slice", "Show the previous recorded depth coordinate", "PgUp",
        help_section="3D Slice Windows",
    ),
    "slice.next": CommandSpec(
        "slice.next", "Next slice", "Show the next recorded depth coordinate", "PgDown",
        help_section="3D Slice Windows",
    ),
    "slice.first": CommandSpec(
        "slice.first", "First slice", "Show the lowest recorded depth coordinate", "Home",
        help_section="3D Slice Windows",
    ),
    "slice.last": CommandSpec(
        "slice.last", "Last slice", "Show the highest recorded depth coordinate", "End",
        help_section="3D Slice Windows",
    ),
    "plot.clear_selection": CommandSpec(
        "plot.clear_selection",
        "Clear rectangular selection",
        "Clear the rectangular plot selection, if present",
        help_section="All Plot Windows",
        help_shortcut="Escape",
    ),
    "preview.open": CommandSpec(
        "preview.open",
        "Open preview",
        "Open the focused measurement preview as a plot",
        help_section="Main Window — Measurement Preview Focused",
        help_shortcut="Return / Enter",
    ),
    "preview.context": CommandSpec(
        "preview.context",
        "Preview context menu",
        "Open the focused measurement preview's context menu",
        help_section="Main Window — Measurement Preview Focused",
        help_shortcut=lambda: shortcut_display_text(key_sequences(["Shift+F10"]))
        + ("" if sys.platform == "darwin" else " / Menu key"),
    ),
    **{
        move.command_id: CommandSpec(
            move.command_id,
            f"Move selected cut {move.direction}",
            f"Move the selected cut cursor one cell {move.direction} on the canvas",
            QKeySequence(key),
            shortcut_context=QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut,
            help_section="2D Heatmap Windows",
        )
        for key, move in CUT_MOVEMENTS.items()
    },
    "heatmap.next_cut": CommandSpec(
        "heatmap.next_cut", "Select next cut",
        "Select the next visible cut in creation order on the canvas",
        "Ctrl+Tab",
        shortcut_context=QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut,
        help_section="2D Heatmap Windows",
    ),
    "heatmap.previous_cut": CommandSpec(
        "heatmap.previous_cut", "Select previous cut",
        "Select the previous visible cut in creation order on the canvas",
        "Ctrl+Shift+Tab",
        shortcut_context=QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut,
        help_section="2D Heatmap Windows",
    ),
}

SHORTCUT_HELP_SECTIONS = (
    "Main and All Plot Windows",
    "Main Window",
    "Main Window — Run Details Focused",
    "Main Window — Measurement Preview Focused",
    "All Plot Windows",
    "Cut Windows",
    "2D Heatmap Windows",
    "3D Slice Windows",
    "Context Menus",
)


def command_spec(command_id: str) -> CommandSpec:
    """
    Returns a registered command specification.

    """
    return COMMANDS[command_id]


def bind_panel_toggle(
    owner: qtw.QMainWindow, panel: qtw.QToolBar | qtw.QDockWidget, command_id: str,
) -> None:
    """Bind Qt's existing toggle action once, independently of later title changes."""
    spec = command_spec(command_id)
    panel.setWindowTitle(spec.text)
    action = panel.toggleViewAction()
    assert action is not None
    configure_action(action, spec, add_to=owner)


def create_action(
        command: str | CommandSpec,
        parent: qtw.QWidget,
        *,
        text: str | None = None,
        object_name: str | None = None,
        status_tip: str | None = None,
        checkable: bool = False,
        ) -> QtGui.QAction:
    """
    Creates a QAction and applies the shared command metadata.

    """
    spec = command_spec(command) if isinstance(command, str) else command
    if status_tip is not None:
        spec = replace(spec, status_tip=status_tip)
    action = QtGui.QAction(text or spec.text, parent)
    action.setCheckable(checkable)
    configure_action(action, spec, object_name=object_name)
    return action


class _PlotKeyFocusFilter(QtCore.QObject):
    """Keep plot keys out of editors and other controls."""

    def eventFilter(self, source, event):
        if event.type() == QtCore.QEvent.Type.Shortcut:
            key = event.key().toString()
            if len(key) == 1:
                owner = source.parent()
                if isinstance(owner, qtw.QWidget):
                    owner = owner.window()
                target = getattr(owner, "widget", None) or getattr(owner, "RunList", None)
                focus = qtw.QApplication.focusWidget()
                if target is not None and focus is not target and (focus is None or not target.isAncestorOf(focus)):
                    return True
        return False


def configure_action(
        action: QtGui.QAction,
        command: str | CommandSpec,
        *,
        object_name: str | None = None,
        add_to: qtw.QWidget | None = None,
        set_text: bool = False,
        set_tooltip: bool = True,
        ) -> QtGui.QAction:
    """
    Applies command shortcuts, status text, tooltip, and object name to an action.

    """
    spec = command_spec(command) if isinstance(command, str) else command

    action.setProperty(COMMAND_ID_PROPERTY, spec.command_id)
    if set_text:
        action.setText(spec.text)

    shortcuts = spec.resolved_shortcuts()
    if shortcuts:
        action.setShortcuts(shortcuts)
        if not hasattr(action, "_qplot_key_focus_filter"):
            focus_filter = _PlotKeyFocusFilter(action)
            action.installEventFilter(focus_filter)
            action.__dict__["_qplot_key_focus_filter"] = focus_filter

    action.setShortcutContext(spec.shortcut_context)
    if hasattr(action, "setShortcutVisibleInContextMenu"):
        action.setShortcutVisibleInContextMenu(spec.show_shortcut_in_context_menu)

    if spec.status_tip:
        action.setStatusTip(spec.status_tip)
        if set_tooltip:
            tooltip = spec.status_tip
            shortcut_text = shortcut_display_text(shortcuts)
            if shortcut_text:
                tooltip = f"{tooltip} ({shortcut_text})"
            action.setToolTip(tooltip)

    resolved_object_name = object_name or spec.object_name
    if resolved_object_name:
        action.setObjectName(resolved_object_name)

    if add_to is not None and action not in add_to.actions():
        add_to.addAction(action)

    return action


def shortcut_display_text(shortcuts: Iterable[QKeySequence]) -> str:
    """
    Formats shortcuts for status tips and generated help.

    """
    return " / ".join(
        shortcut.toString(QKeySequence.SequenceFormat.NativeText)
        for shortcut in shortcuts
        if not shortcut.isEmpty()
    )


MOUSE_AND_SELECTION_HELP = {
    "Main Window": (
        ("Enter in run table", "Plot all measurements in the selected run"),
    ),
    "Main Window — Measurement Preview Focused": (
        ("Space", "Toggle selection of the focused preview"),
    ),
    "All Plot Windows": (
        ("Left-drag", "Select a rectangular region"),
        ("Middle-drag or Space+left-drag", "Pan the plot\nHold Shift to constrain movement to one axis"),
        ("Mouse wheel", "Zoom the plot"),
        ("Drag inside a selection", "Move the selection\nHold Shift to constrain movement to one axis"),
        ("Drag selection handles", "Resize the selection\nHold "
         + ("Option" if sys.platform == "darwin" else "Alt")
         + " to resize symmetrically about the centre"),
        ("Right-click", "Open actions for the plot or selection"),
        ("Double-click an axis", "Edit the clicked axis (View → Axis scales…)"),
    ),
    "2D Heatmap Windows": (
        ("Double-click colour bar", "Edit the heatmap colour scale (View → Colour scale…)"),
        ("Click a cut cursor", "Select a cut for arrow-key movement; new cuts are selected automatically"),
        ("Double-click a cut cursor", "Close its cut window and remove the probe"),
        ("Shift+double-click a cut cursor", "Close all cut windows from this heatmap"),
    ),
}


def shortcut_help_html(shortcut_column_width: int = 280, *, query: str = "", sections=SHORTCUT_HELP_SECTIONS) -> str:
    """
    Builds the keyboard shortcut help HTML from registered command metadata.

    """
    parts = [
        "<h2>Keyboard and mouse controls</h2>",
    ]
    terms = query.casefold().split()
    for section in sections:
        rows: list[tuple[str, str]] = []
        for spec in COMMANDS.values():
            if spec.help_section != section:
                continue
            row = spec.help_row()
            if row is not None:
                rows.append(row)
        rows.extend(MOUSE_AND_SELECTION_HELP.get(section, ()))
        if terms:
            rows = [(gesture, description) for gesture, description in rows
                    if all(term in f"{gesture} {description} {section}".casefold() for term in terms)]
        if not rows:
            continue

        parts.append(f"<h3>{escape(section)}</h3>")
        parts.append('<table width="100%" cellspacing="4" cellpadding="3">')
        for shortcut, description in rows:
            description_html = escape(description).replace("\n", "<br>")
            parts.append(
                "  <tr>"
                f'<td width="{shortcut_column_width}" valign="top" style="white-space: nowrap">'
                f'<b>{escape(shortcut)}</b></td>'
                f'<td valign="top">{description_html}</td>'
                "</tr>"
            )
        parts.append("</table>")
        if section == "Context Menus":
            parts.append(
                "<p>With a menu open, press an entry's underlined letter or number "
                "to activate it.</p>"
            )
    if len(parts) == 1:
        parts.append("<p>No matching controls.</p>")
    return "\n".join(parts)


def command_with_status(command_id: str, status_tip: str) -> CommandSpec:
    """
    Returns a registered command with a context-specific status tip.

    """
    spec = command_spec(command_id)
    return replace(spec, status_tip=status_tip)
