from PyQt6 import QtCore, QtGui, sip
from PyQt6 import QtWidgets as qtw

from ._commands import create_action
from ._config_persistence import (
    persist_config_value,
    set_widget_value_without_signals,
)
from ._plot_host import PlotHost

CONFIRM_CLOSE_ALL_KEY = "user_preference.confirm_close_all"
CONFIRM_QUIT_KEY = "user_preference.confirm_close"
CONFIRM_INCOMPATIBLE_AXES_KEY = "user_preference.confirm_incompatible_axes"
DO_NOT_ASK_AGAIN_LABEL = "Don't ask again"

_WINDOW_LIST_ACTIONS_ATTRIBUTE = "_qplot_window_list_actions"
_WINDOW_LIST_ENTRY_PROPERTY = "qplotWindowListEntry"


def sync_close_all_plots_actions(window):
    """Keep Close All available for both open windows and queued launches."""
    queue = getattr(window, "auto_plot_queue", None)
    launches = getattr(window, "plot_launches", None)
    enabled = not getattr(window, "_shutdown_started", False) and bool(
        getattr(window, "windows", ())
        or (launches is not None and launches.pending)
        or (queue is not None and queue.pending)
    )
    for name in ("closeAllPlotsButton", "closeAllPlotsAction"):
        action = getattr(window, name, None)
        if action is not None:
            action.setEnabled(enabled)
    sync_controls = getattr(window, "sync_database_actions", None)
    if callable(sync_controls):
        sync_controls()


class _ApplicationQuitFilter(QtCore.QObject):
    """Route native Quit and modal-dialog shortcuts through the main window."""

    def __init__(self, quit_action, parent):
        super().__init__(parent)
        self.quit_action = quit_action
        self._handling_quit = False

    def eventFilter(self, watched, event):
        if (
                event.type() == QtCore.QEvent.Type.Quit
                and watched is qtw.QApplication.instance()
                ):
            shutdown = getattr(self.parent(), "_shutdown", None)
            if shutdown is None or shutdown.ready:
                return False

            # Dock Quit bypasses QAction and asks Qt to close visible windows
            # in arbitrary order. A hidden main window or a refusing dialog
            # can skip our shutdown handler entirely. Keep the event loop
            # alive until that handler has confirmed and completed cleanup.
            event.ignore()
            if self._handling_quit or shutdown.waiting:
                return True
            self._trigger_quit()
            if shutdown.ready:
                event.accept()
                return False
            return True

        if (
                event.type() != QtCore.QEvent.Type.KeyPress
                or not isinstance(event, QtGui.QKeyEvent)
                or event.isAutoRepeat()
                ):
            return False

        key_sequence = QtGui.QKeySequence(event.keyCombination())
        if any(
                key_sequence.matches(shortcut)
                == QtGui.QKeySequence.SequenceMatch.ExactMatch
                for shortcut in self.quit_action.shortcuts()
                ):
            self._trigger_quit()
            return True

        return False

    def _trigger_quit(self):
        # A confirmation dialog runs a nested event loop. Repeated Dock or
        # keyboard requests must not invoke the Quit action again inside it.
        if self._handling_quit:
            return
        self._handling_quit = True
        try:
            self.quit_action.trigger()
        finally:
            self._handling_quit = False


def _install_application_quit_filter(action_owner, quit_action):
    """Share qPlot's shutdown handler with native Quit and modal shortcuts."""
    if getattr(action_owner, "_qplot_quit_filter", None) is not None:
        return

    app = qtw.QApplication.instance()
    if app is None:
        return

    quit_filter = _ApplicationQuitFilter(quit_action, action_owner)
    app.installEventFilter(quit_filter)
    action_owner._qplot_quit_filter = quit_filter


def add_standard_window_controls(window):
    """
    Adds standard window control actions to a QMainWindow menu bar.

    """
    window_menu = window.menuBar().addMenu("&Window")
    window_menu.setToolTipsVisible(True)
    closed = getattr(window, "closed", None)
    if closed is not None and callable(getattr(closed, "connect", None)):
        closed.connect(window_menu.close)

    main_front_back_action = create_action("window.main_front_back", window)
    main_front_back_action.triggered.connect(lambda: toggle_main_window_front_back(window))
    def update_front_back_label():
        main = main_window_for(window)
        main_front_back_action.setText(
            "Send main window behind plot windows"
            if main is not None and main.isActiveWindow()
            else "Bring main window to front"
        )
    window_menu.aboutToShow.connect(update_front_back_label)
    update_front_back_label()
    window_menu.addAction(main_front_back_action)

    window_menu.addSeparator()

    minimize_action = create_action("window.minimize", window)
    minimize_action.triggered.connect(lambda: minimize_window(window))
    window_menu.addAction(minimize_action)

    maximize_action = create_action("window.maximize_restore", window)
    maximize_action.triggered.connect(lambda: toggle_maximized(window))
    window_menu.addAction(maximize_action)

    fullscreen_action = create_action("window.full_screen", window)
    fullscreen_action.triggered.connect(lambda: toggle_fullscreen(window))
    window_menu.addAction(fullscreen_action)

    # Plot windows are registered by the main window only after they have been
    # constructed. Rebuild this section immediately before display so every
    # Window menu reflects the currently open qPlot windows.
    window_menu.aboutToShow.connect(
        lambda: populate_available_window_actions(window, window_menu)
        )

    return window_menu


def add_application_quit_action(window, menu, fallback_handler):
    """
    Add qPlot's single application-wide Quit action to a File menu.

    A shared action prevents Qt from treating identical application shortcuts
    in the main and plot windows as ambiguous, while still exposing Quit in
    every window's File menu.
    """
    main_window = main_window_for(window)
    action_owner = main_window if main_window is not None else window
    quit_action = getattr(action_owner, "_qplot_quit_action", None)

    if not isinstance(quit_action, QtGui.QAction):
        quit_action = create_action("app.quit", action_owner)
        quit_handler = getattr(action_owner, "quit_application", fallback_handler)
        quit_action.triggered.connect(quit_handler)
        action_owner._qplot_quit_action = quit_action

    _install_application_quit_filter(action_owner, quit_action)
    menu.addAction(quit_action)
    return quit_action


def populate_available_window_actions(window, window_menu):
    """Add the current qPlot windows to the bottom of a Window menu."""

    _remove_available_window_actions(window_menu)

    main_window = main_window_for(window)
    if main_window is None:
        return

    plot_windows = tuple(plot for plot in (getattr(main_window, "windows", ()) or ())
                         if not getattr(plot, "_appearance_preview_hidden", False))
    actions = [window_menu.addSeparator()]
    actions.append(_add_window_menu_action(window_menu, main_window, "qPlot"))
    for plot_window in plot_windows:
        action = _add_window_menu_action(window_menu, plot_window, plot_window.windowTitle())
        action.setToolTip(plot_window.__dict__.get("_plot_sources_tooltip", action.text()))
        actions.append(action)

    setattr(window_menu, _WINDOW_LIST_ACTIONS_ATTRIBUTE, actions)


def _remove_available_window_actions(window_menu):
    """Remove actions generated during the previous Window-menu opening."""

    for action in getattr(window_menu, _WINDOW_LIST_ACTIONS_ATTRIBUTE, ()):
        window_menu.removeAction(action)
        action.deleteLater()
    setattr(window_menu, _WINDOW_LIST_ACTIONS_ATTRIBUTE, ())


def _add_window_menu_action(menu, target_window, text):
    """Create a checked-as-active menu action that focuses ``target_window``."""

    action = QtGui.QAction(text.replace("&", "&&"), menu)
    action.setCheckable(True)
    action.setChecked(target_window.isActiveWindow())
    action.setProperty(_WINDOW_LIST_ENTRY_PROPERTY, True)
    action.setStatusTip(f"Show {text}")
    action.triggered.connect(
        lambda _checked=False: focus_qplot_window(target_window)
        )
    menu.addAction(action)
    return action


def focus_qplot_window(target_window):
    """Restore, raise, and activate a qPlot window selected from the menu."""

    if window_is_retired(target_window):
        return
    if target_window.isMinimized():
        target_window.showNormal()
    elif not target_window.isVisible():
        target_window.show()

    target_window.raise_()
    target_window.activateWindow()


def window_is_retired(window: object) -> bool:
    """Menus and pending additions may outlive a plot's data or native widget."""
    return (
        isinstance(window, QtCore.QObject) and sip.isdeleted(window)
    ) or (isinstance(window, PlotHost) and window.is_closed)


def minimize_window(window):
    """Minimize only a window which still owns its displayed data."""
    if not window_is_retired(window):
        window.showMinimized()


def add_confirmation_options(window, menu):
    """
    Adds shared confirmation preferences to a menu.

    """
    close_all_action = add_config_checkbox_action(
        window,
        menu,
        "Confirm before closing all plot windows",
        CONFIRM_CLOSE_ALL_KEY,
        "Ask before closing every open plot window",
        )
    quit_action = add_config_checkbox_action(
        window,
        menu,
        "Confirm before quit",
        CONFIRM_QUIT_KEY,
        "Ask before quitting qPlot",
        )
    return close_all_action, quit_action


def add_restore_defaults_option(window, menu):
    """
    Adds a reset-all-settings action to a menu.

    """
    action = QtGui.QAction("Reset all settings…", window)
    action.setStatusTip("Reset all qPlot settings to their defaults")
    action.triggered.connect(lambda: request_restore_defaults(window))
    menu.addAction(action)
    return action


def request_restore_defaults(window):
    """
    Requests a settings reset through the main window.

    """
    if hasattr(window, "restore_default_settings"):
        window.restore_default_settings()
        return

    main_window = main_window_for(window)
    if main_window is not None and hasattr(main_window, "restore_default_settings"):
        main_window.restore_default_settings()


def add_config_checkbox_action(window, menu, text, key, status_tip):
    """
    Adds a checkable config-backed action to a menu.

    """
    action = QtGui.QAction(text, window)
    action.setCheckable(True)
    action.setStatusTip(status_tip)

    def sync_checked():
        set_widget_value_without_signals(action, action.setChecked, window.config.get(key))

    sync_checked()

    def persist_checked(checked):
        previous_checked = window.config.get(key)
        persist_config_value(
            window,
            window.config,
            key,
            checked,
            "the confirmation preference",
            lambda: set_widget_value_without_signals(
                action,
                action.setChecked,
                previous_checked,
                ),
            )

    action.toggled.connect(persist_checked)
    menu.aboutToShow.connect(sync_checked)
    menu.addAction(action)
    return action


def close_all_warning_enabled(config):
    """
    Returns whether closing all plot windows should ask first.

    """
    return config.get(CONFIRM_CLOSE_ALL_KEY)


def pending_export_message(window, *, plots_only=False):
    from ._export_tasks import owner_export_tasks

    if plots_only:
        return pending_plot_export_message(getattr(window, "windows", ()))
    manager = getattr(window, "_export_task_manager", None)
    tasks = manager.tasks if manager is not None else owner_export_tasks(window)
    return _unfinished_export_message(tasks)


def pending_plot_export_message(plots):
    from ._export_tasks import owner_export_tasks

    return _unfinished_export_message(task for plot in plots for task in owner_export_tasks(plot))


def _unfinished_export_message(tasks):
    count = sum(1 for task in tasks if not task.cancelled and not task.stage.published)
    if not count:
        return ""
    noun = "export" if count == 1 else "exports"
    return f"This will cancel {count} unfinished {noun}. Completed files will be kept."


def ask_confirmation_with_dont_ask_again(
        window,
        title,
        message,
        config_key,
        default_button=qtw.QMessageBox.StandardButton.No,
        ):
    """
    Asks for confirmation and lets the user disable future prompts.

    """
    parent = window if isinstance(window, qtw.QWidget) else None
    box = qtw.QMessageBox(
        qtw.QMessageBox.Icon.Question,
        title,
        message,
        qtw.QMessageBox.StandardButton.Yes | qtw.QMessageBox.StandardButton.No,
        parent,
        )
    box.setDefaultButton(default_button)
    count = len(getattr(window, "windows", ()))
    closing_plots = config_key == CONFIRM_CLOSE_ALL_KEY
    action = "Quit qPlot"
    if closing_plots:
        action = f"Close {count} {'plot' if count == 1 else 'plots'}" if count else "Close plots"
    confirm = box.button(qtw.QMessageBox.StandardButton.Yes)
    cancel = box.button(qtw.QMessageBox.StandardButton.No)
    assert confirm is not None and cancel is not None
    confirm.setText(action)
    cancel.setText("Cancel")
    box.setInformativeText(pending_export_message(window, plots_only=closing_plots))

    dont_ask_again = qtw.QCheckBox(DO_NOT_ASK_AGAIN_LABEL)
    dont_ask_again.setToolTip("Turn off routine confirmations for this action. Warnings about unfinished exports still appear. Re-enable routine confirmations in Preferences.")
    box.setCheckBox(dont_ask_again)

    try:
        reply = box.exec()
        disable_warning = not sip.isdeleted(box) and dont_ask_again.isChecked()
    finally:
        if not sip.isdeleted(box):
            box.deleteLater()
    if reply == qtw.QMessageBox.StandardButton.Yes and disable_warning:
        persist_config_value(
            window,
            window.config,
            config_key,
            False,
            "the close-confirmation preference",
            )
    return reply


def main_window_for(window):
    """
    Finds the main qPlot window for shared window actions.

    """
    app = qtw.QApplication.instance()
    if app is None:
        return window if window.__class__.__name__ == "MainWindow" else None

    for top_level in qtw.QApplication.topLevelWidgets():
        if top_level.__class__.__name__ == "MainWindow":
            return top_level

    return window if window.__class__.__name__ == "MainWindow" else None


def toggle_main_window_front_back(window):
    """
    Brings the main qPlot window forward, or behind qPlot graph windows.

    """
    main_window = main_window_for(window)
    if main_window is None:
        return

    if main_window.isActiveWindow():
        send_main_window_behind_graphs(main_window, window)
        return

    if main_window.isMinimized():
        main_window.showNormal()
    else:
        main_window.show()

    main_window.raise_()
    main_window.activateWindow()


def send_main_window_behind_graphs(main_window, active_window):
    """
    Places graph windows above the main qPlot window without lowering qPlot
    behind unrelated applications.

    """
    app = qtw.QApplication.instance()
    if app is None:
        return

    graph_windows = [
        window for window in qtw.QApplication.topLevelWidgets()
        if window is not main_window
        and window.isVisible()
        and hasattr(window, "_guid")
        and hasattr(window, "param")
        ]
    if not graph_windows:
        return

    for graph_window in graph_windows:
        graph_window.raise_()

    if active_window in graph_windows:
        active_window.activateWindow()
    else:
        graph_windows[-1].activateWindow()


def toggle_maximized(window):
    """
    Toggles a window between maximized and normal size.

    """
    if window_is_retired(window):
        return
    if window.isMaximized():
        window.showNormal()
    else:
        window.showMaximized()


def toggle_fullscreen(window):
    """
    Toggles a window between full-screen and normal size.

    """
    if window_is_retired(window):
        return
    if window.isFullScreen():
        window.showNormal()
    else:
        window.showFullScreen()
