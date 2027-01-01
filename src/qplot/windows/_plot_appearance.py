"""Shared widgets used by plot-item appearance dialogs."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from ._plot_axes import X_SIDES, Y_SIDES, PlotAxisSelection
from ._signal_blocking import blocked_signals

if TYPE_CHECKING:
    from ._plot1d_traces import TraceStyle
    from ._plot2d_layers import HeatmapStyle


type PlotKind = Literal["trace", "heatmap"]
type PlotEntry = tuple[PlotKind, Any]


@dataclass(frozen=True, slots=True)
class PlotAppearance:
    """Detached values for the opening view. No renderer or source references."""

    swapped: bool
    traces: tuple[tuple[Any, TraceStyle], ...]
    order: tuple[PlotEntry, ...] = ()
    heatmaps: tuple[tuple[Any, HeatmapStyle], ...] = ()
    # Axis scales and overlay sides follow the drawn grid, which can lag
    # the Swap control and survive a change of slice plane.
    displayed_transposed: bool = False
    colour: str | None = None
    colour_scale: Any = None  # Volumes extend the shared scale with slice scope.


def install_registry_order[Key, Item](registry: dict[Key, Item], keys: Sequence[Key]) -> None:
    """Only accept a permutation. Preserve references to the registry itself."""
    if len(keys) != len(registry) or set(keys) != registry.keys():
        raise ValueError("The order must include each dataset exactly once.")
    items = [(key, registry[key]) for key in keys]
    registry.clear()
    registry.update(items)


def compact_spinbox_size_hint(spin, size):
    """Fit the maximum value and suffix, including the styled editor margins."""
    option = qtw.QStyleOptionSpinBox()
    spin.initStyleOption(option)
    option.rect = QtCore.QRect(QtCore.QPoint(), size)
    edit_rect = spin.style().subControlRect(
        qtw.QStyle.ComplexControl.CC_SpinBox,
        option, qtw.QStyle.SubControl.SC_SpinBoxEditField, spin,
    )
    editor = spin.lineEdit()
    frame = qtw.QStyleOptionFrame()
    frame.initFrom(editor)
    frame.state |= qtw.QStyle.StateFlag.State_Sunken
    if editor.hasFrame():
        frame.lineWidth = editor.style().pixelMetric(
            qtw.QStyle.PixelMetric.PM_DefaultFrameWidth, frame, editor
        )
    frame.rect = QtCore.QRect(QtCore.QPoint(), edit_rect.size())
    contents = editor.style().subElementRect(
        qtw.QStyle.SubElement.SE_LineEditContents, frame, editor
    )
    text_width = editor.fontMetrics().horizontalAdvance(spin.textFromValue(spin.maximum()) + spin.suffix())
    margins = editor.textMargins()
    # QLineEdit adds two pixels on each side of its text.
    size.setWidth(size.width() - contents.width() + text_width + margins.left() + margins.right() + 4)
    return size


class SwapAxesControl(qtw.QCheckBox):
    """Follow the current editor owner, including after a volume preview takes over."""

    def __init__(self, owner: Callable[[], PlotAxisSelection]) -> None:
        super().__init__("Swap X/Y")
        self.setToolTip("Exchange the horizontal and vertical axes for the whole plot.")
        self._owner = owner
        self.toggled.connect(self._request)
        self.sync()

    def sync(self) -> None:
        owner = self._owner()
        enabled = owner.can_swap_plot_axes()
        with blocked_signals(self):
            self.setEnabled(enabled)
            self.setChecked(enabled and owner.plot_axes_swapped())

    def _request(self, checked: bool) -> None:
        if not self.isEnabled() or not self._owner().set_plot_axes_swapped(checked):
            self.sync()


class _OpacitySpinBox(qtw.QSpinBox):
    """Reserve only enough editor space for the maximum percentage."""

    def sizeHint(self):
        return compact_spinbox_size_hint(self, super().sizeHint())

    def minimumSizeHint(self):
        return self.sizeHint()


def configure_opacity_spinbox(spin: qtw.QSpinBox) -> None:
    """Keep percentage editing and keyboard steps without visible buttons."""
    spin.setRange(0, 100)
    spin.setValue(100)
    spin.setSuffix("%")
    spin.lineEdit().setPlaceholderText("Mixed")
    spin.setSingleStep(1)
    spin.setSizePolicy(qtw.QSizePolicy.Policy.Fixed, qtw.QSizePolicy.Policy.Fixed)
    # NoButtons clips the edit field with Qt's stylesheet style on Windows.
    # Zero-sized button subcontrols preserve the editor and keyboard stepping.
    spin.setStyleSheet(
        "QSpinBox::up-button, QSpinBox::down-button { width: 0px; height: 0px; border: none; }"
    )


def populate_axis_sides(combo: qtw.QComboBox, sides: Sequence[str]) -> None:
    """Preserve the assignment key independently of the displayed side label."""
    for side in sides:
        combo.addItem(side, side)


def dataset_axes_group(title, x_axis, y_axis):
    group = qtw.QGroupBox(title)
    form = qtw.QFormLayout(group)
    form.setContentsMargins(8, 6, 8, 6)
    form.setHorizontalSpacing(8)
    form.setVerticalSpacing(4)
    form.setRowWrapPolicy(qtw.QFormLayout.RowWrapPolicy.WrapLongRows)
    form.setFieldGrowthPolicy(qtw.QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
    form.setFormAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop)
    for role, text, combo, sides in (
        (qtw.QFormLayout.ItemRole.LabelRole, "Horizontal", x_axis, X_SIDES),
        (qtw.QFormLayout.ItemRole.FieldRole, "Vertical", y_axis, Y_SIDES),
    ):
        populate_axis_sides(combo, sides)
        pair = qtw.QHBoxLayout()
        pair.setSpacing(6)
        label = qtw.QLabel(text)
        label.setBuddy(combo)
        combo.setStyleSheet("QComboBox { padding: 0 2px; }")
        pair.addWidget(label)
        pair.addWidget(combo)
        form.setLayout(0, role, pair)
    return group


def visibility_opacity_row(visible, slider, spin):
    """Keep visibility and opacity together, wrapping before a cramped slider."""
    row = qtw.QWidget()
    layout = qtw.QFormLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    layout.setHorizontalSpacing(14)
    layout.setRowWrapPolicy(qtw.QFormLayout.RowWrapPolicy.WrapLongRows)
    layout.setFieldGrowthPolicy(qtw.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    layout.setLabelAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter)
    visible.setSizePolicy(qtw.QSizePolicy.Policy.Fixed, qtw.QSizePolicy.Policy.Preferred)
    controls = qtw.QWidget()
    controls_layout = qtw.QHBoxLayout(controls)
    controls_layout.setContentsMargins(0, 0, 0, 0)
    controls_layout.setSpacing(6)
    label = qtw.QLabel("Opacity")
    label.setBuddy(spin)
    controls_layout.addWidget(label, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
    slider.setMinimumWidth(80)
    controls_layout.addWidget(slider, 1)
    controls_layout.addWidget(spin)
    layout.addRow(visible, controls)
    return row


def reordered_rows[Item](
    items: Sequence[Item], source_rows: Sequence[int], destination_row: int,
) -> list[Item]:
    """Move selected rows to an insertion boundary in the original sequence.

    Ignore invalid/duplicate selections and retain the relative order of both
    selected and remaining items. Callers own registry updates and UI refreshes.
    """
    rows = sorted({row for row in source_rows if 0 <= row < len(items)})
    destination = max(0, min(destination_row, len(items)))
    selected = [items[row] for row in rows]
    destination -= sum(row < destination for row in rows)
    remaining = [item for row, item in enumerate(items) if row not in rows]
    return remaining[:destination] + selected + remaining[destination:]


class CenteredPreviewDelegate(qtw.QStyledItemDelegate):
    """Paint an icon in the centre of its cell, optionally limiting its size."""

    def __init__(self, parent=None, *, icon_size: QtCore.QSize | None = None):
        super().__init__(parent)
        self.icon_size = icon_size

    def paint(self, painter, option, index):
        icon = index.data(QtCore.Qt.ItemDataRole.DecorationRole)
        if not isinstance(icon, QtGui.QIcon) or icon.isNull():
            super().paint(painter, option, index)
            return

        styled_option = qtw.QStyleOptionViewItem(option)
        self.initStyleOption(styled_option, index)
        styled_option.text = ""
        styled_option.icon = QtGui.QIcon()

        widget = styled_option.widget
        style = widget.style() if widget else qtw.QApplication.style()
        if style is None:
            super().paint(painter, option, index)
            return
        style.drawControl(
            qtw.QStyle.ControlElement.CE_ItemViewItem,
            styled_option,
            painter,
            widget,
        )

        available = styled_option.rect.size()
        if self.icon_size is not None:
            available = available.boundedTo(self.icon_size)
        icon_size = icon.actualSize(available)
        icon_rect = QtCore.QRect(QtCore.QPoint(), icon_size)
        icon_rect.moveCenter(styled_option.rect.center())
        icon.paint(painter, icon_rect, QtCore.Qt.AlignmentFlag.AlignCenter)


class ReorderAppearanceTable(qtw.QTableWidget):
    """Three-column appearance table with internal multi-row reordering."""

    def __init__(
        self,
        dialog: Any,
        *,
        mime_type: str,
    ) -> None:
        super().__init__(0, 3, dialog)
        self.dialog = dialog
        self._column_widths_initialised = False
        self._reorder_mime_type = mime_type
        self._dragged_rows: list[int] = []
        self._drag_origin = QtCore.QModelIndex()
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self._drop_indicator = qtw.QWidget(self.viewport())
        self._drop_indicator.setAttribute(
            QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents
        )
        self._drop_indicator.setAttribute(
            QtCore.Qt.WidgetAttribute.WA_StyledBackground
        )
        self._drop_indicator.setFixedHeight(2)
        self._drop_indicator.setStyleSheet(
            "background-color: palette(highlight);"
        )
        self._drop_indicator.hide()

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        """Fit the initial layout once, retaining subsequent manual widths."""
        super().showEvent(event)
        if self._column_widths_initialised:
            return
        self._column_widths_initialised = True
        self.resizeColumnToContents(self.dialog._COL_ID)
        self.resizeColumnToContents(self.dialog._COL_PREVIEW)
        measurement_column = self.dialog._COL_MEASUREMENT
        other_widths = sum(
            self.columnWidth(column)
            for column in range(self.columnCount())
            if column != measurement_column
        )
        self.setColumnWidth(
            measurement_column,
            max(0, self.viewport().width() - other_widths),
        )

    def selectRow(self, row: int) -> None:
        """Select a whole row reliably before the table has been displayed."""

        super().selectRow(row)
        selection_model = self.selectionModel()
        model = self.model()
        if selection_model is None or model is None:
            return
        index = model.index(row, 0)
        if not index.isValid():
            return
        selection_model.select(
            index,
            QtCore.QItemSelectionModel.SelectionFlag.Select
            | QtCore.QItemSelectionModel.SelectionFlag.Rows,
        )

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        self._drag_origin = self.indexAt(event.position().toPoint())
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        try:
            super().mouseReleaseEvent(event)
        finally:
            self._drag_origin = QtCore.QModelIndex()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        self._update_reorder_cursor(event.position().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QtCore.QEvent) -> None:
        self.viewport().unsetCursor()
        super().leaveEvent(event)

    def dragEnterEvent(self, event: QtGui.QDragEnterEvent) -> None:
        if self._is_internal_reorder_drag(event):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event: QtGui.QDragMoveEvent) -> None:
        if self._is_internal_reorder_drag(event):
            self._show_drop_indicator(
                self._drop_insertion_row(event.position().toPoint())
            )
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QtGui.QDragLeaveEvent) -> None:
        self._hide_drop_indicator()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QtGui.QDropEvent) -> None:
        self._hide_drop_indicator()
        if not self._is_internal_reorder_drag(event):
            event.ignore()
            return

        source_rows = self._dragged_rows
        self._dragged_rows = []
        if not source_rows:
            event.ignore()
            return

        self.dialog._move_rows_to_position(
            source_rows,
            self._drop_insertion_row(event.position().toPoint()),
        )
        event.acceptProposedAction()

    def startDrag(self, supported_actions):
        del supported_actions
        index = self._drag_origin
        if not index.isValid():
            index = self.currentIndex()
        if not index.isValid() or index.column() == self.dialog._COL_PREVIEW:
            return

        source_rows = self.dialog._selected_rows()
        if not source_rows:
            return

        mime_data = QtCore.QMimeData()
        mime_data.setData(self._reorder_mime_type, QtCore.QByteArray())
        drag = QtGui.QDrag(self)
        drag.setMimeData(mime_data)
        self._dragged_rows = source_rows
        try:
            drag.exec(QtCore.Qt.DropAction.MoveAction)
        finally:
            self._dragged_rows = []
            self._hide_drop_indicator()

    def _is_internal_reorder_drag(self, event: QtGui.QDropEvent) -> bool:
        return (
            event.source() is self
            and event.mimeData().hasFormat(self._reorder_mime_type)
        )

    def _drop_insertion_row(self, position: QtCore.QPoint) -> int:
        index = self.indexAt(position)
        if not index.isValid():
            return self.rowCount()
        if position.y() > self.visualRect(index).center().y():
            return index.row() + 1
        return index.row()

    def _update_reorder_cursor(self, position: QtCore.QPoint) -> None:
        index = self.indexAt(position)
        if index.isValid() and index.column() != self.dialog._COL_PREVIEW:
            self.viewport().setCursor(QtCore.Qt.CursorShape.SizeVerCursor)
            return
        self.viewport().unsetCursor()

    def _show_drop_indicator(self, destination_row: int) -> None:
        if not self.rowCount():
            self._hide_drop_indicator()
            return

        destination_row = max(0, min(destination_row, self.rowCount()))
        if destination_row == self.rowCount():
            index = self.model().index(self.rowCount() - 1, 0)
            y_position = self.visualRect(index).bottom() + 1
        else:
            index = self.model().index(destination_row, 0)
            y_position = self.visualRect(index).top()
        self._drop_indicator.setGeometry(
            0,
            max(0, y_position - 1),
            self.viewport().width(),
            self._drop_indicator.height(),
        )
        self._drop_indicator.show()
        self._drop_indicator.raise_()

    def _hide_drop_indicator(self) -> None:
        self._drop_indicator.hide()


def configure_appearance_table(
    table: qtw.QTableWidget,
    dialog: Any,
    *,
    object_name: str,
    item_name: str,
) -> None:
    """Apply the common appearance-table layout and interaction policy."""

    table.setObjectName(object_name)
    table.setHorizontalHeaderLabels(["ID", "Preview", "Measurement"])
    table.setEditTriggers(qtw.QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(qtw.QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(qtw.QAbstractItemView.SelectionMode.ExtendedSelection)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.setTextElideMode(QtCore.Qt.TextElideMode.ElideRight)
    table.setIconSize(QtCore.QSize(48, 22))
    table.setHorizontalScrollBarPolicy(
        QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded
    )
    table.setToolTip(f"Drag a {item_name} up or down to change its order.")
    table.setDragEnabled(True)
    table.setAcceptDrops(True)
    table.viewport().setAcceptDrops(True)
    table.setDragDropMode(qtw.QAbstractItemView.DragDropMode.DragDrop)
    table.setDefaultDropAction(QtCore.Qt.DropAction.MoveAction)
    table.setDropIndicatorShown(False)
    table.setItemDelegateForColumn(
        dialog._COL_PREVIEW,
        CenteredPreviewDelegate(table),
    )

    horizontal_header = table.horizontalHeader()
    if horizontal_header is not None:
        header_font = horizontal_header.font()
        header_font.setBold(False)
        horizontal_header.setFont(header_font)
        for column in range(table.columnCount()):
            header_item = table.horizontalHeaderItem(column)
            if header_item is not None:
                item_font = header_item.font()
                item_font.setBold(False)
                header_item.setFont(item_font)
        horizontal_header.setFixedHeight(24)
        horizontal_header.setSectionResizeMode(
            qtw.QHeaderView.ResizeMode.Interactive,
        )

    vertical_header = table.verticalHeader()
    if vertical_header is not None:
        vertical_header.setVisible(False)
        vertical_header.setDefaultSectionSize(28)
        vertical_header.setMinimumSectionSize(24)
