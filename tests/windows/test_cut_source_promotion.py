"""Removing a mixed plot's primary must handle retained cut traces."""

import numpy as np
import pytest
from PyQt6 import QtWidgets as qtw

from qplot.windows._plot_csv_selection import csv_measurements
from qplot.windows._plot_drop_axes import plan_drop_axes
from tests.support.windows import mixed_plot_drops as mixed_helpers
from tests.support.windows.appearance_numeric_keyboard import (
    selection_modifier as _selection_modifier,
)

selection_modifier = _selection_modifier
mixed_plot = mixed_helpers.mixed_plot
_wait_for = mixed_helpers._wait_for


def _add_cut(main, target):
    target.z_index = [1, 0]
    target.openSweep("h")
    cut = main.windows[-1]
    _wait_for(lambda: hasattr(cut, "axis_data") and not cut.worker.running)
    assert target.add_preview_trace(cut, plan_drop_axes(target, cut))
    return cut


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_add_matching_open_cut_from_datasets(mixed_plot):
    main, target, runs = mixed_plot
    main.openPlot(guid=runs["heatmap"].guid)
    _wait_for(lambda: len(main.windows) == 2 and hasattr(main.windows[-1], "dataGrid"))
    plane = main.windows[-1]
    cuts = []
    for side in ("h", "v"):
        plane.z_index = [1, 0]
        plane.openSweep(side)
        cut = main.windows[-1]
        _wait_for(lambda cut=cut: hasattr(cut, "axis_data") and not cut.worker.running)
        cuts.append(cut)
    matching, other = cuts
    for keep in (False, True):
        dialog = target.open_plot_appearance_dialog()
        combo = dialog.add_item_combo
        available = {entry[1]: i for i in range(combo.count()) if (entry := combo.itemData(i))}
        assert matching._trace_key in available and other._trace_key not in available
        combo.setCurrentIndex(available[matching._trace_key])
        dialog.add_item_button.click()
        assert target.lines[matching._trace_key].from_win is matching
        if keep:
            dialog.accept()
        else:
            dialog.reject()
            assert matching._trace_key not in target.lines
            assert matching.source_lifetime.consumer_count == 0
    matching.picker.slider.setValue(1)
    entry = next(item for item in csv_measurements(target).values() if item.source is matching)
    assert f"cut {matching.sweep_id + 1} " in entry.label
    x, y = target.lines[matching._trace_key].getOriginalDataset()
    np.testing.assert_array_equal(x, [0, 1, 2])
    np.testing.assert_array_equal(y, [20, 21, 22])


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
def test_primary_removal_with_only_surviving_cut_is_disabled(mixed_plot, selection_modifier):
    main, target, _runs = mixed_plot
    cut = _add_cut(main, target)
    entries = target.plot_item_order
    users = {key: handle.users for key, handle in main.dataset_holder.items()}
    primary, = (entry for entry in entries if target.is_primary(*entry))
    assert primary[0] == "heatmap"
    dialog = target.open_plot_appearance_dialog()
    selection_modifier()
    assert dialog.select_heatmap(primary[1])
    assert len(dialog.table.selectionModel().selectedRows()) == 1
    assert not dialog.remove_item_button.isEnabled()
    assert "cuts cannot be its primary source" in dialog.remove_item_button.toolTip()
    # Exercise the command guard even though Qt blocks clicks on disabled buttons.
    dialog.remove_item_button.clicked.emit(False)
    assert dialog.table.rowCount() == 2
    assert target.remove_plot_items([primary]) is target
    assert target.plot_item_order == entries
    assert {key: handle.users for key, handle in main.dataset_holder.items()} == users
    assert target in main.windows and target.isVisible()
    # The cut can still be removed, and its own window retains the dataset.
    cut_entry, = (entry for entry in entries if target.plot_source(*entry) is cut)
    target.remove_plot_items([cut_entry])
    assert cut.source_lifetime.consumer_count == 0
    assert target.plot_item_order == (primary,)


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
@pytest.mark.parametrize("remaining", ["other_line", "other_heatmap"])
def test_primary_removal_skips_cut_but_preserves_order_and_updates(mixed_plot, monkeypatch, remaining):
    main, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    cut = _add_cut(main, target)
    mixed_helpers._drop(target, runs[remaining])
    survivor = mixed_helpers._added(target, runs[remaining]).from_win
    expected = mixed_helpers._data_identities(target)[:-1]
    original_key = target._dataset_key
    replacement = target.remove_plot_items([("heatmap", target._primary_heatmap_key)])
    assert replacement is not target
    _wait_for(lambda: not replacement.worker.running and not getattr(replacement, "_refresh_pending", False))
    assert replacement._trace_key == survivor._trace_key
    assert mixed_helpers._data_identities(replacement) == expected
    assert cut.source_lifetime.consumer_count == 1
    assert main.dataset_holder[original_key].users == 2
    assert target not in main.windows
    cut.picker.slider.setValue(1)
    np.testing.assert_array_equal(replacement.lines[cut._trace_key].getOriginalDataset()[1], cut.axis_data["y"])
    cut.close()
    assert cut.source_lifetime.consumer_count == 1
    cut.refreshWindow(force=True)
    _wait_for(lambda: not cut.worker.running)
    np.testing.assert_array_equal(replacement.lines[cut._trace_key].getOriginalDataset()[1], cut.axis_data["y"])
    replacement.remove_plot_items([("trace", cut._trace_key)])
    assert cut.source_lifetime.consumer_count == 0
    assert main.dataset_holder[original_key].users == 0


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
def test_pending_removal_counts_when_explaining_why_a_cut_cannot_take_over(mixed_plot, monkeypatch):
    main, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _add_cut(main, target)
    mixed_helpers._drop(target, runs["other_heatmap"])
    overlay = mixed_helpers._added(target, runs["other_heatmap"])
    dialog = target.open_plot_appearance_dialog()
    assert dialog.select_heatmap(next(key for key, item in target.heatmaps.items() if item is overlay))
    dialog.remove_item_button.click()
    assert dialog.table.rowCount() == 2
    assert dialog.select_heatmap(next(key for key, item in target.heatmaps.items() if item is target))
    assert not dialog.remove_item_button.isEnabled()
    assert "cuts cannot be its primary source" in dialog.remove_item_button.toolTip()
    dialog.reject()
    assert overlay.visible
