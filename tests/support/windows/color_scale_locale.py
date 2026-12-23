"""Exercise colour-scale controls across locales."""

import numpy as np
import pyqtgraph as pg
import pytest
from PyQt6 import QtCore, QtTest

from tests.support.windows.heatmap_window import heatmap_window

__all__ = [
    'heatmap',
    'enter_colour_value',
]


def enter_colour_value(window, field, text):
    edit = window.colorbar_range_entry.fields[field]
    edit.setFocus()
    edit.selectAll()
    QtTest.QTest.keyClicks(edit, str(text))
    QtTest.QTest.keyClick(edit, QtCore.Qt.Key.Key_Return)


@pytest.fixture(params=["de_DE", "C", "en_US"])
def heatmap(request, qapplication):
    original_locale = QtCore.QLocale()
    QtCore.QLocale.setDefault(QtCore.QLocale(request.param))
    window = heatmap_window()
    try:
        window.initFrame()
        window.dataGrid = np.array([[0.0, 1.0], [2.0, 3.0]])
        window.image.setImage(window.dataGrid)
        window.bar = pg.ColorBarItem(values=(0.0, 3.0), colorMap=pg.colormap.get("viridis"))
        window.bar.setImageItem(window.image, insert_in=window.plot)
        assert window.setColorbarColorMap("viridis")
        window._init_colorbar_scale_controls()
        window.show()
        window.open_colorbar_scale_dialog()
        qapplication.processEvents()
        yield window
    finally:
        window.hide()
        window.deleteLater()
        qapplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        QtCore.QLocale.setDefault(original_locale)
