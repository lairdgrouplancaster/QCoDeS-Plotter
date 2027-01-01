"""Mix real QCoDeS line and heatmap datasets without altering their source DB."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from PyQt6 import QtCore, QtGui, QtTest, sip
from PyQt6 import QtWidgets as qtw
from pyqtgraph.exporters import CSVExporter

from qplot.windows._plot_data_viewbox import coordinate_viewbox
from tests.support.windows.differentiation_integration import (
    apply_operations,
    held_load,
    operation_option,
)
from tests.support.windows.heatmap_layer_integration import (
    _wait_for,
)
from tests.support.windows.mixed_plot_drops import (
    _added as _added,
)
from tests.support.windows.mixed_plot_drops import (
    _axis_warning_item as _axis_warning_item,
)
from tests.support.windows.mixed_plot_drops import (
    _data_identities as _data_identities,
)
from tests.support.windows.mixed_plot_drops import (
    _drop as _drop,
)
from tests.support.windows.mixed_plot_drops import (
    mixed_plot as mixed_plot,
)


def _commit_removal(dialog):
    # Removal is previewed until OK. Reopen only when this test continues
    # inspecting a replacement owner's controls.
    owner = dialog.owner
    dialog.remove_item_button.click()
    dialog.accept()
    replacement = owner.drop_target()
    if replacement is not None and replacement is not owner:
        replacement.open_plot_appearance_dialog()


def _view_menu(plot):
    return next(action.menu() for action in plot.menuBar().actions() if action.text() == "&View")


def test_view_menu_starts_with_the_available_plot_settings_pages(mixed_plot):
    _main, plot, _runs = mixed_plot
    view = _view_menu(plot)
    actions = [action for action in view.actions() if action.isVisible()]
    destinations = [("Plot settings…", "Datasets"), ("Axis scales…", "Axis scales")]
    if plot.operation_kind == "plot2d":
        destinations.append(("Colour scale…", "Colour scale"))
    assert [action.text().replace("&", "") for action in actions[:len(destinations)]] == [
        label for label, _page in destinations
    ]

    for action, (_label, page) in zip(actions[:len(destinations)], destinations, strict=True):
        action.trigger()
        dialog = plot._plot_appearance_dialog
        assert dialog.isVisible()
        assert dialog.pages.tabText(dialog.pages.currentIndex()) == page
        dialog.accept()


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_colour_scale_menus_follow_the_last_heatmap(mixed_plot):
    _main, plot, runs = mixed_plot
    view = _view_menu(plot)

    def check_colour_scale(available):
        for menu in (view, plot.vbMenu):
            entries = [action for action in menu.actions() if action.isVisible()
                       and action.text().replace("&", "") == "Colour scale…"]
            assert len(entries) == int(available)
            if available:
                assert entries[0].isEnabled()
        if available:
            visible = [action.text().replace("&", "") for action in view.actions() if action.isVisible()]
            assert visible[:3] == ["Plot settings…", "Axis scales…", "Colour scale…"]

    check_colour_scale(False)
    _drop(plot, runs["heatmap"])
    layer = _added(plot, runs["heatmap"])
    mesh = layer.heatmap_mesh
    assert mesh.receivers(mesh.sigLevelsChanged) == 1
    check_colour_scale(True)

    # Hiding a dataset keeps its settings available. Removing it in the
    # modeless editor previews the change immediately, and Cancel restores it.
    dialog = plot.open_plot_appearance_dialog()
    key = layer.trace_key
    assert dialog.select_heatmap(key)
    dialog.heatmap_controls.visible.setChecked(False)
    check_colour_scale(True)
    dialog.remove_item_button.click()
    check_colour_scale(False)
    dialog.reject()
    check_colour_scale(True)
    assert mesh.receivers(mesh.sigLevelsChanged) == 1

    plot.open_plot_appearance_dialog()
    assert dialog.select_heatmap(key)
    _commit_removal(dialog)
    check_colour_scale(False)
    assert mesh.receivers(mesh.sigLevelsChanged) == 0
    assert not plot.bar.img_list
    _drop(plot, runs["heatmap"])
    replacement = _added(plot, runs["heatmap"])
    assert [reference() for reference in plot.bar.img_list] == replacement.render_items()
    check_colour_scale(True)
    plot._context_menu_action("Colour scale…").trigger()
    assert dialog.isVisible()
    assert dialog.pages.tabText(dialog.pages.currentIndex()) == "Colour scale"
    dialog.accept()


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
@pytest.mark.parametrize("after_binding", [False, True])
def test_final_heatmap_detaches_even_if_empty_binding_fails(mixed_plot, monkeypatch, after_binding):
    main, plot, runs = mixed_plot
    _drop(plot, runs["heatmap"])
    layer = _added(plot, runs["heatmap"])
    mesh = layer.heatmap_mesh
    bar = plot.bar
    bind = bar.setImageItem

    def reject_empty(items):
        if items or after_binding:
            bind(items)
        if not items:
            raise RuntimeError("Cannot bind an empty colour bar")

    monkeypatch.setattr(bar, "setImageItem", reject_empty)
    assert plot.remove_heatmap(trace_key=layer.trace_key)
    assert not bar.isVisible()
    assert mesh.receivers(mesh.sigLevelsChanged) == 0
    _drop(plot, runs["heatmap"])
    replacement = _added(plot, runs["heatmap"]).heatmap_mesh
    assert replacement.receivers(replacement.sigLevelsChanged) == 1
    assert plot.close()
    assert plot not in main.windows
    assert replacement.receivers(replacement.sigLevelsChanged) == 0


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_closing_plot_releases_heatmap_even_when_renderer_removal_fails(mixed_plot, monkeypatch):
    main, plot, runs = mixed_plot
    _drop(plot, runs["heatmap"])
    layer = _added(plot, runs["heatmap"])
    dataset = main.dataset_holder[layer.trace_key.dataset_key]
    assert dataset.users == 1
    image, mesh = layer.render_items()
    owner = coordinate_viewbox(image.getViewBox())
    remove = owner.removeItem
    failed = []

    def interrupt(item):
        if item is image and not failed:
            failed.append(item)
            raise RuntimeError("Cannot remove image")
        remove(item)

    monkeypatch.setattr(owner, "removeItem", interrupt)
    assert plot.close()
    assert failed == [image]
    assert plot not in main.windows
    assert dataset.users == 0
    assert not image.isVisible()
    assert mesh.receivers(mesh.sigLevelsChanged) == 0
    assert mesh not in owner.addedItems
    _wait_for(lambda: sip.isdeleted(plot))


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_close_releases_other_layers_if_rebinding_a_survivor_fails(mixed_plot, monkeypatch):
    main, plot, runs = mixed_plot
    # The second measurement uses a different colour unit.
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    meshes = []
    for name in ("heatmap", "other_heatmap"):
        _drop(plot, runs[name])
        meshes.append(_added(plot, runs[name]).heatmap_mesh)
    bind = plot.bar.setImageItem
    failures = []

    def reject_survivor(items):
        if items:
            failures.append(True)
            raise RuntimeError("Could not redraw the surviving layer")
        bind(items)

    monkeypatch.setattr(plot.bar, "setImageItem", reject_survivor)
    assert plot.close()
    assert failures
    assert plot not in main.windows
    assert all(mesh.receivers(mesh.sigLevelsChanged) == 0 for mesh in meshes)


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_colour_scale_stays_hidden_after_failed_heatmap_add(mixed_plot, monkeypatch):
    main, plot, runs = mixed_plot
    _drop(plot, runs["heatmap"])
    layer = _added(plot, runs["heatmap"])
    assert plot.remove_heatmap(trace_key=layer.trace_key)
    action = plot.colorbar_scale_action
    assert not action.isVisible()

    bind = plot.bar.setImageItem
    rejected = []

    def fail_after_adding_layer(items):
        # The menu and both renderers have already been installed. Keep a
        # reference to the failed layer to observe its signal connections.
        bind(items)
        if items:
            rejected.append(next(iter(plot.heatmaps.values())))
            raise RuntimeError("Could not finish adding the heatmap")

    errors = []
    monkeypatch.setattr(main, "show_error", lambda *args: errors.append(args))
    monkeypatch.setattr(plot.bar, "setImageItem", fail_after_adding_layer)
    _drop(plot, runs["heatmap"])
    _wait_for(lambda: errors)
    assert errors[0][-1] == "Could not finish adding the heatmap"
    assert not plot.heatmaps
    assert not action.isVisible()
    assert not plot.bar.isVisible()
    assert not plot.bar.img_list
    failed, = rejected
    mesh = failed.heatmap_mesh
    assert mesh.receivers(mesh.sigLevelsChanged) == 0


def test_snap_defaults_and_heatmap_trace_readout(mixed_plot):
    _main, target, runs = mixed_plot
    assert target.snap_to_trace_action.isChecked()
    assert target.snap_to_trace_action in _view_menu(target).actions()
    target.resize(max(1200, target.toolbarCo_ord.sizeHint().width() + 64), 700)
    target.show()
    qtw.QApplication.processEvents()
    if target.operation_kind == "plot2d":
        # A heatmap alone keeps its pixel readout even with snapping selected.
        owner = target._primary_heatmap_viewbox()
        point = owner.mapViewToScene(QtCore.QPointF(1, 10))
        target.mouseMoved(point)
        assert target.pos_labels["index"].text().replace(" ", "") == "[1,0]"
        assert float(target.pos_labels["z"].text()) == 11
        _drop(target, runs["line"])
        line = _added(target, runs["line"])
    else:
        line = target.line
    owner = line.getViewBox()
    point = owner.mapViewToScene(QtCore.QPointF(1, 1))
    target.mouseMoved(point)
    assert target.pos_labels["index"].text().replace(" ", "") == "[1]"
    assert float(target.pos_labels["x"].text()) == 1
    assert float(target.pos_labels["y"].text()) == 1
    assert target.snap_marker.isVisible()
    qtw.QApplication.processEvents()
    field = target.pos_labels["y"]
    assert field.parentWidget().width() > field.geometry().right()
    if target.operation_kind == "plot2d":
        assert not target.hover_pixel_outline.isVisible()
        assert target.pos_labels["z"].isHidden()
        target.snap_to_trace_action.setChecked(False)
        point = target._primary_heatmap_viewbox().mapViewToScene(QtCore.QPointF(1, 10))
        target.mouseMoved(point)
        assert not target.pos_labels["z"].isHidden()
        assert float(target.pos_labels["z"].text()) == 11


def test_colour_handles_follow_strip_hover_and_stay_visible_during_drag(mixed_plot, qapplication):
    _main, plot, runs = mixed_plot
    if plot.operation_kind == "plot1d":
        _drop(plot, runs["heatmap"])
        _added(plot, runs["heatmap"])
    plot.resize(850, 600)
    plot.show()
    qapplication.processEvents()
    bar = plot.bar
    viewport = plot.widget.viewport()
    button = QtCore.Qt.MouseButton
    lines = bar.region.lines

    def strip_point(y):
        return plot.widget.mapFromScene(bar.getViewBox().mapViewToScene(QtCore.QPointF(0.5, y)))

    def move(point, buttons=button.NoButton):
        event = QtGui.QMouseEvent(
            QtCore.QEvent.Type.MouseMove, QtCore.QPointF(point),
            QtCore.QPointF(viewport.mapToGlobal(point)), button.NoButton, buttons,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )
        qapplication.sendEvent(viewport, event)

    def handle_alphas():
        return [line.currentPen.color().alpha() for line in lines]

    outside = strip_point(128) + QtCore.QPoint(35, 0)
    move(outside)
    assert handle_alphas() == [0, 0]
    for y in (24, 128, 232):
        move(strip_point(y))
        assert handle_alphas() == [255, 255]
    move(outside)
    assert handle_alphas() == [0, 0]

    start = strip_point(lines[1].value())
    end = start + QtCore.QPoint(-45, -25)
    QtTest.QTest.qWait(30)  # Let pyqtgraph pick the handle for the next drag.
    move(start)
    original_limits = bar.levels()
    QtTest.QTest.mousePress(viewport, button.LeftButton, pos=start)
    QtTest.QTest.qWait(30)
    move(end, button.LeftButton)
    assert handle_alphas() == [255, 255]
    QtTest.QTest.mouseRelease(viewport, button.LeftButton, pos=end)
    assert handle_alphas() == [0, 0]
    assert bar.levels()[0] == pytest.approx(original_limits[0], abs=bar.rounding)
    assert bar.levels()[1] > original_limits[1] + bar.rounding
    centre = strip_point(128)
    move(centre)
    QtTest.QTest.mouseClick(viewport, button.LeftButton, pos=centre)
    assert handle_alphas() == [255, 255]
    qapplication.sendEvent(viewport, QtCore.QEvent(QtCore.QEvent.Type.Leave))
    assert handle_alphas() == [0, 0]


def test_double_click_selects_highlighted_trace_over_heatmap(mixed_plot, qapplication):
    _main, plot, runs = mixed_plot
    overlay = runs["heatmap" if plot.operation_kind == "plot1d" else "line"]
    _drop(plot, overlay)
    _added(plot, overlay)
    trace_key, line = next(iter(plot.lines.items()))
    heatmap_key = next(iter(plot.heatmaps))
    line.setData([0, 1, 2], [10, 15, 20])
    plot.show()
    plot.plot.setRange(xRange=(0, 2), yRange=(5, 25), padding=0)
    qapplication.processEvents()
    viewport = plot.widget.viewport()
    for y, expected in ((15, ("trace", trace_key)), (10, ("heatmap", heatmap_key))):
        scene_pos = line.getViewBox().mapViewToScene(QtCore.QPointF(1, y))
        pos = plot.widget.mapFromScene(scene_pos)
        QtTest.QTest.mouseMove(viewport, pos)
        plot.mouseMoved(plot.widget.mapToScene(pos))
        if expected[0] == "trace":
            assert plot._hover_highlight.active_item is line
        button = QtCore.Qt.MouseButton.LeftButton
        QtTest.QTest.mouseClick(viewport, button, pos=pos)
        QtTest.QTest.mouseDClick(viewport, button, pos=pos)
        QtTest.QTest.mouseRelease(viewport, button, pos=pos)
        dialog = plot._plot_appearance_dialog
        assert dialog.isVisible()
        assert dialog._selected_entries() == [expected]
        dialog.accept()


def _assert_scene_data_order(target):
    """Check Qt's drawing order, including graphics parents on spare axes."""
    scene_items = target.plot.scene().items()
    positions = []
    for kind, key in target.plot_item_order:
        items = ([target.lines[key]] if kind == "trace" else
                 target._heatmap_render_items(target.heatmaps[key]))
        positions.append([scene_items.index(item) for item in items])
    assert all(max(front) < min(back) for front, back in zip(positions, positions[1:], strict=False))


def _add_ordering_data(target, runs):
    names = ["heatmap" if target.operation_kind == "plot1d" else "line", "other_line", "other_heatmap"]
    for name in names:
        previous = target.plot_item_order
        _drop(target, runs[name])
        renderer = _added(target, runs[name])
        kind = "trace" if len(runs[name].axes) == 1 else "heatmap"
        assert target.plot_item_order == ((kind, renderer.from_win._trace_key), *previous)
        _assert_scene_data_order(target)


@pytest.mark.parametrize("name", ["other_line", "other_heatmap"])
def test_external_removal_during_removal_preview(mixed_plot, monkeypatch, name):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _drop(target, runs[name])
    _added(target, runs[name])
    entry = target.plot_item_order[0]
    dialog = target.open_plot_appearance_dialog()
    dialog.table.selectRow(0)
    dialog.remove_item_button.click()
    assert dialog.table.rowCount() == 1
    assert entry in target.plot_item_order
    # The source can disappear independently while settings are open.
    target.detach_secondary_sources(lambda key: key == entry[1].dataset_key)
    assert entry not in target.plot_item_order
    assert dialog.table.rowCount() == 1
    dialog.accept()
    assert not dialog.isVisible()


def test_close_with_a_pending_heatmap_removal(mixed_plot, monkeypatch):
    window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _drop(target, runs["other_heatmap"])
    _added(target, runs["other_heatmap"])
    dialog = target.open_plot_appearance_dialog()
    dialog.table.selectRow(0)
    dialog.remove_item_button.click()
    assert dialog.table.rowCount() == 1
    assert target.close()
    assert target not in window.windows


@pytest.mark.parametrize("reorder", [False, True])
def test_cancel_preserves_registry_priority_and_drawing_order(mixed_plot, monkeypatch, reorder):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _add_ordering_data(target, runs)
    order = target.plot_item_order
    lines, heatmaps = tuple(target.lines), tuple(target.heatmaps)
    dialog = target.open_plot_appearance_dialog()
    if reorder:
        target.set_plot_item_order(order[1:] + order[:1])
    dialog.reject()
    assert target.plot_item_order == order
    assert tuple(target.lines) == lines
    assert tuple(target.heatmaps) == heatmaps
    _assert_scene_data_order(target)


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_cancel_restores_colour_fit_after_changing_reference(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _add_ordering_data(target, runs)
    first, second = target.heatmaps.values()
    operation_option(second.from_win, "Subtract Row Mean").input.click()
    assert apply_operations(second.from_win)[1:] == ([True], [])
    target.scaleColorbar()
    levels = target.bar.levels()
    assert levels[0] < 0 and levels[1] > 10
    dialog = target.open_plot_appearance_dialog()
    order = target.plot_item_order
    target.set_plot_item_order((*order[:2], order[3], order[2]))
    assert first.compatibility_error is not None
    dialog.reject()
    assert first.compatibility_error is None
    assert target.bar.levels() == pytest.approx(levels)


def test_new_data_is_on_top_before_dialog_opens_and_after_removal(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _add_ordering_data(target, runs)
    order = target.plot_item_order
    assert isinstance(order, tuple)
    with pytest.raises(ValueError, match="exactly once"):
        target.set_plot_item_order([order[0], *order[:-1]])
    assert target.plot_item_order == order
    _assert_scene_data_order(target)
    # Duplicate drops must preserve the user's order.
    _drop(target, runs["other_line"])
    assert target.plot_item_order == order
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    assert tuple(dialog._row_entry(row) for row in range(4)) == order
    dialog.accept()
    key = order[0][1]
    removed_items = target._heatmap_render_items(target.heatmaps[key])
    assert target.remove_heatmap(trace_key=key)
    assert all(item not in target.plot.items and item.scene() is None for item in removed_items)
    assert ("heatmap", key) not in target.plot_item_order
    assert ("heatmap", key) not in target._plot_data_viewboxes
    _drop(target, runs["other_heatmap"])
    _added(target, runs["other_heatmap"])
    assert target.plot_item_order == order
    _assert_scene_data_order(target)


def test_dragging_shared_rows_changes_scene_order_across_axis_pairs(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _add_ordering_data(target, runs)
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    table = dialog.table
    qtw.QApplication.processEvents()
    # Exercise the table's internal drop handler, moving the oldest data first.
    original = target.plot_item_order
    mime = QtCore.QMimeData()
    mime.setData(table._reorder_mime_type, QtCore.QByteArray())
    accepted = []
    event = SimpleNamespace(
        source=lambda: table,
        mimeData=lambda: mime,
        position=lambda: QtCore.QPointF(table.visualRect(table.model().index(0, 0)).topLeft()),
        acceptProposedAction=lambda: accepted.append(True),
    )
    table._dragged_rows = [3]
    table.dropEvent(event)
    assert accepted == [True]
    assert target.plot_item_order == (original[3], *original[:3])
    _assert_scene_data_order(target)
    # Interleave data on the same axes around a dataset on independent axes.
    dialog._move_rows_to_position([2], 1)
    _assert_scene_data_order(target)
    edited = target.plot_item_order
    dialog._move_rows_to_position([0, 2], 4)
    assert target.plot_item_order == (edited[1], edited[3], edited[0], edited[2])
    _assert_scene_data_order(target)
    edited = target.plot_item_order
    for key, line in target.lines.items():
        style = target.trace_style(key)
        old_width = style.line_width
        style.line_width = 4
        assert target.trace_style(key).line_width == old_width
        target.set_trace_style(key, style)
        style.line_width = 7
        assert target.trace_style(key).line_width == 4
        np.testing.assert_allclose(line.getViewBox().viewRange(),
                                   target.axis_pair_viewbox(style.x_axis, style.y_axis).viewRange())
    target.refresh_secondary_heatmaps()
    target.refresh_secondary_lines()
    _wait_for(lambda: all(not layer.from_win.worker.running for layer in target._secondary_lines()))
    assert target.plot_item_order == edited
    _assert_scene_data_order(target)
    dialog.accept()
    target.open_plot_appearance_dialog()
    assert tuple(dialog._row_entry(row) for row in range(4)) == edited
    _assert_scene_data_order(target)


def test_mixed_renderers_share_and_reuse_coordinate_views(mixed_plot):
    _window, target, runs = mixed_plot
    foreign = runs["heatmap" if target.operation_kind == "plot1d" else "line"]
    _drop(target, foreign)
    _added(target, foreign)
    trace, = target.lines
    heatmap, = target.heatmap_keys
    initial_order = target.plot_item_order
    views = {}
    for x, y in (("Top", "Left"), ("Bottom", "Right"), ("Top", "Right"),
                 ("Bottom", "Left"), ("Top", "Right")):
        target.set_trace_style(trace, replace(target.trace_style(trace), x_axis=x, y_axis=y))
        target.set_heatmap_style(heatmap, replace(target.heatmap_style(heatmap), x_axis=x, y_axis=y))
        owner = coordinate_viewbox(target.lines[trace].getViewBox())
        assert owner is coordinate_viewbox(target.heatmaps[heatmap].image.getViewBox())
        assert owner is views.setdefault((x, y), owner)
        assert target.plot_item_order == initial_order

    assert len(set(views.values())) == 4
    assert views["Bottom", "Left"] is target.vb
    assert views["Bottom", "Right"].linkedView(0) is target.vb
    assert views["Top", "Left"].linkedView(1) is target.vb
    assert views["Top", "Right"].linkedView(0) is views["Top", "Left"]
    assert views["Top", "Right"].linkedView(1) is views["Bottom", "Right"]


def test_rendered_overlap_follows_order_on_matching_and_spare_axes(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    foreign = runs["heatmap" if target.operation_kind == "plot1d" else "line"]
    _drop(target, foreign)
    added = _added(target, foreign)
    line = target.line if target.operation_kind == "plot1d" else added
    heatmap = added if target.operation_kind == "plot1d" else target
    line_key = next(key for key, item in target.lines.items() if item is line)
    style = target.trace_style(line_key)
    style.line_color = "#ff0000"
    style.line_width = 8
    target.set_trace_style(line_key, style)
    target.resize(1000, 700)
    target.show()
    qtw.QApplication.processEvents()
    # Deliberately overlap a red trace and an opaque green heatmap.
    line.setData([0, 1, 2], [15, 15, 15])
    heatmap.image.setLookupTable(np.tile(np.array([0, 255, 0, 255], dtype=np.uint8), (256, 1)))
    heatmap.image.setOpacity(1)
    target.vb.setRange(xRange=[0, 2], yRange=[5, 25], padding=0)

    def assert_pixel(trace_on_top):
        qtw.QApplication.processEvents()
        scene_point = target.vb.mapViewToScene(QtCore.QPointF(1, 15))
        point = target.widget.mapFromScene(scene_point)
        screenshot = target.widget.viewport().grab().toImage()
        ratio = screenshot.devicePixelRatio()
        pixel = QtCore.QPoint(round(point.x() * ratio), round(point.y() * ratio))
        assert screenshot.rect().contains(pixel)
        color = screenshot.pixelColor(pixel)
        if trace_on_top:
            assert color.red() > 220 and color.green() < 30, color.name()
        else:
            assert color.green() > 220 and color.red() < 30, color.name()

    assert_pixel(target.operation_kind == "plot2d")
    # Independent coordinate parents must still obey the same drawing order.
    style.x_axis, style.y_axis = "Top", "Right"
    target.set_trace_style(line_key, style)
    target.top_right_vb.setRange(xRange=[0, 2], yRange=[5, 25], padding=0)
    assert_pixel(target.operation_kind == "plot2d")
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    dialog._move_rows_to_position([1], 0)
    _assert_scene_data_order(target)
    assert_pixel(target.operation_kind == "plot1d")


@pytest.mark.parametrize("pending", [False, True])
def test_cross_dimension_drops_share_matching_axes_and_keep_samples(mixed_plot, monkeypatch, pending):
    window, target, runs = mixed_plot
    foreign = runs["heatmap" if target.operation_kind == "plot1d" else "line"]
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: pytest.fail(box.text()))
    _drop(target, foreign, pending=pending)
    layer = _added(target, foreign)
    if target.operation_kind == "plot1d":
        assert target._heatmap_axis_sides(layer) == ("Bottom", "Left")
        np.testing.assert_array_equal(layer.data_grid, [[10, 11, 12], [20, 21, 22]])
        np.testing.assert_array_equal(target.line.getData(), [[0, 1, 2], [0, 1, 2]])
        assert target.bar.isVisible()
        assert "z" in target.bar.axis.labelText
        assert "A" in target.bar.axis.labelText
        assert layer.image.zValue() > target.line.zValue()
        target.open_heatmap_appearance_dialog()
        assert target._plot_appearance_dialog.table.rowCount() == 2
        target.open_colorbar_scale_dialog()
        assert target.colorbar_scale_dialog.isVisible()
    else:
        style = target._trace_styles[layer.from_win._trace_key]
        assert (style.x_axis, style.y_axis) == ("Bottom", "Left")
        np.testing.assert_array_equal(layer.getData(), [[0, 1, 2], [0, 1, 2]])
        np.testing.assert_array_equal(target.dataGrid, [[10, 11, 12], [20, 21, 22]])
        assert layer.zValue() > target.image.zValue()
        target.open_trace_appearance_dialog()
        assert target._plot_appearance_dialog.table.rowCount() == 2
    # Both renderer types participate in automatic bounds on shared axes.
    bounds_items = [item for _view, items in target._axis_scale_bound_item_groups("y") for item in items]
    assert any(hasattr(item, "setPen") for item in bounds_items)
    assert any(hasattr(item, "setImage") for item in bounds_items)
    assert target._axis_scale_auto_limits("y")[1] >= 20
    count = len(target.lines) + len(target.heatmaps)
    _drop(target, foreign)
    assert len(target.lines) + len(target.heatmaps) == count
    source = layer.from_win
    assert not source.visible
    assert source.source_lifetime.consumer_count == 1
    source.refreshWindow(force=True)
    _wait_for(lambda: not source.worker.running)
    layer.refresh(source_ready=True)
    assert source.source_lifetime.consumer_count == 1
    target.set_plot_axes_swapped(True)
    _wait_for(lambda: not target.worker.running)
    layer.refresh(source_ready=True)
    if target.operation_kind == "plot1d":
        np.testing.assert_array_equal(layer.data_grid, [[10, 20], [11, 21], [12, 22]])
        assert target.remove_heatmap(trace_key=source._trace_key)
        assert not target.bar.isVisible()
    else:
        np.testing.assert_array_equal(layer.getData(), [[0, 1, 2], [0, 1, 2]])
        target.remove_line(layer.label, source._trace_key)
    assert source.source_lifetime.consumer_count == 0
    assert all(source._trace_key != key for key in target.lines)
    assert all(source._trace_key != key for key in target.heatmaps)
    assert window.dataset_holder[target._dataset_key].users >= 1


def test_mixed_drop_uses_spare_axes_and_asks_only_for_real_mismatches(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    if target.operation_kind == "plot1d":
        first = runs["other_heatmap"]
        second = runs["heatmap"]
    else:
        first = runs["other_line"]
        second = runs["third_line"]
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: pytest.fail(box.text()))
    _drop(target, first)
    layer = _added(target, first)
    if len(first.axes) == 2:
        assert target._heatmap_axis_sides(layer) == ("Top", "Right")
        assert "q" in target.bar.axis.labelText
    else:
        style = target._trace_styles[layer.from_win._trace_key]
        assert (style.x_axis, style.y_axis) == ("Top", "Right")
    dialogs = []
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box:
                        dialogs.append(box.text()) or qtw.QMessageBox.StandardButton.Cancel)
    before = (len(target.lines), len(target.heatmaps))
    _drop(target, second)
    _wait_for(lambda: bool(dialogs))
    assert (len(target.lines), len(target.heatmaps)) == before
    if len(second.axes) == 2:
        assert "colour scale units do not match" in dialogs[0]
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _drop(target, second)
    _added(target, second)


def test_mixed_plot_log_controls_follow_each_axis_renderer(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: pytest.fail(box.text()))
    if target.operation_kind == "plot1d":
        target._axis_scale_log_toggled("x", True)
        assert target.plot.getAxis("bottom").logMode
        _drop(target, runs["heatmap"])
        _added(target, runs["heatmap"])
        assert not target.plot.getAxis("bottom").logMode
        assert target.line.opts["logMode"] == [False, False]
        assert not target._axis_scale_log_is_supported("x")
        np.testing.assert_array_equal(target.line.getData(), [[0, 1, 2], [0, 1, 2]])
    else:
        _drop(target, runs["other_line"])
        line = _added(target, runs["other_line"])
        assert not target._axis_scale_log_is_supported("x")
        assert target._axis_scale_log_is_supported("x2")
        target._axis_scale_log_toggled("x2", True)
        assert target.plot.getAxis("top").logMode
        assert line.opts["logMode"] == [True, False]
        np.testing.assert_allclose(line.getData()[0], [np.nan, 0, np.log10(2)])


def test_one_appearance_dialog_switches_controls_and_keeps_edits(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: pytest.fail(box.text()))
    foreign = runs["heatmap" if target.operation_kind == "plot1d" else "line"]
    _drop(target, foreign)
    layer = _added(target, foreign)
    line = target.line if target.operation_kind == "plot1d" else layer
    line_key = next(key for key, value in target.lines.items() if value is line)
    heatmap = layer if target.operation_kind == "plot1d" else target
    heatmap_key = next(key for key, value in target.heatmaps.items() if value is heatmap)
    target.appearance_action.trigger()
    dialog = target._plot_appearance_dialog
    assert dialog.windowTitle() == f"{target.windowTitle()} — Plot settings"
    assert dialog is target._trace_appearance_dialog is target._heatmap_appearance_dialog
    assert dialog.table.rowCount() == 2
    assert not isinstance(dialog.heatmap_controls, qtw.QDialog)
    view = next(action.menu() for action in target.menuBar().actions()
                if action.text().replace("&", "") == "View")
    assert target.appearance_action in view.actions()
    assert target.appearance_action.text() == "Plot settings…"
    assert dialog.select_trace(line_key)
    assert dialog.controls_stack.currentWidget() is dialog.trace_controls_panel
    dialog.line_width.setValue(4.5)
    assert target._trace_styles[line_key].line_width == 4.5
    assert dialog.select_heatmap(heatmap_key)
    assert dialog.controls_stack.currentWidget() is dialog.heatmap_controls
    controls = dialog.heatmap_controls
    controls.opacity_slider.setValue(37)
    controls.visible.setChecked(False)
    controls.x_axis.setCurrentText("Top")
    controls.y_axis.setCurrentText("Right")
    assert target._heatmap_opacity(heatmap) == 0.37
    assert not target._heatmap_is_visible(heatmap)
    hidden_row = next(row for row in range(dialog.table.rowCount())
                      if dialog._row_entry(row) == ("heatmap", heatmap_key))
    hidden_name = dialog.table.item(hidden_row, dialog._COL_MEASUREMENT)
    assert hidden_name.font().strikeOut()
    assert "Hidden" in hidden_name.toolTip()
    assert "Hidden" in dialog.table.item(hidden_row, dialog._COL_PREVIEW).toolTip()
    assert hidden_name.flags() & QtCore.Qt.ItemFlag.ItemIsEnabled
    assert hidden_name.flags() & QtCore.Qt.ItemFlag.ItemIsSelectable
    assert target._heatmap_axis_sides(heatmap) == ("Top", "Right")
    assert target._trace_styles[line_key].line_width == 4.5
    target.open_trace_appearance_dialog(line_key)
    assert target._plot_appearance_dialog is dialog
    assert dialog.line_width.value() == 4.5
    target.open_heatmap_appearance_dialog(heatmap_key)
    assert target._plot_appearance_dialog is dialog
    assert controls.opacity.value() == 37
    assert not controls.visible.isChecked()
    assert controls.x_axis.currentText() == "Top"
    assert controls.y_axis.currentText() == "Right"
    dialog.swap_axes.setChecked(True)
    assert controls.swap_axes.isChecked()
    assert target.plot_axes_swapped()
    _wait_for(lambda: not target.worker.running)
    controls.swap_axes.setChecked(False)
    assert not dialog.swap_axes.isChecked()
    assert not target.plot_axes_swapped()
    _wait_for(lambda: not target.worker.running)
    target.refreshWindow(force=True)
    _wait_for(lambda: not target.worker.running)
    dialog.refresh_rows()
    assert dialog.controls_stack.currentWidget() is controls
    assert controls.opacity.value() == 37
    controls.visible.setChecked(True)
    assert not dialog.table.item(hidden_row, dialog._COL_MEASUREMENT).font().strikeOut()
    assert "Hidden" not in dialog.table.item(hidden_row, dialog._COL_MEASUREMENT).toolTip()
    dialog.accept()
    assert not dialog.isVisible()


def _assert_axis_mirrors(target, unused, opposite, bounds):
    axis = target.plot.getAxis(unused)
    other = target.plot.getAxis(opposite)
    assert axis.linkedView() is other.linkedView()
    assert not axis.style["showValues"]
    assert axis.labelText == "" and axis.labelUnits == ""
    number = 0 if unused in ("bottom", "top") else 1
    kwargs = {"xRange" if number == 0 else "yRange": bounds}
    other.linkedView().setRange(**kwargs, padding=0)
    np.testing.assert_allclose(axis.range, other.range)
    np.testing.assert_allclose(axis.range, bounds)


@pytest.mark.parametrize("kind", ["trace", "heatmap"])
def test_removing_dataset_releases_spare_axes_and_readding_assigns_them(mixed_plot, monkeypatch, kind):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    run = runs["other_line" if kind == "trace" else "other_heatmap"]
    _drop(target, run)
    renderer = _added(target, run)
    key = renderer.from_win._trace_key
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    assert target.plot.getAxis("top").linkedView() is target.top_vb
    assert target.plot.getAxis("right").linkedView() is target.right_vb
    target.top_vb.setXRange(100, 200, padding=0)
    target.right_vb.setYRange(300, 400, padding=0)
    row = next(row for row in range(dialog.table.rowCount()) if dialog._row_entry(row) == (kind, key))
    dialog.table.clearSelection()
    dialog.table.selectRow(row)
    _commit_removal(dialog)
    assert dialog.table.rowCount() == 1
    _assert_axis_mirrors(target, "top", "bottom", (2, 8))
    _assert_axis_mirrors(target, "right", "left", (3, 9))
    _drop(target, run)
    _added(target, run)
    assert target.plot.getAxis("top").linkedView() is target.top_vb
    assert target.plot.getAxis("right").linkedView() is target.right_vb
    assert target.plot.getAxis("top").style["showValues"]
    assert target.plot.getAxis("right").style["showValues"]
    target.top_vb.setXRange(100, 200, padding=0)
    target.right_vb.setYRange(300, 400, padding=0)
    np.testing.assert_allclose(target.plot.getAxis("top").range, (100, 200))
    np.testing.assert_allclose(target.plot.getAxis("right").range, (300, 400))
    assert target.plot.getAxis("bottom").linkedView() is target.vb
    assert target.plot.getAxis("left").linkedView() is target.vb


def test_removing_dataset_keeps_shared_axes_assigned(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    for name in ("other_line", "other_heatmap"):
        _drop(target, runs[name])
        _added(target, runs[name])
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    heatmap_key = next(key for key in target.heatmaps if getattr(key, "parameter_name", None) == "q")
    assert dialog.select_heatmap(heatmap_key)
    _commit_removal(dialog)
    assert target.plot.getAxis("top").linkedView() is target.top_vb
    assert target.plot.getAxis("right").linkedView() is target.right_vb
    assert target.plot.getAxis("top").style["showValues"]
    assert target.plot.getAxis("right").style["showValues"]


def test_source_removal_mirrors_unused_bottom_and_left_axes(mixed_plot, monkeypatch):
    window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _drop(target, runs["other_line"])
    _added(target, runs["other_line"])
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    row = next(row for row in range(dialog.table.rowCount()) if dialog.owner.is_primary(*dialog._row_entry(row)))
    dialog.table.clearSelection()
    dialog.table.selectRow(row)
    next_position = window.plot_tiling.next_position
    _commit_removal(dialog)
    replacement = next(plot for plot in window.windows if plot is not target and plot.isVisible())
    _wait_for(lambda: not replacement.worker.running)
    assert window.plot_tiling.next_position == next_position
    _assert_axis_mirrors(replacement, "bottom", "top", (100, 200))
    _assert_axis_mirrors(replacement, "left", "right", (300, 400))
    assert replacement.plot.getAxis("top").style["showValues"]
    assert replacement.plot.getAxis("right").style["showValues"]


def test_source_removal_restores_bottom_tick_numbers_for_remaining_traces(mixed_plot, monkeypatch):
    window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    for name in ("other_line", "third_line"):
        _drop(target, runs[name])
        _added(target, runs[name])
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    row = next(row for row in range(dialog.table.rowCount()) if dialog.owner.is_primary(*dialog._row_entry(row)))
    dialog.table.clearSelection()
    dialog.table.selectRow(row)
    _commit_removal(dialog)
    replacement = next(plot for plot in window.windows if plot is not target and plot.isVisible())
    _wait_for(lambda: not replacement.worker.running)
    assert replacement.operation_kind == "plot1d"
    assert len(replacement.lines) == 2
    for side in ("bottom", "left", "top", "right"):
        axis = replacement.plot.getAxis(side)
        assert axis.labelText != ""
        assert axis.style["showValues"], f"Assigned {side} axis must show tick numbers"
    # Clearing and then reassigning the lower axis must also restore numbers.
    dialog = replacement._plot_appearance_dialog
    bottom_key = next(key for key, style in replacement._trace_styles.items() if style.x_axis == "Bottom")
    assert dialog.select_trace(bottom_key)
    dialog.x_axis.setCurrentText("Top")
    assert not replacement.plot.getAxis("bottom").style["showValues"]
    dialog.x_axis.setCurrentText("Bottom")
    assert replacement.plot.getAxis("bottom").style["showValues"]


def test_appearance_axis_warnings_follow_assigned_axes(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: pytest.fail(box.text()))
    _drop(target, runs["other_line"])
    line = _added(target, runs["other_line"])
    key = line.from_win._trace_key
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    item = _axis_warning_item(dialog, "trace", key)
    assert item.icon().isNull()
    assert item.toolTip() == ""
    assert dialog.select_trace(key)
    dialog.x_axis.setCurrentText("Bottom")
    dialog.y_axis.setCurrentText("Left")
    item = _axis_warning_item(dialog, "trace", key)
    assert not item.icon().isNull()
    assert "Bottom axis:" in item.toolTip()
    assert "Left axis:" in item.toolTip()
    assert "u (K)" in item.toolTip() and "x (V)" in item.toolTip()
    assert "w (Hz)" in item.toolTip() and "y (A)" in item.toolTip()
    assert dialog.axis_warning.isVisible()
    assert dialog.axis_warning.text() == item.toolTip().removeprefix("Incompatible axes:\n")
    dialog.x_axis.setCurrentText("Top")
    dialog.y_axis.setCurrentText("Right")
    assert _axis_warning_item(dialog, "trace", key).icon().isNull()
    assert dialog.axis_warning.isHidden()


def test_appearance_warns_for_forced_axes_and_updates_after_reorder(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _drop(target, runs["other_line"])
    _added(target, runs["other_line"])
    _drop(target, runs["third_line"])
    line = _added(target, runs["third_line"])
    key = line.from_win._trace_key
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    item = _axis_warning_item(dialog, "trace", key)
    assert not item.icon().isNull()
    assert "t (m)" in item.toolTip() and "x (V)" in item.toolTip()
    # Warning priority follows the first trace. A shared axis names both units.
    if target.operation_kind == "plot1d":
        dialog._move_rows_to_position([0], 0)
        assert _axis_warning_item(dialog, "trace", key).icon().isNull()
        assert not _axis_warning_item(dialog, "trace", target.label).icon().isNull()
        axis = target.plot.getAxis("bottom")
        assert not axis.labelUnits
        assert axis.labelText.index("(m)") < axis.labelText.index("(V)")
        dialog._move_rows_to_position([0], dialog.table.rowCount())
        assert not _axis_warning_item(dialog, "trace", key).icon().isNull()
        assert _axis_warning_item(dialog, "trace", target.label).icon().isNull()
        assert not axis.labelUnits
        assert axis.labelText.index("(V)") < axis.labelText.index("(m)")


def test_appearance_warns_for_colorscale_even_on_spare_axes(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    if target.operation_kind == "plot1d":
        _drop(target, runs["heatmap"])
        _added(target, runs["heatmap"])
    _drop(target, runs["other_heatmap"])
    layer = _added(target, runs["other_heatmap"])
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    item = _axis_warning_item(dialog, "heatmap", layer.from_win._trace_key)
    assert not item.icon().isNull()
    assert "Colour scale:" in item.toolTip()
    assert "q (V)" in item.toolTip() and "z (A)" in item.toolTip()
    colour_label = target.bar.axis.label.toPlainText()
    assert "q (V)" in colour_label and "z (A)" in colour_label
    assert "Bottom axis:" not in item.toolTip()
    assert "Left axis:" not in item.toolTip()
    for row in range(dialog.table.rowCount()):
        kind, key = dialog._row_entry(row)
        if key != layer.from_win._trace_key:
            assert _axis_warning_item(dialog, kind, key).icon().isNull()


def test_approved_colour_units_survive_only_the_original_mismatch(mixed_plot, monkeypatch):
    _window, host, runs = mixed_plot
    warnings = []

    def approve(box):
        warnings.append(box.text())
        return qtw.QMessageBox.StandardButton.Ok

    monkeypatch.setattr(qtw.QMessageBox, "exec", approve)
    colour_source = host
    if host.operation_kind == "plot1d":
        _window.openPlot(guid=runs["heatmap"].guid)
        _wait_for(lambda: len(_window.windows) == 2 and _window.windows[-1].display_synchronized)
        _drop(host, runs["heatmap"])
        colour_source = _added(host, runs["heatmap"]).from_win
    _drop(host, runs["other_heatmap"])
    layer = _added(host, runs["other_heatmap"])
    assert len(warnings) == 1 and "colour scale units do not match" in warnings[0]
    assert host._heatmap_axis_sides(layer) == ("Top", "Right")
    assert (colour_source.display_param.unit, layer.from_win.display_param.unit) == ("A", "V")
    original_grid = layer.image.image.copy()
    differentiate = operation_option(colour_source, "dz/dx").input
    differentiate.click()
    assert apply_operations(colour_source)[1:] == ([True], [])
    assert colour_source.display_param.unit == "A/V"
    assert not layer.image.isVisible() and not layer.heatmap_mesh.isVisible()
    assert host._heatmap_axis_sides(layer) == ("Top", "Right")
    assert layer.from_win.source_lifetime.consumer_count == 1

    differentiate.click()
    assert apply_operations(colour_source)[1:] == ([True], [])
    assert colour_source.display_param.unit == "A" and layer.image.isVisible()
    np.testing.assert_array_equal(layer.image.image, original_grid)
    assert len(warnings) == 1


def test_shared_appearance_list_adds_removes_and_reorders_both_types(mixed_plot, monkeypatch):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    sources = []
    for name, kind in (("other_line", "trace"), ("other_heatmap", "heatmap")):
        run = runs[name]
        index = next(index for index in range(dialog.add_item_combo.count())
                     if (entry := dialog.add_item_combo.itemData(index)) is not None
                     and entry[0] == kind and entry[1].parameter_name == run.name)
        dialog.add_item_combo.setCurrentIndex(index)
        assert dialog.add_item_button.isEnabled()
        dialog.add_item_button.click()
        renderer = _added(target, run)
        sources.append((kind, renderer.from_win._trace_key, renderer.from_win))
        assert renderer.from_win.source_lifetime.consumer_count == 1
        assert dialog._selected_entries() == [(kind, renderer.from_win._trace_key)]
    assert dialog.table.rowCount() == 3
    assert all(dialog.table.item(row, dialog._COL_PREVIEW).icon().isNull() is False
               for row in range(3))
    # Move a heatmap above the traces, then verify actual renderer stacking
    # survives style edits and a refresh of its source.
    heatmap_key = sources[1][1]
    row = next(row for row in range(3) if dialog._row_entry(row) == ("heatmap", heatmap_key))
    dialog._move_rows_to_position([row], 0)
    image = target.heatmaps[heatmap_key].image
    assert image.zValue() > max(line.zValue() for line in target.lines.values())
    assert dialog.select_trace(sources[0][1])
    dialog.line_width.setValue(3)
    sources[1][2].refreshWindow(force=True)
    _wait_for(lambda: not sources[1][2].worker.running)
    assert image.zValue() > max(line.zValue() for line in target.lines.values())
    # The original dataset can be removed whenever other datasets remain.
    primary_row = next(row for row in range(3) if dialog.owner.is_primary(*dialog._row_entry(row)))
    dialog.table.clearSelection()
    dialog.table.selectRow(primary_row)
    assert dialog.remove_item_button.isEnabled()
    dialog.table.clearSelection()
    for kind, key, _source in sources:
        row = next(row for row in range(3) if dialog._row_entry(row) == (kind, key))
        dialog.table.selectionModel().select(
            dialog.table.model().index(row, 0),
            QtCore.QItemSelectionModel.SelectionFlag.Select | QtCore.QItemSelectionModel.SelectionFlag.Rows,
        )
    assert dialog.remove_item_button.isEnabled()
    dialog.refresh_rows()
    assert set(dialog._selected_entries()) == {(kind, key) for kind, key, _source in sources}
    _commit_removal(dialog)
    assert dialog.table.rowCount() == 1
    assert not dialog.remove_item_button.isEnabled()
    assert all(source.source_lifetime.consumer_count == 0 for _kind, _key, source in sources)
    assert dialog.table.item(0, dialog._COL_ID).data(QtCore.Qt.ItemDataRole.UserRole) not in {
        key for _kind, key, _source in sources
    }


@pytest.mark.parametrize("bottom_kind", ["trace", "heatmap"])
@pytest.mark.parametrize("remove_other", [False, True])
def test_removing_source_promotes_bottom_remaining_dataset(
        mixed_plot, monkeypatch, tmp_path, bottom_kind, remove_other):
    window, target, runs = mixed_plot
    title_prefix = f"Plot {target._plot_window_number} — "
    assert target.windowTitle().startswith(title_prefix + "Run ")
    errors = []
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(qtw.QMessageBox, "critical", lambda *args: errors.append(args))
    original_entry = target.plot_item_order[0]
    original_key = target._dataset_key
    original_items = ([target.line] if original_entry[0] == "trace" else
                      target._heatmap_render_items(target))
    sources = {}
    for name in ("other_line", "other_heatmap"):
        _drop(target, runs[name])
        sources[name] = _added(target, runs[name]).from_win
    assert target.windowTitle() == title_prefix + "3 measurements from 3 runs"
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    bottom_name = "other_line" if bottom_kind == "trace" else "other_heatmap"
    bottom_key = sources[bottom_name]._trace_key
    source = sources[bottom_name]
    option = next(source.oper_widget.list_options.item(index)
                  for index in range(source.oper_widget.list_options.count())
                  if source.oper_widget.list_options.item(index).label == "Limit Maximum")
    option.input.setChecked(True)
    operation_limit = "1" if bottom_kind == "trace" else "21"
    option.operation_row.input.setText(operation_limit)
    source.oper_widget.apply_but.click()
    _wait_for(lambda: not source.worker.running)
    expected_data = np.array(source.axis_data["y"] if bottom_kind == "trace" else source.dataGrid, copy=True)
    row = next(row for row in range(3) if dialog._row_entry(row) == (bottom_kind, bottom_key))
    dialog._move_rows_to_position([row], 3)
    # Preserve style, coordinate assignment, viewport and processing controls
    # across promotions both within and between dimensions.
    trace_key = sources["other_line"]._trace_key
    target.set_trace_style(trace_key, replace(target.trace_style(trace_key), line_width=5.5))
    heatmap_key = sources["other_heatmap"]._trace_key
    target.set_heatmap_style(heatmap_key, replace(
        target.heatmap_style(heatmap_key), opacity=0.43, x_axis="Top", y_axis="Right",
    ))
    target.setColorbarColorMap("magma")
    assert target.setColorbarManualRange(9., 30.)
    target._sync_heatmap_colorbar_items(rescale=True)
    expected_sides = target._heatmap_axis_sides(target.heatmaps[heatmap_key])
    expected_trace_sides = (target._trace_styles[trace_key].x_axis, target._trace_styles[trace_key].y_axis)
    target._axis_scale_viewbox("x").setXRange(-5, 5, padding=0)
    target._axis_scale_viewbox("x2").setXRange(-5, 5, padding=0)
    target._axis_scale_viewbox("y").setYRange(-10, 25, padding=0)
    target._axis_scale_viewbox("y2").setYRange(-10, 25, padding=0)
    before_geometry = target.geometry()
    expected_order = [entry for entry in _data_identities(target)
                      if entry != (original_entry[0], target._trace_key)]
    selected = [original_entry]
    if remove_other:
        other = "heatmap" if bottom_kind == "trace" else "trace"
        other_key = heatmap_key if other == "heatmap" else trace_key
        selected.append((other, other_key))
        expected_order.remove((other, other_key))
    dialog.table.clearSelection()
    for row in range(3):
        if dialog._row_entry(row) in selected:
            dialog.table.selectionModel().select(
                dialog.table.model().index(row, 0),
                QtCore.QItemSelectionModel.SelectionFlag.Select | QtCore.QItemSelectionModel.SelectionFlag.Rows,
            )
    assert dialog.remove_item_button.isEnabled()
    _commit_removal(dialog)
    assert errors == []
    replacement = next(win for win in window.windows if win.visible)
    _wait_for(lambda: not replacement.worker.running and not getattr(replacement, "_refresh_pending", False))
    assert replacement is not target
    assert replacement.windowTitle().startswith(title_prefix)
    assert replacement._dataset_key == sources[bottom_name]._dataset_key
    assert replacement._trace_key == bottom_key
    assert replacement.param.name == runs[bottom_name].name
    assert replacement.operation_kind == ("plot1d" if bottom_kind == "trace" else "plot2d")
    actual_data = replacement.axis_data["y"] if bottom_kind == "trace" else replacement.dataGrid
    np.testing.assert_array_equal(actual_data, expected_data)
    active_operation = next(replacement.oper_widget.list_order.item(index)
                            for index in range(replacement.oper_widget.list_order.count())
                            if not replacement.oper_widget.list_order.item(index).isHidden())
    assert active_operation.label == "Limit Maximum"
    assert active_operation.input.text() == operation_limit
    assert replacement.geometry() == before_geometry
    for axis in ("x", "y", "x2", "y2"):
        if replacement.uses_axis(axis):
            dimension = 0 if axis in ("x", "x2") else 1
            assert replacement._axis_scale_viewbox(axis).viewRange()[dimension] == (
                [-5., 5.] if dimension == 0 else [-10., 25.]
            )
    assert _data_identities(replacement) == expected_order
    assert window.dataset_holder[original_key].users == 0
    assert sip.isdeleted(target.monitor) or not target.monitor.isActive()
    assert target not in window.windows
    assert all(item not in replacement.plot.items for item in original_items)
    _assert_scene_data_order(replacement)
    new_dialog = replacement._plot_appearance_dialog
    assert new_dialog.isVisible()
    assert new_dialog.table.rowCount() == len(expected_order)
    if not remove_other or bottom_kind == "trace":
        key = replacement.label if bottom_kind == "trace" else trace_key
        style = replacement._trace_styles[key]
        assert style.line_width == 5.5
        assert (style.x_axis, style.y_axis) == expected_trace_sides
    if not remove_other or bottom_kind == "heatmap":
        layer = replacement if bottom_kind == "heatmap" else replacement.heatmaps[heatmap_key]
        assert replacement._heatmap_axis_sides(layer) == expected_sides
        assert replacement._heatmap_opacity(layer) == 0.43
        assert replacement.current_colour_map_name() == "magma"
        assert replacement.manual_colour_limits == (9., 30.)
    if bottom_kind == "heatmap":
        csv_path = tmp_path / "promoted.csv"
        assert replacement._write_heatmap_csv_stage(str(csv_path), CSVExporter(replacement.plot))
        assert csv_path.read_text().splitlines()[0] == "u,v,q"
        assert replacement.heatmap_sample_at(0, 10) is not None
    else:
        assert replacement._cursor_1d_x_data() is not None
    replacement.refreshWindow(force=True)
    _wait_for(lambda: not replacement.worker.running)
    replacement.set_plot_axes_swapped(True)
    _wait_for(lambda: not replacement.worker.running)
    assert _data_identities(replacement) == expected_order
    new_dialog.table.selectAll()
    assert not new_dialog.remove_item_button.isEnabled()
    new_dialog._remove_items()
    assert _data_identities(replacement) == expected_order
    if not remove_other:
        # Repeating removal promotes the final dataset and releases the
        # newly replaced source too, including another dimension change.
        current_source_key = replacement._dataset_key
        new_dialog.table.clearSelection()
        new_dialog.table.selectRow(next(row for row in range(2)
                                        if new_dialog.owner.is_primary(*new_dialog._row_entry(row))))
        _commit_removal(new_dialog)
        assert errors == []
        final = next(win for win in window.windows if win.visible)
        assert final.windowTitle().startswith(title_prefix + "Run ")
        _wait_for(lambda: not final.worker.running)
        assert final._dataset_key != current_source_key
        assert window.dataset_holder[current_source_key].users == 0
        assert final._plot_appearance_dialog.table.rowCount() == 1
        assert not final._plot_appearance_dialog.remove_item_button.isEnabled()


@pytest.mark.parametrize("failure_stage", ["construction", "layer-appearance", "display-controls", "nested", "closed"])
def test_failed_promotion_keeps_original_plot_and_dataset_ownership(mixed_plot, monkeypatch, failure_stage):
    window, target, runs = mixed_plot
    errors = []
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(qtw.QMessageBox, "critical", lambda *args: errors.append(args))
    original_entry = target.plot_item_order[0]
    _drop(target, runs["other_line"])
    _added(target, runs["other_line"])
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    original_windows = list(window.windows)
    original_position = window.plot_tiling.next_position
    original_order = _data_identities(target)
    users = {key: handle.users for key, handle in window.dataset_holder.items()}
    open_window = window.openWin
    def fail(*args, **kwargs):
        raise RuntimeError("Source restoration failed")
    def fail_after_construction(*args, **kwargs):
        open_window(*args, **kwargs)
        if failure_stage == "construction":
            fail()
        replacement = next(win for win in window.windows if win not in original_windows)
        if failure_stage == "layer-appearance":
            monkeypatch.setattr(replacement, "set_trace_style", fail)
        elif failure_stage == "closed":
            monkeypatch.setattr(replacement, "refreshWindow", lambda **kwargs: replacement.close())
        elif failure_stage == "nested":
            def open_unrelated_then_fail(*args):
                open_window(type(target), target.dataset_key, target.param, show=False)
                original_windows.append(window.windows[-1])
                users[target.dataset_key] += 1
                fail()
            monkeypatch.setattr(replacement, "set_trace_style", open_unrelated_then_fail)
        elif failure_stage == "display-controls":
            monkeypatch.setattr(replacement.plot.ctrl.alphaSlider, "setValue", fail)
    monkeypatch.setattr(window, "openWin", fail_after_construction)
    dialog.table.clearSelection()
    dialog.table.selectRow(next(row for row in range(2) if dialog._row_entry(row) == original_entry))
    _commit_removal(dialog)
    assert len(errors) == (0 if failure_stage == "closed" else 1)
    assert window.windows == original_windows
    assert window.plot_tiling.next_position == original_position
    assert _data_identities(target) == original_order
    assert {key: handle.users for key, handle in window.dataset_holder.items()} == users
    assert not target._closed
    assert dialog.isVisible()


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
def test_plain_line_appearance_round_trip_before_opening_settings(mixed_plot):
    _window, target, _runs = mixed_plot
    saved = target.capture_appearance()
    assert not saved.heatmaps
    assert target.restore_appearance(saved)
    assert target.capture_appearance() == saved


@pytest.mark.parametrize("mixed_plot", ["line"], indirect=True)
@pytest.mark.parametrize("reordered", [False, True])
def test_promotion_keeps_approved_heatmap_reference(mixed_plot, monkeypatch, reordered):
    _window, target, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    original = target.plot_item_order[0]
    for name in ("other_line", "heatmap", "other_heatmap"):
        _drop(target, runs[name])
        _added(target, runs[name])
    if reordered:
        volts, amps, *lines = target.plot_item_order
        target.set_plot_item_order((amps, volts, *lines))
    assert [layer.from_win.display_param.unit for layer in target.heatmaps.values()] == ["A", "V"]
    replacement = target.remove_plot_items([original])
    _wait_for(lambda: not replacement.worker.running)
    assert replacement.operation_kind == "plot1d"
    assert [layer.from_win.display_param.unit for layer in replacement.heatmaps.values()] == ["A", "V"]
    replacement.refresh_secondary_heatmaps()
    for layer in replacement.heatmaps.values():
        assert layer.compatibility_error is None
        assert layer.image.image is not None


def test_source_promotion_cancels_pending_old_refresh(mixed_plot, monkeypatch):
    window, target, runs = mixed_plot
    errors = []
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(qtw.QMessageBox, "critical", lambda *args: errors.append(args))
    original_entry = target.plot_item_order[0]
    original_key = target.dataset_key
    _drop(target, runs["other_line"])
    source = _added(target, runs["other_line"]).from_win
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    dialog.table.clearSelection()
    dialog.table.selectRow(next(row for row in range(2) if dialog._row_entry(row) == original_entry))
    source.refreshWindow(force=True)
    held = []
    with monkeypatch.context() as patch:
        patch.setattr(type(target.worker), "start", lambda worker, pool: held.append(worker))
        target.refreshWindow(force=True)
    old_worker = target.worker
    assert held == [old_worker]
    assert old_worker.running
    try:
        _commit_removal(dialog)
        qtw.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        assert not sip.isdeleted(target)
        assert target.refresh_blocks_retirement
    finally:
        old_worker.start(window.threadPool)
    assert errors == []
    replacement = next(win for win in window.windows if win.visible)
    _wait_for(lambda: not replacement.worker.running and not getattr(replacement, "_refresh_pending", False))
    assert old_worker.is_cancelled()
    def retired():
        qtw.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        return sip.isdeleted(target)
    _wait_for(retired)
    assert not old_worker.running
    assert window.dataset_holder[original_key].users == 0
    assert replacement._trace_key == source._trace_key
    assert len(replacement.lines) == 1


@pytest.mark.parametrize("add_method", ["dialog", "drop"])
def test_removed_source_can_be_added_again(mixed_plot, monkeypatch, add_method):
    window, target, runs = mixed_plot
    errors = []
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(qtw.QMessageBox, "critical", lambda *args: errors.append(args))
    original_entry = target.plot_item_order[0]
    original_run = runs["line" if original_entry[0] == "trace" else "heatmap"]
    _drop(target, runs["other_line"])
    _added(target, runs["other_line"])
    target.open_plot_appearance_dialog()
    dialog = target._plot_appearance_dialog
    dialog.table.clearSelection()
    dialog.table.selectRow(next(row for row in range(2) if dialog._row_entry(row) == original_entry))
    _commit_removal(dialog)
    assert errors == []
    replacement = next(win for win in window.windows if win.visible)
    _wait_for(lambda: not replacement.worker.running)
    assert replacement._plot_appearance_dialog.table.rowCount() == 1
    assert not replacement._plot_appearance_dialog.remove_item_button.isEnabled()
    if add_method == "drop":
        _drop(replacement, original_run)
    else:
        new_dialog = replacement._plot_appearance_dialog
        index = next(index for index in range(new_dialog.add_item_combo.count())
                     if (entry := new_dialog.add_item_combo.itemData(index)) is not None
                     and entry[1].parameter_name == original_run.name)
        new_dialog.add_item_combo.setCurrentIndex(index)
        new_dialog.add_item_button.click()
        assert errors == []
    renderer = _added(replacement, original_run)
    assert renderer.from_win is not target
    assert replacement._plot_appearance_dialog.table.rowCount() == 2
    _assert_scene_data_order(replacement)


@pytest.mark.parametrize("mixed_plot", ["layer_labels"], indirect=True)
@pytest.mark.parametrize("hidden", [dict(visible=False), dict(opacity=0.)])
def test_colour_label_uses_drawn_measurement(mixed_plot, hidden):
    _, plot, runs = mixed_plot
    primary = next(iter(plot.heatmaps))
    _drop(plot, runs["drain"])
    _added(plot, runs["drain"])
    original = plot.heatmap_style(primary)
    plot.set_heatmap_style(primary, replace(original, **hidden))
    assert plot.bar.axis.label.toPlainText().strip() == "drain (A)"
    plot.set_heatmap_style(primary, original)
    label = plot.bar.axis.label.toPlainText()
    assert "drain" in label and "z" in label


@pytest.mark.parametrize("mixed_plot", ["scale"], indirect=True)
@pytest.mark.parametrize("published", [True, False])
@pytest.mark.parametrize("action", ["cancel", "remove", "volume"])
def test_swap_preserves_overlay_scale(mixed_plot, monkeypatch, published, action):
    window, plot, runs = mixed_plot
    if action == "remove":
        _drop(plot, runs["drain"])
        _added(plot, runs["drain"])
    _drop(plot, runs["line"])
    trace = _added(plot, runs["line"])
    key = next(key for key, line in plot.lines.items() if line is trace)
    plot.set_dataset_property("trace", key, "y_axis", "Right")
    plot.vb.setRange(xRange=(0.2, 1.5), yRange=(8., 22.), padding=0)
    primary = next(entry for entry in plot.plot_item_order if plot.is_primary(*entry))
    editor = plot.open_plot_appearance_dialog() if action == "cancel" else None
    with nullcontext() if published else held_load(plot, monkeypatch, False):
        if editor:
            editor.swap_axes.click()
        else:
            assert plot.set_plot_axes_swapped(True)
        if published:
            _wait_for(lambda: plot.axis_param["x"].name == "y" and not plot.worker.running)
        if editor:
            editor.reject()
            result = plot
        elif action == "remove":
            result = plot.remove_plot_items([primary])
        else:
            _drop(plot, runs["volume"])
            _wait_for(lambda: plot not in window.windows)
            result = next(item for item in window.windows if item.visible)
    _wait_for(lambda: result.worker is not None and not result.worker.running)
    qtw.QApplication.processEvents()
    swapped = published and action != "cancel"
    trace = _added(result, runs["line"])
    style = result.trace_style(next(key for key, line in result.lines.items() if line is trace))
    assert (style.x_axis, style.y_axis) == (("Top", "Left") if swapped else ("Bottom", "Right"))
    expected = [[8., 22.], [0.2, 1.5]] if swapped else [[0.2, 1.5], [8., 22.]]
    np.testing.assert_allclose(result.vb.viewRange(), expected, atol=.01)
    point = QtCore.QPointF(1., 1.)
    on_line = trace.getViewBox().mapViewToScene(point)
    on_map = result.vb.mapViewToScene(QtCore.QPointF(10., 1.) if swapped else QtCore.QPointF(1., 10.))
    if swapped:
        assert on_line.y() == pytest.approx(on_map.y(), abs=1)
    else:
        assert on_line.x() == pytest.approx(on_map.x(), abs=1)


@pytest.mark.parametrize("mixed_plot", ["volume"], indirect=True)
@pytest.mark.parametrize("published", [False, True])
def test_cancel_swap_after_plane_change_keeps_line_aligned(mixed_plot, monkeypatch, published):
    _, plot, runs = mixed_plot
    _drop(plot, runs["line"])
    trace = _added(plot, runs["line"])
    key = next(key for key, line in plot.lines.items() if line is trace)
    plot.set_dataset_property("trace", key, "y_axis", "Right")
    editor = plot.open_plot_appearance_dialog()
    plot.axis_dropdown["y"].setCurrentText("field")
    _wait_for(lambda: plot.axis_param["y"].name == "field" and not plot.worker.running)
    with nullcontext() if published else held_load(plot, monkeypatch, False):
        editor.swap_axes.click()
        if published:
            _wait_for(lambda: plot.axis_param["x"].name == "field" and not plot.worker.running)
        editor.reject()
    _wait_for(lambda: plot.axis_param["x"].name == "x" and not plot.worker.running)
    plot.vb.setXRange(.2, 1.5, padding=0)
    qtw.QApplication.processEvents()
    point = QtCore.QPointF(1., 1.)
    assert trace.mapToScene(point).x() == pytest.approx(plot.vb.mapViewToScene(point).x(), abs=1)
    style = plot.trace_style(key)
    assert (style.x_axis, style.y_axis) == ("Bottom", "Right")


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
@pytest.mark.parametrize("y_side", ["Right", "Left"])
def test_cancel_drawn_swap_restores_map_axes(mixed_plot, monkeypatch, y_side):
    _, plot, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _drop(plot, runs["other_heatmap"])
    layer = _added(plot, runs["other_heatmap"])
    # Top/Right is unchanged by transposition. Top/Left also tests the
    # temporary assignment while Cancel waits for the original grid.
    plot.set_dataset_property("heatmap", layer.trace_key, "y_axis", y_side)
    editor = plot.open_plot_appearance_dialog()
    editor.swap_axes.click()
    _wait_for(lambda: plot.axis_param["x"].name == "y" and not plot.worker.running)
    editor.reject()
    _wait_for(lambda: plot.axis_param["x"].name == "x" and not plot.worker.running)
    style = plot.heatmap_style(layer.trace_key)
    assert (style.x_axis, style.y_axis) == ("Top", y_side)
    assert coordinate_viewbox(layer.image.getViewBox()) is plot.axis_pair_viewbox("Top", y_side)


@pytest.mark.parametrize("mixed_plot", ["heatmap"], indirect=True)
def test_new_map_labels_secondary_axes_on_first_render(mixed_plot, monkeypatch):
    _, plot, runs = mixed_plot
    monkeypatch.setattr(qtw.QMessageBox, "exec", lambda box: qtw.QMessageBox.StandardButton.Ok)
    _drop(plot, runs["other_heatmap"])
    _added(plot, runs["other_heatmap"])
    for side, name, unit in [("top", "u", "K"), ("right", "v", "T")]:
        caption = plot.plot.getAxis(side).label.toPlainText()
        assert name in caption and unit in caption


@pytest.mark.parametrize("mixed_plot", ["scale"], indirect=True)
@pytest.mark.parametrize("change", ["swap", "promote"])
def test_hidden_map_uses_current_cells(mixed_plot, change):
    _, plot, runs = mixed_plot
    _drop(plot, runs["drain"])
    _added(plot, runs["drain"])
    primary = next(entry for entry in plot.plot_item_order if plot.is_primary(*entry))
    if change == "promote":
        _drop(plot, runs["line"])
        _added(plot, runs["line"])
        other = next(key for key in plot.heatmap_keys if key != primary[1])
        plot.set_dataset_property("heatmap", other, "visible", False)
        plot = plot.remove_plot_items([primary])
        x, y = 2., 20.
    else:
        plot.set_dataset_property(*primary, "visible", False)
        assert plot.set_plot_axes_swapped(True)
        x, y = 20., 2.
    _wait_for(lambda: plot.worker is not None and not plot.worker.running)
    qtw.QApplication.processEvents()
    assert not plot.image.isVisible()
    pos = plot.vb.mapViewToScene(QtCore.QPointF(x, y))
    sample = plot.heatmap_scene_sample(plot.vb, pos)
    assert sample is not None and sample[2:] == (x, y, 22.)
    plot.show_hover_pixel_outline(*sample[:2])
    centre = plot.hover_pixel_outline.mapToScene(plot.hover_pixel_outline.rect().center())
    assert (centre - pos).manhattanLength() < 1
