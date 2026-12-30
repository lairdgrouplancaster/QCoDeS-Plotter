"""Slice geometry, numerical fidelity, gaps, and shared cut processing."""

import itertools
from dataclasses import replace
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest

from qplot.datahandling.volume import SliceFrame, VolumeStore
from qplot.tools.operation_registry import OperationCall, OperationExecutionError
from qplot.tools.plot_processing import (
    PlotProcessingInput,
    PlotProcessingSpec,
    PlotProcessor,
    PlotWorkCancelled,
)
from qplot.tools.plot_tools import differentiate, subtract_mean
from qplot.tools.volume_cuts import CutSelection, extract_cut
from qplot.tools.volume_worker import processed_plane


@pytest.fixture(params=["heatmap", "slice"])
def operate_grid(request):
    x = np.arange(3)
    y = np.arange(3)
    xx, yy = np.meshgrid(x, y)
    original = 2**60 + 2 * xx * yy + 3 * xx + 4 * yy
    z = original.copy()
    axes = {
        "x": SimpleNamespace(name="gate", label="Gate", unit="V/s", type="numeric"),
        "y": SimpleNamespace(name="bias", label="", unit="V", type="numeric"),
    }
    signal = SimpleNamespace(name="signal", label="Current", unit="nA", type="numeric",
                             depends_on_=("bias", "gate"))

    def run(operations, cancelled=lambda: False):
        if request.param == "heatmap":
            processor = PlotProcessor(
                PlotProcessingSpec(signal, {param.name: param for param in (*axes.values(), signal)},
                                   {key: param.name for key, param in axes.items()}, operations),
                cancelled=cancelled,
            )
            result = processor.process(PlotProcessingInput(
                {"gate": xx, "bias": yy, "signal": z}, {"signal": z.size}, z.shape,
            ))
            return result.dataGrid, result.display_param

        def check():
            if cancelled():
                raise PlotWorkCancelled()

        frame = SliceFrame(x, y, z, np.ones_like(z), 0., 0, z.size)
        result, parameter = processed_plane(frame, operations, signal, axes, check=check, cancelled=cancelled)
        return result.values, parameter

    yield run
    np.testing.assert_array_equal(z, original)
    assert (signal.label, signal.unit) == ("Current", "nA")


def test_grid_operations_preserve_precision_order_and_compound_units(operate_grid):
    calls = []

    def derivative(axis):
        def apply(data, *, cancelled_callback):
            assert not cancelled_callback()
            calls.append(axis)
            return differentiate(axis, data, cancelled_callback=cancelled_callback)

        return OperationCall(axis, apply, derivative_axis=axis, cooperative=True)

    def double(data):
        calls.append("double")
        data["z"] *= 2
        return {}

    values, parameter = operate_grid([double, derivative("x"), derivative("y")])
    np.testing.assert_array_equal(values, np.full((3, 3), 4.))
    assert calls == ["double", "x", "y"]
    assert parameter.label == "d(d(Current)/d(Gate))/d(bias)"
    assert parameter.unit == "(nA/(V/s))/V"


def test_grid_cancellation_precedes_consuming_an_operation_result(operate_grid):
    cancelled = False
    accessed = []

    class DeferredResult:
        def keys(self):
            accessed.append(True)
            return ()

    def cancel(data):
        nonlocal cancelled
        cancelled = True
        return DeferredResult()

    with pytest.raises(PlotWorkCancelled):
        operate_grid([cancel, lambda data: pytest.fail("ran after cancellation")], lambda: cancelled)
    assert not accessed


def test_grid_failure_keeps_the_operation_and_original_error(operate_grid):
    def fail(data):
        data["z"][:] = 0
        raise ValueError("sample error")

    with pytest.raises(OperationExecutionError, match='Operation "test" failed: sample error') as error:
        operate_grid([OperationCall("test", fail), lambda data: pytest.fail("ran after failure")])
    assert isinstance(error.value.__cause__, ValueError)


def test_grid_operation_must_return_a_replacement_mapping(operate_grid):
    with pytest.raises(OperationExecutionError, match='Operation "invalid" failed'):
        operate_grid([OperationCall("invalid", lambda data: [])])


@pytest.fixture
def volume():
    coordinates = np.asarray(list(itertools.product([4., 1., 2.5], [0., 3.], [-2., 0., 5.])))
    values = 100 * coordinates[:, 0] + 10 * coordinates[:, 1] + coordinates[:, 2] ** 2
    store = VolumeStore.from_chunks(("field", "bias", "gate"), [(*coordinates.T, values)], completed=True)
    yield store
    store.directory.cleanup()


def test_all_six_planes_preserve_coordinates(volume):
    for x, y in itertools.permutations(volume.names, 2):
        depth = volume.depth_name(x, y)
        for index, value in enumerate(volume.axes[depth]):
            frame = volume.plane(x, y, index)
            for j, y_value in enumerate(frame.y):
                for i, x_value in enumerate(frame.x):
                    point = {x: x_value, y: y_value, depth: value}
                    assert frame.values[j, i] == 100 * point["field"] + 10 * point["bias"] + point["gate"]**2
            assert np.all(frame.counts == 1)


def test_uniform_plane_derivative_preserves_missing_and_unwritten_cells():
    # The complete row has slope 2. The others have no local slope at
    # the missing centre or either neighbour, regardless of the gap's cause.
    x, y = np.meshgrid(np.arange(5.), np.arange(3.))
    z = 2 * x + y
    z[0, 2] = np.nan
    take = (y != 1) | (x != 2)
    columns = np.zeros(take.sum()), y[take], x[take], z[take]
    store = VolumeStore.from_chunks(("field", "bias", "gate"), [columns])
    try:
        params = {name: SimpleNamespace(name=name, label=name, unit="V") for name in store.names}
        signal = SimpleNamespace(name="signal", label="Signal", unit="A")
        operations = [OperationCall("dz/dx", lambda data: differentiate("x", data), derivative_axis="x")]
        frame, _ = processed_plane(store.plane("gate", "bias", 0), operations, signal,
                                   {"x": params["gate"], "y": params["bias"]})
        expected = np.full_like(z, 2.)
        expected[:2, 1:4] = np.nan
        np.testing.assert_array_equal(frame.values, expected)
        cut = CutSelection("h", "gate", "bias", "field", 2., 1., 0.)
        np.testing.assert_array_equal(extract_cut(store, cut, operations, signal, params)[1], expected[1])
    finally:
        store.directory.cleanup()


def test_depth_cut_matches_processed_slice_and_physical_derivative(volume):
    params = {name: SimpleNamespace(name=name, label=name, unit="V") for name in volume.names}
    signal = SimpleNamespace(name="signal", label="Signal", unit="A")
    operations = [OperationCall("row mean", lambda data: subtract_mean("x", data))]
    selected = CutSelection("d", "gate", "bias", "field", 0., 3., 1.)
    depths, values, counts, _ = extract_cut(volume, selected, operations, signal, params)
    for index, _depth in enumerate(depths):
        frame, _ = processed_plane(volume.plane("gate", "bias", index), operations, signal,
                                   {"x": params["gate"], "y": params["bias"]})
        assert values[index] == frame.values[1, 1]
    np.testing.assert_array_equal(counts, 1)
    raw = extract_cut(volume, selected, (), signal, params)[1]
    derivative = differentiate("x", {"x": depths, "y": raw, "z": None})
    np.testing.assert_allclose(derivative["y"], 100)


def test_slice_and_cut_keep_the_derivative_denominator_grouped(volume):
    params = {name: SimpleNamespace(name=name, label=name, unit="V") for name in volume.names}
    params["bias"].unit = "V/s"
    signal = SimpleNamespace(name="signal", label="Current", unit="nA")
    operations = [OperationCall("dz/dy", lambda data: differentiate("y", data), derivative_axis="y")]
    frame, displayed = processed_plane(volume.plane("gate", "bias", 0), operations, signal,
                                      {"x": params["gate"], "y": params["bias"]})
    np.testing.assert_allclose(frame.values, 10)
    assert displayed.unit == "nA/(V/s)"
    selection = CutSelection("v", "gate", "bias", "field", 0., 3., 1.)
    _, trace, _, cut_param = extract_cut(volume, selection, operations, signal, params)
    np.testing.assert_allclose(trace, 10)
    assert cut_param.unit == "nA/(V/s)"
    assert signal.unit == "nA"


def test_missing_cells_and_repeated_large_integers_remain_exact():
    big = 2**60
    columns = (np.array([0., 0., 1., 1.]), np.array([0., 0., 0., 1.]),
               np.array([0., 0., 0., 1.]), np.array([big, big + 2, big + 3, big + 4], dtype=np.int64))
    volume = VolumeStore.from_chunks(("d", "y", "x"), [columns])
    try:
        plane = volume.plane("x", "y", 0)
        assert plane.values[0, 0] == big + 1
        assert plane.counts[0, 0] == 2
        assert np.isnan(plane.values[1, 1])
        assert plane.counts[1, 1] == 0
        param = SimpleNamespace(name="v", label="v", unit="")
        params = dict.fromkeys(volume.names, param)
        selected = CutSelection("d", "x", "y", "d", 1., 1., 0.)
        _, trace, _, _ = extract_cut(volume, selected, (), param, params)
        assert np.isnan(trace[0])
        assert trace[1] == big + 4
    finally:
        volume.directory.cleanup()


@pytest.mark.parametrize("width", [1, 2])
@pytest.mark.parametrize("fractional", [False, True])
def test_mean_cut_preserves_counter_steps_and_fractions(width, fractional):
    depths = np.repeat(np.arange(3), width)
    x = np.tile(np.arange(width), 3)
    base = 2**53
    data = base + depths + (x if fractional else 0)
    volume = VolumeStore.from_chunks(("d", "y", "x"), [(depths.astype(float), x * 0., x.astype(float), data)])
    try:
        param = SimpleNamespace(name="v", label="v", unit="A")
        params = dict.fromkeys(volume.names, param)
        mean = CutSelection("mean", "x", "y", "d", 0., 0., None, (0., 1., 0., 0.))
        coords, values, counts, _ = extract_cut(volume, mean, (), param, params)
        shift = Fraction(1, 2) if width == 2 and fractional else 0
        assert list(map(Fraction, values)) == [base + d + shift for d in range(3)]
        np.testing.assert_array_equal(counts, width)
        slopes = differentiate("x", {"x": coords, "y": values, "z": None})
        np.testing.assert_array_equal(slopes["y"], np.ones(3))
    finally:
        volume.directory.cleanup()


@pytest.mark.parametrize("angle", [6., 39.661, -147.25])
def test_region_phase_distinguishes_rotated_antipodes_from_near_opposites(angle):
    x = np.array([0., 1., 0., 1.])
    sample = np.exp(1j * np.deg2rad(angle))
    separation = 179.99999
    data = np.array([sample, -sample, sample, sample * np.exp(1j * np.deg2rad(separation))])
    volume = VolumeStore.from_chunks(("d", "y", "x"), [(np.repeat([0., 1.], 2), x * 0, x, data)])
    try:
        param = SimpleNamespace(name="v", label="v", unit="A")
        params = dict.fromkeys(volume.names, param)
        mean = CutSelection("mean", "x", "y", "d", 0., 0., None, (0., 1., 0., 0.))
        _, phase, _, _ = extract_cut(volume, mean, (), param, params, complex_mode="phase")
        assert np.isnan(phase[0])
        np.testing.assert_allclose(phase[1], angle + separation / 2, rtol=0, atol=1e-6)
    finally:
        volume.directory.cleanup()


def test_region_phase_wraps_without_changing_magnitude_or_derivative_means():
    x = np.array([0., 1., 0., 1.])
    data = np.exp(1j * np.deg2rad([179., -179., 0., 180.]))
    volume = VolumeStore.from_chunks(("d", "y", "x"), [(np.repeat([0., 1.], 2), x * 0, x, data)])
    try:
        param = SimpleNamespace(name="v", label="v", unit="A")
        params = dict.fromkeys(volume.names, param)
        mean = CutSelection("mean", "x", "y", "d", 0., 0., None, (0., 1., 0., 0.))
        args = (volume, mean, (), param, params)
        _, phase, counts, _ = extract_cut(*args, complex_mode="phase")
        np.testing.assert_allclose(abs(phase[0]), 180.)
        assert np.isnan(phase[1])  # Opposite directions have no circular mean.
        np.testing.assert_array_equal(counts, [2, 2])
        np.testing.assert_allclose(extract_cut(*args, complex_mode="magnitude")[1], [1., 1.])
        gradient = OperationCall("dz/dx", lambda d: differentiate("x", d), derivative_axis="x")
        _, slopes, _, _ = extract_cut(volume, mean, (gradient,), param, params, complex_mode="phase")
        np.testing.assert_allclose(slopes, [-358., 180.])
    finally:
        volume.directory.cleanup()


def test_region_mean_has_coverage_and_never_samples_nearest_cell(volume):
    param = SimpleNamespace(name="v", label="v", unit="")
    params = dict.fromkeys(volume.names, param)
    selection = CutSelection("mean", "gate", "bias", "field", 0., 0., 1., (-2., 0., 0., 0.))
    _, trace, counts, _ = extract_cut(volume, selection, (), param, params)
    np.testing.assert_array_equal(counts, 2)
    np.testing.assert_allclose(trace, 100 * volume.axes["field"] + 2)
    _, trace, _, _ = extract_cut(volume, replace(selection, kind="d", x_value=0.001), (), param, params)
    assert np.all(np.isnan(trace))


def test_complex_volume_accepts_exact_large_integer_and_rejects_rounding():
    large = 2**60
    zero = np.array([0.])
    one = np.array([1.])
    chunks = [(zero, zero, zero, np.array([large])), (zero, zero, one, np.array([4+3j])),
              (one, zero, zero, np.array([-large - 1])),
              (one * 2, zero, zero, np.array([large + 1])), (one * 2, zero, one, np.array([4+3j]))]
    volume = VolumeStore.from_chunks(("depth", "bias", "gate"), chunks)
    try:
        frame = volume.plane("gate", "bias", 0)
        assert int(frame.recorded_complex[0, 0].real) == large
        assert frame.values[0, 1] == 4+3j
        real = volume.plane("gate", "bias", 1)
        assert real.recorded_complex[0, 0] == -large - 1
        param = SimpleNamespace(name="s", label="signal", unit="Hz")
        for mode, expected in (("real", -large-1), ("magnitude", large+1), ("imag", 0), ("phase", 180)):
            projected, _ = processed_plane(real, (), param, {}, complex_mode=mode)
            assert projected.values[0, 0] == expected and np.isnan(projected.values[0, 1])
        with pytest.raises(ValueError, match="represented exactly"):
            volume.plane("gate", "bias", 2)
    finally:
        volume.directory.cleanup()


def test_sparse_pivot_is_bounded_and_work_cancellable():
    axis = np.arange(12, dtype=float)
    volume = VolumeStore.from_chunks(("d", "y", "x"), [(axis * 0, axis, axis, axis)], max_points=20)
    try:
        with pytest.raises(ValueError, match="exceeds max_full_heatmap_points"):
            volume.plane("x", "y", 0)
        def cancelled():
            raise InterruptedError()
        with pytest.raises(InterruptedError):
            volume.plane("x", "d", 0, check=cancelled)
    finally:
        volume.directory.cleanup()


def test_processed_phase_offsets_do_not_wrap_at_the_region_boundary():
    from qplot.tools.operation_registry import operation_specs_for

    x, y = np.tile(np.arange(4.), 2), np.repeat([0., 1.], 4)
    data = np.exp(1j * np.deg2rad([170., -106., -106., -106.] * 2))
    volume = VolumeStore.from_chunks(("d", "y", "x"), [(x * 0, y, x, data)])
    try:
        param = SimpleNamespace(name="v", label="v", unit="V")
        spec = next(s for s in operation_specs_for("plot2d") if s.key == "row_mean")
        for top in (0., 1.):
            mean = CutSelection("mean", "x", "y", "d", 0., 0., None, (0., 0., 0., top))
            values = extract_cut(volume, mean, (spec.bind("", label="offset"),), param,
                                 dict.fromkeys(volume.names, param), complex_mode="phase")[1]
            np.testing.assert_allclose(values, [170. - (170. - 3 * 106.) / 4])
    finally:
        volume.directory.cleanup()
