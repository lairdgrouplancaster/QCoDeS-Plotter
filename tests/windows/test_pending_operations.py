"""An Apply stays bound to its input across compatible navigation."""

import numpy as np
import pytest
from PyQt6 import QtCore

from qplot.datahandling.complex_data import COMPLEX_1D_KEY, COMPLEX_ND_KEY
from qplot.windows._complex_plots import apply_complex_preference
from tests.support.windows.differentiation_integration import (
    apply_operations,
    held_load,
    operation_option,
)
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot3d import build_volume, loaded
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    csv_rows,
    export_real_plot_csv,
    trusted_database_artifact_state,
    wait_for,
)


@pytest.fixture
def volume(main, tmp_path):
    window, errors = main
    path = tmp_path / "volume.db"
    guid = build_volume(path, array=True)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: window.run_selection.guid == guid)
    window.openPlot(guid)
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    plot, = window.windows
    plot.spinBox.setValue(0)
    plot.monitor.stop()
    yield window, plot
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


@pytest.mark.parametrize("side", ["h", "v"])
def test_refused_cut_navigation_keeps_accepted_marker_and_csv(volume, tmp_path, monkeypatch, side):
    window, plot = volume
    plot.show_hover_pixel_outline(1, 0)
    plot.openSweep(side)
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[1]))
    cut = window.windows[1]
    limit = operation_option(cut, "Limit Maximum")
    limit.input.click()
    limit.operation_row.input.setText("125")
    accepted, finished, errors = apply_operations(cut)
    assert (finished, errors) == ([True], [])
    horizontal = side == "h"
    fixed = "bias" if horizontal else "gate"
    operation_option(plot, f"d(signal)/d({'gate' if horizontal else 'bias'})").input.click()
    assert apply_operations(plot)[1:] == ([True], [])
    if horizontal:
        entry = cut.position_controls[fixed]
        entry.setText("3")
        entry.returnPressed.emit()
    else:
        plot.select_slice(1)
        wait_for(lambda: loaded(plot) and plot.slice_frame.depth == 2.5)
        plot.move_sweep_with_arrow_key(QtCore.Qt.Key.Key_Right)

    # The parent now measures A/V. The old limit applies only to amperes.
    assert cut.worker is accepted
    assert "Apply/Refresh" in cut.plot_status.message
    requested = 3. if horizontal else 5.
    assert float(cut.position_controls[fixed].text()) == requested
    expected = [104., 100., 125.] if horizontal else [100., 125.]
    np.testing.assert_array_equal(cut.line.getOriginalDataset()[1], expected)
    assert cut.axis_param["y"].unit == "A"
    assert f"{fixed}=0.0 V" in cut.source_annotation.text
    original = tmp_path / "original.csv"
    assert export_real_plot_csv(monkeypatch, cut, original)
    headers, *rows = csv_rows(original)
    assert [float(row[1]) for row in rows] == expected
    assert all(f"{fixed}=0.0 V" in row[headers.index("cut")] and
               "field=1.0 V" in row[headers.index("cut")] for row in rows)
    assert cut.marker.isVisible() == horizontal
    if horizontal:
        assert cut.marker.value() == 0.

    assert apply_operations(cut)[1:] == ([True], [])
    assert cut.marker.isVisible() and cut.marker.value() == requested
    assert f"{fixed}={requested} V" in cut.source_annotation.text
    assert cut.axis_param["y"].unit == "A/V"
    # The measured signal is 100 field + 10 bias + gate**2.
    derivative = [-2., 0., 5.] if horizontal else [10., 10.]
    np.testing.assert_allclose(cut.line.getOriginalDataset()[1], derivative, atol=1.e-12)
    current = tmp_path / "current.csv"
    assert export_real_plot_csv(monkeypatch, cut, current)
    headers, *rows = csv_rows(current)
    np.testing.assert_allclose([float(row[1]) for row in rows], derivative, atol=1.e-12)
    assert all(f"{fixed}={requested} V" in row[headers.index("cut")] for row in rows)


def test_cut_marker_tracks_only_published_navigation(volume, monkeypatch):
    window, plot = volume
    plot.show_hover_pixel_outline(1, 0)
    plot.openSweep("v")
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[1]))
    cut = window.windows[1]
    with held_load(cut, monkeypatch, False):
        plot.move_sweep_with_arrow_key(QtCore.Qt.Key.Key_Right)
        assert cut.marker.value() == 0.
        superseded = cut.worker
        entry = cut.position_controls["gate"]
        entry.setText("-2")
        entry.returnPressed.emit()
        assert superseded.is_cancelled()
        assert cut.marker.value() == 0.
        cut.worker.cancel()
    assert cut.marker.isVisible() and cut.marker.value() == 0.
    assert "gate=0.0 V" in cut.cut_csv_metadata.label
    cut.refresh_plot_data()
    wait_for(lambda: loaded(cut))
    assert cut.marker.isVisible() and cut.marker.value() == -2.
    assert "gate=-2.0 V" in cut.cut_csv_metadata.label


@pytest.mark.parametrize("queued", [False, True], ids=["running", "queued"])
@pytest.mark.parametrize("action", ["slice", "swap", "frozen", "plane"])
def test_slice_apply_follows_physical_axis(volume, tmp_path, monkeypatch, queued, action):
    window, plot = volume
    if action == "frozen":
        plot.freeze_slice()
        wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
        plot = window.windows[-1]
    prior = plot.dataGrid.copy()
    with held_load(plot, monkeypatch, queued):
        operation_option(plot, "Subtract Row Mean").input.click()
        plot.oper_widget.apply_but.click()
        if action == "slice":
            plot.select_slice(1)
        elif action == "plane":
            plot.axis_dropdown["x"].setCurrentText("field")
            assert "Apply/Refresh" in plot.plot_status.message
        else:
            assert plot.set_plot_axes_swapped(True)
        assert not plot.displayed_operations.entries
        np.testing.assert_array_equal(plot.dataGrid, prior)
        # A later edit must neither replace the submission nor be overwritten.
        operation_option(plot, "Limit Maximum").input.click()
    swapped = action in {"swap", "frozen"}
    axes = ("bias", "gate") if swapped else ("gate", "bias")
    assert tuple(plot.axis_param[k].name for k in "xy") == axes
    assert tuple(plot.axis_options[k] for k in "xy") == axes
    if action == "slice":
        assert plot.slice_frame.depth == 2.5
    # The fixture records 100 field + 10 bias + gate**2. Removing the
    # mean over gate leaves gate**2 minus 29/3 for each field and bias.
    expected = np.tile(np.array([-17., -29., 46.]) / 3, (2, 1))
    np.testing.assert_allclose(plot.dataGrid, expected.T if swapped else expected)
    description = "Subtract Column Mean" if swapped else "Subtract Row Mean"
    assert description in plot.windowTitle()
    assert operation_option(plot, description).input.isChecked()
    assert plot.oper_widget.applied_state == plot.displayed_operations
    assert [entry.key for entry in plot.oper_widget.capture_state().draft] == [
        "column_mean" if swapped else "row_mean", "limit_maximum",
    ]
    assert plot.display_param.unit == "A"
    target = tmp_path / "slice.csv"
    assert export_real_plot_csv(monkeypatch, plot, target)
    headers, *rows = csv_rows(target)
    assert headers[:3] == [*axes, "signal"]
    assert len(rows) == 6
    key = "frozen_operations" if action == "frozen" else "slice_operations"
    for row in rows:
        sample = dict(zip(headers, row, strict=True))
        assert ("column_mean" if swapped else "row_mean") in sample[key]
        assert float(sample["field (V)"]) == (2.5 if action == "slice" else 1.)
        assert float(sample["signal"]) == pytest.approx(float(sample["gate"])**2 - 29/3)


@pytest.mark.parametrize("cancel", [False, True])
def test_repeated_navigation_uses_latest_submit_unless_cancelled(volume, monkeypatch, tmp_path, cancel):
    _, plot = volume
    operation_option(plot, "Subtract Column Mean").input.click()
    assert apply_operations(plot)[1:] == ([True], [])
    # The accepted column calculation is +/-15 at all gates. Even during
    # redirection, CSV must describe precisely this last displayed slice.
    prior = np.array([[-15.] * 3, [15.] * 3])
    with held_load(plot, monkeypatch, False):
        plot.oper_widget.hide_all()
        plot.oper_widget.apply_but.click()
        operation_option(plot, "Subtract Row Mean").input.click()
        plot.oper_widget.apply_but.click()
        plot.oper_widget.hide_all()
        plot.set_plot_axes_swapped(True)
        target = tmp_path / "old.csv"
        assert export_real_plot_csv(monkeypatch, plot, target)
        headers, *rows = csv_rows(target)
        assert headers[:3] == ["gate", "bias", "signal"]
        np.testing.assert_allclose([float(r[2]) for r in rows], prior.ravel())
        if cancel:
            plot.worker.cancel()
        plot.select_slice(1)
    expected = prior if cancel else np.tile(np.array([-17., -29., 46.]) / 3, (2, 1))
    assert plot.slice_frame.depth == 2.5
    np.testing.assert_allclose(plot.dataGrid, expected.T)
    plot.refreshWindow(force=True)
    wait_for(lambda: loaded(plot))
    np.testing.assert_allclose(plot.dataGrid, expected.T)
    assert plot.oper_widget.capture_state().draft == ()


@pytest.mark.parametrize("queued", [False, True])
def test_cut_replacement_retains_computation_axis(volume, monkeypatch, tmp_path, queued):
    window, source = volume
    source.show_hover_pixel_outline(1, 1)
    source.openSweep("v")
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    cut = window.windows[-1]
    with held_load(cut, monkeypatch, queued):
        operation_option(cut, "dy/dx").input.click()
        cut.oper_widget.apply_but.click()
        assert cut.set_plot_axes_swapped(True)
    assert cut.oper_widget.applied_state.cut_input_x == "bias"
    assert cut.axis_param["x"].unit == "A/V"
    expected = np.array([[10., 0.], [10., 3.]])
    np.testing.assert_allclose(np.column_stack(cut.line.getOriginalDataset()), expected, atol=1e-12)
    target = tmp_path / "cut.csv"
    assert export_real_plot_csv(monkeypatch, cut, target)
    np.testing.assert_allclose(np.array([r[:2] for r in csv_rows(target)[1:]], float), expected, atol=1e-12)


def draft_limit(plot):
    option = operation_option(plot, "Limit Maximum")
    option.input.setChecked(True)
    option.operation_row.input.setText("2")


@pytest.mark.parametrize("queued", [False, True])
def test_line_swap_refuses_pending_limit(tmp_path, monkeypatch, queued):
    records = [dict(x=np.arange(4.), signal=np.arange(4.) * 2)]
    with array_plot(tmp_path, monkeypatch, records) as (_, plot):
        with held_load(plot, monkeypatch, queued):
            draft_limit(plot)
            plot.oper_widget.apply_but.click()
            assert not plot.set_plot_axes_swapped(True)
            plot.axis_dropdown["x"].setCurrentText("signal")
            assert plot.axis_options["x"] == "x"
            assert "Apply/Refresh" in plot.plot_status.message
        np.testing.assert_array_equal(plot.line.getOriginalDataset()[1], [0., 2., 2., 2.])
        plot.refreshWindow(force=True)
        wait_for(lambda: loaded(plot))
        assert plot.axis_param["x"].name == "x"


@pytest.mark.parametrize("queued", [False, True])
def test_heatmap_swap_cannot_redirect_a_pending_derivative_limit(tmp_path, monkeypatch, queued):
    x = np.arange(4.)
    records = [dict(x=x, slow=np.full(4, j), signal=x + 6*j) for j in (1., 2., 3.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (_, plot):
        with held_load(plot, monkeypatch, queued):
            operation_option(plot, "dz/dx").input.click()
            draft_limit(plot)
            plot.oper_widget.apply_but.click()
            assert not plot.set_plot_axes_swapped(True)
            plot.axis_dropdown["x"].setCurrentText("slow")
            assert "Apply/Refresh" in plot.plot_status.message
        np.testing.assert_allclose(plot.dataGrid, np.ones((3, 4)))
        assert plot.axis_options["x"] == plot.axis_param["x"].name == "x"


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("derivative", [False, True])
def test_cut_swap_checks_the_input_to_a_pending_limit(tmp_path, monkeypatch, queued, derivative):
    x = np.arange(4.)
    records = [dict(x=x, slow=np.full(4, j), signal=3*x + 6*j) for j in (1., 2., 3.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=True) as (window, plot):
        plot.show_hover_pixel_outline(1, 1)
        plot.openSweep("h")
        wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
        cut = window.windows[-1]
        with held_load(cut, monkeypatch, queued):
            if derivative:
                operation_option(cut, "Differentiate Cut").input.click()
            draft_limit(cut)
            cut.oper_widget.apply_but.click()
            cut.axis_dropdown["x"].setCurrentText(cut.fixed_indep)
            if derivative:
                assert "Apply/Refresh" in cut.plot_status.message
            elif queued:
                # Replacing the first axis transaction cannot withdraw the
                # limit it took over, even on a quick round trip.
                cut.axis_dropdown["x"].setCurrentText("x")
                cut.axis_dropdown["x"].setCurrentText("slow")
        axes = ("x", "slow") if derivative else ("slow", "x")
        assert (cut.sweep_indep, cut.fixed_indep) == axes
        assert (cut.axis_options["x"], cut.axis_options["y"]) == axes
        assert cut.picker.slider.isEnabled()
        axis = x if derivative else np.array([1., 2., 3.])
        np.testing.assert_allclose(cut.line.getOriginalDataset(), (axis, np.full(axis.size, 2.)))


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("heatmap", [False, True])
@pytest.mark.parametrize("limit", [False, True])
def test_preference_replacement_preserves_or_refuses_submission(tmp_path, monkeypatch, queued, heatmap, limit):
    # Keep Re monotone so dy/dx is valid even if the default Im vs Re
    # calculation completes before qPlot notices the projection changed.
    values = np.array([-2+4j, -1+3j, 1-3j, 3+1j])
    records = [dict(x=np.arange(4.), signal=values)]
    if heatmap:
        records = [dict(records[0], slow=np.full(4, j)) for j in (1., 2.)]
    with array_plot(tmp_path, monkeypatch, records, heatmap=heatmap) as (window, plot):
        def displayed():
            return plot.dataGrid[0] if heatmap else plot.line.getOriginalDataset()[1]

        prior = displayed().copy()
        with held_load(plot, monkeypatch, queued):
            if limit:
                draft_limit(plot)
            else:
                operation_option(plot, "Subtract Row Mean" if heatmap else "dy/dx").input.click()
            plot.oper_widget.apply_but.click()
            window.config.update(COMPLEX_ND_KEY if heatmap else COMPLEX_1D_KEY, "imag")
            apply_complex_preference(plot)
        if limit:
            assert "Apply/Refresh" in plot.plot_status.message
            assert not plot.displayed_operations.entries
            expected = prior
        else:
            expected = [2.75, 1.75, -4.25, -0.25] if heatmap else [-1., -3.5, -1., 4.]
        np.testing.assert_allclose(displayed(), expected)
        target = tmp_path / "projection.csv"
        assert export_real_plot_csv(monkeypatch, plot, target)
        np.testing.assert_allclose([float(row[2 if heatmap else 1]) for row in csv_rows(target)[1:5]], expected)
