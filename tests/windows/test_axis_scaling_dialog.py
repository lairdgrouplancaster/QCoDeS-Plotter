"""Identify and link real QCoDeS plot axes through the scaling dialog."""

from weakref import ref

import pytest
from PyQt6 import QtCore, sip
from PyQt6 import QtWidgets as qtw
from PyQt6.QtTest import QTest

from tests.support.windows.axis_limit_precision import AxisLimitWindow
from tests.support.windows.merged_trace_metadata import merged_plots as merged_plots
from tests.support.windows.mixed_plot_drops import _added, _drop
from tests.support.windows.mixed_plot_drops import mixed_plot as mixed_plot
from tests.support.windows.plot_dialog_lifecycle import dialog_plot as dialog_plot
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.sql_heatmap import idle, sql_heatmap, subset, view


def _enter(field, value):
    field.setFocus()
    field.selectAll()
    QTest.keyClicks(field, str(value))
    QTest.keyClick(field, QtCore.Qt.Key.Key_Return)


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
@pytest.mark.parametrize("cause", ["nonpositive", "empty", "wide-span"])
def test_log_toggle_rejects_impossible_held_fit_and_recovers(mixed_plot, qapplication, cause):
    _main, plot, _runs = mixed_plot
    plot.open_axis_scale_dialog("x")
    controls = plot._axis_scale_controls["x"]
    entry = controls.rangeEntry
    if cause == "empty":
        plot.line.setData([-2, -1, 0], [0, 1, 2])
    if cause == "wide-span":
        entry.locks["span"].click()
        _enter(entry.fields["span"], 10)
    else:
        entry.use_buttons["min"].click()
        entry.locks["min"].click()
    qapplication.processEvents()
    before = entry.state
    samples = plot.line.getData()[0].copy()
    controls.logCheck.click()
    qapplication.processEvents()
    assert not controls.logCheck.isChecked() and not plot._axis_scale_log_mode("x")
    assert not plot.line.opts["logMode"][0]
    assert plot.line.getData()[0] == pytest.approx(samples)
    assert entry.state == before
    assert plot.vb.viewRange()[0] == pytest.approx(before.limits)
    assert entry.error_label.text()

    if cause == "empty":
        plot.line.setData([0, 1, 2], [0, 1, 2])
        entry.use_buttons["max"].click()
    if cause == "wide-span":
        _enter(entry.fields["span"], 1)
    else:
        _enter(entry.fields["min"], 0.5)
    controls.logCheck.click()
    assert controls.logCheck.isChecked() and plot.line.opts["logMode"][0]
    assert not entry.error_label.text()
    low, high = (10 ** value for value in plot.vb.viewRange()[0])
    assert entry.state.limits == pytest.approx((low, high))
    if cause == "wide-span":
        assert high - low == pytest.approx(1)
    else:
        assert low == pytest.approx(0.5)


@pytest.mark.parametrize("merged_plots", [[1, 2, 3, 4]], indirect=True)
@pytest.mark.parametrize("axis,side,original", [("x2", "Top", "Bottom"), ("y2", "Right", "Left")])
def test_cancel_restores_limits_when_reusing_an_unassigned_axis(merged_plots, axis, side, original):
    _main, (plot, *_others), x, y = merged_plots
    dialog = plot.open_plot_appearance_dialog()
    assignment = dialog.x_axis if axis == "x2" else dialog.y_axis
    assignment.setCurrentText(side)
    plot.open_axis_scale_dialog(axis)
    controls = plot._axis_scale_controls[axis]
    _enter(controls.maxText, 25)
    dialog.show_page("Datasets")
    assignment.setCurrentText(original)
    dialog.accept()

    plot.open_plot_appearance_dialog()
    assignment.setCurrentText(side)
    plot.open_axis_scale_dialog(axis)
    assert controls.rangeEntry.state.limits[1] == 25
    controls.logCheck.click()
    controls.invertCheck.click()
    _enter(controls.maxText, 987)
    controls.rangeEntry.locks["max"].click()
    assert controls.rangeEntry.state.held == pytest.approx(987)
    dialog.reject()
    assert not plot.uses_axis(axis)

    plot.open_plot_appearance_dialog()
    assignment.setCurrentText(side)
    plot.open_axis_scale_dialog(axis)
    assert not controls.logCheck.isChecked() and not controls.invertCheck.isChecked()
    assert controls.rangeEntry.state.lock is None
    assert controls.rangeEntry.state.limits[1] == 25
    assert plot.line.getData()[0] == pytest.approx(x)
    assert plot.line.getData()[1] == pytest.approx(y)


def test_invalid_axis_edit_follows_quantity_through_swap(mixed_plot, qapplication):
    _main, plot, _runs = mixed_plot
    plot.open_axis_scale_dialog("x")
    dialog = plot._plot_appearance_dialog
    dialog.activateWindow()
    qapplication.processEvents()
    _enter(plot._axis_scale_controls["x"].rangeEntry.fields["span"], "-3")
    dialog.show_page("Datasets")
    dialog.swap_axes.click()
    wait_for(lambda: not plot.worker.running)
    dialog.accept()
    qapplication.processEvents()
    entry = plot._axis_scale_controls["y"].rangeEntry
    assert dialog.isVisible() and entry.isVisible()
    assert entry.fields["span"].selectedText() == "-3"
    assert "greater than zero" in entry.error_label.text()
    QTest.keyClick(entry.fields["span"], QtCore.Qt.Key.Key_Escape)
    dialog.accept()
    assert not dialog.isVisible()


def test_use_data_extrema_are_sample_coordinates_on_lines_and_heatmaps(mixed_plot):
    _main, plot, _runs = mixed_plot
    plot.open_axis_scale_dialog("x")
    entry = plot._axis_scale_controls["x"].rangeEntry
    assert entry.auto_radio.isChecked()
    assert all(not button.isChecked() for button in entry.locks.values())
    entry.use_buttons["min"].click()
    assert entry.manual_radio.isChecked()
    assert entry.state.limits[0] == 0
    entry.use_buttons["max"].click()
    assert entry.state.limits == (0., 2.)
    entry.locks["min"].click()
    entry.fit_button.click()
    assert entry.state.limits[0] == 0 and entry.state.limits[1] > 2
    assert entry.manual_radio.isChecked()
    assert entry.locks["min"].isChecked()


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_held_centre_tracks_line_updates_and_unlocked_edit_freezes(mixed_plot):
    _main, plot, _runs = mixed_plot
    plot.open_axis_scale_dialog("x")
    entry = plot._axis_scale_controls["x"].rangeEntry
    entry.auto_radio.click()
    entry.locks["centre"].click()
    field = entry.fields["centre"]
    field.selectAll()
    QTest.keyClicks(field, "3")
    QTest.keyClick(field, QtCore.Qt.Key.Key_Return)
    assert entry.auto_radio.isChecked() and entry.state.held == 3
    plot.line.setData([0, 10], [2, 4])
    assert sum(entry.state.limits) / 2 == pytest.approx(3.)
    assert entry.state.limits[1] >= 10
    field = entry.fields["span"]
    field.selectAll()
    QTest.keyClicks(field, "4")
    assert entry.manual_radio.isChecked()
    QTest.keyClick(field, QtCore.Qt.Key.Key_Return)
    assert entry.state.limits == (1., 5.)
    plot.line.setData([-100, 200], [2, 4])
    assert entry.state.limits == (1., 5.)


def test_use_data_recovers_full_horizontal_extent_from_zoomed_sql_heatmap(tmp_path, monkeypatch):
    with sql_heatmap(tmp_path, monkeypatch, show=True) as (_window, plot):
        full = plot._viewport_state.full
        zoom = subset(full, .25, .75)
        view(plot, zoom)
        plot._reload_visible_heatmap_data()
        idle(plot)
        assert plot._viewport_state.displayed.matches(zoom)
        plot.open_axis_scale_dialog("x")
        entry = plot._axis_scale_controls["x"].rangeEntry
        entry.use_buttons["min"].click()
        entry.use_buttons["max"].click()
        assert entry.state.limits == pytest.approx(full.x)
        assert entry.manual_radio.isChecked()


def test_swap_transposes_zoom_before_the_axes_page_is_opened(mixed_plot):
    _main, plot, _runs = mixed_plot
    plot.vb.setRange(xRange=(1.25, 1.75), yRange=(10, 12), padding=0)
    plot.vb.invertX(True)
    dialog = plot.open_plot_appearance_dialog()
    assert not plot._axis_scale_controls
    dialog.swap_axes.click()
    wait_for(lambda: not plot.worker.running)
    assert plot.vb.viewRange() == [[10, 12], [1.25, 1.75]]
    assert plot.vb.yInverted() and not plot.vb.xInverted()
    # Edit the old X quantity in its new orientation, then cancel both edits.
    plot.open_axis_scale_dialog("y")
    plot._axis_scale_controls["y"].invertCheck.click()
    dialog.reject()
    wait_for(lambda: not plot.worker.running)
    assert plot.vb.viewRange() == [[1.25, 1.75], [10, 12]]
    assert plot.vb.xInverted() and not plot.vb.yInverted()

    # Zoom the same physical axis between rapid swaps. A line exchanges axes
    # immediately, whereas a heatmap still shows the previous grid.
    assert plot.set_plot_axes_swapped(True)
    if plot.operation_kind == "plot2d":
        assert plot.vb.viewRange() == [[1.25, 1.75], [10, 12]]
        plot.vb.setXRange(1.4, 1.6, padding=0)
    else:
        plot.vb.setYRange(1.4, 1.6, padding=0)
    assert plot.set_plot_axes_swapped(False)
    wait_for(lambda: not plot.worker.running and plot.axis_param["x"].name == plot.axis_options["x"])
    assert plot.vb.viewRange() == [[1.4, 1.6], [10, 12]]


def test_swap_moves_primary_and_secondary_scale_behaviour(mixed_plot):
    _main, plot, runs = mixed_plot
    _drop(plot, runs["other_line"])
    _added(plot, runs["other_line"])
    plot.open_axis_scale_dialog("x2")
    dialog = plot._plot_appearance_dialog
    top = plot._axis_scale_controls["x2"]
    top.logCheck.click()
    plot._apply_axis_scale_manual_limits("x2", (-1.5, 0.5))
    top.invertCheck.click()
    top.mouseCheck.click()
    left = plot._axis_scale_controls["y"]
    left.autoRadio.click()
    left.rangeEntry.locks["span"].click()
    left.visibleOnlyCheck.click()
    dialog.accept()
    left_state = plot.capture_axis_settings("y")
    top_state = plot.capture_axis_settings("x2")

    dialog = plot.open_plot_appearance_dialog()
    dialog.swap_axes.click()
    wait_for(lambda: not plot.worker.running)
    assert plot.capture_axis_settings("y2") == top_state
    bottom = plot.capture_axis_settings("x")
    assert bottom.filtered_auto and bottom.visible_only
    assert bottom.editor.lock == "span" and bottom.editor.held == left_state.editor.held
    assert bottom.limits[1] - bottom.limits[0] == pytest.approx(left_state.limits[1] - left_state.limits[0])
    assert not plot._axis_scale_log_mode("x2")
    dialog.accept()
    assert plot.set_plot_axes_swapped(False)
    wait_for(lambda: not plot.worker.running)
    assert plot.capture_axis_settings("x2") == top_state
    assert plot.capture_axis_settings("y").filtered_auto


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_swap_moves_a_lone_secondary_scale_to_its_new_view(mixed_plot):
    _main, plot, _runs = mixed_plot
    dialog = plot.open_plot_appearance_dialog()
    dialog.x_axis.setCurrentText("Top")
    dialog.accept()
    assert plot.right_vb is None
    plot.top_vb.setXRange(11, 19, padding=0)
    plot.vb.setYRange(-4, -2, padding=0)
    plot.set_plot_axes_swapped(True)
    wait_for(lambda: not plot.worker.running)
    assert plot.right_vb.viewRange()[1] == [11, 19]
    assert plot.vb.viewRange()[0] == [-4, -2]
    plot.set_plot_axes_swapped(False)
    wait_for(lambda: not plot.worker.running)
    assert plot.top_vb.viewRange()[0] == [11, 19]
    assert plot.vb.viewRange()[1] == [-4, -2]


@pytest.mark.parametrize("navigate", [False, True])
def test_cancel_restores_a_chain_of_linked_ranges(merged_plots, qapplication, navigate):
    _main, (first, second, third), _x, _y = merged_plots
    for plot in (first, second, third):
        plot.vb.setXRange(1, 5, padding=0)
    for follower, target in ((second, third), (first, second)):
        follower.open_axis_scale_dialog("x")
        combo = follower._axis_scale_controls["x"].linkCombo
        combo.setCurrentIndex(combo.findData(ref(target.vb)))
        follower._plot_appearance_dialog.accept()
        assert follower.vb.linkedView(0) is target.vb
    first.open_axis_scale_dialog("x")
    _enter(first._axis_scale_controls["x"].rangeEntry.fields["max"], 17)
    assert third.vb.viewRange()[0] == [1, 17]
    if navigate:
        third.vb.setXRange(3, 7, padding=0)
    first._plot_appearance_dialog.reject()
    qapplication.processEvents()
    for plot in (first, second, third):
        assert plot.vb.viewRange()[0] == ([3, 7] if navigate else [1, 5])


@pytest.mark.parametrize("dialog_plot", ["line"], indirect=True)
@pytest.mark.parametrize("link", ["existing", "new", "paused", "later-navigation"])
def test_cancel_reverts_only_previewed_linked_ranges(dialog_plot, link):
    main, target, app, guids = dialog_plot
    main.openPlot(guid=guids[1])
    wait_for(lambda: len(main.windows) == 2 and not main.windows[-1].worker.running)
    plot = main.windows[-1]
    for window in (plot, target):
        window.vb.setXRange(1, 3, padding=0)
    plot.open_axis_scale_dialog("x")
    controls = plot._axis_scale_controls["x"]
    combo = controls.linkCombo
    combo.setCurrentIndex(combo.findData(ref(target.vb)))
    assert plot.vb.linkedView(0) is target.vb
    dialog = plot._plot_appearance_dialog
    if link != "new":
        dialog.accept()
        if link == "paused":
            assert target.set_plot_axes_swapped(True)
            wait_for(lambda: not target.worker.running)
            assert "Paused" in combo.currentText()
        plot.open_axis_scale_dialog("x")
    app.processEvents()
    before = tuple(plot.vb.viewRange()[0])
    _enter(controls.rangeEntry.fields["max"], 5)
    _enter(controls.rangeEntry.fields["max"], 6)
    assert plot.vb.viewRange()[0][1] == 6
    if link == "paused":
        target.vb.setYRange(-1, 2, padding=0)
    else:
        assert tuple(target.vb.viewRange()[0]) != (1, 3)
    if link == "later-navigation":
        target.vb.setXRange(2, 4, padding=0)
    target.vb.setYRange(7, 9, padding=0)
    dialog.reject()
    app.processEvents()
    assert target.vb.viewRange()[1] == [7, 9]
    if link == "paused":
        assert "Paused" in combo.currentText() and plot.vb.linkedView(0) is None
    else:
        assert target.vb.viewRange()[0] == ([2, 4] if link == "later-navigation" else [1, 3])
        assert plot.vb.linkedView(0) is (None if link == "new" else target.vb)
    if link != "later-navigation":
        assert plot.vb.viewRange()[0] == pytest.approx(before)


@pytest.mark.parametrize("dialog_plot", ["line"], indirect=True)
@pytest.mark.parametrize("change_first", ["leader", "follower", "before-link", "inactive", "cancel"])
def test_link_pauses_between_linear_and_logarithmic_scales(dialog_plot, change_first):
    main, leader, app, guids = dialog_plot
    main.openPlot(guid=guids[1])
    wait_for(lambda: len(main.windows) == 2 and not main.windows[-1].worker.running)
    follower = main.windows[-1]

    def editor(plot, axis="x"):
        plot.open_axis_scale_dialog(axis)
        app.processEvents()
        dialog = next(w for w in app.topLevelWidgets() if isinstance(w, qtw.QDialog)
                      and w.isVisible() and w.findChild(qtw.QCheckBox, "axisScaleLogCheck"))
        log = next(c for c in dialog.findChildren(qtw.QCheckBox, "axisScaleLogCheck") if c.isVisible())
        combo = next(c for c in dialog.findChildren(qtw.QComboBox)
                     if c.isVisible() and c.accessibleName() == "Link range to")
        return dialog, log, combo

    def toggle(plot):
        dialog, log, _ = editor(plot)
        log.click()
        dialog.accept()
        app.processEvents()

    def move_follower(side):
        dialog = follower.open_plot_appearance_dialog()
        dialog.x_axis.setCurrentText(side)
        dialog.accept()
        app.processEvents()
        assert follower.uses_axis("x" if side == "Bottom" else "x2")

    if change_first in ("before-link", "cancel"):
        toggle(leader)
    if change_first == "cancel":
        draft = leader.open_plot_appearance_dialog()
        draft.x_axis.setCurrentText("Top")
        _, top_log, _ = editor(leader, "x2")
        top_log.click()
        assert top_log.isChecked()
        draft.reject()
        app.processEvents()
        assert leader.capture_axis_settings("x").log
        assert leader.vb.state["logMode"][0] and not leader.top_vb.state["logMode"][0]
    dialog, _, combo = editor(follower)
    combo.setCurrentIndex(combo.findData(ref(leader.vb)))
    dialog.accept()
    if change_first not in ("before-link", "cancel"):
        assert follower.vb.linkedView(0) is leader.vb
        if change_first == "inactive":
            move_follower("Top")
        toggle(follower if change_first == "follower" else leader)
        if change_first == "inactive":
            move_follower("Bottom")
    assert follower.vb.linkedView(0) is None
    assert "Paused" in combo.currentText()
    before = tuple(follower.vb.viewRange()[0])
    leader.vb.setXRange(0.1, 0.4, padding=0)
    assert tuple(follower.vb.viewRange()[0]) == before
    toggle(leader if change_first == "follower" else follower)
    assert follower.vb.linkedView(0) is leader.vb
    assert "Paused" not in combo.currentText()


@pytest.mark.parametrize("merged_plots", [[1, 2, 3, 4]], indirect=True)
def test_unlink_after_last_trace_moves_off_the_linked_axis(merged_plots, qapplication):
    _main, (leader, follower, *_others), _x, _y = merged_plots

    def edit_link():
        dialog = follower.open_plot_appearance_dialog()
        follower.open_axis_scale_dialog("x")
        qapplication.processEvents()
        combo = next(c for c in dialog.findChildren(qtw.QComboBox)
                     if c.isVisible() and c.accessibleName() == "Link range to")
        return dialog, combo

    dialog, combo = edit_link()
    combo.setCurrentIndex(combo.findData(ref(leader.vb)))
    dialog.accept()
    assert follower.vb.linkedView(0) is leader.vb
    draft = leader.open_plot_appearance_dialog()
    draft.x_axis.setCurrentText("Top")
    draft.accept()
    assert not leader.uses_axis("x")
    dialog, combo = edit_link()
    assert combo.currentData() == ref(leader.vb)
    combo.setCurrentIndex(combo.findText("None"))
    dialog.accept()
    assert follower.vb.linkedView(0) is None
    dialog, combo = edit_link()
    assert combo.findData(ref(leader.vb)) == -1
    dialog.reject()


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_range_link_tracks_both_plots_through_swaps(mixed_plot):
    main, target, runs = mixed_plot
    _drop(target, runs["other_line"])
    _added(target, runs["other_line"])
    main.openPlot(guid=runs["third_line"].guid)
    wait_for(lambda: main.windows[-1].ds.guid == runs["third_line"].guid and not main.windows[-1].worker.running)
    source = main.windows[-1]
    source.open_axis_scale_dialog("x")
    x = source._axis_scale_controls["x"].linkCombo
    y = source._axis_scale_controls["y"].linkCombo
    x.setCurrentIndex(x.findData(ref(target.top_vb)))
    assert source.vb.linkedView(0) is target.top_vb
    source._plot_appearance_dialog.accept()

    def swap(plot, checked):
        assert plot.set_plot_axes_swapped(checked)
        wait_for(lambda: not plot.worker.running)

    swap(source, True)
    assert source.vb.linkedView(0) is source.vb.linkedView(1) is None
    assert "Paused" in y.currentText() and target.windowTitle() in y.currentText()
    paused_range = tuple(source.vb.viewRange()[1])
    target.top_vb.setXRange(20, 30, padding=0)
    assert tuple(source.vb.viewRange()[1]) == paused_range
    swap(target, True)
    assert source.vb.linkedView(1) is target.right_vb
    linked_range = tuple(source.vb.viewRange()[1])
    target.right_vb.setYRange(50, 70, padding=0)
    assert tuple(source.vb.viewRange()[1]) != linked_range
    swap(source, False)
    assert source.vb.linkedView(0) is None and "Paused" in x.currentText()
    swap(target, False)
    assert source.vb.linkedView(0) is target.top_vb
    swap(target, True)
    assert "Paused" in x.currentText()
    source.open_axis_scale_dialog("x")
    x.setCurrentIndex(0)
    source._plot_appearance_dialog.reject()
    assert "Paused" in x.currentText()
    x.setCurrentIndex(0)
    swap(target, False)
    assert source.vb.linkedView(0) is None and x.currentText() == "None"
    x.setCurrentIndex(x.findData(ref(target.top_vb)))
    swap(target, True)
    target.close()
    assert source.vb.linkedView(0) is None and x.currentText() == "None"


def test_link_targets_include_primary_and_secondary_plot_quantities(mixed_plot, qapplication):
    _main, target, runs = mixed_plot
    _drop(target, runs["other_line"])
    _added(target, runs["other_line"])
    source = AxisLimitWindow()
    source.plot.plot([1, 2, 3], [2, 4, 6])
    source.resize(800, 600)
    source.show()
    try:
        qapplication.processEvents()
        for axis, secondary, side, quantity in (
            ("x", "x2", "Top", "u (K)"),
            ("y", "y2", "Right", "w (Hz)"),
        ):
            source.open_axis_scale_dialog(axis)
            combo = source._axis_scale_controls[axis].linkCombo
            assert combo.findData(ref(target.vb)) > 0
            target_view = target._axis_scale_viewbox(secondary)
            index = combo.findData(ref(target_view))
            assert index > 0
            assert combo.itemText(index) == f"{target.windowTitle()} — {side}: {quantity}"
            combo.setCurrentIndex(index)
            number = source._axis_scale_axis_number(axis)
            assert source.vb.linkedView(number) is target_view
            target.open_axis_scale_dialog(secondary)
            tabs = target._axis_scale_tabs
            selected = tabs.currentIndex()
            assert tabs.tabData(selected) == secondary
            assert tabs.tabText(selected) == side
            assert target._axis_scale_quantity.text() == quantity
            direction = "horizontal" if axis == "x" else "vertical"
            assert f"{side} {direction} axis" in tabs.tabToolTip(selected)
            assert quantity in tabs.tabToolTip(selected)
            assert quantity in tabs.accessibleTabName(selected)
            source._sync_axis_scale_controls(axis)
            assert combo.currentData()() is target_view
            combo.setCurrentIndex(0)
            assert source.vb.linkedView(number) is None
    finally:
        source._axis_scale_dialog.close()
        source.close()
        source.deleteLater()
        qtw.QApplication.processEvents()


@pytest.mark.parametrize("dialog_plot", ["line"], indirect=True)
@pytest.mark.parametrize(("axis", "linked", "retain"), [
    pytest.param("x", True, False, id="linked-target-retires"),
    pytest.param("y", True, True, id="target-retained-as-overlay"),
    pytest.param("x", False, False, id="unselected-target-retires"),
])
def test_closed_target_leaves_axis_independent_and_updates_open_chooser(
    dialog_plot, axis, linked, retain,
):
    main, receiver, app, guids = dialog_plot
    main.openPlot(guid=guids[1])
    wait_for(lambda: len(main.windows) == 2)
    target = main.windows[-1]
    wait_for(lambda: hasattr(target, "axis_data") and not target.worker.running)
    if retain:
        assert main.add_trace_to_plot(
            receiver, target._dataset_key, target.param.name, param=target.param,
        )
        wait_for(lambda: len(receiver.lines) == 2)
    receiver.open_axis_scale_dialog(axis)
    controls = receiver._axis_scale_controls[axis]
    combo = controls.linkCombo
    index = combo.findData(ref(target.vb))
    assert index > 0
    label = combo.itemText(index)
    dimension = receiver._axis_scale_axis_number(axis)
    if linked:
        combo.setCurrentIndex(index)
        assert receiver.vb.linkedView(dimension) is target.vb
    controls.minText.setText("-20.25")  # An uncommitted edit in the open dialogue.
    target.close()
    assert target not in main.windows
    assert receiver._axis_scale_dialog.isVisible()
    assert combo.currentText() == "None"
    assert combo.findText(label) == -1
    assert receiver.vb.linkedView(dimension) is None
    assert controls.minText.text() == "-20.25"
    if retain:
        assert not sip.isdeleted(target) and target.source_lifetime.consumer_count == 1
    else:
        def retired():
            app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            return sip.isdeleted(target)

        wait_for(retired)
