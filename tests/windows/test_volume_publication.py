"""Volume and cut dependent views remain inside publication ownership."""

import numpy as np
import pytest

from qplot.windows._plot_publication import PublicationOutcome
from tests.support.windows.plot3d import build_volume, loaded
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    trusted_database_artifact_state,
    wait_for,
)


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
    prior_metadata = {name: target.__dict__.get(name) for name in target._extra_publication_fields}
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
    for name, value in prior_metadata.items():
        assert target.__dict__.get(name) is value
    assert not target._qplot_display_synchronized
    assert not target._refresh_controller().busy
    assert target.worker not in window._plot_workers
    assert target.load_data()
    wait_for(lambda: loaded(target))
    assert records[-1].outcome is PublicationOutcome.COMMITTED
    np.testing.assert_array_equal(target.axis_data["y"], previous_axes["y"])
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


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
    assert "field=4.0 V" in cut._displayed_description

    # Further identical publications should reuse the successful cut.
    generation = cut._refresh_controller().generation
    volume.refresh_plot_data()
    wait_for(lambda: loaded(volume))
    assert cut._refresh_controller().generation == generation
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)


def test_failed_plane_change_keeps_cuts_and_frozen_data_on_visible_axes(tmp_path, main, monkeypatch):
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

    def fail(_worker):
        raise RuntimeError("injected plane submission failure")

    with monkeypatch.context() as fault:
        fault.setattr(volume._refresh_controller().host, "submit_worker", fail)
        volume.axis_dropdown["x"].setCurrentText("field")
    assert volume.plot_state_overlay.title_label.text() == "Plot could not start"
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
    assert not cut.marker.isVisible()
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)
