"""Completed spectra in opposite-order bands retain scientific grid order."""

from contextlib import closing

import numpy as np
import pytest

from qplot.datahandling import _trusted_result_layout, trusted_heatmap
from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.trusted_derived_rendering import render_trusted_derived_payload
from qplot.datahandling.trusted_live_queries import TrustedMetadataQueryAdapter
from qplot.datahandling.trusted_live_service import TrustedLiveReadService
from qplot.datahandling.trusted_query_types import TrustedSourceRevisionNamespace
from qplot.datahandling.trusted_work_scheduler import TrustedWorkKind
from qplot.tools.heatmap_geometry import bounded_grid_shape
from tests.support.datahandling.qcodes_measurement_layouts import (
    _load_basic_runs,
    _ReadOnlySqliteExecutor,
)
from tests.support.datahandling.trusted_plot import protected_state
from tests.support.workers.measurement_routes import write_scan
from tests.support.workers.worker_array_heatmaps import make_worker, run_worker


def _observe(path, points):
    run, _ = write_scan(path, points, "scalar", live=False)
    before = protected_state(path)
    with closing(_ReadOnlySqliteExecutor(path)) as executor:
        adapter = TrustedMetadataQueryAdapter(executor, path)
        _load_basic_runs(adapter)
        namespace = TrustedSourceRevisionNamespace(b"banded-grid")
        for _ in range(32):
            start = len(executor.queries)
            observation = adapter.derived_source_observation(
                run, database_instance=database_instance(path), namespace=namespace,
            )
            reads = executor.queries[start:]
            assert any("AS result_watermark" in query.sql for query in reads)
            if not observation.progressive_layout_pending:
                assert observation.sample_rows
                break
            assert not observation.sample_rows
            assert not any("WITH extent(last_id)" in query.sql for query in reads)
        else:
            pytest.fail("Banded verification did not finish")
        for query in executor.queries:
            if "CROSS JOIN" in query.sql:
                start, stop = query.bindings[:2]
                assert 0 < stop - start <= 262_144
    assert protected_state(path) == before
    return observation


@pytest.mark.parametrize("width,sign", [(7, -1), (4097, 1)])
def test_banded_thumbnails_match_monotone_reference(tmp_path, width, sign):
    # The large case starts its second band beyond the first metadata page.
    def points(bands):
        values = [sign * (i * width + j) for i in bands for j in range(width)]
        return [(y, x, 3 * x + y) for y in (7, 5, 3) for x in values]

    reference = _observe(tmp_path / "ordered.db", points(range(3)))
    actual = _observe(tmp_path / "banded.db", points(reversed(range(3))))
    assert dict(actual.run_fields)["read_setpoint_count"] == 9 * width
    layout, = actual.validated_2d_layouts
    assert layout.shape == (3, 3 * width)
    assert layout.band_size == width
    for kind in (TrustedWorkKind.THUMBNAIL, TrustedWorkKind.PREVIEW):
        expected = render_trusted_derived_payload(reference, kind)
        result = render_trusted_derived_payload(actual, kind)
        assert result["status"] == "ok"
        assert dict(result["images"][0])["bytes"] == dict(expected["images"][0])["bytes"]


@pytest.mark.parametrize("defect", ["overlap", "duplicate", "different-vector", "gate", "gap"])
def test_inconclusive_bands_do_not_claim_exact_counts(tmp_path, defect):
    points = [(y, x, x - y) for y in (1, 2, 3) for x in [*range(10, 20), *range(10)]]
    if defect == "overlap":
        points[19] = (1, 11, 1)
    elif defect == "duplicate":
        points[16] = points[15]
    elif defect == "different-vector":
        points[32] = (2, 2.5, 1)
    elif defect == "gate":
        points[36] = (3, 6, 1)
    else:
        del points[33]
    observation = _observe(tmp_path / "bad.db", points)
    assert dict(observation.run_fields).get("read_setpoint_count") is None
    assert not observation.validated_2d_layouts


@pytest.mark.parametrize("defect", [None, "gate", "frequency"])
def test_banded_pages_validate_interiors_after_the_gate_is_known(tmp_path, monkeypatch, defect):
    monkeypatch.setattr(_trusted_result_layout, "_BANDED_LAYOUT_PAGE_ROWS", 11)
    points = [(y, x, x - y) for y in range(3) for x in [*range(30, 60), *range(30)]]
    if defect:
        y, x, z = points[79]
        points[79] = (y + (defect == "gate"), x + (defect == "frequency"), z)
    observation = _observe(tmp_path / "paged.db", points)
    expected = None if defect else len(points)
    assert dict(observation.run_fields).get("read_setpoint_count") == expected
    assert bool(observation.validated_2d_layouts) == (defect is None)


def test_known_gate_axis_is_preserved_when_frequency_cardinality_saturates(tmp_path, monkeypatch):
    for x, y in [(16, 262145), (262145, 16)]:
        bins = bounded_grid_shape(x, y, max_cells=250000, exact=(x == 16, y == 16))
        assert bins == ((16, 15625) if x == 16 else (15625, 16))
    path = tmp_path / "gate.db"
    points = [(gate, freq, gate) for gate in range(16) for freq in range(100)]
    _, guid = write_scan(path, points, "scalar", live=True)
    before = protected_state(path)
    monkeypatch.setattr(trusted_heatmap, "MAX_AXIS_VALUES", 32)
    with closing(TrustedLiveReadService(path)) as service:
        worker = make_worker(
            service.submit_plot_dataset(guid).wait(), force_sql_heatmap=True,
            max_full_heatmap_points=1, max_heatmap_grid_cells=400,
        )
        run_worker(worker)
        result = worker.result
        np.testing.assert_array_equal(result.axis_data["y"], np.arange(16))
        np.testing.assert_allclose(result.dataGrid, np.broadcast_to(np.arange(16)[:, None], (16, 25)))
    assert protected_state(path) == before
