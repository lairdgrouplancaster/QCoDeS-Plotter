"""Heatmap canvas for checking interactions without a database reader."""

from types import SimpleNamespace

import pyqtgraph as pg
from PyQt6 import QtCore

from qplot.windows._dataset_handle import DatasetHandle, DatasetKey
from qplot.windows._subplots import custom_viewbox
from qplot.windows.plot2d import plot2d


def heatmap_window() -> plot2d:
    """Construct the real range owner without scheduling a measurement read."""
    dataset = SimpleNamespace(run_id=1, number_of_results=4)
    key = DatasetKey("database.db", "guid")
    window = plot2d(
        key, SimpleNamespace(name="signal", label="Signal", unit="A"), None,
        QtCore.QThreadPool.globalInstance(), {key: DatasetHandle(dataset)},
    )
    window.widget = pg.GraphicsLayoutWidget()
    window.setCentralWidget(window.widget)
    window.vb = custom_viewbox()
    window.plot = window.widget.addPlot(viewBox=window.vb)
    window.vb.setParent(window.plot)
    return window
