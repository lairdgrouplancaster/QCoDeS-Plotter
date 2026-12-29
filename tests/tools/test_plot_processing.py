"""Numerical processing can run without a worker, Qt or a database source."""

from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import numpy as np
import pytest

from qplot.tools.operation_registry import OperationExecutionError, operation_specs_for
from qplot.tools.plot_processing import (
    PlotProcessingInput,
    PlotProcessingSpec,
    PlotProcessor,
    PlotWorkCancelled,
)

pytestmark = pytest.mark.pure


def processor(*, dimensions=1, operations=(), cancelled=lambda: False, **options):
    names = ("x", "y")[:dimensions]
    parameters = {
        name: SimpleNamespace(name=name, label=name, unit="V", type="numeric", depends_on_=())
        for name in names
    }
    signal = SimpleNamespace(
        name="signal", label="Signal", unit="A", type="numeric", depends_on_=names,
    )
    parameters[signal.name] = signal
    return PlotProcessor(
        PlotProcessingSpec(
            signal, parameters, {"x": "x", "y": "signal" if dimensions == 1 else "y"},
            list(operations), **options,
        ),
        cancelled=cancelled,
    )


def test_line_pipeline_keeps_operation_order_and_source_samples():
    x = np.arange(3, dtype=np.int64)
    values = np.array([0, 2, 4], dtype=np.uint64)
    processing = processor(operations=[
        lambda data: {"y": data["y"] + 1},
        lambda data: {"y": data["y"] * 3},
    ])

    result = processing.process(PlotProcessingInput({"x": x, "signal": values}, {"signal": 3}))

    np.testing.assert_array_equal(result.axis_data["y"], [3, 9, 15])
    np.testing.assert_array_equal(values, [0, 2, 4])
    np.testing.assert_array_equal(x, [0, 1, 2])
    assert result.loaded_point_count == 3
    assert result.dataGrid is None


@pytest.mark.parametrize("axis,mean", [("x", "row_mean"), ("y", "column_mean")])
def test_centred_grid_preserves_tail_steps_through_derivative_and_limit(axis, mean):
    grid = np.tile(np.array([2**54, 5, 6, 7, 8, 9, 10, 11], dtype=float), (2, 1))
    expected = np.tile([0., 0., 1., 1., 1., 1., 1., 1.], (2, 1))
    if axis == "y":
        grid, expected = grid.T, expected.T
    y, x = np.indices(grid.shape)
    specs = {spec.key: spec for spec in operation_specs_for("plot2d")}
    operations = [
        specs[key].bind(value, label=specs[key].name)
        for key, value in ((mean, None), (f"derivative_{axis}", None), ("limit_minimum", "0"))
    ]
    result = processor(dimensions=2, operations=operations).process(
        PlotProcessingInput({"x": x, "y": y, "signal": grid}, {"signal": grid.size}, grid.shape)
    )
    np.testing.assert_array_equal(result.dataGrid, expected)


def test_shaped_grid_uses_acquired_extent_and_preserves_zero():
    processing = processor(dimensions=2)
    arrays = {
        "x": np.array([[0, 1, 2], [0, 1, 2]]),
        "y": np.array([[0, 0, 0], [1, 1, 1]]),
        "signal": np.array([[0, 1, 2], [3, 0, 0]]),
    }
    result = processing.process(PlotProcessingInput(arrays, {"signal": 4}, (2, 3)))

    np.testing.assert_array_equal(result.axis_data["x"], [0, 1, 2])
    np.testing.assert_array_equal(result.axis_data["y"], [0, 1])
    assert result.dataGrid[0, 0] == 0
    assert result.dataGrid[1, 0] == 3
    assert np.isnan(result.dataGrid[1, 1:].astype(float)).all()
    assert result.loaded_point_count == 4
    assert result.heatmap_full_resolution
    np.testing.assert_array_equal(arrays["signal"], [[0, 1, 2], [3, 0, 0]])


@pytest.mark.parametrize("shaped", [True, False])
@pytest.mark.parametrize("empty", [True, False])
def test_bounded_cache_filters_before_grid_reduction(shaped, empty):
    ranges = {"x": (8., 9.) if empty else (3.9, .9), "y": (-1., 1.)}
    processing = processor(dimensions=2, max_full_heatmap_points=2, heatmap_axis_ranges=ranges)
    arrays = {
        "x": np.tile(np.arange(5.), 2),
        "y": np.repeat([0., 2.], 5),
        "signal": np.array([900, 1, 2, 3, 900, 800, 800, 800, 800, 800]),
    }
    shape = (2, 5) if shaped else None
    if shaped:
        arrays = {name: values.reshape(shape) for name, values in arrays.items()}
    result = processing.process(PlotProcessingInput(arrays, {"signal": 10}, shape))
    assert result.heatmap_source_grid_shape == (2, 5)
    assert result.heatmap_source_axis_ranges == {"x": (0., 4.), "y": (0., 2.)}
    info = result.heatmap_downsample_info
    assert info["source_row_count"] == 10
    assert info["estimated_range_rows"] == info["aggregated_source_row_count"] == (0 if empty else 3)
    assert result.loaded_point_count == (0 if empty else 3)
    if empty:
        assert result.dataGrid.size == 0
        assert not info["source_aggregated"] and not info["grid_binned"]
    else:
        assert info["axis_ranges"] == {"x": (.9, 3.9), "y": (-1., 1.)}
        np.testing.assert_array_equal(result.axis_data["x"], [1.25, 2.75])
        np.testing.assert_array_equal(result.axis_data["y"], [0.])
        np.testing.assert_array_equal(result.dataGrid, [[1., 2.5]])


@pytest.mark.parametrize("repeat", [False, True])
def test_exact_cache_crop_distinguishes_a_missing_cell_from_a_repeat(repeat):
    processing = processor(dimensions=2, max_full_heatmap_points=4, heatmap_axis_ranges={"x": (0., 1.)})
    arrays = {
        "x": np.array([0, 1, 0, 2, 0] if repeat else [0, 1, 0, 2]),
        "y": np.array([0, 0, 1, 1, 1] if repeat else [0, 0, 1, 1]),
        "signal": np.array([0, 1, 10, 12, 14] if repeat else [0, 1, 10, 12]),
    }
    result = processing.process(PlotProcessingInput(arrays, {"signal": len(arrays["signal"])}))
    np.testing.assert_array_equal(result.dataGrid, [[0, 1], [12 if repeat else 10, np.nan]])
    if repeat:
        assert result.heatmap_downsample_info["source_aggregated"]
        assert not result.heatmap_downsample_info["grid_binned"]
    else:
        assert result.heatmap_downsample_info is None
        assert result.heatmap_full_resolution


def test_failed_transform_does_not_change_prepared_data_or_call_later_operations():
    calls = []

    def fail(data):
        data["y"][:] = -100
        raise ValueError("calculation failed")

    processing = processor(operations=[fail, lambda data: calls.append(data)])
    values = np.array([2.0, 3.0])
    processing.prepare(PlotProcessingInput({"x": np.arange(2), "signal": values}, {}))

    with pytest.raises(OperationExecutionError, match="calculation failed"):
        processing.finish()

    assert calls == []
    np.testing.assert_array_equal(processing.axis_data["y"], [2.0, 3.0])
    np.testing.assert_array_equal(values, [2.0, 3.0])


def test_cancellation_between_operations_stops_processing():
    cancelled = False
    calls = []

    def cancel(data):
        nonlocal cancelled
        cancelled = True
        return {"y": data["y"] * 2}

    processing = processor(
        cancelled=lambda: cancelled, operations=[cancel, lambda data: calls.append(data)],
    )
    with pytest.raises(PlotWorkCancelled):
        processing.process(PlotProcessingInput({"x": np.arange(2), "signal": np.ones(2)}, {}))
    assert calls == []
    np.testing.assert_array_equal(processing.axis_data["y"], [1.0, 1.0])


def test_results_snapshot_mappings_without_copying_array_buffers():
    processing = processor()
    result = processing.process(PlotProcessingInput({"x": np.arange(2), "signal": np.ones(2)}, {}))
    values = processing.axis_data["y"]
    processing.axis_data["y"] = np.zeros(2)

    assert result.axis_data["y"] is values
    assert values.flags.writeable
    with pytest.raises(FrozenInstanceError):
        result.loaded_point_count = 100


@pytest.mark.parametrize("invalid", [None, (1, 1), (1, np.nan), (np.inf, 0), ("bad", 1), (1, 2, 3)])
def test_invalid_axis_does_not_remove_valid_single_axis_crop(invalid):
    ranges = {"x": (4, -2), "y": invalid}
    processing = processor(dimensions=2, heatmap_axis_ranges=ranges)
    assert processing.selected_heatmap_ranges() == {"x": (-2., 4.)}
    values = np.array([-3., -2., 4., 5.])
    selected = processing.visible_heatmap_values((values, values, values))
    for axis in selected:
        np.testing.assert_array_equal(axis, [-2., 4.])


def test_overflow_in_a_requested_crop_cannot_silently_expand_the_selection():
    processing = processor(dimensions=2, heatmap_axis_ranges={"x": (0, 10**400)})
    with pytest.raises(OverflowError):
        processing.selected_heatmap_ranges()


def test_detail_singleton_uses_query_width_in_physical_units():
    bounds = {"x": (4.65e-15, 5.35e-15), "y": (0., 3.)}
    arrays = {"x": np.full(3, 5e-15), "y": np.arange(3.), "signal": np.arange(3.)}
    result = processor(dimensions=2, heatmap_axis_ranges=bounds).process(
        PlotProcessingInput(arrays, {"signal": 3})
    )
    assert result.heatmap_singleton_spans[0] == bounds["x"][1] - bounds["x"][0]


@pytest.mark.parametrize("offset", [False, True])
def test_direction_reduction_after_operations_uses_the_displayed_quantity(offset):
    phase = np.array([[170., -170.], [90., -90.]])
    y, x = np.indices(phase.shape)
    signal = np.exp(1j * np.deg2rad(phase)) * [[1, 20], [1, 9]]
    specs = {spec.key: spec for spec in operation_specs_for("plot2d")}
    operation = specs["row_mean" if offset else "limit_minimum"]

    def expand(data):
        return {"x": np.arange(8.), "y": np.array([0.]), "z": np.tile(data["z"].reshape(1, 4), (1, 2))}

    result = processor(
        dimensions=2, complex_mode="phase", max_full_heatmap_points=4,
        operations=[operation.bind(None if offset else "-180", label=operation.name), expand],
    ).process(PlotProcessingInput({"x": x, "y": y, "signal": signal}, {"signal": 8}, signal.shape))
    assert result.dataGrid.shape == (1, 4)
    if offset:
        np.testing.assert_allclose(result.dataGrid, 0, atol=1e-13)
    else:
        assert abs(result.dataGrid[0, 0]) == pytest.approx(180.)
        assert np.isnan(result.dataGrid[0, 1])
