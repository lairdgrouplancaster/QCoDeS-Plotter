"""Ownership and recovery policy for explicit synthetic database generation."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from qplot.datahandling.file_identity import (
    DatabaseInstance,
    canonical_database_path,
    database_instances_differ,
    logical_database_path,
)

from ._fenced_work import WorkFence

if TYPE_CHECKING:
    from ._test_database import TestDatabaseGenerationWorker


class Recovery(StrEnum):
    ORIGINAL = "recovering-original"
    REPLACEMENT = "replacement"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class ReleasedDatabase:
    """Selection from the accepted view, frozen before releasing its readers."""

    database_path: str
    original_instance: DatabaseInstance
    selected_guid: str | None
    selected_run_id: int | str | None
    run_id_text: str
    measurement_text: str
    details_tab_index: int | None
    outcome: Recovery | None = None

    def owns(self, path: str) -> bool:
        """Cover both path spellings even if the original symlink is retargeted."""
        if not path:
            return False
        if logical_database_path(path) == logical_database_path(self.database_path):
            return True
        resolved = canonical_database_path(path)
        return resolved in (self.original_instance.resolved_path, canonical_database_path(self.database_path))


class DatabaseGeneration:
    """One job, including startup, and its independent released-view lifetime."""

    def __init__(self) -> None:
        self._fence = WorkFence()
        self._target: str | None = None
        self._worker: TestDatabaseGenerationWorker | None = None
        self._replacement: ReleasedDatabase | None = None

    @property
    def active(self) -> bool:
        return self._target is not None

    @property
    def worker(self) -> TestDatabaseGenerationWorker | None:
        return self._worker

    @property
    def replacement(self) -> ReleasedDatabase | None:
        return self._replacement

    @property
    def target(self) -> str | None:
        return self._target

    @property
    def reserved(self) -> bool:
        return self.active or self._replacement is not None

    def blocks(self, path: str) -> bool:
        """Reserve the destination even when generation leaves the current view intact."""
        if self._replacement is not None:
            return self._replacement.owns(path)
        return bool(
            self._target is not None and path
            and canonical_database_path(path) == canonical_database_path(self._target)
        )

    def is_current(self, generation: int) -> bool:
        return self.active and self._fence.current(generation)

    def begin(self, path: str) -> int:
        if self.reserved:
            raise RuntimeError("A test database is already being generated or recovered.")
        self._target = logical_database_path(path)
        return self._fence.advance()

    def release(self, view: ReleasedDatabase) -> None:
        if (
            self._replacement is not None or view.outcome is not None
            or self._target != logical_database_path(view.database_path)
        ):
            raise RuntimeError("The released database does not belong to this generation.")
        self._replacement = view

    def attach(self, worker: TestDatabaseGenerationWorker) -> None:
        if not self.active or self._worker is not None:
            raise RuntimeError("Test database generation is no longer starting.")
        self._worker = worker

    def take_result(self, path: str, sender: object) -> int | None:
        """Only the attached worker can complete the current destination."""
        if self._worker is None or sender is None or sender is not self._worker.signals:
            return None
        if self._target != logical_database_path(path):
            return None
        return self._detach()

    def take_start_failure(self, token: int) -> int | None:
        """Startup has its own authority, including before a worker exists."""
        return self._detach() if self.is_current(token) else None

    def _detach(self) -> int:
        """Invalidate signal and startup callbacks before cancellation or feedback."""
        self._worker = None
        return self._fence.advance()

    def close_view(self) -> None:
        if not self.active:
            self._replacement = None

    def shutdown(self) -> None:
        worker = self._worker
        self._worker = None
        self._target = None
        self._replacement = None
        if worker is not None:
            worker.cancel()

    def finish(self, token: int, *, replaced: bool, guarded: bool) -> None:
        """A guard of uncertain provenance never permits a recovery read."""
        if not self.is_current(token):
            return
        self._target = None
        self._worker = None
        if self._replacement is not None:
            outcome = Recovery.REPLACEMENT if replaced else Recovery.ORIGINAL
            self._replacement = replace(
                self._replacement, outcome=Recovery.AMBIGUOUS if guarded else outcome,
            )

    def permits_recovery(self, path: str) -> bool:
        view = self._replacement
        return (
            not self.active
            and view is not None
            and view.outcome in (Recovery.REPLACEMENT, Recovery.ORIGINAL)
            and logical_database_path(path) == logical_database_path(view.database_path)
        )

    def recovery(self, current_path: str, *, loading: bool) -> ReleasedDatabase | None:
        """Wait for unrelated loads. Never overwrite a newer view or reopen a closed one."""
        view = self._replacement
        if view is None or self.active or loading:
            return None
        if not view.owns(current_path):
            self._replacement = None
            return None
        return view if self.permits_recovery(view.database_path) else None

    def committed(self, path: str, instance: DatabaseInstance) -> ReleasedDatabase | None:
        """A new committed view ends terminal recovery, even after a switch."""
        view = self._replacement
        if view is None or self.active:
            return None
        self._replacement = None
        if (
            view.outcome is Recovery.ORIGINAL
            and logical_database_path(view.database_path) == logical_database_path(path)
            and not database_instances_differ(view.original_instance, instance)
        ):
            return view
        return None
