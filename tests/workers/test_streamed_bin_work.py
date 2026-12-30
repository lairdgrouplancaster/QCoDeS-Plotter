"""Streaming spatial means must only revisit bins touched by each record."""

from fractions import Fraction

import numpy as np
import pytest

from qplot.tools import finite_means, worker
from tests.support.workers.measurement_routes import assert_counter_mean
from tests.support.workers.worker_array_heatmaps import (
    heatmap_dataset,
    make_worker,
    run_worker,
)


def test_streamed_records_promote_each_mixed_bin_only_once(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "MAX_SQL_HEATMAP_SOURCE_ROWS", 16)
    initialisations = 0

    def count_fraction(*args):
        nonlocal initialisations
        if args:
            initialisations += 1
        return Fraction(*args)

    monkeypatch.setattr(finite_means, "Fraction", count_fraction)
    # Each sweep mixes signs in every pair of adjacent fast-axis samples.
    # A new sweep must not reinitialise the totals of previous rows.
    fast = np.arange(32, dtype=float)
    records = [(i, fast, np.tile([-1., 2. + i], 16)) for i in range(16)]
    with heatmap_dataset(tmp_path, records=records, planned_shape=(16, 32)) as dataset:
        loader = make_worker(dataset, max_full_heatmap_points=100, max_heatmap_grid_cells=128)
        run_worker(loader)
        assert loader.aggregated_heatmap_source
        expected = np.repeat((np.arange(8) + .75)[:, None], 16, axis=1)
        np.testing.assert_array_equal(loader.dataGrid, expected)
        assert initialisations <= expected.size


def test_repeated_targets_with_mixed_precision_and_overflow_only_access_current_bins():
    class Totals(dict):
        def __iter__(self):
            if not allow_all:
                raise AssertionError("A single record iterated over all promoted bins")
            return super().__iter__()

    allow_all = False
    means = finite_means.FiniteBinMeans((7,))
    means.exact = Totals()
    base = 2**51
    chunks = [
        ([0, 2, 3], np.array([base, 1, 1])),
        ([4, 4, 0, 2, 1], np.array([1e16, 1., base + .5, 2., 1e308])),
        ([5], np.array([2**63 + 1], dtype=np.uint64)),
        ([3, 0, 2, 1, 4, 1, 3], np.array([1e308, base + .5, 3., 1., -1e16, -1e308, 1e308])),
        ([2], np.array([4.])),
    ]
    samples = [[] for _ in range(7)]
    for targets, values in chunks:
        means.add((np.array(targets),), values)
        for target, value in zip(targets, values.tolist(), strict=True):
            samples[target].append(Fraction(value))
    allow_all = True
    assert set(means.exact) == {0, 1, 3, 4, 5}
    assert means.begin_exact_replay()
    allow_all = False
    for targets, values in chunks:
        means.replay((np.array(targets),), values)
    allow_all = True
    np.testing.assert_array_equal(means.counts, [len(group) for group in samples])
    expected = [float(sum(group) / len(group)) if group else np.nan for group in samples]
    grid = means.means()
    np.testing.assert_array_equal(grid.astype(float), expected)
    for key in (0, 3, 5):
        assert_counter_mean(grid[key], samples[key])


@pytest.mark.parametrize("phase", ["add", "replay"])
def test_many_promoted_targets_check_cancellation_within_chunk(monkeypatch, phase):
    count = 0

    def check():
        if count:
            raise InterruptedError("cancelled")

    means = finite_means.FiniteBinMeans((4096,), check)
    indices = (np.arange(4096),)
    values = np.full(4096, 1e308)
    if phase == "replay":
        means.add(indices, values)
        assert means.begin_exact_replay()

    def count_fraction(value):
        nonlocal count
        count += 1
        return Fraction(value)

    monkeypatch.setattr(finite_means, "Fraction" if phase == "add" else "sample_fraction", count_fraction)
    with pytest.raises(InterruptedError, match="cancelled"):
        getattr(means, phase)(indices, values)
    assert 0 < count <= 1024
