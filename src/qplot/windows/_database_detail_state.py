"""Shared metadata-loading presentation and snapshot detail contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from ._export_sources import DatabaseBinding

BASIC_METADATA_COLUMNS = ("Started", "Status", "Duration", "Completed")
# Shape and size arrive in separate batches.
EXPENSIVE_METADATA_FIELDS = (
    ("Setpoints", frozenset({"setpoint_shape", "point_shape", "setpoint_count", "expected_results"})),
    ("Size", frozenset({"storage_bytes"})),
)
EXPENSIVE_METADATA_COLUMNS = tuple(name for name, _ in EXPENSIVE_METADATA_FIELDS)


def set_run_metadata_loading(owner, guids=None, **kwargs):
    """Notify run-list views without adding presentation flags to run data."""
    setter = getattr(getattr(owner, "RunList", None), "set_metadata_loading", None)
    if callable(setter):
        setter(guids, **kwargs)


class DetailWorker(DatabaseBinding, Protocol):
    def cancel(self) -> None: ...
    def prioritize_run_ids(self, run_ids: list[Any]) -> None: ...


@dataclass(frozen=True, slots=True)
class DetailStatus:
    """A point-in-time observation, including during startup and publication."""

    generation: int
    active: bool
