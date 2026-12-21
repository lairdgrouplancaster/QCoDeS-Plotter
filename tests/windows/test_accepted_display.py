"""Observe a display through callbacks before the replacement has been drawn."""

import numpy as np
import pytest
from pyqtgraph.exporters import CSVExporter

from qplot.windows._plot_publication import RefreshSkipped
from tests.support.windows.plot3d import build_volume, loaded
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)


@pytest.fixture
def volume(tmp_path, main):
    window, errors = main
    path = tmp_path / "accepted.db"
    guid = build_volume(path)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    window.openPlot(guid)
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    plot = window.windows[0]
    plot.spinBox.setValue(0.)
    yield window, plot
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


def test_cut_export_keeps_accepted_samples_and_provenance_until_drawing(volume, monkeypatch):
    window, plot = volume
    plot.show_hover_pixel_outline(1, 1)
    plot.openSweep("h")
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    cut = window.windows[-1]

    def export():
        return cut._capture_line_csv(CSVExporter(cut.plot))

    previous = export()
    captures = []

    def interrupt(worker):
        captures.append(export())
        raise RefreshSkipped("deferred cut")

    with monkeypatch.context() as fault:
        fault.setattr(cut.plot_state_overlay, "rendering", interrupt)
        plot.select_slice(2)
        wait_for(lambda: loaded(plot) and loaded(cut) and captures)
    for capture in (*captures, export()):
        np.testing.assert_array_equal(capture.columns[1], [134, 130, 155])
        assert capture.constants == previous.constants
    cut.refresh_plot_data()
    wait_for(lambda: loaded(cut))
    current = export()
    np.testing.assert_array_equal(current.columns[1], [434, 430, 455])
    assert "field=4.0 V" in dict(current.constants)["cut"]
