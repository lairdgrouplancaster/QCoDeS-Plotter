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
* The fence only moves forward; restoring a snapshot does not move it.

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
    from ._dataset_handle import DatasetKey


class CloseDataset(Protocol):
    """The window's policy for a dataset the selection no longer holds."""

    def __call__(self, dataset: object, *, context: str) -> object: ...


SELECTED_DATASET_CLEANUP = "Selected dataset cleanup failed"
PREVIOUS_DATASET_CLEANUP = "Previous selected dataset cleanup failed"


@dataclass(frozen=True, slots=True)
class RunSelectionSnapshot:
    """A selection captured for verbatim restoration."""

    run_id: int | None = None
    guid: str | None = None
    dataset: object | None = None
    dataset_key: DatasetKey | None = None


class RunSelection:
    """Own the selected run and fence its asynchronous publication."""

    __slots__ = ("_close_dataset", "_dataset", "_dataset_key", "_fence", "_guid", "_run_id")

    def __init__(self, close_dataset: CloseDataset) -> None:
        self._close_dataset = close_dataset
        self._run_id: int | None = None
        self._guid: str | None = None
        self._dataset: object | None = None
        self._dataset_key: DatasetKey | None = None
        self._fence = WorkFence()

    @property
    def run_id(self) -> int | None:
        return self._run_id

    @property
    def guid(self) -> str | None:
        return self._guid

    @property
    def dataset(self) -> object | None:
        return self._dataset

    @property
    def dataset_key(self) -> DatasetKey | None:
        return self._dataset_key

    @property
    def fence(self) -> WorkFence:
        """Advance to invalidate publications for the current selection."""
        return self._fence

    def invalidate_publication(self) -> int:
        """Fence queued work without changing the selected run or its dataset."""
        return self._fence.advance()

    def select_run(self, run_id: int | None, guid: object) -> None:
        """Select one run row and release the previous run's dataset."""
        self._guid = str(guid)
        self._run_id = run_id
        self.release_dataset()

    def enter_run_id(self, run_id: int | None) -> None:
        """Target a typed run ID, whose GUID is not yet known."""
        self._guid = None
        self.release_dataset()
        self._run_id = run_id

    def clear(self) -> None:
        """Select nothing and release the dataset."""
        self._run_id = None
        self._guid = None
        self.release_dataset()

    def attach_dataset(self, dataset: object, dataset_key: DatasetKey) -> None:
        """Hold the selected run's opened dataset and adopt its key's GUID."""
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
        self._run_id = None
        self._guid = None

    def release_replaced_dataset(self) -> None:
        """Release a dataset whose database was replaced, keeping the GUID.

        The replacement reload that follows clears the whole selection.
        """
        self.release_dataset()
        self._run_id = None

    def snapshot(self) -> RunSelectionSnapshot:
        return RunSelectionSnapshot(self._run_id, self._guid, self._dataset, self._dataset_key)

    def restore(self, snapshot: RunSelectionSnapshot) -> None:
        """Reinstate a captured selection verbatim, without closing anything.

        Only a snapshot taken by ``snapshot()`` is known to keep the invariants;
        nothing checks a snapshot built by hand.
        """
        self._run_id = snapshot.run_id
        self._guid = snapshot.guid
        self._dataset = snapshot.dataset
        self._dataset_key = snapshot.dataset_key

    def _detach(self) -> object | None:
        previous = self._dataset
        self._dataset = None
        self._dataset_key = None
        return previous
