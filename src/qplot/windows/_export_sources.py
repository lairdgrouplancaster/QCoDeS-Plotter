"""Immutable source evidence supplied by resource owners on the GUI thread."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from qplot.datahandling.file_identity import (
    DatabaseInstance,
    database_instance,
    logical_database_path,
)


@runtime_checkable
class DatabaseSourceOwner(Protocol):
    def protected_database_instances(self) -> tuple[DatabaseInstance, ...]: ...


class DatabaseBinding(Protocol):
    @property
    def database_instance(self) -> DatabaseInstance: ...


def database_observations(
    *sources: DatabaseInstance | DatabaseBinding | None, path: str | None = None,
) -> tuple[DatabaseInstance, ...]:
    """Retain each observation, including different sidecars on the same main.

    A selected name can precede the first worker or differ from its binding.
    Reserve it even before the main exists.
    """
    observations = tuple(
        source if isinstance(source, DatabaseInstance) else source.database_instance
        for source in sources if source is not None
    )
    if path and logical_database_path(path) not in {item.logical_path for item in observations}:
        return (*observations, database_instance(path))
    return observations
