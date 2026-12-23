from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Protocol, cast, overload

from PyQt6 import (
    QtCore,
    QtGui,
)
from PyQt6 import (
    QtWidgets as qtw,
)

from qplot.tools.operation_registry import (
    OperationCall,
    OperationKind,
    OperationSpec,
    OperationValidationError,
    derivative_label,
    operation_specs_for,
)

from .dropbox import expandingComboBox


@dataclass(frozen=True)
class OperationEntry:
    key: str
    value: str | bool | None


@dataclass(frozen=True)
class OperationsState:
    """Ordered enabled operations, preserving exact editor text and Apply identity."""

    entries: tuple[OperationEntry, ...]
    apply_generation: int
    cut_input_x: str | None = None


class OperationsDock(Protocol):
    @property
    def event_filter(self) -> QtCore.QObject: ...

    @property
    def VBox_context(self) -> Callable[[QtCore.QObject, qtw.QWidget], qtw.QVBoxLayout]: ...

    @property
    def HBox_context(self) -> Callable[[QtCore.QObject], qtw.QHBoxLayout]: ...


class OperationsWindow(Protocol):
    @property
    def oper_dock(self) -> OperationsDock: ...

    @property
    def operation_kind(self) -> OperationKind: ...

    @property
    def axis_options(self) -> dict[str, str]: ...


def operations_widget(window: OperationsWindow) -> "operations_options_base":
    """Select the panel by its declared surface, including inherited plot kinds."""
    panels = {
        panel.operation_kind: panel
        for panel in (operations_options_1d, operations_options_2d, operations_options_sweep)
    }
    try:
        panel_type = panels[window.operation_kind]
    except (AttributeError, KeyError) as error:
        choices = ", ".join(map(repr, panels))
        raise TypeError(f"Plot windows must declare operation_kind as one of {choices}") from error
    if panel_type is operations_options_1d and getattr(window, "bind_cut_operations", False):
        return CutOperations(window)
    return panel_type(window)


class operations_options_base(qtw.QWidget):
    """Own the ordered editors for a registered set of operations."""

    operation_kind: OperationKind

    def __init__(self, main: OperationsWindow):
        super().__init__()
        self._window = main
        
        # Make filter to propagate context menu to widgets.
        self.filter = self._window.oper_dock.event_filter
        self.main_layout = self._window.oper_dock.VBox_context(self.filter, self)

        self.main_layout.addWidget(qtw.QLabel("Data Operations"))

        # Controls order to perform and user inputs
        self.list_order = draggableListWidget()
        self.list_order.setDragDropMode(qtw.QAbstractItemView.DragDropMode.InternalMove)
        self.list_order.setToolTip(
            "Drag operations up or down to change the order in which they are applied."
        )
        self.main_layout.addWidget(self.list_order)

        # Buttons
        but_l = self._window.oper_dock.HBox_context(self.filter)
        self.apply_but = qtw.QPushButton("Apply/Refresh")
        self.apply_but.setToolTip("Apply selected operations and refresh the plot")
        self._apply_generation = 0
        self.apply_but.clicked.connect(self._record_apply_request)
        but_l.addWidget(self.apply_but)
        clear_but = qtw.QPushButton("Clear")
        clear_but.setToolTip("Clear all selected operations")
        clear_but.clicked.connect(self.hide_all)
        but_l.addWidget(clear_but)
        
        self.main_layout.addLayout(but_l)

        # Allows user to toggle options
        self.list_options = qtw.QListWidget()
        self.list_options.setToolTip("Tick an operation to add it to the processing order, then use Apply/Refresh.")
        # Some platform styles draw the vertical scrollbar as an overlay.  Keep
        # the option-row controls clear of that area, rather than allowing the
        # checkboxes to extend underneath it.
        scrollbar = self.list_options.verticalScrollBar()
        style = self.style()
        assert scrollbar is not None and style is not None
        scrollbar_extent = max(
            scrollbar.sizeHint().width(),
            style.pixelMetric(
                qtw.QStyle.PixelMetric.PM_ScrollBarExtent,
                ),
            )
        self.list_options.setViewportMargins(0, 0, scrollbar_extent, 0)
        self.main_layout.addWidget(self.list_options)
        
        self.add_all_options()


    def _record_apply_request(self) -> None:
        """Identify refreshes explicitly requested from the operations panel."""

        self._apply_generation += 1
        
        
    def add_option(self, spec: OperationSpec) -> None:
        """Create an enable toggle and editor for one registered operation."""
        row = optionToggleRowItem(spec)
        self.list_options.addItem(row)
        self.list_options.setItemWidget(row, row.row_widget)
        row.input.stateChanged.connect(
            lambda state: self.add_or_remove_operation(state, row.operation_row)
        )

    def add_or_remove_operation(self, add: int, item: "rowItem") -> None:
        """Keep each editor in order while hidden, discarding disabled input."""
        if self.list_order.row(item) == -1:
            self.list_order.addItem(item)
            self.list_order.setItemWidget(item, item.row_widget)
        item.setHidden(not add)
        if not add:
            item.reset()

    def add_all_options(self) -> None:
        """Create the available editors from this panel's operation registry."""
        for spec in operation_specs_for(self.operation_kind):
            self.add_option(spec)
        self.list_options.adjustSize()
            
    
    def _enabled_rows(self) -> Iterator["rowItem"]:
        for index in range(self.list_order.count()):
            row = cast(rowItem, self.list_order.item(index))
            if not row.isHidden():
                yield row

    def has_enabled_operations(self) -> bool:
        """Include draft operations, even if their inputs are incomplete."""
        return next(self._enabled_rows(), None) is not None

    def _options(self) -> Iterator["optionToggleRowItem"]:
        for index in range(self.list_options.count()):
            yield cast(optionToggleRowItem, self.list_options.item(index))

    def set_derivative_labels(self, value: str, axes: Mapping[str, str]) -> None:
        """Label slice operations using current axis names without changing their keys."""
        for option in self._options():
            axis = option.spec.derivative_axis
            label = (derivative_label(value, axes[axis]) if axis is not None and axis in axes
                     else option.spec.name)
            option.set_label(label)

    def capture_state(self, *, transpose: bool = False) -> OperationsState:
        entries = []
        for row in self._enabled_rows():
            key = row.spec.transposed_key if transpose else None
            entries.append(OperationEntry(key or row.spec.key, row.editor_value()))
        return OperationsState(tuple(entries), self._apply_generation)

    def restore_state(self, state: OperationsState) -> None:
        """Replace panel contents without parsing or rounding input text."""
        specs = {spec.key for spec in operation_specs_for(self.operation_kind)}
        if any(entry.key not in specs for entry in state.entries):
            raise ValueError("The target plot does not support an operation in this state.")
        # Rebuild the rows so prior hidden/reordered entries cannot change the
        # restored execution order. No caller owns the panel's individual rows.
        self.list_order.clear()
        self.list_options.clear()
        self.add_all_options()
        options = {item.spec.key: item for item in self._options()}
        for entry in state.entries:
            option = options[entry.key]
            option.input.setChecked(True)
            option.operation_row.restore_editor_value(entry.value)
        self._apply_generation = state.apply_generation

    @QtCore.pyqtSlot()
    def hide_all(self) -> None:
        for item in self._options():
            item.input.setChecked(False)
            
    
    def get_data(self) -> list[OperationCall]:
        """
        Bind each enabled operation to its validated input in display order.

        Returns
        -------
        operations : list[callable]
            List of functions to be performed on the data during refresh.

        """
        return [row.spec.bind(row.accepted_input(), label=row.label) for row in self._enabled_rows()]


class draggableListWidget(qtw.QListWidget):
    """Keep operation editors intact when a row is dropped back into its own slot."""

    def dragMoveEvent(self, event: QtGui.QDragMoveEvent | None) -> None:
        if event is None:
            return

        target = self.row(self.itemAt(event.position().toPoint()))
        current = self.currentRow()
        if current == self.count() - 1 and target == -1:
            event.ignore()
            return
        super().dragMoveEvent(event)
        # Qt decides whether the pointer is above or below the following row.
        # Only a drop below it actually moves the operation down.
        if (
            target == current + 1
            and event.isAccepted()
            and self.dropIndicatorPosition() != self.DropIndicatorPosition.BelowItem
        ):
            event.ignore()
             
    @overload
    def addItem(self, item: qtw.QListWidgetItem | None) -> None: ...

    @overload
    def addItem(self, item: str | None) -> None: ...

    def addItem(self, item: qtw.QListWidgetItem | str | None) -> None:
        super().addItem(item)
        if isinstance(item, qtw.QListWidgetItem):
            item.setToolTip(self.toolTip())
   
class rowItem(qtw.QListWidgetItem):
    """Own the editor and validation for a single operation or its toggle."""

    def __init__(self, spec: OperationSpec, *, toggle: bool = False):
        super().__init__()
        self.spec = spec
        label = spec.name
        input_type = bool if toggle else spec.input_type
        default = False if toggle else spec.default
        self._label = qtw.QLabel(label)
        self.input: qtw.QCheckBox | qtw.QLineEdit | expandingComboBox | None
        
        self.row_widget = qtw.QWidget()
        row_layout = qtw.QHBoxLayout()
        self.row_widget.setLayout(row_layout)
        
        row_layout.addWidget(self._label)
        row_layout.setContentsMargins(5, 5, 5, 5)
        
        if input_type is bool: # on/off tickbox
            checkbox = qtw.QCheckBox()
            self.input = checkbox
            checkbox.setToolTip(f"Enable or disable {label}")
        
        elif input_type in [int, float, Decimal, str]: # Textbox input
            line_edit = qtw.QLineEdit()
            self.input = line_edit
            line_edit.setToolTip(
                (spec.input_help or f"Enter the value for {label}.")
                + " Use Apply/Refresh to update the plot."
            )
            # Restrict user input to reduce errors
            if input_type is int:
                line_edit.setValidator(QtGui.QIntValidator())
            elif input_type in (float, Decimal):
                validator = QtGui.QDoubleValidator()
                validator.setNotation(QtGui.QDoubleValidator.Notation.ScientificNotation)
                locale = QtCore.QLocale("C")
                locale.setNumberOptions(locale.numberOptions() | QtCore.QLocale.NumberOption.RejectGroupSeparator)
                validator.setLocale(locale)
                line_edit.setValidator(validator)
        
        elif input_type is None: # No input needed
            self.input = None
            
        elif isinstance(input_type, (list, tuple)): # Select from options
            combo_box = expandingComboBox()
            self.input = combo_box
            combo_box.addItems(list(input_type))
            combo_box.setToolTip(f"Choose the setting for {label}, then use Apply/Refresh.")
            
        else:
            raise TypeError(
                f"Invalid input type: {input_type}, must be int, float, Decimal"
                ", str, bool, None, or an array of values.")
            
        row_layout.addStretch() # push to edges
        if self.input is not None:
            row_layout.addWidget(self.input)
            if isinstance(self.input, qtw.QCheckBox):
                self.input.setChecked(True if default == True else False)
            else:
                self.input.setPlaceholderText(str(default))
            
        # pyqt defaults height of widget to 0, what?
        self.setSizeHint(self.row_widget.sizeHint())
        

    def reset(self) -> None:
        """Clear the editor while retaining the configured default."""
        if isinstance(self.input, qtw.QCheckBox):
            self.input.setChecked(False)
        elif isinstance(self.input, qtw.QLineEdit):
            self.input.setText("")
        elif isinstance(self.input, qtw.QComboBox):
            self.input.setCurrentIndex(-1)

    def output(self) -> object:
        """Read the current editor value without applying a default."""
        value = self.editor_value()
        return self.spec.convert_input(value) if isinstance(self.input, qtw.QLineEdit) else value

    def accepted_input(self) -> str | bool | None:
        """Apply the editor's locale and syntax rules before registry conversion."""
        if (isinstance(self.input, qtw.QLineEdit)
                and self.input.text() and not self.input.hasAcceptableInput()):
            raise OperationValidationError(f"{self.label}: enter a valid value.")
        return self.editor_value()

    def validated_output(self) -> object:
        """Resolve an enabled operation's input or report a labelled error."""
        return self.spec.resolve_input(self.accepted_input(), label=self.label)

    def editor_value(self) -> str | bool | None:
        if isinstance(self.input, qtw.QLineEdit):
            return self.input.text()
        if isinstance(self.input, qtw.QComboBox):
            return self.input.currentText()
        if isinstance(self.input, qtw.QCheckBox):
            return self.input.isChecked()
        return None

    def restore_editor_value(self, value: str | bool | None) -> None:
        if isinstance(self.input, qtw.QLineEdit) and isinstance(value, str):
            self.input.setText(value)
        elif isinstance(self.input, qtw.QComboBox) and isinstance(value, str):
            self.input.setCurrentText(value)
        elif isinstance(self.input, qtw.QCheckBox) and isinstance(value, bool):
            self.input.setChecked(value)

    @property 
    def label(self) -> str:
        return self._label.text()

    def set_label(self, text: str) -> None:
        self._label.setText(text)



class optionToggleRowItem(rowItem):
    input: qtw.QCheckBox

    def __init__(self, spec: OperationSpec):
        super().__init__(spec, toggle=True)
        self.operation_row = rowItem(spec)

    def set_label(self, text: str) -> None:
        super().set_label(text)
        self.operation_row.set_label(text)


class operations_options_common(operations_options_base):
    operation_kind: OperationKind


class operations_options_1d(operations_options_common):
    operation_kind = "plot1d"


class CutOperations(operations_options_1d):
    """Keep the applied cut calculation separate from display and draft edits."""

    def __init__(self, main: OperationsWindow):
        super().__init__(main)
        self._applied = OperationsState((), 0)
        self._calls: tuple[OperationCall, ...] = ()
        self._apply_error: str | None = None
        self.apply_but.setToolTip(
            "Recalculate from the original cut samples using the current X and Y axes. "
            "Swap X/Y alone moves the calculated values without changing them."
        )

    def _record_apply_request(self) -> None:
        super()._record_apply_request()
        # A frozen cut may queue this refresh behind another worker. Bind
        # the rows and the axes together now, before any further edits.
        try:
            calls = super().get_data()
        except OperationValidationError as error:
            self._apply_error = str(error)
            return
        self._apply_error = None
        input_x = self._window.axis_options["x"] if calls else None
        self._applied = replace(super().capture_state(), cut_input_x=input_x)
        self._calls = tuple(calls)

    def get_data(self) -> list[OperationCall]:
        # Report validation through the standard refresh path. An invalid
        # draft cannot replace the calculation on the next passive update.
        if self._apply_error is not None:
            message, self._apply_error = self._apply_error, None
            raise OperationValidationError(message)
        return list(self._calls)

    def capture_state(self, *, transpose: bool = False) -> OperationsState:
        # A promoted frozen cut keeps its physical input even if displayed
        # on different sides. Only Apply/Refresh selects a different input.
        return self._applied

    def restore_state(self, state: OperationsState) -> None:
        super().restore_state(state)
        self._apply_error = None
        self._calls = tuple(super().get_data())
        self._applied = state


class operations_options_2d(operations_options_common):
    operation_kind = "plot2d"
    
class operations_options_sweep(operations_options_common):
    operation_kind = "sweeper"
