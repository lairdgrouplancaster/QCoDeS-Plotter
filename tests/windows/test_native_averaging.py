"""Average real QCoDeS traces through the actual native Qt controls."""

import xml.etree.ElementTree as ET
from dataclasses import replace

import numpy as np
import pyqtgraph as pg
import pytest
from PyQt6 import QtCore, QtWidgets
from pyqtgraph.exporters import SVGExporter

from qplot.datahandling.complex_data import COMPLEX_1D_KEY
from qplot.windows._native_averaging import NativePlotItem
from tests.support.windows.merged_trace_metadata import assert_samples, merge
from tests.support.windows.mixed_plot_drops import _added, _drop
from tests.support.windows.mixed_plot_drops import mixed_plot as mixed_plot
from tests.support.windows.native_averaging import (
    assert_average as assert_average,
)
from tests.support.windows.native_averaging import (
    click_average as click_average,
)
from tests.support.windows.native_fft_coordinates import (
    assert_spectrum,
)
from tests.support.windows.native_fft_coordinates import (
    fft_plots as _fft_plots_fixture,
)
from tests.support.windows.native_transform_labels import (
    click_control,
    expected_mapping,
)
from tests.support.windows.native_transform_labels import (
    no_callback_errors as _no_callback_errors_fixture,
)
from tests.support.windows.numeric_sample_preservation import array_plot
from tests.support.windows.plot_integration import (
    csv_rows,
    export_real_plot_csv,
    wait_for,
)
from tests.support.windows.svg_export_integration import select_exporter

fft_plots = _fft_plots_fixture
no_callback_errors = _no_callback_errors_fixture

X = np.arange(16, dtype=float)
Y = X ** 2 + 1
RUNS = {"x": X, "y": Y, "other_x": X, "other_y": 2 * Y + 3, "scalar": True}


@pytest.mark.parametrize("fft_plots", [RUNS], indirect=True)
@pytest.mark.parametrize("order", [("averageGroup", "fftCheck"), ("fftCheck", "averageGroup")])
@pytest.mark.parametrize("multiple", [False, True])
def test_native_fft_average_once_and_disable(fft_plots, no_callback_errors, order, multiple):
    window, (host, source), x, y = fft_plots
    if multiple:
        merge(window, host, source, x_axis="Bottom", y_axis="Left")
    for name in order:
        click_average(host) if name == "averageGroup" else click_control(host, name)
    assert host.plot.ctrl.averageGroup.isChecked()
    frequencies = np.fft.rfftfreq(16)
    transformed = [np.abs(np.fft.rfft(line.getOriginalDataset()[1]) / 16)
                   for line in host.lines.values()]
    for line, expected in zip(host.lines.values(), transformed, strict=True):
        assert_spectrum(line, frequencies, expected)
    assert host.line.getData()[1][0] == pytest.approx(78.5)
    for _ in range(3):
        assert_average(host, frequencies, np.mean(transformed, axis=0), 2 if multiple else 1)
        host.plot.recomputeAverages()
    assert_samples(host.line, x, y)
    click_control(host, "fftCheck")
    originals = [line.getOriginalDataset()[1] for line in host.lines.values()]
    assert_average(host, x, np.mean(originals, axis=0), 2 if multiple else 1)


def assert_transformed_average(host, controls):
    processed = []
    for line in host.lines.values():
        x, y = line.getOriginalDataset()
        expected = expected_mapping(x, y, controls)
        assert_spectrum(line, *expected)
        processed.append(expected)
    if any(not np.array_equal(p[0], processed[0][0]) for p in processed):
        # Phase maps use each trace's own Y values as physical X.
        assert not host.plot.avgCurves
        return None
    return assert_average(host, processed[0][0], np.mean([p[1] for p in processed], axis=0),
                          len(processed))


@pytest.mark.parametrize("fft_plots", [RUNS], indirect=True)
@pytest.mark.parametrize("controls", [
    ("subtractMeanCheck",), ("derivativeCheck",), ("phasemapCheck",),
    ("subtractMeanCheck", "fftCheck"), ("subtractMeanCheck", "derivativeCheck"),
    ("phasemapCheck", "fftCheck", "subtractMeanCheck"),
    ("phasemapCheck", "fftCheck", "derivativeCheck", "subtractMeanCheck"),
])
@pytest.mark.parametrize("average_first", [False, True])
@pytest.mark.parametrize("multiple", [False, True])
def test_native_average_transform_combinations_and_disable(
    fft_plots, no_callback_errors, controls, average_first, multiple,
):
    window, (host, source), _x, _y = fft_plots
    if multiple:
        merge(window, host, source, x_axis="Bottom", y_axis="Left")
    originals = [tuple(v.copy() for v in line.getOriginalDataset()) for line in host.lines.values()]
    if average_first:
        click_average(host)
    active = []
    for name in controls:
        click_control(host, name)
        active.append(name)
        if average_first:
            assert_transformed_average(host, active)
    if not average_first:
        click_average(host)
    assert_transformed_average(host, active)
    # Re-enabling averaging must rebuild from measured curves even after
    # their processing changed while the old generated curves were hidden.
    click_average(host)
    for _count, average in host.plot.avgCurves.values():
        assert not average.isVisible()
    for name in reversed(controls):
        click_control(host, name)
        active.remove(name)
    click_average(host)
    assert_transformed_average(host, ())
    for line, original in zip(host.lines.values(), originals, strict=True):
        assert_samples(line, *original)


@pytest.mark.parametrize("fft_plots", [RUNS], indirect=True)
@pytest.mark.parametrize("controls", [("fftCheck",), ("derivativeCheck",), ("phasemapCheck",)])
def test_average_rebuilds_for_merge_refresh_and_removal(fft_plots, no_callback_errors, controls):
    window, (host, source), _x, _y = fft_plots
    click_average(host)
    for name in controls:
        click_control(host, name)
    assert_transformed_average(host, controls)
    key, secondary = merge(window, host, source, x_axis="Bottom", y_axis="Left")
    assert_transformed_average(host, controls)
    host.refreshWindow(force=True)
    wait_for(lambda: not host.worker.running)
    host.monitor.stop()
    assert_transformed_average(host, controls)
    source.refreshWindow(force=True)
    wait_for(lambda: not source.worker.running)
    source.monitor.stop()
    assert_transformed_average(host, controls)
    host.remove_line(source.label, trace_key=key)
    assert secondary not in host.plot.items
    assert_transformed_average(host, controls)


@pytest.mark.parametrize("fft_plots", [RUNS], indirect=True)
def test_average_log_and_downsampling_process_display_once(fft_plots, no_callback_errors):
    (host, _) = fft_plots[1]
    click_average(host)
    click_control(host, "fftCheck")
    click_control(host, "logXCheck")
    click_control(host, "logYCheck")
    host.plot.setDownsampling(ds=2, auto=False, mode="subsample")
    display_x, display_y = host.line.getData()
    assert len(display_x) == 4
    average = assert_average(host, display_x, display_y, 1)
    assert average.opts["logMode"] == [True, True]
    assert average.opts["downsample"] == 2
    click_control(host, "logXCheck")
    click_control(host, "logYCheck")
    host.plot.setDownsampling(ds=False)
    assert_transformed_average(host, ("fftCheck",))


@pytest.mark.parametrize("fft_plots", [{**RUNS, "other_x": X + 100}], indirect=True)
def test_average_refuses_displaced_coordinates(fft_plots, no_callback_errors):
    window, (host, source), x, y = fft_plots
    merge(window, host, source, x_axis="Bottom", y_axis="Left")
    click_average(host)
    assert not host.plot.avgCurves
    assert "coordinates" in host.plot.ctrl.averageGroup.toolTip()


@pytest.mark.parametrize("fft_plots", [{**RUNS, "other_x": X[:8], "other_y": Y[:8]}], indirect=True)
def test_average_refuses_unequal_support(fft_plots, no_callback_errors):
    window, (host, source), _x, _y = fft_plots
    merge(window, host, source, x_axis="Bottom", y_axis="Left")
    click_average(host)
    assert not host.plot.avgCurves
    assert "coordinates" in host.plot.ctrl.averageGroup.toolTip()
    click_control(host, "fftCheck")
    assert not host.plot.avgCurves
    assert "coordinates" in host.plot.ctrl.averageGroup.toolTip()


def test_average_metadata_grouping_and_skip_average(qapplication):
    plot = NativePlotItem()
    sources = []
    for offset, group in enumerate(("a", "a", "b")):
        line = pg.PlotDataItem(X, Y + offset)
        plot.addItem(line, params={"sample": group, "repeat": offset})
        sources.append(line)
    plot.addItem(pg.PlotDataItem(X, Y + 100), skipAverage=True)
    for index in range(plot.ctrl.avgParamList.count()):
        item = plot.ctrl.avgParamList.item(index)
        item.setCheckState(QtCore.Qt.CheckState.Checked if item.text() == "repeat"
                           else QtCore.Qt.CheckState.Unchecked)
        plot.ctrl.avgParamList.itemClicked.emit(item)
    plot.ctrl.averageGroup.setChecked(True)
    assert len(plot.avgCurves) == 2
    assert sorted(entry[0] for entry in plot.avgCurves.values()) == [1, 2]
    groups = {dict(key)["sample"]: average for key, (_count, average) in plot.avgCurves.items()}
    assert_spectrum(groups["a"], X, Y + .5)
    assert_spectrum(groups["b"], X, Y + 2)
    for _ in range(3):
        plot.recomputeAverages()
        assert sorted(entry[0] for entry in plot.avgCurves.values()) == [1, 2]
    plot.clear()
    assert plot.items == []
    assert plot.curves == []


@pytest.mark.parametrize("fft_plots", [{**RUNS, "y": np.tile([1., 5., 2., 4.], 4)}], indirect=True)
def test_phase_average_is_excluded_from_fft_coordinate_validation(fft_plots, no_callback_errors):
    (host, _) = fft_plots[1]
    click_average(host)
    click_control(host, "phasemapCheck")
    click_control(host, "fftCheck")
    assert_transformed_average(host, ("phasemapCheck", "fftCheck"))
    # The generated phase-map X reverses direction. FFT eligibility depends
    # on the measured coordinate X, which remains a valid increasing sweep.
    click_control(host, "phasemapCheck")
    assert host.plot.ctrl.fftCheck.isChecked()
    assert_transformed_average(host, ("fftCheck",))


@pytest.mark.parametrize("fft_plots", [dict(x=X, y=Y, other_x=X[::-1], other_y=3 * Y[::-1])],
                         indirect=True)
@pytest.mark.parametrize("hidden", [
    dict(visible=False), dict(opacity=0.), dict(line_enabled=False, markers_enabled=False),
])
def test_average_uses_visible_physical_samples_before_log(fft_plots, no_callback_errors, hidden):
    window, (host, source), x, y = fft_plots
    key, _ = merge(window, host, source, x_axis="Bottom", y_axis="Left")
    click_average(host)
    assert_average(host, x, 2 * y, 2)
    click_control(host, "logYCheck")
    assert_average(host, x, np.log10(2 * y), 2)
    both = host.source_annotation.text
    style = host.trace_style(key)
    host.set_trace_style(key, replace(style, **hidden))
    assert_average(host, x, np.log10(y), 1)
    assert host.source_annotation.text != both
    click_average(host)
    click_average(host)
    assert_average(host, x, np.log10(y), 1)
    host.set_trace_style(key, style)
    assert_average(host, x, np.log10(2 * y), 2)
    assert host.source_annotation.text == both


@pytest.mark.parametrize("fft_plots", [dict(x=X, y=Y, other_x=X, other_y=Y,
                                           other_unit="mA")], indirect=True)
def test_average_refuses_unequal_units(fft_plots, no_callback_errors):
    window, (host, source), _, _ = fft_plots
    merge(window, host, source, x_axis="Bottom", y_axis="Left")
    click_average(host)
    assert not host.plot.avgCurves
    assert "units" in host.plot.average_error


@pytest.mark.parametrize("fft_plots", [dict(x=X, y=np.where((X > 4) & (X < 9), np.nan, Y),
                                           other_x=X, other_y=Y)], indirect=True)
def test_recorded_gap_remains_in_trace_and_mean(fft_plots, no_callback_errors):
    window, (host, source), x, y = fft_plots
    assert_samples(host.line, x, y)
    assert host.line.curve.opts["connect"] == "finite"
    merge(window, host, source, x_axis="Bottom", y_axis="Left")
    click_average(host)
    assert_average(host, x, y, 2)


@pytest.mark.parametrize("fft_plots", [RUNS], indirect=True)
def test_restored_axis_pair_restores_the_physical_mean(fft_plots, no_callback_errors):
    window, (host, source), x, y = fft_plots
    key, _ = merge(window, host, source, y_axis="Left")
    click_average(host)
    original = host.trace_style(key)
    host.set_trace_style(key, replace(original, y_axis="Right"))
    assert not host.plot.avgCurves and "axes" in host.plot.average_error
    host.set_trace_style(key, original)
    assert_average(host, x, (3 * y + 3) / 2, 2)


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
def test_mixed_host_respects_trace_units_and_heatmap_visibility(mixed_plot, no_callback_errors, monkeypatch):
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda box: QtWidgets.QMessageBox.StandardButton.Ok)
    _, host, runs = mixed_plot
    for name in ("other_line", "line"):
        _drop(host, runs[name])
        trace = _added(host, runs[name])
        key = next(k for k, item in host.lines.items() if item is trace)
        host.set_trace_style(key, replace(host.trace_style(key), x_axis="Bottom", y_axis="Left"))
        if name == "other_line":
            grid = host.heatmap_keys[0]
            initial = host.heatmap_style(grid)
            for hidden in (dict(visible=False), dict(opacity=0.)):
                host.set_heatmap_style(grid, replace(initial, **hidden))
                assert host.plot.getAxis("left").labelUnits == "Hz"
                assert not host.bar.isVisible()
                host.set_heatmap_style(grid, initial)
    click_average(host)
    assert not host.plot.avgCurves and "units" in host.plot.average_error


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
def test_mixed_host_excludes_incompatible_transforms(mixed_plot, no_callback_errors):
    _, host, runs = mixed_plot
    _drop(host, runs["other_line"])
    trace = _added(host, runs["other_line"])
    click_control(host, "fftCheck")
    assert trace.opts["fftMode"]
    click_control(host, "derivativeCheck")
    assert trace.opts["derivativeMode"] and not trace.opts["fftMode"]


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
def test_mixed_host_identifies_resampling_beside_a_map(mixed_plot, no_callback_errors):
    _, host, runs = mixed_plot
    _drop(host, runs["line"])
    trace = _added(host, runs["line"])
    trace.setData(x=np.array([0., 1., 2.1, 3.]), y=np.arange(4.))
    click_control(host, "fftCheck")
    assert "linear resampling" in host.plot.getAxis("left").labelText


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
def test_average_paints_above_opaque_map_on_other_axes(mixed_plot, no_callback_errors):
    _, host, runs = mixed_plot
    _drop(host, runs["other_line"])
    trace = _added(host, runs["other_line"])
    key = next(k for k, item in host.lines.items() if item is trace)
    host.set_trace_style(key, replace(host.trace_style(key), x_axis="Top", y_axis="Right"))
    click_average(host)
    x, y = trace.getOriginalDataset()
    average = assert_average(host, x, y, 1)
    QtWidgets.QApplication.processEvents()
    assert host.image.isVisible() and average.curve.isVisible()
    stack = host.plot.scene().items()
    assert stack.index(average.curve) < stack.index(host.image)
    click_average(host)
    assert not average.isVisible()


def test_mean_downsampling_preserves_wrapped_phase_and_its_exports(tmp_path, monkeypatch, no_callback_errors):
    angles = np.array([179., -179., 175., -173., 170., -174.])
    signal = np.exp(1j * np.deg2rad(angles))
    x = np.arange(len(signal), dtype=float)
    with array_plot(tmp_path, monkeypatch, [dict(x=x, signal=signal)]) as (window, plot):
        def project(mode):
            worker = plot.worker
            window.config.update(COMPLEX_1D_KEY, mode)
            window.apply_current_settings()
            wait_for(lambda: plot.worker is not worker and not plot.worker.running)

        project("phase")
        plot.plot.setDownsampling(ds=2, auto=False, mode="mean")
        np.testing.assert_allclose(plot.line.curve.getData()[1], angles)
        control = plot.plot.ctrl.meanRadio
        assert control.isChecked() and "phase" in control.text().lower()
        assert "arithmetic" in control.toolTip().lower()

        plot.line.setPen(pg.mkPen("#e01020", width=3))
        target = tmp_path / "phase.svg"
        dialog = select_exporter(plot, SVGExporter)
        monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *_args, **_kwargs: (str(target), ""))
        dialog.ui.exportBtn.click()
        dialog.close()
        points = {
            tuple(map(float, point.split(",")))
            for group in ET.parse(target).iter() if group.get("stroke") == "#e01020"
            for line in group.iter() for point in line.get("points", "").split()
        }
        np.testing.assert_allclose(sorted(points), np.column_stack((x, angles)))
        target = tmp_path / "phase.csv"
        assert export_real_plot_csv(monkeypatch, plot, target)
        np.testing.assert_allclose([float(row[1]) for row in csv_rows(target)[1:]], angles)

        # The same control becomes applicable to offsets and real components.
        click_control(plot, "subtractMeanCheck")
        offsets = angles - angles.mean()
        np.testing.assert_allclose(plot.line.curve.getData()[1], offsets.reshape(-1, 2).mean(axis=1))
        click_control(plot, "subtractMeanCheck")
        np.testing.assert_allclose(plot.line.curve.getData()[1], angles)
        project("real")
        np.testing.assert_allclose(plot.line.curve.getData()[1], signal.real.reshape(-1, 2).mean(axis=1))
        project("phase")
        np.testing.assert_allclose(plot.line.curve.getData()[1], angles)


def test_mean_downsampling_respects_the_generated_trace_quantity(qapplication, no_callback_errors):
    from qplot.datahandling.complex_data import Quantity

    plot = NativePlotItem()
    try:
        plot.average_quantity = lambda _: Quantity.DIRECTION
        for angles in ([177., -179., 170., -176.], [179., -177., 176., -170.]):
            plot.plot(np.arange(4.), np.asarray(angles))
        plot.ctrl.averageGroup.setChecked(True)
        plot.setDownsampling(ds=2, auto=False, mode="mean")
        (count, average), = plot.avgCurves.values()
        assert count == 2
        np.testing.assert_allclose(average.curve.getData()[1], [178., -178., 173., -173.])
        plot.average_quantity = lambda _: Quantity.OFFSET
        plot.recomputeAverages()
        (_, average), = plot.avgCurves.values()
        np.testing.assert_allclose(average.curve.getData()[1], [0., 0.])
    finally:
        plot.clear()


def test_visible_phase_traces_use_directional_means(qapplication):
    from qplot.datahandling.complex_data import Quantity

    plot = NativePlotItem()
    try:
        plot.average_quantity = lambda _: Quantity.DIRECTION
        for angles in ([179., 15., 0., np.nan], [-179., -165., 90., 3.]):
            plot.plot(np.arange(4.), np.asarray(angles))
        plot.ctrl.averageGroup.setChecked(True)
        (count, average), = plot.avgCurves.values()
        assert count == 2
        np.testing.assert_allclose(average.getOriginalDataset()[1], [180., np.nan, 45., np.nan])
        plot.average_quantity = lambda _: Quantity.OFFSET
        plot.recomputeAverages()
        (_, average), = plot.avgCurves.values()
        np.testing.assert_allclose(average.getOriginalDataset()[1], [0., -75., 45., np.nan])
    finally:
        plot.clear()
