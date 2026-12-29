"""Bound work on exact, growing array coordinates without merging positions."""

import numpy as np
import pytest

from qplot.tools import worker as worker_module
from qplot.tools.plot_processing import PlotProcessor
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


def test_exact_coordinate_validation_work_is_linear(tmp_path, monkeypatch):
    records = [
        (0., 2**60 + np.arange(i * 16, (i + 1) * 16, dtype=np.int64) * 4096, np.arange(16.))
        for i in range(24)
    ]
    checked = []
    original = PlotProcessor.checked_coordinates

    def count(processor, values, name):
        if name == "fast":
            checked.append(values.size)
        return original(processor, values, name)

    monkeypatch.setattr(PlotProcessor, "checked_coordinates", count)
    with heatmap_dataset(tmp_path, planned_shape=(100, 32768), records=records) as dataset:
        worker = make_worker(dataset)
        run_worker(worker)
        np.testing.assert_array_equal(worker.dataGrid.ravel(), np.tile(np.arange(16.), 24))
    # Allow a per-record check and two full grid passes. Rescanning the
    # accumulated prefix on every record exceeds this bound by a wide margin.
    assert 0 < sum(checked) <= 3 * 384


@pytest.mark.parametrize("cap", [1, 32])
def test_reject_rounding_in_later_record_even_if_axis_is_saturated(tmp_path, monkeypatch, cap):
    records = [
        (0., np.array([0., float(2**60)]), np.arange(2.)),
        (1., np.array([2**60 + 1, 2**60 + 4096], dtype=np.int64), np.arange(2.)),
    ]
    monkeypatch.setattr(worker_module, "MAX_ARRAY_HEATMAP_AXIS_VALUES", cap)
    with heatmap_dataset(tmp_path, planned_shape=(100, 32768), records=records) as dataset:
        worker = make_worker(dataset)
        errors = []
        worker.emitter.errorOccurred.connect(errors.append)
        worker.run()
        assert len(errors) == 1 and "coordinate precision" in str(errors[0])
