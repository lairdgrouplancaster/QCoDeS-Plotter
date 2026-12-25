"""Cells that paint their own text must match the rest of the themed row."""

import numpy as np
import pytest
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from qplot.configuration.themes import dark, light, pyqt
from qplot.windows._widgets import treeWidgets

State = qtw.QStyle.StateFlag
SHOWN = State.State_Enabled | State.State_Active


def painted_colours(view, delegate, index, state):
    """Return the background and the solid text colour of one painted cell."""
    option = qtw.QStyleOptionViewItem()
    option.initFrom(view)
    option.widget = view
    option.state = state
    option.rect = QtCore.QRect(0, 0, 260, 28)
    font = QtGui.QFont(view.font())
    font.setStyleStrategy(QtGui.QFont.StyleStrategy.NoAntialias)
    font.setBold(True)
    font.setPixelSize(18)
    index.model().setData(index, font, QtCore.Qt.ItemDataRole.FontRole)
    image = QtGui.QImage(260, 28, QtGui.QImage.Format.Format_RGB32)
    image.fill(view.palette().color(QtGui.QPalette.ColorRole.Base))
    painter = QtGui.QPainter(image)
    try:
        delegate.paint(painter, option, index)
    finally:
        painter.end()
    pixels = np.frombuffer(image.constBits().asstring(image.sizeInBytes()), np.uint8)
    pixels = pixels.reshape(-1, 4)[:, :3].astype(int)
    colours, counts = np.unique(pixels, axis=0, return_counts=True)
    background = colours[counts.argmax()]
    text = colours[np.abs(colours - background).sum(axis=1).argmax()]
    assert (text != background).any(), "The cell has no visible text"
    return tuple(background), tuple(text)


def setpoints_cell(host):
    tree = treeWidgets.RunList()
    tree.setParent(host)
    tree.addRuns({1: {
        "guid": "run", "is_completed": True, "sweep_parameters": ["x", "y"],
        "measure_parameters": ["signal"], "setpoint_count": 1575,
        "setpoint_shape": [45, 35], "result_count": 1575,
    }})
    index = tree.indexFromItem(tree.topLevelItem(0), tree.cols.index("Setpoints"))
    assert index.data() == "1,575 = 45 × 35"
    return tree, index


def metadata_cell(host):
    details = treeWidgets.moreInfo()
    details.setParent(host)
    tree = details.raw
    item = qtw.QTreeWidgetItem(["field", "value 123"])
    tree.addTopLevelItem(item)
    return tree, tree.indexFromItem(item, 1)


themes = pytest.mark.parametrize(
    "theme", [light, dark, pyqt], ids=lambda theme: theme.__name__,
)


@themes
@pytest.mark.parametrize("cell", [setpoints_cell, metadata_cell])
@pytest.mark.parametrize("state", [
    pytest.param(SHOWN, id="plain"),
    pytest.param(SHOWN | State.State_MouseOver, id="hovered"),
    pytest.param(SHOWN | State.State_Selected, id="selected"),
    pytest.param(State.State_Enabled | State.State_Selected, id="selected-inactive"),
    pytest.param(SHOWN | State.State_Selected | State.State_MouseOver, id="selected-hovered"),
])
def test_self_painted_text_matches_ordinary_cells(theme, cell, state):
    host = qtw.QWidget()
    try:
        host.setStyleSheet(theme.main)
        view, index = cell(host)
        view.ensurePolished()
        delegate = view.itemDelegateForIndex(index)
        assert type(delegate) is not qtw.QStyledItemDelegate
        ordinary = painted_colours(view, qtw.QStyledItemDelegate(view), index, state)
        assert painted_colours(view, delegate, index, state) == ordinary
    finally:
        host.close()
        host.deleteLater()


@themes
@pytest.mark.parametrize("selected", [False, True], ids=["unselected", "selected"])
@pytest.mark.parametrize("hovered", [False, True], ids=["elsewhere", "hovered"])
def test_disclosure_arrow_matches_the_text_beside_it(theme, selected, hovered):
    host = qtw.QMainWindow()
    try:
        host.setStyleSheet(theme.main)
        tree, value = metadata_cell(host)
        host.setCentralWidget(tree)
        item = tree.itemFromIndex(value)
        item.addChild(qtw.QTreeWidgetItem(["child", "1"]))
        item.setSelected(selected)
        host.resize(400, 200)
        host.show()
        qtw.QApplication.processEvents()

        viewport = tree.viewport()
        inside = QtCore.QPointF(tree.visualItemRect(item).center())
        outside = QtCore.QPointF(-1, -1)
        for kind in (QtCore.QEvent.Type.HoverEnter, QtCore.QEvent.Type.HoverMove):
            qtw.QApplication.sendEvent(viewport, QtGui.QHoverEvent(
                kind, inside, QtCore.QPointF(viewport.mapToGlobal(inside)), outside,
            ))
        if not hovered:
            qtw.QApplication.sendEvent(viewport, QtGui.QHoverEvent(
                QtCore.QEvent.Type.HoverLeave, outside, outside, inside,
            ))

        state = State.State_Enabled
        if tree.isActiveWindow():
            state |= State.State_Active
        if selected:
            state |= State.State_Selected
        if hovered:
            state |= State.State_MouseOver
        key = value.siblingAtColumn(0)
        background, text = painted_colours(tree, qtw.QStyledItemDelegate(tree), key, state)

        image = QtGui.QImage(40, 28, QtGui.QImage.Format.Format_RGB32)
        image.fill(QtGui.QColor(*(int(value) for value in reversed(background))))
        painter = QtGui.QPainter(image)
        try:
            tree.drawBranches(painter, image.rect(), key)
        finally:
            painter.end()
        pixels = np.frombuffer(image.constBits().asstring(image.sizeInBytes()), np.uint8)
        pixels = pixels.reshape(-1, 4)[:, :3].astype(int)
        arrow = pixels[np.abs(pixels - background).sum(axis=1).argmax()]
        assert tuple(arrow) == text
    finally:
        host.close()
        host.deleteLater()
