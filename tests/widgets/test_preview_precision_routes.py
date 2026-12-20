"""Equivalent previews preserve small changes on a large instrument offset."""

from contextlib import closing
from types import SimpleNamespace

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot.datahandling.readonly import sqlite_read_only_connection
from qplot.windows._widgets import preview
from tests.support.workers.worker_array_heatmaps import heatmap_dataset


@pytest.mark.parametrize("route", ["grouped", "stream"])
@pytest.mark.parametrize("axis", ["signal", "fast"])
@pytest.mark.parametrize("offset", [2**60, -(2**60)])
def test_spatial_overview_keeps_counter_steps(tmp_path, route, axis, offset):
    # The second sweep reverses direction. Leave an entire final row unmeasured;
    # three acquired rows fix the slow direction (two could be flicker).
    path = tmp_path / "counters.db"
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    with closing(connect(str(path))) as writer:
        experiment = load_or_create_experiment("counters", "synthetic", conn=writer)
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("slow")
        measurement.register_custom_parameter("fast")
        measurement.register_custom_parameter("signal", setpoints=("slow", "fast"))
        with measurement.run(write_in_background=False, in_memory_cache=False) as saver:
            for slow, order in enumerate(([0, 1, 2], [2, 1, 0], [0, 1, 2])):
                positions = np.asarray(order, dtype=np.int64)
                saver.add_result(("slow", np.full_like(positions, slow)),
                                 ("fast", positions + (offset if axis == "fast" else 0)),
                                 ("signal", 3 * slow + positions + (offset if axis == "signal" else 0)))
            table = saver.dataset.table_name
    reduce = (preview._spatial_mean_preview_grid if route == "grouped"
              else preview._streaming_spatial_mean_preview_grid)
    with closing(sqlite_read_only_connection(path)) as source:
        stored = [row[0] for row in source.execute(f'SELECT "{axis}" FROM "{table}"')]
        assert sorted(set(stored)) == list(range(offset, offset + (3 if axis == "fast" else 9)))
        grid = reduce(source.cursor(), table, "signal", x_axis="fast", y_axis="slow",
                      grid_shape=(4, 3), size=60)
    assert np.isnan(grid[3]).all()
    assert np.isfinite(grid[:3]).all()
    # Preview grids may use relative units, only their normalised colours matter.
    actual = preview.render_heatmap_grid_preview(grid, size=60)
    expected = preview.render_heatmap_grid_preview([[0, 1, 2], [3, 4, 5], [6, 7, 8], [np.nan] * 3], size=60)
    for row in range(4):
        for col in range(3):
            x, y = 10 + 20 * col, 52 - 15 * row
            assert actual.pixel(x, y) == expected.pixel(x, y), (route, axis, row, col, grid)


@pytest.mark.parametrize("route", ["grouped", "stream"])
@pytest.mark.parametrize("step", [1e-320, 1e308])
def test_extreme_spatial_overview_uses_same_centred_bins(tmp_path, route, step):
    records = [(0, [-step, 0., step], [1., 3., 5.]), (1, [-step, 0., step], [2., 4., 6.])]
    reduce = (preview._spatial_mean_preview_grid if route == "grouped"
              else preview._streaming_spatial_mean_preview_grid)
    with heatmap_dataset(tmp_path, arrays=False, records=records) as ds:
        grid = reduce(ds.conn.cursor(), ds.table_name, "signal", x_axis="fast", y_axis="slow",
                      grid_shape=(2, 3), size=2)
    np.testing.assert_array_equal(grid, [[1., 4.], [2., 5.]])


@pytest.mark.parametrize("route", ["grouped", "stream"])
def test_spatial_overview_retains_cancellation_residual(tmp_path, route):
    values = [1e308, 1., -1e308]
    records = [(0, [0, 0, 0], values), (0, [1, 1], [1e308, 1e308])]
    reduce = (preview._spatial_mean_preview_grid if route == "grouped"
              else preview._streaming_spatial_mean_preview_grid)
    with heatmap_dataset(tmp_path, arrays=False, records=records, shaped=False) as ds:
        grid = reduce(ds.conn.cursor(), ds.table_name, "signal", x_axis="fast", y_axis="slow",
                      grid_shape=None, size=3)
    np.testing.assert_array_equal(grid, [[1/3, 1e308]])


@pytest.mark.parametrize("offset", [2**60, -(2**60)])
@pytest.mark.parametrize("heatmap", [False, True])
def test_displayed_preview_retains_integer_signal_and_setpoints(offset, heatmap):
    parameter = SimpleNamespace(name="signal", depends_on_=["slow", "fast"] if heatmap else ["fast"])
    x = np.arange(6, dtype=np.int64)
    y = np.array([0, 4, 1, 2, 3, 5], dtype=np.int64)
    worker = SimpleNamespace(axis_data={"x": x + offset, "y": y + offset},
                             dataGrid=(y + offset).reshape(2, 3))
    actual = preview.render_displayed_plot_preview(worker, parameter, size=60)
    expected = (preview.render_heatmap_grid_preview(y.reshape(2, 3), size=60) if heatmap
                else preview.render_sparkline_preview(x, y, size=60))
    assert actual["image"] == expected


@pytest.mark.parametrize("shape", [None, (2, 2)])
def test_sampled_preview_uses_the_mean_for_revisited_cells(shape):
    # The order of a revisit must not select the displayed colour.
    x = np.array([0, 1, 1, 0, 0])
    y = np.array([0, 0, 1, 1, 0])
    z = np.array([1, 0, 10, 3, 9])
    expected = preview.render_heatmap_grid_preview([[5, 0], [3, 10]], size=32)
    for order in (slice(None), slice(None, None, -1)):
        assert preview.render_heatmap_preview(
            x[order], y[order], z[order], size=32, grid_shape=shape,
        ) == expected


@pytest.mark.parametrize("route", ["grouped", "stream"])
def test_exact_mean_colour_between_adjacent_floats(tmp_path, route):
    base = 2**51
    records = [(0, [0, 1, 1, 2], [base, base, base + .5, base + .5])]
    reduce = (preview._spatial_mean_preview_grid if route == "grouped"
              else preview._streaming_spatial_mean_preview_grid)
    with heatmap_dataset(tmp_path, arrays=False, shaped=False, records=records) as ds:
        with closing(sqlite_read_only_connection(tmp_path / "array_heatmap.db")) as source:
            grid = reduce(source.cursor(), ds.table_name, "signal", x_axis="fast", y_axis="slow",
                          grid_shape=None, size=30)
    expected = preview.render_heatmap_grid_preview([[0, .5, 1]], size=30)
    assert preview.render_heatmap_grid_preview(grid, size=30) == expected


@pytest.mark.parametrize("shape", [None, (1, 3)])
def test_sampled_mean_colour_between_adjacent_floats(shape):
    base = float(2**51)
    x = [0, 1, 1, 2]
    z = [base, base, base + .5, base + .5]
    expected = preview.render_heatmap_grid_preview([[0, .5, 1]], size=30)
    assert preview.render_heatmap_preview(x, [0] * 4, z, size=30, grid_shape=shape) == expected


def test_downsample_colour_between_adjacent_floats():
    base = float(2**51)
    grid = [[base, base, base, base + .5, base + .5, base + .5]]
    expected = preview.render_heatmap_grid_preview([[0, .5, 1]], size=3)
    assert preview.render_heatmap_grid_preview(grid, size=3) == expected


def test_constant_preview_does_not_colour_unmeasured_cells():
    grid = [[4, np.nan, np.nan], [np.nan, 4, np.nan]]
    image = preview.render_heatmap_grid_preview(grid, size=30)
    assert image.pixel(5, 22) != image.pixel(15, 22)


def test_sampled_exact_means_can_be_interrupted():
    checks = 0

    def check():
        nonlocal checks
        checks += 1
        if checks == 4:
            raise TimeoutError("preview expired")

    with pytest.raises(TimeoutError, match="preview expired"):
        preview.render_heatmap_preview(np.zeros(4096), np.zeros(4096), np.tile([-1., 1.], 2048),
                                       size=8, check_cancelled=check)
