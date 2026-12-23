"""FFT timing semantics in Qt, cursor snapping and exported spectra."""

import csv
from dataclasses import replace

import numpy as np
import pytest
from PyQt6 import QtCore, QtWidgets
from pyqtgraph.exporters import CSVExporter

from qplot.datahandling.complex_data import COMPLEX_1D_KEY
from qplot.windows._plot_csv_selection import CSV_TRANSFORMED_VALUES
from tests.support.windows.complex_plots import complex_window as complex_window
from tests.support.windows.complex_plots import open_plot
from tests.support.windows.merged_trace_metadata import assert_axis, merge
from tests.support.windows.native_fft_coordinates import fft_plots as fft_plots
from tests.support.windows.native_transform_labels import click_control
from tests.support.windows.native_transform_labels import (
    no_callback_errors as no_callback_errors,
)
from tests.support.windows.native_transform_snapping import (
    assert_snap,
    set_sample_range,
)
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.svg_export_integration import select_exporter


def _drifting_clock():
    n = 4096
    i = np.arange(n)
    x = i / n + np.minimum(i, n - 1 - i) * 2.**-23
    return {"x": x, "y": np.cos(2 * np.pi * 256 * x)}


@pytest.mark.parametrize("fft_plots", [_drifting_clock()], indirect=True)
def test_resampled_tone_on_curve_cursor_and_csv(fft_plots, no_callback_errors, tmp_path, monkeypatch):
    _, (plot, _), x, y = fft_plots
    click_control(plot, "fftCheck")
    plot.plot.setDownsampling(ds=False)
    plot.plot.setClipToView(False)
    freq, mag = plot.line.curve.getData()
    np.testing.assert_array_equal(freq, np.arange(len(x) // 2 + 1))
    # Direct cosine and sine terms on the uniform grid at 256 cycles per V.
    ideal = np.arange(len(x)) / len(x)
    values = np.interp(ideal, x, y)
    expected = abs(np.mean(values * np.exp(-2j * np.pi * 256 * ideal)))
    assert mag[256] == pytest.approx(expected, abs=2e-13)
    assert_axis(plot, "bottom", "Frequency of Coordinate", "1/V")
    assert "linear resampling" in plot.plot.getAxis("left").labelText
    assert "Nyquist" in plot.plot.ctrl.fftCheck.toolTip()
    plot.snap_to_trace_action.setChecked(True)
    owner = plot.line.getViewBox()
    set_sample_range(owner, freq, mag, 252, 260)
    assert_snap(plot, owner, next(iter(plot.lines)), freq, mag, freq, mag, 256)
    assert "FFT magnitude of Signal (linear resampling) vs Frequency of Coordinate" in plot.trace_label.text()
    dialog = select_exporter(plot, CSVExporter)
    dialog.currentExporter.parameters().child("values").setValue(CSV_TRANSFORMED_VALUES)
    path = tmp_path / "spectrum.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *_a, **_kw: (str(path), ""))
    dialog.ui.exportBtn.click()
    wait_for(path.exists)
    dialog.close()
    with path.open(newline="", encoding="utf-8") as stream:
        header, *rows = csv.reader(stream)
    assert "1/V" in header[0] and "linear resampling" in header[1] and "[A]" in header[1]
    np.testing.assert_array_equal(np.asarray(rows, dtype=float), np.column_stack((freq, mag)))
    np.testing.assert_array_equal(plot.line.getOriginalDataset(), (x, y))


@pytest.mark.parametrize("fft_plots", [{
    "x": np.linspace(0., 1., 10), "y": np.arange(10.),
    "other_x": np.array([0., 1., 2.1, 3.]), "other_y": np.arange(4.),
}], indirect=True)
def test_mixed_clock_axis_discloses_resampling_until_trace_is_removed(fft_plots, no_callback_errors):
    window, (plot, other), _, _ = fft_plots
    click_control(plot, "fftCheck")
    assert_axis(plot, "left", "FFT magnitude of Signal", "A")
    key, _ = merge(window, plot, other, y_axis="Left")
    assert "linear resampling" in plot.plot.getAxis("left").labelText
    original = plot.trace_style(key)
    plot.set_trace_style(key, replace(original, opacity=0.))
    assert_axis(plot, "left", "FFT magnitude of Signal", "A")
    plot.set_trace_style(key, original)
    assert "linear resampling" in plot.plot.getAxis("left").labelText
    plot.remove_line(other.label, trace_key=key)
    assert_axis(plot, "left", "FFT magnitude of Signal", "A")


def test_complex_fft_readout_identifies_the_bin_instead_of_a_source_sample(complex_window):
    window, guid, params, values = complex_window
    window.config.update(COMPLEX_1D_KEY, "real")
    plot = open_plot(window, guid, params["S11"])
    click_control(plot, "fftCheck")
    x, y = plot.line.getData()
    a, b, c, d = values.real
    assert x[1] == .25 and y[1] == np.hypot(a - c, b - d) / 4
    plot.snap_to_trace_action.setChecked(True)
    owner = plot.line.getViewBox()
    set_sample_range(owner, x, y, 0, 2)
    assert_snap(plot, owner, next(iter(plot.lines)), x, y, x, y, 1)
    assert "FFT magnitude of Re(S11) vs Frequency of frequency" in plot.trace_label.text()


@pytest.mark.parametrize("fft_plots", [dict(x=np.arange(16.), y=np.arange(16.),
                                           other_x_unit="ms", other_unit="nA")], indirect=True)
@pytest.mark.parametrize("hidden", [dict(visible=False), dict(opacity=0.)])
def test_visible_spectrum_identifies_both_its_own_units(fft_plots, no_callback_errors, hidden):
    window, (plot, other), _, _ = fft_plots
    click_control(plot, "fftCheck")
    merge(window, plot, other, x_axis="Bottom", y_axis="Left")
    for side, units in (("left", ("(A)", "(nA)")), ("bottom", ("(1/V)", "(1/ms)"))):
        assert all(unit in plot.plot.getAxis(side).labelText for unit in units)
    plot.set_trace_style(plot.label, replace(plot.trace_style(plot.label), **hidden))
    assert_axis(plot, "bottom", "Frequency of Coordinate", "1/ms")
    assert_axis(plot, "left", "FFT magnitude of Signal", "nA")


@pytest.mark.parametrize("fft_plots", [
    dict(x=np.arange(16.), y=np.arange(16.), other_x=np.arange(16.), other_x_unit="ms"),
], indirect=True)
@pytest.mark.parametrize("transformed", [False, True])
def test_shared_csv_requires_matching_axis_units(fft_plots, tmp_path, transformed, no_callback_errors):
    window, (plot, other), _, _ = fft_plots
    merge(window, plot, other, x_axis="Top", y_axis="Left")
    click_control(plot, "fftCheck")
    exporter = CSVExporter(plot.plot)
    exporter.params["columnMode"] = "(x,y,y,y) for all plots"
    path = tmp_path / "units.csv"
    with pytest.raises(ValueError, match="units.*per plot"):
        plot._capture_line_csv(exporter, transformed=transformed).write(path)
    assert not path.exists()
    exporter.params["columnMode"] = "(x,y) per plot"
    plot._capture_line_csv(exporter, transformed=transformed).write(path)
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.reader(stream))
    assert len(rows[0]) == 4
    assert len(rows) == (10 if transformed else 17)


@pytest.mark.parametrize("fft_plots", [dict(x=np.arange(64.), y=np.arange(64.)**2)], indirect=True)
def test_transform_change_retires_the_previous_cursor_sample(fft_plots, no_callback_errors):
    _, (plot, _), x, y = fft_plots
    plot.snap_to_trace_action.setChecked(True)
    owner = plot.line.getViewBox()
    set_sample_range(owner, x, y, 20, 28)
    assert_snap(plot, owner, plot.label, x, y, x, y, 24)
    click_control(plot, "fftCheck")
    assert "FFT magnitude of Signal" in plot.trace_label.text()
    for role in ("index", "x", "y"):
        assert not plot.pos_labels[role].text().strip()
    assert plot.snap_marker.scene() is None
    click_control(plot, "derivativeCheck")
    assert "d(Signal)/d(Coordinate) vs Coordinate" in plot.trace_label.text()


@pytest.mark.parametrize("fft_plots", [dict(
    x=np.arange(8.), y=np.arange(8.), other_x=np.array([0., 1., 2.1, 3.]),
    other_y=np.arange(4.), other_unit="nA",
)], indirect=True)
def test_each_quantity_keeps_its_own_resampling_label(fft_plots, no_callback_errors):
    window, (plot, other), _, _ = fft_plots
    merge(window, plot, other, y_axis="Left")
    click_control(plot, "fftCheck")
    assert_axis(plot, "left", "FFT magnitude of Signal (A), FFT magnitude of Signal (linear resampling) (nA)", "")


@pytest.mark.parametrize("fft_plots", [dict(
    x=np.arange(16.), y=np.arange(16.), other_x=np.arange(16.), other_y=np.arange(16.) + 50.,
)], indirect=True)
@pytest.mark.parametrize("event", ["leave", "transparent", "hidden", "no_ink"])
def test_secondary_sample_is_retired_on_leave(fft_plots, no_callback_errors, event):
    window, (plot, other), _, _ = fft_plots
    key, secondary = merge(window, plot, other, y_axis="Left")
    x, y = secondary.getData()
    owner = secondary.getViewBox()
    set_sample_range(owner, x, y, 2, 10)
    assert_snap(plot, owner, key, x, y, x, y, 6)
    if event == "leave":
        plot.plot.scene().sigMouseMoved.emit(QtCore.QPointF(-10., -10.))
    else:
        changes = {"transparent": dict(opacity=0.), "hidden": dict(visible=False),
                   "no_ink": dict(line_enabled=False, markers_enabled=False)}
        plot.set_trace_style(key, replace(plot.trace_style(key), **changes[event]))
    QtWidgets.QApplication.processEvents()
    for role in ("index", "x", "y"):
        assert not plot.pos_labels[role].text().strip()
