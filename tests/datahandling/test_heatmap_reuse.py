"""A completed exact grid is reusable only after revalidating its source."""

import sqlite3
from contextlib import closing
from fractions import Fraction

import numpy as np
import pytest

from qplot.datahandling import trusted_plot
from qplot.datahandling.trusted_live import TrustedQueryResult
from qplot.datahandling.trusted_live_service import TrustedLiveReadService
from qplot.datahandling.trusted_live_supervisor import TrustedLiveReaderSupervisor
from tests.support.datahandling.trusted_plot import make_run, protected_state, work


@pytest.mark.parametrize("offset,room", [(0, True), (.5, True), (2**60, True), (0, False)])
def test_averaged_grid_obeys_cache_budget_and_revalidates(tmp_path, monkeypatch, offset, room):
    path = tmp_path / "readings.db"
    _, guid, table = make_run(path)
    readings = np.random.default_rng(3).poisson(40, (12, 12, 3))
    with closing(sqlite3.connect(path)) as writer, writer:
        writer.execute(f'DELETE FROM "{table}"')
        writer.executemany(f'INSERT INTO "{table}" (x, y, z) VALUES (?, ?, ?)',
                           ((x, y, int(readings[x, y, i]) + offset)
                            for x, y, i in np.ndindex(readings.shape)))
    if not room:
        # Enough for all axes and pointer slots, but not their exact scalars.
        monkeypatch.setattr(trusted_plot, "PLOT_CACHE_BYTES", 2048)
    before = protected_state(path)
    queries = []
    wait = TrustedLiveReaderSupervisor.wait

    def observe(supervisor, job, **kwargs):
        result = wait(supervisor, job, **kwargs)
        queries.append(result.columns[:2] if isinstance(result, TrustedQueryResult) else ())
        return result

    monkeypatch.setattr(TrustedLiveReaderSupervisor, "wait", observe)
    with closing(TrustedLiveReadService(path)) as service:
        dataset = service.submit_plot_dataset(guid).wait()
        first = work(dataset, limit=50)
        assert ("gx", "gy") in queries
        queries.clear()
        second = work(dataset, limit=50)
        if room:
            assert len(queries) == 1  # One metadata and MAX(id) validation batch.
        else:
            assert ("gx", "gy") in queries
        np.testing.assert_array_equal(first.dataGrid, second.dataGrid)
        for x, y in np.ndindex((12, 12)):
            expected = Fraction(offset) + Fraction(int(readings[x, y].sum()), 3)
            error = abs(Fraction(second.dataGrid[x, y]) - expected)
            assert error < Fraction(1, 10**13)
    assert protected_state(path) == before
