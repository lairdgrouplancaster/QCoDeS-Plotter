from typing import Any

from PyQt6 import QtCore, sip
from PyQt6 import QtWidgets as qtw

_NO_ALIGNMENT = QtCore.Qt.AlignmentFlag(0)


class QDock_context(qtw.QDockWidget):
    """
    A custom QDockWidget designed to emulate a side QToolbar.
    
    """
    def __init__(self, *args, **kargs):
        super().__init__(*args, **kargs)
        
        self.setTitleBarWidget(qtw.QWidget(self))
        
        self.event_filter = contextMenuFilter(self, self.parent())
        self.installEventFilter(self.event_filter)
        
        core_widget = qtw.QFrame()
        self.setWidget(core_widget)
        
        self.content_layout = self.VBox_context(self.event_filter, core_widget)
        
    
    ### Overwrite add functions to add to main layout
    def addLayout(self, *args: Any, **kargs: Any) -> "QDock_context.HBox_context":
        layout = self.HBox_context(self.event_filter, *args, **kargs)
        self.content_layout.addLayout(layout)
        return layout
        
    def addWidget(self, *args: Any, **kargs: Any) -> None:
        self.content_layout.addWidget(*args, **kargs)
    
    ### SUB CLASS LAYOUT TO CARRY CONTEXT MENU THROUGH ###
    class VBox_context(qtw.QVBoxLayout):
        def __init__(self, event_filter, *args, **kargs):
            super().__init__(*args, **kargs)
            self.event_filter = event_filter
            
        def addWidget(
                self,
                widget: qtw.QWidget | None,
                stretch: int = 0,
                alignment: QtCore.Qt.AlignmentFlag = _NO_ALIGNMENT,
                ) -> None:
            if widget is not None:
                widget.installEventFilter(self.event_filter)
            for child in self.findChildren(qtw.QWidget):
                child.installEventFilter(self.event_filter)

            super().addWidget(widget, stretch, alignment)
            
    class HBox_context(qtw.QHBoxLayout):
        def __init__(self, event_filter, *args, **kargs):
            super().__init__(*args, **kargs)
            self.event_filter = event_filter
            
        def addWidget(
                self,
                widget: qtw.QWidget | None,
                stretch: int = 0,
                alignment: QtCore.Qt.AlignmentFlag = _NO_ALIGNMENT,
                ) -> None:
            if widget is not None:
                widget.installEventFilter(self.event_filter)
            for child in self.findChildren(qtw.QWidget):
                child.installEventFilter(self.event_filter)
            
            super().addWidget(widget, stretch, alignment)
            
                
class contextMenuFilter(QtCore.QObject):
    """Filter to show toggle menu from any widget inside the dock."""
    def __init__(self, parent, main_window):
        super().__init__(parent)
        self.main_window = main_window

    def eventFilter(self, obj, event):
        """
        Event handler for right-clicking on a QDock_context
        Produces a context menu for toggling display of toolbars and dockwidgets

        Parameters
        ----------
        obj :
            Unused by required slot.
        event : PyQt6.QtCore.QEvent.Type.ContextMenu
            
        Returns
        -------
        bool
            Whether to show context menu.

        """
        if event.type() == QtCore.QEvent.Type.ContextMenu:
            menu = qtw.QMenu(self.main_window)

            # Find toolbar and dock widgets to add to context menu
            for toolbar in self.main_window.findChildren(qtw.QToolBar):
                menu.addAction(toolbar.toggleViewAction())

            for dock in self.main_window.findChildren(qtw.QDockWidget):
                menu.addAction(dock.toggleViewAction())

            # Display context menu
            try:
                menu.exec(event.globalPos())
            finally:
                if not sip.isdeleted(menu):
                    menu.deleteLater()
            return True
        return False
