"""Golden plot grids: gridding refactors must keep every output bit-identical.

Each case runs through the public ``PlotProcessor`` pipeline on one of several
routes: the exact (pivot, shaped or complex unique) grid, the bounded binned
mean, the bounded unique grid of a viewport, and re-aggregation after an
operation enlarges the grid. Axes, values, dtypes, NaN positions, reduction
metadata and the user-visible resolution text are compared exactly.

Regenerate only when a behaviour change is intended and reviewed:
``python -m tests.tools.test_heatmap_gridding_golden``.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from qplot.tools.heatmap_resolution import (
    resolution_details,
    resolution_report,
    resolution_summary,
)
from qplot.tools.plot_processing import (
    PlotProcessingInput,
    PlotProcessingSpec,
    PlotProcessor,
)
from tests.support.tools.golden_grids import (
    assert_golden,
    encode,
    load_golden,
    write_golden,
)
from tests.support.tools.heatmap_gridding_cases import (
    COMPLEX_CASES,
    PLANNED_JITTER_CASES,
    REAL_CASES,
)

pytestmark = pytest.mark.pure

GOLDEN_FILE = "plot_heatmap_grids.json"
COMPLEX_MODES = ("magnitude", "phase", "real", "imag")
OPERATED = ("regular", "gaps", "nonuniform", "integer_counters", "repeated")
ROUTES = [
    *((case, route, "magnitude") for case in REAL_CASES for route in ("exact", "binned", "viewport")),
    # Planned-shape binning of read-back coordinates (recorded when introduced).
    *((case, route, "magnitude") for case in PLANNED_JITTER_CASES
      for route in ("exact", "binned", "viewport")),
    *((case, "operated", "magnitude") for case in OPERATED),
    *((case, route, mode) for case in COMPLEX_CASES
      for route in ("exact", "binned", "viewport") for mode in COMPLEX_MODES),
]
# Exact pair means are pinned bit-for-bit through the real and imaginary
# projections. Magnitude and phase use libm hypot/arctan2, which may differ in
# the last bits between platforms, so only their grids are compared in ULP.
LIBM_PROJECTIONS = {"magnitude", "phase"}


def _key(case, route, mode):
    return f"{case}/{route}/{mode}"


def _processor(*, operations=(), complex_mode="magnitude", **options):
    parameters = {
        name: SimpleNamespace(name=name, label=name, unit="V", type="numeric", depends_on_=())
        for name in ("y", "x")
    }
    signal = SimpleNamespace(
        name="signal", label="Signal", unit="A", type="numeric", depends_on_=("y", "x"),
    )
    parameters[signal.name] = signal
    return PlotProcessor(
        PlotProcessingSpec(
            signal, parameters, {"x": "x", "y": "y"}, list(operations),
            complex_mode=complex_mode, **options,
        ),
        cancelled=lambda: False,
    )


def _run(case, *, operations=(), complex_mode="magnitude", **options):
    data = {"x": case.x, "y": case.y, "signal": case.z}
    written = {} if case.written is None else {"signal": case.written}
    return _processor(operations=operations, complex_mode=complex_mode, **options).process(
        PlotProcessingInput(data, written, case.planned_shape)
    )


def _double_extent(data):
    # Place a copy of the grid beside the original, doubling its cells.
    x = data["x"]
    offset = float(np.max(x) - np.min(x)) + 1.0
    return {"x": np.concatenate([x, x + offset]), "z": np.hstack([data["z"], data["z"]])}


def _outcome(result):
    report = resolution_report(result)
    # Older records predate planned binning; add its outcome only when present.
    planned = {} if result.heatmap_planned_binning is None else {
        "planned_binning": result.heatmap_planned_binning}
    return encode({
        **planned,
        "x": result.axis_data["x"],
        "y": result.axis_data["y"],
        "grid": result.dataGrid,
        "info": result.heatmap_downsample_info,
        "full_resolution": result.heatmap_full_resolution,
        "aggregated": result.aggregated_heatmap_source,
        "singleton_spans": result.heatmap_singleton_spans,
        "source_grid_shape": result.heatmap_source_grid_shape,
        "source_axis_ranges": result.heatmap_source_axis_ranges,
        "loaded_point_count": result.loaded_point_count,
        "summary": None if report is None else resolution_summary(report),
        "details": None if report is None else resolution_details(report),
    })


def plot_record(case_name, route, mode):
    factory = REAL_CASES.get(case_name) or PLANNED_JITTER_CASES.get(case_name) or COMPLEX_CASES[case_name]
    case = factory()
    exact = _run(case, complex_mode=mode)
    if route == "exact":
        return _outcome(exact)
    columns, rows = exact.axis_data["x"].size, exact.axis_data["y"].size
    cells = columns * rows
    if route == "binned":
        return _outcome(_run(
            case, complex_mode=mode,
            max_full_heatmap_points=cells - 1, max_heatmap_grid_cells=max(2, cells // 4),
        ))
    if route == "viewport":
        x_axis, y_axis = exact.axis_data["x"], exact.axis_data["y"]
        # Exclude the last row, or the last column of a single-row scan.
        if rows > 1:
            ranges = {"x": (float(x_axis[0]), float(x_axis[-1])), "y": (float(y_axis[0]), float(y_axis[-2]))}
        else:
            ranges = {"x": (float(x_axis[0]), float(x_axis[-2]))}
        return _outcome(_run(
            case, complex_mode=mode,
            max_full_heatmap_points=cells - 1, max_heatmap_grid_cells=cells - 1,
            heatmap_axis_ranges=ranges,
        ))
    assert route == "operated"
    return _outcome(_run(case, operations=[_double_extent], max_full_heatmap_points=cells))


@pytest.fixture(scope="module")
def golden():
    return load_golden(GOLDEN_FILE)


def test_golden_covers_every_route(golden):
    assert sorted(golden) == sorted(_key(*route) for route in ROUTES)


@pytest.mark.parametrize(("case_name", "route", "mode"), ROUTES, ids=[_key(*route) for route in ROUTES])
def test_plot_grid_matches_golden(golden, case_name, route, mode):
    key = _key(case_name, route, mode)
    libm = case_name in COMPLEX_CASES and mode in LIBM_PROJECTIONS
    assert_golden(
        plot_record(case_name, route, mode), golden[key],
        approximate={"grid"} if libm else frozenset(), where=key,
    )


def _add_missing_routes():
    """Record only routes absent from the golden file, leaving recorded ones untouched."""
    records = load_golden(GOLDEN_FILE)
    for route in ROUTES:
        records.setdefault(_key(*route), plot_record(*route))
    return write_golden(GOLDEN_FILE, records)


if __name__ == "__main__":
    import sys

    if "--add-missing" in sys.argv:
        print(_add_missing_routes())
    else:
        print(write_golden(GOLDEN_FILE, {_key(*route): plot_record(*route) for route in ROUTES}))
