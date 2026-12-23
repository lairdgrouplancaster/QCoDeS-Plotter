"""Own the GUI transaction that stages, commits, or restores a database view.

Run-list insertion can pump Qt events. Keep the pending reader reachable by
close/shutdown until the transaction commits, and revalidate both sources at
every publication boundary. No database contents are read or written here.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from enum import Enum, auto
from typing import TYPE_CHECKING

from qplot.datahandling.file_identity import (
    DatabaseInstance,
    database_observation_invalidated,
)
from qplot.datahandling.readonly import DatabaseInstanceChangedError
from qplot.datahandling.trusted_live_service import TRUSTED_LIVE_MODE

from ._auto_plot import cancel_auto_plot
from ._database_load_controller import AcceptedDatabaseLoad
from ._signal_blocking import blocked_signals

if TYPE_CHECKING:
    from ._database_actions import DatabaseActionsMixin


class _PublicationAborted(RuntimeError):
    """A nested Qt event closed the view while rows were being inserted."""


class PublicationState(Enum):
    STAGING = auto()
    COMMITTED = auto()
    RESTORED = auto()
    ABORTED = auto()


class DatabaseLoadPublication:
    """Own one publication and its reader and signal lifetimes."""

    def __init__(
        self,
        window: DatabaseActionsMixin,
        result: AcceptedDatabaseLoad,
        *,
        observe_instance: Callable[[str], DatabaseInstance],
    ) -> None:
        self.window = window
        self.result = result
        self.generation = result.generation
        self.session = result.session
        self.accepted_instance = result.instance
        self.observe_instance = observe_instance
        self.runs = result.runs
        self.pending_service = result.service
        self.access_mode = result.access_mode
        self.fallback_reason = result.fallback_reason
        self.snapshot = window._capture_database_load_publication()
        self.old_service = self.snapshot.trusted_service
        self.new_service = result.service if result.access_mode == TRUSTED_LIVE_MODE else None
        self.derived_bridge = getattr(window, "_trusted_derived_bridge", None)
        self.staged_instance = result.instance
        self.error: Exception | None = None
        self.cleanup_error: Exception | None = None
        self.rollback_error: Exception | None = None
        self.rollback_source_changed = False
        self.state = PublicationState.STAGING

    @property
    def committed(self) -> bool:
        return self.state is PublicationState.COMMITTED

    @property
    def restored(self) -> bool:
        return self.state is PublicationState.RESTORED

    @property
    def aborted(self) -> bool:
        return self.state is PublicationState.ABORTED

    @property
    def source_changed(self) -> bool:
        return isinstance(self.error, DatabaseInstanceChangedError)

    def is_current(self) -> bool:
        window = self.window
        return bool(
            window._database_load_publication_active
            and self.generation == window.database_load_generation
            and not getattr(window, "_shutdown_started", False)
            and not getattr(window, "_shutdown_ready", False)
        )

    def run(self) -> None:
        try:
            with self.window._database_loader.publication(
                self.result, committed=lambda: self.committed,
            ) as current:
                if current:
                    self._run_view_transaction()
                else:
                    self.state = PublicationState.ABORTED
        finally:
            self.window.sync_database_actions()

    def _run_view_transaction(self) -> None:
        window = self.window
        # Acquire all gates before suspending readers. On partial entry,
        # leave the old view usable and restore every acquired gate in reverse.
        with ExitStack() as restore:
            previous = window.RunList.set_preview_publication_suspended(True)
            restore.callback(window.RunList.set_preview_publication_suspended, previous)
            restore.enter_context(blocked_signals(window.run_idBox, window.RunList))
            # Old metadata jobs must not merge into a staged model during Qt yields.
            window._cancel_database_detail_load()
            window.run_selection.invalidate_publication()
            window._cancel_database_info()
            if self.derived_bridge is not None:
                self.derived_bridge.suspend_publications()
            window.sync_database_actions()
            try:
                self._stage_and_commit()
            except _PublicationAborted:
                self.state = PublicationState.ABORTED
            except Exception as error:
                self.error = error

            if self.committed:
                try:
                    self._transfer_services()
                except Exception as error:
                    # The committed view still needs selection and progressive reads.
                    self.cleanup_error = error
            if self.error is not None:
                if self.is_current():
                    self._rollback()
                else:
                    # A nested close retired the snapshot. A late failure must
                    # never reinstall its reader, selection or path.
                    self.state = PublicationState.ABORTED
            if self.aborted:
                # A nested close may leave a final row inserted before cancellation.
                window.RunList.clearSelection()
                window.RunList.clear()
                window.RunList.watching = []
                window.RunList.maxRunId = 0

    def _can_stage(self) -> bool:
        return self.is_current() and not self.window.load_publication_cancelled

    def _stage_and_commit(self) -> None:
        # Stage B's run model while every action remains gated and A is
        # still the committed service/instance.  Only after staging and
        # one final source observation do the plain controller fields
        # advance together to B.
        self.window._prepare_database_load_ui(
            self.session.abspath,
            release_selected=False,
            clear_details=False,
            update_path=False,
        )
        staged = self.window.RunList.addRuns(
            self.runs,
            continue_loading=self._can_stage,
        )
        if self.is_current() and self.window.load_publication_cancelled:
            self._rollback()
            return
        if staged is False or not self.is_current():
            raise _PublicationAborted(
                "The database view was closed while B was staged."
            )
        self.staged_instance = self.observe_instance(self.session.abspath)
        if database_observation_invalidated(
            self.accepted_instance,
            self.staged_instance,
        ):
            raise DatabaseInstanceChangedError(
                "The database changed while its loaded view was staged."
            )

        self.window._commit_database_load_view(
            self.snapshot,
            self.session.abspath,
            self.runs,
            self.new_service,
            self.access_mode,
            self.fallback_reason,
            self.staged_instance,
        )
        self.state = PublicationState.COMMITTED

    def _transfer_services(self) -> None:
        # The view already names B. Register retirements in reverse order
        # before cancelling any consumers. Each must run even if a previous
        # callback raises, while publication still holds the signal gates.
        with ExitStack() as cleanup:
            if self.access_mode != TRUSTED_LIVE_MODE and self.session.owns_trusted_service:
                cleanup.callback(self.window.retire_database_reader, self.pending_service, force=True)
            if self.old_service is not self.new_service:
                cleanup.callback(self.window.retire_database_reader, self.old_service, force=False)
            if self.old_service is not self.new_service or self.new_service is None:
                clear_derived = getattr(self.derived_bridge, "clear_database", None)
                if callable(clear_derived):
                    cleanup.callback(clear_derived)
            if self.old_service is not self.new_service:
                cancel_auto_plot(self.window)

    def _rollback(self) -> None:
        try:
            rollback_path = self.snapshot.database_path
            rollback_instance = self.snapshot.database_instance
            rollback_current_instance = None
            if rollback_path and isinstance(rollback_instance, DatabaseInstance):
                rollback_current_instance = self.observe_instance(rollback_path)
                if database_observation_invalidated(
                    rollback_instance,
                    rollback_current_instance,
                ):
                    self.rollback_source_changed = True
                    raise DatabaseInstanceChangedError(
                        "The previously displayed database changed while "
                        "the replacement view was staged."
                    )
            restored = self.window._restore_database_load_publication(
                self.snapshot,
                continue_loading=self.is_current,
            )
            if restored is False or not self.is_current():
                self.error = None
                self.state = PublicationState.ABORTED
            else:
                if rollback_current_instance is not None:
                    rollback_final_instance = self.observe_instance(rollback_path)
                    if database_observation_invalidated(
                        rollback_current_instance,
                        rollback_final_instance,
                    ):
                        self.rollback_source_changed = True
                        raise DatabaseInstanceChangedError(
                            "The previously displayed database changed "
                            "while its view was restored."
                        )
                    self.window._advance_loaded_database_sidecar_baseline(
                        rollback_final_instance,
                    )
                self.state = PublicationState.RESTORED
        except Exception as rollback_exception:
            self.rollback_error = rollback_exception
            self.error = None
            self.state = PublicationState.ABORTED
            # A partially restored controller must not retain either
            # reader or publish a mixture of A and B.  This path uses
            # only normal controller teardown and filesystem identity
            # observations; it performs no database read.
            # Close plots while their handles still exist. Otherwise clearing
            # the cursor readout on close can try to reload released metadata.
            with ExitStack() as cleanup:
                cleanup.callback(self.window.close_database, status=False)
                cleanup.callback(self.window.retire_database_reader, self.old_service, force=True)
                self.window.close_plot_windows(confirm=False, status=False)
