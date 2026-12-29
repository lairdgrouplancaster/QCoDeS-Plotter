"""Deterministic Qt-boundary regressions for trusted derived work."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from PyQt6 import QtCore, QtGui, QtWidgets

from qplot.datahandling.file_identity import DatabaseInstance, database_instance
from qplot.datahandling.trusted_live_service import TrustedDerivedReadService
from qplot.datahandling.trusted_presentation import build_selected_run_presentation
from qplot.datahandling.trusted_query_types import (
    TrustedDerivedSourceObservation,
    TrustedParameterView,
    TrustedRunRecord,
    TrustedSelectedRunDetail,
    TrustedSetpointSummary,
    TrustedSourceRevision,
    TrustedSourceRevisionNamespace,
)
from qplot.datahandling.trusted_snapshot import (
    TRUSTED_SNAPSHOT_LOAD_MORE_TEXT,
    normalize_trusted_snapshot,
)
from qplot.datahandling.trusted_work_coordinator import (
    TrustedSelectedDetailPublication,
)
from qplot.datahandling.trusted_work_coordinator import (
    TrustedWorkCoordinator as _RealTrustedWorkCoordinator,
)
from qplot.datahandling.trusted_work_scheduler import (
    TrustedWorkKind,
    WorkPublication,
)
from qplot.windows import _database_actions as database_actions
from qplot.windows import _database_load_ui as load_ui
from qplot.windows import _snapshot_session as snapshot_module
from qplot.windows import _trusted_derived_qt as bridge_module
from qplot.windows._trusted_derived_qt import TrustedDerivedQtBridge
from qplot.windows._widgets.details_tables import (
    SnapshotTreePageRequest,
    SnapshotTreeValueRequest,
)
from qplot.windows._widgets.preview import PreviewTab
from qplot.windows._widgets.treeWidgets import moreInfo
from tests.support.windows.run_selection import seed_run_selection
from tests.support.windows.trusted_derived_qt import (
    _FakeCoordinator as _FakeCoordinator,
)
from tests.support.windows.trusted_derived_qt import (
    _InfoBox as _InfoBox,
)
from tests.support.windows.trusted_derived_qt import (
    _ObjectSignal as _ObjectSignal,
)
from tests.support.windows.trusted_derived_qt import (
    _Preview as _Preview,
)
from tests.support.windows.trusted_derived_qt import (
    _publication as _publication,
)
from tests.support.windows.trusted_derived_qt import (
    _RunList as _RunList,
)
from tests.support.windows.trusted_derived_qt import (
    _Window as _Window,
)
from tests.support.windows.trusted_live_ui import (
    _FakeLoadWorker,
    _LifecycleHarness,
)
from tests.support.windows.trusted_live_ui import (
    _FakeService as _LifecycleService,
)
from tests.support.windows.trusted_live_ui import (
    _instance as _lifecycle_instance,
)


def _process_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QtWidgets.QApplication.processEvents()
        if predicate():
            return
        time.sleep(0.002)
    raise AssertionError("Qt condition was not reached")


class _Service(TrustedDerivedReadService):
    """Identity-only implementation; the fake coordinator supplies the work."""

    def __init__(self, instance: DatabaseInstance, nonce: bytes = b"stage5c") -> None:
        self._instance = instance
        self._namespace = TrustedSourceRevisionNamespace(nonce)
        self._session_generation = 1

    @property
    def database_instance(self) -> DatabaseInstance:
        return self._instance

    @property
    def source_revision_namespace(self) -> TrustedSourceRevisionNamespace:
        return self._namespace

    @property
    def session_generation(self) -> int:
        return self._session_generation

    def submit_derived_source(self, run_id: int, *, deadline=None):
        raise AssertionError("The bridge fixture must not submit derived reads.")

    def submit_selected_run(self, run_id: int, *, deadline=None):
        raise AssertionError("The bridge fixture must not submit selected reads.")

    def close_async(self) -> bool:
        raise AssertionError("The bridge does not own this service.")

    def wait_closed(self, timeout: float | None = None) -> bool:
        raise AssertionError("The bridge does not own this service.")


class _BlockingSnapshotSource:
    def __init__(self, session_token: str) -> None:
        self.session_token = session_token
        self.release = threading.Event()
        self.started = threading.Event()
        self.finished = threading.Event()
        self.calls: list[tuple[str, object, object | None, int]] = []

    def _wait(self, cancel_check) -> None:
        self.started.set()
        while not self.release.wait(0.002):
            cancel_check()

    def page(self, parent, cursor, *, cancel_check):
        self.calls.append(("page", parent, cursor, threading.get_ident()))
        try:
            self._wait(cancel_check)
        finally:
            self.finished.set()
        return SimpleNamespace(
            parent_handle=parent,
            request_continuation=cursor,
            nodes=(),
            continuation=None,
            rendered_text_bytes=0,
        )

    def full_value(self, handle, *, cancel_check):
        self.calls.append(("value", handle, None, threading.get_ident()))
        try:
            self._wait(cancel_check)
        finally:
            self.finished.set()
        return SimpleNamespace(text="complete value", utf8_bytes=14)


@dataclass(frozen=True, slots=True)
class _SourceSnapshotView:
    nodes: tuple[object, ...]
    parameters: tuple[object, ...]
    status: str
    message: str
    input_bytes: int
    session_token: str
    source: object | None


def _with_snapshot_source(
    detail: TrustedSelectedRunDetail,
    source: _BlockingSnapshotSource,
) -> TrustedSelectedRunDetail:
    snapshot = detail.snapshot
    return replace(
        detail,
        snapshot=_SourceSnapshotView(
            nodes=tuple(snapshot.nodes),
            parameters=tuple(snapshot.parameters),
            status=snapshot.status,
            message=snapshot.message,
            input_bytes=snapshot.input_bytes,
            session_token=source.session_token,
            source=source,
        ),
    )


class _SelectedRequest:
    def __init__(
        self,
        detail: TrustedSelectedRunDetail,
        release: threading.Event | None = None,
    ) -> None:
        self.detail = detail
        self.release = release
        self.cancelled = False

    @property
    def done(self) -> bool:
        return self.cancelled or self.release is None or self.release.is_set()

    def cancel(self) -> bool:
        self.cancelled = True
        return True

    def wait(self, timeout: float | None = None) -> TrustedSelectedRunDetail:
        if self.cancelled:
            raise InterruptedError("selected-detail request cancelled")
        if not self.done:
            raise TimeoutError("selected-detail request remains blocked")
        return self.detail


class _SelectedService(_Service):
    def __init__(
        self,
        instance: DatabaseInstance,
        details: dict[int, TrustedSelectedRunDetail],
        *,
        releases: dict[int, threading.Event] | None = None,
    ) -> None:
        super().__init__(instance, b"selected-detail")
        self.details = dict(details)
        self.releases = dict(releases or {})
        self.selected_submissions: list[tuple[int, dict[str, object]]] = []
        self.selected_requests: dict[int, list[_SelectedRequest]] = {}

    def submit_selected_run(self, run_id: int, **kwargs) -> _SelectedRequest:
        self.selected_submissions.append((run_id, dict(kwargs)))
        request = _SelectedRequest(self.details[run_id], self.releases.get(run_id))
        self.selected_requests.setdefault(run_id, []).append(request)
        return request


class _DerivedCacheHits:
    """Return deterministic derived hits without retaining selected detail."""

    def __init__(self, run_ids: dict[str, int]) -> None:
        self.run_ids = dict(run_ids)
        self.hits: list[tuple[str, TrustedWorkKind]] = []
        self.puts = 0

    def configure_for_database(self, _database: DatabaseInstance) -> None:
        return None

    def get(self, key, *, cancel_check=None):
        if cancel_check is not None:
            cancel_check()
        self.hits.append((key.run_guid, key.kind))
        run_id = self.run_ids[key.run_guid]
        payload: dict[str, object] = {
            "format": "qplot-trusted-derived-payload-v1",
            "kind": key.kind.name.lower(),
            "status": "empty",
            "description": "cached derived result",
            "source": (
                ("run_id", run_id),
                ("run_guid", key.run_guid),
                ("helper_incarnation", 1),
            ),
            "images": (),
        }
        if key.kind is TrustedWorkKind.METADATA:
            payload.update(
                status="ok",
                metadata=(
                    ("run_id", run_id),
                    ("guid", key.run_guid),
                    (
                        "run_fields",
                        (
                            ("run_id", run_id),
                            ("guid", key.run_guid),
                            ("name", f"cached-{key.run_guid}"),
                            ("result_count", 3),
                        ),
                    ),
                    (
                        "parameters",
                        (
                            ("x", "X", "V", (), "numeric"),
                            ("signal", "Signal", "A", ("x",), "numeric"),
                        ),
                    ),
                    ("setpoint_summaries", (("x", 0.0, 1.0, 3),)),
                ),
            )
        return payload

    def put(self, *_args, **_kwargs) -> None:
        self.puts += 1


def _rich_selected_detail(run_id: int, guid: str) -> TrustedSelectedRunDetail:
    parameters = (
        TrustedParameterView("x", "Gate", "V", (), "numeric"),
        TrustedParameterView("signal", "Signal", "A", ("x",), "numeric"),
    )
    summaries = (TrustedSetpointSummary("x", 0.0, 1.0, 3),)
    metadata = (("operator", "Ada"), ("purpose", "selected detail"))
    snapshot = normalize_trusted_snapshot(
        '{"station":{"parameters":{"gate":{"value":1.25,"unit":"V"}}}}'
    )
    run_fields = {
        "run_id": run_id,
        "guid": guid,
        "name": f"detail-{guid}",
        "result_count": 3,
    }
    presentation = build_selected_run_presentation(
        run_fields=run_fields,
        metadata_fields=dict(metadata),
        parameters=tuple(
            {
                "name": parameter.name,
                "label": parameter.label,
                "unit": parameter.unit,
                "depends_on": parameter.depends_on,
                "type": parameter.paramtype,
            }
            for parameter in parameters
        ),
        snapshot_summary={
            "Status": snapshot.status,
            "Message": snapshot.message,
            "Input bytes": snapshot.input_bytes,
            "Rendered nodes": len(snapshot.nodes),
        },
        setpoint_summaries=tuple(
            {
                "name": summary.name,
                "from": summary.first,
                "to": summary.last,
                "steps": summary.steps,
            }
            for summary in summaries
        ),
        unavailable_fields=("optional_field",),
    )
    return TrustedSelectedRunDetail(
        run=TrustedRunRecord(run_id, tuple(run_fields.items())),
        parameters=parameters,
        metadata=metadata,
        snapshot=snapshot,
        setpoint_summaries=summaries,
        presentation=presentation,
        unavailable_fields=("optional_field",),
    )


class _TrackingSnapshotInfoBox(moreInfo):
    """Production details tabs with observable source-free publications."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.displayed_snapshot_sources: list[object | None] = []
        self.displayed_snapshot_sessions: list[str] = []
        self.snapshot_invalidation_count = 0

    def set_snapshot_run_detail(self, detail: TrustedSelectedRunDetail) -> None:
        self.displayed_snapshot_sources.append(detail.snapshot.source)
        self.displayed_snapshot_sessions.append(detail.snapshot.session_token)
        super().set_snapshot_run_detail(detail)

    def invalidate_trusted_snapshot(self) -> None:
        self.snapshot_invalidation_count += 1
        super().invalidate_trusted_snapshot()


def _visible_run_guids(run_list: _RunList) -> tuple[str, ...]:
    viewport = run_list.viewport()
    first = run_list.itemAt(QtCore.QPoint(1, 1))
    assert viewport is not None and first is not None
    visible: list[str] = []
    item = first
    while item is not None:
        rect = run_list.visualItemRect(item)
        if rect.isValid() and rect.top() > viewport.rect().bottom():
            break
        visible.append(str(item.guid))
        item = run_list.itemBelow(item)
    return tuple(visible)


@pytest.fixture(autouse=True)
def fake_coordinator(monkeypatch):
    _FakeCoordinator.created = []
    monkeypatch.setattr(bridge_module, "TrustedWorkCoordinator", _FakeCoordinator)


@pytest.fixture
def bound_bridge(tmp_path):
    path = tmp_path / "trusted.db"
    path.write_bytes(b"qplot-stage5c")
    instance = database_instance(path)
    service = _Service(instance)
    runs = {
        index: {
            "run_id": index,
            "guid": f"guid-{index}",
            "name": f"run-{index}",
            "result_count": index,
        }
        for index in range(1, 13)
    }
    window = _Window(instance, service, runs)
    bridge = TrustedDerivedQtBridge(window)
    bridge.bind_database(instance, runs, service)
    yield window, bridge, _FakeCoordinator.created[-1], runs
    bridge.shutdown()
    QtWidgets.QApplication.processEvents()
    window.hide()
    window.deleteLater()


@pytest.mark.parametrize("failure", ["unrelated", "wrong-database"])
def test_bridge_rejects_invalid_service_without_invalidating_current_binding(
    bound_bridge, failure: str,
) -> None:
    window, bridge, coordinator, runs = bound_bridge
    instance = window._loaded_database_instance
    invalid = (
        object() if failure == "unrelated"
        else _Service(replace(instance, identity=(7, 12345)))
    )
    expected_error = TypeError if failure == "unrelated" else ValueError
    before = bridge._binding_serial
    with pytest.raises(expected_error):
        bridge.bind_database(instance, runs, invalid)
    assert bridge._binding_serial == before
    assert bridge._coordinator is coordinator
    assert bridge._service is window._trusted_read_service


def _selected_detail_publication(
    bridge: TrustedDerivedQtBridge,
    coordinator: Any,
    detail: TrustedSelectedRunDetail,
    *,
    helper_incarnation: int = 1,
    selection_generation: int = 7,
) -> TrustedSelectedDetailPublication:
    guid = str(detail.run.as_dict()["guid"])
    publication = _publication(
        bridge,
        coordinator,
        guid,
        TrustedWorkKind.METADATA,
        helper_incarnation=helper_incarnation,
    )
    run_index = next(
        index for index, run in enumerate(coordinator.runs) if run.run_guid == guid
    )
    return TrustedSelectedDetailPublication(
        generation=publication.generation,
        key=publication.key,
        run_index=run_index,
        run_id=detail.run.run_id,
        run_guid=guid,
        helper_incarnation=helper_incarnation,
        selection_generation=selection_generation,
        detail=detail,
    )


def _image_publication(bridge, coordinator, guid, kind):
    publication = _publication(bridge, coordinator, guid, kind)
    image = QtGui.QImage(4, 3, QtGui.QImage.Format.Format_RGBA8888)
    image.fill(QtGui.QColor("#336699"))
    data = QtCore.QByteArray()
    buffer = QtCore.QBuffer(data)
    buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    payload = dict(publication.result)
    payload["images"] = (
        (
            ("encoding", "png"),
            ("width", 4),
            ("height", 3),
            ("dependent", "signal"),
            ("dimensions", 1),
            ("sampled_points", 3),
            ("bytes", bytes(data)),
        ),
    )
    return WorkPublication(
        publication.generation,
        publication.key,
        payload,
        publication.is_current_selection,
    )


def _bind_real_detail_bridge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    *,
    selected_guid: str,
    details: dict[int, TrustedSelectedRunDetail],
    releases: dict[int, threading.Event] | None = None,
):
    path = tmp_path / "selected-detail.db"
    path.write_bytes(b"selected-detail")
    instance = database_instance(path)
    runs = {
        run_id: {
            "run_id": run_id,
            "guid": detail.run.as_dict()["guid"],
            "name": f"run-{run_id}",
            "result_count": 3,
        }
        for run_id, detail in details.items()
    }
    service = _SelectedService(instance, details, releases=releases)
    cache = _DerivedCacheHits(
        {str(metadata["guid"]): run_id for run_id, metadata in runs.items()}
    )

    def coordinator_factory(database, derived_runs, active_service, **kwargs):
        return _RealTrustedWorkCoordinator(
            database,
            derived_runs,
            active_service,
            cache=cache,
            **kwargs,
        )

    monkeypatch.setattr(
        bridge_module,
        "TrustedWorkCoordinator",
        coordinator_factory,
    )
    window = _Window(instance, service, runs)
    seed_run_selection(window, guid=selected_guid)
    bridge = TrustedDerivedQtBridge(window)
    bridge.bind_database(instance, runs, service)
    coordinator = bridge.coordinator
    assert coordinator is not None
    return window, bridge, coordinator, service, cache


def _shutdown_real_bridge(window: _Window, bridge: TrustedDerivedQtBridge) -> None:
    bridge.shutdown()
    _process_until(lambda: not bridge.background_active())
    window.hide()
    window.deleteLater()


def test_snapshot_browsing_survives_only_cursor_progress(monkeypatch, tmp_path) -> None:
    """The visible Snapshot must still accept Load more while proof pages advance."""
    monkeypatch.setattr(bridge_module, "TrustedWorkCoordinator", _RealTrustedWorkCoordinator)
    path = tmp_path / "progressive-source"
    path.write_bytes(b"synthetic")
    instance = database_instance(path)
    detail = replace(
        _rich_selected_detail(1, "guid-1"),
        snapshot=normalize_trusted_snapshot(json.dumps({f"key{i}": i for i in range(500)})),
    )
    gates = [threading.Event() for _ in range(4)]

    class ProgressiveService(_SelectedService):
        page = 0

        def submit_derived_source(self, run_id: int, *, deadline=None):
            self.page += 1
            page = self.page
            assert gates[page - 1].wait(5)
            observation = TrustedDerivedSourceObservation(
                1, instance, run_id, "guid-1", self.source_revision_namespace.nonce,
                1, 1, "results", ("id", "x", "signal"), b"schema",
                20_000 if page < 3 else 21_000, detail.parameters, ("signal",),
                (21_000,), ("id", "x", "signal"), (),
                progressive_layout_pending=page < 4,
                progressive_layout_cursor=4096 * page if page < 4 else 0,
            )
            return SimpleNamespace(done=True, wait=lambda timeout: observation)

    class BrowsingInfo(_TrackingSnapshotInfoBox):
        rejections = 0

        def reject_snapshot_request(self, request):
            self.rejections += 1
            return super().reject_snapshot_request(request)

    service = ProgressiveService(instance, {1: detail})
    runs = {1: detail.run.as_dict()}
    window = _Window(instance, service, runs)
    seed_run_selection(window, guid="guid-1")
    info = BrowsingInfo(window)
    window.infoBox = info
    window.layout().addWidget(info)
    bridge = TrustedDerivedQtBridge(window)
    try:
        bridge.bind_database(instance, runs, service)
        gates[0].set()
        _process_until(lambda: service.page == 2)
        tree = info.snapshot
        first = tree.topLevelItemCount()
        more = tree.topLevelItem(first - 1)
        assert more.text(0) == TRUSTED_SNAPSHOT_LOAD_MORE_TEXT
        gates[1].set()
        _process_until(lambda: service.page == 3)
        tree.itemActivated.emit(more, 0)
        _process_until(lambda: info.rejections or tree.topLevelItemCount() > first)
        assert tree.topLevelItemCount() > first
        assert len(service.selected_submissions) == 1
        # A new result watermark is a real revision even if still inconclusive.
        gates[2].set()
        _process_until(lambda: service.page == 4)
        previous = tree.topLevelItemCount()
        tree.itemActivated.emit(tree.topLevelItem(previous - 1), 0)
        _process_until(lambda: info.rejections or tree.topLevelItemCount() != previous)
        assert info.rejections == 1
        assert tree.topLevelItemCount() == previous
    finally:
        for gate in gates:
            gate.set()
        _shutdown_real_bridge(window, bridge)


def _install_snapshot_session(
    window: _Window,
    bridge: TrustedDerivedQtBridge,
    coordinator: _FakeCoordinator,
    source: _BlockingSnapshotSource,
) -> tuple[TrustedSelectedRunDetail, TrustedSelectedDetailPublication]:
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    detail = _with_snapshot_source(_rich_selected_detail(1, "guid-1"), source)
    publication = _selected_detail_publication(bridge, coordinator, detail)
    bridge._publish_selected_detail(publication)
    return detail, publication


def _wait_snapshot_worker_without_qt(
    bridge: TrustedDerivedQtBridge,
    timeout: float = 2.0,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _work, futures = bridge._snapshot_session.pending_counts()
        if not futures:
            return
        time.sleep(0.002)
    raise AssertionError("Snapshot worker did not finish")


def test_snapshot_source_is_detached_and_page_and_value_publish_on_owner(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    owner = threading.get_ident()
    source = _BlockingSnapshotSource("snapshot-session-1")
    detail, _publication = _install_snapshot_session(
        window,
        bridge,
        coordinator,
        source,
    )

    displayed = window.infoBox.active_detail
    retained = bridge._selected_detail_publication
    assert displayed is not None and displayed is not detail
    assert displayed.snapshot.source is None
    assert retained is not None and retained.detail.snapshot.source is None
    assert bridge._snapshot_session.source is source

    page_request = SnapshotTreePageRequest(
        source.session_token,
        "root-container",
        None,
    )
    window.infoBox.snapshotPageRequested.emit(page_request)
    assert source.started.wait(1.0)
    assert bridge.background_active()
    source.release.set()
    _process_until(lambda: len(window.infoBox.snapshot_pages) == 1)

    page, page_thread = window.infoBox.snapshot_pages[0]
    assert page.parent_handle == "root-container"
    assert page_thread == owner
    assert source.calls[0][3] != owner

    value_request = SnapshotTreeValueRequest(
        source.session_token,
        "full-value-handle",
        "/Snapshot/value (value)",
        "root-container",
        None,
    )
    window.infoBox.snapshotFullValueRequested.emit(value_request)
    _process_until(lambda: len(window.infoBox.snapshot_values) == 1)
    accepted_request, result, value_thread = window.infoBox.snapshot_values[0]
    assert accepted_request is value_request
    assert result.text == "complete value"
    assert value_thread == owner
    assert not window.infoBox.snapshot_rejections


@pytest.mark.parametrize("request_kind", ["page", "value"])
def test_snapshot_result_queued_past_owner_deadline_is_rejected(
    bound_bridge,
    request_kind,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    source = _BlockingSnapshotSource("snapshot-owner-deadline")
    _install_snapshot_session(window, bridge, coordinator, source)
    if request_kind == "page":
        request = SnapshotTreePageRequest(
            source.session_token,
            "root-container",
            None,
        )
        window.infoBox.snapshotPageRequested.emit(request)
    else:
        request = SnapshotTreeValueRequest(
            source.session_token,
            "full-value-handle",
            "/Snapshot/value (value)",
            "root-container",
            None,
        )
        window.infoBox.snapshotFullValueRequested.emit(request)
    assert source.started.wait(1.0)
    source.release.set()
    assert source.finished.wait(1.0)
    _wait_snapshot_worker_without_qt(bridge)
    with bridge._snapshot_session._lock:
        work = next(iter(bridge._snapshot_session._slots.values()))

    with patch.object(snapshot_module.time, "monotonic", return_value=work.deadline):
        bridge._publish_snapshot_results()

    assert not window.infoBox.snapshot_pages
    assert not window.infoBox.snapshot_values
    assert [item for item, _thread in window.infoBox.snapshot_rejections] == [request]


def test_many_snapshot_sessions_retain_only_current_source_and_replace_tree(
    tmp_path,
) -> None:
    path = tmp_path / "many-snapshot-sessions.db"
    path.write_bytes(b"many-snapshot-sessions")
    instance = database_instance(path)
    service = _Service(instance)
    runs = {
        1: {
            "run_id": 1,
            "guid": "guid-1",
            "name": "run-1",
            "result_count": 150,
        }
    }
    window = _Window(instance, service, runs)
    info_box = _TrackingSnapshotInfoBox(window)
    window.infoBox = info_box
    layout = window.layout()
    assert layout is not None
    layout.addWidget(info_box)
    bridge = TrustedDerivedQtBridge(window)
    bridge.bind_database(instance, runs, service)
    coordinator = _FakeCoordinator.created[-1]
    base_detail = _rich_selected_detail(1, "guid-1")
    sources = []
    prior_cancel_events: list[threading.Event] = []
    session_count = 24

    try:
        seed_run_selection(window, guid="guid-1")
        bridge.select_run("guid-1")
        for session_index in range(session_count):
            prefix = f"session_{session_index:02d}_field_"
            snapshot = normalize_trusted_snapshot(
                json.dumps(
                    {
                        f"{prefix}{field_index:03d}": field_index
                        for field_index in range(150)
                    },
                    separators=(",", ":"),
                )
            )
            assert snapshot.source is not None
            sources.append(snapshot.source)
            detail = replace(base_detail, snapshot=snapshot)
            bridge._publish_selected_detail(
                _selected_detail_publication(bridge, coordinator, detail)
            )

            assert bridge._snapshot_session.source is snapshot.source
            assert bridge._selected_detail_publication is not None
            assert bridge._selected_detail_publication.detail.snapshot.source is None
            assert info_box.displayed_snapshot_sources[-1] is None
            assert info_box.snapshot.snapshotSessionToken == snapshot.session_token
            assert all(cancel.is_set() for cancel in prior_cancel_events)

            snapshot_tree = info_box.snapshot
            assert snapshot_tree.topLevelItemCount() == 128
            current_keys = tuple(
                snapshot_tree.topLevelItem(index).text(0)
                for index in range(snapshot_tree.topLevelItemCount())
            )
            assert current_keys[:-1] == tuple(
                f"{prefix}{field_index:03d}" for field_index in range(127)
            )
            assert current_keys[-1] == TRUSTED_SNAPSHOT_LOAD_MORE_TEXT
            assert all(
                value is not source
                for source in sources
                for value in snapshot_tree.__dict__.values()
            )

            if session_index + 1 < session_count:
                current_cancel = bridge._snapshot_session._cancelled
                assert current_cancel is not None and not current_cancel.is_set()
                prior_cancel_events.append(current_cancel)
                snapshot_tree.itemActivated.emit(
                    snapshot_tree.topLevelItem(127),
                    0,
                )

        _process_until(lambda: not bridge.background_active(), timeout=5.0)
        QtWidgets.QApplication.processEvents()

        assert bridge._snapshot_session.source is sources[-1]
        assert all(bridge._snapshot_session.source is not source for source in sources[:-1])
        assert all(cancel.is_set() for cancel in prior_cancel_events)
        assert info_box.displayed_snapshot_sources == [None] * session_count
        assert len(info_box.displayed_snapshot_sessions) == session_count
        assert info_box.displayed_snapshot_sessions[-1] == sources[-1].session_token
        assert info_box.snapshot_invalidation_count >= session_count
        assert info_box.snapshot.topLevelItemCount() == 128
        assert (
            info_box.snapshot.topLevelItem(0)
            .text(0)
            .startswith(f"session_{session_count - 1:02d}_")
        )
        assert info_box.snapshot.topLevelItem(127).text(0) == (
            TRUSTED_SNAPSHOT_LOAD_MORE_TEXT
        )
    finally:
        bridge.shutdown()
        _process_until(lambda: not bridge.background_active())
        window.hide()
        window.deleteLater()


def test_snapshot_diagnostic_without_source_is_still_accepted(bound_bridge) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    detail = replace(
        _rich_selected_detail(1, "guid-1"),
        snapshot=normalize_trusted_snapshot(None),
    )
    bridge._publish_selected_detail(
        _selected_detail_publication(bridge, coordinator, detail)
    )

    assert window.infoBox.active_detail is detail
    assert detail.snapshot.source is None
    assert detail.snapshot.session_token == ""
    assert bridge._snapshot_session.source is None


@pytest.mark.parametrize("request_kind", ["page", "value"])
def test_snapshot_widget_rejection_releases_exact_request(
    bound_bridge,
    request_kind,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    source = _BlockingSnapshotSource("snapshot-widget-rejection")
    _install_snapshot_session(window, bridge, coordinator, source)
    request = SnapshotTreeValueRequest(
        source.session_token,
        "value-handle",
        "/Snapshot/value (value)",
        "root-parent",
        None,
    )
    if request_kind == "page":
        request = SnapshotTreePageRequest(
            source.session_token,
            "root-parent",
            None,
        )
        window.infoBox.accept_snapshot_pages = False
        window.infoBox.snapshotPageRequested.emit(request)
    else:
        window.infoBox.accept_snapshot_values = False
        window.infoBox.snapshotFullValueRequested.emit(request)
    assert source.started.wait(1.0)
    source.release.set()
    _process_until(lambda: bool(window.infoBox.snapshot_rejections))

    assert [item for item, _thread in window.infoBox.snapshot_rejections] == [request]
    assert not window.infoBox.snapshot_pages
    assert not window.infoBox.snapshot_values


@pytest.mark.parametrize("request_kind", ["page", "value"])
@pytest.mark.parametrize(
    "stale_component",
    [
        "database_instance",
        "binding_serial",
        "coordinator_generation",
        "helper_incarnation",
        "source_revision",
        "selection_generation",
        "run_index",
        "run_id",
        "run_guid",
        "service_session_generation",
        "snapshot_token",
        "source_identity",
        "parent_handle",
        "continuation",
    ],
)
def test_late_snapshot_result_is_rejected_by_every_fence_component(
    bound_bridge,
    tmp_path,
    request_kind,
    stale_component,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    source = _BlockingSnapshotSource("snapshot-stale-session")
    _install_snapshot_session(
        window,
        bridge,
        coordinator,
        source,
    )
    request = SimpleNamespace(
        session_token=source.session_token,
        parent_handle="parent-1",
        continuation="cursor-1",
        handle="value-1",
        path="/Snapshot/value (value)",
    )
    if request_kind == "page":
        window.infoBox.snapshotPageRequested.emit(request)
    else:
        window.infoBox.snapshotFullValueRequested.emit(request)
    assert source.started.wait(1.0)
    source.release.set()
    assert source.finished.wait(1.0)
    _wait_snapshot_worker_without_qt(bridge)

    retained = bridge._selected_detail_publication
    assert retained is not None
    if stale_component == "database_instance":
        other_path = tmp_path / "other-snapshot.db"
        other_path.write_bytes(b"other snapshot")
        bridge._database_instance = database_instance(other_path)
    elif stale_component == "binding_serial":
        bridge._binding_serial += 1
    elif stale_component == "coordinator_generation":
        assert bridge._coordinator_generation is not None
        bridge._coordinator_generation += 1
    elif stale_component == "helper_incarnation":
        bridge._selected_detail_publication = replace(
            retained,
            helper_incarnation=retained.helper_incarnation + 1,
        )
    elif stale_component == "source_revision":
        bridge._selected_detail_publication = replace(
            retained,
            key=replace(
                retained.key,
                source_revision=TrustedSourceRevision(b"stale-source"),
            ),
        )
    elif stale_component == "selection_generation":
        bridge._selected_detail_publication = replace(
            retained,
            selection_generation=retained.selection_generation + 1,
        )
    elif stale_component == "run_index":
        bridge._selected_detail_publication = replace(
            retained,
            run_index=retained.run_index + 1,
        )
    elif stale_component == "run_id":
        bridge._selected_detail_publication = replace(
            retained,
            run_id=retained.run_id + 1,
        )
    elif stale_component == "run_guid":
        bridge._selected_detail_publication = replace(
            retained,
            run_guid="guid-2",
        )
    elif stale_component == "service_session_generation":
        window._trusted_read_service._session_generation += 1
    elif stale_component == "snapshot_token":
        bridge._snapshot_session._token = "new-snapshot-token"
    elif stale_component == "source_identity":
        bridge._snapshot_session._source = object()
    elif stale_component == "parent_handle":
        request.parent_handle = "parent-2"
    elif stale_component == "continuation":
        request.continuation = "cursor-2"
    else:  # pragma: no cover - parametrization is exhaustive
        raise AssertionError(stale_component)

    # The worker drops its live-future marker before emitting the queued Qt
    # signal. One processEvents call may precede that emission entirely.
    _process_until(lambda: bool(window.infoBox.snapshot_rejections))
    assert not window.infoBox.snapshot_pages
    assert not window.infoBox.snapshot_values
    assert [item for item, _thread in window.infoBox.snapshot_rejections] == [request]


def test_snapshot_executor_has_one_worker_two_slots_and_cancels_with_session(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    source = _BlockingSnapshotSource("snapshot-bounded-session")
    _install_snapshot_session(window, bridge, coordinator, source)
    requests = [
        SnapshotTreePageRequest(source.session_token, f"parent-{index}", None)
        for index in range(3)
    ]

    window.infoBox.snapshotPageRequested.emit(requests[0])
    assert source.started.wait(1.0)
    window.infoBox.snapshotPageRequested.emit(requests[1])
    window.infoBox.snapshotPageRequested.emit(requests[2])

    assert len(source.calls) == 1
    assert bridge.background_active()
    assert [item for item, _thread in window.infoBox.snapshot_rejections] == [
        requests[2]
    ]

    bridge.source_changed((1,))
    _process_until(lambda: not bridge.background_active())
    assert bridge._snapshot_session.source is None
    assert not window.infoBox.snapshot_pages


def test_snapshot_batch_rechecks_selection_after_each_widget_publication(
    bound_bridge,
    monkeypatch,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    source = _BlockingSnapshotSource("snapshot-reentrant-selection")
    _install_snapshot_session(window, bridge, coordinator, source)
    requests = [
        SnapshotTreePageRequest(source.session_token, f"parent-{index}", None)
        for index in range(2)
    ]
    for request in requests:
        window.infoBox.snapshotPageRequested.emit(request)
    source.release.set()
    _wait_snapshot_worker_without_qt(bridge)

    accept = window.infoBox.accept_snapshot_page

    def accept_then_change_selection(page):
        accepted = accept(page)
        seed_run_selection(window, guid="guid-2")
        bridge.select_run("guid-2")
        return accepted

    monkeypatch.setattr(
        window.infoBox, "accept_snapshot_page", accept_then_change_selection,
    )
    bridge._publish_snapshot_results()

    assert len(window.infoBox.snapshot_pages) == 1
    assert [request for request, _thread in window.infoBox.snapshot_rejections] == [
        requests[1]
    ]


def test_replaced_snapshot_session_releases_cancelled_work_source(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    first = _BlockingSnapshotSource("snapshot-replaced-first")
    _install_snapshot_session(window, bridge, coordinator, first)
    request = SnapshotTreePageRequest(
        first.session_token,
        "root-container",
        None,
    )
    window.infoBox.snapshotPageRequested.emit(request)
    assert first.started.wait(1.0)
    with bridge._snapshot_session._lock:
        cancelled_work = next(iter(bridge._snapshot_session._slots.values()))
    assert cancelled_work.source is first

    second = _BlockingSnapshotSource("snapshot-replaced-second")
    detail = _with_snapshot_source(_rich_selected_detail(1, "guid-1"), second)
    bridge._publish_selected_detail(
        _selected_detail_publication(bridge, coordinator, detail)
    )

    assert bridge._snapshot_session.source is second
    assert cancelled_work.source is None
    assert first.finished.wait(1.0)
    _process_until(lambda: not bridge.background_active())
    assert not window.infoBox.snapshot_pages


@pytest.mark.parametrize("request_kind", ["page", "value"])
def test_shutdown_rejects_late_snapshot_page_or_dialog(
    bound_bridge,
    request_kind,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    source = _BlockingSnapshotSource("snapshot-shutdown")
    _install_snapshot_session(window, bridge, coordinator, source)
    if request_kind == "page":
        request = SnapshotTreePageRequest(
            source.session_token,
            "root-container",
            None,
        )
        window.infoBox.snapshotPageRequested.emit(request)
    else:
        request = SnapshotTreeValueRequest(
            source.session_token,
            "full-value-handle",
            "/Snapshot/value (value)",
            "root-container",
            None,
        )
        window.infoBox.snapshotFullValueRequested.emit(request)
    assert source.started.wait(1.0)
    with bridge._snapshot_session._lock:
        cancelled_work = next(iter(bridge._snapshot_session._slots.values()))

    bridge.shutdown()

    assert bridge._snapshot_session.source is None
    assert cancelled_work.source is None
    assert source.finished.wait(1.0)
    _process_until(lambda: not bridge.background_active())
    QtWidgets.QApplication.processEvents()
    assert not window.infoBox.snapshot_pages
    assert not window.infoBox.snapshot_values
    assert [item for item, _thread in window.infoBox.snapshot_rejections] == [request]


def test_selected_metadata_cache_hit_carries_bounded_detail_without_losing_preview(
    monkeypatch,
    tmp_path,
) -> None:
    detail = _rich_selected_detail(1, "guid-1")
    window, bridge, coordinator, service, cache = _bind_real_detail_bridge(
        monkeypatch,
        tmp_path,
        selected_guid="guid-1",
        details={1: detail},
    )
    try:
        _process_until(lambda: bool(window.RunList.metadata_updates))

        assert ("guid-1", TrustedWorkKind.METADATA) in cache.hits
        _process_until(lambda: bool(service.selected_submissions))
        assert [run_id for run_id, _kwargs in service.selected_submissions] == [1]
        _process_until(lambda: window.infoBox.active_detail is not None)
        accepted_detail = window.infoBox.active_detail
        assert accepted_detail is not detail
        assert accepted_detail.snapshot.source is None
        assert bridge._snapshot_session.source is detail.snapshot.source

        raw_keys = {node.key for node in detail.presentation.raw.nodes}
        assert {
            "Run",
            "Metadata",
            "Snapshot",
            "Parameters",
            "Setpoint summaries",
            "Unavailable fields",
        } <= raw_keys
        assert detail.presentation.raw.status == "truncated"
        assert detail.presentation.metadata.status == "available"
        assert detail.snapshot.status == "available"
        assert window.infoBox.preview.current_guid == "guid-1"
        assert cache.puts == 0

        accepted_count = len(window.infoBox.details)
        derived_count = len(window.infoBox.metadata)
        bridge._publish(
            _publication(
                bridge,
                coordinator,
                "guid-1",
                TrustedWorkKind.METADATA,
            )
        )
        bridge._publish(
            _image_publication(
                bridge,
                coordinator,
                "guid-1",
                TrustedWorkKind.THUMBNAIL,
            )
        )
        bridge._publish(
            _image_publication(
                bridge,
                coordinator,
                "guid-1",
                TrustedWorkKind.PREVIEW,
            )
        )

        assert window.infoBox.active_detail is accepted_detail
        assert len(window.infoBox.details) == accepted_count
        assert len(window.infoBox.metadata) == derived_count
        assert window.infoBox.preview.current_guid == "guid-1"
    finally:
        _shutdown_real_bridge(window, bridge)


def test_reselection_rejects_stale_selected_detail_and_preserves_newer_tabs(
    monkeypatch,
    tmp_path,
) -> None:
    first_release = threading.Event()
    first = _rich_selected_detail(1, "guid-1")
    second = _rich_selected_detail(2, "guid-2")
    window, bridge, coordinator, service, _cache = _bind_real_detail_bridge(
        monkeypatch,
        tmp_path,
        selected_guid="guid-1",
        details={1: first, 2: second},
        releases={1: first_release},
    )
    try:
        _process_until(
            lambda: any(run_id == 1 for run_id, _ in service.selected_submissions)
        )

        seed_run_selection(window, guid="guid-2")
        bridge.select_run("guid-2")
        bridge._apply_priority()
        first_release.set()
        _process_until(
            lambda: any(run_id == 2 for run_id, _ in service.selected_submissions)
        )
        _process_until(
            lambda: (
                window.infoBox.active_detail is not None
                and window.infoBox.active_detail.run.run_id == 2
            )
        )
        accepted_second = window.infoBox.active_detail

        assert all(detail is not first for detail, _thread in window.infoBox.details)
        assert accepted_second is not second
        assert accepted_second.snapshot.source is None
        assert bridge._snapshot_session.source is second.snapshot.source
        assert window.infoBox.preview.current_guid == "guid-2"

        bridge._publish(
            _publication(
                bridge,
                coordinator,
                "guid-1",
                TrustedWorkKind.METADATA,
            )
        )
        bridge._publish(
            _publication(
                bridge,
                coordinator,
                "guid-2",
                TrustedWorkKind.METADATA,
            )
        )

        assert window.infoBox.active_detail is accepted_second
        assert window.infoBox.preview.current_guid == "guid-2"
    finally:
        first_release.set()
        _shutdown_real_bridge(window, bridge)


def test_selected_metadata_clears_count_in_overview_and_preview(bound_bridge):
    window, bridge, coordinator, _runs = bound_bridge
    info_box = _TrackingSnapshotInfoBox(window)
    window.infoBox = info_box
    window.layout().addWidget(info_box)
    info_box.preview.set_trusted_derived_runs(window.RunList.all_run_metadata())
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    base = _publication(bridge, coordinator, "guid-1", TrustedWorkKind.METADATA)

    def publish(fields):
        payload = dict(base.result)
        metadata = dict(payload["metadata"])
        metadata["run_fields"] = tuple(
            {"run_id": 1, "guid": "guid-1", **fields}.items()
        )
        payload["metadata"] = tuple(metadata.items())
        bridge._publish(replace(base, result=payload))

    def overview():
        return {
            info_box.overview.item(row, 0).text():
            info_box.overview.item(row, 1).text()
            for row in range(info_box.overview.rowCount())
        }

    publish({"result_count": 6, "read_setpoint_count": 6})
    assert overview()["Data points"] == "6"
    publish({})
    assert overview()["Data points"] == "6"
    for _ in range(3):
        publish({"result_count": 106, "read_setpoint_count": None})
        assert "Data points" not in overview()
        assert info_box.preview.run_metadata["guid-1"]["read_setpoint_count"] is None
        publish({})
        assert "Data points" not in overview()


def test_metadata_revision_change_invalidates_viewer_until_current_detail_arrives(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    info_box = _TrackingSnapshotInfoBox(window)
    window.infoBox = info_box
    window.layout().addWidget(info_box)
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")

    def selected_detail(text):
        detail = _rich_selected_detail(1, "guid-1")
        return replace(
            detail,
            presentation=build_selected_run_presentation(
                run_fields=detail.run.as_dict(),
                metadata_fields={"operator": text},
                parameters=(),
                setpoint_summaries=(),
                snapshot_summary={},
                unavailable_fields=(),
            ),
        )

    def open_operator_value(text):
        value = next(
            value for value in info_box._trusted_full_values.values()
            if value.text == text
        )
        info_box._show_trusted_full_value(value.identifier, "/Metadata/operator")
        dialog = info_box._full_value_dialog
        assert dialog is not None
        assert dialog._exact_text == text
        return dialog

    old_text = "old operator " * 200
    bridge._publish_selected_detail(
        _selected_detail_publication(bridge, coordinator, selected_detail(old_text))
    )
    dialog = open_operator_value(old_text)
    retained = bridge._selected_detail_publication
    metadata = _publication(bridge, coordinator, "guid-1", TrustedWorkKind.METADATA)

    # Same-revision background metadata must leave an open exact viewer alone.
    bridge._publish(metadata)
    assert bridge._selected_detail_publication is retained
    assert info_box._full_value_dialog is dialog
    assert dialog._exact_text == old_text

    revision = TrustedSourceRevision(b"refined-metadata-revision")
    coordinator._runs = tuple(
        replace(run, source_revision=revision) if run.run_guid == "guid-1" else run
        for run in coordinator.runs
    )
    bridge._publish(replace(metadata, key=replace(metadata.key, source_revision=revision)))
    assert bridge._selected_detail_publication is None
    assert bridge._snapshot_session.source is None
    assert info_box._full_value_dialog is None
    assert not info_box._trusted_full_values
    assert dialog._exact_text is None

    # A new accepted detail restores current values, never the retired backing.
    new_text = "new operator " * 200
    bridge._publish_selected_detail(
        _selected_detail_publication(bridge, coordinator, selected_detail(new_text))
    )
    assert open_operator_value(new_text) is not dialog
    assert all(value.text != old_text for value in info_box._trusted_full_values.values())


def test_selection_source_helper_database_and_shutdown_boundaries_invalidate_viewer(
    bound_bridge,
) -> None:
    window, bridge, _coordinator, _runs = bound_bridge
    baseline = window.infoBox.full_value_invalidations

    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    assert window.infoBox.full_value_invalidations == baseline + 1

    bridge.source_changed((1,))
    assert window.infoBox.full_value_invalidations == baseline + 2

    bridge.helper_restarted()
    assert window.infoBox.full_value_invalidations == baseline + 3

    seed_run_selection(window, guid="guid-2")
    bridge.select_run("guid-2")
    assert window.infoBox.full_value_invalidations == baseline + 4

    bridge.clear_database()
    assert window.infoBox.full_value_invalidations == baseline + 5


def test_fast_baseline_commits_before_bridge_start_and_legacy_enrichment() -> None:
    first = _lifecycle_instance("first.db", (1, 1))
    second = _lifecycle_instance("second.db", (1, 2))
    old_service = _LifecycleService(first)
    new_service = _LifecycleService(second, accepted=False)
    worker = _FakeLoadWorker(new_service)
    harness = _LifecycleHarness(first, old_service)
    callbacks = []

    class DeferredBridge:
        def __init__(self) -> None:
            self.suspended = 0
            self.cleared = 0
            self.bindings = []

        def suspend_publications(self) -> None:
            self.suspended += 1

        def clear_database(self) -> None:
            self.cleared += 1

        def bind_database(self, instance, runs, service) -> None:
            self.bindings.append((instance, dict(runs), service))

    bridge = DeferredBridge()
    harness._trusted_derived_bridge = bridge
    observed = {
        first.logical_path: first,
        second.logical_path: second,
    }
    with (
        patch.object(
            database_actions,
            "get_DB_location",
            return_value=first.logical_path,
        ),
        patch.object(
            database_actions,
            "database_instance",
            side_effect=lambda path: observed[str(path)],
        ),
        patch.object(load_ui, "DatabaseLoadWorker", return_value=worker),
        patch.object(database_actions, "set_qcodes_database_location"),
        patch.object(database_actions, "log_event"),
        patch.object(
            database_actions.QtCore.QTimer,
            "singleShot",
            side_effect=lambda _delay, callback: callbacks.append(callback),
        ),
    ):
        assert harness.load_file(second.logical_path)
        generation = harness.database_load_generation
        new_service.accepted = True
        runs = {9: {"guid": "guid-b", "run_timestamp": 9.0}}
        harness.database_load_finished(
            generation,
            second.logical_path,
            runs,
            None,
            worker,
        )

        assert harness.RunList.all_run_metadata() == runs
        assert harness.fileTextbox.text() == second.logical_path
        assert bridge.bindings == []
        assert bridge.cleared == 1
        assert harness.detail_loads == []
        assert callbacks
        callbacks[-1]()

    assert bridge.bindings == [(second, runs, new_service)]
    assert bridge.suspended == 1


def test_worker_wakeups_are_coalesced_and_all_ui_mutation_is_on_gui_thread(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    owner = threading.get_ident()
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    polls_before = coordinator.poll_count
    coordinator.pending.extend(
        (
            _publication(bridge, coordinator, "guid-1", TrustedWorkKind.METADATA),
            _image_publication(
                bridge, coordinator, "guid-1", TrustedWorkKind.THUMBNAIL
            ),
            _image_publication(bridge, coordinator, "guid-1", TrustedWorkKind.PREVIEW),
        )
    )

    threads = [threading.Thread(target=coordinator.wakeup) for _ in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    _process_until(lambda: len(window.RunList.preview_updates) == 1)
    assert coordinator.poll_count == polls_before + 1
    assert coordinator.poll_threads[-1:] == [owner]
    mutation_threads = [entry[2] for entry in window.RunList.metadata_updates]
    mutation_threads += [entry[2] for entry in window.RunList.preview_updates]
    mutation_threads += [entry[2] for entry in window.RunList.generating_updates]
    mutation_threads += window.infoBox.preview.threads
    mutation_threads += [entry[1] for entry in window.infoBox.metadata]
    assert mutation_threads and set(mutation_threads) == {owner}


def test_metadata_loading_tracks_current_publications_and_terminal_failures(bound_bridge):
    window, bridge, coordinator, runs = bound_bridge
    assert window.RunList.metadata_loading == {run["guid"] for run in runs.values()}
    first = _publication(bridge, coordinator, "guid-1", TrustedWorkKind.METADATA)
    bridge._publish(first)
    assert "guid-1" not in window.RunList.metadata_loading

    bridge.suspend_publications()
    window.RunList.set_runs(runs)
    bridge.resume_publications()
    assert window.RunList.metadata_loading == {f"guid-{index}" for index in range(2, 13)}

    bridge.source_changed((1,))
    assert "guid-1" in window.RunList.metadata_loading
    bridge._publish(first)
    assert "guid-1" in window.RunList.metadata_loading
    bridge._publish(_publication(bridge, coordinator, "guid-1", TrustedWorkKind.METADATA,
                                status="error", description="Unavailable metadata"))
    assert "guid-1" not in window.RunList.metadata_loading

    bridge.helper_restarted()
    assert window.RunList.metadata_loading == {run["guid"] for run in runs.values()}
    bridge.clear_database()
    assert window.RunList.metadata_loading == set()


def test_reconciliation_constructs_only_added_rows(bound_bridge, monkeypatch):
    window, bridge, coordinator, runs = bound_bridge
    constructed = []
    make_run = bridge_module.TrustedDerivedRun

    def count_run(run_id, guid, revision):
        constructed.append(run_id)
        return make_run(run_id, guid, revision)

    monkeypatch.setattr(bridge_module, "TrustedDerivedRun", count_run)
    bridge.reconcile_runs(runs)
    for run_id in (13, 14, 15):
        runs = {**runs, run_id: {"guid": f"guid-{run_id}", "name": "new"}}
        window.RunList.set_runs(runs)
        bridge.reconcile_runs(runs)
    assert constructed == [13, 14, 15]
    assert [run.run_id for run in coordinator.runs] == list(runs)


def test_appended_rows_start_loading_without_resetting_existing_rows(bound_bridge):
    window, bridge, coordinator, runs = bound_bridge
    extended = {**runs, 13: {"guid": "guid-13", "name": "new"}}
    window.RunList.set_runs(extended)
    bridge.reconcile_runs(extended)
    assert window.RunList.metadata_loading == {"guid-13"}
    bridge._publish(_publication(bridge, coordinator, "guid-13", TrustedWorkKind.METADATA))
    assert window.RunList.metadata_loading == set()


def test_selection_sort_scroll_and_resize_feed_stable_priority_without_rebuild(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    original = coordinator
    seed_run_selection(window, guid="guid-7")
    window.RunList.sortItems(0, QtCore.Qt.SortOrder.DescendingOrder)
    window.RunList.scrollToTop()
    for _ in range(20):
        bridge.request_priority_update()
    _process_until(lambda: bool(coordinator.visible_updates))

    visible_guids = []
    for index in coordinator.visible_updates[-1]:
        visible_guids.append(coordinator.runs[index].run_guid)
    assert coordinator.selections[-1] == 6
    assert coordinator.priority_updates[-1] == (
        6,
        coordinator.visible_updates[-1],
    )
    assert visible_guids
    assert visible_guids[0] == window.RunList.topLevelItem(0).guid
    assert bridge.coordinator is original

    prior_updates = len(coordinator.visible_updates)
    seed_run_selection(window, guid="guid-3")
    window.RunList.scrollToBottom()
    window.RunList.resize(520, 260)
    for _ in range(50):
        bridge.request_priority_update()
    _process_until(lambda: len(coordinator.visible_updates) > prior_updates)
    assert len(coordinator.visible_updates) == prior_updates + 1
    assert coordinator.selections[-1] == 2
    assert coordinator.priority_updates[-1] == (
        2,
        coordinator.visible_updates[-1],
    )
    assert bridge.coordinator is original


def test_idle_append_adopts_current_sorted_view_before_first_new_claim(
    bound_bridge,
) -> None:
    window, bridge, coordinator, runs = bound_bridge
    _process_until(lambda: not bridge._priority_timer.isActive())
    assert not coordinator.active
    assert coordinator.snapshot().pending_count == 0

    seed_run_selection(window, guid="guid-1")
    window.RunList.sortItems(1, QtCore.Qt.SortOrder.AscendingOrder)
    window.RunList.scrollToTop()
    bridge._apply_priority()
    old_priority = coordinator.priority_updates[-1]

    extended = dict(runs)
    extended.update(
        {
            run_id: {
                "run_id": run_id,
                "guid": f"guid-{run_id}",
                "name": f"zz-appended-{run_id:03d}",
            }
            for run_id in range(13, 33)
        }
    )
    window.RunList.set_runs(extended)
    window.RunList.sortItems(1, QtCore.Qt.SortOrder.AscendingOrder)
    selected_item = window.RunList._item_for_guid("guid-32")
    assert selected_item is not None
    seed_run_selection(window, guid="guid-32")
    window.RunList.setCurrentItem(selected_item)
    window.RunList.scrollToItem(
        selected_item,
        QtWidgets.QAbstractItemView.ScrollHint.PositionAtBottom,
    )
    _process_until(lambda: not bridge._priority_timer.isActive())

    visible_guids = _visible_run_guids(window.RunList)

    stable_index = {
        str(metadata["guid"]): index
        for index, (_run_id, metadata) in enumerate(sorted(extended.items()))
    }
    expected_priority = (
        stable_index["guid-32"],
        tuple(stable_index[guid] for guid in visible_guids),
    )
    assert expected_priority[0] in expected_priority[1]
    assert any(index >= len(runs) for index in expected_priority[1])
    assert expected_priority != old_priority
    assert coordinator._applied_priority != expected_priority

    bridge.reconcile_runs(extended)

    assert coordinator.reconciliation_priorities == [expected_priority]
    assert coordinator.append_claim_starts == [
        (expected_priority[0], expected_priority)
    ]


def test_reused_idle_coordinator_installs_new_database_priority_before_claim(
    bound_bridge,
    tmp_path,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    _process_until(lambda: not bridge._priority_timer.isActive())
    assert not coordinator.active
    assert coordinator.snapshot().pending_count == 0

    replacement_path = tmp_path / "replacement.db"
    replacement_path.write_bytes(b"replacement")
    replacement = database_instance(replacement_path)
    replacement_service = _Service(replacement, b"replacement")
    replacement_runs = {
        run_id: {
            "run_id": run_id,
            "guid": f"replacement-guid-{run_id}",
            "name": f"replacement-{run_id:03d}",
        }
        for run_id in range(101, 125)
    }
    window.RunList.set_runs(replacement_runs)
    window.RunList.sortItems(1, QtCore.Qt.SortOrder.AscendingOrder)
    selected_guid = "replacement-guid-121"
    selected_item = window.RunList._item_for_guid(selected_guid)
    assert selected_item is not None
    seed_run_selection(window, guid=selected_guid)
    window.RunList.setCurrentItem(selected_item)
    window.RunList.scrollToBottom()
    _process_until(lambda: not bridge._priority_timer.isActive())

    stable_index = {
        str(metadata["guid"]): index
        for index, (_run_id, metadata) in enumerate(sorted(replacement_runs.items()))
    }
    expected_priority = (
        stable_index[selected_guid],
        tuple(stable_index[guid] for guid in _visible_run_guids(window.RunList)),
    )
    assert expected_priority[0] != 0
    assert expected_priority[0] in expected_priority[1]
    assert coordinator._applied_priority != expected_priority
    starts_before = coordinator.started

    window._loaded_database_instance = replacement
    window._trusted_read_service = replacement_service
    bridge.bind_database(replacement, replacement_runs, replacement_service)

    assert bridge.coordinator is coordinator
    assert len(_FakeCoordinator.created) == 1
    assert coordinator.database_switches == [(replacement, expected_priority, True)]
    assert coordinator.database_switch_events[:2] == [
        ("priority", expected_priority),
        ("claim", expected_priority),
    ]
    assert coordinator.database_claim_starts == [
        (replacement, expected_priority[0], expected_priority)
    ]
    assert coordinator.started == starts_before + 1


def test_old_database_and_unselected_publications_cannot_replace_selected_tabs(
    tmp_path,
) -> None:
    first_path = tmp_path / "first.db"
    second_path = tmp_path / "second.db"
    first_path.write_bytes(b"first")
    second_path.write_bytes(b"second")
    first = database_instance(first_path)
    second = database_instance(second_path)
    first_service = _Service(first, b"first")
    second_service = _Service(second, b"second")
    window = _Window(first, first_service, {1: {"guid": "guid-a", "name": "a"}})
    bridge = TrustedDerivedQtBridge(window)
    bridge.bind_database(first, window.RunList.all_run_metadata(), first_service)
    coordinator = _FakeCoordinator.created[-1]
    old = _publication(bridge, coordinator, "guid-a", TrustedWorkKind.METADATA)

    second_runs = {
        1: {"guid": "guid-b", "name": "b"},
        2: {"guid": "guid-c", "name": "c"},
    }
    window.RunList.set_runs(second_runs)
    window._loaded_database_instance = second
    window._trusted_read_service = second_service
    seed_run_selection(window, guid="guid-b")
    bridge.bind_database(second, second_runs, second_service)
    bridge.select_run("guid-b")
    bridge._publish(old)
    assert not window.RunList.metadata_updates

    unselected = _publication(bridge, coordinator, "guid-c", TrustedWorkKind.METADATA)
    bridge._publish(unselected)
    assert window.RunList.metadata_updates[-1][0] == 2
    assert not window.infoBox.metadata
    assert window.infoBox.preview.current_guid == "guid-b"
    bridge.shutdown()
    window.deleteLater()


def test_same_path_replacement_and_helper_restart_reject_obsolete_results(
    bound_bridge,
    tmp_path,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    old_helper = _publication(
        bridge,
        coordinator,
        "guid-1",
        TrustedWorkKind.METADATA,
        helper_incarnation=1,
    )
    bridge.helper_restarted()
    bridge._publish(old_helper)
    assert not window.RunList.metadata_updates

    current = _publication(
        bridge,
        coordinator,
        "guid-1",
        TrustedWorkKind.METADATA,
        helper_incarnation=2,
    )
    original_path = window._loaded_database_instance.logical_path
    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(b"replacement-instance")
    os.replace(replacement, original_path)
    bridge._publish(current)
    _process_until(lambda: bool(window.reloads))
    assert not window.RunList.metadata_updates
    assert window.reloads == [original_path]


def test_queued_replacement_reload_is_coalesced_when_another_consumer_wins(
    bound_bridge,
    tmp_path,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    current = _publication(
        bridge,
        coordinator,
        "guid-1",
        TrustedWorkKind.METADATA,
    )
    original_path = window._loaded_database_instance.logical_path
    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(b"replacement-instance")
    os.replace(replacement, original_path)

    bridge._publish(current)
    window._reload_replaced_database(original_path)
    bridge.clear_database()
    QtWidgets.QApplication.processEvents()

    assert window.reloads == [original_path]


def test_observed_helper_restart_invalidates_old_generation(bound_bridge) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    bridge._publish(
        _publication(
            bridge,
            coordinator,
            "guid-1",
            TrustedWorkKind.METADATA,
            helper_incarnation=1,
        )
    )
    assert len(window.RunList.metadata_updates) == 1

    old_generation = coordinator.generation
    bridge._publish(
        _publication(
            bridge,
            coordinator,
            "guid-1",
            TrustedWorkKind.METADATA,
            helper_incarnation=2,
        )
    )
    assert coordinator.generation == old_generation + 1
    assert len(window.RunList.metadata_updates) == 1

    bridge._publish(
        _publication(
            bridge,
            coordinator,
            "guid-1",
            TrustedWorkKind.METADATA,
            helper_incarnation=2,
        )
    )
    assert len(window.RunList.metadata_updates) == 2


def test_live_facts_reconciliation_and_format_invalidation_are_narrow(
    bound_bridge,
) -> None:
    window, bridge, coordinator, runs = bound_bridge
    item = window.RunList._item_for_guid("guid-1")
    item.run_metadata.update(
        result_count=50,
        is_completed=True,
        completed_timestamp=99.0,
    )
    bridge._publish(
        _publication(bridge, coordinator, "guid-1", TrustedWorkKind.METADATA)
    )
    published = window.RunList.metadata_updates[-1][1]
    assert published["result_count"] == 50
    assert published["is_completed"] is True
    assert published["completed_timestamp"] == 99.0

    changed_before = tuple(coordinator.runs)
    bridge.source_changed((1, 1, 999, "bad"))
    assert coordinator.source_changes == [0]
    assert coordinator.runs[0].source_revision != changed_before[0].source_revision

    extended = dict(runs)
    extended[13] = {"guid": "guid-13", "name": "new"}
    window.RunList.set_runs(extended)
    bridge.reconcile_runs(extended)
    assert coordinator.reconciliations == [13]

    formats_before = dict(bridge._formats)
    assert dict(formats_before[TrustedWorkKind.THUMBNAIL].options.values) == {
        "height": 96,
        "width": 96,
        "complex_1d": "magnitude",
        "complex_nd": "magnitude",
    }
    bridge.update_preview_size(333)
    assert [kind for kind, _value in coordinator.format_updates] == [
        TrustedWorkKind.PREVIEW
    ]
    assert (
        bridge._formats[TrustedWorkKind.METADATA]
        == formats_before[TrustedWorkKind.METADATA]
    )
    assert (
        bridge._formats[TrustedWorkKind.THUMBNAIL]
        == formats_before[TrustedWorkKind.THUMBNAIL]
    )


def test_complex_preference_change_rejects_old_image_publications(bound_bridge, monkeypatch):
    window, bridge, coordinator, _runs = bound_bridge
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    stale = [_publication(bridge, coordinator, "guid-1", kind)
             for kind in (TrustedWorkKind.THUMBNAIL, TrustedWorkKind.PREVIEW)]
    metadata_format = bridge._formats[TrustedWorkKind.METADATA]
    window.config = {"user_preference.complex_1d": "imag_vs_real", "user_preference.complex_nd": "phase"}
    cleared = []
    monkeypatch.setattr(window.RunList, "show_run_preview_placeholders", lambda: cleared.append(True), raising=False)
    bridge.update_complex_preferences()
    assert cleared == [True]
    assert bridge._formats[TrustedWorkKind.METADATA] == metadata_format
    assert [kind for kind, _ in coordinator.format_updates] == [TrustedWorkKind.THUMBNAIL, TrustedWorkKind.PREVIEW]
    for kind in (TrustedWorkKind.THUMBNAIL, TrustedWorkKind.PREVIEW):
        options = dict(bridge._formats[kind].options.values)
        assert (options["complex_1d"], options["complex_nd"]) == ("imag_vs_real", "phase")
    before = len(window.RunList.preview_updates)
    for publication in stale:
        bridge._publish(publication)
    assert len(window.RunList.preview_updates) == before
    assert not window.infoBox.preview.retained
    bridge.update_preview_size(333)
    options = dict(bridge._formats[TrustedWorkKind.PREVIEW].options.values)
    assert options == {"width": 333, "height": 333, "complex_1d": "imag_vs_real", "complex_nd": "phase"}


def test_unsupported_and_malformed_images_are_bounded_and_nonfatal(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    bridge._publish(
        _publication(bridge, coordinator, "guid-1", TrustedWorkKind.METADATA)
    )
    bridge._publish(
        _publication(
            bridge,
            coordinator,
            "guid-1",
            TrustedWorkKind.PREVIEW,
            status="unsupported",
            description="arrays are not supported",
        )
    )
    displayed = window.infoBox.preview.displayed
    assert displayed is not None
    assert displayed[1][0]["unsupported"] is True
    assert window.RunList.metadata_updates

    malformed = _publication(bridge, coordinator, "guid-1", TrustedWorkKind.THUMBNAIL)
    payload = dict(malformed.result)
    payload["images"] = (
        (
            ("width", 4),
            ("height", 4),
            ("dependent", "signal"),
            ("bytes", b"not-png"),
        ),
    )
    bridge._publish(
        WorkPublication(
            malformed.generation,
            malformed.key,
            payload,
            malformed.is_current_selection,
        )
    )
    assert window.RunList.preview_updates[-1][1][0]["unsupported"] is True


@pytest.mark.parametrize("failure", ["metadata", "viewer", "coordinator"])
def test_shutdown_retains_derived_work_after_cleanup_failure(bound_bridge, monkeypatch, failure):
    window, bridge, coordinator, _runs = bound_bridge
    target, method = {
        "metadata": (window.RunList, "set_metadata_loading"),
        "viewer": (window.infoBox, "invalidate_trusted_snapshot"),
        "coordinator": (coordinator, "close_async"),
    }[failure]

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted retirement")

    with monkeypatch.context() as patch:
        patch.setattr(target, method, fail)
        with pytest.raises(RuntimeError, match="interrupted retirement"):
            bridge.shutdown()
    assert bridge.background_active() or coordinator.joined
    bridge.escalate_cleanup()
    assert coordinator.closed and coordinator.joined
    assert not bridge.background_active()


def test_bridge_escalation_reaches_every_retiring_coordinator(bound_bridge, monkeypatch):
    _, bridge, first, runs = bound_bridge
    bridge.clear_database()
    bridge.bind_database(first.database, runs, first.service)
    second = _FakeCoordinator.created[-1]
    bridge.shutdown()
    calls = []

    def fail():
        calls.append("first")
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(first, "close_async", fail)
    monkeypatch.setattr(second, "close_async", lambda: calls.append("second"))
    diagnostics = bridge.escalate_cleanup()
    assert calls == ["first", "second"]
    assert any("cleanup failed" in line for line in diagnostics)
    assert first.joined and second.joined


@pytest.mark.timing
def test_shutdown_is_prompt_and_disarms_timers_and_queued_publication(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    coordinator.pending.append(
        _publication(bridge, coordinator, "guid-1", TrustedWorkKind.METADATA)
    )
    thread = threading.Thread(target=coordinator.wakeup)
    thread.start()
    thread.join()
    started = time.monotonic()
    bridge.shutdown()
    elapsed = time.monotonic() - started
    QtWidgets.QApplication.processEvents()

    assert elapsed < 0.2
    assert coordinator.closed and coordinator.joined
    assert not bridge._priority_timer.isActive()
    assert not bridge._retire_timer.isActive()
    assert not window.RunList.metadata_updates


def test_large_binding_has_constant_qobject_and_coalesced_event_structure(
    tmp_path,
) -> None:
    path = tmp_path / "large.db"
    path.write_bytes(b"large")
    instance = database_instance(path)
    service = _Service(instance)
    runs = {
        index: {"guid": f"guid-{index}", "name": "large"} for index in range(1, 5_001)
    }
    window = _Window(instance, service, runs)
    started = time.perf_counter()
    bridge = TrustedDerivedQtBridge(window)
    bridge.bind_database(instance, runs, service)
    elapsed = time.perf_counter() - started
    coordinator = _FakeCoordinator.created[-1]

    assert len(_FakeCoordinator.created) == 1
    assert len(coordinator.runs) == 5_000
    assert len(bridge.findChildren(QtCore.QTimer)) == 2
    assert not bridge.findChildren(QtCore.QThread)
    assert not bridge.findChildren(QtCore.QThreadPool)
    prior_updates = len(coordinator.priority_updates)
    for _ in range(1_000):
        bridge.request_priority_update()
    QtWidgets.QApplication.processEvents()
    assert len(coordinator.priority_updates) <= prior_updates + 1
    print(f"Stage 5C 5000-run bridge binding: {elapsed:.6f}s")

    bridge.shutdown()
    window.hide()
    window.deleteLater()


def test_bridge_does_not_duplicate_more_than_512_decoded_previews(tmp_path) -> None:
    path = tmp_path / "bounded-previews.db"
    path.write_bytes(b"bounded-previews")
    instance = database_instance(path)
    service = _Service(instance)
    runs = {
        index: {"guid": f"guid-{index}", "name": "bounded"} for index in range(1, 521)
    }
    window = _Window(instance, service, runs)
    bridge = TrustedDerivedQtBridge(window)
    bridge.bind_database(instance, runs, service)
    coordinator = _FakeCoordinator.created[-1]

    for index in runs:
        bridge._publish(
            _image_publication(
                bridge,
                coordinator,
                f"guid-{index}",
                TrustedWorkKind.PREVIEW,
            )
        )

    assert len(window.infoBox.preview.retained) == 512
    assert not hasattr(bridge, "_previews_by_guid")

    bridge.shutdown()
    window.hide()
    window.deleteLater()


def test_preview_cache_byte_limit_is_injectable_and_evicts_deterministically() -> None:
    preview = PreviewTab(
        preview_size=40,
        cache_max_entries=10,
        cache_max_bytes=100,
    )
    runs = {
        1: {"guid": "guid-1"},
        2: {"guid": "guid-2"},
    }
    preview.set_trusted_derived_runs(runs)
    image = QtGui.QImage(4, 4, QtGui.QImage.Format.Format_RGBA8888)
    image.fill(QtGui.QColor("#336699"))
    values = [{"parameter": "signal", "title": "Signal", "image": image}]

    preview.publish_trusted_previews("guid-1", values)
    preview.publish_trusted_previews("guid-2", values)

    assert tuple(preview.cache) == ("guid-2",)
    assert preview.cache_bytes == image.sizeInBytes()
    preview.shutdown()
    preview.deleteLater()

    selected = PreviewTab(
        preview_size=40,
        cache_max_entries=10,
        cache_max_bytes=image.sizeInBytes() - 1,
    )
    selected.set_trusted_derived_runs({1: {"guid": "guid-1"}})
    selected.set_current_guid("guid-1")
    selected.publish_trusted_previews("guid-1", values)
    assert selected.cache == {}
    assert selected.cache_bytes == 0
    selected.shutdown()
    selected.deleteLater()


def test_large_run_list_discards_hidden_decoded_thumbnails(tmp_path) -> None:
    path = tmp_path / "bounded-thumbnails.db"
    path.write_bytes(b"bounded-thumbnails")
    instance = database_instance(path)
    service = _Service(instance)
    runs = {
        index: {"guid": f"guid-{index}", "name": "large"} for index in range(1, 1_002)
    }
    window = _Window(instance, service, runs)
    bridge = TrustedDerivedQtBridge(window)
    bridge.bind_database(instance, runs, service)
    coordinator = _FakeCoordinator.created[-1]

    with patch.object(bridge_module, "decode_trusted_previews", wraps=bridge_module.decode_trusted_previews) as decode:
        for index in runs:
            bridge._publish(
                _image_publication(
                    bridge,
                    coordinator,
                    f"guid-{index}",
                    TrustedWorkKind.THUMBNAIL,
                )
            )

    assert decode.call_count == 0
    assert not hasattr(bridge, "_thumbnails_by_guid")
    assert window.RunList.preview_updates == []

    bridge.shutdown()
    window.hide()
    window.deleteLater()


def test_selecting_evicted_preview_requests_one_preview_only_replay(
    bound_bridge,
) -> None:
    window, bridge, coordinator, _runs = bound_bridge
    guid = "guid-1"
    for kind in TrustedWorkKind:
        coordinator.completed.add((0, kind))
    seed_run_selection(window, guid=guid)
    bridge._publish(_publication(bridge, coordinator, guid, TrustedWorkKind.METADATA))
    bridge._publish(
        _image_publication(bridge, coordinator, guid, TrustedWorkKind.THUMBNAIL)
    )
    bridge._publish(
        _image_publication(bridge, coordinator, guid, TrustedWorkKind.PREVIEW)
    )
    window.infoBox.preview.evict(guid)

    owner = threading.get_ident()
    bridge.select_run(guid)
    bridge.select_run(guid)

    assert coordinator.replay_requests == [(0, TrustedWorkKind.PREVIEW)]
    assert coordinator.selections[-1] == 0
    assert (0, TrustedWorkKind.METADATA) in coordinator.completed
    assert (0, TrustedWorkKind.THUMBNAIL) in coordinator.completed
    bridge._publish(
        _image_publication(bridge, coordinator, guid, TrustedWorkKind.PREVIEW)
    )
    assert window.infoBox.preview.displayed is not None
    assert window.infoBox.preview.threads[-1] == owner
    assert not window.infoBox.preview.__dict__.get("_workers", {})


def test_derived_metadata_replaced_as_one_read_only_result(bound_bridge):
    _window, bridge, coordinator, _runs = bound_bridge
    guid = "guid-1"
    assert bridge.derived_metadata(guid) is None
    publication = _publication(bridge, coordinator, guid, TrustedWorkKind.METADATA)
    coordinator.on_publish(publication)
    first = bridge.derived_metadata(guid)
    assert first.fields["guid"] == guid
    assert first.parameters
    with pytest.raises(TypeError):
        first.fields["guid"] = "different"
    coordinator.on_publish(publication)
    assert bridge.derived_metadata(guid) is not first
    bridge.clear_database()
    assert bridge.derived_metadata(guid) is None
    assert first.fields["guid"] == guid


@pytest.mark.parametrize("replacement", ["close", "snapshot"])
@pytest.mark.parametrize("boundary", [
    "set_trusted_run_loading", "set_current_guid", "set_trusted_derived_metadata",
    "set_trusted_run_error", "set_snapshot_run_detail", "update_live_run_details",
])
def test_late_trusted_setter_cannot_overwrite_retired_view(bound_bridge, monkeypatch, boundary, replacement):
    window, bridge, coordinator, runs = bound_bridge
    info = _TrackingSnapshotInfoBox(window)
    window.infoBox = info
    window.layout().addWidget(info)
    info.preview.set_trusted_derived_runs(runs)
    window.run_selection.select_run(1, "guid-1")
    immediate = boundary in {"set_trusted_run_loading", "set_current_guid"}
    if not immediate:
        bridge.select_run("guid-1")
    target = info.preview if boundary == "set_current_guid" else info
    setter = getattr(target, boundary)
    nested = False

    def replace_then_resume(*args):
        nonlocal nested
        if not nested:
            nested = True
            bridge.clear_database()
            window.run_selection.clear()
            info.clear()
            if replacement == "snapshot":
                window.run_selection.select_run(2, "guid-2")
                info.set_snapshot_run_unavailable(runs[2])
        setter(*args)

    monkeypatch.setattr(target, boundary, replace_then_resume)
    if immediate:
        bridge.select_run("guid-1")
    elif boundary in {"set_snapshot_run_detail", "update_live_run_details"}:
        coordinator.on_selected_detail(_selected_detail_publication(
            bridge, coordinator, _rich_selected_detail(1, "guid-1"),
        ))
    else:
        coordinator.on_publish(_publication(
            bridge, coordinator, "guid-1", TrustedWorkKind.METADATA,
            status="error" if boundary == "set_trusted_run_error" else "ok",
        ))

    assert nested
    if replacement == "close":
        assert info.overview.rowCount() == 0
        assert info.preview.current_guid is None
    else:
        assert info.overview.item(0, 0).text() == "Snapshot mode"
        assert info.preview.current_guid == "guid-2"
    assert window.restorations == [window.run_selection.guid]


@pytest.mark.parametrize("transition", ["shutdown", "suspend"])
def test_late_loading_does_not_repaint_during_shutdown_or_staging(bound_bridge, monkeypatch, transition):
    window, bridge, _coordinator, _runs = bound_bridge
    setter = window.infoBox.set_trusted_run_loading

    def disarm_then_resume(run):
        if transition == "shutdown":
            bridge.shutdown()
        else:
            bridge.suspend_publications()
        setter(run)

    monkeypatch.setattr(window.infoBox, "set_trusted_run_loading", disarm_then_resume)
    window.run_selection.select_run(1, "guid-1")
    bridge.select_run("guid-1")
    assert not bridge.accepting_publications
    assert window.restorations == []


@pytest.mark.parametrize("boundary", ["loading", "preview"])
def test_immediate_selection_cannot_overwrite_a_newer_row(bound_bridge, monkeypatch, boundary):
    window, bridge, _coordinator, _runs = bound_bridge
    info = window.infoBox
    target, name = ((info, "set_trusted_run_loading") if boundary == "loading"
                    else (info.preview, "set_current_guid"))
    setter = getattr(target, name)
    nested = False

    def late_setter(value):
        nonlocal nested
        if not nested:
            nested = True
            window.run_selection.select_run(2, "guid-2")
            bridge.select_run("guid-2")
        setter(value)

    monkeypatch.setattr(target, name, late_setter)
    window.run_selection.select_run(1, "guid-1")
    bridge.select_run("guid-1")

    assert nested
    assert window.run_selection.guid == "guid-2"
    assert info.preview.current_guid == "guid-2"
    assert info.loading[-1][0]["guid"] == "guid-2"


@pytest.mark.parametrize("status", ["ok", "error"])
def test_delayed_metadata_cannot_reselect_a_superseded_run(bound_bridge, monkeypatch, status):
    window, bridge, coordinator, _runs = bound_bridge
    window.run_selection.select_run(1, "guid-1")
    bridge.select_run("guid-1")
    info = window.infoBox
    name = "set_trusted_derived_metadata" if status == "ok" else "set_trusted_run_error"
    setter = getattr(info, name)

    def late_setter(*args):
        window.run_selection.select_run(2, "guid-2")
        bridge.select_run("guid-2")
        setter(*args)

    monkeypatch.setattr(info, name, late_setter)
    coordinator.on_publish(_publication(
        bridge, coordinator, "guid-1", TrustedWorkKind.METADATA, status=status,
    ))

    assert window.run_selection.guid == "guid-2"
    assert info.preview.current_guid == "guid-2"
    assert info.loading[-1][0]["guid"] == "guid-2"


@pytest.mark.parametrize("boundary", ["rows", "details"])
def test_selected_detail_publication_restores_reentrant_selection(bound_bridge, monkeypatch, boundary):
    window, bridge, coordinator, _runs = bound_bridge
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    publication = _selected_detail_publication(
        bridge, coordinator, _rich_selected_detail(1, "guid-1"),
    )
    target = window.RunList if boundary == "rows" else window.infoBox
    method = "updateRuns" if boundary == "rows" else "set_snapshot_run_detail"
    original = getattr(target, method)
    nested = False

    def publish_then_reselect(value):
        nonlocal nested
        if not nested:
            nested = True
            seed_run_selection(window, guid="guid-2")
            bridge.select_run("guid-2")
        return original(value)

    monkeypatch.setattr(target, method, publish_then_reselect)
    bridge._publish_selected_detail(publication)

    assert window.run_selection.guid == "guid-2"
    assert window.infoBox.preview.current_guid == "guid-2"
    assert window.infoBox.active_detail is None
    assert bridge._selected_detail_publication is None


@pytest.mark.parametrize("boundary", ["rows", "details"])
def test_selected_detail_publication_rechecks_source_after_widgets(bound_bridge, monkeypatch, tmp_path, boundary):
    window, bridge, coordinator, _runs = bound_bridge
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    publication = _selected_detail_publication(
        bridge, coordinator, _rich_selected_detail(1, "guid-1"),
    )
    target = window.RunList if boundary == "rows" else window.infoBox
    method = "updateRuns" if boundary == "rows" else "set_snapshot_run_detail"
    original = getattr(target, method)
    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(b"changed source")

    def publish_then_replace(value):
        result = original(value)
        if replacement.exists():
            replacement.replace(window._loaded_database_instance.logical_path)
        return result

    monkeypatch.setattr(target, method, publish_then_replace)
    bridge._publish_selected_detail(publication)
    _process_until(lambda: bool(window.reloads))

    assert bridge._selected_detail_publication is None
    assert bridge._snapshot_session.source is None


@pytest.mark.parametrize("boundary", ["rows", "details"])
def test_nested_newer_detail_for_same_guid_keeps_new_snapshot_session(bound_bridge, monkeypatch, boundary):
    window, bridge, coordinator, _runs = bound_bridge
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    first_source = _BlockingSnapshotSource("first-session")
    second_source = _BlockingSnapshotSource("second-session")
    first = _selected_detail_publication(
        bridge, coordinator, _with_snapshot_source(_rich_selected_detail(1, "guid-1"), first_source),
    )
    newer = _rich_selected_detail(1, "guid-1")
    newer = replace(newer, run=TrustedRunRecord(1, (
        ("guid", "guid-1"), ("name", "newer publication"), ("result_count", 999),
    )))
    second = _selected_detail_publication(
        bridge, coordinator, _with_snapshot_source(newer, second_source),
        selection_generation=8,
    )
    target = window.RunList if boundary == "rows" else window.infoBox
    method = "updateRuns" if boundary == "rows" else "set_snapshot_run_detail"
    original = getattr(target, method)
    nested = False

    def publish_newer_then_resume(value):
        nonlocal nested
        if not nested:
            nested = True
            bridge._publish_selected_detail(second)
        return original(value)

    monkeypatch.setattr(target, method, publish_newer_then_resume)
    bridge._publish_selected_detail(first)

    retained = bridge._selected_detail_publication
    assert retained is not None
    assert retained.selection_generation == 8
    assert bridge._snapshot_session.source is second_source
    assert window.infoBox.active_detail is retained.detail
    assert window.infoBox.preview.current_guid == "guid-1"
    row = window.RunList._item_for_guid("guid-1").run_metadata
    assert row["result_count"] == 999
    assert row["name"] == "newer publication"


def test_detail_restoration_rechecks_source_and_preserves_newer_live_facts(bound_bridge, monkeypatch, tmp_path):
    window, bridge, coordinator, _runs = bound_bridge
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    first = _selected_detail_publication(bridge, coordinator, _rich_selected_detail(1, "guid-1"))
    second = replace(first, selection_generation=8)
    original = window.infoBox.set_snapshot_run_detail
    calls = 0
    live_facts = []
    monkeypatch.setattr(window.infoBox, "update_live_run_details", lambda fields: live_facts.append(dict(fields)), raising=False)

    def reentrant_setter(detail):
        nonlocal calls
        calls += 1
        if calls == 1:
            bridge._publish_selected_detail(second)
            window.RunList.updateRuns({1: {"guid": "guid-1", "result_count": 999}})
        original(detail)

    monkeypatch.setattr(window.infoBox, "set_snapshot_run_detail", reentrant_setter)
    bridge._publish_selected_detail(first)
    assert live_facts[-1]["result_count"] == 999
    assert bridge._selected_detail_publication.selection_generation == 8

    replacement = tmp_path / "replace-during-restore.db"
    replacement.write_bytes(b"new database")

    def source_replacing_setter(detail):
        original(detail)
        if replacement.exists():
            replacement.replace(window._loaded_database_instance.logical_path)

    monkeypatch.setattr(window.infoBox, "set_snapshot_run_detail", source_replacing_setter)
    bridge._restore_selected_detail_after_reentry()
    _process_until(lambda: bool(window.reloads))
    assert bridge._selected_detail_publication is None
    assert bridge._snapshot_session.source is None


def test_repeated_detail_reentry_is_bounded_and_clears_stale_display(bound_bridge, monkeypatch):
    window, bridge, coordinator, _runs = bound_bridge
    seed_run_selection(window, guid="guid-1")
    bridge.select_run("guid-1")
    publication = _selected_detail_publication(bridge, coordinator, _rich_selected_detail(1, "guid-1"))
    original = window.infoBox.set_snapshot_run_detail
    nested = False
    nested_count = 0
    cleared = []

    def clear():
        cleared.append(True)
        window.infoBox.active_detail = None

    def always_reenter(detail):
        nonlocal nested, nested_count
        if not nested:
            nested = True
            nested_count += 1
            bridge._publish_selected_detail(replace(publication, selection_generation=10 + nested_count))
            nested = False
        original(detail)

    monkeypatch.setattr(window.infoBox, "clear", clear, raising=False)
    monkeypatch.setattr(window.infoBox, "set_snapshot_run_detail", always_reenter)
    bridge._publish_selected_detail(publication)

    assert nested_count == 5  # Original publication plus four restoration attempts.
    assert cleared == [True]
    assert window.infoBox.active_detail is None
    assert bridge._selected_detail_publication.selection_generation == 15
