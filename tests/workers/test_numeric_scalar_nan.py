"""Numeric NaN is stored as text by QCoDeS on scalar SQLite paths."""

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)

from qplot.datahandling.readonly import load_by_id_read_only
from qplot.tools.volume_worker import VolumeLoader
from tests.support.workers.worker_array_heatmaps import heatmap_dataset, make_worker


@pytest.mark.parametrize("limit", [8, 2_000_000])
def test_array_with_missing_slow_coordinate(tmp_path, limit):
    records = [(y, np.arange(3., 6.), np.arange(3.) + 10*i)
               for i, y in enumerate([0., np.nan, 2.])]
    with heatmap_dataset(tmp_path, shaped=False, records=records) as dataset:
        worker = make_worker(dataset, max_full_heatmap_points=limit)
        errors = []
        worker.emitter.errorOccurred.connect(errors.append)
        worker.run()
        assert not errors
        np.testing.assert_array_equal(worker.dataGrid, [[0, 1, 2], [20, 21, 22]])


@pytest.mark.parametrize("missing", ["signal", "y"])
def test_missing_numeric_scalar_leaves_one_hole_in_plane(tmp_path, missing):
    path = tmp_path / "volume.db"
    initialise_or_create_database_at(str(path), journal_mode="WAL")
    experiment = load_or_create_experiment("3D", "synthetic")
    try:
        measurement = Measurement(exp=experiment)
        for name in ("d", "y", "x"):
            measurement.register_custom_parameter(name)
        measurement.register_custom_parameter("signal", setpoints=("d", "y", "x"))
        with measurement.run(write_in_background=False) as saver:
            for d, y, x in np.ndindex(2, 2, 2):
                row = dict(d=d, y=y + .5, x=x, signal=100*d + 10*y + x)
                if (d, y, x) == (0, 1, 1):
                    row[missing] = np.nan
                saver.add_result(*row.items())
            run_id = saver.dataset.run_id
        saver.dataset.conn.close()
    finally:
        experiment.conn.close()

    dataset = load_by_id_read_only(run_id, str(path))
    try:
        params = {q.name: q for q in dataset.get_parameters()}
        worker = VolumeLoader(dataset.cache, params["signal"], params, dict(x="x", y="y"))
        errors = []
        worker.emitter.errorOccurred.connect(errors.append)
        worker.run()
        assert not errors
        try:
            np.testing.assert_array_equal(np.asarray(worker.dataGrid, float), [[0., 1.], [10., np.nan]])
        finally:
            worker.volume.directory.cleanup()
    finally:
        dataset.conn.close()
