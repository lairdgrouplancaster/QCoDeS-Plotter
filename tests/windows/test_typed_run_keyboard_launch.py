"""Commit typed run selection before asynchronous keyboard plot requests."""


import numpy as np
import pytest
from PyQt6 import QtCore, QtTest

from qplot.windows._run_csv_export import run_export_request
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.typed_run_keyboard_launch import (
    _drain as _drain,
)
from tests.support.windows.typed_run_keyboard_launch import (
    _launch as _launch,
)
from tests.support.windows.typed_run_keyboard_launch import (
    _type_run as _type_run,
)
from tests.support.windows.typed_run_keyboard_launch import (
    typed_run_window as typed_run_window,
)


@pytest.mark.parametrize("route", ["button", "Key_Return"])
def test_plot_action_preserves_selected_run_metadata(typed_run_window, route):
    window, runs = typed_run_window
    bridge = window._trusted_derived_bridge
    tree = window.infoBox.metadata
    window.infoBox.setCurrentWidget(tree)
    window.measurementBox.setText("2")

    def displayed_calibration():
        items = tree.findItems("calibration", QtCore.Qt.MatchFlag.MatchRecursive)
        return [item.text(1) for item in items]

    def check_selected_run(run_id, guid, offset):
        window.RunList.setCurrentItem(window.RunList._item_for_guid(guid))
        wait_for(lambda: bridge._detail_display_guid == guid
                 and not bridge.coordinator.active
                 and not bridge.coordinator.snapshot().pending_count
                 and not bridge.background_active())
        expected = [f"Reference offset {offset}"]
        assert displayed_calibration() == expected

        window.run_idBox.setFocus()
        _launch(window, route)
        _drain(window)
        assert [plot.ds.guid for plot in window.windows] == [guid]
        assert displayed_calibration() == expected
        assert window.infoBox._trusted_detail_identity == (run_id, guid)
        window.windows[0].close()
        wait_for(lambda: not window.windows)
        assert displayed_calibration() == expected

    for run in reversed(runs):
        check_selected_run(*run)


@pytest.mark.parametrize("route", ["Key_Return", "Key_Enter", "shortcut", "button"])
@pytest.mark.parametrize("same_run", [False, True], ids=["different-run", "same-run"])
def test_typed_run_launch_survives_edit_completion(typed_run_window, route, same_run):
    window, runs = typed_run_window
    run_id, guid, offset = runs[-1 if same_run else 0]
    _type_run(window, run_id)
    _launch(window, route)
    _drain(window)
    assert len(window.windows) == 1
    plot = window.windows[0]
    plot.monitor.stop()
    assert plot.ds.guid == guid
    assert plot.param.name == "reference"
    np.testing.assert_array_equal(plot.axis_data["x"], [-3, -1, 2, 4, 9])
    np.testing.assert_array_equal(plot.axis_data["y"],
                                  offset + np.array([9, 1, 4, 16, 81]))
    assert window.RunList.currentItem().guid == guid


@pytest.mark.parametrize("follow_up", ["unchanged", "edit", "submit-again"])
def test_pending_launch_uses_each_submitted_measurement(typed_run_window, follow_up):
    window, runs = typed_run_window
    run_id, guid, offset = runs[0]
    _type_run(window, run_id)
    field = window.measurementBox
    field.setFocus()
    field.selectAll()
    QtTest.QTest.keyClicks(field, "1")
    QtTest.QTest.keyClick(field, QtCore.Qt.Key.Key_Return)
    assert window.plot_launches.pending

    # Edit before the broker completion reaches the GUI. Only a second
    # submission should add another measurement to the requested plots.
    if follow_up != "unchanged":
        field.selectAll()
        QtTest.QTest.keyClicks(field, "2")
        if follow_up == "submit-again":
            QtTest.QTest.keyClick(field, QtCore.Qt.Key.Key_Return)
    _drain(window)
    x = np.array([-3, -1, 2, 4, 9])
    expected = {"signal": offset + x}
    if follow_up == "submit-again":
        expected["reference"] = offset + x * x
    assert sorted(p.param.name for p in window.windows) == sorted(expected)
    for plot in window.windows:
        assert plot.ds.guid == guid
        np.testing.assert_array_equal(plot.axis_data["x"], x)
        np.testing.assert_array_equal(plot.axis_data["y"], expected[plot.param.name])
    assert field.text() == ("1" if follow_up == "unchanged" else "2")


def test_plot_and_raw_export_share_measurement_selector_syntax(typed_run_window, monkeypatch):
    window, runs = typed_run_window
    run_id, guid, _ = runs[-1]
    messages = []
    monkeypatch.setattr(window, "show_status", lambda message, *_: messages.append(message))
    for text, selector, names in (
        (" ", None, ["reference", "signal"]),
        (" * ", None, ["reference", "signal"]),
        (" +02 ", 2, ["reference"]),
        ("10", 10, []),
    ):
        window.measurementBox.setText(text)
        assert window.plotRunButton.isEnabled() and window.exportCsvButton.isEnabled()
        key, number, target = run_export_request(window)
        assert (key.guid, number, target) == (guid, selector, run_id)
        window.openRun()
        _drain(window)
        assert sorted(plot.param.name for plot in window.windows) == names
        for plot in tuple(window.windows):
            plot.close()
        wait_for(lambda: not window.windows)
    # Bounds are checked with the latest descriptor, separately for each route.
    assert f"Run {run_id} has no measurement 10." in messages

    for text in ("0", "-1", "1.5"):
        window.measurementBox.setText(text)
        assert not window.plotRunButton.isEnabled() and not window.exportCsvButton.isEnabled()
        assert run_export_request(window) is None
        assert messages[-1] == "Measurement must be a positive number or *."
        window.openRun()
        _drain(window)
        assert not window.windows
        reason = ("Measurement must be a number or *." if text == "1.5"
                  else f"Run {run_id} has no measurement {text}.")
        assert reason in messages


@pytest.mark.parametrize("route", ["mouse", "keyboard"])
def test_export_description_tracks_row_selection(typed_run_window, route):
    window, runs = typed_run_window
    button = window.exportCsvButton
    table = window.RunList
    assert f"all measurements from run {runs[1][0]} " in button.toolTip()
    window.measurementBox.setText("2")
    run_id, guid, _offset = runs[0]
    item = table._item_for_guid(guid)
    if route == "mouse":
        pos = table.visualItemRect(item).center()
        pos.setX(table.columnViewportPosition(0) + table.columnWidth(0) // 2)
        QtTest.QTest.mouseClick(table.viewport(), QtCore.Qt.MouseButton.LeftButton, pos=pos)
    else:
        table.setFocus()
        move = QtCore.Qt.Key.Key_Home if item is table.topLevelItem(0) else QtCore.Qt.Key.Key_End
        QtTest.QTest.keyClick(table, move)
    assert window.run_selection.guid == guid
    assert button.isEnabled()
    assert f"measurement 2 from run {run_id} " in button.toolTip()
    assert button.accessibleDescription() == button.toolTip()
    key, selector, target = window._run_csv_export_request()
    assert (key.guid, selector, target) == (guid, 2, run_id)
    window.measurementBox.clear()
    assert f"all measurements from run {run_id} " in button.accessibleDescription()


@pytest.mark.parametrize("change", ["selection", "typing", "close-all", "close-database"])
def test_typed_run_pending_launch_still_obeys_lifecycle(typed_run_window, change):
    window, runs = typed_run_window
    _type_run(window, runs[0][0])
    _launch(window, "Key_Return")
    assert window.plot_launches.pending
    if change == "selection":
        window.RunList.setCurrentItem(window.RunList._item_for_guid(runs[1][1]))
    elif change == "typing":
        _type_run(window, runs[1][0])
    elif change == "close-all":
        window.closeAllPlotsButton.click()
    else:
        window.close_current_database()
    _drain(window)
    assert not window.windows
