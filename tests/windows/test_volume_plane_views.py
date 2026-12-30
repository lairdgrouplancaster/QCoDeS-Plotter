"""A plane's accepted view belongs to its physical axes, independently of the selectors."""

import numpy as np
import pytest
from PyQt6 import QtCore

from qplot.windows._heatmap_viewport import AxisRanges
from qplot.windows._plot_refresh_ui import PlotRefreshUi
from tests.support.windows.differentiation_integration import (
    apply_operations,
    held_load,
    operation_option,
)
from tests.support.windows.plot3d import build_volume, loaded
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    csv_rows,
    export_real_plot_csv,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.sql_heatmap import view

GATES = (100., 120., 170., 200.)
BIASES = (0., 3.)


def settle(plot):
    wait_for(lambda: not plot.refresh_blocks_retirement)
    plot.widget.grab()


@pytest.fixture
def volume(main, tmp_path):
    window, errors = main
    path = tmp_path / "planes.db"
    guid = build_volume(path, array=True, gate_points=GATES)
    protected = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: window.run_selection.guid == guid)
    window.openPlot(guid)
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    plot, = window.windows
    plot.spinBox.setValue(0)
    settle(plot)
    yield window, plot
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


def zoom(plot, ranges):
    view(plot, ranges)
    plot.vb.sigRangeChangedManually.emit([True, True])
    settle(plot)
    np.testing.assert_allclose(plot.vb.viewRange(), [ranges.x, ranges.y])


def select(plot, axis, name):
    plot.axis_dropdown[axis].setCurrentText(name)
    settle(plot)
    assert plot.axis_param[axis].name == name


@pytest.mark.parametrize("rapid", [True, False], ids=["superseded", "settled"])
@pytest.mark.parametrize("manual", [True, False], ids=["zoom", "auto"])
def test_plane_return_after_swap(volume, monkeypatch, tmp_path, rapid, manual):
    _, plot = volume
    operation_option(plot, "Subtract Row Mean").input.click()
    assert apply_operations(plot)[1:] == ([True], [])
    operation_option(plot, "Limit Maximum").input.click()
    if manual:
        zoom(plot, AxisRanges((110., 190.), (-.5, 2.)))
    limits = plot.vb.viewRange()
    plot.set_marquee_rect(QtCore.QRectF(118., -.1, 50., .3))
    rect = plot.marquee

    if rapid:
        with held_load(plot, monkeypatch, False):
            plot.axis_dropdown["x"].setCurrentText("bias")
            first = plot.worker
            plot.axis_dropdown["y"].setCurrentText("field")
            assert first.is_cancelled()
    else:
        select(plot, "x", "bias")
        np.testing.assert_allclose(plot.vb.viewRange(), limits[::-1])
        select(plot, "y", "field")
    assert plot.marquee is None
    assert not plot.displayed_operations.entries
    assert plot.axis_param["y"].name == "field"
    select(plot, "y", "gate")
    np.testing.assert_allclose(plot.vb.viewRange(), limits[::-1])
    assert plot.marquee == QtCore.QRectF(rect.y(), rect.x(), rect.height(), rect.width())
    assert [entry.key for entry in plot.oper_widget.capture_state().draft] == ["column_mean", "limit_maximum"]
    assert [entry.key for entry in plot.displayed_operations.entries] == ["column_mean"]
    # The signal is 100 field + 10 bias + gate², now centred over gate.
    centred = np.square(GATES) - np.mean(np.square(GATES))
    np.testing.assert_allclose(plot.dataGrid, np.repeat(centred[:, None], len(BIASES), axis=1))
    target = tmp_path / "returned.csv"
    assert export_real_plot_csv(monkeypatch, plot, target)
    header, *rows = csv_rows(target)
    assert header[:3] == ["bias", "gate", "signal"]
    assert all("column_mean" in row[header.index("slice_operations")] for row in rows)
    assert sorted(tuple(map(float, row[:3])) for row in rows) == sorted(
        (b, g, value) for b in BIASES for g, value in zip(GATES, centred, strict=True)
    )


@pytest.mark.parametrize("interruption", ["cancel", "submit", "during-render"])
def test_interrupted_plane_keeps_view_until_retry(volume, monkeypatch, tmp_path, interruption):
    window, plot = volume
    select(plot, "y", "field")
    other = AxisRanges((140., 205.), (2., 4.5))
    zoom(plot, other)
    select(plot, "y", "bias")
    current = AxisRanges((95., 135.), (-1., 1.))
    zoom(plot, current)
    plot.set_marquee_rect(QtCore.QRectF(99., -.2, 25., .4))
    rect = plot.marquee
    plot.show_hover_pixel_outline(1, 0)
    plot.openSweep("h")
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[1]))
    cut = window.windows[1]
    marker = cut.marker.value(), cut.marker.angle
    assert cut.marker.isVisible()
    np.testing.assert_allclose(plot.vb.viewRange(), [current.x, current.y])

    def fail(ui, worker):
        raise RuntimeError("Failed plane submission")

    def cancel_during_render(_text):
        plot.worker.cancel()

    if interruption == "cancel":
        with held_load(plot, monkeypatch, False):
            plot.axis_dropdown["y"].setCurrentText("field")
            plot.worker.cancel()
    elif interruption == "submit":
        with monkeypatch.context() as fault:
            fault.setattr(PlotRefreshUi, "submit_worker", fail)
            plot.axis_dropdown["y"].setCurrentText("field")
        assert plot.plot_retry_required
    else:
        plot.depth_entry.textChanged.connect(cancel_during_render)
        try:
            plot.axis_dropdown["y"].setCurrentText("field")
            settle(plot)
        finally:
            plot.depth_entry.textChanged.disconnect(cancel_during_render)
    settle(plot)
    assert plot.axis_options["y"] == "field" and plot.axis_param["y"].name == "bias"
    np.testing.assert_allclose(plot.vb.viewRange(), [current.x, current.y])
    assert plot.marquee == rect
    assert not cut.pin_slice.isChecked()
    assert cut.marker.isVisible() and (cut.marker.value(), cut.marker.angle) == marker
    target = tmp_path / "retained.csv"
    assert export_real_plot_csv(monkeypatch, plot, target)
    header, *rows = csv_rows(target)
    assert header[:3] == ["gate", "bias", "signal"]
    assert sorted(tuple(map(float, row[:3])) for row in rows) == sorted(
        (g, b, 100. + 10. * b + g**2) for g in GATES for b in BIASES
    )

    plot.refresh_plot_data()
    settle(plot)
    assert plot.axis_param["y"].name == "field"
    np.testing.assert_allclose(plot.vb.viewRange(), [other.x, other.y])
    assert plot.marquee is None and not cut.marker.isVisible()
    assert cut.pin_slice.isChecked()
    select(plot, "y", "bias")
    np.testing.assert_allclose(plot.vb.viewRange(), [current.x, current.y])
    assert plot.marquee == rect and cut.marker.isVisible()


@pytest.mark.parametrize("visited", [False, True], ids=["new", "saved"])
def test_retry_after_renderer_clears_image(volume, monkeypatch, visited):
    _, plot = volume
    if visited:
        select(plot, "x", "field")
        zoom(plot, AxisRanges((1.5, 3.5), (-1., 2.)))
        plot.set_marquee_rect(QtCore.QRectF(2., -.2, .8, .6))
        rect = plot.marquee
        select(plot, "x", "gate")
    zoom(plot, AxisRanges((105., 160.), (-.5, 1.)))

    def reject():
        raise RuntimeError("Rejected render")

    with monkeypatch.context() as fault:
        fault.setattr(plot, "refresh_secondary_heatmaps", reject)
        plot.axis_dropdown["x"].setCurrentText("field")
        settle(plot)
    assert plot.plot_retry_required and plot.slice_frame is None
    plot.refresh_plot_data()
    settle(plot)
    assert plot.axis_param["x"].name == "field"
    if visited:
        np.testing.assert_allclose(plot.vb.viewRange(), [[1.5, 3.5], [-1., 2.]])
        assert plot.marquee == rect
    else:
        for axis, (low, high) in zip("xy", plot.vb.viewRange(), strict=True):
            assert low <= min(plot.axis_data[axis]) <= max(plot.axis_data[axis]) <= high
    select(plot, "x", "gate")
    np.testing.assert_allclose(plot.vb.viewRange(), [[105., 160.], [-.5, 1.]])
