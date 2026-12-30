"""A colour refusal must leave a real viewport for bounded plot CSV."""
from decimal import Decimal

import numpy as np
import pytest
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QApplication

from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_integration import (
    csv_rows,
    export_real_plot_csv,
    wait_for,
)
from tests.support.windows.sql_heatmap import idle


def wheel_step(plot):
    view = plot.widget.viewport()
    centre = plot.widget.mapFromScene(plot.vb.sceneBoundingRect().center())
    QApplication.sendEvent(view, QWheelEvent(
        QPointF(centre), QPointF(view.mapToGlobal(centre)), QPoint(), QPoint(0, 120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False,
    ))


@pytest.mark.parametrize("action", ["swap", "wheel"])
def test_export_refused_map_after_navigation(action, tmp_path, monkeypatch):
    width = 60
    records = [
        {"x": np.arange(width, dtype=float), "slow": np.full(width, float(y)),
         "signal": 2**60 + width * y + np.arange(width, dtype=np.int64)}
        for y in range(3)
    ]
    expected = {(x, y): 2**60 + width * y + x for y in range(3) for x in range(width)}
    with array_plot(tmp_path, monkeypatch, records, heatmap=True, shape=(40000, width)) as (_, plot):
        idle(plot)

        def check_csv(name, cells):
            target = tmp_path / f"{name}.csv"
            assert export_real_plot_csv(monkeypatch, plot, target)
            rows = csv_rows(target)[1:]
            actual = [(Decimal(x), Decimal(y), Decimal(z)) for x, y, z in rows if z not in ("", "nan")]
            assert len(actual) == len(cells)
            assert {(x, y): z for x, y, z in actual} == cells

        def change_view(change):
            old = plot.worker
            change()
            wait_for(lambda: plot.worker is not old and not plot.worker.running and plot.display_synchronized)
            idle(plot)

        assert "precision" in plot.plot_state_overlay.title_label.text()
        check_csv("initial", expected)
        if action == "swap":
            change_view(lambda: plot.set_plot_axes_swapped(True))
            (xmin, xmax), (ymin, ymax) = plot.vb.viewRange()
            assert xmin <= 0 and xmax >= 2 and ymin <= 0 and ymax >= width - 1
            expected = {(y, x): z for (x, y), z in expected.items()}
            visible = expected
        else:
            change_view(lambda: wheel_step(plot))
            (xmin, xmax), (ymin, ymax) = plot.vb.viewRange()
            visible = {(x, y): z for (x, y), z in expected.items()
                       if xmin <= x <= xmax and ymin <= y <= ymax}
            assert len(expected) / 2 < len(visible) < len(expected)
        check_csv("changed", visible)
        change_view(plot.refresh_plot_data)
        check_csv("refreshed", visible)
        if action == "wheel":
            change_view(plot.vb.autoRange)
            check_csv("reset", expected)
