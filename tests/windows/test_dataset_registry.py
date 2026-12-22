from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QTimer

from qplot.windows._dataset_handle import DatasetHandle, DatasetKey
from qplot.windows._dataset_registry import (
    ActiveDatasetChanged,
    DatasetRegistry,
    retained_database_instances,
)
from qplot.windows._run_selection import RunSelection


def owner(**kwargs):
    selection = RunSelection(lambda ds, *, context: registry.close_unowned(ds, context=context))
    registry = DatasetRegistry(selection, **kwargs)
    return selection, registry


def dataset():
    closed = []
    return SimpleNamespace(conn=SimpleNamespace(close=lambda: closed.append(True))), closed


def test_protection_retains_distinct_main_and_sidecar_observations_through_grace(tmp_path, qapplication):
    key = DatasetKey(str(tmp_path / "plot.db"), "guid", (1, 1), sidecar_identities=frozenset({(1, 2)}))
    first, closed = dataset()
    handle = DatasetHandle(first, database_identity=(1, 3), sidecar_identities=frozenset({(1, 4)}))
    observations = retained_database_instances({key: handle})
    _, registry = owner()
    registry.retain(key, first)
    registry.release(key, lambda: 60)
    assert registry.protected_database_instances() == observations[:1]
    assert registry.evict(key)
    assert registry.protected_database_instances() == ()
    assert closed == [True]
    assert isinstance(observations, tuple)
    assert [(instance.identity, instance.sidecar_identities) for instance in observations] == [
        ((1, 1), {(1, 2)}), ((1, 3), {(1, 4)}),
    ]


def test_eviction_observes_selection_restored_after_release(tmp_path, qapplication):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    timer = QTimer()
    selected, registry = owner(timer_factory=lambda: timer)
    registry.retain(key, first)
    selected.attach_dataset(first, key)
    snapshot = selected.snapshot()
    selected.clear()
    registry.release(key, lambda: 60)
    selected.restore(snapshot)
    timer.timeout.emit()

    assert not registry
    assert not closed
    selected.clear()
    assert closed == [True]


def test_retain_cancels_delayed_eviction(tmp_path, qapplication):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    timer = QTimer()
    _, registry = owner(timer_factory=lambda: timer)
    handle = registry.retain(key, first)
    registry.release(key, lambda: 60)
    registry.retain(key, first)
    assert handle.users == 1
    assert not timer.isActive()
    registry.close_all()
    assert closed == [True]


def test_stale_discard_closes_even_selected_dataset(tmp_path, qapplication):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    selection, registry = owner()
    selection.attach_dataset(first, key)
    registry.retain(key, first)
    registry.release(key, lambda: 60)
    assert registry.lookup(key, current=False) is None
    assert selection.dataset is None
    assert not registry
    assert closed == [True]


def test_stale_discard_never_removes_a_dataset_a_plot_still_uses(tmp_path):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    _, registry = owner()
    handle = registry.retain(key, first)
    with pytest.raises(ActiveDatasetChanged):
        registry.lookup(key, current=False)
    assert registry[key] is handle
    assert not handle.closed
    assert not closed


def test_temporary_action_cannot_close_retained_plot_dataset(tmp_path):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    _, registry = owner()
    registry.retain(key, first)

    assert not registry.close_unowned(first, context="action cleanup")
    assert not closed
    registry.release(key, lambda: 0)
    assert closed == [True]


def test_old_timer_cannot_evict_a_new_grace_period(tmp_path, qapplication):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    old_timer = QTimer()
    timers = iter((old_timer, QTimer()))
    _, registry = owner(timer_factory=lambda: next(timers))
    registry.retain(key, first)
    registry.release(key, lambda: 60)
    registry.retain(key, first)
    registry.release(key, lambda: 60)
    old_timer.timeout.emit()
    assert not closed
    assert registry.holds(first)
    registry.close_all()


def test_remaining_plot_user_does_not_read_eviction_preferences(tmp_path):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    _, registry = owner()
    handle = registry.retain(key, first)
    registry.retain(key, first)

    def unexpected_preference_read():
        raise AssertionError("The dataset is still retained")

    registry.release(key, unexpected_preference_read)
    assert handle.users == 1
    assert not closed
    registry.close_all()


@pytest.mark.parametrize("commit", [True, False])
def test_selection_released_during_first_plot_setup(tmp_path, commit):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    selection, registry = owner()
    selection.attach_dataset(first, key)
    try:
        with registry.constructing(key, first) as visible:
            assert key not in registry
            assert visible[key].dataset is first
            selection.clear()
            assert not closed
            if not commit:
                raise ValueError("setup failed")
    except ValueError:
        assert not commit
    if commit:
        assert not closed
        assert registry[key].users == 1
        registry.release(key, lambda: 0)
    assert not registry
    assert closed == [True]


@pytest.mark.parametrize("commit", [True, False])
def test_timer_expiring_during_construction_waits_for_its_outcome(tmp_path, qapplication, commit):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    timer = QTimer()
    _, registry = owner(timer_factory=lambda: timer)
    registry.retain(key, first)
    registry.release(key, lambda: 60)
    try:
        with registry.constructing(key, first):
            timer.timeout.emit()
            assert not closed
            if not commit:
                raise ValueError("setup failed")
    except ValueError:
        assert not commit
    if commit:
        assert not closed
        registry.release(key, lambda: 0)
    assert closed == [True]


def test_shutdown_during_construction_cannot_republish_the_handle(tmp_path):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    _, registry = owner()
    registry.retain(key, first)
    with pytest.raises(RuntimeError, match="during plot construction"):
        with registry.constructing(key, first):
            registry.close_all()
            assert not closed
    assert not registry and closed == [True]


def test_timer_setup_failure_still_releases_the_unused_dataset(tmp_path):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")

    def broken_timer():
        raise RuntimeError("no timer")

    _, registry = owner(timer_factory=broken_timer)
    registry.retain(key, first)
    registry.release(key, lambda: 60)
    assert not registry and closed == [True]

def test_old_plot_cannot_see_a_later_handle_for_an_equal_key(tmp_path):
    first, closed = dataset()
    second, _ = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    _, registry = owner()
    with registry.constructing(key, first) as visible:
        assert visible[key].dataset is first
    registry.release(key, lambda: 0)
    registry.retain(key, second)
    assert closed == [True]
    assert key not in visible
    assert registry[key].dataset is second
    registry.close_all()


def test_nested_last_release_owns_its_grace_period(tmp_path, qapplication):
    first, closed = dataset()
    key = DatasetKey(str(tmp_path / "source.db"), "run")
    timer = QTimer()
    _, registry = owner(timer_factory=lambda: timer)
    registry.retain(key, first)

    def grace():
        registry.retain(key, first)
        registry.release(key, lambda: 60)
        return 0

    registry.release(key, grace)
    assert timer.isActive()
    assert not closed
    timer.timeout.emit()
    assert closed == [True]
