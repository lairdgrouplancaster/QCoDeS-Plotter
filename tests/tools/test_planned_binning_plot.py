"""In-memory plot processing bins read-back coordinates to the planned shape."""

from types import SimpleNamespace

import numpy as np
import pytest

from qplot.datahandling.volume import VolumeStore
from qplot.tools.heatmap_geometry import HeatmapGeometry, HeatmapPrecisionError
from qplot.tools.heatmap_resolution import (
    planned_binning_status,
    resolution_details,
    resolution_report,
    resolution_summary,
)
from qplot.tools.plot_processing import (
    PlotProcessingInput,
    PlotProcessingSpec,
    PlotProcessor,
)

pytestmark = pytest.mark.pure


def _processor(*, axes=None, operations=(), **options):
    parameters = {
        name: SimpleNamespace(name=name, label=name, unit="V", type="numeric", depends_on_=())
        for name in ("y", "x")
    }
    signal = SimpleNamespace(name="signal", label="Signal", unit="A", type="numeric", depends_on_=("y", "x"))
    parameters[signal.name] = signal
    return PlotProcessor(
        PlotProcessingSpec(signal, parameters, axes or {"x": "x", "y": "y"}, list(operations), **options),
        cancelled=lambda: False,
    )


def _jittered_scan(columns=100, rows=100, noise=1e-4):
    fast, slow = np.meshgrid(np.linspace(0, 1, columns), np.linspace(0, 2, rows))
    index = np.arange(fast.size)
    jitter = ((((index * 37) % 23) - 11) / 11.0) * noise
    x, y = fast.ravel() + jitter, slow.ravel()
    return {"x": x, "y": y, "signal": np.sin(5 * fast.ravel()) + y}


@pytest.mark.parametrize("n", [11, 51, 101])
@pytest.mark.parametrize("shaped", [True, False])
def test_independent_reverse_sweep_preserves_ambiguity_and_acquisition(n, shaped):
    forward = np.linspace(0., 1., n)
    reverse = np.linspace(1., 0., n)
    assert np.any(reverse != forward[::-1])
    shape = (4, n) if shaped else None
    slow = np.repeat(np.arange(4.), n)
    samples = np.arange(4 * n, dtype=float)

    def acquisition(back):
        data = {"x": np.tile(np.concatenate((forward, back)), 2), "y": slow, "signal": samples}
        return PlotProcessingInput(data, {"signal": 4 * n}, shape)

    with pytest.raises(HeatmapPrecisionError, match="return sweep.*raw.*CSV.*main window"):
        _processor().process(acquisition(reverse))

    control = _processor().process(acquisition(forward[::-1]))
    np.testing.assert_array_equal(control.axis_data["x"], forward)
    expected = samples.reshape(4, n).copy()
    expected[1::2] = expected[1::2, ::-1]
    np.testing.assert_array_equal(control.dataGrid, expected)

    # Valid nearby positions must stay distinct even under a smaller plan.
    offset = forward[::-1] + 1.e-12
    distinct = _processor().process(acquisition(offset))
    np.testing.assert_array_equal(distinct.axis_data["x"], np.sort(np.concatenate((forward, offset))))
    assert np.count_nonzero(np.isfinite(distinct.dataGrid)) == samples.size

    reduced = _processor(max_full_heatmap_points=4 * n, max_heatmap_grid_cells=4 * n).process(
        acquisition(reverse))
    report = resolution_report(reduced)
    assert report.spatial_placement and not report.planned_binned
    assert report.unique_x == np.unique(np.concatenate((forward, reverse))).size
    assert report.estimated_range_rows == samples.size
    assert report.occupied_cells == np.count_nonzero(np.isfinite(reduced.dataGrid))


def test_reverse_sweep_in_volume_keeps_positions_before_display_refusal():
    forward = np.linspace(0., 1., 11)
    x = np.concatenate((forward, np.linspace(1., 0., 11)))
    y = np.repeat([0., 1.], forward.size)
    store = VolumeStore.from_chunks(("d", "y", "x"), [(x * 0., y, x, np.arange(x.size))], completed=True)
    try:
        frame = store.plane("x", "y", 0)
        np.testing.assert_array_equal(frame.x, np.unique(x))
        assert frame.counts.sum() == x.size
        with pytest.raises(HeatmapPrecisionError, match="return sweep"):
            HeatmapGeometry.from_centres(frame.x, frame.y)
    finally:
        store.directory.cleanup()


def test_jittered_scan_with_planned_shape_plots_a_filled_planned_grid():
    data = _jittered_scan()
    unplanned = _processor().process(PlotProcessingInput(data, {}, None))
    assert np.asarray(unplanned.dataGrid).shape == (100, 2300)
    assert unplanned.heatmap_planned_binning is None

    result = _processor().process(PlotProcessingInput(data, {"signal": 10_000}, (100, 100)))
    grid = np.asarray(result.dataGrid, dtype=float)
    assert grid.shape == (100, 100)
    assert np.isfinite(grid).all()
    np.testing.assert_allclose(result.axis_data["x"], np.linspace(0, 1, 100), atol=1e-4)
    np.testing.assert_array_equal(result.axis_data["y"], np.linspace(0, 2, 100))
    # One sample per cell: the means are the samples themselves.
    np.testing.assert_array_equal(grid.ravel(), data["signal"])
    assert result.heatmap_planned_binning == {"x": {"planned": 100, "observed": 2300, "groups": 100}}
    assert not result.heatmap_full_resolution
    info = result.heatmap_downsample_info
    assert info["grid_binned"] and info["planned_group_columns"] == 100 and info["planned_group_rows"] is None

    report = resolution_report(result)
    assert report.planned_binned and report.limiting_preference is None
    assert "inferred groups from the read-back coordinates and planned shape (100 x groups)" in resolution_summary(report)
    assert "mean of its group's distinct coordinates" in resolution_details(report)
    assert planned_binning_status(result.heatmap_planned_binning) == "; binned read-back x into 100 inferred groups"


def test_swapped_axes_follow_the_planned_dimension_of_each_parameter():
    data = _jittered_scan(columns=40, rows=30)
    result = _processor(axes={"x": "y", "y": "x"}).process(
        PlotProcessingInput(data, {"signal": 1200}, (30, 40)))
    assert np.asarray(result.dataGrid).shape == (40, 30)
    assert result.heatmap_planned_binning == {"y": {"planned": 40, "observed": 920, "groups": 40}}


def test_planned_groups_set_the_cell_count_threshold():
    # 2,300 x 100 read-back positions exceed the full-resolution cell limit,
    # but the 100 x 100 planned groups do not.
    data = _jittered_scan()
    result = _processor(max_full_heatmap_points=20_000).process(
        PlotProcessingInput(data, {"signal": 10_000}, (100, 100)))
    assert np.asarray(result.dataGrid).shape == (100, 100)
    assert not result.aggregated_heatmap_source


def test_bounded_grid_keeps_the_planned_aspect_ratio():
    data = _jittered_scan()
    unplanned = _processor(max_full_heatmap_points=5000, max_heatmap_grid_cells=2500).process(
        PlotProcessingInput(data, {}, None))
    assert np.asarray(unplanned.dataGrid).shape == (10, 239)
    result = _processor(max_full_heatmap_points=5000, max_heatmap_grid_cells=2500).process(
        PlotProcessingInput(data, {"signal": 10_000}, (100, 100)))
    assert np.asarray(result.dataGrid).shape == (50, 50)
    assert result.heatmap_downsample_info["grid_cell_limit_reached"]
    assert resolution_report(result).limiting_preference == "runtime_settings.max_heatmap_grid_cells"


def test_unseparable_jitter_keeps_the_exact_grid_and_reports_why():
    data = _jittered_scan(columns=20, rows=10, noise=0.02)
    result = _processor().process(PlotProcessingInput(data, {"signal": 200}, (10, 20)))
    assert np.asarray(result.dataGrid).shape[1] > 20
    reason = result.heatmap_planned_binning["x"]["reason"]
    assert reason == "the coordinates do not separate cleanly into at most 20 groups"
    assert "kept exact" in planned_binning_status(result.heatmap_planned_binning)


def test_complex_readings_bind_to_their_planned_cells():
    data = _jittered_scan(columns=12, rows=5)
    data["signal"] = data["signal"] * (1 + 1j)
    result = _processor().process(PlotProcessingInput(data, {"signal": 60}, (5, 12)))
    assert np.asarray(result.dataGrid).shape == (5, 12)
    samples = result.complex_samples
    assert samples is not None
    # Every reading falls inside the edges of the cell holding its mean.
    x_axis = result.axis_data["x"]
    edges = x_axis[:-1] / 2 + x_axis[1:] / 2
    columns = np.searchsorted(edges, samples.coordinates[0])
    np.testing.assert_array_equal(columns, np.tile(np.arange(12), 5))


def test_crop_near_zero_does_not_turn_jitter_into_extra_log_setpoints():
    # A crop removes the negative readings around zero. On a log scale the
    # remaining five readings look like five different singleton setpoints.
    from tests.support.tools.heatmap_gridding_cases import jittered_incomplete_planned

    case = jittered_incomplete_planned()
    data = {"x": case.x, "y": case.y, "signal": case.z}
    capture = PlotProcessingInput(data, {"signal": case.written}, case.planned_shape)
    full = _processor().process(capture)
    x, y = full.axis_data["x"], full.axis_data["y"]
    cropped = _processor(
        max_full_heatmap_points=59, heatmap_axis_ranges={"x": (x[0], x[-1]), "y": (y[0], y[-2])},
    ).process(capture)
    assert cropped.heatmap_planned_binning["y"]["groups"] == 4
    np.testing.assert_allclose(cropped.axis_data["y"], [0, 0.5, 1, 1.5], atol=0.0003)


def test_live_prefix_derivative_and_operation_reduction_retain_provenance():
    from qplot.tools.plot_tools import differentiate

    data = _jittered_scan(columns=10, rows=5)
    for rows in range(1, 6):
        prefix = {name: array[:10 * rows] for name, array in data.items()}
        capture = PlotProcessingInput(prefix, {"signal": 10 * rows}, (5, 10))
        result = _processor().process(capture)
        assert result.dataGrid.shape == (rows, 20 if rows == 2 else 10)
        assert result.heatmap_full_resolution == (rows <= 2)

    derivative = _processor(operations=[lambda d: differentiate("x", d)]).process(capture)
    np.testing.assert_allclose(
        derivative.dataGrid, np.gradient(data["signal"].reshape(5, 10), result.axis_data["x"], axis=1))

    def expand(d):
        return {"x": np.r_[d["x"], d["x"] + 2], "z": np.tile(d["z"], 2)}

    reduced = _processor(operations=[expand], max_full_heatmap_points=50).process(capture)
    assert resolution_report(reduced).planned_binned


def test_further_spatial_reduction_does_not_claim_group_centres():
    data = _jittered_scan()
    reduced = _processor(max_full_heatmap_points=5000, max_heatmap_grid_cells=2500).process(
        PlotProcessingInput(data, {"signal": 10_000}, (100, 100)))
    assert "Each cell is centred on the mean" not in resolution_details(resolution_report(reduced))


def test_ambiguous_readings_do_not_claim_exact_coordinates_after_spatial_reduction():
    data = _jittered_scan(columns=20, rows=10, noise=0.02)
    result = _processor(max_full_heatmap_points=100).process(
        PlotProcessingInput(data, {"signal": 200}, (10, 20)))
    assert result.heatmap_downsample_info["grid_binned"]
    assert "kept exact" not in planned_binning_status(
        result.heatmap_planned_binning, result.heatmap_downsample_info)


def test_short_incomplete_sweep_reports_inference_without_claiming_two_setpoints():
    # One slow setpoint with two tight clusters of read-back noise can look
    # exactly like two different setpoints. The plan only limits their count.
    x = np.arange(10.)
    y = np.repeat([0., .01], 5) + .00001 * x
    data = {"x": x, "y": y, "signal": x}
    result = _processor().process(PlotProcessingInput(data, {"signal": 10}, (3, 10)))
    report = resolution_report(result)
    assert report.planned_rows == 2
    assert "inferred" in resolution_summary(report)
    assert "inferred" in resolution_details(report)
    assert "inferred" in planned_binning_status(result.heatmap_planned_binning)
    np.testing.assert_array_equal(np.asarray(result.dataGrid)[np.isfinite(result.dataGrid)], x)
