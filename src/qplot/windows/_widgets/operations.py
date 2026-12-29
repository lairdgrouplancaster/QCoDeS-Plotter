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
    OperationQuantity,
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
    draft: tuple[OperationEntry, ...] | None = None
    limit_quantity: OperationQuantity | None = None

    def transposed(self, kind: OperationKind) -> "OperationsState":
        """Retain physical operations, including drafts, in the opposite view."""
        keys = {s.key: s.transposed_key or s.key for s in operation_specs_for(kind)}

        def transpose(entries: tuple[OperationEntry, ...]) -> tuple[OperationEntry, ...]:
            return tuple(replace(e, key=keys[e.key]) for e in entries)

        return replace(self, entries=transpose(self.entries),
                       draft=None if self.draft is None else transpose(self.draft))

    def description(self, kind: OperationKind) -> str:
        """Describe only accepted entries, including the defaults used for blank inputs."""
        specs = {s.key: s for s in operation_specs_for(kind)}
        labels = []
        for entry in self.entries:
            spec = specs[entry.key]
            label = spec.name
            if spec.input_type is not None:
                label += f" ({spec.resolve_input(entry.value, label=label)})"
            labels.append(label)
        return " then ".join(labels)

    def for_input(
        self, kind: OperationKind, axes: Mapping[str, str], quantity: OperationQuantity,
    ) -> "OperationsState":
        """Bind each limit to the input and the physical derivatives before it."""
        specs = {spec.key: spec for spec in operation_specs_for(kind)}
        # A derivative consumes a physical denominator, potentially a
        # projected and already processed signal. A preceding setpoint
        # limit, by contrast, does not depend on that signal.
        physical = {axis: OperationQuantity(name) for axis, name in axes.items()}
        if kind == "plot1d" and quantity.component != "imag_vs_real":
            if self.cut_input_x is not None and self.cut_input_x != axes["x"]:
                # Live and frozen cuts retain their original computation axes.
                physical["x"], physical["y"] = physical["y"], physical["x"]
            if physical["x"].parameter == quantity.parameter:
                physical["x"], quantity = quantity, physical["y"]
        expected = None
        for entry in self.entries:
            spec = specs[entry.key]
            if spec.requires_same_quantity:
                # Each successive signature includes all earlier derivatives.
                expected = quantity
            quantity = quantity.after(spec, physical)
        if self.limit_quantity is not None and self.limit_quantity != expected:
            raise OperationValidationError(
                "The measured quantity has changed. Review the limits and select "
                "Apply/Refresh to use the new quantity. The previous result is still shown."
            )
        return self if expected == self.limit_quantity else replace(self, limit_quantity=expected)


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

    requested = QtCore.pyqtSignal(object)
    rejected = QtCore.pyqtSignal(str)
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
        self._applied = OperationsState((), 0)
        self._generation = 0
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
        """Validate before queuing work. Subsequent edits do not replace the request."""
        try:
            calls = self.bind_draft()
        except OperationValidationError as error:
            self.rejected.emit(str(error))
            return
        self._generation += 1
        self.requested.emit(OperationsState(
            self._draft_entries(), self._generation, self._operation_input() if calls else None,
        ))

    def accept_state(self, state: OperationsState) -> None:
        """Keep the committed calculation, leaving any subsequent edits alone."""
        self._applied = state
        self._generation = max(self._generation, state.apply_generation)

    def _operation_input(self) -> str | None:
        return None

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
        return bool(self._applied.entries) or next(self._enabled_rows(), None) is not None

    def blocks_quantity_change(self) -> bool:
        """Protect numerical limits when a line is reprocessed against a different Y."""
        if self._applied.cut_input_x is not None:
            return False  # Cut calculations retain their original physical inputs.
        return self.protects_quantity(self._applied)

    def protects_quantity(self, state: OperationsState) -> bool:
        protected = {spec.key for spec in operation_specs_for(self.operation_kind)
                     if spec.requires_same_quantity}
        return any(entry.key in protected for entry in state.entries)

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

    def _draft_entries(self) -> tuple[OperationEntry, ...]:
        return tuple(OperationEntry(row.spec.key, row.editor_value()) for row in self._enabled_rows())

    @property
    def applied_state(self) -> OperationsState:
        """Only a published calculation may become the next passive request."""
        return self._applied

    def capture_state(self, *, transpose: bool = False) -> OperationsState:
        """Keep a separate editor draft when moving or transposing a plot."""
        entries = self._applied.entries
        draft = self._draft_entries()
        state = replace(self._applied, draft=None if draft == entries else draft)
        return state.transposed(self.operation_kind) if transpose else state

    def restore_state(self, state: OperationsState) -> None:
        """Restore the applied calculation without validating an unfinished edit."""
        specs = {spec.key: spec for spec in operation_specs_for(self.operation_kind)}
        draft = state.entries if state.draft is None else state.draft
        if any(entry.key not in specs for entry in (*state.entries, *draft)):
            raise ValueError("The target plot does not support an operation in this state.")
        self.get_data(state)  # Validate before replacing any editor.
        # Rebuild the rows so prior hidden/reordered entries cannot change the
        # restored execution order. No caller owns the panel's individual rows.
        self.list_order.clear()
        self.list_options.clear()
        self.add_all_options()
        options = {item.spec.key: item for item in self._options()}
        for entry in draft:
            option = options[entry.key]
            option.input.setChecked(True)
            option.operation_row.restore_editor_value(entry.value)
        self.accept_state(replace(state, draft=None))

    @QtCore.pyqtSlot()
    def hide_all(self) -> None:
        for item in self._options():
            item.input.setChecked(False)
            
    
    def get_data(self, state: OperationsState | None = None) -> list[OperationCall]:
        """Compile an immutable submission or the last successfully applied state."""
        specs = {spec.key: spec for spec in operation_specs_for(self.operation_kind)}
        return [specs[e.key].bind(e.value, label=specs[e.key].name)
                for e in (state or self._applied).entries]

    def bind_draft(self) -> list[OperationCall]:
        """Validate the editor without committing it."""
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
        self.apply_but.setToolTip(
            "Recalculate from the original cut samples using the current X and Y axes. "
            "Swap X/Y alone moves the calculated values without changing them."
        )

    def _operation_input(self) -> str:
        return self._window.axis_options["x"]


class operations_options_2d(operations_options_common):
    operation_kind = "plot2d"
    
class operations_options_sweep(operations_options_common):
    operation_kind = "sweeper"
