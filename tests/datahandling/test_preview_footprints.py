"""Stored scalar, complex and array samples share one scientific thumbnail frame."""

import sqlite3
from contextlib import closing
from dataclasses import replace

import numpy as np
import pytest

from qplot.datahandling.snapshot_preview import read_parameter
from qplot.datahandling.trusted_derived_rendering import render_trusted_derived_payload
from qplot.datahandling.trusted_work_scheduler import RenderingOptions, TrustedWorkKind
from qplot.tools.preview_raster import MISSING_CELL_RGB, viridis_rgb
from tests.support.datahandling.trusted_array_preview import _blob
from tests.support.datahandling.trusted_derived_rendering import (
    _decode_png_rgba,
    _observation,
)


def _preview(route, kind, samples, shape, *, mode="magnitude", sparse=False):
    axes = ("x",) if len(shape) == 1 else ("x", "y")
    rows = tuple((index + 1, *coords, z if kind == "numeric" else
                  _blob(complex(z)) if kind == "complex" else _blob([z]))
                 for index, (*coords, z) in enumerate(samples))
    if route == "snapshot":
        with closing(sqlite3.connect(":memory:")) as db:
            columns = ", ".join(axes)
            db.execute(f"CREATE TABLE results(id INTEGER PRIMARY KEY, {columns}, signal)")
            db.executemany(f"INSERT INTO results VALUES ({','.join('?' * len(rows[0]))})", rows)
            result = read_parameter(
                db.cursor(), "results", {"setpoint_shape": shape}, "signal", axes, 60,
                types={**dict.fromkeys(axes, "numeric"), "signal": kind},
                complex_modes=(mode, mode),
            )
            rgba = result.rgba
    else:
        source = _observation(dimensions=len(axes))
        layouts = ()
        if kind == "numeric":
            layouts = (replace(
                source.validated_2d_layouts[0], shape=shape, fast_axis_index=1,
                slow_id_stride=shape[1], sample_slow_indexes=tuple(range(shape[0])),
                sample_fast_indexes=tuple(range(shape[1])),
            ),)
        source = replace(
            source, sample_rows=rows, result_watermark=len(rows) * (2 if sparse else 1),
            parameters=(*source.parameters[:-1], replace(source.parameters[-1], paramtype=kind)),
            planned_shape=shape, validated_2d_layouts=layouts,
        )
        options = RenderingOptions.from_mapping({"width": 60, "height": 60, "complex_1d": mode, "complex_nd": mode})
        result = render_trusted_derived_payload(source, TrustedWorkKind.THUMBNAIL, options)
        assert result["status"] == "ok"
        _, _, rgba = _decode_png_rgba(dict(result["images"][0])["bytes"])
    return np.frombuffer(rgba, np.uint8).reshape((60, 60, 4))[:, :, :3]


@pytest.mark.parametrize("route", ["snapshot", "trusted"])
@pytest.mark.parametrize("kind", ["complex", "array"])
def test_invalid_line_coordinate_breaks_a_known_trace(route, kind):
    rows = [(x if x != 2 else None, x) for x in range(5)]
    image = _preview(route, kind, rows, (5,))
    assert (image[27:33, 27:33] == 255).all()
    assert (image[:23] != 255).any() and (image[-23:] != 255).any()
    if kind == "complex":
        iq = _preview(route, kind, [(x, complex(z, z)) for x, z in rows], (5,), mode="imag_vs_real")
        assert (iq[27:33, 27:33] != 255).any()


@pytest.mark.parametrize("route", ["snapshot", "trusted"])
@pytest.mark.parametrize("kind", ["complex", "array"])
@pytest.mark.parametrize("down", [False, True])
def test_interrupted_scan_keeps_unmeasured_half_empty(route, kind, down):
    rows = [(x, y, x + y) for x in ([5, 4, 3] if down else [0, 1, 2]) for y in range(2)]
    image = _preview(route, kind, rows, (6, 2))
    blank = np.all(image == MISSING_CELL_RGB, axis=(1, 2))
    np.testing.assert_array_equal(blank, (np.arange(60) < 30) ^ down)


@pytest.mark.parametrize("kind", ["complex", "array"])
@pytest.mark.parametrize("positions,sparse", [([0, 1], False), ([0, 3, 5], True)])
def test_unknown_prefix_does_not_reserve_space(kind, positions, sparse):
    rows = [(x, y, x + y) for x in positions for y in range(2)]
    image = _preview("trusted", kind, rows, (6, 2), sparse=sparse)
    assert not np.all(image == MISSING_CELL_RGB, axis=2).any()


@pytest.mark.parametrize("route,kind", [
    ("trusted", "numeric"), ("trusted", "array"), ("trusted", "complex"), ("snapshot", "complex"),
])
@pytest.mark.parametrize("low", [0., np.nan])
def test_every_pair_occupies_one_pixel_before_colour_lookup(route, kind, low):
    rows = [(x, y, 1. if y % 2 else low) for x in range(2) for y in range(120)]
    image = _preview(route, kind, rows, (2, 120))
    assert (image == image[0, 0]).all()
    assert tuple(image[0, 0]) != MISSING_CELL_RGB


@pytest.mark.parametrize("route,kind", [("trusted", "array"), ("snapshot", "complex")])
def test_reversed_uneven_footprints_average_only_their_finite_cells(route, kind):
    # Sixty pixels share 121 uniformly spaced centres. Pixel 30 receives
    # indices 60, 61 and 62 (the centre at exactly half belongs on its right).
    values = np.repeat(3., 121)
    values[:2], values[-2:] = 0., 10.
    values[60:63] = [2., np.nan, 10.]
    values[65:67] = np.nan
    rows = [(x, y, values[y]) for x in (1, 0) for y in reversed(range(121))]
    image = _preview(route, kind, rows, (2, 121))
    assert tuple(image[0, 30]) == viridis_rgb(6., 0., 10.)
    assert tuple(image[0, 32]) == MISSING_CELL_RGB


@pytest.mark.parametrize("kind", ["numeric", "array"])
def test_extreme_offsets_survive_pair_averaging(kind):
    base = 2**60
    rows = [(x, y, base + y // 2 + y % 2) for x in range(2) for y in range(120)]
    if kind == "array":
        rows = [(x, y, np.int64(value)) for x, y, value in rows]
    image = _preview("trusted", kind, rows, (2, 120))
    assert tuple(image[0, 0]) == viridis_rgb(0., 0., 59.)
    assert tuple(image[0, 59]) == viridis_rgb(59., 0., 59.)
    assert tuple(image[0, 30]) == viridis_rgb(30., 0., 59.)


@pytest.mark.parametrize("route", ["snapshot", "trusted"])
@pytest.mark.parametrize("kind", ["array", "complex"])
def test_revisited_plan_uses_all_pixels(route, kind):
    samples = [(x, y, x + y) for x in (0, 1, 2, 2, 1, 0, 1, 2) for y in range(3)]
    pixels = _preview(route, kind, samples, (8, 3))
    assert not np.all(pixels == MISSING_CELL_RGB, axis=2).any()


@pytest.mark.parametrize("route", ["snapshot", "trusted"])
def test_directional_pixels_weight_cells_equally_and_omit_antipodes(route):
    # The first pair straddles the branch cut with very different amplitudes.
    # The second pair has no defined direction. The last pair anchors zero.
    angles = np.tile([179., -179., 35., -145., 0., 0.], 20)
    signals = np.exp(1j * np.deg2rad(angles)) * np.tile([1., 40.], 60)
    samples = [(x, y, value) for x in range(2) for y, value in enumerate(signals)]
    pixels = _preview(route, "complex", samples, (2, 120), mode="phase")
    assert tuple(pixels[0, 0]) == viridis_rgb(180., 0., 180.)
    assert tuple(pixels[0, 1]) == MISSING_CELL_RGB
    assert tuple(pixels[0, 2]) == viridis_rgb(0., 0., 180.)
