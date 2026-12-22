"""Ownership and delayed eviction for datasets retained by plot windows."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from types import MappingProxyType

from PyQt6 import QtCore

from qplot.datahandling.file_identity import (
    DatabaseFileIdentity,
    DatabaseInstance,
    sidecar_identities_match,
)
from qplot.diagnostics import log_exception

from ._dataset_handle import DatasetHandle, DatasetKey, close_dataset_connection
from ._run_selection import RunSelection

DEL_GRACE_PERIOD_KEY = "runtime_settings.del_grace_period"


def retained_database_instances(
    handles: Mapping[DatasetKey, DatasetHandle | DatasetView],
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


@dataclass(frozen=True, slots=True, eq=False)
class DatasetView:
    """Live observations for plots. The registry alone changes the handle."""

    _handle: DatasetHandle

    @property
    def dataset(self) -> object:
        return self._handle.dataset

    @property
    def users(self) -> int:
        return self._handle.users

    @property
    def in_use(self) -> bool:
        return self._handle.in_use

    @property
    def closed(self) -> bool:
        return self._handle.closed

    @property
    def database_identity(self) -> DatabaseFileIdentity | None:
        return self._handle.database_identity

    @property
    def sidecar_identities(self) -> frozenset[DatabaseFileIdentity] | None:
        return self._handle.sidecar_identities


class _Entry:
    def __init__(self, key: DatasetKey, dataset: object):
        self.handle = DatasetHandle(
            dataset, database_identity=key.database_identity, sidecar_identities=key.sidecar_identities,
        )
        self.view = DatasetView(self.handle)
        self.sources = {key: self.view}
        self.eviction_due = False


class ActiveDatasetChanged(RuntimeError):
    """Stop the action and retire the plots before discarding this source."""

    def __init__(self, key: DatasetKey):
        super().__init__(
            "The database's SQLite sidecars changed while open plots were using "
            "this run, so qPlot is reloading the database. Try again when it has loaded."
        )
        self.key = key


class DatasetRegistry(Mapping[DatasetKey, DatasetView]):
    """Sole owner of plot retention, exact binding and delayed eviction."""

    def __init__(
        self, selection: RunSelection, *, timer_factory: Callable[[], QtCore.QTimer] = QtCore.QTimer,
    ) -> None:
        self._entries: dict[DatasetKey, _Entry] = {}
        self._building: list[_Entry] = []
        self._selection = selection
        self._timer_factory = timer_factory

    def __getitem__(self, key: DatasetKey) -> DatasetView:
        return self._entries[key].view

    def __iter__(self) -> Iterator[DatasetKey]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def protected_database_instances(self) -> tuple[DatabaseInstance, ...]:
        return retained_database_instances(self) + tuple(
            observation for entry in self._building for observation in retained_database_instances(entry.sources)
        )

    def holds(self, dataset: object | None) -> bool:
        return dataset is not None and any(view.dataset is dataset for view in self.values())

    def retains_service(self, service: object) -> bool:
        """A first plot can borrow a reader before its window joins the registry."""
        return any(
            getattr(entry.handle.dataset, "service", None) is service
            for entries in (self._entries.values(), self._building)
            for entry in entries
        )

    def close_unowned(self, dataset: object | None, *, context: str) -> bool:
        if dataset is None or dataset is self._selection.dataset or self.holds(dataset):
            return False
        for entry in self._building:
            if entry.handle.dataset is dataset:
                entry.eviction_due = True
                return False
        try:
            return close_dataset_connection(dataset)
        except Exception as error:
            log_exception(context, error, __name__)
            return False

    def _discard(self, key: DatasetKey) -> None:
        entry = self._entries.get(key)
        if entry is None:
            return
        if entry.handle.in_use or entry in self._building:
            raise ActiveDatasetChanged(key)
        del self._entries[key]
        entry.sources.clear()
        self._selection.detach_dataset(entry.handle.dataset)
        self._close_handle(entry.handle, "Stale plot dataset cleanup failed")

    def lookup(self, key: DatasetKey, *, current: bool) -> DatasetView | None:
        """Reject a replaced main or a different exact sidecar lineage."""
        if not current:
            self._discard(key)
            return None
        for other in tuple(self):
            if other != key and other.database_path == key.database_path and other.guid == key.guid:
                self._discard(other)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if not self._matches(entry, key):
            self._discard(key)
            return None
        return entry.view

    @staticmethod
    def _matches(entry: _Entry, key: DatasetKey, *, allow_new_sidecars: bool = False) -> bool:
        handle = entry.handle
        return (
            not handle.closed and handle.database_identity == key.database_identity
            and handle.sidecar_identities is not None
            and sidecar_identities_match(
                handle.sidecar_identities, key.sidecar_identities, allow_new_sidecars=allow_new_sidecars,
            )
        )

    def bind(self, prior: DatasetKey, bound: DatasetKey) -> None:
        """Promote a transient observation. Equality deliberately ignores sidecars."""
        if prior != bound:
            raise ValueError("Cannot promote a different dataset.")
        entry = self._entries.get(prior)
        if entry is None:
            return
        if entry.handle.in_use or entry in self._building:
            if not self._matches(entry, bound):
                raise ActiveDatasetChanged(prior)
        elif not self._matches(entry, bound, allow_new_sidecars=True):
            self._discard(prior)
            return
        del self._entries[prior]
        entry.handle.sidecar_identities = bound.sidecar_identities
        entry.sources.clear()
        entry.sources[bound] = entry.view
        self._entries[bound] = entry

    def retain(self, key: DatasetKey, dataset: object) -> DatasetView:
        entry = self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = _Entry(key, dataset)
        else:
            if entry.handle.dataset is not dataset or not self._matches(entry, key):
                raise RuntimeError("The retained dataset changed during acquisition.")
            entry.handle.retain()
            entry.eviction_due = False
        return entry.view

    @contextmanager
    def constructing(
        self, key: DatasetKey, dataset: object, *, acquired_here: bool = False,
    ) -> Iterator[Mapping[DatasetKey, DatasetView]]:
        """Expose a private candidate until setup and source revalidation succeed.

        Deferring a due eviction keeps a borrowed connection alive through nested
        event loops. A failed setup leaves an unexpired grace timer untouched.
        """
        entries = self._entries
        previous = entries.get(key)
        entry = previous or _Entry(key, dataset)
        if entry.handle.dataset is not dataset or not self._matches(entry, key):
            if acquired_here:
                self.close_unowned(dataset, context="Superseded plot dataset cleanup failed")
            raise RuntimeError("The dataset changed before plot construction.")
        if previous is None:
            entry.eviction_due = acquired_here
        self._building.append(entry)
        try:
            yield MappingProxyType(entry.sources)
            if self._entries is not entries or entries.get(key) is not previous:
                raise RuntimeError("The retained dataset changed during plot construction.")
            if previous is None:
                entries[key] = entry
                entry.eviction_due = False
            else:
                self.retain(key, dataset)
        finally:
            self._building.remove(entry)
            if entry not in self._building:
                if self._entries.get(key) is entry:
                    if entry.eviction_due:
                        self.evict(key)
                else:
                    entry.sources.clear()
                    if previous is not None:
                        self._close_handle(entry.handle, "Plot dataset cleanup failed")
                    elif entry.eviction_due:
                        self.close_unowned(dataset, context="Provisional plot dataset cleanup failed")

    def release(self, key: DatasetKey, grace_period: Callable[[], float]) -> bool:
        entry = self._entries.get(key)
        if entry is None or not entry.handle.in_use or not self._matches(entry, key):
            return False
        handle = entry.handle
        if handle.release() > 0:
            return True

        def unused() -> bool:
            return self._entries.get(key) is entry and not handle.in_use and handle.delete_timer is None

        try:
            delay = grace_period()
            if not unused():
                return True
            if delay == 0:
                self.evict(key)
                return True
            timer = self._timer_factory()
            timer.setSingleShot(True)
            timer.timeout.connect(lambda: self._expire(key, timer))
            if unused():
                timer.start(int(delay * 1000))
                handle.delete_timer = timer
        except Exception as error:
            log_exception("Could not schedule plot dataset cleanup", error, __name__)
            if unused():
                self.evict(key)
        return True

    def _expire(self, key: DatasetKey, timer: QtCore.QTimer) -> None:
        entry = self._entries.get(key)
        if entry is not None and entry.handle.delete_timer is timer:
            self.evict(key)

    def evict(self, key: DatasetKey) -> bool:
        entry = self._entries.get(key)
        if entry is None or entry.handle.in_use:
            return False
        if entry in self._building:
            entry.eviction_due = True
            return False
        del self._entries[key]
        entry.sources.clear()
        entry.handle.cancel_delete_timer()
        if entry.handle.dataset is not self._selection.dataset:
            self._close_handle(entry.handle, "Plot dataset cleanup failed")
        return True

    def close_all(self) -> None:
        entries, self._entries = self._entries, {}
        for entry in entries.values():
            if entry in self._building:
                entry.eviction_due = True
            else:
                entry.sources.clear()
                self._close_handle(entry.handle, "Plot dataset cleanup failed")

    @staticmethod
    def _close_handle(handle: DatasetHandle, context: str) -> None:
        try:
            handle.close()
        except Exception as error:
            log_exception(context, error, __name__)
