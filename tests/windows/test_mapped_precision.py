"""Display rounding is separate from the accuracy of a measurement or its CSV."""

from fractions import Fraction

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)

from qplot.windows._native_transforms import NativePlotDataItem
from qplot.windows._plot2d_layers import HeatmapLayer
from tests.support.windows.native_averaging import click_average
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot3d import loaded
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    csv_rows,
    export_real_plot_csv,
    trusted_database_artifact_state,
    wait_for,
)


def _resonance():
    frequency = np.linspace(-1., 1., 101)
    return frequency, 1 / (1 + (frequency / .05)**2)


@pytest.mark.parametrize("samples,axis", [
    (_resonance()[1], 1),
    (np.r_[np.linspace(.01, 1., 100), np.linspace(1., .01, 100)], 0),
    ((np.random.default_rng(1).integers(1, 200, (3, 5000)) * .1).mean(axis=0), 1),
])
def test_log_scale_keeps_a_whole_curve_with_rounded_revisits(samples, axis):
    arrays = [np.arange(samples.size), np.arange(samples.size)]
    arrays[axis] = samples
    line = NativePlotDataItem(*arrays)
    line.setLogMode(axis == 0, axis == 1)
    np.testing.assert_allclose(line.getData()[axis], np.log10(samples))
    np.testing.assert_array_equal(line.getOriginalDataset()[axis], samples)


def test_log_scale_refreshes_averages(tmp_path, monkeypatch):
    x, y = _resonance()
    with array_plot(tmp_path, monkeypatch, [{"x": x, "signal": y}]) as (_, plot):
        click_average(plot)
        plot.plot.setLogMode(y=True)
        wait_for(lambda: plot.plot.avgCurves and not plot.plot.average_error)
        (_, average), = plot.plot.avgCurves.values()
        np.testing.assert_allclose(average.getData()[1], np.log10(y))


def test_log_scale_explains_a_refusal_immediately(tmp_path, monkeypatch):
    y = np.array([1e15, 1e15 + 1])
    with array_plot(tmp_path, monkeypatch, [{"x": np.arange(2.), "signal": y}]) as (_, plot):
        plot.plot.setLogMode(y=True)
        assert not np.size(plot.line.getData()[1])
        assert plot.plot_state_overlay.frame.isVisible()
        assert "logarithmic" in plot.plot_state_overlay.detail_label.text()
        plot.plot.setLogMode(y=False)
        assert not plot.plot_state_overlay.frame.isVisible()


def _record_grid(path, values):
    """Write repeated positions. The last index numbers independent readings."""
    initialise_or_create_database_at(str(path), journal_mode="WAL")
    experiment = load_or_create_experiment("mixed cells", "synthetic")
    axes = ("field", "y", "x")[-(values.ndim - 1):]
    saver = None
    try:
        measurement = Measurement(exp=experiment)
        for name in axes:
            measurement.register_custom_parameter(name, unit="V")
        measurement.register_custom_parameter("z", setpoints=axes, unit="V")
        with measurement.run(write_in_background=False, in_memory_cache=False) as saver:
            coordinates = np.indices(values.shape).reshape(values.ndim, -1)
            saver.add_result(*zip(axes, coordinates[:-1], strict=True), ("z", values.ravel()))
        return saver.dataset.guid
    finally:
        if saver is not None:
            saver.dataset.conn.close()
        experiment.conn.close()


def _open(window, path, guid):
    assert window.load_file(str(path))
    wait_for(lambda: window.run_selection.guid == guid)
    window.openPlot(guid=guid, show=True)
    wait_for(lambda: window.windows and loaded(window.windows[0]) and window.windows[0].display_synchronized)
    plot, = window.windows
    plot.monitor.stop()
    return plot


@pytest.mark.parametrize("volume", [False, True])
def test_mixed_numeric_zero_does_not_blank_a_reduced_map_or_repeated_slice(main, tmp_path, volume):
    window, errors = main
    path = tmp_path / "volts.db"
    # A NUMERIC zero is stored as INTEGER. Its mean and the adjoining
    # repeated binary64 result differ below the resolution of this scale.
    voltage = np.array([[0., .001, .004], [.005 / 3] * 3, [-.005] * 3, [.009] * 3])
    values = np.tile(voltage, (2, 2, 1, 1) if volume else (160, 1, 1))
    if not volume:
        window.config.config["runtime_settings"]["max_full_heatmap_points"] = 1000
    guid = _record_grid(path, values)
    before = trusted_database_artifact_state(path)
    plot = _open(window, path, guid)
    assert not errors
    if not volume:
        assert plot.worker.result.loaded_from_sql_heatmap
    expected = np.tile([.005 / 3, .005 / 3, -.005, .009], (values.shape[-3], 1))
    np.testing.assert_allclose(np.asarray(plot.dataGrid, float), expected)
    assert plot.image.isVisible()
    layer = HeatmapLayer(plot, plot)
    try:
        assert layer.compatibility_error is None
        assert layer.image.isVisible()
    finally:
        layer.disconnect_source_updates()
        layer.remove_renderers()
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


def test_narrow_manual_colour_range_cannot_hide_merged_steps(main, tmp_path):
    window, errors = main
    path = tmp_path / "small-counts.db"
    base = 2**51
    values = np.array([[[base, base, base], [base, base, base + 1]],
                       [[base, base + 1, base + 1], [0, 0, 0]]])
    guid = _record_grid(path, values)
    plot = _open(window, path, guid)
    assert not errors
    assert plot.image.isVisible()
    automatic = plot.bar.levels()
    plot.bar.setLevels((base, base + 2))
    plot.bar.sigLevelsChanged.emit(plot.bar)
    plot.bar.sigLevelsChangeFinished.emit(plot.bar)
    assert plot.bar.levels() == automatic
    assert plot.shared_colour_range()[0].automatic
    assert plot.setColorbarManualRange(0., base + 4)
    previous = plot.bar.levels()
    assert not plot.setColorbarManualRange(base, base + 2)
    assert plot.bar.levels() == previous
    assert plot.shared_colour_range()[0].limits == previous
    assert plot.image.isVisible()

    # Filtering the fit to this view must not permit a persistent range
    # that merges the two cells once the user pans back.
    plot.plot.vb.setRange(xRange=(.8, 1.2), yRange=(.8, 1.2), padding=0)
    plot.colorbar_range_entry.visible_only.setChecked(True)
    assert not plot.setColorbarManualRange(base, base + 2)
    assert plot.bar.levels() == previous


@pytest.mark.parametrize("base,count,offset", [
    (2**42, 3000, 0), (2**51, 3, 0),
    # A quarter rounds to ".2" in shortest binary64 text here. Its neighbour
    # really is a fifth. Exercise both an exact total and a replayed total.
    (2**50, 4, 0), (2**50, 20, 4),
])
@pytest.mark.parametrize("reduced", [True, False])
def test_fractional_count_steps_survive_grid_and_plot_csv(main, tmp_path, monkeypatch, base, count, offset, reduced):
    window, errors = main
    path = tmp_path / "averages.db"
    values = np.full((2, 2, count), base, dtype=np.int64)
    values[:, :, -1] += [offset, offset + 1]
    if reduced:
        window.config.config["runtime_settings"]["max_full_heatmap_points"] = count
    guid = _record_grid(path, values)
    before = trusted_database_artifact_state(path)
    plot = _open(window, path, guid)
    assert not errors
    assert plot.worker.result.loaded_from_sql_heatmap is reduced
    if count == 3000:
        assert not plot.image.isVisible()
        assert "Full-resolution heatmap limit" in plot.plot_state_overlay.detail_label.text()
        assert "main window" in plot.plot_state_overlay.detail_label.text()
    target = tmp_path / "counts.csv"
    assert export_real_plot_csv(monkeypatch, plot, target)
    rows = csv_rows(target)[1:]
    assert len(rows) == 4
    for i, j in np.ndindex(2, 2):
        x, y, exported = rows[2 * i + j]
        assert (float(x), float(y)) == (j, i)
        expected = base + Fraction(offset + j, count)
        for result in (plot.dataGrid[i, j], exported):
            assert abs(Fraction(result) - expected) < Fraction(1, 10**18)
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)
