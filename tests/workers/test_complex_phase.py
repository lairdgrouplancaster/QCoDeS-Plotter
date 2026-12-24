"""Phase precision and signed-zero conventions across acquisition paths."""

import math

import numpy as np
import pytest

from qplot.datahandling.volume import VolumeStore
from qplot.tools.plot_csv import HeatmapCsv
from qplot.tools.plot_tools import differentiate
from qplot.tools.volume_worker import processed_plane
from tests._plot_worker import make_plot_worker
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


def _line(samples):
    worker = make_plot_worker(complex_mode="phase")
    data = {"x": np.arange(len(samples)), "signal": samples}
    axes, parameters = worker.processing.for_1d(data, np.ones(len(samples), dtype=bool))
    assert parameters["y"].unit == "°"
    assert worker.complex_samples.values.tobytes() == samples.tobytes()
    return axes


@pytest.mark.parametrize("dtype", [np.complex64, np.complex128])
@pytest.mark.parametrize("side", [1, -1])
def test_line_phase_preserves_differential_signal_near_branch_cut(dtype, side):
    samples = np.asarray([-1 + 1j * side * b for b in (1e-8, 2e-8, 3e-8, 4e-8)], dtype=dtype)
    axes = _line(samples)
    # Arg(z_j / z_i) from the stored components avoids subtraction near 180°.
    slopes = []
    for i, j in ((0, 1), (0, 2), (1, 3), (2, 3)):
        a, b = float(samples[i].imag), float(samples[j].imag)
        slopes.append(math.degrees(math.atan2(a - b, 1 + a*b)) / (j - i))
    actual = differentiate("x", {**axes, "z": None})["y"]
    np.testing.assert_allclose(actual, slopes, rtol=0, atol=3 * math.ulp(180.))
    assert np.all(side * axes["y"] > 179.)


def _signed_zeros():
    return [complex(a, b) for a in (0., -0.) for b in (0., -0.)]


@pytest.mark.parametrize("dtype", [np.complex64, np.complex128])
def test_line_phase_canonicalises_only_exact_zeros(dtype):
    samples = np.array([*_signed_zeros(), -1, complex(-1., -0.), 1j, -1j], dtype=dtype)
    phases = _line(samples)["y"]
    np.testing.assert_array_equal(phases, [0., 0., 0., 0., 180., 180., 90., -90.])
    assert not np.signbit(phases[:4]).any()


@pytest.mark.parametrize("force_sql", [False, True])
@pytest.mark.parametrize("shaped", [False, True])
def test_phase_grid_and_csv_resolve_both_sides_of_branch_cut(tmp_path, force_sql, shaped):
    samples = np.array([*_signed_zeros(), -1 + 1e-8j, -1 - 1e-8j], dtype=np.complex64)
    x = np.arange(len(samples))
    records = [(y, x, samples) for y in (0, 1)]
    angle = 180. - math.degrees(math.atan(float(samples[-2].imag)))
    expected = np.array([[0., 0., 0., 0., angle, -angle]] * 2)
    with heatmap_dataset(tmp_path, records=records, shaped=shaped, planned_shape=expected.shape) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=force_sql, complex_mode="phase")
        run_worker(worker)
        assert worker.loaded_from_sql_heatmap == force_sql
        np.testing.assert_allclose(worker.dataGrid, expected, rtol=0, atol=2 * math.ulp(180.))
        target = tmp_path / "phase.csv"
        HeatmapCsv(("x", "y", "degrees"), worker.axis_data["x"], worker.axis_data["y"],
                   worker.dataGrid).write(target)
        np.testing.assert_array_equal(np.loadtxt(target, delimiter=",", skiprows=1)[:, 2],
                                      worker.dataGrid.ravel())


def test_volume_phase_treats_negative_zero_consistently_across_real_and_complex_planes():
    readings = [np.array([-0., 0., -1., 1.]), np.array(_signed_zeros(), dtype=np.complex64)]
    chunks = [(np.arange(4.), np.zeros(4), np.full(4, float(i)), values)
              for i, values in enumerate(readings)]
    store = VolumeStore.from_chunks(("x", "y", "z"), chunks)
    try:
        for index, expected in enumerate(([0., 0., 180., 0.], [0.] * 4)):
            frame = store.plane("x", "y", index)
            phase, param = processed_plane(frame, (), make_plot_worker().param, {}, complex_mode="phase")
            assert param.unit == "°"
            np.testing.assert_array_equal(phase.values, [expected])
    finally:
        store.directory.cleanup()
