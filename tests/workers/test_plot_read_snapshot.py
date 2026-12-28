"""A plot may share a protected copy, never a source lock or a later refresh."""

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)

from qplot.datahandling import readonly
from qplot.tools import worker as worker_module
from tests.support.datahandling.trusted_plot import protected_state
from tests.support.workers.measurement_routes import (
    assert_grid,
    reference,
    scan,
    write_scan,
)
from tests.support.workers.worker_array_heatmaps import make_worker, run_worker


def _track_copies(monkeypatch, *, fail_cleanup=False):
    directories = []

    class Directory(tempfile.TemporaryDirectory):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            directories.append(Path(self.name))

        def cleanup(self):
            super().cleanup()
            if fail_cleanup:
                raise OSError("plot snapshot cleanup failed")

    monkeypatch.setattr(readonly, "tempfile", SimpleNamespace(TemporaryDirectory=Directory))
    return directories


@pytest.mark.parametrize("encoding,live,limit", [
    ("scalar", False, 24), ("scalar", True, 24), ("row", False, 24),
    ("scalar", False, 1), ("row", False, 1),
])
def test_one_copy_per_acquisition_and_none_retained_for_next_load(
    tmp_path, monkeypatch, encoding, live, limit,
):
    path = tmp_path / "scan.db"
    points = scan()
    expected = reference(points)
    run_id, _ = write_scan(path, points, encoding, live=live)
    before = protected_state(path)
    dataset = readonly.load_by_id_read_only(run_id, path)
    with closing(dataset.conn):
        directories = _track_copies(monkeypatch)
        for load in (1, 2):
            worker = make_worker(dataset, max_full_heatmap_points=limit)
            run_worker(worker)
            assert worker.result.loaded_from_sql_heatmap == (limit == 1)
            assert_grid(encoding, worker.result.axis_data, worker.result.dataGrid, expected)
            assert len(directories) == load
            assert all(not directory.exists() for directory in directories)
    assert protected_state(path) == before


@pytest.mark.parametrize("sidecar,copies", [("-journal", 3), ("-wal", 1)])
def test_empty_sidecar_respects_the_snapshot_recovery_policy(tmp_path, monkeypatch, sidecar, copies):
    path = tmp_path / "sidecar.db"
    points = scan()
    run_id, _ = write_scan(path, points, "scalar", live=sidecar == "-wal")
    # Complete the synthetic fixture before the first protected observation.
    with Path(str(path) + sidecar).open("xb"):
        pass
    before = protected_state(path)
    dataset = readonly.load_by_id_read_only(run_id, path)
    with closing(dataset.conn):
        directories = _track_copies(monkeypatch)
        worker = make_worker(dataset)
        run_worker(worker)
        assert_grid("scalar", worker.result.axis_data, worker.result.dataGrid, reference(points))
        assert len(directories) == copies
        assert all(not directory.exists() for directory in directories)
    assert protected_state(path) == before


@pytest.mark.parametrize("fault", ["cancel", "replacement", "cleanup"])
def test_failure_releases_the_snapshot_without_publishing(
    tmp_path, monkeypatch, fault,
):
    path = tmp_path / "scan.db"
    run_id, _ = write_scan(path, scan(), "scalar", live=False)
    before = protected_state(path)
    dataset = readonly.load_by_id_read_only(run_id, path)
    with closing(dataset.conn):
        worker = make_worker(dataset)
        directories = _track_copies(monkeypatch, fail_cleanup=fault == "cleanup")
        prep = worker_module.load_param_data_from_db_prep
        connections = []

        def after_completion(*args, connection):
            result = prep(*args, connection=connection)
            connections.append(connection)
            if fault == "cancel":
                worker.cancel()
            elif fault == "replacement":
                monkeypatch.setattr(worker_module, "cache_database_path", lambda cache: tmp_path / "other.db")
            return result

        monkeypatch.setattr(worker_module, "load_param_data_from_db_prep", after_completion)
        finished, errors = [], []
        worker.emitter.finished.connect(finished.append)
        worker.emitter.errorOccurred.connect(errors.append)
        worker.run()
        assert finished == [False] and worker.result is None
        assert len(directories) == 1 and not directories[0].exists()
        with pytest.raises((sqlite3.ProgrammingError, RuntimeError)):
            connections[0].cursor()
        if fault == "cancel":
            assert errors == []
        elif fault == "replacement":
            assert worker.database_replaced and isinstance(errors[0], readonly.DatabaseInstanceChangedError)
        else:
            assert str(errors[0]) == "plot snapshot cleanup failed"
    assert protected_state(path) == before


def test_new_commit_between_count_and_acquisition_recaptures_the_source(tmp_path, monkeypatch):
    path = tmp_path / "growing.db"
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    experiment = load_or_create_experiment("growing", sample_name="synthetic")
    with closing(experiment.conn):
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("slow")
        measurement.register_custom_parameter("fast")
        measurement.register_custom_parameter("signal", setpoints=("slow", "fast"))
        with measurement.run(write_in_background=False) as writer:
            writer.add_result(("slow", 0), ("fast", 0), ("signal", 10))
            writer.flush_data_to_database()
            dataset = readonly.load_by_id_read_only(writer.dataset.run_id, path)
            with closing(dataset.conn):
                directories = _track_copies(monkeypatch)
                cache_state = worker_module.snapshot_cache_parameter_state
                after_write = []

                def append_then_acquire(*args):
                    writer.add_result(("slow", 0), ("fast", 1), ("signal", 20))
                    writer.flush_data_to_database()
                    after_write.append(protected_state(path))
                    return cache_state(*args)

                monkeypatch.setattr(worker_module, "snapshot_cache_parameter_state", append_then_acquire)
                worker = make_worker(dataset)
                run_worker(worker)
                np.testing.assert_array_equal(worker.result.dataGrid, [[10, 20]])
                assert len(directories) == 2
                assert all(not directory.exists() for directory in directories)
                assert after_write == [protected_state(path)]
