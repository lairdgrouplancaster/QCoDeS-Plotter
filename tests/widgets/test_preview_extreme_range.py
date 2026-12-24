"""Qt preview geometry and colours survive extreme ranges and integer offsets."""

import warnings
from contextlib import closing

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot.datahandling.readSQL import get_runs_via_sql
from qplot.windows._widgets.preview import (
    generate_run_previews,
    render_heatmap_grid_preview,
    render_sparkline_preview,
)
from tests.support.datahandling.array_record_metadata import (
    _artifact_state,
    _protect_source,
)


@pytest.mark.parametrize("heatmap", [False, True], ids=["line", "heatmap"])
@pytest.mark.parametrize("offset", [2**60, -(2**60)])
def test_snapshot_preview_retains_integer_steps(tmp_path, monkeypatch, heatmap, offset):
    path = tmp_path / "counters.db"
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    with closing(connect(str(path))) as writer:
        experiment = load_or_create_experiment("counters", "synthetic", conn=writer)
        measurement = Measurement(exp=experiment)
        axes = ("bias", "gate") if heatmap else ("gate",)
        for axis in axes:
            measurement.register_custom_parameter(axis)
        for name in ("relative", "absolute"):
            measurement.register_custom_parameter(name, setpoints=axes)
        gate = np.arange(3, dtype=np.int64)
        with measurement.run(write_in_background=False, in_memory_cache=False) as saver:
            for bias in range(2 if heatmap else 1):
                counts = 3 * bias + gate
                # The sibling sweeps the same named axis in a different range.
                for name, baseline in (("relative", 0), ("absolute", offset)):
                    columns = {"gate": gate + baseline, name: counts + baseline}
                    if heatmap:
                        columns["bias"] = np.full_like(gate, bias)
                    saver.add_result(*columns.items())
            run_id = saver.run_id

    before = _artifact_state(path)
    _protect_source(monkeypatch, path)
    metadata = get_runs_via_sql(path)[run_id]
    previews = generate_run_previews(path, metadata, size=64)
    images = {preview["parameter"]: preview["image"] for preview in previews}
    expected = (render_heatmap_grid_preview(np.arange(6).reshape(2, 3), size=64)
                if heatmap else render_sparkline_preview(gate, gate, size=64))
    assert images == {"relative": expected, "absolute": expected}
    assert _artifact_state(path) == before


@pytest.mark.parametrize('wide_axis', ['x', 'signal'])
def test_real_qcodes_extreme_range_sparkline_matches_scaled_geometry(tmp_path, monkeypatch, wide_axis):
    path = tmp_path / 'extreme-range.db'
    initialise_or_create_database_at(str(path), journal_mode='DELETE')
    experiment = load_or_create_experiment('extreme_range', sample_name='sparkline')
    measurement = Measurement(exp=experiment)
    measurement.register_custom_parameter('x', paramtype='numeric')
    measurement.register_custom_parameter('signal', paramtype='numeric', setpoints=('x',))
    ordinary = np.arange(4, dtype=float)
    wide = np.array([0., 1e308, 1., -1e308])
    x, signal = (wide, ordinary) if wide_axis == 'x' else (ordinary, wide)
    with measurement.run(write_in_background=False) as saver:
        for x_value, y_value in zip(x, signal, strict=True):
            saver.add_result(('x', x_value), ('signal', y_value))
        run_id = saver.run_id
    saver.dataset.conn.close()
    experiment.conn.close()
    protected = _artifact_state(path)
    _protect_source(monkeypatch, path)
    metadata = get_runs_via_sql(path)[run_id]
    with warnings.catch_warnings(record=True) as observed:
        warnings.simplefilter('always', RuntimeWarning)
        actual = generate_run_previews(path, metadata, size=64)[0]['image']
    expected = render_sparkline_preview(x / 1e308 if wide_axis == 'x' else x,
                                       signal / 1e308 if wide_axis == 'signal' else signal,
                                       size=64)
    assert actual == expected, 'Finite acquired vertices must have the same Qt geometry after scaling.'
    assert not observed
    assert _artifact_state(path) == protected


@pytest.mark.parametrize('values', [np.array([0., 1e-308, 2e-308]),
                                    np.array([1e308, np.nextafter(1e308, np.inf)])])
def test_small_and_nearby_large_ranges_keep_sparkline_geometry(values):
    low, high = float(values.min()), float(values.max())
    normalized = (values - low) / (high - low)
    x = np.arange(values.size)
    assert render_sparkline_preview(x, values, 64) == render_sparkline_preview(x, normalized, 64)
    assert (render_heatmap_grid_preview(values.reshape(1, -1), 64)
            == render_heatmap_grid_preview(normalized.reshape(1, -1), 64))


def test_real_qcodes_extreme_range_heatmap_matches_scaled_colors(tmp_path, monkeypatch):
    path = tmp_path / 'extreme-heatmap.db'
    initialise_or_create_database_at(str(path), journal_mode='DELETE')
    experiment = load_or_create_experiment('extreme_range', sample_name='heatmap')
    measurement = Measurement(exp=experiment)
    for name in ('x', 'y'):
        measurement.register_custom_parameter(name, paramtype='numeric')
    measurement.register_custom_parameter('signal', paramtype='numeric', setpoints=('y', 'x'))
    measurement.set_shapes({'signal': (2, 2)})
    grid = np.array([[-1e308, 1e308], [0., 1.]])
    with measurement.run(write_in_background=False) as saver:
        for y in range(2):
            for x in range(2):
                saver.add_result(('x', x), ('y', y), ('signal', grid[y, x]))
        run_id = saver.run_id
    saver.dataset.conn.close()
    experiment.conn.close()
    protected = _artifact_state(path)
    _protect_source(monkeypatch, path)
    metadata = get_runs_via_sql(path)[run_id]
    with warnings.catch_warnings(record=True) as observed:
        warnings.simplefilter('always', RuntimeWarning)
        actual = generate_run_previews(path, metadata, size=64)[0]['image']
    expected = render_heatmap_grid_preview(grid / 1e308, size=64)
    actual.save(str(tmp_path / 'actual.png'))
    expected.save(str(tmp_path / 'expected.png'))
    assert actual == expected, 'Finite acquired cells must retain scale-invariant Qt colors.'
    assert not observed
    assert _artifact_state(path) == protected


def test_sparkline_leaves_recorded_gap_blank(qapplication):
    x = np.arange(11.)
    y = np.where((x >= 3) & (x <= 7), np.nan, x)
    gap = render_sparkline_preview(x, y, size=200)
    sparse = render_sparkline_preview(x[np.isfinite(y)], y[np.isfinite(y)], size=200)
    assert gap.pixelColor(100, 100) == gap.pixelColor(0, 0)
    assert sparse.pixelColor(100, 100) != gap.pixelColor(100, 100)
