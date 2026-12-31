"""Database lifecycle, selection routing, and explicit trusted-action tests."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PyQt6 import QtCore, QtGui, QtTest
from PyQt6 import QtWidgets as qtw

from qplot.datahandling import database as database_module
from qplot.datahandling import database as database_workers
from qplot.datahandling import readonly as readonly_module
from qplot.datahandling import readSQL as read_sql_module
from qplot.datahandling import trusted_live_service as trusted_service_module
from qplot.datahandling.file_identity import (
    DatabaseInstance,
    database_instance,
    logical_database_path,
)
from qplot.datahandling.trusted_live import (
    TrustedLiveCancelledError,
    TrustedQueryResult,
)
from qplot.datahandling.trusted_live_service import TrustedLiveReadService
from qplot.datahandling.trusted_query_types import (
    TrustedBootstrapResult,
)
from qplot.windows import _database_actions as database_actions
from qplot.windows import _database_detail_ui as detail_ui
from qplot.windows import _database_load_publication as load_publication
from qplot.windows import _database_load_ui as load_ui
from qplot.windows import _dataset_registry as dataset_registry_module
from qplot.windows import _plot_actions as plot_actions
from qplot.windows import _run_controls as run_controls
from qplot.windows._database_load_state import DatabaseLoadSession
from qplot.windows._dataset_handle import DatasetKey
from qplot.windows._reader_retirement import ReaderRetirement
from qplot.windows._run_selection import SELECTED_DATASET_CLEANUP
from qplot.windows._shutdown_resources import ShutdownResources
from qplot.windows._widgets import treeWidgets
from tests._database_load_fakes import AvailabilityRecorder, IdleShutdown, seed_load
from tests._database_refresh_fakes import start_refresh
from tests.support.windows.database_details import ControlledDetailUi, NoPriorityRows
from tests.support.windows.dataset_registry import registry_for
from tests.support.windows.run_actions import RunActionHost
from tests.support.windows.run_selection import run_selection, seed_run_selection
from tests.support.windows.trusted_live_ui import (
    _Button as _Button,
)
from tests.support.windows.trusted_live_ui import (
    _Config as _Config,
)
from tests.support.windows.trusted_live_ui import (
    _FakeLoadWorker as _FakeLoadWorker,
)
from tests.support.windows.trusted_live_ui import (
    _FakeService as _FakeService,
)
from tests.support.windows.trusted_live_ui import (
    _Field as _Field,
)
from tests.support.windows.trusted_live_ui import (
    _Frame as _Frame,
)
from tests.support.windows.trusted_live_ui import (
    _instance as _instance,
)
from tests.support.windows.trusted_live_ui import (
    _Label as _Label,
)
from tests.support.windows.trusted_live_ui import (
    _LifecycleHarness as _LifecycleHarness,
)
from tests.support.windows.trusted_live_ui import (
    _LifecycleInfoBox as _LifecycleInfoBox,
)
from tests.support.windows.trusted_live_ui import (
    _LifecycleRunList as _LifecycleRunList,
)
from tests.support.windows.trusted_live_ui import (
    _Preview as _Preview,
)
from tests.support.windows.trusted_live_ui import (
    _Signal as _Signal,
)
from tests.support.windows.trusted_live_ui import (
    _ThreadPool as _ThreadPool,
)
from tests.support.windows.trusted_live_ui import (
    _Timer as _Timer,
)


class _RefreshPublicationSource:
    def __init__(self) -> None:
        self.acknowledgements = 0
        self.rejections = []

    def acknowledge_new_runs_published(self) -> None:
        self.acknowledgements += 1

    def reject_new_runs_publication(self, error) -> None:
        self.rejections.append(error)


class _RefreshPublicationHarness(database_actions.DatabaseActionsMixin, AvailabilityRecorder):
    def __init__(self, accepted_instance=None) -> None:
        seed_load(self)
        self._shutdown_started = False
        self._shutdown_ready = False
        self._database_access_mode = database_actions.TRUSTED_LIVE_MODE
        seed_run_selection(self, run_id=1, guid="guid-1")
        self.reloads = []
        self.fileTextbox = _Field(accepted_instance.logical_path if accepted_instance else "refresh.db")
        if accepted_instance is None:
            accepted_instance = database_instance(self.fileTextbox.text())
        self._loaded_database_instance = accepted_instance
        self.RunList = treeWidgets.RunList()
        self.RunList.addRuns(
            {
                1: {
                    "guid": "guid-1",
                    "sweep_parameters": [],
                    "measure_parameters": [],
                    "is_completed": True,
                },
                2: {
                    "guid": "guid-2",
                    "sweep_parameters": [],
                    "measure_parameters": [],
                    "is_completed": True,
                },
            }
        )
        self.RunList.setCurrentItem(
            self.RunList._item_for_guid("guid-1"), 0,
            QtCore.QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )
        self.selection_updates: list[str | None] = []
        self.empty_state_syncs = 0
        self.status_messages = []

    def _reload_replaced_database(self, database_path, *, generation_recovery=False):
        self.reloads.append(database_path)

    def _sync_empty_state(self) -> None:
        self.empty_state_syncs += 1

    def show_status(self, message: str, timeout: int = 5000) -> None:
        self.status_messages.append((message, timeout))

    def updateSelected(self, guid: str) -> None:
        if not self.database_generation_read_allowed(notify=False):
            return
        seed_run_selection(self, guid=str(guid))
        self.selection_updates.append(str(guid))

    def clear_non_single_run_selection(self) -> None:
        if not self.database_generation_read_allowed(notify=False):
            return
        seed_run_selection(self, guid=None)
        self.selection_updates.append(None)

    def dispose(self) -> None:
        self.RunList.deleteLater()
        qtw.QApplication.sendPostedEvents(
            None,
            QtCore.QEvent.Type.DeferredDelete,
        )
        qtw.QApplication.processEvents()


def test_refresh_publication_replays_selection_changed_during_qt_yield():
    harness = _RefreshPublicationHarness()
    source = _RefreshPublicationSource()
    refresh = start_refresh(harness, source)
    first = harness.RunList._item_for_guid("guid-1")
    second = harness.RunList._item_for_guid("guid-2")
    assert first is not None
    assert second is not None
    harness.RunList.setCurrentItem(
        first, 0, QtCore.QItemSelectionModel.SelectionFlag.ClearAndSelect,
    )
    harness.RunList.selected.connect(harness.updateSelected)
    page = {
        run_id: {
            "guid": f"guid-{run_id}",
            "sweep_parameters": [],
            "measure_parameters": [],
            "is_completed": True,
        }
        for run_id in range(3, 304)
    }

    def change_selection(*_args) -> None:
        # Specify the selection command so native keyboard modifiers cannot
        # toggle the row back off during this simulated user selection.
        harness.RunList.setCurrentItem(
            second, 0, QtCore.QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )

    try:
        with (
            patch.object(
                treeWidgets.QtCore.QCoreApplication,
                "processEvents",
                side_effect=change_selection,
            ),
        ):
            harness.database_refresh_new_runs_ready(
                refresh.generation,
                "refresh.db",
                page,
                source,
            )

        assert harness.run_selection.guid == "guid-2"
        assert harness.selection_updates == ["guid-2"]
        assert source.acknowledgements == 1
        assert source.rejections == []
        assert harness.RunList.maxRunId == 303
        assert harness.RunList.topLevelItemCount() == 303
    finally:
        harness.dispose()


def test_refresh_publication_abort_rolls_back_partial_page_and_cursor():
    harness = _RefreshPublicationHarness()
    source = _RefreshPublicationSource()
    refresh = start_refresh(harness, source)
    original_add_runs = harness.RunList.addRuns
    page = {
        run_id: {
            "guid": f"guid-{run_id}",
            "sweep_parameters": [],
            "measure_parameters": [],
            "is_completed": True,
        }
        for run_id in range(3, 304)
    }

    def select_staged_row_and_abort(*_args) -> None:
        staged_item = harness.RunList._item_for_guid("guid-252")
        assert staged_item is not None
        harness.RunList.clearSelection()
        staged_item.setSelected(True)
        harness.RunList.setCurrentItem(staged_item)
        refresh.invalidate(cancel=False)

    def add_runs_then_clear_removed_selection(runs, **kwargs):
        result = original_add_runs(runs, **kwargs)
        if result is False:
            harness.RunList.clearSelection()
            harness.RunList.setCurrentItem(None)
        return result

    try:
        harness.RunList.addRuns = add_runs_then_clear_removed_selection
        harness.RunList.selected.connect(harness.updateSelected)
        with (
            patch.object(database_actions, "log_exception"),
            patch.object(
                treeWidgets.QtCore.QCoreApplication,
                "processEvents",
                side_effect=select_staged_row_and_abort,
            ),
        ):
            harness.database_refresh_new_runs_ready(
                refresh.generation,
                "refresh.db",
                page,
                source,
            )

        assert source.acknowledgements == 0
        assert len(source.rejections) == 1
        assert isinstance(
            source.rejections[0],
            database_actions.RefreshPublicationAborted,
        )
        assert harness.RunList.maxRunId == 2
        assert harness.RunList.topLevelItemCount() == 2
        assert harness.RunList._item_for_guid("guid-252") is None
        assert refresh.staged_runs == {}
        assert harness.RunList.selectedItems() == []
        assert harness.run_selection.guid is None
        assert harness.selection_updates == [None]
    finally:
        harness.dispose()


@pytest.mark.parametrize(
    ("changed_identity", "changed_sidecars"),
    (
        ((1, 3), frozenset({(2, 11)})),
        ((1, 2), frozenset()),
        ((1, 2), frozenset({(2, 12)})),
    ),
    ids=("main-replaced", "sidecar-removed", "sidecar-replaced"),
)
def test_refresh_page_source_change_during_qt_yield_rolls_back_before_ack(
    changed_identity,
    changed_sidecars,
):
    path = logical_database_path("refresh-source-change.db")
    accepted = DatabaseInstance(
        path,
        path,
        (1, 2),
        sidecar_identities=frozenset({(2, 11)}),
    )
    changed = DatabaseInstance(
        path,
        path,
        changed_identity,
        sidecar_identities=changed_sidecars,
    )
    harness = _RefreshPublicationHarness(accepted)
    source = _RefreshPublicationSource()
    refresh = start_refresh(harness, source, instance=accepted)
    observed = [accepted]
    page = {
        run_id: {
            "guid": f"guid-{run_id}",
            "sweep_parameters": [],
            "measure_parameters": [],
            "is_completed": True,
        }
        for run_id in range(3, 304)
    }

    def replace_source(*_args) -> None:
        observed[0] = changed

    try:
        with (
            patch.object(
                database_actions,
                "database_instance",
                side_effect=lambda _path: observed[0],
            ),
            patch.object(database_actions, "log_exception"),
            patch.object(harness, "_reload_replaced_database") as reload_replaced,
            patch.object(
                treeWidgets.QtCore.QCoreApplication,
                "processEvents",
                side_effect=replace_source,
            ),
        ):
            harness.database_refresh_new_runs_ready(
                refresh.generation,
                path,
                page,
                source,
            )

        assert source.acknowledgements == 0
        assert len(source.rejections) == 1
        assert isinstance(
            source.rejections[0],
            database_actions.DatabaseInstanceChangedError,
        )
        assert harness.RunList.maxRunId == 2
        assert harness.RunList.topLevelItemCount() == 2
        assert harness.RunList._item_for_guid("guid-252") is None
        assert refresh.staged_runs == {}
        reload_replaced.assert_called_once_with(path)
    finally:
        harness.dispose()


@pytest.mark.parametrize(
    "changed_sidecars",
    (frozenset(), frozenset({(2, 12)})),
    ids=("new-sidecar-removed", "new-sidecar-replaced"),
)
@pytest.mark.parametrize("promotion", ["preflight", "worker"])
def test_refresh_commit_uses_promoted_sidecar_baseline(
    changed_sidecars, promotion,
):
    path = logical_database_path("refresh-promoted-sidecar.db")
    initially_empty = DatabaseInstance(path, path, (1, 2))
    harness = _RefreshPublicationHarness(initially_empty)
    source = _RefreshPublicationSource()
    refresh = start_refresh(harness, source, instance=initially_empty)
    appeared = DatabaseInstance(
        path,
        path,
        (1, 2),
        sidecar_identities=frozenset({(2, 11)}),
    )
    changed = DatabaseInstance(
        path,
        path,
        (1, 2),
        sidecar_identities=changed_sidecars,
    )
    if promotion == "worker":
        source.database_instance = appeared
    observed = [changed if promotion == "worker" else appeared]
    page = {
        run_id: {
            "guid": f"guid-{run_id}",
            "sweep_parameters": [],
            "measure_parameters": [],
            "is_completed": True,
        }
        for run_id in range(3, 304)
    }

    def replace_source(*_args) -> None:
        observed[0] = changed

    try:
        with (
            patch.object(
                database_actions,
                "database_instance",
                side_effect=lambda _path: observed[0],
            ),
            patch.object(database_actions, "log_exception"),
            patch.object(
                treeWidgets.QtCore.QCoreApplication,
                "processEvents",
                side_effect=replace_source,
            ),
        ):
            harness.database_refresh_new_runs_ready(
                refresh.generation,
                path,
                page,
                source,
            )

        assert source.acknowledgements == 0
        assert len(source.rejections) == 1
        # A lost worker observation stops the page before any rows are
        # installed. Losing a preflight addition aborts the commit itself.
        expected = (database_actions.RefreshPublicationAborted if promotion == "worker"
                    else database_actions.DatabaseInstanceChangedError)
        assert isinstance(source.rejections[0], expected)
        assert harness.RunList.maxRunId == 2
        assert harness.RunList.topLevelItemCount() == 2
        assert refresh.staged_runs == {}
        assert harness.reloads == [path]
    finally:
        harness.dispose()


@pytest.mark.parametrize("unchanged_bootstrap", [False, True])
def test_trusted_refresh_updates_selected_completed_row_and_reloads_detail(unchanged_bootstrap):
    class Harness(database_actions.DatabaseActionsMixin, IdleShutdown):
        def __init__(self) -> None:
            seed_load(self)
            self._database_access_mode = database_actions.TRUSTED_LIVE_MODE
            seed_run_selection(self, guid="selected-guid")
            self.RunList = treeWidgets.RunList()
            self.RunList.addRuns(
                {
                    7: {
                        "guid": "selected-guid",
                        "sweep_parameters": [],
                        "measure_parameters": ["signal"],
                        "is_completed": True,
                        "result_count": 10,
                    },
                    8: {
                        "guid": "finishing-guid",
                        "is_completed": False,
                        "result_count": 3,
                    },
                }
            )
            self.reselected = []
            self.empty_state_syncs = 0
            self.status_messages = []

        def updateSelected(self, guid: str) -> None:
            self.reselected.append(str(guid))

        def _sync_empty_state(self) -> None:
            self.empty_state_syncs += 1

        def show_status(self, message: str, timeout: int = 5000) -> None:
            self.status_messages.append((message, timeout))

        def _empty_database_refresh_status(self) -> str:
            return "empty"

    harness = Harness()
    invalidated = []
    harness._trusted_derived_bridge = SimpleNamespace(source_changed=invalidated.extend)
    status = {
        "guid": "selected-guid",
        "is_completed": True,
        "result_count": 10 if unchanged_bootstrap else 15,
    }
    try:
        assert [item.guid for item in harness.RunList.watching] == ["finishing-guid"]

        harness._apply_database_refresh_result(
            {},
            {"selected-guid": status, "finishing-guid": {"is_completed": True, "result_count": 4}},
            unchanged_bootstrap_source=unchanged_bootstrap, is_current=lambda: True,
        )

        item = harness.RunList._item_for_guid("selected-guid")
        assert item is not None
        assert item.run_metadata["result_count"] == status["result_count"]
        assert harness.RunList.watching == []
        # A run can finish after the unchanged bootstrap header was read.
        # Its final status still needs to refresh its derived data.
        assert set(invalidated) == ({8} if unchanged_bootstrap else {7, 8})
        assert harness.reselected == ["selected-guid"]
    finally:
        harness.RunList.deleteLater()
        qtw.QApplication.sendPostedEvents(
            None,
            QtCore.QEvent.Type.DeferredDelete,
        )
        qtw.QApplication.processEvents()


class _SelectionRunList:
    def __init__(self, run_id: int, guid: str) -> None:
        self.run_id = run_id
        self.guid = guid
        self.item = SimpleNamespace(
            run_metadata={
                "run_id": run_id,
                "guid": guid,
                "name": "trusted run",
                "result_count": 12,
            }
        )
        self.updated = []
        self.cleared = False

    def metadata_for_guid(self, guid: str):
        return dict(self.item.run_metadata) if guid == self.guid else {}

    def run_id_for_guid(self, guid: str):
        return self.run_id if guid == self.guid else None

    def metadata_for_id(self, run_id):
        return self.all_run_metadata().get(run_id, {})

    def all_run_metadata(self):
        if self.cleared:
            return {}
        return {self.run_id: dict(self.item.run_metadata)}

    def updateRuns(self, runs) -> None:
        self.updated.append(dict(runs))
        metadata = runs.get(self.run_id)
        if metadata:
            self.item.run_metadata.update(metadata)

    def clear(self) -> None:
        self.cleared = True


class _RecordingInfoBox:
    def __init__(self) -> None:
        self.events = []
        self.visible = None

    def set_trusted_run_loading(self, run) -> None:
        self.events.append(("loading", dict(run)))
        self.visible = self.events[-1]

    def set_trusted_run_detail(self, detail) -> None:
        self.events.append(("detail", detail))
        self.visible = self.events[-1]

    def set_trusted_run_error(self, error, run) -> None:
        self.events.append(("error", str(error), dict(run)))
        self.visible = self.events[-1]

    def set_snapshot_run_loading(self, run) -> None:
        self.events.append(("snapshot-loading", dict(run)))
        self.visible = self.events[-1]

    def set_snapshot_run_detail(self, detail) -> None:
        self.events.append(("snapshot-detail", detail))
        self.visible = self.events[-1]

    def set_snapshot_run_unavailable(self, run) -> None:
        self.events.append(("snapshot-unavailable", dict(run)))
        self.visible = self.events[-1]

    def set_snapshot_run_error(self, error, run) -> None:
        self.events.append(("snapshot-error", str(error), dict(run)))
        self.visible = self.events[-1]

    def clear(self) -> None:
        self.visible = None


class _DiscardableRunList(_LifecycleRunList, NoPriorityRows):
    def __init__(self) -> None:
        super().__init__()
        self.visible = {1: {"guid": "committed-guid"}}
        self.signals_blocked = False

    def blockSignals(self, blocked: bool) -> bool:
        previous = self.signals_blocked
        self.signals_blocked = bool(blocked)
        return previous

    def clear(self) -> None:
        self.visible = {}


class _SelectionBridge:
    def __init__(self, publish=None):
        self.selections = []
        self.publish = publish

    def select_run(self, guid):
        self.selections.append(guid)
        if self.publish is not None:
            self.publish(guid)

    def request_priority_update(self):
        pass


class _SelectionHarness(_LifecycleHarness, AvailabilityRecorder):
    apply_database_availability = AvailabilityRecorder.apply_database_availability

    def __init__(
        self, instance: DatabaseInstance, service: _FakeService, *, publish=None,
        mode=database_actions.TRUSTED_LIVE_MODE, bridge_available=True,
    ) -> None:
        super().__init__(instance, None, close_dataset=self._count_released_dataset)
        self.errors = []
        self.prioritized = []
        self.released_datasets = 0
        self.on_release = None
        if mode is not None:
            worker = _FakeLoadWorker(service)
            worker.access_mode = mode
            with (
                patch.object(database_actions, "database_instance", return_value=instance),
                patch.object(load_ui, "DatabaseLoadWorker", return_value=worker),
                patch.object(database_actions, "set_qcodes_database_location"),
            ):
                assert self.load_file(instance.logical_path)
                self.database_load_finished(
                    self.database_load_generation, instance.logical_path, {7: {"guid": "guid-7"}}, None,
                )
            if mode not in (database_actions.TRUSTED_LIVE_MODE, database_actions.SNAPSHOT_FALLBACK_MODE):
                assert self.errors.pop()[0] == "Database Load Failed"
            assert not self.errors
        self.bridge = _SelectionBridge(publish)
        self._trusted_derived_bridge = self.bridge if bridge_available else None
        self._snapshot_setpoint_summary_cache = {"guid-7": object()}
        seed_run_selection(self, run_id=None, guid=None, dataset=object(), dataset_key=object())

        self.fileTextbox = _Field(instance.logical_path)
        self.run_idBox = _Field()
        self.RunList = _SelectionRunList(7, "guid-7")
        self.infoBox = _RecordingInfoBox()
        self.databaseDetailThreadPool = _ThreadPool()
        self.status_messages = []
        self.prioritized.clear()
        self.released_datasets = 0
        self.reloads = []

    def _count_released_dataset(self, _dataset, *, context) -> bool:
        if context == SELECTED_DATASET_CLEANUP:
            self.released_datasets += 1
            if _dataset is not None and self.on_release is not None:
                self.on_release()
        return False

    def _prioritize_database_detail_runs(self, run_ids=None) -> None:
        if run_ids is None:
            run_ids = self.RunList.all_run_metadata()
        self.prioritized.append(list(run_ids))

    def _prioritize_preview_runs(self, run_ids=None) -> None:
        self.prioritized.append(list(run_ids or ()))

    def _reload_replaced_database(self, database_path: str) -> None:
        self.reloads.append(database_path)

    def show_error(self, title, message, detail):
        self.errors.append((title, message, detail))

    def show_status(self, message: str, timeout: int = 5000) -> None:
        self.status_messages.append((message, timeout))

    def _load_dataset(self, *_args, **_kwargs):
        raise AssertionError("trusted selection must not load a QCoDeS DataSet")


@pytest.mark.parametrize("trusted", [False, True])
def test_nested_selection_during_release_preserves_the_newer_run_box(trusted):
    instance = _instance("nested-selection.db", (1, 7))
    mode = database_actions.TRUSTED_LIVE_MODE if trusted else database_actions.SNAPSHOT_FALLBACK_MODE
    harness = _SelectionHarness(instance, _FakeService(instance), mode=mode)

    def replace_target():
        harness.run_selection.enter_run_id(12)
        harness.run_idBox.setText("12")

    harness.on_release = replace_target
    with patch.object(database_actions, "database_instance", return_value=instance):
        harness.updateSelected("guid-7")
    assert harness.run_idBox.text() == "12"
    assert harness.run_selection.run_id == 12
    assert not harness.prioritized
    assert not harness.bridge.selections


@pytest.mark.parametrize("bridge_available", [False, True])
def test_trusted_selection_uses_only_current_bridge(bridge_available):
    instance = _instance("selection-bridge.db", (1, 7))
    harness = _SelectionHarness(instance, _FakeService(instance), bridge_available=bridge_available)
    bridge = harness.bridge
    with (
        patch.object(database_actions, "database_instance", return_value=instance),
        patch.object(database_workers, "DatabaseSelectedRunWorker") as old_worker,
        patch.object(plot_actions, "load_by_guid_read_only") as dataset_loader,
    ):
        harness.updateSelected("guid-7")
    old_worker.assert_not_called()
    dataset_loader.assert_not_called()
    assert harness.run_selection.dataset is None
    assert not harness.databaseDetailThreadPool.started
    assert bridge.selections == (["guid-7"] if bridge_available else [])
    if not bridge_available:
        assert any("coordinator is unavailable" in str(event) for event in harness.infoBox.events)


@pytest.mark.parametrize("mode", [
    database_actions.TRUSTED_LIVE_MODE, database_actions.SNAPSHOT_FALLBACK_MODE,
])
@pytest.mark.parametrize("signals_blocked", [False, True])
@pytest.mark.parametrize("late_setter", [False, True])
def test_selection_reentered_from_run_id_update_keeps_newest_publication(mode, signals_blocked, late_setter):
    instance = _instance("reentrant-selection-control.db", (4, 7))
    harness = _SelectionHarness(
        instance, _FakeService(instance), mode=mode,
        publish=lambda guid: harness.infoBox.set_trusted_run_detail({"guid": guid}),
    )

    class ReentrantField(_Field):
        def setText(self, value):
            if not late_setter:
                super().setText(value)
            if str(value) == "7":
                harness.RunList = _SelectionRunList(8, "guid-8")
                harness.updateSelected("guid-8")
            if late_setter:
                super().setText(value)

    harness.run_idBox = ReentrantField()
    harness.run_idBox.blockSignals(signals_blocked)
    with patch.object(database_actions, "database_instance", return_value=instance):
        harness.updateSelected("guid-7")

    assert harness.run_selection.guid == "guid-8"
    assert harness.run_selection.run_id == 8
    assert harness.run_idBox.text() == "8"
    assert harness.run_idBox.signals_blocked is signals_blocked
    assert harness.infoBox.visible[1]["guid"] == "guid-8"
    if mode == database_actions.TRUSTED_LIVE_MODE:
        assert harness.infoBox.visible[0] == "detail"
    assert harness.released_datasets == 2
    assert harness.bridge.selections == (
        ["guid-8"] if mode == database_actions.TRUSTED_LIVE_MODE else []
    )
    assert not harness.databaseDetailThreadPool.started


@pytest.mark.parametrize("mode", [
    database_actions.TRUSTED_LIVE_MODE, database_actions.SNAPSHOT_FALLBACK_MODE,
])
@pytest.mark.parametrize("signals_blocked", [False, True])
def test_selection_restores_signal_state_when_run_id_update_fails(mode, signals_blocked):
    instance = _instance("failed-selection-control.db", (4, 7))
    harness = _SelectionHarness(instance, _FakeService(instance), mode=mode)
    harness.run_idBox.blockSignals(signals_blocked)
    with (
        patch.object(database_actions, "database_instance", return_value=instance),
        patch.object(harness.run_idBox, "setText", side_effect=RuntimeError("control failed")),
        pytest.raises(RuntimeError, match="control failed"),
    ):
        harness.updateSelected("guid-7")

    assert harness.run_idBox.signals_blocked is signals_blocked
    assert harness.released_datasets == 1
    assert harness.infoBox.events == []
    assert harness.bridge.selections == []


@pytest.mark.parametrize("sidecar", ["", "-wal", "-shm"])
def test_trusted_selection_checks_source_before_bridge_handoff(tmp_path, sidecar):
    database_path = tmp_path / "selected.db"
    database_path.write_bytes(b"original source")
    artifact = database_path if not sidecar else database_path.with_name(database_path.name + sidecar)
    if sidecar:
        artifact.write_bytes(b"original sidecar")
    accepted = database_instance(database_path)
    harness = _SelectionHarness(accepted, _FakeService(accepted))
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"different source")
    replacement.replace(artifact)

    harness.updateSelected("guid-7")

    assert harness.reloads == [logical_database_path(database_path)]
    assert harness.bridge.selections == []


class _TrustedPreviewBoundaryHarness(
    _LifecycleHarness,
    plot_actions.PlotActionsMixin,
    run_controls.RunControlsMixin,
):
    """Use the real run-list/details widgets around fake Stage 4 workers."""

    def _sync_empty_state(self) -> None:
        """Keep lifecycle accounting when combining the real control mixins."""
        _LifecycleHarness._sync_empty_state(self)

    def __init__(self, instance: DatabaseInstance, service: _FakeService) -> None:
        super().__init__(instance, service)
        runs = {1: {"guid": "guid-a", "run_timestamp": 1.0}}
        self.RunList = treeWidgets.RunList()
        self.RunList.addRuns(runs)
        self.infoBox = treeWidgets.moreInfo(preview_size=80)
        self.infoBox.preview.set_database_runs("", {})
        self.RunList.selected.connect(lambda guid: self.updateSelected(guid))
        self.RunList.nonSingleSelection.connect(
            lambda: self.clear_non_single_run_selection()
        )
        self.RunList.verticalScrollBar().valueChanged.connect(
            lambda _value: self._run_table_view_changed()
        )
        self.databaseDetailThreadPool = _ThreadPool()
        seed_run_selection(self, run_id=None, guid=None, dataset=None, dataset_key=None)

    def select_default_run(self) -> None:
        database_actions.DatabaseActionsMixin.select_default_run(self)

    def dispose(self) -> None:
        self.infoBox.preview.shutdown()
        self.RunList.deleteLater()
        self.infoBox.deleteLater()
        qtw.QApplication.sendPostedEvents(
            None,
            QtCore.QEvent.Type.DeferredDelete,
        )
        qtw.QApplication.processEvents()


class _ActionRunList:
    def __init__(self, run_id: int, guid: str) -> None:
        self.runs = {
            run_id: {
                "guid": guid,
                "measure_parameters": ("signal",),
            }
        }

    def metadata_for_id(self, run_id):
        return dict(self.runs.get(run_id, {}))

    def all_run_metadata(self):
        return dict(self.runs)

    def metadata_for_guid(self, guid: str):
        return dict(self.runs.get(self.run_id_for_guid(guid), {}))

    def run_id_for_guid(self, guid: str):
        for run_id, metadata in self.runs.items():
            if metadata["guid"] == guid:
                return run_id
        return None


class _ActionConnection:
    def __init__(self) -> None:
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


class _ActionParameter:
    name = "signal"
    depends_on = "gate"
    depends_on_ = ("gate",)


class _ActionDataset:
    def __init__(self, guid: str, run_id: int) -> None:
        self.guid = guid
        self.run_id = run_id
        self.conn = _ActionConnection()
        self.parameter = _ActionParameter()

    def get_parameters(self):
        return [self.parameter]

    @staticmethod
    def get_parameter_data(parameter_name: str):
        assert parameter_name == "signal"
        return {
            "signal": {
                "gate": [0.0, 1.0],
                "signal": [10.0, 11.0],
            }
        }


class _TrustedActionHarness(RunActionHost, plot_actions.PlotActionsMixin):
    committed_reader = database_actions.DatabaseActionsMixin.committed_reader

    def __init__(
        self,
        instance: DatabaseInstance,
        service: _FakeService,
        guid: str,
    ) -> None:
        self.fileTextbox = _Field(instance.logical_path)
        self.measurementBox = _Field("*")
        self._loaded_database_instance = instance
        self._database_access_mode = database_actions.TRUSTED_LIVE_MODE
        self._trusted_read_service = service
        seed_run_selection(self, run_id=7, guid=guid, dataset=None, dataset_key=None)
        self.dataset_holder = registry_for(self)
        self.RunList = _ActionRunList(7, guid)
        self.plot_launches = plot_actions.PlotLaunches(QtCore.QObject(), lambda: None)
        self.windows = []
        self.infoBox = SimpleNamespace(
            preview=SimpleNamespace(request_guids=lambda _guids: None)
        )
        self.spinBox = SimpleNamespace(value=lambda: 1.0)
        self.status_messages = []
        self.error_messages = []
        self.opened = []
        self.export_filename = "trusted-export.csv"

    def reload_if_database_instance_changed(self, database_path: str) -> bool:
        return False

    def openWin(
        self,
        widget,
        dataset,
        parameter,
        *,
        dataset_key,
        **kwargs,
    ) -> None:
        self.opened.append((widget, dataset, parameter, dataset_key, kwargs))

    def _choose_csv_export_filename(self, _default_name: str) -> str:
        return self.export_filename

    def post_admin(self) -> None:
        return None

    def show_status(self, message: str, timeout: int = 5000) -> None:
        self.status_messages.append((message, timeout))

    def show_error(self, title: str, message: str, details=None) -> None:
        self.error_messages.append((title, message, details))


class _DelayedJob:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.cancelled = threading.Event()


class _DelayedSupervisor:
    """Supervisor fake whose query, cancellation, and close all pause."""

    def __init__(self, instance: DatabaseInstance) -> None:
        self.database_instance = instance
        self.incarnation = 1
        self.helper_pid = 41_041
        self.helper_alive = True
        self.query_entered = threading.Event()
        self.cancel_entered = threading.Event()
        self.cancel_release = threading.Event()
        self.close_entered = threading.Event()
        self.close_release = threading.Event()
        self.job = None

    def submit_query(self, *_args, **_kwargs) -> _DelayedJob:
        self.job = _DelayedJob()
        return self.job

    def wait(self, job: _DelayedJob, *, timeout=None):
        del timeout
        self.query_entered.set()
        if not job.release.wait(5):
            raise AssertionError("delayed trusted query was not released")
        if job.cancelled.is_set():
            raise TrustedLiveCancelledError("delayed trusted query cancelled")
        return TrustedQueryResult(("value",), ((1,),))

    def cancel(self, job: _DelayedJob) -> bool:
        self.cancel_entered.set()
        job.cancelled.set()
        job.release.set()
        if not self.cancel_release.wait(5):
            raise AssertionError("delayed trusted cancellation was not released")
        return True

    def close(self) -> None:
        self.close_entered.set()
        if not self.close_release.wait(5):
            raise AssertionError("delayed trusted close was not released")
        self.helper_alive = False


class _DelayedAdapter:
    def __init__(self, executor, _database_path: str) -> None:
        self.executor = executor

    def bind_executor(self, executor) -> None:
        self.executor = executor

    def bootstrap(self) -> TrustedBootstrapResult:
        self.executor.query("delayed-query")
        return TrustedBootstrapResult(1, 1, 1)


def _wait_for_gui_event(event: threading.Event, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not event.is_set() and time.monotonic() < deadline:
        QtTest.QTest.qWait(5)
    assert event.is_set()


def _assert_gui_timer_advances(
    ticks: list[float], blocked_release: threading.Event
) -> None:
    assert not blocked_release.is_set()
    previous = len(ticks)
    # Timer delivery can be delayed on a busy runner. Keep pumping events until
    # a fresh tick arrives, while the worker's release gate remains closed.
    deadline = time.monotonic() + 2.0
    while len(ticks) == previous and time.monotonic() < deadline:
        QtTest.QTest.qWait(5)
    assert not blocked_release.is_set()
    assert len(ticks) > previous


def _sidecar_swap_fixture(tmp_path, name: str):
    database_path = tmp_path / f"{name}.db"
    wal_path = tmp_path / f"{name}.db-wal"
    replacement_wal = tmp_path / f"{name}.replacement-wal"
    database_path.write_bytes(b"main")
    wal_path.write_bytes(b"accepted wal")
    replacement_wal.write_bytes(b"replacement wal")
    return database_path, wal_path, replacement_wal, database_instance(database_path)


@pytest.mark.parametrize("mode", [None, "unknown-reader-mode"])
def test_unknown_selection_modes_never_materialize_dataset(mode):
    instance = _instance("unknown.db", (1, 7))
    harness = _SelectionHarness(instance, _FakeService(instance), mode=mode)
    with patch.object(plot_actions, "load_by_guid_read_only") as loader:
        harness.updateSelected("guid-7")
    loader.assert_not_called()
    assert harness.errors[0][0] == "Selection Unavailable"
    assert not harness.bridge.selections
    assert harness.run_selection.guid is None


def test_snapshot_selection_is_basic_only_and_starts_no_detail_snapshot(tmp_path):
    database_path = tmp_path / "snapshot-selection.db"
    database_path.write_bytes(b"snapshot selection identity")
    instance = database_instance(database_path)
    harness = _SelectionHarness(
        instance, _FakeService(instance), mode=database_actions.SNAPSHOT_FALLBACK_MODE,
    )

    forbidden = AssertionError("selection dispatch performed eager database I/O")
    with (
        patch.object(
            database_workers,
            "DatabaseSelectedRunWorker",
            side_effect=forbidden,
        ) as selected_worker,
        patch.object(database_actions, "database_instance", return_value=instance),
        patch.object(
            harness.databaseDetailThreadPool,
            "start",
            side_effect=forbidden,
        ) as detail_pool_start,
        patch.object(
            plot_actions,
            "load_by_guid_read_only",
            side_effect=forbidden,
        ) as dataset_loader,
        patch.object(
            database_module,
            "get_snapshot_selected_run_detail",
            side_effect=forbidden,
        ) as detail_reader,
        patch.object(
            read_sql_module,
            "_read_only_connection",
            side_effect=forbidden,
        ) as retained_reader,
        patch.object(
            readonly_module,
            "_prepare_read_target",
            side_effect=forbidden,
        ) as snapshot_prep,
        patch.object(
            read_sql_module,
            "qcodes_read_only_connection",
            side_effect=forbidden,
        ) as qcodes_opener,
        patch.object(
            read_sql_module,
            "sqlite_read_only_connection",
            side_effect=forbidden,
        ) as sqlite_opener,
        patch.object(
            treeWidgets,
            "sqlite_read_only_connection",
            side_effect=forbidden,
            create=True,
        ) as widget_opener,
    ):
        harness.updateSelected("guid-7")

        assert not harness.bridge.selections
        assert harness.run_selection.guid == "guid-7"
        assert harness.infoBox.events == [
            (
                "snapshot-unavailable",
                {
                    "run_id": 7,
                    "guid": "guid-7",
                    "name": "trusted run",
                    "result_count": 12,
                },
            )
        ]
        assert harness.run_selection.dataset is None
        assert harness.run_selection.dataset_key is None
        assert harness.prioritized == [[7]]
        selected_worker.assert_not_called()
        detail_pool_start.assert_not_called()
        dataset_loader.assert_not_called()
        detail_reader.assert_not_called()
        retained_reader.assert_not_called()
        snapshot_prep.assert_not_called()
        qcodes_opener.assert_not_called()
        sqlite_opener.assert_not_called()
        widget_opener.assert_not_called()
    assert harness.status_messages[-1][0] == "Selected run 7."


def test_snapshot_basic_only_publication_restores_reentrant_selection():
    instance = _instance("reentrant-snapshot-basic.db", (4, 7))

    class TwoRunList:
        def __init__(self):
            self.items = {
                guid: SimpleNamespace(
                    run_metadata={
                        "run_id": run_id,
                        "guid": guid,
                        "result_count": run_id,
                    }
                )
                for run_id, guid in ((7, "guid-7"), (8, "guid-8"))
            }
            self.updated = []

        def metadata_for_guid(self, guid):
            return dict(self.items[guid].run_metadata) if guid in self.items else {}

        def run_id_for_guid(self, guid):
            return self.metadata_for_guid(guid).get("run_id")

        def updateRuns(self, runs):
            self.updated.append(dict(runs))

    class ReentrantInfoBox:
        def __init__(self):
            self.harness = None
            self.reentered = False
            self.visible = None

        def set_snapshot_run_unavailable(self, run):
            guid = str(run["guid"])
            if guid == "guid-7" and not self.reentered:
                self.reentered = True
                self.harness.updateSelected("guid-8")
            # Simulate A's setter resuming after B has finished rendering.
            self.visible = ("snapshot-unavailable", guid)

        def clear(self):
            self.visible = None

    harness = _SelectionHarness(
        instance, _FakeService(instance), mode=database_actions.SNAPSHOT_FALLBACK_MODE,
    )
    harness.RunList = TwoRunList()
    harness.infoBox = ReentrantInfoBox()
    harness.infoBox.harness = harness

    with (
        patch.object(database_actions, "database_instance", return_value=instance),
        patch.object(
            database_workers,
            "DatabaseSelectedRunWorker",
            side_effect=AssertionError("fallback selection started detail work"),
        ) as selected_worker,
        patch.object(
            harness.databaseDetailThreadPool,
            "start",
            side_effect=AssertionError("fallback selection started a worker"),
        ) as pool_start,
    ):
        harness.updateSelected("guid-7")

    selected_worker.assert_not_called()
    pool_start.assert_not_called()
    assert harness.infoBox.reentered
    assert harness.run_selection.guid == "guid-8"
    assert harness.run_selection.run_id == 8
    assert harness.infoBox.visible == ("snapshot-unavailable", "guid-8")


def test_typed_run_id_clears_guid_and_invalidates_selected_publication():
    class RunList:
        def __init__(self) -> None:
            self.signals_blocked = False
            self.selection_cleared = False

        def blockSignals(self, blocked: bool) -> bool:
            previous = self.signals_blocked
            self.signals_blocked = bool(blocked)
            return previous

        def clearSelection(self) -> None:
            self.selection_cleared = True

    class InfoBox:
        def __init__(self) -> None:
            self.events = []

        def clear(self) -> None:
            self.events.append("clear")

        def set_trusted_run_error(self, *_args) -> None:
            self.events.append("stale error")

    class Harness(RunActionHost):
        update_run_id = run_controls.RunControlsMixin.update_run_id
        _defer_trusted_plot_action = (
            plot_actions.PlotActionsMixin._defer_trusted_plot_action
        )
        open_selected_run_all = plot_actions.PlotActionsMixin.open_selected_run_all

        def __init__(self) -> None:
            self.RunList = RunList()
            self.infoBox = InfoBox()
            seed_run_selection(
                self,
                run_id=1,
                guid="guid-a",
                dataset=object(),
                dataset_key=object(),
            )
            self.fileTextbox = _Field("typed.db")
            self.opened = []
            self.status_messages = []

        def openPlot(self, guid) -> None:
            self.opened.append(guid)

        def show_status(self, message: str, timeout: int = 5000) -> None:
            self.status_messages.append((message, timeout))

    harness = Harness()

    original = harness.run_selection.generation
    harness.update_run_id("2")
    harness.open_selected_run_all()

    assert not harness.run_selection.is_current(original)
    assert harness.run_selection.guid is None
    assert harness.run_selection.run_id == 2
    assert harness.run_selection.dataset is None
    assert harness.run_selection.dataset_key is None
    assert harness.RunList.selection_cleared
    assert harness.infoBox.events == ["clear"]
    assert harness.opened == []
    assert "Select a run" in harness.status_messages[-1][0]


@pytest.mark.parametrize(
    "later_sidecars",
    [frozenset({(2, 12)}), frozenset()],
    ids=["replacement", "removal"],
)
def test_new_sidecar_baseline_rejects_its_later_replacement_or_removal(
    later_sidecars,
):
    path = logical_database_path("sidecar-baseline.db")
    accepted = DatabaseInstance(path, path, (1, 7))
    first_wal = DatabaseInstance(
        path,
        path,
        (1, 7),
        sidecar_identities=frozenset({(2, 11)}),
    )
    later = DatabaseInstance(
        path,
        path,
        (1, 7),
        sidecar_identities=later_sidecars,
    )
    harness = _SelectionHarness(accepted, _FakeService(accepted))

    with patch.object(
        database_actions,
        "database_instance",
        return_value=first_wal,
    ):
        assert not harness.reload_if_database_instance_changed(path)

    assert harness._loaded_database_instance == first_wal

    with patch.object(
        database_actions,
        "database_instance",
        return_value=later,
    ):
        assert harness.reload_if_database_instance_changed(path)

    assert harness.reloads == [path]


@pytest.mark.parametrize(
    ("callback_name", "expensive"),
    [("database_detail_batch_ready", False), ("database_expensive_detail_batch_ready", True)],
)
@pytest.mark.parametrize("worker_instance_bound", [True, False])
def test_trusted_detail_callback_rechecks_after_row_publication(
    tmp_path,
    callback_name,
    expensive,
    worker_instance_bound,
):
    database_path, wal_path, replacement_wal, accepted = _sidecar_swap_fixture(
        tmp_path,
        callback_name,
    )

    class Harness(database_actions.DatabaseActionsMixin, IdleShutdown):
        def __init__(self):
            run_selection(self)
            self.detail_ui = ControlledDetailUi(self)
            seed_load(self, detail_ui=self.detail_ui)
            self.fileTextbox = _Field(str(database_path))
            self._loaded_database_instance = accepted
            self._snapshot_setpoint_summary_cache = {"old": object()}
            self.RunList = _DiscardableRunList()
            self.run_idBox = _Field("7")
            self.measurementBox = _Field("old")
            self.infoBox = _LifecycleInfoBox(str(database_path), {})
            self.applied = []
            self.reloads = []

        def apply_database_detail_batch(self, runs) -> None:
            self.applied.append(dict(runs))
            self.RunList.visible = dict(runs)
            replacement_wal.replace(wal_path)

        def _reload_replaced_database(self, database_path: str) -> None:
            self.reloads.append(database_path)

    harness = Harness()
    runs = {7: {"guid": "guid-7", "result_count": 12}}

    instance = accepted if worker_instance_bound else None
    assert harness.database_details.start(str(database_path), [7], instance, expensive=expensive)
    harness.detail_ui.submitted[0].publish(runs)

    assert harness.applied == [runs]
    assert harness.RunList.visible == {}
    assert harness._snapshot_setpoint_summary_cache == {}
    assert not harness.RunList.signals_blocked
    assert harness.reloads == [str(database_path)]


def test_trusted_refresh_callback_rechecks_after_final_view_publication(tmp_path):
    database_path, wal_path, replacement_wal, accepted = _sidecar_swap_fixture(
        tmp_path,
        "refresh-final-callback",
    )

    class Harness(database_actions.DatabaseActionsMixin, IdleShutdown):
        def __init__(self):
            run_selection(self)
            seed_load(self)
            self.fileTextbox = _Field(str(database_path))
            self._loaded_database_instance = accepted
            self._snapshot_setpoint_summary_cache = {"old": object()}
            self.refresh = start_refresh(self, object(), instance=accepted)
            self.RunList = _DiscardableRunList()
            self.run_idBox = _Field("7")
            self.measurementBox = _Field("old")
            self.infoBox = _LifecycleInfoBox(str(database_path), {})
            self.applied = []
            self.reloads = []

        def _apply_database_refresh_result(self, new_runs, statuses, **_kwargs) -> None:
            self.applied.append((dict(new_runs), dict(statuses)))
            self.RunList.visible = {
                **dict(new_runs),
                "statuses": dict(statuses),
            }
            replacement_wal.replace(wal_path)

        def _reload_replaced_database(self, database_path: str) -> None:
            self.reloads.append(database_path)

    harness = Harness()
    new_runs = {8: {"guid": "guid-8"}}
    statuses = {"guid-7": {"result_count": 13}}

    harness.database_refresh_finished(
        harness.refresh.generation,
        str(database_path),
        new_runs,
        statuses,
        None,
    )

    assert harness.applied == [(new_runs, statuses)]
    assert harness.RunList.visible == {}
    assert harness._snapshot_setpoint_summary_cache == {}
    assert not harness.RunList.signals_blocked
    assert harness.reloads == [str(database_path)]
    assert not harness.refresh.active


def test_trusted_selection_never_falls_through_for_missing_or_malformed_rows():
    instance = _instance("selected.db", (1, 7))
    harness = _SelectionHarness(instance, _FakeService(instance))

    with (
        patch.object(database_actions, "database_instance", return_value=instance),
        patch.object(plot_actions, "load_by_guid_read_only",
                     side_effect=AssertionError("trusted selection reached snapshot DataSet I/O")) as load_dataset,
    ):
        harness.updateSelected("missing-guid")
        harness.RunList.run_id = "not-a-run-id"
        harness.updateSelected("guid-7")

    load_dataset.assert_not_called()
    assert harness.run_selection.dataset is not None
    assert harness.status_messages == []


@pytest.mark.parametrize("unusable_state", ["closing", "closed"])
def test_lost_trusted_service_cannot_start_snapshot_detail_workers(unusable_state):
    instance = _instance("details.db", (1, 8))
    service = _FakeService(instance)
    setattr(service, unusable_state, True)

    class Harness(database_actions.DatabaseActionsMixin, IdleShutdown):
        def __init__(self) -> None:
            seed_load(self)
            self._database_access_mode = database_actions.TRUSTED_LIVE_MODE
            self._loaded_database_instance = instance
            self._trusted_read_service = service
            self.error_messages = []

        def show_error(self, title: str, message: str, details=None) -> None:
            self.error_messages.append((title, message, details))

    harness = Harness()
    with (
        patch.object(detail_ui, "DatabaseDetailWorker") as cheap_worker,
        patch.object(
            detail_ui,
            "DatabaseExpensiveDetailWorker",
        ) as expensive_worker,
    ):
        harness._start_database_detail_load(
            instance.logical_path,
            {1: {"guid": "guid-1"}},
        )

    cheap_worker.assert_not_called()
    expensive_worker.assert_not_called()
    assert not harness.database_details.active
    # Trusted enrichment belongs to the bridge; the snapshot worker entry
    # point stays inert even when the accepted service is unavailable.
    assert harness.error_messages == []


def test_retired_service_is_owned_until_broker_threads_really_exit():
    instance = _instance("retiring.db", (1, 9))
    control_body_done = threading.Event()
    release_control_thread = threading.Event()
    original_control_loop = TrustedLiveReadService._control_loop

    def held_control_loop(service) -> None:
        original_control_loop(service)
        control_body_done.set()
        release_control_thread.wait(3)

    service = None
    try:
        with patch.object(
            TrustedLiveReadService,
            "_control_loop",
            held_control_loop,
        ):
            service = TrustedLiveReadService(
                instance.logical_path,
                expected_database_instance=instance,
            )
        owner = ReaderRetirement(lambda _: False, QtCore.QTimer())
        owner.retire(service)
        assert control_body_done.wait(2)
        assert service.closed
        assert not service.wait_closed(0)

        owner.reap()
        assert owner.services == {service}

        release_control_thread.set()
        assert service.wait_closed(2)
        owner.reap()
        assert owner.services == set()
    finally:
        release_control_thread.set()
        if service is not None:
            service.close_async()
            assert service.wait_closed(3)


def test_runtime_reaper_releases_delayed_quarantine_without_database_switch():
    class DelayedService:
        def __init__(self) -> None:
            self.closed = False
            self.close_async_calls = 0
            self.wait_timeouts = []

        def close_async(self) -> None:
            self.close_async_calls += 1

        def wait_closed(self, timeout: float) -> bool:
            self.wait_timeouts.append(timeout)
            return self.closed

    service = DelayedService()
    timer = QtCore.QTimer()
    timer.setInterval(5)
    owner = ReaderRetirement(lambda _: False, timer)
    owner.retire(service)
    assert timer.isActive()
    assert owner.services == {service}

    QtCore.QTimer.singleShot(20, lambda: setattr(service, "closed", True))
    deadline = time.monotonic() + 1.0
    while owner.services and time.monotonic() < deadline:
        qtw.QApplication.processEvents()
        QtTest.QTest.qWait(5)

    assert owner.services == set()
    assert not timer.isActive()
    assert service.close_async_calls == 1
    assert service.wait_timeouts
    assert set(service.wait_timeouts) == {0}


def test_service_survives_a_switch_during_first_plot_construction():
    service = _FakeService(_instance("building.db", (1, 1)))
    owner = SimpleNamespace()
    owner.dataset_holder = registry_for(owner)
    key = DatasetKey("building.db", "run")
    retirement = ReaderRetirement(owner.dataset_holder.retains_service, QtCore.QTimer())
    with owner.dataset_holder.constructing(key, SimpleNamespace(service=service)):
        retirement.retire(service)
        retirement.reap()
        assert service.close_async_calls == 0
    owner.dataset_holder.release(key, lambda: 0)
    retirement.reap()
    assert service.close_async_calls == 1


@pytest.mark.parametrize("force", [False, True])
def test_plot_retained_service_closes_once_when_released_or_forced(force):
    service = _FakeService(_instance("plot-source.db", (1, 1)))
    owner = SimpleNamespace()
    key = DatasetKey("plot-source.db", "run")
    owner.dataset_holder = registry_for(owner, {key: SimpleNamespace(service=service)})
    retirement = ReaderRetirement(owner.dataset_holder.retains_service, QtCore.QTimer())

    retirement.retire(service)
    assert service in retirement.services
    assert service.close_async_calls == 0
    if force:
        retirement.retire(service, force=True)
    else:
        owner.dataset_holder.release(key, lambda: 0)
        retirement.reap()
    assert service.close_async_calls == 1

    # Replacement recovery and shutdown can both retire the same broker.
    retirement.retire(service, force=True)
    retirement.reap()
    assert service.close_async_calls == 1


def test_retirement_retries_a_failed_close_before_waiting(monkeypatch):
    previous = _FakeService(_instance("previous.db", (1, 1)))
    current = _FakeService(_instance("current.db", (1, 2)))
    window = _LifecycleHarness(current.database_instance, current)
    calls = []

    def close():
        calls.append("close")
        if len(calls) == 1:
            raise RuntimeError("failed before starting close")

    def wait(timeout):
        assert timeout == 0
        calls.append("wait")
        return calls.count("close") == 2

    monkeypatch.setattr(previous, "close_async", close)
    monkeypatch.setattr(previous, "wait_closed", wait)
    with pytest.raises(RuntimeError, match="failed before"):
        window.retire_database_reader(previous, force=True)
    assert previous in ShutdownResources(window).read_services()
    window.reader_retirement.reap()
    assert calls == ["close", "close", "wait"]
    assert ShutdownResources(window).read_services() == {current}


def test_close_failure_leaves_view_empty_and_every_reader_owned(monkeypatch):
    active = _FakeService(_instance("active.db", (1, 1)))
    pending = _FakeService(_instance("pending.db", (1, 2)))
    window = _LifecycleHarness(active.database_instance, active)
    seed_load(window, pending_services={5: pending})

    def fail_close():
        raise RuntimeError("injected close failure")

    monkeypatch.setattr(active, "close_async", fail_close)
    with pytest.raises(ExceptionGroup, match="Database reader retirement failed"):
        window.close_database(status=False)
    assert not window.fileTextbox.text()
    assert not window.RunList.all_run_metadata()
    assert window.committed_reader is None
    assert window.reader_retirement.services == {active, pending}
    assert pending.close_async_calls == 1
    assert "injected close failure" in window.reader_retirement.diagnostics[0]


def test_active_service_is_retained_until_pending_database_succeeds():
    instance_a = _instance("database-a.db", (1, 1))
    instance_b = _instance("database-b.db", (1, 2))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    configured_paths = []

    instances = {
        instance_a.logical_path: instance_a,
        instance_b.logical_path: instance_b,
    }

    def observed_instance(path):
        return instances[logical_database_path(path)]

    with (
        patch.object(
            database_actions, "get_DB_location", return_value=instance_a.logical_path
        ),
        patch.object(
            database_actions, "database_instance", side_effect=observed_instance
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(
            database_actions,
            "set_qcodes_database_location",
            side_effect=configured_paths.append,
        ),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance_b.logical_path)
        generation = harness.database_load_generation

        assert harness._trusted_read_service is service_a
        assert service_a.close_async_calls == 0
        assert harness._pending_trusted_read_services == {generation: service_b}
        assert harness.fileTextbox.text() == instance_a.logical_path

        service_b.accepted = True
        new_runs = {9: {"guid": "guid-b", "run_timestamp": 9.0}}
        harness.database_load_finished(
            generation,
            instance_b.logical_path,
            new_runs,
            None,
            worker_b,
        )

    assert harness._trusted_read_service is service_b
    assert harness._pending_trusted_read_services == {}
    assert service_b.close_async_calls == 0
    assert service_a.close_async_calls == 1
    assert service_a in harness.reader_retirement.services
    assert harness.fileTextbox.text() == instance_b.logical_path
    assert harness.RunList.runs == new_runs
    assert harness.infoBox.preview.database_runs == ("", {})
    assert configured_paths == [instance_b.logical_path]
    assert harness.detail_loads == [(instance_b.logical_path, new_runs)]


def test_trusted_service_accepts_exact_shm_appearing_during_open():
    path = logical_database_path("database-shm.db")
    pre_open = DatabaseInstance(path, path, (1, 2))
    post_open = DatabaseInstance(
        path,
        path,
        (1, 2),
        sidecar_identities=frozenset({(2, 11)}),
    )
    service = _FakeService(pre_open)
    harness = _LifecycleHarness(post_open, service)

    assert harness.active_trusted_service_for_instance(post_open) is service


def test_pending_load_accepts_shm_then_wal_appearing_during_publication():
    instance_a = _instance("database-a.db", (1, 1))
    path_b = logical_database_path("database-b-shm.db")
    instance_b_pre_open = DatabaseInstance(path_b, path_b, (1, 2))
    instance_b_post_open = DatabaseInstance(
        path_b,
        path_b,
        (1, 2),
        sidecar_identities=frozenset({(2, 11)}),
    )
    instance_b_during_publication = DatabaseInstance(
        path_b,
        path_b,
        (1, 2),
        sidecar_identities=frozenset({(2, 11), (2, 12)}),
    )
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b_pre_open, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    b_observations = iter(
        (
            instance_b_pre_open,
            instance_b_post_open,
            instance_b_during_publication,
            instance_b_during_publication,
        )
    )

    def observed_instance(path):
        if logical_database_path(path) == instance_a.logical_path:
            return instance_a
        return next(b_observations)

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance_a.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=observed_instance,
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(database_actions, "set_qcodes_database_location"),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(path_b)
        generation = harness.database_load_generation
        service_b.accepted = True
        new_runs = {9: {"guid": "guid-b", "run_timestamp": 9.0}}
        harness.database_load_finished(
            generation,
            path_b,
            new_runs,
            None,
            worker_b,
        )

    assert harness._trusted_read_service is service_b
    assert harness._loaded_database_instance == instance_b_post_open
    assert service_b.close_async_calls == 0
    assert service_a.close_async_calls == 1
    assert harness.RunList.runs == new_runs


@pytest.mark.parametrize(
    "later_sidecars",
    (frozenset(), frozenset({(2, 12)})),
    ids=("removed", "replaced"),
)
def test_pending_load_rejects_accepted_sidecar_change_before_gui_publication(
    later_sidecars,
):
    instance_a = _instance("database-a.db", (1, 1))
    path_b = logical_database_path("database-b-callback-sidecar.db")
    instance_b_accepted = DatabaseInstance(
        path_b,
        path_b,
        (1, 2),
        sidecar_identities=frozenset({(2, 11)}),
    )
    instance_b_changed = DatabaseInstance(
        path_b,
        path_b,
        (1, 2),
        sidecar_identities=later_sidecars,
    )
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b_accepted, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    b_observations = iter((instance_b_accepted, instance_b_changed))
    retry_callbacks = []

    def observed_instance(path):
        if logical_database_path(path) == instance_a.logical_path:
            return instance_a
        return next(b_observations)

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance_a.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=observed_instance,
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(
            database_actions.QtCore.QTimer,
            "singleShot",
            side_effect=lambda _delay, callback: retry_callbacks.append(callback),
        ),
        patch.object(database_actions, "set_qcodes_database_location") as configure,
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(path_b)
        generation = harness.database_load_generation
        service_b.accepted = True
        harness.database_load_finished(
            generation,
            path_b,
            {9: {"guid": "stale-guid-b", "run_timestamp": 9.0}},
            None,
            worker_b,
        )

    configure.assert_not_called()
    assert harness._trusted_read_service is service_a
    assert harness._loaded_database_instance == instance_a
    assert harness.fileTextbox.text() == instance_a.logical_path
    assert harness.RunList.all_run_metadata() == {
        1: {"guid": "guid-a", "run_timestamp": 1.0},
    }
    assert service_a.close_async_calls == 0
    assert service_b.close_async_calls == 1
    assert service_b in harness.reader_retirement.services
    assert len(retry_callbacks) == 1


def test_pending_load_rejects_sidecar_swap_after_staging():
    instance_a = _instance("database-a.db", (1, 1))
    path_b = logical_database_path("database-b-sidecar-swap.db")
    instance_b_accepted = DatabaseInstance(path_b, path_b, (1, 2))
    instance_b_staged = DatabaseInstance(
        path_b,
        path_b,
        (1, 2),
        sidecar_identities=frozenset({(2, 11)}),
    )
    instance_b_swapped = DatabaseInstance(
        path_b,
        path_b,
        (1, 2),
        sidecar_identities=frozenset({(2, 12)}),
    )
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b_accepted, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    b_observations = iter(
        (
            instance_b_accepted,
            instance_b_accepted,
            instance_b_staged,
            instance_b_swapped,
        )
    )

    def observed_instance(path):
        if logical_database_path(path) == instance_a.logical_path:
            return instance_a
        return next(b_observations)

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance_a.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=observed_instance,
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(database_actions, "set_qcodes_database_location"),
        patch.object(database_actions, "log_event"),
        patch.object(harness, "_reload_replaced_database") as reload_replaced,
    ):
        assert harness.load_file(path_b)
        generation = harness.database_load_generation
        service_b.accepted = True
        harness.database_load_finished(
            generation,
            path_b,
            {9: {"guid": "guid-b", "run_timestamp": 9.0}},
            None,
            worker_b,
        )

    reload_replaced.assert_called_once_with(
        path_b,
        generation_recovery=False,
    )
    assert harness._loaded_database_instance == instance_b_staged


def test_trusted_same_instance_shortcut_preserves_derived_preview_binding():
    instance = _instance("database-a.db", (1, 1))
    service = _FakeService(instance)
    harness = _LifecycleHarness(instance, service)
    retained_preview_state = ("trusted-derived-owned", {1: {"guid": "guid-a"}})
    harness.infoBox.preview.database_runs = retained_preview_state

    class ActiveBridge:
        def __init__(self) -> None:
            self.coordinator = object()
            self.refreshes = []

        def refresh_active_database(self, database, runs, active_service) -> bool:
            self.refreshes.append((database, dict(runs), active_service))
            return True

    bridge = ActiveBridge()
    harness._trusted_derived_bridge = bridge

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            return_value=instance,
        ),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance.logical_path)

    assert harness.databaseLoadThreadPool.started == []
    assert harness.infoBox.preview.database_runs is retained_preview_state
    assert bridge.refreshes == [(instance, harness.RunList.runs, service)]
    assert service.close_async_calls == 0


def test_cancelled_forced_same_instance_load_does_not_mutate_active_adapter():
    instance = _instance("database-a.db", (1, 1))
    active_service = _FakeService(instance)
    active_service.adapter_cache = {1: "committed selected-run detail"}
    active_service.adapter_cursor = 17
    pending_service = _FakeService(instance, accepted=False)
    pending_service.adapter_cache = {2: "tentative detail"}
    pending_service.adapter_cursor = 23
    harness = _LifecycleHarness(instance, active_service)

    def make_worker(*_args, trusted_service=None, **_kwargs):
        return _FakeLoadWorker(trusted_service or pending_service)

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            return_value=instance,
        ),
        patch.object(load_ui, "DatabaseLoadWorker", side_effect=make_worker),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance.logical_path, force=True)
        generation = harness.database_load_generation
        worker = harness.databaseLoadThreadPool.started[0]
        assert worker.trusted_service is pending_service
        assert harness._pending_trusted_read_services == {
            generation: pending_service,
        }
        assert harness._database_load_state.owns_trusted_service is True

        # Model the destructive reset performed by submit_bootstrap().  It is
        # safe only because the worker owns an isolated pending adapter.
        worker.trusted_service.adapter_cache.clear()
        worker.trusted_service.adapter_cursor = 0

        harness.cancel_database_load()

    assert worker.cancelled
    assert harness._trusted_read_service is active_service
    assert active_service.adapter_cache == {1: "committed selected-run detail"}
    assert active_service.adapter_cursor == 17
    assert active_service.close_async_calls == 0
    assert pending_service.close_async_calls == 1
    assert pending_service in harness.reader_retirement.services


def test_successful_forced_same_instance_load_commits_isolated_service():
    instance = _instance("database-a.db", (1, 1))
    active_service = _FakeService(instance)
    pending_service = _FakeService(instance, accepted=False)
    worker = _FakeLoadWorker(pending_service)
    harness = _LifecycleHarness(instance, active_service)
    configured_paths = []
    reloaded_runs = {2: {"guid": "guid-a2", "run_timestamp": 2.0}}

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            return_value=instance,
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker),
        patch.object(
            database_actions,
            "set_qcodes_database_location",
            side_effect=configured_paths.append,
        ),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance.logical_path, force=True)
        generation = harness.database_load_generation
        pending_service.accepted = True
        harness.database_load_finished(
            generation,
            instance.logical_path,
            reloaded_runs,
            None,
            worker,
        )

    assert harness._trusted_read_service is pending_service
    assert active_service.close_async_calls == 1
    assert active_service in harness.reader_retirement.services
    assert pending_service.close_async_calls == 0
    assert harness._pending_trusted_read_services == {}
    assert harness._database_access_mode == database_actions.TRUSTED_LIVE_MODE
    assert harness._loaded_database_instance == instance
    assert harness.fileTextbox.text() == instance.logical_path
    assert harness.RunList.all_run_metadata() == reloaded_runs
    assert configured_paths == [instance.logical_path]


def test_failed_forced_same_instance_load_does_not_retire_active_service():
    instance = _instance("database-a.db", (1, 1))
    active_service = _FakeService(instance)
    active_service.adapter_cache = {1: "committed selected-run detail"}
    pending_service = _FakeService(instance, accepted=False)
    pending_service.adapter_cache = {2: "tentative detail"}
    worker = _FakeLoadWorker(pending_service)
    harness = _LifecycleHarness(instance, active_service)
    load_error = RuntimeError("injected same-instance reload failure")

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            return_value=instance,
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker),
        patch.object(database_actions, "log_event"),
        patch.object(database_actions, "log_exception"),
    ):
        assert harness.load_file(instance.logical_path, force=True)
        generation = harness.database_load_generation
        worker.trusted_service.adapter_cache.clear()
        harness.database_load_finished(
            generation,
            instance.logical_path,
            {},
            load_error,
            worker,
        )

    assert harness._trusted_read_service is active_service
    assert active_service.adapter_cache == {1: "committed selected-run detail"}
    assert active_service.close_async_calls == 0
    assert pending_service.close_async_calls == 1
    assert pending_service in harness.reader_retirement.services
    assert harness.fileTextbox.text() == instance.logical_path
    assert harness.RunList.all_run_metadata() == {
        1: {"guid": "guid-a", "run_timestamp": 1.0},
    }
    assert harness.error_messages[-1] == (
        "Database Load Failed",
        f"Could not load database {instance.logical_path}.",
        str(load_error),
    )


def test_stale_forced_same_instance_callback_does_not_retire_active_service():
    instance = _instance("database-a.db", (1, 1))
    active_service = _FakeService(instance)
    pending_service = _FakeService(instance, accepted=False)
    worker = _FakeLoadWorker(pending_service)
    harness = _LifecycleHarness(instance, active_service)

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            return_value=instance,
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance.logical_path, force=True)
        stale_generation = harness.database_load_generation
        harness._database_loader.invalidate(cancel=False)
        harness.database_load_finished(
            stale_generation,
            instance.logical_path,
            {2: {"guid": "stale-guid"}},
            None,
            worker,
        )

    assert harness._trusted_read_service is active_service
    assert active_service.close_async_calls == 0
    assert pending_service.close_async_calls == 1
    assert pending_service in harness.reader_retirement.services
    assert harness._pending_trusted_read_services == {}
    assert harness.fileTextbox.text() == instance.logical_path
    assert harness.RunList.all_run_metadata() == {
        1: {"guid": "guid-a", "run_timestamp": 1.0},
    }


def test_trusted_same_instance_with_lost_service_starts_a_new_session():
    instance = _instance("database-a.db", (1, 1))
    lost_service = _FakeService(instance)
    lost_service.closed = True
    replacement_service = _FakeService(instance, accepted=False)
    replacement_worker = _FakeLoadWorker(replacement_service)
    harness = _LifecycleHarness(instance, lost_service)

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            return_value=instance,
        ),
        patch.object(
            load_ui,
            "DatabaseLoadWorker",
            return_value=replacement_worker,
        ),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance.logical_path)

    assert harness.databaseLoadThreadPool.started == [replacement_worker]
    assert harness._trusted_read_service is lost_service
    assert harness._pending_trusted_read_services == {
        harness.database_load_generation: replacement_service,
    }


@pytest.mark.parametrize("gates_already_held", (False, True))
@pytest.mark.parametrize("failure", ["blockSignals", "set_preview_publication_suspended", "addRuns"])
def test_failed_b_ui_publication_restores_a_and_retires_only_b(gates_already_held, failure, monkeypatch):
    instance_a = _instance("database-a.db", (1, 1))
    instance_b = _instance("database-b.db", (1, 2))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    old_runs = harness.RunList.all_run_metadata()
    old_dataset = harness.run_selection.dataset
    old_dataset_key = harness.run_selection.dataset_key
    configured_path = [instance_a.logical_path]
    original_add_runs = harness.RunList.addRuns
    failed_once = False

    def add_runs(runs, **kwargs) -> bool:
        nonlocal failed_once
        if 9 in runs and not failed_once:
            failed_once = True
            raise RuntimeError("injected B run-list publication failure")
        return original_add_runs(runs, **kwargs)

    def configured_database() -> str:
        return configured_path[-1]

    def configure_database(path: str) -> None:
        configured_path.append(path)

    instances = {
        instance_a.logical_path: instance_a,
        instance_b.logical_path: instance_b,
    }
    with (
        patch.object(
            database_actions,
            "get_DB_location",
            side_effect=configured_database,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=lambda path: instances[logical_database_path(path)],
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(
            database_actions,
            "set_qcodes_database_location",
            side_effect=configure_database,
        ),
        patch.object(database_actions, "log_event"),
        patch.object(database_actions, "log_exception"),
    ):
        assert harness.load_file(instance_b.logical_path)
        generation = harness.database_load_generation
        service_b.accepted = True
        harness.run_idBox.blockSignals(gates_already_held)
        harness.RunList.blockSignals(gates_already_held)
        harness.RunList.set_preview_publication_suspended(gates_already_held)
        if failure == "addRuns":
            monkeypatch.setattr(harness.RunList, "addRuns", add_runs)
        else:
            def reject_gate(_blocked):
                raise RuntimeError("injected B run-list publication failure")

            monkeypatch.setattr(harness.RunList, failure, reject_gate)
        harness.database_load_finished(
            generation,
            instance_b.logical_path,
            {9: {"guid": "guid-b", "run_timestamp": 9.0}},
            None,
            worker_b,
        )

    assert configured_path[-1] == instance_a.logical_path
    assert harness.committed_reader is service_a
    assert harness._database_access_mode == database_actions.TRUSTED_LIVE_MODE
    assert harness._loaded_database_instance == instance_a
    assert harness.fileTextbox.text() == instance_a.logical_path
    assert harness.RunList.all_run_metadata() == old_runs
    assert [watcher.run_id for watcher in harness.RunList.watching] == [1]
    assert all(watcher.valid for watcher in harness.RunList.watching)
    assert harness.infoBox.preview.database_runs == (instance_a.logical_path, old_runs)
    assert harness.run_selection.dataset is old_dataset
    assert harness.run_selection.dataset_key is old_dataset_key
    assert service_a.close_async_calls == 0
    assert service_b.close_async_calls == 1
    assert service_b in harness.reader_retirement.services
    assert not harness._database_load_publication_active
    assert harness.error_messages[-1] == (
        "Database Load Failed",
        f"Could not publish database {instance_b.logical_path}.",
        "injected B run-list publication failure",
    )
    assert harness.run_idBox.signals_blocked is gates_already_held
    assert harness.RunList.signals_blocked is gates_already_held
    assert harness.RunList.preview_publication_suspended is gates_already_held


def test_rollback_failure_retires_b_and_leaves_a_view_safely_closed():
    instance_a = _instance("database-a.db", (1, 1))
    instance_b = _instance("database-b.db", (1, 2))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    rollback_error = RuntimeError("injected rollback failure")

    def fail_b_publication(runs, **_kwargs) -> bool:
        if 9 in runs:
            raise RuntimeError("injected B publication failure")
        return True

    def fail_partial_rollback(*_args, **_kwargs):
        # Model rollback failing after the controller no longer exposes A as
        # its active service.  A must still be retained through the snapshot.
        harness._trusted_read_service = service_b
        raise rollback_error

    instances = {
        instance_a.logical_path: instance_a,
        instance_b.logical_path: instance_b,
    }
    harness.RunList.addRuns = fail_b_publication
    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance_a.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=lambda path: instances[logical_database_path(path)],
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(
            database_actions.DatabaseActionsMixin,
            "_restore_database_load_publication",
            side_effect=fail_partial_rollback,
        ),
        patch.object(database_actions, "log_event"),
        patch.object(database_actions, "log_exception"),
    ):
        assert harness.load_file(instance_b.logical_path)
        generation = harness.database_load_generation
        service_b.accepted = True
        harness.database_load_finished(
            generation,
            instance_b.logical_path,
            {9: {"guid": "guid-b", "run_timestamp": 9.0}},
            None,
            worker_b,
        )

    assert harness._trusted_read_service is None
    assert harness._pending_trusted_read_services == {}
    assert service_a.close_async_calls == 1
    assert service_b.close_async_calls == 1
    assert {service_a, service_b}.issubset(harness.reader_retirement.services)
    assert harness.fileTextbox.text() == ""
    assert harness.RunList.all_run_metadata() == {}
    assert harness.error_messages[-1] == (
        "Database Recovery Failed",
        "qPlot closed the database view because its previous state could not "
        "be restored safely.",
        str(rollback_error),
    )


@pytest.mark.parametrize("cancel_retry", [False, True])
def test_dual_replacement_does_not_republish_a_when_b_rollback_is_needed(cancel_retry):
    instance_a = _instance("database-a.db", (1, 1))
    replaced_a = _instance("database-a.db", (1, 3))
    instance_b = _instance("database-b.db", (1, 2))
    replaced_b = _instance("database-b.db", (1, 4))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    instances = {
        instance_a.logical_path: instance_a,
        instance_b.logical_path: instance_b,
    }
    retry_callbacks = []

    def replace_b_and_a_during_staging(runs, **_kwargs) -> bool:
        if 9 in runs:
            instances[instance_a.logical_path] = replaced_a
            instances[instance_b.logical_path] = replaced_b
        return True

    harness.RunList.addRuns = replace_b_and_a_during_staging
    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance_a.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=lambda path: instances[logical_database_path(path)],
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(
            database_actions.QtCore.QTimer,
            "singleShot",
            side_effect=lambda _delay, callback: retry_callbacks.append(callback),
        ),
        patch.object(database_actions, "log_event"),
        patch.object(database_actions, "log_exception"),
    ):
        assert harness.load_file(instance_b.logical_path)
        generation = harness.database_load_generation
        service_b.accepted = True
        harness.database_load_finished(
            generation,
            instance_b.logical_path,
            {9: {"guid": "guid-b", "run_timestamp": 9.0}},
            None,
            worker_b,
        )

    assert harness._trusted_read_service is None
    assert harness._pending_trusted_read_services == {}
    assert service_a.close_async_calls == 1
    assert service_b.close_async_calls == 1
    assert harness.fileTextbox.text() == ""
    assert harness.RunList.all_run_metadata() == {}
    assert len(retry_callbacks) == 1

    if cancel_retry:
        harness.cancel_database_load()
    with patch.object(harness._database_loader.host, "reload", return_value=True) as retry:
        retry_callbacks[0]()
    if cancel_retry:
        retry.assert_not_called()
    else:
        retry.assert_called_once()
        request = retry.call_args.args[0]
        assert request.abspath == instance_a.logical_path
        assert isinstance(request.load_started_at, float)


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("failure", ["auto-plot", "derived", "previous reader"])
def test_switch_finishes_reader_transfers_when_post_commit_cleanup_raises(
        monkeypatch, qapplication, fallback, failure):
    previous = _instance("database-a.db", (1, 1))
    target = _instance("database-b.db", (1, 2))
    instances = {source.logical_path: source for source in (previous, target)}
    old_reader = _FakeService(previous)
    pending = _FakeService(target, accepted=not fallback)
    worker = _FakeLoadWorker(pending)
    if fallback:
        worker.access_mode = database_actions.SNAPSHOT_FALLBACK_MODE
    calls = []

    def step(name):
        calls.append(name)
        if name == failure:
            raise RuntimeError(f"failed {name}")

    bindings = []
    bridge = SimpleNamespace(
        suspend_publications=lambda: None,
        clear_database=lambda: step("derived"),
        bind_database=lambda *args: bindings.append(args),
    )
    window = _LifecycleHarness(previous, old_reader, derived_bridge=bridge)
    monkeypatch.setattr(database_actions, "database_instance", lambda path: instances[logical_database_path(path)])
    monkeypatch.setattr(database_actions, "get_DB_location", lambda: previous.logical_path)
    monkeypatch.setattr(database_actions, "set_qcodes_database_location", lambda path: None)
    monkeypatch.setattr(load_ui, "DatabaseLoadWorker", lambda *args, **kwargs: worker)
    monkeypatch.setattr(load_publication, "cancel_auto_plot", lambda owner: step("auto-plot"))
    monkeypatch.setattr(old_reader, "close_async", lambda: step("previous reader"))
    monkeypatch.setattr(pending, "close_async", lambda: step("fallback reader"))

    assert window.load_file(target.logical_path)
    window.database_load_finished(window.database_load_generation, target.logical_path, {}, None, worker)

    assert calls == ["auto-plot", "derived", "previous reader"] + (["fallback reader"] if fallback else [])
    assert window.fileTextbox.text() == target.logical_path
    assert window.error_messages[-1][-1] == f"failed {failure}"
    assert not window._pending_trusted_read_services
    assert ShutdownResources(window).read_services() == {old_reader, pending}
    assert set(window.protected_view_instances()) == {previous, target}

    # Run the deferred binding while this test still owns the fake database.
    qapplication.processEvents()
    assert bindings == ([] if fallback else [(target, {}, pending)])


def test_post_commit_selection_failure_still_retires_old_service():
    instance_a = _instance("database-a.db", (1, 1))
    instance_b = _instance("database-b.db", (1, 2))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    selection_error = RuntimeError("injected post-commit selection failure")
    instances = {
        instance_a.logical_path: instance_a,
        instance_b.logical_path: instance_b,
    }
    harness.select_default_run = lambda: (_ for _ in ()).throw(selection_error)

    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance_a.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=lambda path: instances[logical_database_path(path)],
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(database_actions, "set_qcodes_database_location"),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance_b.logical_path)
        generation = harness.database_load_generation
        service_b.accepted = True
        harness.database_load_finished(
            generation,
            instance_b.logical_path,
            {9: {"guid": "guid-b", "run_timestamp": 9.0}},
            None,
            worker_b,
        )

    assert harness.error_messages == [(
        "Database Load Failed", f"Could not publish database {instance_b.logical_path}.",
        "injected post-commit selection failure",
    )]
    assert not harness._database_load_active
    assert not harness._database_load_publication_active
    assert harness._trusted_read_service is service_b
    assert harness._pending_trusted_read_services == {}
    assert service_a.close_async_calls == 1
    assert service_a in harness.reader_retirement.services
    assert service_b.close_async_calls == 0


@pytest.mark.parametrize("gates_already_held", (False, True))
def test_b_publication_blocks_reentry_and_retires_a_after_full_commit(gates_already_held):
    instance_a = _instance("database-a.db", (1, 1))
    instance_b = _instance("database-b.db", (1, 2))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    configured_path = [instance_a.logical_path]
    original_add_runs = harness.RunList.addRuns
    original_close_a = service_a.close_async
    staging_observations = []
    retirement_observations = []

    def configured_database() -> str:
        return configured_path[-1]

    def configure_database(path: str) -> None:
        configured_path.append(path)

    def add_runs(runs, **kwargs) -> bool:
        if 9 in runs:
            staging_observations.append(
                (
                    harness._trusted_read_service,
                    harness._loaded_database_instance,
                    harness.fileTextbox.text(),
                    configured_database(),
                    harness._database_load_publication_active,
                    harness.load_file("database-c.db"),
                )
            )
        return original_add_runs(runs, **kwargs)

    def close_a() -> None:
        retirement_observations.append(
            (
                harness._trusted_read_service,
                harness._loaded_database_instance,
                harness.fileTextbox.text(),
                harness.RunList.all_run_metadata(),
                configured_database(),
            )
        )
        original_close_a()

    instances = {
        instance_a.logical_path: instance_a,
        instance_b.logical_path: instance_b,
    }
    harness.RunList.addRuns = add_runs
    service_a.close_async = close_a
    new_runs = {9: {"guid": "guid-b", "run_timestamp": 9.0}}
    with (
        patch.object(
            database_actions,
            "get_DB_location",
            side_effect=configured_database,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=lambda path: instances[logical_database_path(path)],
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(
            database_actions,
            "set_qcodes_database_location",
            side_effect=configure_database,
        ),
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance_b.logical_path)
        generation = harness.database_load_generation
        service_b.accepted = True
        harness.run_idBox.blockSignals(gates_already_held)
        harness.RunList.blockSignals(gates_already_held)
        harness.RunList.set_preview_publication_suspended(gates_already_held)
        harness.database_load_finished(
            generation,
            instance_b.logical_path,
            new_runs,
            None,
            worker_b,
        )

    assert staging_observations == [
        (
            service_a,
            instance_a,
            instance_a.logical_path,
            instance_a.logical_path,
            True,
            False,
        )
    ]
    assert retirement_observations == [
        (
            service_b,
            instance_b,
            instance_b.logical_path,
            new_runs,
            instance_b.logical_path,
        )
    ]
    assert harness._trusted_read_service is service_b
    assert harness._loaded_database_instance == instance_b
    assert service_a.close_async_calls == 1
    assert service_b.close_async_calls == 0
    assert harness.run_idBox.signals_blocked is gates_already_held
    assert harness.RunList.signals_blocked is gates_already_held
    assert harness.RunList.preview_publication_suspended is gates_already_held


@pytest.mark.parametrize("gates_already_held", (False, True))
def test_close_during_b_row_staging_retires_b_and_leaves_closed_view_empty(gates_already_held):
    instance_a = _instance("database-a.db", (1, 1))
    instance_b = _instance("database-b.db", (1, 2))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _LifecycleHarness(instance_a, service_a)
    original_add_runs = harness.RunList.addRuns

    def close_during_add(runs, **kwargs) -> bool:
        harness.close_database(status=False)
        # Model a real RunList iteration resuming once after its nested event
        # loop: publication must clear this late staged row before returning.
        original_add_runs(runs)
        continue_loading = kwargs.get("continue_loading")
        return not callable(continue_loading) or continue_loading()

    instances = {
        instance_a.logical_path: instance_a,
        instance_b.logical_path: instance_b,
    }
    harness.RunList.addRuns = close_during_add
    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=instance_a.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=lambda path: instances[logical_database_path(path)],
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker_b),
        patch.object(database_actions, "set_qcodes_database_location") as configure,
        patch.object(database_actions, "log_event"),
    ):
        assert harness.load_file(instance_b.logical_path)
        generation = harness.database_load_generation
        service_b.accepted = True
        harness.run_idBox.blockSignals(gates_already_held)
        harness.RunList.blockSignals(gates_already_held)
        harness.RunList.set_preview_publication_suspended(gates_already_held)
        harness.database_load_finished(
            generation,
            instance_b.logical_path,
            {9: {"guid": "guid-b", "run_timestamp": 9.0}},
            None,
            worker_b,
        )

    configure.assert_not_called()
    assert harness._trusted_read_service is None
    assert harness._pending_trusted_read_services == {}
    assert service_a.close_async_calls == 1
    assert service_b.close_async_calls == 1
    assert {service_a, service_b}.issubset(harness.reader_retirement.services)
    assert harness.fileTextbox.text() == ""
    assert harness.RunList.all_run_metadata() == {}
    assert harness.default_selections == 0
    assert harness.detail_loads == []
    assert harness.error_messages == []
    assert harness.run_idBox.signals_blocked is gates_already_held
    assert harness.RunList.signals_blocked is gates_already_held
    assert harness.RunList.preview_publication_suspended is gates_already_held


def test_stale_load_callback_retires_only_its_pending_service():
    instance_a = _instance("database-a.db", (1, 1))
    instance_b = _instance("database-b.db", (1, 2))
    instance_c = _instance("database-c.db", (1, 3))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b)
    service_c = _FakeService(instance_c)
    harness = _LifecycleHarness(instance_a, service_a)
    seed_load(harness, generation=12)
    seed_load(harness, active=True)
    seed_load(harness, state=DatabaseLoadSession(
        abspath=instance_c.logical_path,
        load_instance=instance_c,
    ))
    seed_load(harness, worker=_FakeLoadWorker(service_c))
    seed_load(harness, pending_services={11: service_b, 12: service_c})

    harness.database_load_finished(
        11,
        instance_b.logical_path,
        {2: {"guid": "stale-guid"}},
        None,
        _FakeLoadWorker(service_b),
    )

    assert harness._trusted_read_service is service_a
    assert service_a.close_async_calls == 0
    assert service_b.close_async_calls == 1
    assert service_b in harness.reader_retirement.services
    assert harness._pending_trusted_read_services == {12: service_c}
    assert service_c.close_async_calls == 0
    assert harness._database_load_active
    assert harness.fileTextbox.text() == instance_a.logical_path
    assert harness.RunList.runs == {
        1: {"guid": "guid-a", "run_timestamp": 1.0},
    }


def test_close_database_asynchronously_retires_active_and_pending_services():
    instance_a = _instance("database-a.db", (1, 1))
    instance_b = _instance("database-b.db", (1, 2))
    instance_c = _instance("database-c.db", (1, 3))
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b)
    service_c = _FakeService(instance_c)
    harness = _LifecycleHarness(instance_a, service_a)
    seed_load(harness, pending_services={5: service_b, 6: service_c})

    harness.close_database(status=False)

    assert harness._trusted_read_service is None
    assert harness._pending_trusted_read_services == {}
    assert harness._database_access_mode is None
    assert harness._database_fallback_reason is None
    assert harness.reader_retirement.services == {
        service_a,
        service_b,
        service_c,
    }
    assert service_a.close_async_calls == 1
    assert service_b.close_async_calls == 1
    assert service_c.close_async_calls == 1
    assert harness.fileTextbox.text() == ""
    assert harness.run_selection.run_id is None
    assert harness.monitor.stopped


@pytest.mark.parametrize(
    "publication_fails",
    (False, True),
    ids=("trusted-commit", "snapshot-rollback"),
)
def test_legacy_preview_callback_cannot_land_on_staged_trusted_rows(
    tmp_path,
    publication_fails,
):
    database_a = tmp_path / "preview-source-a.db"
    database_b = tmp_path / "preview-source-b.db"
    database_a.write_bytes(b"snapshot source A")
    database_b.write_bytes(b"trusted source B")
    instance_a = database_instance(database_a)
    instance_b = database_instance(database_b)
    service_a = _FakeService(instance_a)
    service_b = _FakeService(instance_b, accepted=False)
    worker_b = _FakeLoadWorker(service_b)
    harness = _TrustedPreviewBoundaryHarness(instance_a, service_a)
    old_runs = {
        1: {
            "guid": "shared-guid",
            "run_timestamp": 1.0,
            "is_completed": True,
            "measure_parameters": ("legacy-signal",),
            "sweep_parameters": (),
        }
    }
    new_runs = {
        run_id: {
            "guid": "shared-guid" if run_id == 1 else f"trusted-guid-{run_id}",
            "run_timestamp": float(run_id),
            "is_completed": True,
            "measure_parameters": ("trusted-signal",),
            "sweep_parameters": (),
        }
        for run_id in range(1, 302)
    }
    stale_image = QtGui.QImage(2, 2, QtGui.QImage.Format.Format_RGB32)
    stale_image.fill(QtGui.QColor("red"))
    images_seen_during_yield = []
    emitted = False

    harness._database_access_mode = database_actions.SNAPSHOT_FALLBACK_MODE
    harness._trusted_read_service = None
    harness._loaded_database_instance = instance_a
    harness.fileTextbox.setText(instance_a.logical_path)
    harness.localLastFile = instance_a.logical_path
    harness.RunList.clear()
    harness.RunList.addRuns(old_runs)
    harness.infoBox.preview.set_database_runs(instance_a.logical_path, old_runs)
    harness.infoBox.preview.previewsReady.connect(harness.RunList.set_run_previews)
    harness.infoBox.preview.previewGenerationChanged.connect(
        harness.RunList.set_run_preview_generating
    )

    def finish_legacy_preview(*_args) -> None:
        nonlocal emitted
        if emitted:
            return
        emitted = True
        staged_cell = harness.RunList.preview_cells["shared-guid"]
        harness.infoBox.preview.previewsReady.emit(
            "shared-guid",
            [
                {
                    "parameter": "legacy-signal",
                    "axes": [],
                    "title": "stale preview from source A",
                    "image": stale_image,
                }
            ],
        )
        images_seen_during_yield.append(
            len(
                staged_cell.findChildren(
                    qtw.QLabel,
                    "measurementPreviewImage",
                )
            )
        )

    instances = {
        instance_a.logical_path: instance_a,
        instance_b.logical_path: instance_b,
    }

    def configure_database(path: str) -> None:
        if publication_fails and logical_database_path(path) == instance_b.logical_path:
            raise RuntimeError("injected trusted publication failure")

    try:
        with (
            patch.object(
                database_actions,
                "get_DB_location",
                return_value=instance_a.logical_path,
            ),
            patch.object(
                database_actions,
                "database_instance",
                side_effect=lambda path: instances[logical_database_path(path)],
            ),
            patch.object(
                load_ui,
                "DatabaseLoadWorker",
                return_value=worker_b,
            ),
            patch.object(
                database_actions,
                "set_qcodes_database_location",
                side_effect=configure_database,
            ),
            patch.object(database_actions, "log_event"),
            patch.object(database_actions, "log_exception"),
            patch.object(harness, "select_default_run", return_value=None),
            patch.object(
                treeWidgets.QtCore.QCoreApplication,
                "processEvents",
                side_effect=finish_legacy_preview,
            ),
        ):
            assert harness.load_file(instance_b.logical_path)
            generation = harness.database_load_generation
            service_b.accepted = True
            harness.database_load_finished(
                generation,
                instance_b.logical_path,
                new_runs,
                None,
                worker_b,
            )

        visible_cell = harness.RunList.preview_cells["shared-guid"]
        assert emitted
        assert images_seen_during_yield == [0]
        assert (
            visible_cell.findChildren(
                qtw.QLabel,
                "measurementPreviewImage",
            )
            == []
        )
        assert (
            len(
                visible_cell.findChildren(
                    qtw.QLabel,
                    "measurementPreviewPlaceholder",
                )
            )
            == 1
        )
        assert not visible_cell._has_rendered_previews
        assert not harness.RunList._preview_publication_suspended
        if publication_fails:
            assert harness.RunList.all_run_metadata() == old_runs
            assert harness.infoBox.preview.database_path == instance_a.logical_path
            assert (
                harness._database_access_mode == database_actions.SNAPSHOT_FALLBACK_MODE
            )
            assert harness._trusted_read_service is None

            # Rollback has restored A's source and lifted the transaction gate,
            # so a subsequent current-A callback remains fully functional.
            harness.infoBox.preview.previewsReady.emit(
                "shared-guid",
                [
                    {
                        "parameter": "legacy-signal",
                        "axes": [],
                        "title": "current preview from restored source A",
                        "image": stale_image,
                    }
                ],
            )
            assert (
                len(
                    visible_cell.findChildren(
                        qtw.QLabel,
                        "measurementPreviewImage",
                    )
                )
                == 1
            )
            assert service_b.close_async_calls == 1
        else:
            assert harness.RunList.all_run_metadata() == new_runs
            assert harness.infoBox.preview.database_path == ""
            assert harness._database_access_mode == database_actions.TRUSTED_LIVE_MODE
            assert harness._trusted_read_service is service_b
    finally:
        harness.dispose()


@pytest.mark.parametrize(
    ("access_mode", "expected_close_calls"),
    (
        (database_actions.TRUSTED_LIVE_MODE, []),
        (database_actions.SNAPSHOT_FALLBACK_MODE, [1]),
    ),
)
def test_explicit_plot_and_export_bind_guid_to_exact_instance(
    tmp_path, access_mode, expected_close_calls,
):
    from qplot.windows import _run_csv_export as raw_export

    database_path = tmp_path / "trusted-actions.db"
    database_path.write_bytes(b"trusted action identity")
    instance = database_instance(database_path)
    guid = "trusted-action-guid"
    service = _FakeService(instance)
    harness = _TrustedActionHarness(instance, service, guid)
    harness._database_access_mode = access_mode
    if access_mode == database_actions.TRUSTED_LIVE_MODE:
        # Model metadata already delivered by the asynchronous plot broker.
        plot_dataset = _ActionDataset(guid, 7)
        del plot_dataset.conn

    load_calls, datasets, requests = [], [], []

    def load_selected_guid(*args, **kwargs):
        dataset = _ActionDataset(guid, 7)
        datasets.append(dataset)
        load_calls.append((args, kwargs))
        return dataset

    def queue_exact_request(owner, key, selector, *, run_id):
        owner._require_run_csv_source_current(key)
        requests.append((key, selector, run_id, raw_export._writer_for(owner, key, selector)))

    with (
        patch.object(plot_actions, "load_by_guid_read_only", side_effect=load_selected_guid),
        patch.object(raw_export, "queue_raw_export", side_effect=queue_exact_request),
    ):
        if access_mode == database_actions.TRUSTED_LIVE_MODE:
            with harness.plot_launches.prepared(harness._current_dataset_key(guid), plot_dataset):
                harness.openPlot(guid, show=False)
        else:
            harness.openPlot(guid, show=False)
        loads_before_export = len(load_calls)
        harness.exportRunCsv()
        # The Qt request records the selector; only its eventual worker reads.
        assert len(load_calls) == loads_before_export

    assert service.accepted
    assert len(harness.opened) == 1
    assert harness.opened[0][3].guid == guid
    assert harness.opened[0][3].database_identity == instance.identity
    assert load_calls == [
        ((guid, instance.logical_path), {"expected_database_instance": instance}),
    ] * len(expected_close_calls)
    assert [dataset.conn.close_calls for dataset in datasets] == expected_close_calls
    assert len(requests) == 1
    key, selector, run_id, writer = requests[0]
    assert key.guid == guid and key.database_identity == instance.identity
    assert selector is None and run_id == 7
    assert writer.keywords["database_path"] == instance.logical_path
    assert writer.keywords["guid"] == guid
    assert writer.keywords["expected_database_instance"] == instance
    assert writer.keywords["expected_database_instance"].sidecar_identities == key.sidecar_identities
    assert writer.keywords["parameter_names"] is None
    assert writer.keywords["measurement_index"] is None
    expected_service = service if access_mode == database_actions.TRUSTED_LIVE_MODE else None
    assert writer.keywords["service"] is expected_service
    assert harness.run_selection.dataset is None
    assert harness.error_messages == []


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("cancel_at", [1, 2])
def test_close_all_during_initial_source_check_retires_manual_plot(tmp_path, monkeypatch, cached, cancel_at):
    path = tmp_path / "source.marker"
    path.write_bytes(b"identity only")
    instance = database_instance(path)
    guid = "plot-source"
    submitted = []

    class Service(_FakeService):
        def submit_plot_dataset(self, guid):
            submitted.append(guid)
            pytest.fail("Submitted after Close All")

    host = _TrustedActionHarness(instance, Service(instance), guid)
    key = DatasetKey(str(path), guid)
    if cached:
        host.dataset_holder.retain(key, _ActionDataset(guid, 7))
    check = host.plot_source_current
    checked = []

    def cancel_once(source):
        checked.append(source)
        if len(checked) == cancel_at:
            host.plot_launches.cancel()
        return check(source)

    monkeypatch.setattr(host, "plot_source_current", cancel_once)
    host.openPlot(key, show=False)
    assert len(checked) == cancel_at
    assert not submitted
    assert not host.opened
    assert not host.plot_launches.pending
    assert not host.error_messages


@pytest.mark.parametrize("explicit", [False, True])
def test_reselection_in_final_source_check_only_retires_implicit_launch(tmp_path, monkeypatch, explicit):
    path = tmp_path / "source.marker"
    path.write_bytes(b"identity only")
    instance = database_instance(path)
    guid = "first"
    delivered, switched = [], []

    class Request:
        done = True

        def wait(self, timeout):
            delivered.append(guid)
            return _ActionDataset(guid, 7)

        def cancel(self):
            pass

    class Service(_FakeService):
        def submit_plot_dataset(self, requested):
            assert requested == guid
            return Request()

    host = _TrustedActionHarness(instance, Service(instance), guid)
    parent = QtCore.QObject()
    host.plot_launches = plot_actions.PlotLaunches(parent, lambda: None)
    check = host.plot_source_current

    def reselect(source):
        if delivered and not switched and not host.plot_launches.pending:
            switched.append(source.guid)
            host.run_selection.select_run(8, "second")
        return check(source)

    monkeypatch.setattr(host, "plot_source_current", reselect)
    host.openPlot(guid if explicit else None, show=False)
    timer, = parent.findChildren(QtCore.QTimer)
    timer.timeout.emit()
    assert delivered == switched == [guid]
    assert not host.plot_launches.pending
    assert not host.error_messages
    assert [call[3].guid for call in host.opened] == ([guid] if explicit else [])


def test_trusted_plot_replacement_starts_recovery_before_requesting_metadata(tmp_path):
    path = tmp_path / "replaced.db"
    path.write_bytes(b"source identity")
    instance = database_instance(path)
    service = _FakeService(instance)
    harness = _TrustedActionHarness(instance, service, "guid")
    key = harness._current_dataset_key("guid")
    with patch.object(harness, "reload_if_database_instance_changed", return_value=True) as reload:
        harness.openPlot(guid=key)
    reload.assert_called_once_with(instance.logical_path)
    assert not harness.opened
    assert "being reloaded" in harness.error_messages[-1][2]
    assert not harness.plot_launches.pending


@pytest.mark.parametrize("action_outcome", ["no-plottable", "plot-error"])
def test_trusted_failed_explicit_plot_leaves_selection_with_no_dataset_cleanup(
    tmp_path,
    action_outcome,
):
    """An explicit action owns cleanup; the next DB-free selection does not."""

    class Harness(_TrustedActionHarness, database_actions.DatabaseActionsMixin):
        def reload_if_database_instance_changed(self, database_path: str) -> bool:
            """Use the action harness's fixed identity instead of real reloads."""
            return _TrustedActionHarness.reload_if_database_instance_changed(
                self, database_path,
            )

        def __init__(self, instance, service, guid) -> None:
            super().__init__(instance, service, guid)
            seed_load(self)
            self.RunList = _SelectionRunList(7, guid)
            self.infoBox = _RecordingInfoBox()
            self.run_idBox = _Field("7")
            self.databaseDetailThreadPool = _ThreadPool()
            run_selection(self)
            self._trusted_derived_bridge = _SelectionBridge()

    class NoPlottableDataset(_ActionDataset):
        @staticmethod
        def get_parameters():
            return []

    database_path = tmp_path / "trusted-failed-action.db"
    database_path.write_bytes(b"trusted failed action identity")
    instance = database_instance(database_path)
    guid = "trusted-failed-action-guid"
    service = _FakeService(instance)
    harness = Harness(instance, service, guid)
    dataset_class = _ActionDataset if action_outcome == "plot-error" else NoPlottableDataset
    dataset = dataset_class(guid, 7)
    parameters = dataset.get_parameters()
    dataset.paramspecs = {parameter.name: parameter for parameter in parameters}
    dataset.description = SimpleNamespace(
        interdeps=SimpleNamespace(
            dependencies={parameter: parameter.depends_on_ for parameter in parameters},
        ),
    )
    del dataset.conn
    closed_datasets = []

    def close_action_dataset(candidate):
        closed_datasets.append(candidate)
        return False  # Trusted plot metadata has no connection to close.

    def fail_open_plot(*_args, **_kwargs):
        raise RuntimeError("injected explicit plot failure")

    with (
        harness.plot_launches.prepared(harness._current_dataset_key(guid), dataset),
        patch.object(
            plot_actions,
            "load_by_guid_read_only",
            return_value=dataset,
        ) as load_by_guid,
        patch.object(
            dataset_registry_module,
            "close_dataset_connection",
            side_effect=close_action_dataset,
        ) as close_dataset,
        patch.object(
            database_actions,
            "database_instance",
            return_value=instance,
        ),
        patch.object(
            database_workers,
            "DatabaseSelectedRunWorker",
        ),
    ):
        if action_outcome == "plot-error":
            harness.openPlot = fail_open_plot
            with pytest.raises(RuntimeError, match="injected explicit plot failure"):
                harness.openRun()
        else:
            harness.openRun()
            assert not harness.opened
            assert harness.status_messages[-1] == ("No plottable parameters found for this run.", 5000)

        assert harness.error_messages == []
        assert harness.run_selection.dataset is None
        assert harness.run_selection.dataset_key is None
        assert closed_datasets == [dataset]
        assert not hasattr(dataset, "conn")

        # Ordinary selection delegates to the current bridge without touching
        # the explicit action's already-released dataset.
        harness.updateSelected(guid)

    load_by_guid.assert_not_called()
    close_dataset.assert_called_once_with(dataset)
    assert closed_datasets == [dataset]
    assert not hasattr(dataset, "conn")
    assert harness.run_selection.dataset is None
    assert not harness.databaseDetailThreadPool.started
    assert harness._trusted_derived_bridge.selections == [guid]


@pytest.mark.timing
def test_delayed_trusted_open_query_cancel_and_close_keep_gui_responsive():
    instance = _instance("delayed-service.db", (3, 1))
    supervisor = _DelayedSupervisor(instance)
    open_entered = threading.Event()
    open_release = threading.Event()
    ticks = []
    timer = QtCore.QTimer()
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(time.monotonic()))
    timer.start()
    service = None

    def delayed_open(*_args, **_kwargs):
        open_entered.set()
        if not open_release.wait(5):
            raise AssertionError("delayed trusted open was not released")
        return supervisor

    try:
        with patch.object(
            trusted_service_module,
            "TrustedMetadataQueryAdapter",
            _DelayedAdapter,
        ):
            service = TrustedLiveReadService(
                instance.logical_path,
                expected_database_instance=instance,
                supervisor_factory=delayed_open,
            )
            harness = _LifecycleHarness(instance, service)
            request = service.submit_bootstrap()

            _wait_for_gui_event(open_entered)
            _assert_gui_timer_advances(ticks, open_release)
            open_release.set()

            _wait_for_gui_event(supervisor.query_entered)
            _assert_gui_timer_advances(ticks, supervisor.job.release)

            started = time.monotonic()
            assert request.cancel()
            assert time.monotonic() - started < 0.5
            _wait_for_gui_event(supervisor.cancel_entered)
            _assert_gui_timer_advances(ticks, supervisor.cancel_release)

            started = time.monotonic()
            harness.close_database(status=False)
            assert time.monotonic() - started < 0.5
            assert harness._trusted_read_service is None
            _wait_for_gui_event(supervisor.close_entered)
            _assert_gui_timer_advances(ticks, supervisor.close_release)
    finally:
        open_release.set()
        supervisor.cancel_release.set()
        supervisor.close_release.set()
        if service is not None:
            service.close_async()
            assert service.wait_closed(3)
        timer.stop()
