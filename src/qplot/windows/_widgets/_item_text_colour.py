"""Theme colour for table cells whose delegates paint their own text."""

import numpy as np
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

_PROBE_RECT = QtCore.QRect(0, 0, 64, 32)
_PROBE_TEXT = "M"


def item_text_colour(option: qtw.QStyleOptionViewItem) -> QtGui.QColor:
    """Return the colour the active theme gives this item's text.

    A theme can recolour selected and hovered rows in its style sheet. Qt
    applies those colours while it paints and has no query for them, and the
    palette alone gives the wrong answer. Paint a letter with the same option
    and read its colour, so the style sheet stays the only definition.
    """
    states = qtw.QStyle.StateFlag
    selected = bool(option.state & states.State_Selected)
    fallback = option.palette.color(
        QtGui.QPalette.ColorRole.HighlightedText if selected else QtGui.QPalette.ColorRole.Text
    )
    if not selected and not option.state & states.State_MouseOver:
        return fallback
    widget = option.widget
    style = widget.style() if widget is not None else qtw.QApplication.style()
    if style is None:
        return fallback

    probe = qtw.QStyleOptionViewItem(option)
    probe.rect = _PROBE_RECT
    probe.features = qtw.QStyleOptionViewItem.ViewItemFeature.HasDisplay
    probe.icon = QtGui.QIcon()
    probe.displayAlignment = QtCore.Qt.AlignmentFlag.AlignCenter
    probe.state &= ~states.State_HasFocus
    # Thick strokes without smoothing contain pixels of the exact text colour.
    font = QtGui.QFont(option.font)
    font.setPixelSize(20)
    font.setBold(True)
    font.setStyleStrategy(QtGui.QFont.StyleStrategy.NoAntialias)
    probe.font = font
    probe.fontMetrics = QtGui.QFontMetrics(font)

    blank, lettered = (_painted(style, probe, text) for text in ("", _PROBE_TEXT))
    difference = np.abs(lettered - blank).sum(axis=1)
    strongest = int(difference.argmax())
    if not difference[strongest]:
        return fallback
    blue, green, red = (int(value) for value in lettered[strongest])
    return QtGui.QColor(red, green, blue)


def _painted(style: qtw.QStyle, option: qtw.QStyleOptionViewItem, text: str) -> np.ndarray:
    """Return the blue, green and red values of each pixel in a painted item."""
    option.text = text
    image = QtGui.QImage(_PROBE_RECT.size(), QtGui.QImage.Format.Format_RGB32)
    image.fill(option.palette.color(QtGui.QPalette.ColorRole.Base))
    painter = QtGui.QPainter(image)
    try:
        style.drawControl(
            qtw.QStyle.ControlElement.CE_ItemViewItem, option, painter, option.widget,
        )
    finally:
        painter.end()
    bits = image.constBits()
    if bits is None:
        return np.zeros((1, 3), dtype=int)
    data = np.frombuffer(bits.asstring(image.sizeInBytes()), dtype=np.uint8)
    return data.reshape(-1, 4)[:, :3].astype(int)
