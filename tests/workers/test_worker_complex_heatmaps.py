"""Real QCoDeS heatmaps must not silently discard complex components."""

import hashlib

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)

import qplot.tools.worker as worker_module
from qplot.datahandling.qcodes_cache import update_cache_parameter_data
from qplot.datahandling.readonly import load_by_id_read_only
from tests._plot_worker import make_plot_worker
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


def _run_worker(worker):
    finished, errors = [], []
    worker.emitter.finished.connect(finished.append)
    worker.emitter.errorOccurred.connect(errors.append)
    worker.run()
    return finished, errors


def _bare_worker():
    worker = make_plot_worker()
    worker.axes_dict = {"x": "fast", "y": "slow"}
    worker.param = type(
        "Param",
        (),
        {"name": "signal", "type": "numeric", "depends_on_": ("slow", "fast")},
    )()
    worker.param_dict = {
        name: type("Param", (), {"name": name, "type": "numeric"})()
        for name in ("slow", "fast")
    }
    return worker


@pytest.mark.parametrize("mode", ["phase", "magnitude"])
@pytest.mark.parametrize("shaped", [False, True])
@pytest.mark.parametrize("path", ["cache", "buffered", "streamed"])
@pytest.mark.parametrize("reduced", [False, True], ids=["repeated", "spatial"])
def test_complex_heatmap_projects_the_finite_cell_mean(
    tmp_path, monkeypatch, mode, shaped, path, reduced,
):
    # Identical grouping by repeated coordinates or by spatial reduction.
    # The first pair straddles the phase wrap, the second has unequal norms.
    values = np.array([
        [-10 + 1j, -10 - 1j, 1, -3],
        [-10 + 1j, -10 - 1j, 1, -3],
        [1j, 2j, complex(1, np.inf), np.nan],
        [3j, np.nan, np.nan, np.nan],
    ])
    coords = np.arange(4) if reduced else np.repeat([0, 1], 2)
    records = [(y, coords, row) for y, row in zip(coords, values, strict=True)]
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 2 if path == "streamed" else 100)
    with heatmap_dataset(tmp_path, records=records, shaped=shaped, planned_shape=(4, 4)) as dataset:
        use_cache = path == "cache" and reduced
        if use_cache:
            initial = make_worker(dataset)
            run_worker(initial)
            assert update_cache_parameter_data(
                dataset.cache, "signal", initial.updated_read_status,
                initial.updated_write_status, initial.cache_data,
            )
        worker = make_worker(dataset, complex_mode=mode, force_sql_heatmap=path != "cache",
                             max_heatmap_grid_cells=4, max_full_heatmap_points=8 if reduced else 16,
                             read_data=not use_cache)
        run_worker(worker)
        assert worker.loaded_from_sql_heatmap == (path != "cache")
        assert worker.aggregated_heatmap_source == (path == "streamed")
        expected = [[180, 180], [90, np.nan]] if mode == "phase" else [[10, 1], [2, np.nan]]
        np.testing.assert_allclose(worker.dataGrid, expected)
        np.testing.assert_array_equal(worker.complex_samples.values, values[np.isfinite(values)])


@pytest.mark.parametrize("buffer", [2, 100])
def test_zoomed_complex_cursor_excludes_offscreen_singleton_samples(tmp_path, monkeypatch, buffer):
    records = [(y, [x], [1j]) for x, y in ((0, 0), (0, 1), (.25, 5), (0, 10), (0, 11))]
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", buffer)
    with heatmap_dataset(tmp_path, records=records, shaped=False) as dataset:
        worker = make_worker(dataset, force_sql_heatmap=True, max_heatmap_grid_cells=3,
                             heatmap_axis_ranges={"x": (-.1, .1), "y": (0, 11)})
        run_worker(worker)
        assert worker.dataGrid.shape == (3, 1)
        assert np.isnan(worker.dataGrid[1, 0])
        assert worker.complex_samples.cell_index(0, 1) is None
        assert worker.complex_samples.cell_index(0, 0) is not None


@pytest.mark.parametrize("buffer", [2, 100])
def test_complex_cursor_uses_physical_bin_thresholds(tmp_path, monkeypatch, buffer):
    # Invalid readings still locate the outer positions. The two finite
    # readings straddle the exact midpoint by a single representable step.
    hi = .027
    edge = hi / 2
    x = np.array([0., .002, np.nextafter(edge, 0.), edge, .02, .022, hi])
    z = np.array([np.nan, np.nan, 3j, 11j, np.nan, np.nan, np.nan])
    monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", buffer)
    with heatmap_dataset(tmp_path, shaped=False, records=[(0, x, z)]) as dataset:
        worker = make_worker(dataset, max_full_heatmap_points=6, max_heatmap_grid_cells=2)
        run_worker(worker)
        result = worker.result
        np.testing.assert_array_equal(result.dataGrid, [[3., 11.]])
        assert result.complex_samples.cell_index(0, 0) == 0
        assert result.complex_samples.cell_index(1, 0) == 1


@pytest.mark.parametrize("complex_axis", ["fast", "slow"])
def test_arrays_from_values_rejects_the_named_complex_coordinate(complex_axis):
    worker = _bare_worker()
    coordinates = {
        "fast": np.array([1 + 10j, 2 + 20j, 3 + 30j]),
        "slow": np.array([4 + 40j, 5 + 50j, 6 + 60j]),
    }
    coordinates["slow" if complex_axis == "fast" else "fast"] = np.arange(3)

    with pytest.raises(ValueError, match=complex_axis):
        worker.processing.heatmap_samples(
            coordinates["fast"],
            coordinates["slow"],
            np.arange(3),
        )


@pytest.mark.parametrize("complex_axis", ["fast", "slow"])
def test_shaped_loader_rejects_the_named_complex_coordinate(complex_axis):
    worker = _bare_worker()
    slow = np.broadcast_to(np.arange(2)[:, None], (2, 3)).copy()
    fast = np.broadcast_to(np.arange(3), (2, 3)).copy()
    if complex_axis == "slow":
        slow = slow + 10j * (slow + 1)
    else:
        fast = fast + 10j * (fast + 1)

    with pytest.raises(ValueError, match=complex_axis):
        worker.processing.for_shaped_2d(
            {"slow": slow, "fast": fast},
            np.arange(6).reshape(2, 3),
        )


@pytest.mark.parametrize("mode", ["magnitude", "phase", "real", "imag"])
@pytest.mark.parametrize("shaped", [False, True], ids=["unshaped", "shaped"])
@pytest.mark.parametrize("complex_values", [False, True], ids=["real", "complex"])
@pytest.mark.parametrize("force_sql", [False, True], ids=["cache", "bounded-sql"])
def test_real_qcodes_heatmap_preserves_real_values_and_projects_complex(
    tmp_path, shaped, complex_values, force_sql, mode,
):
    path = tmp_path / "heatmap.db"
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    experiment = load_or_create_experiment("heatmap", sample_name="test")
    measurement = Measurement(exp=experiment)
    measurement.register_custom_parameter("x")
    measurement.register_custom_parameter("y")
    measurement.register_custom_parameter(
        "signal", setpoints=("y", "x"),
        paramtype="complex" if complex_values else "numeric",
    )
    if shaped:
        measurement.set_shapes({"signal": (2, 3)})

    with measurement.run() as datasaver:
        for y in range(2):
            for x in range(3):
                value = x + 10 * y
                if complex_values:
                    value += 1j * (100 + x + 10 * y)
                datasaver.add_result(("x", x), ("y", y), ("signal", value))
        run_id = datasaver.dataset.run_id

    before = hashlib.sha256(path.read_bytes()).digest()
    dataset = load_by_id_read_only(run_id, str(path))
    try:
        params = {param.name: param for param in dataset.get_parameters()}
        worker = worker_module.loader(
            dataset.cache, params["signal"], params,
            {"x": "x", "y": "y"},
            force_sql_heatmap=force_sql, complex_mode=mode,
        )
        finished, errors = _run_worker(worker)

        if not force_sql and not complex_values:
            assert worker.cache_data["signal"]["signal"].shape == (
                (2, 3) if shaped else (6,)
            )

        assert finished == [True]
        assert errors == []
        np.testing.assert_array_equal(worker.axis_data["x"], [0, 1, 2])
        np.testing.assert_array_equal(worker.axis_data["y"], [0, 1])
        expected = np.array([[0, 1, 2], [10, 11, 12]])
        if complex_values:
            recorded = expected + 1j * (100 + expected)
            samples = worker.complex_samples
            np.testing.assert_array_equal(samples.values, recorded.ravel())
            np.testing.assert_array_equal(samples.coordinates[0], [0, 1, 2, 0, 1, 2])
            np.testing.assert_array_equal(samples.coordinates[1], [0, 0, 0, 1, 1, 1])
            assert samples.mode == mode
            expected = {
                "magnitude": np.abs(recorded),
                "phase": np.angle(recorded, deg=True),
                "real": recorded.real,
                "imag": recorded.imag,
            }[mode]
        np.testing.assert_allclose(worker.dataGrid, expected)
    finally:
        dataset.conn.close()

    assert hashlib.sha256(path.read_bytes()).digest() == before
    assert not path.with_name(path.name + "-journal").exists()
    assert not path.with_name(path.name + "-wal").exists()


@pytest.mark.parametrize("complex_axis", ["fast", "slow"])
@pytest.mark.parametrize("shaped", [False, True], ids=["unshaped", "shaped"])
@pytest.mark.parametrize("force_sql", [False, True], ids=["cache", "bounded-sql"])
def test_complex_scalar_heatmap_coordinates_are_rejected_without_publication(
    tmp_path, monkeypatch, complex_axis, shaped, force_sql,
):
    path = tmp_path / f"complex_{complex_axis}.db"
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    experiment = load_or_create_experiment("coordinates", sample_name="test")
    measurement = Measurement(exp=experiment)
    measurement.register_custom_parameter(
        "slow",
        paramtype="complex" if complex_axis == "slow" else "numeric",
    )
    measurement.register_custom_parameter(
        "fast",
        paramtype="complex" if complex_axis == "fast" else "numeric",
    )
    measurement.register_custom_parameter(
        "signal",
        setpoints=("slow", "fast"),
        paramtype="numeric",
    )
    if shaped:
        measurement.set_shapes({"signal": (2, 3)})

    with measurement.run() as datasaver:
        for slow_index in range(2):
            for fast_index in range(3):
                slow = slow_index + (10j * (slow_index + 1) if complex_axis == "slow" else 0)
                fast = fast_index + 1 + (10j * (fast_index + 1) if complex_axis == "fast" else 0)
                datasaver.add_result(
                    ("slow", slow),
                    ("fast", fast),
                    ("signal", slow_index * 10 + fast_index),
                )
        run_id = datasaver.dataset.run_id

    before = hashlib.sha256(path.read_bytes()).digest()
    dataset = load_by_id_read_only(run_id, str(path))
    try:
        params = {param.name: param for param in dataset.get_parameters()}
        worker = worker_module.loader(
            dataset.cache,
            params["signal"],
            params,
            {"x": "fast", "y": "slow"},
            force_sql_heatmap=force_sql,
        )
        if force_sql:
            monkeypatch.setattr(worker_module, "MAX_SQL_HEATMAP_SOURCE_ROWS", 1)
            monkeypatch.setattr(
                worker,
                "_heatmap_spatial_summary",
                lambda *args: pytest.fail(
                    "SQLite aggregation ran before complex-coordinate validation"
                ),
            )
        finished, errors = _run_worker(worker)

        assert finished == [False]
        assert len(errors) == 1
        assert "complex" in str(errors[0]).lower()
        assert "coordinate" in str(errors[0]).lower()
        assert complex_axis in str(errors[0])
        assert not hasattr(worker, "dataGrid")
    finally:
        dataset.conn.close()

    assert hashlib.sha256(path.read_bytes()).digest() == before
    assert not path.with_name(path.name + "-journal").exists()
    assert not path.with_name(path.name + "-wal").exists()
