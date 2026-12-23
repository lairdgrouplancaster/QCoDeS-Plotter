"""The main window's selected run and the invariants its operations keep."""

from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from qplot.windows._run_selection import (
    PREVIOUS_DATASET_CLEANUP,
    SELECTED_DATASET_CLEANUP,
    RunSelection,
    RunSelectionSnapshot,
)

pytestmark = pytest.mark.pure


def _key(guid):
    return SimpleNamespace(guid=guid)


class _Closer:
    """Record each offered dataset with what the selection held at that time."""

    def __init__(self):
        self.calls = []
        self.selection = None

    def __call__(self, dataset, *, context):
        selection = self.selection
        self.calls.append((dataset, context, selection.dataset, selection.dataset_key))
        return dataset is not None


def _selection():
    closer = _Closer()
    selection = RunSelection(closer)
    closer.selection = selection
    return selection, closer


def _state(selection):
    return (selection.run_id, selection.guid, selection.dataset, selection.dataset_key)


def test_a_new_selection_is_empty_and_its_fields_are_read_only():
    selection, closer = _selection()

    assert _state(selection) == (None, None, None, None)
    assert selection.generation == 0
    for name in ("run_id", "guid", "dataset", "dataset_key", "generation", "fence"):
        with pytest.raises(AttributeError):
            setattr(selection, name, None)
    with pytest.raises(AttributeError):
        selection.extra = 1
    assert closer.calls == []


def test_selecting_a_run_releases_the_previous_dataset_after_detaching_it():
    selection, closer = _selection()
    dataset, key = object(), _key("guid-a")
    selection.select_run(1, "guid-a")
    selection.attach_dataset(dataset, key)

    selection.select_run(2, 7)

    assert _state(selection) == (2, "7", None, None)
    assert closer.calls[-1] == (dataset, SELECTED_DATASET_CLEANUP, None, None)


def test_entering_a_run_id_forgets_the_guid_and_releases_the_dataset():
    selection, closer = _selection()
    dataset = object()
    selection.select_run(1, "guid-a")
    selection.attach_dataset(dataset, _key("guid-a"))

    selection.enter_run_id(5)

    assert _state(selection) == (5, None, None, None)
    assert closer.calls[-1] == (dataset, SELECTED_DATASET_CLEANUP, None, None)
    selection.enter_run_id(None)
    assert _state(selection) == (None, None, None, None)
    assert closer.calls[-1] == (None, SELECTED_DATASET_CLEANUP, None, None)


def test_clearing_releases_the_dataset_and_forgets_the_run():
    selection, closer = _selection()
    dataset = object()
    selection.select_run(3, "guid-c")
    selection.attach_dataset(dataset, _key("guid-c"))

    selection.clear()

    assert _state(selection) == (None, None, None, None)
    assert closer.calls[-1] == (dataset, SELECTED_DATASET_CLEANUP, None, None)


@pytest.mark.parametrize("action", ["typed", "replacement"])
def test_selection_during_cleanup_wins_over_the_earlier_target(action):
    previous = object()

    def close(dataset, *, context):
        if dataset is previous:
            selection.select_run(3, "nested")

    selection = RunSelection(close)
    selection.select_run(1, "previous")
    selection.attach_dataset(previous, _key("previous"))
    if action == "typed":
        selection.enter_run_id(2)
    else:
        selection.release_replaced_dataset()
    assert _state(selection) == (3, "nested", None, None)


def test_attaching_adopts_the_key_guid_and_closes_only_a_different_previous_dataset():
    selection, closer = _selection()
    first, second = object(), object()
    first_key, second_key = _key("guid-a"), _key("guid-b")
    selection.enter_run_id(4)

    selection.attach_dataset(first, first_key)
    assert _state(selection) == (4, "guid-a", first, first_key)
    assert closer.calls == [(None, SELECTED_DATASET_CLEANUP, None, None),
                            (None, PREVIOUS_DATASET_CLEANUP, first, first_key)]

    selection.attach_dataset(first, second_key)
    assert _state(selection) == (4, "guid-b", first, second_key)
    assert len(closer.calls) == 2

    selection.attach_dataset(second, second_key)
    assert _state(selection) == (4, "guid-b", second, second_key)
    assert closer.calls[-1] == (first, PREVIOUS_DATASET_CLEANUP, second, second_key)


def test_rebinding_requires_the_same_dataset_and_key():
    selection, _closer = _selection()
    dataset, key, bound = object(), _key("guid-a"), _key("guid-a")
    selection.attach_dataset(dataset, key)

    assert not selection.rebind_dataset_key(object(), key, bound)
    assert not selection.rebind_dataset_key(dataset, _key("guid-other"), bound)
    assert selection.dataset_key is key
    assert selection.rebind_dataset_key(dataset, key, bound)
    assert selection.dataset_key is bound
    assert selection.dataset is dataset


def test_releasing_the_dataset_keeps_the_run_and_returns_the_closing_result():
    selection, closer = _selection()
    dataset = object()
    selection.select_run(1, "guid-a")
    selection.attach_dataset(dataset, _key("guid-a"))

    assert selection.release_dataset() is True
    assert _state(selection) == (1, "guid-a", None, None)
    assert closer.calls[-1] == (dataset, SELECTED_DATASET_CLEANUP, None, None)
    assert selection.release_dataset() is False


def test_detaching_only_affects_the_selected_dataset_and_never_closes_it():
    selection, closer = _selection()
    dataset, key = object(), _key("guid-a")
    selection.select_run(1, "guid-a")
    selection.attach_dataset(dataset, key)
    calls = len(closer.calls)

    assert not selection.detach_dataset(object())
    assert _state(selection) == (1, "guid-a", dataset, key)
    assert selection.detach_dataset(dataset)
    assert _state(selection) == (1, "guid-a", None, None)
    assert len(closer.calls) == calls


def test_forgetting_the_run_identity_keeps_a_staged_dataset():
    selection, closer = _selection()
    dataset, key = object(), _key("guid-a")
    selection.select_run(1, "guid-a")
    selection.attach_dataset(dataset, key)
    calls = len(closer.calls)

    selection.forget_run_identity()

    assert _state(selection) == (None, None, dataset, key)
    assert len(closer.calls) == calls


def test_a_replaced_dataset_is_released_with_the_run_id_but_keeps_the_guid():
    selection, closer = _selection()
    dataset = object()
    selection.select_run(1, "guid-a")
    selection.attach_dataset(dataset, _key("guid-a"))

    selection.release_replaced_dataset()

    assert _state(selection) == (None, "guid-a", None, None)
    assert closer.calls[-1] == (dataset, SELECTED_DATASET_CLEANUP, None, None)


def test_detaching_without_a_selected_dataset_keeps_a_typed_run_id():
    selection, closer = _selection()
    selection.enter_run_id(2)
    calls = len(closer.calls)

    assert selection.detach_dataset(None)
    assert _state(selection) == (2, None, None, None)
    assert len(closer.calls) == calls


def test_a_snapshot_restores_verbatim_without_closing_or_reviving_staged_publications():
    selection, closer = _selection()
    dataset, key = object(), _key("guid-a")
    selection.select_run(1, "guid-a")
    selection.attach_dataset(dataset, key)
    snapshot = selection.snapshot()
    assert snapshot == RunSelectionSnapshot(1, "guid-a", dataset, key)
    with pytest.raises(FrozenInstanceError):
        snapshot.run_id = 2

    selection.forget_run_identity()
    staged = selection.generation
    calls = len(closer.calls)
    selection.restore(snapshot)

    assert _state(selection) == (1, "guid-a", dataset, key)
    assert not selection.is_current(staged)
    assert len(closer.calls) == calls


def test_every_target_transition_invalidates_earlier_publications():
    selection, _closer = _selection()
    for change in (
        lambda: selection.select_run(1, "guid-a"),
        lambda: selection.enter_run_id(2),
        selection.clear,
        selection.invalidate_publication,
    ):
        token = selection.generation
        assert change() == selection.generation
        assert not selection.is_current(token)
        assert selection.is_current(selection.generation)
