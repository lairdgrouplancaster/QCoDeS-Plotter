"""Ownership and deadline contracts of the GUI shutdown coordinator."""

from types import SimpleNamespace

import pytest
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw

from qplot.windows._reader_retirement import ReaderRetirement
from qplot.windows._shutdown_coordinator import ShutdownCoordinator
from qplot.windows._shutdown_resources import ShutdownResources
from qplot.windows.main import MainWindow
from tests._database_load_fakes import seed_load
from tests.support.windows.run_selection import run_selection
from tests.support.windows.trusted_live_ui import _instance, _LifecycleHarness


class Pool:
    def __init__(self, active=1):
        self.active = active
        self.clears = 0

    def activeThreadCount(self):
        return self.active

    def clear(self):
        self.clears += 1


class Timer:
    def __init__(self):
        self.running = False

    def start(self):
        self.running = True

    def stop(self):
        self.running = False


class CloseEvent:
    accepted = False
    ignored = False

    def accept(self):
        self.accepted = True

    def ignore(self):
        self.ignored = True


class Reader:
    def __init__(self):
        self.probes = 0
        self.escalations = 0

    def liveness(self):
        self.probes += 1
        return SimpleNamespace(closed=False, resource_cleanup_pending=True)

    def escalate_cleanup_async(self):
        self.escalations += 1


@pytest.fixture
def shutdown(monkeypatch):
    clock = [100.0]
    persisted = []
    closed = []

    class Window:
        def __init__(self):
            self.config = SimpleNamespace(get=lambda _key: False)
            self._shutdown_timer = Timer()
            self.active_plot_workers = ()
            self.readers = set()
            self.reader_retirement = ReaderRetirement(lambda _: False, QtCore.QTimer())
            self.startupDatabaseTimer = Timer()
            self.monitor = Timer()
            self.hide = lambda: None
            self.close_plot_windows = lambda **_kwargs: None
            self.finish_database_shutdown = lambda: None
            seed_load(self, generation=7)
            run_selection(self)
            self._shutdown = ShutdownCoordinator(
                self,
                timeout_seconds=15.0,
                diagnostic_grace_seconds=0.25,
                persist_diagnostics=lambda **kwargs: persisted.append(kwargs),
                clock=lambda: clock[0],
            )

        @property
        def coordinator(self):
            return self._shutdown

        def install_exports(self, manager):
            self._export_task_manager = manager

        def install_readers(self, *readers):
            self.readers = set(readers)

        def database_read_services(self):
            return self.readers

    window = Window()
    monkeypatch.setattr(qtw.QApplication, "closeAllWindows", lambda: closed.append(True))
    return window, clock, persisted, closed


def test_registered_pool_keeps_close_pending_and_is_escalated_once(shutdown):
    window, clock, persisted, closed = shutdown
    pool = Pool()
    coordinator = window.coordinator
    coordinator.resources.register_pool("additionalPool", pool)
    event = CloseEvent()
    MainWindow.closeEvent(window, event)

    assert event.ignored
    assert coordinator.waiting
    assert window._shutdown_timer.running
    assert coordinator.state.diagnostic_deadline == 114.75
    assert coordinator.state.hard_deadline == 115.0
    assert coordinator.state.diagnostics == ("pool additionalPool: active_threads=1",)

    coordinator.poll()
    assert pool.clears == 1
    clock[0] = 102.0
    repeated_close = CloseEvent()
    MainWindow.closeEvent(window, repeated_close)
    coordinator.poll()
    assert repeated_close.ignored
    assert coordinator.state.hard_deadline == 115.0
    assert coordinator.state.diagnostic_deadline == 114.75
    assert pool.clears == 1

    pool.active = 0
    coordinator.poll()
    assert coordinator.ready
    assert not window._shutdown_timer.running
    assert not coordinator.state.deadline_exhausted
    assert persisted == []
    assert closed == [True]


def test_escalation_error_survives_later_probes_at_original_deadline(shutdown):
    window, clock, persisted, closed = shutdown

    class FailingReader(Reader):
        def escalate_cleanup_async(self):
            super().escalate_cleanup_async()
            raise RuntimeError("reader cleanup failed")

    reader = FailingReader()
    window.install_readers(reader)
    coordinator = window.coordinator
    MainWindow.closeEvent(window, CloseEvent())
    coordinator.poll()
    assert reader.escalations == 1
    assert coordinator.waiting

    clock[0] = 114.75
    coordinator.poll()
    assert coordinator.ready
    assert coordinator.state.deadline_exhausted
    assert coordinator.state.hard_deadline == 115.0
    assert reader.escalations == 1
    assert closed == [True]
    assert len(persisted) == 1
    assert persisted[0]["started_at"] == 100.0
    assert persisted[0]["total_timeout"] == 15.0
    assert persisted[0]["diagnostics"] == coordinator.state.final_diagnostics
    diagnostics = "\n".join(coordinator.state.final_diagnostics)
    assert "RuntimeError: reader cleanup failed" in diagnostics
    assert "resource_cleanup_pending=True" in diagnostics


def test_cancellation_resolves_current_workers_in_registration_order():
    calls = []
    window = SimpleNamespace(load=SimpleNamespace(cancel=lambda: calls.append("old")))
    resources = ShutdownResources(window)
    resources.watch_worker("load")
    resources.watch_worker("info", cancel=lambda: calls.append("info-hook"))
    resources.watch_worker("generation")
    window.load = SimpleNamespace(cancel=lambda: calls.append("current"))
    window.generation = SimpleNamespace(cancel=lambda: calls.append("generation"))

    resources.cancel_database_workers()

    assert calls == ["current", "info-hook", "generation"]


def test_worker_cancellation_continues_after_each_failure():
    calls = []

    def fail():
        calls.append("failed")
        raise RuntimeError("cannot cancel")

    resources = ShutdownResources(SimpleNamespace(load=SimpleNamespace(cancel=fail)))
    resources.watch_worker("load")
    resources.watch_worker("details", cancel=fail)
    resources.watch_worker("generation", cancel=lambda: calls.append("generation"))

    diagnostics = resources.cancel_database_workers()

    assert calls == ["failed", "failed", "generation"]
    assert len(diagnostics) == 2
    for name, diagnostic in zip(("load", "details"), diagnostics, strict=True):
        assert name in diagnostic and "RuntimeError: cannot cancel" in diagnostic


def test_diagnostic_and_cleanup_lookup_failures_are_isolated(shutdown):
    window, _clock, _persisted, _closed = shutdown

    class BadMessage(Exception):
        def __str__(self):
            raise ValueError("broken message")

    class BadPreview:
        @property
        def shutdown(self):
            raise BadMessage()

    class BadReader(Reader):
        @property
        def escalate_cleanup_async(self):
            raise RuntimeError("broken descriptor")

    good = Reader()
    window.install_readers(good, BadReader())
    window.infoBox = SimpleNamespace(preview=BadPreview())
    MainWindow.closeEvent(window, CloseEvent())
    window.coordinator.poll()
    assert window.coordinator.waiting and good.escalations == 1
    diagnostics = "\n".join(window.coordinator.state.diagnostics)
    assert "BadMessage" in diagnostics and "broken descriptor" in diagnostics


def test_shutdown_fences_before_cancellation_and_reaches_all_owners(shutdown):
    window, clock, persisted, closed = shutdown
    coordinator = window.coordinator
    calls = []
    pool = Pool()
    coordinator.resources.register_pool("generation", pool)
    token = window.run_selection.generation

    def interrupt():
        if not calls:
            calls.append("preview")
            nested = CloseEvent()
            MainWindow.closeEvent(window, nested)
            calls.append(("nested", nested.ignored))
        raise RuntimeError("preview failed")

    def failed_worker():
        calls.append("load")
        raise RuntimeError("load failed")

    window.infoBox = SimpleNamespace(preview=SimpleNamespace(shutdown=interrupt))
    coordinator.resources.watch_worker("load", cancel=failed_worker)
    coordinator.resources.watch_worker("generation", cancel=lambda: calls.append("generation"))
    window.windows = [SimpleNamespace(worker=Worker(lambda: calls.append("plot")))]
    window.close_plot_windows = lambda **kwargs: calls.append("plots closed")
    window.finish_database_shutdown = lambda: calls.append("database closed")

    event = CloseEvent()
    MainWindow.closeEvent(window, event)
    assert event.ignored and coordinator.waiting
    assert calls == [
        "preview", ("nested", True), "load", "generation", "plot", "plots closed", "database closed",
    ]
    assert not window.run_selection.is_current(token)
    coordinator.poll()
    clock[0] = 114.75
    coordinator.poll()
    assert closed == [True] and coordinator.state.deadline_exhausted
    assert coordinator.state.hard_deadline == 115.0
    assert len(persisted) == 1
    diagnostics = "\n".join(persisted[0]["diagnostics"])
    assert "preview failed" in diagnostics and "load failed" in diagnostics


class Worker:
    def __init__(self, cancel):
        self.cancel = cancel


def test_failed_plot_cancellation_does_not_strand_other_plots_or_pool(shutdown):
    window, _clock, _persisted, _closed = shutdown
    cancelled = []

    def fail():
        cancelled.append("first")
        raise RuntimeError("plot failed")

    window.threadPool = Pool(active=0)
    window.windows = [SimpleNamespace(worker=Worker(cancel)) for cancel in (fail, lambda: cancelled.append("second"))]
    MainWindow.closeEvent(window, CloseEvent())
    assert sorted(cancelled) == ["first", "second"]
    assert window.threadPool.clears == 0
    assert any("plot failed" in entry for entry in window.coordinator.state.diagnostics)


def test_export_poll_failure_keeps_shutdown_pending_until_verified(shutdown):
    window, _clock, _persisted, closed = shutdown

    class Exports:
        tasks = ()
        available = False

        def poll(self):
            if not self.available:
                raise RuntimeError("cannot poll exports")

    exports = Exports()
    window.install_exports(exports)
    MainWindow.closeEvent(window, CloseEvent())
    coordinator = window.coordinator
    assert coordinator.waiting and not closed
    assert any("cannot poll exports" in entry for entry in coordinator.state.diagnostics)
    exports.available = True
    coordinator.poll()
    assert coordinator.ready and closed == [True]
    assert not coordinator.state.deadline_exhausted


def test_reader_membership_is_live_and_each_service_is_probed_once():
    class Broker(Reader):
        closed = False

        def close_async(self):
            pass

        def wait_closed(self, timeout):
            assert timeout == 0
            return self.closed

    first, second, later = Broker(), Broker(), Broker()
    window = _LifecycleHarness(_instance("active.db", (1, 1)), first)
    seed_load(window, pending_services={1: first, 2: second})
    window.retire_database_reader(second)
    resources = ShutdownResources(window)
    assert resources.inspect().active
    assert (first.probes, second.probes, later.probes) == (1, 1, 0)

    window.retire_database_readers()
    seed_load(window, pending_services={3: later})
    assert resources.inspect().active
    assert (first.probes, second.probes, later.probes) == (2, 2, 1)

    first.closed = second.closed = True
    window.reader_retirement.reap()
    resources.escalate_cleanup()
    assert (first.escalations, second.escalations, later.escalations) == (0, 0, 1)


@pytest.mark.parametrize("exception", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_failed_pool_probe_never_reports_quiescence(exception):
    class UnavailablePool(Pool):
        def activeThreadCount(self):
            raise exception("probe unavailable")

    resources = ShutdownResources(SimpleNamespace(
        database_read_services=set,
        reader_retirement=ReaderRetirement(lambda _: False, QtCore.QTimer()),
    ))
    resources.register_pool("unavailablePool", UnavailablePool())
    status = resources.inspect()
    assert status.active
    assert status.diagnostics == (
        f"pool unavailablePool: liveness raised {exception.__name__}: probe unavailable",
    )
