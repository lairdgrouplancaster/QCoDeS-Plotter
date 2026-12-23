"""Volume and cut dependent views remain inside publication ownership."""

import numpy as np
import pytest
from pyqtgraph.exporters import CSVExporter

from qplot.windows._plot_csv_selection import configure_csv_measurements
from qplot.windows._plot_drop_axes import plan_drop_axes
from qplot.windows._plot_publication import PublicationOutcome
from qplot.windows._plot_refresh_ui import PlotRefreshUi
from tests.support.windows.plot3d import build_mixed_volume, build_volume, loaded
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)


def test_export_stays_with_accepted_plane_until_commit(tmp_path, main, monkeypatch):
    """Force completion order, including observations inside the render callback."""
    window, errors = main
    path = tmp_path / "ordered.db"
    guid = build_volume(path, array=True)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    window.openPlot(guid)
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    volume = window.windows[0]
    volume.spinBox.setValue(0.)
    controller = volume._refresh_controller()
    first = volume._planes.accepted
    assert first.frame.values is first.result.dataGrid
    assert first.result.source.database_path == volume._dataset_key.database_path
    queued = []
    observed = []
    rendering = volume.plot_state_overlay.rendering

    def inspect_plane(worker):
        # The candidate exists but feedback must see the previous image,
        # cursor, depth label, sample buffers and export together.
        observed.append((worker.result.dataGrid[0, 0], volume.dataGrid[0, 0],
                         volume.heatmap_sample_at(-2., 0.)[-1],
                         volume.pos_labels["depth"].text(), volume._capture_heatmap_csv()))
        rendering(worker)

    with monkeypatch.context() as control:
        control.setattr(controller.host, "submit_worker", queued.append)
        control.setattr(volume.plot_state_overlay, "rendering", inspect_plane)
        volume.select_slice(2)
        old = controller.session
        volume.select_slice(1)
        assert old.worker.is_cancelled()
        assert volume._planes.accepted is first
        assert dict(volume._capture_heatmap_csv().constants)["field (V)"] == 1.
        # Navigation reuses the private volume. Run B synchronously then
        # deliver the superseded completion, as if its Qt event arrived late.
        queued[1].run()
        accepted = volume._planes.accepted
        assert accepted.generation > first.generation
        assert accepted.frame.values is volume.dataGrid
        assert accepted.frame.depth == 2.5
        controller.finish(old, True)
        assert volume._planes.accepted is accepted
        assert not controller.busy
    (candidate, displayed, cursor, depth_text, original), = observed
    assert (candidate, displayed, cursor, float(depth_text)) == (254., 104., 104., 1.)
    assert original.grid[0, 0] == 104.
    assert dict(original.constants)["field (V)"] == 1.
    assert volume.heatmap_sample_at(-2., 0.)[-1] == 254.
    captured = volume._capture_heatmap_csv()
    assert dict(captured.constants)["field (V)"] == 2.5
    assert dict(captured.constants)["value_unit"] == "A"
    assert dict(captured.constants)["database"] == volume._dataset_key.database_path
    assert dict(captured.constants)["source_revision"] == volume.volume.revision
    assert not np.shares_memory(captured.grid, accepted.frame.values)
    volume.freeze_slice()
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    frozen = window.windows[-1]
    assert not np.shares_memory(frozen._frozen_result.dataGrid, accepted.frame.values)
    volume.select_slice(2)
    wait_for(lambda: loaded(volume) and volume.slice_frame.depth == 4.)
    assert volume._capture_heatmap_csv().grid[0, 0] == 404.
    np.testing.assert_array_equal(frozen.dataGrid, captured.grid)
    assert dict(frozen._capture_heatmap_csv().constants)["field (V)"] == 2.5
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


@pytest.mark.parametrize("profile", [False, True], ids=["volume", "cut"])
def test_dependent_view_failure_restores_metadata_and_allows_retry(tmp_path, main, monkeypatch, profile):
    window, errors = main
    path = tmp_path / "publication.db"
    guid = build_volume(path)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    window.openPlot(guid)
    wait_for(lambda: bool(window.windows))
    volume = window.windows[0]
    wait_for(lambda: loaded(volume))
    if profile:
        volume.openSweep("d")
        wait_for(lambda: len(window.windows) == 2)
    target = window.windows[-1]
    wait_for(lambda: loaded(target))
    previous_axes = target.axis_data
    prior_mode = None if profile else target.color_mode.currentData()
    records = []
    owner = target._publication_owner()
    begin = owner.begin

    def capture(*args, **kwargs):
        record = begin(*args, **kwargs)
        records.append(record)
        return record

    monkeypatch.setattr(owner, "begin", capture)
    complete = target._complete_plot_publication

    def fail(worker):
        assert owner.current is not None
        assert owner.current.completing
        complete(worker)
        raise RuntimeError("injected dependent-view failure")

    with monkeypatch.context() as fault:
        fault.setattr(target, "_complete_plot_publication", fail)
        assert target.load_data()
        wait_for(lambda: loaded(target))
    assert records[-1].outcome is PublicationOutcome.RENDER_FAILED
    assert owner.current is None
    assert target.axis_data is previous_axes
    assert not target.display_synchronized
    assert not target._refresh_controller().busy
    assert target.worker not in window._plot_workers
    if profile:
        assert not target.marker.isVisible()
        assert not target.coverage_label.text()
        with pytest.raises(ValueError, match="No cut is ready"):
            target._capture_line_csv(CSVExporter(target.plot))
    else:
        assert target.color_mode.currentData() == prior_mode
        # A failed renderer has removed the old image. The previous buffers
        # remain available for recovery but must not masquerade as a display.
        assert target._heatmap_geometry() is None
        assert target.heatmap_sample_at(-2., 0.) is None
        assert not target.freeze_slice_action.isEnabled()
        with pytest.raises(ValueError, match="No slice is ready"):
            target._capture_heatmap_csv()
    assert target.load_data()
    wait_for(lambda: loaded(target))
    assert records[-1].outcome is PublicationOutcome.COMMITTED
    if not profile:
        assert target._capture_heatmap_csv().grid[0, 0] == 104.
    np.testing.assert_array_equal(target.axis_data["y"], previous_axes["y"])
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


@pytest.fixture
def overlaid_cut(tmp_path, main):
    window, errors = main
    path = tmp_path / "cut-overlay.db"
    runs = build_mixed_volume(path)
    protected = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    window.openPlot(runs[3][0])
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    volume = window.windows[0]
    volume.spinBox.setValue(0.)
    volume.show_hover_pixel_outline(1, 1)
    volume.openSweep("h")
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    cut = window.windows[-1]
    window.openPlot(runs[1][0])
    wait_for(lambda: len(window.windows) == 3 and loaded(window.windows[-1]))
    host = window.windows[-1]
    assert host.add_preview_trace(cut, plan_drop_axes(host, cut))
    overlay = next(item for item in host.lines.values() if item is not host.line)
    exporter = CSVExporter(host.plot)
    configure_csv_measurements(host, exporter, previous=overlay)
    yield volume, cut, host, overlay, exporter
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, protected)


@pytest.mark.parametrize("startup_failed", [False, True])
def test_retained_cut_can_reorient_after_its_window_closes(overlaid_cut, monkeypatch, startup_failed):
    _volume, cut, host, overlay, _exporter = overlaid_cut
    x, y = overlay.getOriginalDataset()
    if startup_failed:
        def fail_startup(_ui, _request):
            raise RuntimeError("cut loader unavailable")

        with monkeypatch.context() as fault:
            fault.setattr(PlotRefreshUi, "create_worker", fail_startup)
            assert not cut.load_data()
        assert cut.plot_retry_required
    assert cut.close()
    host.set_plot_axes_swapped(True)
    np.testing.assert_array_equal(overlay.getOriginalDataset()[0], y)
    np.testing.assert_array_equal(overlay.getOriginalDataset()[1], x)
    host.set_plot_axes_swapped(False)
    np.testing.assert_array_equal(overlay.getOriginalDataset()[0], x)
    np.testing.assert_array_equal(overlay.getOriginalDataset()[1], y)


def test_cancelled_retry_of_cleared_cut_retains_overlay(overlaid_cut, monkeypatch):
    volume, cut, host, overlay, exporter = overlaid_cut
    before = host._capture_line_csv(exporter)

    def interrupt():
        raise RuntimeError("interrupted dependent view")

    with monkeypatch.context() as fault:
        fault.setattr(cut, "refresh_secondary_lines", interrupt)
        volume.select_slice(2)
        wait_for(lambda: loaded(volume) and cut.plot_retry_required)
    with pytest.raises(ValueError, match="No cut is ready"):
        cut._capture_line_csv(CSVExporter(cut.plot))
    assert cut.load_data()
    cut.worker.cancel()
    wait_for(lambda: not cut.refresh_blocks_retirement)
    assert not cut.plot_retry_required
    host.refresh_secondary_lines()
    assert host.load_data()
    wait_for(lambda: loaded(host))
    assert host.display_synchronized
    retained = host._capture_line_csv(exporter)
    np.testing.assert_array_equal(retained.columns[1], before.columns[1])
    assert retained.constants == before.constants
    assert cut.load_data()
    wait_for(lambda: loaded(cut))
    np.testing.assert_array_equal(overlay.getOriginalDataset()[1], [434, 430, 455])


def test_nested_cut_axis_swap_cannot_publish_pending_samples_to_overlay(overlaid_cut):
    volume, cut, host, overlay, exporter = overlaid_cut
    captures = []

    def swap(*_):
        cut.line.sigPlotChanged.disconnect(swap)
        cut.set_plot_axes_swapped(True)

    cut.line.sigPlotChanged.connect(swap)
    overlay.sigPlotChanged.connect(lambda *_: captures.append(host._capture_line_csv(exporter)))
    volume.select_slice(2)
    wait_for(lambda: loaded(volume) and loaded(cut) and cut.plot_axes_swapped() and captures)
    for snapshot in captures:
        np.testing.assert_array_equal(snapshot.columns[1], [434, 430, 455])
        assert "field=4.0 V" in dict(snapshot.constants)["cut"]


@pytest.mark.parametrize("stage", ["create_worker", "submit_worker", "_complete_plot_publication"])
def test_parent_retry_reloads_an_unsuccessful_following_cut(tmp_path, main, monkeypatch, stage):
    window, errors = main
    path = tmp_path / "retry.db"
    guid = build_volume(path)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    window.openPlot(guid)
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    volume = window.windows[0]
    volume.spinBox.setValue(0.)
    volume.show_hover_pixel_outline(1, 1)
    volume.openSweep("h")
    wait_for(lambda: len(window.windows) == 2 and loaded(window.windows[-1]))
    cut = window.windows[-1]
    assert not cut.pin_slice.isChecked()
    np.testing.assert_array_equal(cut.axis_data["y"], [134, 130, 155])
    target = cut if stage == "_complete_plot_publication" else cut._refresh_controller().host
    original = getattr(target, stage)

    def fail(worker):
        if target is cut:
            original(worker)
        raise RuntimeError("injected cut failure")

    with monkeypatch.context() as fault:
        fault.setattr(target, stage, fail)
        volume.select_slice(2)
        wait_for(lambda: loaded(volume) and not cut._refresh_controller().busy)
    assert volume.slice_frame.depth == 4.
    assert cut.plot_state_overlay.title_label.text() in ("Plot could not start", "Plot display failed")
    assert not cut.marker.isVisible()
    np.testing.assert_array_equal(cut.axis_data["y"], [134, 130, 155])
    volume.refresh_plot_data()
    wait_for(lambda: loaded(volume) and loaded(cut))
    np.testing.assert_array_equal(cut.line.getOriginalDataset()[1], [434, 430, 455])
    assert cut.marker.isVisible() and cut.marker.value() == 3.
    assert "field=4.0 V" in dict(cut._capture_line_csv(CSVExporter(cut.plot)).constants)["cut"]

    # Further identical publications should reuse the successful cut.
    generation = cut._refresh_controller().generation
    volume.refresh_plot_data()
    wait_for(lambda: loaded(volume))
    assert cut._refresh_controller().generation == generation
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


@pytest.mark.parametrize("stage", ["submit", "before_render"])
def test_failed_plane_change_keeps_cuts_and_frozen_data_on_visible_axes(tmp_path, main, monkeypatch, stage):
    window, errors = main
    path = tmp_path / "plane.db"
    guid = build_volume(path)
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path))
    wait_for(lambda: not window._database_load_active)
    window.openPlot(guid)
    wait_for(lambda: window.windows and loaded(window.windows[0]))
    volume = window.windows[0]
    volume.spinBox.setValue(0.)
    previous_labels = (volume.plot.getAxis("bottom").labelText, volume.trace_label.text())

    def fail(_worker):
        if stage == "before_render":
            raise AttributeError("injected failure after candidate data was installed")
        raise RuntimeError("injected plane submission failure")

    with monkeypatch.context() as fault:
        if stage == "submit":
            fault.setattr(volume._refresh_controller().host, "submit_worker", fail)
        else:
            fault.setattr(volume.plot_state_overlay, "rendering", fail)
        volume.axis_dropdown["x"].setCurrentText("field")
        wait_for(lambda: not volume._refresh_controller().busy)
    expected_title = "Plot could not start" if stage == "submit" else "Plot display failed"
    assert volume.plot_state_overlay.title_label.text() == expected_title
    assert volume.plot_retry_required
    assert volume.depth_label.text().strip() == "field:"
    assert (volume.plot.getAxis("bottom").labelText, volume.trace_label.text()) == previous_labels
    # The selected axes now request gate as depth. Keyboard actions and
    # coordinate edits must not reinterpret the still-visible field controls.
    controls = (volume.slice_slider, volume.slice_index, volume.depth_entry)
    pending = volume._requested_depth
    navigations = []
    with monkeypatch.context() as check:
        check.setattr(volume, "_navigate", lambda: navigations.append(volume._requested_depth))
        volume.depth_entry.setText("4")
        volume.depth_entry.returnPressed.emit()
        volume.step_slice(1)
    assert not navigations
    assert volume._requested_depth == pending
    assert not any(control.isEnabled() for control in controls)
    volume.show_hover_pixel_outline(1, 0)
    volume.openSweep("h")
    volume.freeze_slice()
    wait_for(lambda: len(window.windows) == 3 and all(loaded(plot) for plot in window.windows[1:]))
    cut, frozen = window.windows[1:]
    np.testing.assert_array_equal(cut.axis_data["x"], [-2., 0., 5.])
    np.testing.assert_array_equal(cut.axis_data["y"], [104, 100, 125])
    assert cut.selection.depth == "field"
    assert frozen.axis_options == {"x": "gate", "y": "bias"}
    np.testing.assert_array_equal(frozen.dataGrid, [[104, 100, 125], [134, 130, 155]])
    volume.refresh_plot_data()
    wait_for(lambda: loaded(volume))
    assert volume.axis_param["x"].name == "field"
    assert volume.depth_label.text().strip() == "gate:"
    assert all(control.isEnabled() for control in controls)
    assert "field" in volume.trace_label.text()
    assert not cut.marker.isVisible()
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)
