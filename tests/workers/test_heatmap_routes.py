"""One acquisition read through independent full, SQL and streaming paths."""

import os
from contextlib import closing, contextmanager
from fractions import Fraction
from functools import partial
from random import Random

import numpy as np
import pytest

from qplot.datahandling import trusted_heatmap
from qplot.datahandling.readonly import load_by_id_read_only
from qplot.datahandling.trusted_live_service import (
    TrustedLiveReadService,
    _BrokerQueryExecutor,
)
from qplot.tools import worker as worker_module
from qplot.tools.heatmap_geometry import spatial_axis_bins
from qplot.tools.heatmap_resolution import resolution_report
from qplot.tools.operation_registry import OperationCall
from qplot.tools.plot_tools import differentiate
from tests.support.datahandling.trusted_plot import prohibit_snapshots, protected_state
from tests.support.workers.measurement_routes import (
    ENCODINGS,
    assert_counter_mean,
    assert_grid,
    reference,
    scan,
    write_records,
    write_scan,
)
from tests.support.workers.worker_array_heatmaps import make_worker, run_worker
from tests.support.workers.worker_coordinate_precision import run_coordinate_worker

# Each entry chooses a particular implementation as well as a storage layout.
_BOUNDED = [
    ("paged", "scalar"), ("grouped", "scalar"), ("buffered", "scalar"),
    ("buffered", "row"), ("streamed", "row"),
]
_SEED = os.environ.get("QPLOT_STRESS_SEED")
if _SEED is not None:
    _BOUNDED.extend((route, encoding) for encoding in ENCODINGS[2:]
                    for route in ("buffered", "streamed"))


@contextmanager
def _reader(path, run_id, guid, route, monkeypatch):
    if route == "trusted-array":
        with closing(TrustedLiveReadService(path)) as service:
            yield service.submit_plot_dataset(guid).wait()
        return
    if route != "paged":
        dataset = load_by_id_read_only(run_id, str(path))
        with closing(dataset.conn):
            yield dataset
        return

    prohibit_snapshots(monkeypatch)
    pages = []
    query = _BrokerQueryExecutor.query

    def record_page(executor, sql, *args, **kwargs):
        result = query(executor, sql, *args, **kwargs)
        if "SELECT gx, gy, TOTAL(v)" in sql:
            pages.append(len(result.rows))
        return result

    monkeypatch.setattr(_BrokerQueryExecutor, "query", record_page)
    with closing(TrustedLiveReadService(path)) as service:
        yield service.submit_plot_dataset(guid).wait()
        assert len(pages) > 1, "The trusted reader must reduce multiple acquisition pages"


def _compare(tmp_path, monkeypatch, route, encoding, *, binned):
    seed = int(_SEED) if _SEED is not None else None
    points = scan(seed)
    # This invalid signal must contribute neither a value nor a sample count.
    y, x, _ = points[0]
    points[0] = (y, x, np.inf)
    expected = reference(points, binned=binned)
    path = tmp_path / "scan.db"
    run_id, guid = write_scan(path, points, encoding, live=route == "paged")
    before = protected_state(path)

    chunk = 5 if seed is None else Random(seed).randint(1, 9)
    monkeypatch.setattr(trusted_heatmap, "SUMMARY_ROWS", chunk)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", chunk)
    monkeypatch.setattr(worker_module, "CANCELLATION_CHUNK_SIZE", chunk)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS",
                        chunk if route in ("grouped", "streamed") else len(points))
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=route != "full",
                             max_full_heatmap_points=len(points) if route == "full" else 1,
                             max_heatmap_grid_cells=expected.counts.size)
        run_worker(worker)
        result = worker.result
        label = f"{route}/{encoding}, seed={seed}, chunk={chunk}"
        assert result.loaded_from_sql_heatmap == (route != "full"), label
        reduced = route in ("paged", "grouped", "streamed")
        assert result.aggregated_heatmap_source == reduced, label
        assert not result.sampled_heatmap_source, label
        assert_grid(label, result.axis_data, result.dataGrid, expected)
        if reduced:
            info = result.heatmap_downsample_info
            assert info["aggregated_source_row_count"] == expected.counts.sum(), label
            assert info["source_row_count"] == len(points), label
            assert info["grid_binned"] == binned, label
        elif route == "buffered":
            assert result.loaded_point_count == expected.counts.sum(), label
    assert protected_state(path) == before


@pytest.mark.parametrize("route,encoding", [("full", "scalar"), ("full", "row"), *_BOUNDED])
def test_equivalent_exact_cells(tmp_path, monkeypatch, route, encoding):
    _compare(tmp_path, monkeypatch, route, encoding, binned=False)


@pytest.mark.parametrize("route,encoding", _BOUNDED)
def test_equivalent_spatial_means(tmp_path, monkeypatch, route, encoding):
    _compare(tmp_path, monkeypatch, route, encoding, binned=True)


@pytest.mark.parametrize("route,encoding", [
    ("paged", "scalar"), ("grouped", "scalar"), ("buffered", "scalar"), ("streamed", "singleton"),
])
def test_one_spatial_bin_uses_the_filtered_source_extent(tmp_path, monkeypatch, route, encoding):
    points = [(0, x, i) for i, x in enumerate([0., 10., 20., 30., 40., 50.])]
    path = tmp_path / "one_bin.db"
    run_id, guid = write_scan(path, points, encoding, live=route == "paged")
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 2)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", len(points) if route == "buffered" else 1)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=True, heatmap_axis_ranges={"x": (9., 44.)},
                             max_heatmap_grid_cells=1, max_full_heatmap_points=1)
        run_worker(worker)
        result = worker.result
        np.testing.assert_array_equal(result.dataGrid, [[2.5]])
        np.testing.assert_array_equal(result.axis_data["x"], [25.])
        # Four recorded values occupy [5, 45]. A genuine singleton keeps its default span.
        assert result.heatmap_singleton_spans == (40., 1.)
    assert protected_state(path) == before


@pytest.mark.parametrize("route,encoding", [
    ("full", "scalar"), ("paged", "scalar"), ("grouped", "scalar"),
    ("buffered", "singleton"), ("streamed", "singleton"),
])
def test_each_cell_counts_only_its_finite_visits(tmp_path, monkeypatch, route, encoding):
    # One unit pulse per coordinate makes its mean the reciprocal of the
    # finite visit count. This observes individual counts even on routes
    # that expose only a total after the reduction is complete.
    visits = [1, 2, 3, 4]
    points = [(0, x, int(i == 0)) for i in range(4) for x in range(4) if i < visits[x]]
    points.extend([(0, 0, np.inf), (0, 1, -np.inf)])
    path = tmp_path / "visits.db"
    run_id, guid = write_scan(path, points, encoding, live=route == "paged")
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 2)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", len(points) if route == "buffered" else 2)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=route != "full",
                             max_full_heatmap_points=len(points) if route == "full" else 1)
        run_worker(worker)
        result = worker.result
        assert result.loaded_from_sql_heatmap == (route != "full")
        assert result.aggregated_heatmap_source == (route in ("paged", "grouped", "streamed"))
        np.testing.assert_array_equal(result.axis_data["x"], np.arange(4))
        np.testing.assert_array_equal(result.dataGrid.astype(float), [[1 / count for count in visits]], err_msg=route)
        report = resolution_report(result)
        assert report is not None
        assert report.repeated and not report.spatial_placement and not report.spatial_mean
        assert report.occupied_cells == 4 and report.repeated_site_cells == 3
        assert report.aggregated_rows == sum(visits)
        if route != "full":
            for i, count in enumerate(visits):
                assert_counter_mean(result.dataGrid[0, i], [1] + [0] * (count - 1))
    assert protected_state(path) == before


@pytest.mark.parametrize("route,encoding", [
    ("paged", "scalar"), ("grouped", "scalar"), ("buffered", "scalar"),
    ("streamed", "singleton"), ("buffered", "singleton"),
])
@pytest.mark.parametrize("case", ["placed", "mixed", "group-x", "group-y"])
def test_membership_follows_contributors_on_each_axis(tmp_path, monkeypatch, route, encoding, case):
    planned = None
    if case.startswith("group"):
        planned = (8, 1)
        points = [(i, 1.0 + i * 1e-5, float(i)) for i in range(8)]
        expected = [[0.5], [2.5], [4.5], [6.5]]
        if case == "group-y":
            planned = planned[::-1]
            points = [(x, y, z) for y, x, z in points]
            expected = np.transpose(expected)
        repeated, spatial = 0, 4
    else:
        points = [(i, x, float(i)) for i, x in enumerate([0, 3, 1, 2])]
        expected = [[0., 1.], [2., 3.]]
        repeated = spatial = 0
        # The first extra reading cannot contribute. The next two span
        # pages, revisit just one site and merge two sites respectively.
        points.append((0, 1, np.inf))
        if case == "mixed":
            points.extend([(2, 1, 4.), (1, 2, 5.)])
            expected = [[0., 3.], [3., 3.]]
            repeated = spatial = 1
    path = tmp_path / "membership.db"
    records = [tuple(map(np.asarray, zip(*points, strict=True)))]
    run_id, guid = write_records(path, records, encoding, live=route == "paged", shape=planned)
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 2)
    monkeypatch.setattr(worker_module, "CANCELLATION_CHUNK_SIZE", 2)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS",
                        len(points) if route == "buffered" else 2)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=True,
                             max_full_heatmap_points=3, max_heatmap_grid_cells=4)
        run_worker(worker)
        result = worker.result
        np.testing.assert_array_equal(result.dataGrid, expected)
        report = resolution_report(result)
        assert report is not None and report.spatial_placement
        assert report.planned_binned == (planned is not None)
        assert report.spatial_mean == bool(spatial)
        assert report.aggregated == bool(spatial or repeated)
        assert report.occupied_cells == 4
        assert report.repeated_site_cells == repeated
        assert report.spatial_mean_cells == spatial
    assert protected_state(path) == before


@pytest.mark.parametrize("route,encoding", [
    ("paged", "scalar"), ("grouped", "scalar"), ("buffered", "scalar"),
    ("streamed", "singleton"), ("buffered", "singleton"),
])
@pytest.mark.parametrize("zoomed", [False, True], ids=["edge", "viewport"])
def test_bin_edges_follow_observed_setpoints(tmp_path, monkeypatch, route, encoding, zoomed):
    if zoomed:
        # The viewport filters to [1, 2, 3]. Its midpoint 2.4 must not replace
        # the measured midpoint 2 as the boundary between the bins.
        positions = [0, 1, 2, 3, 4]
        ranges = {"x": (.9, 3.9)}
        centres = [1.25, 2.75]
        expected = [1, 2.5]
    else:
        # Ten positions give a pitch of 4/3. Interior edges are exactly
        # 2, 14/3, 22/3 and 10. Check the nearest floats on both sides of 2.
        positions = [0, np.nextafter(2., 0.), 2., np.nextafter(2., 3.), 4, 5, 6, 7, 8, 12]
        ranges = None
        centres = [2/3, 10/3, 6., 26/3, 34/3]
        expected = [.5, 3, 6, 8, 9]
    points = [(0, x, i) for i, x in enumerate(positions)]
    path = tmp_path / "edges.db"
    run_id, guid = write_scan(path, points, encoding, live=route == "paged")
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 2)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS",
                        len(points) if route == "buffered" else 1)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=True, heatmap_axis_ranges=ranges,
                             max_heatmap_grid_cells=len(centres), max_full_heatmap_points=1)
        run_worker(worker)
        result = worker.result
        assert result.loaded_from_sql_heatmap
        assert result.aggregated_heatmap_source == (route != "buffered")
        np.testing.assert_array_equal(result.dataGrid, [expected])
        np.testing.assert_array_max_ulp(result.axis_data["x"], centres, maxulp=1)
    assert protected_state(path) == before


@pytest.mark.parametrize("route,encoding", [
    ("grouped", "scalar"), ("buffered", "scalar"), ("streamed", "singleton"),
])
@pytest.mark.parametrize("base,step", [
    (0, 1), (5e9, float(np.spacing(5e9))), (2**60 + 512, 256),
], ids=["control", "frequency", "counter"])
def test_translating_narrow_scan_preserves_bin_membership(
        tmp_path, monkeypatch, route, encoding, base, step):
    # In units of step the nominal pitch is 3. Equal bins meet at 4.5.
    # Rounding the outer edges at the absolute offset would move the
    # observation at 4 into the upper bin despite every input being exact.
    positions = [base + i * step for i in (0, 4, 6, 9)]
    points = [(0, x, z) for x, z in zip(positions, (1, 11, 21, 31), strict=True)]
    path = tmp_path / "narrow.db"
    run_id, guid = write_scan(path, points, encoding, live=False)
    before = protected_state(path)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS",
                        len(points) if route == "buffered" else 1)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        if encoding == "scalar":
            rows = dataset.conn.execute(f'SELECT +fast FROM "{dataset.table_name}" ORDER BY id')
            assert [row[0] for row in rows] == positions
        worker = make_worker(dataset, force_sql_heatmap=True, max_heatmap_grid_cells=2)
        run_worker(worker)
        assert worker.result.loaded_from_sql_heatmap
        assert worker.result.aggregated_heatmap_source == (route != "buffered")
        np.testing.assert_array_equal(worker.result.dataGrid, [[6, 26]])
    assert protected_state(path) == before


@pytest.mark.parametrize("encoding", ["singleton", "scalar"])
@pytest.mark.parametrize("bounded", [False, True], ids=["full", "bounded"])
@pytest.mark.parametrize("middle", [1023, 1024], ids=["rounded", "exact"])
def test_neighbouring_counter_at_bin_edge(tmp_path, monkeypatch, encoding, bounded, middle):
    # Rounding 1023 up to 1024 would silently move the middle observation
    # into the second bin. A measurement exactly on the edge is valid.
    base = 2**60
    points = [(0, base, 1), (0, base + middle, 3), (0, base + 2048, 9)]
    path = tmp_path / "counter.db"
    run_id, _ = write_scan(path, points, encoding, live=False)
    before = protected_state(path)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 1)
    dataset = load_by_id_read_only(run_id, str(path))
    with closing(dataset.conn):
        if encoding == "scalar":
            # Read the original SQLite integer without QCoDeS's NUMERIC
            # converter, which can itself round this one-tick distinction.
            recorded = dataset.conn.execute(
                f'SELECT CAST(fast AS INTEGER) FROM "{dataset.table_name}" WHERE id=2'
            ).fetchone()
            assert recorded == (base + middle,)
        worker = make_worker(dataset, force_sql_heatmap=bounded, max_heatmap_grid_cells=2)
        finished, errors = run_coordinate_worker(worker)
        if middle == 1023:
            assert finished == [False]
            assert len(errors) == 1 and "coordinate precision" in str(errors[0])
            assert worker.result is None
        else:
            assert finished == [True] and not errors
            assert worker.result.loaded_from_sql_heatmap == bounded
            assert worker.result.aggregated_heatmap_source == bounded
            positions = [base + 256, base + 1792] if bounded else [x for _, x, _ in points]
            np.testing.assert_array_equal(worker.result.axis_data["x"], positions)
            np.testing.assert_array_equal(worker.result.dataGrid, [[1, 6]] if bounded else [[1, 3, 9]])
    assert protected_state(path) == before

@pytest.mark.parametrize("route,encoding", [
    ("paged", "scalar"), ("grouped", "scalar"), ("streamed", "singleton"),
])
@pytest.mark.parametrize("full,expected", [
    ({"x": (100., -1.), "y": (1., -1.)}, {"x": (-1., 100.), "y": (-1., 1.)}),
    ({"x": (100., -1.)}, None),
    ({"x": (100., -1.), "y": (1., np.nan)}, None),
])
def test_grouped_crop_only_publishes_complete_source_extents(tmp_path, monkeypatch, route, encoding, full, expected):
    path = tmp_path / "extent.db"
    points = [(0, x, x) for x in range(6)]
    run_id, guid = write_scan(path, points, encoding, live=route == "paged")
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 2)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 1)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=True, heatmap_axis_ranges={"x": (4., 1.)},
                             heatmap_full_axis_ranges=full, max_heatmap_grid_cells=1, max_full_heatmap_points=1)
        run_worker(worker)
        result = worker.result
        assert result.heatmap_source_axis_ranges == expected
        np.testing.assert_array_equal(result.dataGrid, [[2.5]])
        assert result.heatmap_downsample_info["axis_ranges"] == {"x": (1., 4.)}
        assert result.heatmap_downsample_info["aggregated_source_row_count"] == 4
        assert result.heatmap_singleton_spans == (4., 1.)
    assert protected_state(path) == before


@pytest.mark.parametrize("route,encoding", [
    ("full", "scalar"), ("full", "full"), ("paged", "scalar"), ("grouped", "scalar"),
    ("buffered", "scalar"), ("buffered", "full"), ("streamed", "full"),
])
def test_recorded_invalid_bands_survive_reversal(tmp_path, monkeypatch, route, encoding):
    # x=2 is measured but invalid at every gate. y=4 is entirely invalid.
    # No position at x=3 was recorded. The read-back must not add one.
    xs = np.array([0, 1, 2, 4, 5])
    ys = np.array([1, 4, 7])
    expected = np.array([[1., 1., np.nan, 101., 101.], [np.nan] * 5, [7., 7., np.nan, 107., 107.]])
    y, x = np.meshgrid(ys, xs, indexing="ij")
    z = expected.copy()
    z[1] = np.inf
    x[2], z[2] = x[2, ::-1].copy(), z[2, ::-1].copy()
    path = tmp_path / "gap.db"
    run_id, guid = write_records(path, [(y.ravel(), x.ravel(), z.ravel())], encoding,
                                 live=route == "paged", shape=expected.shape)
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 3)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS",
                        3 if route in ("grouped", "streamed") else z.size)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, max_full_heatmap_points=z.size if route == "full" else 1,
                             max_heatmap_grid_cells=z.size)
        run_worker(worker)
        result = worker.result
        np.testing.assert_array_equal(result.axis_data["x"], xs)
        np.testing.assert_array_equal(result.axis_data["y"], ys)
        np.testing.assert_array_equal(np.asarray(result.dataGrid, float), expected)
        if route in ("paged", "grouped", "streamed"):
            assert result.aggregated_heatmap_source
            assert result.loaded_point_count == 8
            assert result.heatmap_full_resolution
            assert result.heatmap_downsample_info is None
        if route == "full":
            op = OperationCall("differentiate", partial(differentiate, "x"),
                               derivative_axis="x", cooperative=True)
            derivative = make_worker(dataset, operations=[op])
            run_worker(derivative)
            np.testing.assert_array_equal(derivative.axis_data["x"], xs)
            assert np.isnan(derivative.dataGrid[:, [1, 3]]).all()
    assert protected_state(path) == before


@pytest.mark.parametrize("route,encoding", [
    ("paged", "scalar"), ("grouped", "scalar"), ("buffered", "scalar"),
    ("streamed", "full"), ("buffered", "full"),
])
def test_invalid_only_grid_still_has_coordinates(tmp_path, monkeypatch, route, encoding):
    path = tmp_path / "empty.db"
    y, x = np.divmod(np.arange(8), 4)
    run_id, guid = write_records(path, [(y, x, np.full(y.size, np.nan))], encoding, live=route == "paged")
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 3)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 8 if route == "buffered" else 3)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, max_full_heatmap_points=1, max_heatmap_grid_cells=4)
        run_worker(worker)
        assert worker.result.heatmap_source_axis_ranges == {"x": (0, 3), "y": (0, 1)}
        assert worker.result.loaded_point_count == 0
        assert worker.result.dataGrid.shape == (1, 2)
        assert np.isnan(worker.result.dataGrid).all()
    assert protected_state(path) == before


@pytest.mark.parametrize("route,encoding", [
    ("paged", "scalar"), ("grouped", "scalar"), ("buffered", "scalar"),
    ("streamed", "full"), ("buffered", "full"),
])
@pytest.mark.parametrize("end,step", [(.01, 0), (.173, -1), (10., 1)])
def test_exact_and_neighbouring_midpoint_samples(tmp_path, monkeypatch, route, encoding, end, step):
    x = np.linspace(0., end, 7)
    x[3] = np.nextafter(end / 2, end * (step + 1) / 2)
    z = np.array([0, 0, 0, 120, 0, 0, 0])
    right = [Fraction(v) >= Fraction(end) / 2 for v in x]
    expected = [sum(z[np.equal(right, side)]) / right.count(side) for side in (False, True)]
    path = tmp_path / "ridge.db"
    run_id, guid = write_records(path, [(np.zeros_like(x), x, z)], encoding, live=route == "paged")
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", 3)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 7 if route == "buffered" else 3)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, max_full_heatmap_points=6, max_heatmap_grid_cells=2)
        run_worker(worker)
        np.testing.assert_array_equal(worker.result.dataGrid, [expected])
        np.testing.assert_array_max_ulp(worker.result.axis_data["x"], [5 * end / 24, 19 * end / 24], maxulp=1)
    assert protected_state(path) == before


@pytest.mark.parametrize("low,high", [
    (0., .01), (0., 10.), (-.615, .7), (-7e-320, 2e-320),
    (1_700_000_000., 1_700_000_000.001), (2**60, 2**60 + 2**20),
])
def test_interior_edges_and_adjacent_floats_against_rational_intervals(low, high):
    n, k = 33, 14
    pitch = (Fraction(high) - Fraction(low)) / (n - 1)
    left = Fraction(low) - pitch / 2
    width = n * pitch / k
    edges = [float(left + i * width) for i in range(1, k)]
    probes = np.concatenate([np.nextafter(edges, -np.inf), edges, np.nextafter(edges, np.inf)])
    expected = [(Fraction(v) - left) // width for v in probes]
    bins = spatial_axis_bins(low, high, n, k)
    np.testing.assert_array_equal(bins.indices(probes), expected)
    np.testing.assert_array_equal(bins.centres, [float(left + (2 * i + 1) * width / 2) for i in range(k)])


def test_large_axis_construction_checks_for_interruption():
    calls = 0

    def interrupt():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        spatial_axis_bins(-.01, .02, 1_000_000, 250_000, check_cancelled=interrupt)


@pytest.mark.skipif(_SEED is None, reason="extended spatial checks")
@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("size,width", [(249_999, 1001), (249_999, 501), (250_000, 501), (250_001, 501)])
def test_interrupted_raster_overview_at_buffer_limit(tmp_path, monkeypatch, size, width, live):
    y, x = np.divmod(np.arange(size, dtype=np.int32), width)
    path = tmp_path / "prefix.db"
    default = width == 1001
    options = {} if default else {"max_full_heatmap_points": 180_000, "max_heatmap_grid_cells": 62_500}
    run_id, guid = write_records(path, [(y, x, 1000 * y + x)], "full", live=live,
                                 shape=(2100, width) if default else None)
    before = protected_state(path)
    with _reader(path, run_id, guid, "trusted-array" if live else "buffered", monkeypatch) as dataset:
        worker = make_worker(dataset, **options)
        run_worker(worker)
        result = worker.result
        assert result.loaded_from_sql_heatmap
        assert result.aggregated_heatmap_source == (size > 250_000)
        assert result.heatmap_source_axis_ranges == {"x": (0, width - 1), "y": (0, (size - 1) // width)}
    assert protected_state(path) == before


@pytest.mark.skipif(_SEED is None, reason="extended spatial checks")
def test_default_limit_central_ridge(tmp_path):
    x = np.linspace(0., .07, 2001)
    x[1000] = .035
    y = np.arange(1001, dtype=np.int16)
    z = np.zeros(x.size, dtype=np.int16)
    z[1000] = 120
    path = tmp_path / "ridge.db"
    record = np.repeat(y, x.size), np.tile(x, y.size), np.tile(z, y.size)
    run_id, _ = write_records(path, [record], "full", live=False)
    before = protected_state(path)
    dataset = load_by_id_read_only(run_id, str(path))
    with closing(dataset.conn):
        worker = make_worker(dataset)
        run_worker(worker)
        half_step = Fraction(x[-1]) / 4000
        indices = [(Fraction(v) + half_step) * 706 // (Fraction(x[-1]) + 2 * half_step) for v in x]
        expected = np.zeros((353, 706))
        expected[:, indices[1000]] = 120 / indices.count(indices[1000])
        np.testing.assert_array_equal(worker.result.dataGrid, expected)
    assert protected_state(path) == before


@pytest.mark.parametrize("route", ["paged", "grouped"])
def test_spatial_axis_beyond_sql_expression_budget(tmp_path, monkeypatch, route):
    # More boundaries than can fit a bound SQL tree. Repeated groups span
    # trusted pages. Cancelling large signals must still replay exactly.
    n, k = 2051, 1026
    x = np.linspace(0., .07, n)
    x[n // 2] = .035
    z = np.zeros(n)
    z[n // 2] = 120
    x = np.r_[x, .035, .035]
    z = np.r_[z, 1e18, -1e18]
    path = tmp_path / "wide.db"
    run_id, guid = write_records(path, [(np.zeros_like(x), x, z)], "scalar", live=route == "paged")
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "AGGREGATE_ROWS", n + 1)
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 500)
    with _reader(path, run_id, guid, route, monkeypatch) as dataset:
        worker = make_worker(dataset, max_full_heatmap_points=1, max_heatmap_grid_cells=k)
        run_worker(worker)
        h = Fraction(.07) / (2 * (n - 1))
        members = [(Fraction(v) + h) * k // (Fraction(.07) + 2 * h) for v in x]
        expected = np.zeros((1, k))
        expected[0, k // 2] = 120 / members.count(k // 2)
        np.testing.assert_array_equal(worker.result.dataGrid, expected)
    assert protected_state(path) == before
