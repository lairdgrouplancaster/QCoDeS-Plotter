"""Run explicitly in a new process with a fresh Matplotlib directory."""

import json
import os
from pathlib import Path
from time import monotonic

from PyQt6 import QtCore

from qplot.windows.main import MainWindow
from tests._window_lifecycle import close_main_window
from tests.support.windows.plot3d import build_volume, loaded
from tests.support.windows.plot_integration import configure_temp_qplot, wait_for


def test_first_and_second_heatmap(tmp_path, monkeypatch, qapplication):
    configure_temp_qplot(monkeypatch, tmp_path)
    cache = Path(os.environ["MPLCONFIGDIR"])
    assert not list(cache.glob("fontlist*.json")), "First-use check requires an empty font cache"
    path = tmp_path / "first-use.db"
    # Uniform spacing selects the image renderer. Uneven gates use a mesh.
    guid = build_volume(path, array=True, gate_points=[-2., 0., 2.])
    window = MainWindow()
    window.startupDatabaseTimer.stop()
    window.autoPlotBox.setChecked(False)
    window.config.config["user_preference"]["confirm_close"] = False
    window.config.config["user_preference"]["confirm_close_all"] = False
    timer = QtCore.QTimer()
    timer.setInterval(10)
    ticks = []
    timer.timeout.connect(lambda: ticks.append(monotonic()))
    try:
        assert window.load_file(str(path))
        wait_for(lambda: not window._database_load_active)
        for attempt in ("first", "second"):
            ticks[:] = [monotonic()]
            timer.start()
            window.openPlot(guid)
            deadline = ticks[0] + 75
            # The worker may finish before Qt dispatches its queued render.
            # Measure until the plot has actually published an image.
            while True:
                qapplication.processEvents()
                assert monotonic() < deadline, f"{attempt} heatmap did not load"
                if window.windows:
                    plot = window.windows[0]
                    if loaded(plot) and plot.image.image is not None and plot._qplot_display_synchronized:
                        break
                QtCore.QThread.msleep(1)
            qapplication.processEvents()
            assert plot.image.image is not None and plot.image.isVisible() and plot._qplot_display_synchronized
            timer.stop()
            ticks.append(monotonic())
            print(json.dumps({"plot": attempt, "seconds": ticks[-1] - ticks[0],
                              "max_qt_gap_seconds": max(b - a for a, b in zip(ticks[:-1], ticks[1:], strict=True)),
                              "timer_interval_ms": timer.interval()}), flush=True)
            plot.close()
            wait_for(lambda: not window.windows)
    finally:
        timer.stop()
        close_main_window(window)
