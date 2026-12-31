"""One main-window control reaches retained sources without duplicate work."""

from types import SimpleNamespace

import pytest
from PyQt6 import QtWidgets as qtw

from qplot.windows._complex_plots import apply_complex_preference
from qplot.windows._shared_refresh import (
    apply_shared_refresh_interval,
    iter_plot_sources,
    refresh_plot_sources,
)
from tests.support.windows.differentiation_integration import held_load
from tests.support.windows.plot3d import build_volume, loaded
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)
from tests.support.windows.refresh_interval_precision import (
    assert_interval,
    live_view,
)


def test_source_graph_includes_retained_overlays_and_volume_parents_once_in_cycles():
    first = SimpleNamespace(lines={}, heatmaps={})
    second = SimpleNamespace(lines={}, heatmaps={})
    parent = SimpleNamespace()
    hidden = SimpleNamespace(lines={}, heatmaps={}, source=parent)
    first.lines["hidden"] = SimpleNamespace(from_win=hidden)
    second.heatmaps["hidden"] = SimpleNamespace(from_win=hidden)
    hidden.lines["cycle"] = SimpleNamespace(from_win=first)
    owner = SimpleNamespace(windows=[first, second])
    found = list(iter_plot_sources(owner))
    assert len(found) == 4
    assert {id(plot) for plot in found} == {id(first), id(second), id(hidden), id(parent)}


def test_preference_reload_snapshots_immediate_sources_before_callbacks():
    calls = []
    host = SimpleNamespace(lines={}, heatmaps={})

    def entry(name):
        def read_preference(_key):
            calls.append(name)
            if name == "first":
                host.lines.clear()
                host.heatmaps["second"] = entry("replacement")
            return "real"

        source = SimpleNamespace(
            param=SimpleNamespace(depends_on_=("x",), type="complex"),
            config=SimpleNamespace(get=read_preference),
        )
        return SimpleNamespace(from_win=source)

    first = entry("first")
    first.from_win.lines = {"cycle": SimpleNamespace(from_win=host), "unrelated": entry("nested")}
    host.lines.update(first=first, duplicate=first)
    host.heatmaps["second"] = entry("second")
    apply_complex_preference(host)
    assert calls == ["first", "second"]
    apply_complex_preference(host)
    assert calls == ["first", "second", "replacement"]


def test_manual_shared_refresh_skips_dependent_cuts_and_deduplicates_sources():
    calls = []
    source = SimpleNamespace(refreshWindow=lambda **kwargs: calls.append(("source", kwargs)))
    plot = SimpleNamespace(
        refreshWindow=lambda **kwargs: calls.append(("plot", kwargs)),
        lines={"line": SimpleNamespace(from_win=source)},
        heatmaps={"image": SimpleNamespace(from_win=source)},
    )
    cut = SimpleNamespace(source=source, refreshWindow=lambda **kwargs: calls.append(("cut", kwargs)))
    refresh_plot_sources(SimpleNamespace(windows=[plot, source, cut]))
    assert sorted(calls) == [("plot", {"force": True}), ("source", {"force": True})]


def test_manual_shared_refresh_leaves_frozen_snapshot_untouched(main, tmp_path, monkeypatch):
    window, errors = main
    path = tmp_path / "volume.db"
    guid = build_volume(path)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: window.run_selection.guid == guid)
    window.openPlot(guid)
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    volume = window.windows[0]
    volume.freeze_slice()
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    frozen = window.windows[-1]
    calls = []
    monkeypatch.setattr(volume, "refreshWindow", lambda **kwargs: calls.append(("volume", kwargs)))
    monkeypatch.setattr(frozen, "refreshWindow", lambda **kwargs: calls.append(("frozen", kwargs)))
    refresh_plot_sources(window)
    assert calls == [("volume", {"force": True})]
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


@pytest.mark.parametrize("forced", [False, True])
def test_disabling_shared_refresh_discards_only_automatic_pending_work(tmp_path, monkeypatch, forced):
    with live_view(tmp_path, monkeypatch, .149) as (window, open_plot):
        plot = open_plot("signal_a")
        starts = []
        monkeypatch.setattr(plot, "refresh_worker_will_start", starts.append)
        with held_load(plot, monkeypatch, queued=True):
            apply_shared_refresh_interval(window, .149)
            plot.refreshWindow(force=forced)
            apply_shared_refresh_interval(window, 0.)
            assert_interval(plot, 0.)
        # A queued request is delivered on the next turn of the event loop.
        qtw.QApplication.processEvents()
        if forced:
            wait_for(lambda: len(starts) >= 2 and not plot.refresh_blocks_retirement)
        assert len(starts) == (2 if forced else 1)
        assert_interval(plot, 0.)


def test_main_refresh_button_updates_visible_and_closed_overlay_sources(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, 0.) as (window, open_plot):
        target = open_plot("signal_a")
        source = open_plot("signal_b", show=False)
        closed = []
        source.closed.connect(closed.append)
        assert window.add_trace_to_plot(
            target, source.dataset_key, source.param.name, param=source.param,
        )
        assert closed == [source]
        assert source not in window.windows
        calls = []
        monkeypatch.setattr(target, "refreshWindow", lambda **kwargs: calls.append(("target", kwargs)))
        monkeypatch.setattr(source, "refreshWindow", lambda **kwargs: calls.append(("source", kwargs)))
        window.refreshDatabaseButton.click()
        assert sorted(calls) == [("source", {"force": True}), ("target", {"force": True})]
        assert_interval(target, 0.)
        assert_interval(source, 0.)


def test_failed_shared_interval_save_keeps_all_plot_timers(tmp_path, monkeypatch):
    with live_view(tmp_path, monkeypatch, .149) as (window, open_plot):
        plot = open_plot("signal_a")
        errors = []
        monkeypatch.setattr(window, "show_error", lambda *args: errors.append(args))
        def fail_save(_path):
            raise OSError("settings unavailable")
        with monkeypatch.context() as failure:
            failure.setattr(window.config, "save_config", fail_save)
            window.spinBox.setValue(.2)
        assert errors
        assert_interval(window, .149)
        assert_interval(plot, .149)
