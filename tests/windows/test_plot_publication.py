"""Publication ownership, exact snapshots and conditional shared-cache rollback."""

from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np
import pytest

from qplot.datahandling.qcodes_cache import (
    set_cache_parameter_synchronized,
    snapshot_cache_parameter_publication_state,
)
from qplot.windows._plot_publication import (
    DisplaySync,
    PlotPublicationOwner,
    PlotSnapshot,
    PublicationOutcome,
)
from qplot.windows._volume_publication import VolumePublication


@dataclass(frozen=True, eq=False)
class SampleSnapshot(PlotSnapshot):
    cut_metadata: tuple[str, ...]


@pytest.fixture
def publication():
    cache = SimpleNamespace(
        _dataset=SimpleNamespace(_completed=False), _read_status={"signal": 1},
        _write_status={"signal": 1}, _data={"signal": object(), "other": object()},
        _qplot_synchronized_parameters=set(),
    )
    state = {"axis_data": np.array([2**63 + 1], dtype=np.uint64), "last_ds_len": 1,
             "cut_metadata": ("accepted",)}
    owner = PlotPublicationOwner()
    worker = object()
    record = owner.begin(worker, state, cache=cache, parameter_name="signal", snapshot=SampleSnapshot)
    return owner, worker, record, state, cache


def publish(owner, worker, state, cache):
    state.update(axis_data=np.array([99.]), dataGrid=np.array([[99.]]), last_ds_len=2,
                 cut_metadata=("pending",))
    cache._data["signal"] = object()
    cache._read_status["signal"] = 2
    cache._write_status["signal"] = 2
    cache._dataset._completed = True
    cache._qplot_synchronized_parameters.add("signal")
    owner.record_cache(worker)


@pytest.fixture
def after_committed_display(publication):
    owner, worker, first, state, cache = publication
    first.prepare_display(SimpleNamespace(dataset_completed=True, loaded_from_sql_heatmap=True))
    assert owner.commit(first, worker)
    worker = object()
    record = owner.begin(worker, state, cache=cache, parameter_name="signal", snapshot=SampleSnapshot)
    assert owner.display is DisplaySync.DIRECT_SQL
    return owner, worker, record, state, cache


def test_source_rollback_restores_exact_fields_and_only_owned_cache_slots(after_committed_display):
    owner, worker, record, state, cache = after_committed_display
    prior = dict(state)
    prior_data = cache._data["signal"]
    unrelated = cache._data["other"]
    publish(owner, worker, state, cache)
    assert owner.rollback(worker, worker, state)
    assert owner.display is DisplaySync.DIRECT_SQL
    assert state["axis_data"] is prior["axis_data"]
    assert state["axis_data"][0] == 2**63 + 1
    assert "dataGrid" not in state
    assert state["cut_metadata"] == ("accepted",)
    assert cache._data["signal"] is prior_data
    assert cache._data["other"] is unrelated
    assert cache._read_status == {"signal": 1}
    assert cache._write_status == {"signal": 1}
    assert not cache._dataset._completed
    assert not cache._qplot_synchronized_parameters
    assert record.outcome is PublicationOutcome.ROLLED_BACK
    assert owner.current is None
    assert not owner.rollback(worker, worker, state)


def test_snapshot_distinguishes_none_from_absence_without_copying_buffers():
    grid = np.array([[2**63 + 1]], dtype=np.uint64)
    state = {"dataGrid": grid, "complex_samples": None}
    accepted = PlotSnapshot.capture(state)
    candidate = {"dataGrid": np.zeros((1, 1)), "axis_data": {}, "complex_samples": object()}
    accepted.install(candidate)
    assert candidate["dataGrid"] is grid
    assert candidate["complex_samples"] is None
    assert "axis_data" not in candidate


def test_rollback_preserves_a_newer_shared_cache_write(publication):
    owner, worker, record, state, cache = publication
    prior_axis = state["axis_data"]
    publish(owner, worker, state, cache)
    newer_data = cache._data["signal"] = object()
    cache._read_status["signal"] = 3
    # Final bookkeeping after a nested callback must not adopt its cache write.
    owner.record_cache(worker)
    assert owner.rollback(worker, worker, state)
    assert state["axis_data"] is prior_axis
    assert cache._data["signal"] is newer_data
    assert cache._read_status["signal"] == 3
    assert cache._dataset._completed
    assert record.outcome is PublicationOutcome.ROLLED_BACK


def test_render_failure_keeps_valid_cache_and_restores_retryable_plot(after_committed_display):
    owner, worker, record, state, cache = after_committed_display
    prior_axis = state["axis_data"]
    publish(owner, worker, state, cache)
    loaded = cache._data["signal"]
    assert owner.render_failed(worker, worker, state)
    assert state["axis_data"] is prior_axis
    assert "dataGrid" not in state
    assert owner.display is DisplaySync.PENDING
    assert cache._data["signal"] is loaded
    assert cache._dataset._completed
    assert cache._qplot_synchronized_parameters == {"signal"}
    assert record.outcome is PublicationOutcome.RENDER_FAILED
    assert not owner.commit(record, worker)


@pytest.mark.parametrize("operation", ["commit", "rollback", "render_failed", "discard"])
def test_old_finalisation_cannot_change_a_nested_newer_publication(publication, operation):
    owner, worker, record, state, cache = publication
    publish(owner, worker, state, cache)
    newer = object()
    replacement = owner.begin(newer, state, cache=cache, parameter_name="signal")
    publish(owner, newer, state, cache)
    newest_axis = state["axis_data"]
    newest_cache = cache._data["signal"]
    if operation == "commit":
        assert not owner.commit(record, newer)
    elif operation == "discard":
        owner.discard(worker)
    else:
        assert not getattr(owner, operation)(worker, newer, state)
    assert owner.current is replacement
    assert state["axis_data"] is newest_axis
    assert cache._data["signal"] is newest_cache
    assert record.outcome is PublicationOutcome.DISCARDED


def test_commit_is_terminal_and_cannot_be_repeated_or_rolled_back(publication):
    owner, worker, record, state, cache = publication
    publish(owner, worker, state, cache)
    accepted = state["axis_data"]
    assert owner.commit(record, worker)
    assert record.outcome is PublicationOutcome.COMMITTED
    assert not owner.commit(record, worker)
    assert not owner.rollback(worker, worker, state)
    assert not owner.render_failed(worker, worker, state)
    assert state["axis_data"] is accepted


def test_replacement_job_without_publication_prevents_old_rollback(publication):
    owner, worker, record, state, cache = publication
    publish(owner, worker, state, cache)
    current = state["axis_data"]
    assert not owner.rollback(worker, object(), state)
    assert state["axis_data"] is current
    assert record.outcome is PublicationOutcome.DISCARDED


def test_replacement_restores_accepted_plot_without_reverting_shared_cache(publication):
    owner, worker, record, state, cache = publication
    accepted = state["axis_data"]
    publish(owner, worker, state, cache)
    valid = snapshot_cache_parameter_publication_state(cache, "signal")
    owner.supersede(state)
    assert owner.current is None
    assert record.outcome is PublicationOutcome.DISCARDED
    assert state["axis_data"] is accepted
    assert state["cut_metadata"] == ("accepted",)
    assert snapshot_cache_parameter_publication_state(cache, "signal") == valid


def test_staged_volume_tracks_nested_publication_outcomes(publication):
    owner, worker, record, state, cache = publication
    planes = VolumePublication()
    original = SimpleNamespace(generation=record.generation)
    planes.stage(record, original)
    assert planes.rendering is original and planes.accepted is None
    assert owner.commit(record, worker)

    def stage():
        candidate = owner.begin(object(), state, cache=cache, parameter_name="signal")
        plane = SimpleNamespace(generation=candidate.generation)
        planes.stage(candidate, plane)
        assert planes.rendering is plane and planes.accepted is original
        return candidate

    # Another publication may start before any observer reads the first commit.
    skipped = stage()
    assert owner.rollback(skipped.worker, skipped.worker, state)
    assert planes.rendering is planes.accepted is original
    stale = stage()
    latest = stage()
    assert not owner.commit(stale, latest.worker)
    assert planes.rendering.generation == latest.generation
    assert planes.accepted is original
    assert owner.render_failed(latest.worker, latest.worker, state)
    assert planes.accepted is planes.rendering is None


@pytest.mark.parametrize("completed,sql,before,after,expected", [
    (True, False, True, True, DisplaySync.CACHE),
    (True, False, True, False, DisplaySync.PENDING),
    (True, False, False, True, DisplaySync.PENDING),
    (True, True, False, False, DisplaySync.DIRECT_SQL),
    (False, True, True, True, DisplaySync.PENDING),
    (None, False, True, True, DisplaySync.PENDING),
])
def test_terminal_display_needs_a_commit_and_matching_cache_at_both_boundaries(
    publication, completed, sql, before, after, expected,
):
    owner, worker, record, _, cache = publication
    set_cache_parameter_synchronized(cache, "signal", before)
    record.prepare_display(SimpleNamespace(dataset_completed=completed, loaded_from_sql_heatmap=sql))
    set_cache_parameter_synchronized(cache, "signal", after)
    assert owner.display is DisplaySync.PENDING
    assert owner.commit(record, worker)
    assert owner.committed(record)
    assert owner.display is expected


def test_nested_commit_supersedes_previous_display_and_its_notification(publication):
    owner, worker, first, state, cache = publication
    first.prepare_display(SimpleNamespace(dataset_completed=True, loaded_from_sql_heatmap=True))
    assert owner.commit(first, worker)
    assert owner.committed(first)
    newer = object()
    replacement = owner.begin(newer, state, cache=cache, parameter_name="signal")
    assert not owner.committed(first)
    assert owner.commit(replacement, newer)
    assert owner.committed(replacement)
    assert owner.display is DisplaySync.PENDING
