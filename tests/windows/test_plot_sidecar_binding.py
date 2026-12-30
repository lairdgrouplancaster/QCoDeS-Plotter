"""Exact WAL/SHM binding regressions for retained explicit plots."""

import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6 import QtWidgets as qtw
from PyQt6 import sip

from qplot.datahandling.file_identity import database_sidecar_identities
from qplot.datahandling.readonly import (
    DatabaseInstanceChangedError,
    load_by_guid_read_only,
    replacement_wal_is_quarantined,
)
from qplot.tools import worker as worker_module
from qplot.tools.worker import loader
from qplot.windows import _plot_refresh as plot_refresh_module
from qplot.windows._dataset_handle import (
    DatasetHandle,
    DatasetKey,
    dataset_key_matches_database_instance,
)
from qplot.windows._plot_actions import PlotActionsMixin
from qplot.windows._plotWin import plotWidget
from qplot.windows.plot1d import plot1d
from qplot.windows.plot2d import plot2d
from tests._plot_results import capture_fake_plot_result
from tests.support.datahandling.trusted_plot import make_run
from tests.support.plot_refresh import seed_cache_display, set_plot_worker
from tests.support.windows.dataset_registry import registry_for
from tests.support.windows.run_actions import RunActionHost


def test_unknown_main_identity_is_compatible_only_while_absent(tmp_path):
    path = tmp_path / "source.db"
    key = DatasetKey(str(path), "run")
    assert dataset_key_matches_database_instance(key, key.database_instance)
    path.write_bytes(b"inert main")
    assert key.database_instance.identity is None
    assert not dataset_key_matches_database_instance(key, key.database_instance)
    assert not dataset_key_matches_database_instance(key, key.database_instance, allow_new_sidecars=True)
    assert path.read_bytes() == b"inert main"


def _source_with_sidecars(tmp_path: Path, name: str) -> Path:
    database_path = tmp_path / name
    database_path.write_bytes(b"main database identity")
    Path(f"{database_path}-wal").write_bytes(b"accepted WAL")
    Path(f"{database_path}-shm").write_bytes(b"accepted SHM")
    return database_path


def _replace_sidecars(database_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        replacement = Path(f"{database_path}{suffix}.replacement")
        replacement.write_bytes(f"replacement {suffix}".encode())
        os.replace(replacement, Path(f"{database_path}{suffix}"))


def _normalized_paths(paths) -> list[str]:
    return [os.path.normcase(os.path.abspath(os.fspath(path))) for path in paths]


class _Signal:
    def __init__(self):
        self.values = []

    def emit(self, *values):
        self.values.append(values)


class _Monitor:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class _RefreshWorker:
    def __init__(self, *, running=False):
        self.running = running
        self.cancelled = False
        self.read_data = True

    def cancel(self):
        self.cancelled = True

    @staticmethod
    def is_cancelled():
        return False


@pytest.fixture
def plot_stub(qapplication):
    plots = []

    def create(plot_type=plotWidget):
        plot = plot_type.__new__(plot_type)
        qtw.QMainWindow.__init__(plot)
        plots.append(plot)
        return plot

    yield create

    for plot in reversed(plots):
        sip.delete(plot)


def _retained_plot(database_path: Path, plot_stub):
    key = DatasetKey(database_path, "run-guid")
    plot = plot_stub()
    plot._dataset_key = key
    plot._dataset_holder = {
        key: DatasetHandle(
            object(),
            database_identity=key.database_identity,
            sidecar_identities=key.sidecar_identities,
        )
    }
    plot.monitor = _Monitor()
    set_plot_worker(plot, _RefreshWorker())
    plot.database_replaced = _Signal()
    plot.end_wait = _Signal()
    plot.statuses = []
    plot.states = []
    plot.show_status = lambda *args: plot.statuses.append(args)
    plot.show_plot_state = lambda *args, **kwargs: plot.states.append((args, kwargs))
    return plot


def test_retained_plot_rejects_wal_shm_swap_before_automatic_refresh(tmp_path, plot_stub):
    database_path = _source_with_sidecars(tmp_path, "retained.db")
    plot = _retained_plot(database_path, plot_stub)
    accepted_sidecars = plot._dataset_key.sidecar_identities
    plot.load_calls = []
    plot.load_data = lambda *args, **kwargs: plot.load_calls.append((args, kwargs))

    _replace_sidecars(database_path)
    assert database_sidecar_identities(database_path) != accepted_sidecars

    plotWidget.refreshWindow(plot, force=True)

    assert plot.load_calls == []
    assert plot.monitor.stopped
    assert not replacement_wal_is_quarantined(database_path)
    assert _normalized_paths(
        path for (path,) in plot.database_replaced.values
    ) == _normalized_paths([database_path])


@pytest.mark.parametrize("inject", [False, True])
def test_retained_worker_rejects_journal_only_present_inside_open(tmp_path, monkeypatch, inject):
    path = tmp_path / "scan.db"
    _, guid, _ = make_run(path, dimensions=1)
    key = DatasetKey(str(path), guid)
    journal = Path(f"{path}-journal")
    original = worker_module.qcodes_read_only_connection

    def open_snapshot(*args, **kwargs):
        if not inject:
            return original(*args, **kwargs)
        journal.touch(exist_ok=False)
        try:
            return original(*args, **kwargs)
        finally:
            journal.unlink()

    dataset = load_by_guid_read_only(guid, str(path))
    with closing(dataset.conn):
        params = dataset.paramspecs
        worker = loader(dataset.cache, params["z"], params, {"x": "x"}, database_identity=key.database_identity)
        worker.expected_database_path = key.database_path
        worker.expected_resolved_database_path = key.resolved_database_path
        worker.expected_sidecar_identities = key.sidecar_identities
        errors, finished = [], []
        worker.emitter.errorOccurred.connect(errors.append)
        worker.emitter.finished.connect(finished.append)
        monkeypatch.setattr(worker_module, "qcodes_read_only_connection", open_snapshot)
        worker.run()
        assert finished == [not inject]
        if inject:
            assert len(errors) == 1 and isinstance(errors[0], DatabaseInstanceChangedError)
            assert worker.result is None
            assert not replacement_wal_is_quarantined(path)
        else:
            assert not errors and worker.result is not None


def test_sidecar_swap_during_worker_read_is_rejected_before_publication(
    tmp_path,
    monkeypatch,
    plot_stub,
):
    database_path = _source_with_sidecars(tmp_path, "worker-race.db")
    key = DatasetKey(database_path, "run-guid")

    class Dataset:
        path_to_db = str(database_path)
        table_name = "results"
        completed = False

    class Cache:
        _dataset = Dataset()
        live = False

    class Param:
        name = "signal"
        depends_on_ = ("x",)
        type = "numeric"

    class Connection:
        def close(self):
            return None

    param = Param()
    param_dict = {
        "signal": param,
        "x": SimpleNamespace(name="x", type="numeric"),
    }
    plot_worker = loader(Cache(), param, param_dict, {})
    plot_worker.database_identity = key.database_identity
    plot_worker.expected_database_path = key.database_path
    plot_worker.expected_resolved_database_path = key.resolved_database_path
    plot_worker.expected_sidecar_identities = key.sidecar_identities
    plot_worker.sidecar_identities = key.sidecar_identities

    def swap_during_read(*_args, **_kwargs):
        _replace_sidecars(database_path)
        return False, False

    monkeypatch.setattr(
        worker_module,
        "qcodes_read_only_connection",
        lambda *_args, **_kwargs: Connection(),
    )
    monkeypatch.setattr(
        worker_module,
        "load_param_data_from_db_prep",
        swap_during_read,
    )
    finished = []
    errors = []
    plot_worker.emitter.finished.connect(finished.append)
    plot_worker.emitter.errorOccurred.connect(errors.append)

    plot_worker.run()

    assert plot_worker.database_replaced
    assert finished == [False]
    assert len(errors) == 1

    # Even a hypothetical late success callback cannot publish stale cache
    # state because the plot performs its own final exact source guard.
    plot = _retained_plot(database_path, plot_stub)
    plot._dataset_key = key
    set_plot_worker(plot, plot_worker)
    cache_updates = []
    monkeypatch.setattr(
        plot_refresh_module,
        "update_cache_parameter_data",
        lambda *args: cache_updates.append(args),
    )
    assert not plotWidget.refreshPlot(plot, True, worker=plot_worker)
    assert cache_updates == []


def test_callback_swap_rolls_back_shared_cache_and_axis_state(
    tmp_path,
    monkeypatch,
    plot_stub,
):
    database_path = _source_with_sidecars(tmp_path, "cache-callback.db")
    key = DatasetKey(database_path, "run-guid")
    old_parameter_data = {"signal": {"signal": [1.0], "x": [0.0]}}
    new_parameter_data = {"signal": {"signal": [2.0], "x": [1.0]}}

    class CacheDataset:
        _completed = False

    class Cache:
        _dataset = CacheDataset()
        _read_status = {"signal": 1}
        _write_status = {"signal": 1}
        _data = {"signal": old_parameter_data}
        _qplot_synchronized_parameters = set()
        live = False

    class Dataset:
        cache = Cache()
        number_of_results = 1
        running = True

    class Param:
        name = "signal"

    plot = plot_stub()
    plot._dataset_key = key
    plot._dataset_holder = {
        key: DatasetHandle(
            Dataset(),
            database_identity=key.database_identity,
            sidecar_identities=key.sidecar_identities,
        )
    }
    plot.param = Param()
    seed_cache_display(plot)
    plot._live = True
    plot.axis_data = {"x": [0.0], "y": [1.0]}
    plot.axis_param = {"x": "old-x", "y": "old-y"}
    plot.display_param = "old-display"
    plot.last_ds_len = 1
    plot.monitor = _Monitor()
    plot.database_replaced = _Signal()
    plot.end_wait = _Signal()
    plot.show_status = lambda *_args: None
    plot.show_plot_state = lambda *_args, **_kwargs: None
    plot.hide_plot_state = lambda: None
    plot._set_param_axis_labels = lambda: None

    worker = _RefreshWorker()
    worker.updated_read_status = {"signal": 2}
    worker.updated_write_status = {"signal": 2}
    worker.cache_data = {"signal": new_parameter_data}
    worker.dataset_completed = False
    worker.axis_data = {"x": [1.0], "y": [2.0]}
    worker.axis_param = {"x": "new-x", "y": "new-y"}
    worker.display_param = "new-display"
    worker.dataset_length_at_start = 2
    worker.started_at = 0.0
    worker.result = capture_fake_plot_result(worker)
    set_plot_worker(plot, worker)

    real_update = plot_refresh_module.update_cache_parameter_data

    def update_then_swap(*args, **kwargs):
        result = real_update(*args, **kwargs)
        _replace_sidecars(database_path)
        return result

    monkeypatch.setattr(
        plot_refresh_module,
        "update_cache_parameter_data",
        update_then_swap,
    )

    assert not plotWidget.refreshPlot(plot, True, worker=worker)

    assert plot.ds.cache._read_status == {"signal": 1}
    assert plot.ds.cache._write_status == {"signal": 1}
    assert plot.ds.cache._data["signal"] is old_parameter_data
    assert plot.axis_data == {"x": [0.0], "y": [1.0]}
    assert plot.axis_param == {"x": "old-x", "y": "old-y"}
    assert plot.display_param == "old-display"
    assert _normalized_paths(
        path for (path,) in plot.database_replaced.values
    ) == _normalized_paths([database_path])


def test_attribute_error_after_swap_rolls_back_before_soft_error(tmp_path, plot_stub):
    database_path = _source_with_sidecars(tmp_path, "attribute-error-callback.db")
    key = DatasetKey(database_path, "run-guid")
    old_parameter_data = {"signal": {"signal": [1.0], "x": [0.0]}}
    new_parameter_data = {"signal": {"signal": [2.0], "x": [1.0]}}
    cache = SimpleNamespace(
        _dataset=SimpleNamespace(_completed=False),
        _read_status={"signal": 1},
        _write_status={"signal": 1},
        _data={"signal": old_parameter_data},
        _qplot_synchronized_parameters=set(),
        live=False,
    )
    dataset = SimpleNamespace(cache=cache, number_of_results=1, running=True)

    plot = plot_stub()
    plot._dataset_key = key
    plot._dataset_holder = {
        key: DatasetHandle(
            dataset,
            database_identity=key.database_identity,
            sidecar_identities=key.sidecar_identities,
        )
    }
    plot.param = SimpleNamespace(name="signal")
    seed_cache_display(plot)
    plot._live = True
    plot.axis_data = {"x": [0.0], "y": [1.0]}
    plot.axis_param = {"x": "old-x", "y": "old-y"}
    plot.display_param = "old-display"
    plot.last_ds_len = 1
    plot.monitor = _Monitor()
    plot.database_replaced = _Signal()
    plot.end_wait = _Signal()
    plot.statuses = []
    plot.states = []
    plot.show_status = lambda *args: plot.statuses.append(args)
    plot.show_plot_state = lambda *args, **kwargs: plot.states.append((args, kwargs))
    plot.hide_plot_state = lambda: None

    def swap_then_fail_labels():
        _replace_sidecars(database_path)
        raise AttributeError("injected label failure")

    plot._set_param_axis_labels = swap_then_fail_labels

    worker = _RefreshWorker()
    worker.updated_read_status = {"signal": 2}
    worker.updated_write_status = {"signal": 2}
    worker.cache_data = {"signal": new_parameter_data}
    worker.dataset_completed = False
    worker.axis_data = {"x": [1.0], "y": [2.0]}
    worker.axis_param = {"x": "new-x", "y": "new-y"}
    worker.display_param = "new-display"
    worker.dataset_length_at_start = 2
    worker.started_at = 0.0
    worker.result = capture_fake_plot_result(worker)
    set_plot_worker(plot, worker)

    assert not plotWidget.refreshPlot(plot, True, worker=worker)

    assert cache._read_status == {"signal": 1}
    assert cache._write_status == {"signal": 1}
    assert cache._data["signal"] is old_parameter_data
    assert plot.axis_data == {"x": [0.0], "y": [1.0]}
    assert plot.axis_param == {"x": "old-x", "y": "old-y"}
    assert plot.display_param == "old-display"
    assert _normalized_paths(
        path for (path,) in plot.database_replaced.values
    ) == _normalized_paths([database_path])
    assert not any("Refresh skipped" in message for message, *_rest in plot.statuses)
    assert plot._refresh_publication_for(worker) is None
    with pytest.raises(ValueError, match="finish drawing"):
        plot.require_stable_display()


def test_older_callback_rollback_cannot_clobber_reentrant_newer_publication(plot_stub):
    class CacheDataset:
        _completed = False

    class Cache:
        _dataset = CacheDataset()
        _read_status = {"signal": 1}
        _write_status = {"signal": 1}
        _data = {"signal": "initial-cache"}
        _qplot_synchronized_parameters = set()
        live = False

    class Dataset:
        cache = Cache()

    class Param:
        name = "signal"

    plot = plot_stub()
    plot._dataset_key = DatasetKey("missing.db", "run-guid")
    plot._dataset_holder = {
        plot._dataset_key: DatasetHandle(Dataset()),
    }
    plot.param = Param()
    plot.axis_data = "initial-axis"

    older_worker = _RefreshWorker()
    set_plot_worker(plot, older_worker)
    plot._begin_refresh_publication(older_worker)
    plot.axis_data = "older-axis"
    plot.ds.cache._data["signal"] = "older-cache"
    plot._record_refresh_cache_publication(older_worker)

    newer_worker = _RefreshWorker()
    set_plot_worker(plot, newer_worker)
    plot._begin_refresh_publication(newer_worker)
    plot.axis_data = "newer-axis"
    plot.ds.cache._data["signal"] = "newer-cache"
    plot._record_refresh_cache_publication(newer_worker)

    newer_publication = plot._refresh_publication_for(newer_worker)
    plot._rollback_refresh_publication(older_worker)
    plot._commit_refresh_publication(older_worker)
    assert plot._refresh_publication_for(newer_worker) is newer_publication

    assert plot.axis_data == "newer-axis"
    assert plot.ds.cache._data["signal"] == "newer-cache"
    assert plot._refresh_publication_for(newer_worker) is not None
    assert plot._refresh_publication_for(older_worker) is None


def test_old_line_callback_cannot_render_after_reentrant_newer_publication(
    tmp_path,
    plot_stub,
):
    database_path = _source_with_sidecars(tmp_path, "same-source-reentrant.db")
    key = DatasetKey(database_path, "run-guid")

    class CacheDataset:
        _completed = False

    class Cache:
        _dataset = CacheDataset()
        _read_status = {"signal": 1}
        _write_status = {"signal": 1}
        _data = {"signal": {"signal": {"signal": [1.0], "x": [0.0]}}}
        _qplot_synchronized_parameters = {"signal"}
        live = False

    class Dataset:
        cache = Cache()
        number_of_results = 1
        running = False

    class Param:
        name = "signal"

    class Line:
        def __init__(self):
            self.calls = []

        def setData(self, *args, **kwargs):
            self.calls.append((args, kwargs))

    plot = plot_stub(plot1d)
    plot._dataset_key = key
    plot._dataset_holder = {
        key: DatasetHandle(
            Dataset(),
            database_identity=key.database_identity,
            sidecar_identities=key.sidecar_identities,
        )
    }
    plot.param = Param()
    seed_cache_display(plot)
    plot._live = True
    plot.axis_data = {"x": [0.0], "y": [1.0]}
    plot.axis_param = {"x": "initial-x", "y": "initial-y"}
    plot.display_param = "initial-display"
    plot.last_ds_len = 1
    plot.line = Line()
    plot.marquee = None
    plot.monitor = _Monitor()
    plot.database_replaced = _Signal()
    plot.trace_updated = _Signal()
    plot.show_status = lambda *_args: None
    plot.show_plot_state = lambda *_args, **_kwargs: None
    plot.hide_plot_state = lambda: None
    plot._set_param_axis_labels = lambda: None
    plot._update_coordinate_context = lambda: None
    plot.refresh_secondary_lines = lambda: None

    older_worker = _RefreshWorker()
    older_worker.read_data = False
    older_worker.dataset_completed = False
    older_worker.axis_data = {"x": [1.0], "y": [11.0]}
    older_worker.axis_param = {"x": "older-x", "y": "older-y"}
    older_worker.display_param = "older-display"
    older_worker.dataset_length_at_start = 2
    older_worker.started_at = 0.0
    older_worker.result = capture_fake_plot_result(older_worker)
    set_plot_worker(plot, older_worker)

    newer_worker = _RefreshWorker()
    newer_axis_data = {"x": [2.0], "y": [22.0]}

    class ReentrantEndWait:
        emitted = False

        def emit(self):
            if self.emitted:
                return
            self.emitted = True
            set_plot_worker(plot, newer_worker)
            plot._begin_refresh_publication(newer_worker)
            plot.axis_data = newer_axis_data
            plot.axis_param = {"x": "newer-x", "y": "newer-y"}
            plot.display_param = "newer-display"
            plot.line.setData(
                x=newer_axis_data["x"],
                y=newer_axis_data["y"],
            )
            plot._record_refresh_cache_publication(newer_worker)
            plot._commit_refresh_publication(newer_worker)

    plot.end_wait = ReentrantEndWait()

    plot1d.refreshPlot(plot, True, worker=older_worker)

    assert plot.worker is newer_worker
    assert plot.axis_data is newer_axis_data
    assert plot.axis_param == {"x": "newer-x", "y": "newer-y"}
    assert plot.line.calls == [
        ((), {"x": newer_axis_data["x"], "y": newer_axis_data["y"]})
    ]
    assert plot.trace_updated.values == []
    assert plot.database_replaced.values == []
    assert plot._refresh_publication_for(older_worker) is None


def test_old_invalid_heatmap_callback_cannot_overwrite_reentrant_newer_state(
    monkeypatch,
    plot_stub,
):
    older_worker = _RefreshWorker(running=True)
    older_worker.loaded_from_sql_heatmap = False
    older_worker.dataset_completed = False
    newer_worker = _RefreshWorker(running=True)

    plot = plot_stub(plot2d)
    older_worker.result = capture_fake_plot_result(SimpleNamespace(
        read_data=False, axis_data={}, axis_param={}, dataset_completed=False,
    ))
    set_plot_worker(plot, older_worker)
    plot._publication_owner().begin(older_worker, plot.__dict__, cache=None, parameter_name="signal")
    plot.param = type("Param", (), {"name": "signal"})()
    plot.renderer_state = "older geometry"
    plot.statuses = []
    plot.states = []
    plot._source_database_matches_key = lambda: True
    plot._update_large_heatmap_state = lambda _worker: None
    plot.refresh_secondary_heatmaps = lambda: None
    plot._has_plottable_heatmap_data = lambda: True
    plot._update_heatmap_geometry = lambda _spans: (_ for _ in ()).throw(
        ValueError("older invalid geometry")
    )
    plot._invalidate_heatmap_geometry = lambda: setattr(
        plot,
        "renderer_state",
        "invalidated by older callback",
    )
    plot.show_status = lambda *args: plot.statuses.append(args)
    plot.show_plot_state = lambda *args, **kwargs: plot.states.append((args, kwargs))
    plot._ensure_refresh_monitor = lambda: None

    def publish_newer_state():
        set_plot_worker(plot, newer_worker)
        plot._publication_owner().begin(newer_worker, plot.__dict__, cache=None, parameter_name="signal")
        plot.renderer_state = "newer renderer"
        plot.statuses[:] = [("newer status", 5000)]
        plot.states[:] = [(("Newer plot state",), {})]

    plot._emit_heatmap_trace_updated = publish_newer_state
    monkeypatch.setattr(plotWidget, "refreshPlot", lambda *_args, **_kwargs: True)

    plot2d.refreshPlot(plot, True, worker=older_worker)

    assert plot.worker is newer_worker
    assert plot.renderer_state == "newer renderer"
    assert plot.statuses == [("newer status", 5000)]
    assert plot.states == [(("Newer plot state",), {})]
    assert plot._refresh_publication_for(older_worker) is None


@pytest.mark.parametrize("boundary", ["render", "complete"])
def test_line_render_swap_clears_display_and_rolls_back_axis_state(tmp_path, plot_stub, boundary):
    database_path = _source_with_sidecars(tmp_path, "line-callback.db")
    key = DatasetKey(database_path, "run-guid")

    class CacheDataset:
        _completed = False

    class Cache:
        _dataset = CacheDataset()
        _read_status = {"signal": 1}
        _write_status = {"signal": 1}
        _data = {"signal": {"signal": {"signal": [1.0], "x": [0.0]}}}
        _qplot_synchronized_parameters = {"signal"}
        live = False

    class Dataset:
        cache = Cache()
        number_of_results = 1
        running = False

    class Param:
        name = "signal"

    class Line:
        def __init__(self):
            self.calls = []

        def setData(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            if boundary == "render" and len(self.calls) == 1:
                _replace_sidecars(database_path)

    plot = plot_stub(plot1d)
    plot._dataset_key = key
    plot._dataset_holder = {
        key: DatasetHandle(
            Dataset(),
            database_identity=key.database_identity,
            sidecar_identities=key.sidecar_identities,
        )
    }
    plot.param = Param()
    seed_cache_display(plot)
    plot._live = True
    plot.axis_data = {"x": [0.0], "y": [1.0]}
    plot.axis_param = {"x": "old-x", "y": "old-y"}
    plot.display_param = "old-display"
    plot.last_ds_len = 1
    plot.line = Line()
    plot.marquee = None
    plot.monitor = _Monitor()
    plot.database_replaced = _Signal()
    plot.end_wait = _Signal()
    plot.trace_updated = _Signal()
    plot.show_status = lambda *_args: None
    plot.show_plot_state = lambda *_args, **_kwargs: None
    plot.hide_plot_state = lambda: None
    plot._set_param_axis_labels = lambda: None
    plot._update_coordinate_context = lambda: None
    plot.refresh_secondary_lines = lambda: None
    if boundary == "complete":
        plot._complete_plot_publication = lambda _worker: _replace_sidecars(database_path)

    worker = _RefreshWorker()
    worker.read_data = False
    worker.dataset_completed = False
    worker.axis_data = {"x": [1.0], "y": [2.0]}
    worker.axis_param = {"x": "new-x", "y": "new-y"}
    worker.display_param = "new-display"
    worker.dataset_length_at_start = 2
    worker.started_at = 0.0
    worker.result = capture_fake_plot_result(worker)
    set_plot_worker(plot, worker)

    plot1d.refreshPlot(plot, True, worker=worker)

    assert len(plot.line.calls) == 2
    assert plot.line.calls[-1] == (([], []), {})
    assert plot.axis_data == {"x": [0.0], "y": [1.0]}
    assert plot.axis_param == {"x": "old-x", "y": "old-y"}
    # Dependent views must never receive values rejected during completion.
    assert plot.trace_updated.values == []
    assert _normalized_paths(
        path for (path,) in plot.database_replaced.values
    ) == _normalized_paths([database_path])


def test_first_sidecars_are_promoted_into_plot_and_holder_key(tmp_path, qapplication):
    database_path = tmp_path / "first-sidecars.db"
    database_path.write_bytes(b"main database identity")
    initial_key = DatasetKey(database_path, "run-guid")
    assert initial_key.sidecar_identities == frozenset()

    dataset = type("Dataset", (), {"guid": "run-guid"})()

    class Harness(RunActionHost, PlotActionsMixin):
        def __init__(self):
            self.dataset_holder = registry_for(self, {initial_key: dataset})
            self.dataset_holder.release(initial_key, lambda: 60)
            self.recoveries = []
            self.statuses = []

        def _handle_plot_database_replaced(self, path):
            self.recoveries.append(path)

        def show_status(self, *args):
            self.statuses.append(args)

    harness = Harness()
    Path(f"{database_path}-wal").write_bytes(b"first WAL")
    Path(f"{database_path}-shm").write_bytes(b"first SHM")

    bound_key = harness._bind_plot_dataset_key(initial_key)

    assert bound_key is not None
    assert bound_key.sidecar_identities == database_sidecar_identities(database_path)
    actual_holder_key = next(iter(harness.dataset_holder))
    assert actual_holder_key is bound_key
    assert (
        harness.dataset_holder[actual_holder_key].sidecar_identities
        == bound_key.sidecar_identities
    )

    _replace_sidecars(database_path)
    with pytest.raises(RuntimeError, match="SQLite sidecars"):
        harness._ensure_bound_plot_dataset_key_can_be_read(bound_key)

    assert _normalized_paths(harness.recoveries) == _normalized_paths([database_path])


@pytest.fixture
def csv_sidecar_window(tmp_path, monkeypatch):
    from qplot.windows.main import MainWindow
    from tests._window_lifecycle import close_main_window
    from tests.support.windows.plot_integration import configure_temp_qplot

    configure_temp_qplot(monkeypatch, tmp_path)
    window = MainWindow()
    window.startupDatabaseTimer.stop()
    window.monitor.stop()
    window.config.config["user_preference"]["confirm_close"] = False
    window.config.config["user_preference"]["confirm_close_all"] = False
    window.recoveries = []
    window.statuses = []
    window.errors = []
    monkeypatch.setattr(window, "reload_if_database_instance_changed",
                        lambda path: window.recoveries.append(path))
    monkeypatch.setattr(window, "show_status", lambda *args: window.statuses.append(args))
    monkeypatch.setattr(window, "show_error", lambda *args: window.errors.append(args))
    monkeypatch.setattr(window.RunList, "run_id_for_guid", lambda _guid: 1)
    yield window
    close_main_window(window)


def test_run_csv_binds_first_sidecars_then_rejects_swap_before_open(
    tmp_path, monkeypatch, csv_sidecar_window,
):
    from qplot.windows import _run_csv_export as raw_export

    database_path = tmp_path / "run-csv.db"
    database_path.write_bytes(b"main database identity")
    initial_key = DatasetKey(database_path, "run-guid")
    export_path = tmp_path / "run.csv"
    harness = csv_sidecar_window
    harness.fileTextbox.setText(str(database_path))
    opened = []

    def choose_after_first_sidecars(_default_name):
        Path(f"{database_path}-wal").write_bytes(b"first WAL")
        Path(f"{database_path}-shm").write_bytes(b"first SHM")
        return str(export_path)

    real_bind = harness._bind_one_shot_dataset_key

    def bind_then_swap(dataset_key):
        bound_key = real_bind(dataset_key)
        assert bound_key.sidecar_identities == database_sidecar_identities(database_path)
        _replace_sidecars(database_path)
        return bound_key

    monkeypatch.setattr(harness, "_choose_csv_export_filename", choose_after_first_sidecars)
    monkeypatch.setattr(harness, "_bind_one_shot_dataset_key", bind_then_swap)
    monkeypatch.setattr(raw_export, "_writer_for",
                        lambda *_args, **_kwargs: opened.append(True))

    harness._export_measurement_csv(initial_key, ("signal",), run_id=1)

    assert opened == []
    assert not export_path.exists()
    assert _normalized_paths(harness.recoveries) == _normalized_paths([database_path])
    assert harness.errors == []


def test_preview_csv_rejects_swap_after_materialisation_before_publish(
        tmp_path, monkeypatch, csv_sidecar_window,
        ):
    from qplot.windows import _run_csv_export as raw_export
    from tests.support.windows.plot_integration import wait_for

    database_path = tmp_path / "preview-csv.db"
    database_path.write_bytes(b"main database identity")
    initial_key = DatasetKey(database_path, "run-guid")
    export_path = tmp_path / "preview.csv"
    harness = csv_sidecar_window
    harness.fileTextbox.setText(str(database_path))
    bound_keys = []

    def choose_after_first_sidecars(_default_name):
        Path(f"{database_path}-wal").write_bytes(b"first WAL")
        Path(f"{database_path}-shm").write_bytes(b"first SHM")
        return str(export_path)

    def make_writer(_window, key, _selector):
        bound_keys.append(key)

        def materialise_then_swap(filename, **_kwargs):
            Path(filename).write_text("signal,x\n1,2\n", encoding="utf-8")
            _replace_sidecars(database_path)
            return True

        return materialise_then_swap

    monkeypatch.setattr(harness, "_choose_csv_export_filename", choose_after_first_sidecars)
    monkeypatch.setattr(raw_export, "_writer_for", make_writer)
    harness._export_preview_csv(initial_key, "signal")
    wait_for(lambda: not harness._export_task_manager.tasks)

    assert len(bound_keys) == 1
    assert bound_keys[0].sidecar_identities
    assert not export_path.exists()
    assert not list(tmp_path.glob(f".{export_path.name}.*"))
    assert _normalized_paths(harness.recoveries) == _normalized_paths([database_path])
    assert harness.errors == []
    assert "database was replaced" in harness.statuses[-1][0].lower()
