"""Scalar parameter trees retain their samples and budgets across batch boundaries."""

from contextlib import closing, contextmanager

import numpy as np
import pytest
from qcodes.dataset import (
    Measurement,
    initialise_or_create_database_at,
    load_or_create_experiment,
)
from qcodes.dataset.sqlite.database import connect

from qplot.datahandling.LoadFromDB import load_param_data_from_db
from qplot.datahandling.parameter_data import (
    get_parameter_data_for_one_paramtree,
    parameter_data_for_export,
)
from qplot.datahandling.readonly import load_by_id_read_only
from tests.support.datahandling.trusted_plot import protected_state


@contextmanager
def _measurement(tmp_path, rows, *, shape=None):
    path = tmp_path / "numeric.db"
    initialise_or_create_database_at(str(path), journal_mode="DELETE")
    with closing(connect(str(path))) as writer:
        experiment = load_or_create_experiment("Scalar sweep", "test", conn=writer)
        measurement = Measurement(exp=experiment)
        measurement.register_custom_parameter("x")
        measurement.register_custom_parameter("basis", setpoints=("x",))
        measurement.register_custom_parameter("signal", setpoints=("x",), basis=("basis",))
        if shape:
            measurement.set_shapes({"signal": shape})
        with measurement.run(write_in_background=False, in_memory_cache=False) as saver:
            saver.dataset.add_results(rows)
            run_id = saver.run_id
    before = protected_state(path)
    dataset = load_by_id_read_only(run_id, str(path))
    with closing(dataset.conn):
        yield dataset
    assert protected_state(path) == before


def test_numeric_decode_batches_work_and_keeps_missing_bases_on_retry(tmp_path):
    size = 8193
    rows = [
        {"signal": i / 4, "x": i, "basis": -i if i % 2 else None}
        for i in range(size)
    ]
    rows.insert(1024, {"x": 0, "basis": 1})  # Unrelated acquisition.
    with _measurement(tmp_path, rows) as dataset:
        checks = 0

        def check():
            nonlocal checks
            checks += 1

        def cancel():
            check()
            if checks == 12:
                raise InterruptedError("cancelled scalar decode")

        args = dataset.conn, dataset.table_name, dataset.description, "signal"
        limit = 3 * size * 8
        with pytest.raises(InterruptedError, match="scalar decode"):
            get_parameter_data_for_one_paramtree(*args, check_cancelled=cancel, max_decode_bytes=limit)
        with pytest.raises(ValueError, match="decoding budget"):
            get_parameter_data_for_one_paramtree(*args, max_decode_bytes=limit - 1)
        checks = 0
        decoded, count = get_parameter_data_for_one_paramtree(
            *args, check_cancelled=check, max_decode_bytes=limit,
        )
        assert count == size
        assert size // 1024 <= checks < size // 16
        checks = 0
        exported = parameter_data_for_export(dataset, "signal", check_cancelled=check)
        assert size // 1024 <= checks < size // 16
        x = np.arange(size, dtype=np.float64)
        expected = {"signal": x / 4, "x": x, "basis": np.where(x % 2, -x, np.nan)}
        for data in (decoded, exported):
            assert list(data) == list(expected)
            for name, values in expected.items():
                np.testing.assert_array_equal(data[name], values, strict=True)


def test_late_exact_integer_promotes_whole_column_before_allocation(tmp_path):
    size = 2051
    rows = [{"signal": i, "x": i, "basis": i / 2} for i in range(size)]
    rows[0]["x"] = 0.25
    rows[-1]["x"] = 2**53 + 1
    with _measurement(tmp_path, rows) as dataset:
        args = dataset.conn, dataset.table_name, dataset.description, "signal"
        budget = size * (8 + 128 + 8)
        with pytest.raises(ValueError, match="decoding budget"):
            get_parameter_data_for_one_paramtree(*args, max_decode_bytes=budget - 1)
        data, count = get_parameter_data_for_one_paramtree(*args, max_decode_bytes=budget)
        assert count == size
        assert data["x"].dtype == object
        assert data["x"].tolist() == [row["x"] for row in rows]


@pytest.mark.parametrize("shape", [None, (2, 3)])
def test_numeric_batch_accounts_for_exact_integer_cache_promotion(tmp_path, shape):
    readings = [2**60 + 1, -(2**60 + 3), 0.25, 1]
    rows = [{"signal": value, "x": i, "basis": i / 2} for i, value in enumerate(readings)]
    with _measurement(tmp_path, rows, shape=shape) as dataset:
        args = dataset.conn, dataset.table_name, dataset.description, "signal"
        empty = {"signal": {name: np.array([]) for name in rows[0]}}
        read, written, cache = load_param_data_from_db(*args, {}, {}, empty, end=2)
        prior = cache["signal"]["signal"]
        assert prior.dtype == np.int64
        # The two ordinary columns cost 8 bytes each. The retained integers
        # plus a fractional value require object storage, including padding.
        budget = (6 if shape else 4) * (128 + 8 + 8)
        with pytest.raises(ValueError, match="decoding budget"):
            load_param_data_from_db(*args, written, read, cache, max_decode_bytes=budget - 1)
        updated, _, merged = load_param_data_from_db(
            *args, written, read, cache, max_decode_bytes=budget,
        )
        assert prior.ravel()[:2].tolist() == readings[:2]
        assert read == {"signal": 2} and updated == {"signal": 4}
        assert merged["signal"]["signal"].ravel()[:4].tolist() == readings
        assert parameter_data_for_export(dataset, "signal")["signal"].tolist() == readings
