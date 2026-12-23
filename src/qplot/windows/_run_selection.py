"""The main window's selected run: its identity, dataset and publication fence.

The selection names one run by run ID and GUID and may hold that run's opened
dataset under its dataset key. Only this owner assigns those fields; every
change goes through an operation named for what the caller means. Whether a
released dataset is closed remains the window's policy, supplied once as the
closing callable.

Invariants kept by every operation:

* The dataset and its key are set and cleared together.
* Attaching a dataset makes the selected GUID the key's GUID.
* Selecting a run, entering a run ID or clearing the selection releases the
  dataset, so a held dataset never belongs to an earlier selection.
* A released dataset is detached before it is offered for closing, so the
  closing policy never sees it as still selected.
* A change of target invalidates earlier publications before any callback.
  Restoring a snapshot never restores an old publication token.

Losing the dataset is not losing the run. ``detach_dataset`` drops a dataset
whose handle is discarded, for example when its SQLite sidecars changed, and
keeps the run ID and GUID: the run is still the one the window shows, and run
actions reload it from the current source.

Two operations deliberately leave the selection partly cleared, preserving
their callers' behaviour: ``forget_run_identity`` keeps the dataset while a
staged database view is published or rolled back, and
``release_replaced_dataset`` clears the run ID but keeps the GUID while a
replaced database's consumers are released; the replacement reload then clears
the selection.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from ._fenced_work import WorkFence

if TYPE_CHECKING:
    from collections.abc import Sequence

    from qcodes.dataset.descriptions.param_spec import ParamSpec

    from qplot.datahandling.file_identity import DatabaseInstance

    from ._dataset_handle import DatasetKey


# Bound repair when a Qt setter resumes after publishing another selection.
MAX_SELECTION_RESTORE_ATTEMPTS = 4


def measurement_number(text: str, *, count: int | None = None) -> int | None:
    """Parse the Measurement field. None means all, a number is one-based.

    Malformed text raises ValueError. IndexError carries the rejected number.
    Check the upper bound only once the caller knows its full parameter list.
    """
    text = text.strip()
    if text in ("", "*"):
        return None
    number = int(text)
    if number < 1 or (count is not None and number > count):
        raise IndexError(number)
    return number


class RunDataset(Protocol):
    """The common selection surface of snapshot and broker datasets."""

    @property
    def guid(self) -> str: ...

    @property
    def run_id(self) -> int: ...

    def get_parameters(self) -> Sequence[ParamSpec]: ...


class CloseDataset(Protocol):
    """The window's policy for a dataset the selection no longer holds."""

    def __call__(self, dataset: object, *, context: str) -> object: ...


SELECTED_DATASET_CLEANUP = "Selected dataset cleanup failed"
PREVIOUS_DATASET_CLEANUP = "Previous selected dataset cleanup failed"


@dataclass(frozen=True, slots=True)
class RunTableSelection:
    """Qt's current row may differ from its selected rows and the typed run."""

    current: str | None
    selected: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RunSelectionSnapshot:
    """A selection captured for verbatim restoration."""

    run_id: int | None = None
    guid: str | None = None
    dataset: RunDataset | None = None
    dataset_key: DatasetKey | None = None


class RunSelection:
    """Own the selected run and fence its asynchronous publication."""

    __slots__ = ("_close_dataset", "_dataset", "_dataset_key", "_fence", "_guid", "_run_id", "_target_generation")

    def __init__(self, close_dataset: CloseDataset) -> None:
        self._close_dataset = close_dataset
        self._run_id: int | None = None
        self._guid: str | None = None
        self._dataset: RunDataset | None = None
        self._dataset_key: DatasetKey | None = None
        self._fence = WorkFence()
        self._target_generation = self._fence.generation

    @property
    def run_id(self) -> int | None:
        return self._run_id

    @property
    def guid(self) -> str | None:
        return self._guid

    @property
    def dataset(self) -> RunDataset | None:
        return self._dataset

    @property
    def dataset_key(self) -> DatasetKey | None:
        return self._dataset_key

    def protected_database_instances(self) -> tuple[DatabaseInstance, ...]:
        return () if self._dataset_key is None else (self._dataset_key.database_instance,)

    @property
    def generation(self) -> int:
        return self._fence.generation

    def is_current(self, generation: int) -> bool:
        return self._fence.current(generation)

    @property
    def target_generation(self) -> int:
        """Lifetime of a selected target across updates to its metadata."""
        return self._target_generation

    def invalidate_publication(self) -> int:
        """Fence queued work without changing the selected run or its dataset."""
        self._target_generation = self._fence.advance()
        return self._target_generation

    def _target(self, run_id: int | None, guid: str | None) -> int:
        # Cleanup can synchronously select another row. Never write the old
        # target afterwards or return a newer selection's generation.
        same_run = guid is not None and (run_id, guid) == (self._run_id, self._guid)
        generation = self._fence.advance() if same_run else self.invalidate_publication()
        self._run_id = run_id
        self._guid = guid
        self.release_dataset()
        return generation

    def select_run(self, run_id: int | None, guid: object) -> int:
        """Select one run row and release the previous run's dataset."""
        return self._target(run_id, str(guid))

    def enter_run_id(self, run_id: int | None) -> int:
        """Target a typed run ID, whose GUID is not yet known."""
        return self._target(run_id, None)

    def clear(self) -> int:
        """Select nothing and release the dataset."""
        return self._target(None, None)

    def attach_dataset(self, dataset: RunDataset, dataset_key: DatasetKey) -> None:
        """Hold the selected run's opened dataset and adopt its key's GUID."""
        if self._guid != dataset_key.guid:
            self.invalidate_publication()
        previous = self._dataset
        self._dataset = dataset
        self._dataset_key = dataset_key
        self._guid = dataset_key.guid
        if previous is not dataset:
            self._close_dataset(previous, context=PREVIOUS_DATASET_CLEANUP)

    def rebind_dataset_key(
        self,
        dataset: object,
        previous: DatasetKey,
        bound: DatasetKey,
    ) -> bool:
        """Replace the key with its source-bound form if both still match."""
        if self._dataset is not dataset or self._dataset_key != previous:
            return False
        self._dataset_key = bound
        return True

    def release_dataset(self) -> object:
        """Detach the dataset and offer it for closing."""
        previous = self._detach()
        return self._close_dataset(previous, context=SELECTED_DATASET_CLEANUP)

    def detach_dataset(self, dataset: object | None) -> bool:
        """Detach ``dataset`` without closing it if it is the selected one.

        The run ID and GUID are kept. The caller owns closing the dataset.
        """
        if self._dataset is not dataset:
            return False
        self._detach()
        return True

    def forget_run_identity(self) -> None:
        """Clear the run ID and GUID while a staged view decides the dataset.

        Publication releases the dataset when it commits; rollback restores
        the captured selection.
        """
        self.invalidate_publication()
        self._run_id = None
        self._guid = None

    def release_replaced_dataset(self) -> int:
        """Release a dataset whose database was replaced, keeping the GUID.

        The replacement reload that follows clears the whole selection.
        """
        return self._target(None, self._guid)

    def snapshot(self) -> RunSelectionSnapshot:
        return RunSelectionSnapshot(self._run_id, self._guid, self._dataset, self._dataset_key)

    def restore(self, snapshot: RunSelectionSnapshot) -> None:
        """Reinstate a captured selection verbatim, without closing anything.

        Only a snapshot taken by ``snapshot()`` is known to keep the invariants;
        nothing checks a snapshot built by hand.
        """
        self.invalidate_publication()
        self._run_id = snapshot.run_id
        self._guid = snapshot.guid
        self._dataset = snapshot.dataset
        self._dataset_key = snapshot.dataset_key

    def _detach(self) -> object | None:
        previous = self._dataset
        self._dataset = None
        self._dataset_key = None
        return previous
