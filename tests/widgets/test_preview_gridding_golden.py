"""Golden preview grids: gridding refactors must keep every output bit-identical.

The legacy snapshot preview's small path builds a grid from selected samples
in one of three ways: the planned (fixed) shape, the unique coordinates, or
density-based bins, where an axis that fits its bins stays exact as in the
plot. Empty cells stay NaN: previews never fill gaps. The grid
passed to the display step is captured through the public
``render_heatmap_preview`` entry point and compared exactly, including dtype and
NaN positions.

Regenerate only when a behaviour change is intended and reviewed:
``python -m tests.widgets.test_preview_gridding_golden``.
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import patch

import numpy as np
import pytest

from qplot.tools import preview_gridding
from qplot.windows._widgets import preview
from tests.support.tools.golden_grids import (
    assert_golden,
    encode,
    load_golden,
    write_golden,
)
from tests.support.tools.heatmap_gridding_cases import (
    PLANNED_JITTER_CASES,
    REAL_CASES,
    HeatmapCase,
)

GOLDEN_FILE = "preview_heatmap_grids.json"
PREVIEW_SIZE = 16


def jittered_large():
    # Read-back coordinates make every fast value unique: 10,000 x 100 cells
    # exceed the preview's unique-grid budget without any patched limits.
    columns = rows = 100
    index = np.arange(columns * rows, dtype=np.int64)
    jitter = (((index * 7919) % 10007) - 5003).astype(float) * 1e-9
    x = (index % columns).astype(float) / columns + jitter
    y = (index // columns).astype(float)
    z = ((index * 13) % 17).astype(float) / 7.0 + index / 4096.0
    return HeatmapCase(x, y, z, planned_shape=(rows, columns))


CASES = {**REAL_CASES, **PLANNED_JITTER_CASES, "jittered_large": jittered_large}
ROUTES = [
    *((case, route) for case in REAL_CASES for route in ("fixed", "unique", "binned", "binned_planned")),
    ("jittered_large", "unbounded"),
    # Read-back coordinates grouped to the planned setpoints (re-recorded
    # when planned binning was introduced; it was density-binned before).
    ("jittered_large", "unbounded_planned"),
    # Planned-shape binning of read-back coordinates, with each case's plan.
    *((case, "fixed") for case in PLANNED_JITTER_CASES),
]


def _key(case, route):
    return f"{case}/{route}"


def _flat_inputs(case):
    x, y, z = (np.asarray(values).reshape(-1) for values in (case.x, case.y, case.z))
    if case.written is not None:
        # The preview selects only written rows.
        x, y, z = x[:case.written], y[:case.written], z[:case.written]
    return x, y, z


def _planned_shape(case, x, y, z):
    if case.planned_shape is not None and len(case.planned_shape) == 2:
        return case.planned_shape
    valid = np.isfinite(x.astype(float)) & np.isfinite(y.astype(float)) & np.isfinite(z.astype(float))
    return int(np.unique(y[valid]).size), int(np.unique(x[valid]).size)


def preview_record(case_name, route):
    case = CASES[case_name]()
    x, y, z = _flat_inputs(case)
    captured = []

    def capture(grid, size=preview.PREVIEW_SIZE, **_options):
        captured.append((np.array(grid, copy=True), size))

    grid_shape = None
    with ExitStack() as stack:
        stack.enter_context(patch.object(preview, "render_heatmap_grid_preview", capture))
        if route in {"binned", "binned_planned"}:
            # Reject the planned and unique grids so the binned path runs.
            stack.enter_context(patch.object(preview_gridding, "MAX_PREVIEW_GRID_CELLS", 1))
        if route == "binned":
            # One sample per bin leaves empty bins, which must stay missing.
            stack.enter_context(patch.object(preview_gridding, "PREVIEW_SAMPLES_PER_CELL", 1))
        if route in {"fixed", "binned_planned", "unbounded_planned"}:
            grid_shape = _planned_shape(case, x, y, z)
        preview.render_heatmap_preview(x, y, z, size=PREVIEW_SIZE, grid_shape=grid_shape)
    assert len(captured) <= 1
    grid, size = captured[0] if captured else (None, None)
    return encode({"grid": grid, "size": size, "grid_shape": grid_shape})


@pytest.fixture(scope="module")
def golden():
    return load_golden(GOLDEN_FILE)


def test_golden_covers_every_route(golden):
    assert sorted(golden) == sorted(_key(*route) for route in ROUTES)


@pytest.mark.parametrize(("case_name", "route"), ROUTES, ids=[_key(*route) for route in ROUTES])
def test_preview_grid_matches_golden(golden, case_name, route):
    key = _key(case_name, route)
    assert_golden(preview_record(case_name, route), golden[key], where=key)


def _record_routes(keys):
    """Re-record only ``keys`` and any missing routes, leaving the rest untouched."""
    records = load_golden(GOLDEN_FILE)
    for route in ROUTES:
        if _key(*route) in keys or _key(*route) not in records:
            records[_key(*route)] = preview_record(*route)
    return write_golden(GOLDEN_FILE, records)


if __name__ == "__main__":
    import sys

    if "--record" in sys.argv:
        print(_record_routes(set(sys.argv[sys.argv.index("--record") + 1:])))
    else:
        print(write_golden(GOLDEN_FILE, {_key(*route): preview_record(*route) for route in ROUTES}))
