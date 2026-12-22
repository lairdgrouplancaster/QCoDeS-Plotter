"""Ownership and delayed eviction for datasets retained by plot windows."""

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from PyQt6 import QtCore

from qplot.datahandling.file_identity import DatabaseInstance
from qplot.diagnostics import log_exception

from ._dataset_handle import DatasetHandle, DatasetKey, close_dataset_connection

DEL_GRACE_PERIOD_KEY = "runtime_settings.del_grace_period"


def retained_database_instances(
    handles: Mapping[DatasetKey, DatasetHandle],
) -> tuple[DatabaseInstance, ...]:
    """Protect keys and the identities held by their possibly older handles."""
    instances = []
    for key, handle in handles.items():
        source = key.database_instance
        instances.append(source)
        identity = handle.database_identity or source.identity
        sidecars = handle.sidecar_identities
        if sidecars is None:
            sidecars = source.sidecar_identities
        if identity != source.identity or sidecars != source.sidecar_identities:
            instances.append(replace(source, identity=identity, sidecar_identities=sidecars))
    return tuple(instances)


class DatasetRegistry:
    """Keep retained handles and the current selection from closing each other.

    The selected dataset is resolved at each close boundary. Database-view
    rollback can restore a selection without creating a second ownership copy.
    Source identity validation remains the action controller's responsibility.
    """

    def __init__(
        self,
        handles: dict[DatasetKey, DatasetHandle],
        selected_dataset: Callable[[], object | None],
    ) -> None:
        self.handles = handles
        self._selected_dataset = selected_dataset

    def protected_database_instances(self) -> tuple[DatabaseInstance, ...]:
        return retained_database_instances(self.handles)

    def holds(self, dataset: object | None) -> bool:
        return dataset is not None and any(
            handle.dataset is dataset for handle in self.handles.values()
        )

    def close_unowned(self, dataset: object | None, *, context: str) -> bool:
        if dataset is None or dataset is self._selected_dataset() or self.holds(dataset):
            return False
        try:
            return close_dataset_connection(dataset)
        except Exception as error:
            log_exception(context, error, __name__)
            return False

    def discard(self, key: DatasetKey, handle: DatasetHandle) -> None:
        """Close a stale handle that no plot uses.

        A stale source must close even when the selection still refers to it.
        A plot reads its dataset through this mapping, so a handle a plot
        still uses is never removed from under it: the caller retires those
        plots first.
        """
        if handle.in_use:
            raise RuntimeError(
                "A plot still uses this dataset; retire the plot before "
                "discarding its dataset."
            )
        if self.handles.get(key) is handle:
            self.handles.pop(key, None)
        self._close_handle(handle, "Stale plot dataset cleanup failed")

    def add(self, key: DatasetKey, dataset: object) -> None:
        self.handles[key] = DatasetHandle(
            dataset=dataset,
            database_identity=key.database_identity,
            sidecar_identities=key.sidecar_identities,
        )

    def release(self, key: DatasetKey, grace_period: Callable[[], float]) -> bool:
        handle = self.handles.get(key)
        if handle is None:
            return False
        if handle.release() <= 0:
            delay = grace_period()
            if delay == 0:
                self.evict(key)
            elif handle.delete_timer is None:
                timer = QtCore.QTimer()
                timer.setSingleShot(True)
                handle.delete_timer = timer
                # A queued timeout may outlive both its grace period and its key.
                timer.timeout.connect(lambda: self._expire(key, timer))
                timer.start(int(delay * 1000))
        return True

    def _expire(self, key: DatasetKey, timer: QtCore.QTimer) -> None:
        handle = self.handles.get(key)
        if handle is not None and handle.delete_timer is timer:
            self.evict(key)

    def evict(self, key: DatasetKey) -> bool:
        # Replacement cleanup is best effort. A plot or secondary trace
        # that failed to close still needs its mapping until final release.
        handle = self.handles.get(key)
        if handle is None or handle.in_use:
            return False
        self.handles.pop(key)
        handle.cancel_delete_timer()
        if handle.dataset is not self._selected_dataset():
            self._close_handle(handle, "Plot dataset cleanup failed")
        return True

    def close_all(self) -> None:
        handles = list(self.handles.values())
        self.handles.clear()
        for handle in handles:
            self._close_handle(handle, "Plot dataset cleanup failed")

    @staticmethod
    def _close_handle(handle: DatasetHandle, context: str) -> None:
        try:
            handle.close()
        except Exception as error:
            log_exception(context, error, __name__)


def dataset_registry(owner: Any) -> DatasetRegistry:
    """Resolve the registry for the controller's current handle mapping."""
    registry = owner.__dict__.get("_dataset_registry")
    if registry is None or registry.handles is not owner.dataset_holder:
        registry = DatasetRegistry(owner.dataset_holder, lambda: owner.run_selection.dataset)
        owner._dataset_registry = registry
    return registry
