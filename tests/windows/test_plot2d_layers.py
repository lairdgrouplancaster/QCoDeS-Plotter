import sys
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pyqtgraph as pg
import pytest
from PyQt6 import QtCore, sip
from PyQt6 import QtWidgets as qtw

from qplot.tools.heatmap_geometry import HeatmapGeometry
from qplot.windows._dataset_handle import DatasetKey, TraceKey
from qplot.windows._plot2d_colorbar import Plot2DColorbarMixin
from qplot.windows._plot2d_layers import (
    HeatmapLayer,
    Plot2DLayerMixin,
    _heatmap_axis_order,
    _heatmap_layer_compatibility,
)
from qplot.windows._plot_axis_scaling import PlotAxisScalingMixin
from qplot.windows._plot_refresh import PlotRefreshMixin
from qplot.windows._plotWin import plotWidget
from qplot.windows._refresh_interval import set_refresh_interval
from qplot.windows._subplots import custom_viewbox
from tests.support.heatmap_viewport import set_viewport
from tests.support.plot_refresh import seed_cache_display, set_plot_worker


class _Monitor:
    def __init__(self):
        self.stop_count = 0
        self.active = False

    def stop(self):
        self.stop_count += 1
        self.active = False

    def start(self, interval):
        self.active = True
        self.interval = interval

    def isActive(self):
        return self.active


class _SourceWindow(PlotRefreshMixin, QtCore.QObject):
    trace_updated = QtCore.pyqtSignal()
    end_wait = QtCore.pyqtSignal()
    monitorIntervalChanged = plotWidget.monitorIntervalChanged

    def __init__(
            self,
            trace_key,
            *,
            axis_options,
            x_values,
            y_values,
            data_grid,
            visible=True,
            value_unit="A",
            axis_units=None,
            ):
        super().__init__()
        self._dataset_key = trace_key.dataset_key
        self._dataset_holder = {self._dataset_key: SimpleNamespace(users=1)}
        self._trace_key = trace_key
        self.label = f"ID:2 {trace_key.parameter_name}"
        self.axis_options = dict(axis_options)
        self.axis_data = {
            "x": np.asarray(x_values, dtype=float),
            "y": np.asarray(y_values, dtype=float),
        }
        self.dataGrid = np.asarray(data_grid, dtype=float)
        self.param = SimpleNamespace(unit=value_unit)
        self.display_param = SimpleNamespace(unit=value_unit)
        axis_units = axis_units or {}
        self.param_dict = {
            name: SimpleNamespace(unit=axis_units.get(name, "V"))
            for name in self.axis_options.values()
        }
        set_plot_worker(self, SimpleNamespace(running=False))
        seed_cache_display(self)
        self.ds = SimpleNamespace(running=False)
        self.visible = visible
        self.monitor = _Monitor()
        self.spinBox = qtw.QDoubleSpinBox()
        set_refresh_interval(self.spinBox, 0.5)

    @property
    def is_closed(self):
        return not self.visible


class _LayerHost(Plot2DLayerMixin, Plot2DColorbarMixin, PlotAxisScalingMixin, QtCore.QObject):
    operation_kind = "plot2d"

    def __init__(
            self,
            trace_key,
            *,
            axis_options,
            data_grid=None,
            value_unit="A",
            axis_units=None,
            ):
        super().__init__()
        self._trace_key = trace_key
        self._dataset_key = trace_key.dataset_key
        self.label = f"ID:1 {trace_key.parameter_name}"
        self._axis_options = dict(axis_options)
        self.dataGrid = np.asarray(
            np.zeros((2, 2)) if data_grid is None else data_grid,
            dtype=float,
        )
        self.param = SimpleNamespace(unit=value_unit)
        self.display_param = SimpleNamespace(unit=value_unit)
        axis_units = axis_units or {}
        self.param_dict = {
            name: SimpleNamespace(unit=axis_units.get(name, "V"))
            for name in self._axis_options.values()
        }
        self.widget = pg.GraphicsLayoutWidget()
        self.vb = custom_viewbox()
        self.plot = self.widget.addPlot(viewBox=self.vb)
        self.vb.setParent(self.plot)
        self.image = pg.ImageItem(axisOrder="row-major")
        self.heatmap_mesh = pg.PColorMeshItem()
        self.plot.addItem(self.image)
        self.plot.addItem(self.heatmap_mesh)
        self.spinBox = qtw.QDoubleSpinBox()
        set_refresh_interval(self.spinBox, 0.25)

    @property
    def axis_options(self):
        return dict(self._axis_options)

    def _view_range_changed_programmatically(self):
        pass

    def _heatmap_geometry(self):
        # This unit host owns renderers but never loads primary measurement
        # geometry. Secondary layers still provide their real geometry.
        return None

    def close(self):
        heatmaps = getattr(self, "heatmaps", {})
        for layer in list(heatmaps.values()):
            if isinstance(layer, HeatmapLayer):
                layer.retire()
        heatmaps.clear()
        self.widget.close()
        self.spinBox.deleteLater()
        self.widget.deleteLater()
        # deleteLater alone can leave a canvas and its queued view validation
        # in the next test's event loop (and its exception recorder).
        qtw.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        qtw.QApplication.processEvents()


def _trace_key(tmp_path, guid, parameter):
    return TraceKey(
        DatasetKey(str(tmp_path / f"{guid}.db"), guid),
        parameter,
    )


def _new_layer(
        tmp_path,
        *,
        parent_axes=None,
        source_axes=None,
        x_values=(0.0, 1.0),
        y_values=(10.0, 12.0),
        data_grid=((1.0, 2.0), (3.0, 4.0)),
        visible=True,
        parent_value_unit="A",
        source_value_unit="A",
        parent_axis_units=None,
        source_axis_units=None,
        ):
    parent_axes = parent_axes or {"x": "field", "y": "gate"}
    source_axes = source_axes or dict(parent_axes)
    host = _LayerHost(
        _trace_key(tmp_path, "host-guid", "host_signal"),
        axis_options=parent_axes,
        value_unit=parent_value_unit,
        axis_units=parent_axis_units,
    )
    source = _SourceWindow(
        _trace_key(tmp_path, "source-guid", "source_signal"),
        axis_options=source_axes,
        x_values=x_values,
        y_values=y_values,
        data_grid=data_grid,
        visible=visible,
        value_unit=source_value_unit,
        axis_units=source_axis_units,
    )
    host._init_heatmap_layers()
    layer = HeatmapLayer(host, source)
    host.heatmaps[layer.trace_key] = layer
    return host, source, layer


@pytest.mark.parametrize(
    ("parent_axes", "source_axes", "expected"),
    [
        (
            {"x": "field", "y": "gate"},
            {"x": "field", "y": "gate"},
            ("x", "y"),
        ),
        (
            {"x": "field", "y": "gate"},
            {"x": "gate", "y": "field"},
            ("y", "x"),
        ),
        (
            {"x": "field", "y": "gate"},
            {"x": "field", "y": "bias"},
            None,
        ),
    ],
    ids=("same", "swapped", "mismatch"),
)
def test_heatmap_axis_order_maps_same_and_swapped_axes(
        parent_axes,
        source_axes,
        expected,
        ):
    assert _heatmap_axis_order(parent_axes, source_axes) == expected


def test_uniform_layer_uses_image_renderer_and_preserves_grid(tmp_path):
    source_grid = np.array([[1.0, 2.0], [3.0, 4.0]])
    host, source, layer = _new_layer(tmp_path, data_grid=source_grid)

    try:
        assert layer.geometry is not None
        assert layer.geometry.is_uniform
        assert layer.image.isVisible()
        assert not layer.heatmap_mesh.isVisible()
        assert layer.render_items() == [layer.image, layer.heatmap_mesh]
        np.testing.assert_array_equal(layer.data_grid, source_grid)
        np.testing.assert_array_equal(layer.image.image, source_grid)
        np.testing.assert_array_equal(source.dataGrid, source_grid)
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_layer_host_paints_and_releases_its_owned_layer(tmp_path, monkeypatch, qapplication):
    """Unit hosts must finish their Qt callbacks before another test starts."""
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: errors.append(args))
    host, source, layer = _new_layer(tmp_path)
    try:
        host._init_heatmap_layers()
        key = next(key for key in host.heatmap_keys if host.heatmaps[key] is host)
        host.set_heatmap_style(key, replace(host.heatmap_style(key), x_axis="Top", y_axis="Right"))
        # The application colorscale supplies levels before painting floats.
        layer.image.setLevels((1.0, 4.0))
        host.widget.show()
        host.widget.resize(640, 480)
        host.widget.viewport().repaint()
        for _ in range(3):
            qapplication.processEvents()
        assert errors == []
        assert layer.geometry is not None
        assert source.source_lifetime.consumer_count == 1
    finally:
        host.close()
        source.spinBox.deleteLater()
        qapplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        qapplication.processEvents()
    assert errors == []
    assert source.source_lifetime.consumer_count == 0
    assert sip.isdeleted(host.widget)
    assert sip.isdeleted(host.spinBox)


def test_swapped_layer_transposes_grid_and_geometry(tmp_path):
    source_grid = np.array([
        [1.0, 2.0, 3.0],
        [4.0, 5.0, 6.0],
    ])
    host, source, layer = _new_layer(
        tmp_path,
        parent_axes={"x": "gate", "y": "field"},
        source_axes={"x": "field", "y": "gate"},
        x_values=(10.0, 20.0, 30.0),
        y_values=(1.0, 2.0),
        data_grid=source_grid,
    )

    try:
        np.testing.assert_array_equal(layer.data_grid, source_grid.T)
        np.testing.assert_array_equal(layer.image.image, source_grid.T)
        assert layer.geometry.x.centres == (1.0, 2.0)
        assert layer.geometry.y.centres == (10.0, 20.0, 30.0)
        np.testing.assert_array_equal(source.dataGrid, source_grid)
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_transposed_layer_preserves_width_of_a_single_spatial_bin(tmp_path):
    host, source, layer = _new_layer(
        tmp_path, source_axes={"x": "gate", "y": "field"},
        x_values=(25.,), y_values=(1., 2.), data_grid=[[3.], [4.]],
    )
    try:
        source.heatmap_geometry = HeatmapGeometry.from_centres([25.], [1., 2.], x_singleton_span=40.)
        source.trace_updated.emit()
        assert layer.geometry.y.edges == (5., 45.)
        assert layer.geometry.x.edges == (0.5, 1.5, 2.5)
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_nonuniform_layer_uses_mesh_with_exact_edges(tmp_path):
    source_grid = np.array([
        [1.0, 2.0, 3.0],
        [4.0, 5.0, 6.0],
    ])
    host, source, layer = _new_layer(
        tmp_path,
        x_values=(0.0, 1.0, 4.0),
        y_values=(10.0, 13.0),
        data_grid=source_grid,
    )

    try:
        assert not layer.geometry.is_uniform
        assert not layer.image.isVisible()
        assert layer.heatmap_mesh.isVisible()
        np.testing.assert_array_equal(
            layer.heatmap_mesh.x,
            [[-0.5, 0.5, 2.5, 5.5]] * 3,
        )
        np.testing.assert_array_equal(
            layer.heatmap_mesh.y,
            [[8.5] * 4, [11.5] * 4, [14.5] * 4],
        )
        np.testing.assert_array_equal(layer.heatmap_mesh.z, source_grid)
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_source_trace_update_refreshes_layer_data(tmp_path):
    host, source, layer = _new_layer(tmp_path)
    replacement = np.array([[11.0, 12.0], [13.0, 14.0]])

    try:
        source.dataGrid = replacement
        source.trace_updated.emit()

        np.testing.assert_array_equal(layer.data_grid, replacement)
        np.testing.assert_array_equal(layer.image.image, replacement)
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_source_consumer_is_released_exactly_once(tmp_path):
    host, source, layer = _new_layer(tmp_path, visible=False)
    cancellations = []
    set_plot_worker(source, SimpleNamespace(
        running=True,
        cancel=lambda: cancellations.append(True),
    ))

    try:
        assert source.source_lifetime.consumer_count == 1
        stops_before_disconnect = source.monitor.stop_count

        layer.retire()
        layer.retire()

        assert source.source_lifetime.consumer_count == 0
        assert source.monitor.stop_count == stops_before_disconnect + 1
        assert cancellations == [True]
    finally:
        host.close()
        source.spinBox.deleteLater()


@pytest.mark.parametrize(
    ("source_value_unit", "source_axis_units", "expected_error"),
    [
        ("A/V", None, "displayed value units"),
        ("A", {"field": "mV", "gate": "V"}, "field axis units"),
    ],
)
def test_add_rejects_incompatible_units_before_retaining_source(
        tmp_path,
        source_value_unit,
        source_axis_units,
        expected_error,
        ):
    host = _LayerHost(
        _trace_key(tmp_path, "host-guid", "host_signal"),
        axis_options={"x": "field", "y": "gate"},
    )
    source = _SourceWindow(
        _trace_key(tmp_path, "source-guid", "source_signal"),
        axis_options={"x": "field", "y": "gate"},
        x_values=(0.0, 1.0),
        y_values=(10.0, 12.0),
        data_grid=((1.0, 2.0), (3.0, 4.0)),
        value_unit=source_value_unit,
        axis_units=source_axis_units,
    )

    try:
        host._init_heatmap_layers()

        assert not host.add_heatmap(source)
        assert set(host.heatmaps) == {host._trace_key}
        assert source.source_lifetime.consumer_count == 0
        _axis_order, error = _heatmap_layer_compatibility(host, source)
        assert error is not None
        assert expected_error in error
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_display_unit_change_suspends_and_restores_existing_layer(tmp_path):
    host, source, layer = _new_layer(tmp_path)
    original_grid = np.asarray(layer.data_grid).copy()

    try:
        assert source.source_lifetime.consumer_count == 1

        source.display_param.unit = "A/V"
        source.trace_updated.emit()

        assert layer.compatibility_error == "the displayed value units do not match"
        assert layer.geometry is None
        assert layer.data_grid.size == 0
        assert not layer.image.isVisible()
        assert not layer.heatmap_mesh.isVisible()
        assert source.source_lifetime.consumer_count == 1

        source.display_param.unit = "A"
        source.trace_updated.emit()

        assert layer.compatibility_error is None
        assert layer.geometry is not None
        np.testing.assert_array_equal(layer.data_grid, original_grid)
        assert layer.image.isVisible()
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_target_display_unit_change_suspends_layer_on_host_refresh(tmp_path):
    host, source, layer = _new_layer(tmp_path)
    host.heatmaps = {host._trace_key: host, layer.trace_key: layer}

    try:
        host.display_param.unit = "A/V"
        host.refresh_secondary_heatmaps()
        assert layer.geometry is None
        assert layer.data_grid.size == 0

        host.display_param.unit = "A"
        host.refresh_secondary_heatmaps()
        assert layer.geometry is not None
        assert layer.image.isVisible()
    finally:
        host.close()
        source.spinBox.deleteLater()


def _install_test_colorbar(host):
    bar = pg.ColorBarItem(
        values=(0.0, 10.0),
        colorMap=pg.colormap.get("viridis"),
        interactive=True,
    )
    bar.setImageItem([host.image, host.heatmap_mesh])
    host.bar = bar
    assert host.setColorbarManualRange(0., 10.)
    return bar


def test_source_refresh_respects_colour_range_mode(tmp_path):
    host = _LayerHost(
        _trace_key(tmp_path, "host-guid", "host_signal"),
        axis_options={"x": "field", "y": "gate"},
        data_grid=((1.0, 2.0), (3.0, 4.0)),
    )
    source = _SourceWindow(
        _trace_key(tmp_path, "source-guid", "source_signal"),
        axis_options=host.axis_options,
        x_values=(0.0, 1.0),
        y_values=(10.0, 12.0),
        data_grid=((101.0, 102.0), (103.0, 104.0)),
    )

    try:
        host._init_heatmap_layers()
        bar = _install_test_colorbar(host)
        assert host.add_heatmap(source)
        bar.setLevels((0.0, 10.0))

        source.dataGrid = np.array([[201.0, 202.0], [203.0, 204.0]])
        source.trace_updated.emit()
        assert bar.levels() == (0.0, 10.0)

        host.setColorbarAuto()
        assert host.manual_colour_limits is None
        source.dataGrid = np.array([[301.0, 302.0], [303.0, 304.0]])
        source.trace_updated.emit()
        assert bar.levels() == (1.0, 304.0)
    finally:
        host.close()
        source.spinBox.deleteLater()


def _colorbar_host_and_source(tmp_path):
    host = _LayerHost(
        _trace_key(tmp_path, "host-guid", "host_signal"),
        axis_options={"x": "field", "y": "gate"},
    )
    host._init_heatmap_layers()
    return host, _colorbar_source(tmp_path, host, "source-guid")


def _colorbar_source(tmp_path, host, guid):
    return _SourceWindow(
        _trace_key(tmp_path, guid, "source_signal"),
        axis_options=host.axis_options,
        x_values=(0.0, 1.0),
        y_values=(10.0, 12.0),
        data_grid=((1.0, 2.0), (3.0, 4.0)),
    )


@pytest.mark.parametrize("position", [1, 2], ids=["image", "mesh"])
@pytest.mark.parametrize("insert_first", [False, True], ids=["before", "after"])
def test_failed_renderer_insertion_restores_plot_membership(tmp_path, monkeypatch, position, insert_first):
    host, source = _colorbar_host_and_source(tmp_path)
    original_items = tuple(host.plot.items)
    original_keys = host.heatmap_keys
    add_item = host.plot.addItem
    attempts = []

    def interrupted_add(item):
        attempts.append(item)
        if len(attempts) != position or insert_first:
            add_item(item)
        if len(attempts) == position:
            raise RuntimeError("renderer insertion interrupted")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(host.plot, "addItem", interrupted_add)
            with pytest.raises(RuntimeError, match="renderer insertion interrupted"):
                host.add_heatmap(source)
        assert tuple(host.plot.items) == original_items
        assert host.heatmap_keys == original_keys
        assert host.add_heatmap(source)
    finally:
        host.close()
        source.spinBox.deleteLater()


@pytest.mark.parametrize("during_binding", [False, True])
def test_removal_failure_cannot_keep_or_duplicate_a_mesh_connection(tmp_path, monkeypatch, during_binding):
    host, source = _colorbar_host_and_source(tmp_path)
    removed = _colorbar_source(tmp_path, host, "removed")
    try:
        bar = pg.ColorBarItem(colorMap=pg.colormap.get("viridis"))
        bar.setImageItem([host.image, host.heatmap_mesh])
        host.bar = bar
        assert host.add_heatmap(source)
        assert host.add_heatmap(removed)
        key, = (key for key, layer in host.heatmaps.items() if layer is not host and layer.from_win is removed)
        removed_mesh = host.heatmaps[key].heatmap_mesh
        mesh = host.heatmap_mesh
        assert mesh.receivers(mesh.sigLevelsChanged) == 1
        bind = bar.setImageItem

        def fail(*args):
            raise RuntimeError("Binding interrupted")

        with monkeypatch.context() as fault:
            if during_binding:
                fault.setattr(host.image, "getLevels", fail)
            else:
                fault.setattr(bar, "setImageItem", lambda items: fail() if items else bind(items))
            with pytest.raises(RuntimeError, match="Binding interrupted"):
                host.remove_heatmap(trace_key=key)
        assert removed_mesh.receivers(removed_mesh.sigLevelsChanged) == 0
        source.trace_updated.emit()
        assert mesh.receivers(mesh.sigLevelsChanged) == 1
        assert removed_mesh.receivers(removed_mesh.sigLevelsChanged) == 0
    finally:
        host.close()
        source.spinBox.deleteLater()
        removed.spinBox.deleteLater()


@pytest.mark.parametrize("after_connect", [False, True])
def test_failed_rebind_restores_the_surviving_mesh_connection(tmp_path, monkeypatch, after_connect):
    host, source = _colorbar_host_and_source(tmp_path)
    try:
        bar = _install_test_colorbar(host)
        bind = bar.setImageItem
        mesh = host.heatmap_mesh
        original = [host.image, mesh]

        def reject_new_layer(items):
            if len(items) > len(original):
                if after_connect:
                    bind(items)
                raise RuntimeError("Colour bar unavailable")
            bind(items)

        monkeypatch.setattr(bar, "setImageItem", reject_new_layer)
        with pytest.raises(RuntimeError, match="Colour bar unavailable"):
            host.add_heatmap(source)
        assert [reference() for reference in bar.img_list] == original
        assert mesh.receivers(mesh.sigLevelsChanged) == 1
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_colorbar_rebind_disconnects_retained_and_removed_meshes(tmp_path, monkeypatch):
    host, source = _colorbar_host_and_source(tmp_path)
    try:
        bar = _install_test_colorbar(host)
        changes = []
        bind = bar.setImageItem

        def record(items):
            changes.append(list(items))
            bind(items)

        monkeypatch.setattr(bar, "setImageItem", record)
        assert host.heatmap_mesh.receivers(host.heatmap_mesh.sigLevelsChanged) == 1

        assert host.add_heatmap(source)
        key, = (key for key in host.heatmap_keys if host.heatmaps[key] is not host)
        layer = host.heatmaps[key]
        source.trace_updated.emit()
        assert changes == [[host.image, host.heatmap_mesh, layer.image, layer.heatmap_mesh]]
        assert host.heatmap_mesh.receivers(host.heatmap_mesh.sigLevelsChanged) == 1
        assert layer.heatmap_mesh.receivers(layer.heatmap_mesh.sigLevelsChanged) == 1

        assert host.remove_heatmap(trace_key=key)
        assert len(changes) == 2
        assert changes[-1] == [host.image, host.heatmap_mesh]
        assert host.heatmap_mesh.receivers(host.heatmap_mesh.sigLevelsChanged) == 1
        assert layer.heatmap_mesh.receivers(layer.heatmap_mesh.sigLevelsChanged) == 0
    finally:
        host.close()
        source.spinBox.deleteLater()


@pytest.mark.parametrize(
    ("source_axes", "expected_x", "expected_y"),
    [
        ({"x": "field", "y": "gate"}, (1.0, 2.0), (10.0, 20.0)),
        ({"x": "gate", "y": "field"}, (10.0, 20.0), (1.0, 2.0)),
    ],
)
def test_hidden_large_heatmap_source_tracks_host_viewport(
        tmp_path,
        source_axes,
        expected_x,
        expected_y,
        ):
    host, source, layer = _new_layer(
        tmp_path,
        source_axes=source_axes,
        x_values=(0.0, 1.0),
        y_values=(10.0, 12.0),
        visible=False,
    )
    applied_ranges = []
    scheduled = []
    host.vb = SimpleNamespace(viewRange=lambda: ((1.0, 2.0), (10.0, 20.0)))
    set_viewport(source, _large_heatmap_sql_mode=True)
    source.vb = SimpleNamespace(
        setRange=lambda **ranges: applied_ranges.append(ranges),
    )
    source._schedule_visible_heatmap_reload = lambda: scheduled.append(True)

    try:
        host.heatmaps = {host._trace_key: host, layer.trace_key: layer}
        host._sync_secondary_heatmap_view_ranges()

        assert applied_ranges == [
            {"xRange": expected_x, "yRange": expected_y, "padding": 0},
        ]
        assert scheduled == [True]
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_visible_large_heatmap_source_viewport_is_not_hijacked(tmp_path):
    host, source, layer = _new_layer(tmp_path, visible=True)
    applied_ranges = []
    scheduled = []
    host.vb = SimpleNamespace(viewRange=lambda: ((1.0, 2.0), (10.0, 20.0)))
    set_viewport(source, _large_heatmap_sql_mode=True)
    source.vb = SimpleNamespace(
        setRange=lambda **ranges: applied_ranges.append(ranges),
    )
    source._schedule_visible_heatmap_reload = lambda: scheduled.append(True)

    try:
        host.heatmaps = {host._trace_key: host, layer.trace_key: layer}
        host._sync_secondary_heatmap_view_ranges()

        assert applied_ranges == []
        assert scheduled == []
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_shared_colorbar_data_includes_primary_and_secondary_grids(tmp_path):
    primary_grid = np.array([[1.0, 2.0], [3.0, 4.0]])
    secondary_grid = np.array([[101.0, 102.0], [103.0, 104.0]])
    host = _LayerHost(
        _trace_key(tmp_path, "host-guid", "host_signal"),
        axis_options={"x": "field", "y": "gate"},
        data_grid=primary_grid,
    )
    source = _SourceWindow(
        _trace_key(tmp_path, "source-guid", "source_signal"),
        axis_options=host.axis_options,
        x_values=(0.0, 1.0),
        y_values=(10.0, 12.0),
        data_grid=secondary_grid,
    )
    layer = None

    try:
        host._init_heatmap_layers()
        layer = HeatmapLayer(host, source)
        host.heatmaps[layer.trace_key] = layer

        arrays = host._heatmap_colorbar_data_arrays()

        assert len(arrays) == 2
        np.testing.assert_array_equal(arrays[0], primary_grid)
        np.testing.assert_array_equal(arrays[1], secondary_grid)
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_registry_supports_multiple_secondary_heatmaps(tmp_path):
    host = _LayerHost(
        _trace_key(tmp_path, "host-guid", "host_signal"),
        axis_options={"x": "field", "y": "gate"},
        data_grid=((1.0, 2.0), (3.0, 4.0)),
    )
    sources = [
        _SourceWindow(
            _trace_key(tmp_path, f"source-{index}", f"signal_{index}"),
            axis_options=host.axis_options,
            x_values=(0.0, 1.0),
            y_values=(10.0, 12.0),
            data_grid=np.full((2, 2), 10.0 * index),
        )
        for index in (1, 2)
    ]

    try:
        host._init_heatmap_layers()
        assert all(host.add_heatmap(source) for source in sources)

        assert set(host.heatmaps) == {
            host._trace_key,
            *(source._trace_key for source in sources),
        }
        layers = [host.heatmaps[source._trace_key] for source in sources]
        assert len({id(layer.image) for layer in layers}) == 2
        assert layers[0].image.zValue() < layers[1].image.zValue() < 1
        assert len(host._heatmap_colorbar_data_arrays()) == 3
    finally:
        host.close()
        for source in sources:
            source.spinBox.deleteLater()


def test_heatmap_renderers_move_together_between_all_axis_viewboxes(tmp_path):
    host, source, layer = _new_layer(tmp_path)

    try:
        host._init_heatmap_layers()
        host.heatmaps[layer.trace_key] = layer
        key = layer.trace_key

        def set_sides(x, y):
            host.set_heatmap_style(key, replace(host.heatmap_style(key), x_axis=x, y_axis=y))

        set_sides("Top", "Right")

        assert host._heatmap_axis_sides(layer) == ("Top", "Right")
        assert layer.image.getViewBox() is host.top_right_vb
        assert layer.heatmap_mesh.getViewBox() is host.top_right_vb
        assert host.plot.getAxis("top").style["showValues"]
        assert host.plot.getAxis("right").style["showValues"]

        set_sides("Bottom", "Right")
        assert layer.image.getViewBox() is host.right_vb
        assert layer.heatmap_mesh.getViewBox() is host.right_vb

        set_sides("Top", "Left")
        assert layer.image.getViewBox() is host.top_vb
        assert layer.heatmap_mesh.getViewBox() is host.top_vb

        set_sides("Bottom", "Left")
        assert layer.image.getViewBox() is host.vb
        assert layer.heatmap_mesh.getViewBox() is host.vb
        assert not host.plot.getAxis("top").style["showValues"]
        assert not host.plot.getAxis("right").style["showValues"]
    finally:
        host.close()
        source.spinBox.deleteLater()


def test_primary_heatmap_interactions_follow_its_selected_viewbox(tmp_path):
    host = _LayerHost(
        _trace_key(tmp_path, "host-guid", "host_signal"),
        axis_options={"x": "field", "y": "gate"},
    )
    host.hover_pixel_outline = qtw.QGraphicsRectItem()
    host.plot.addItem(host.hover_pixel_outline)

    try:
        host._init_heatmap_layers()
        key = next(key for key in host.heatmap_keys if host.heatmaps[key] is host)
        host.set_heatmap_style(key, replace(host.heatmap_style(key), x_axis="Top", y_axis="Right"))

        assert host.image.getViewBox() is host.top_right_vb
        assert host.heatmap_mesh.getViewBox() is host.top_right_vb
        assert host._heatmap_renderer_viewboxes[
            id(host.hover_pixel_outline)
        ] is host.top_right_vb
        assert host._primary_heatmap_viewbox() is host.top_right_vb
        assert host._primary_heatmap_semantic_axes() == ("x2", "y2")
    finally:
        host.close()


def test_autoscale_includes_heatmap_on_combined_secondary_axes(tmp_path):
    host = _LayerHost(
        _trace_key(tmp_path, "host-guid", "host_signal"),
        axis_options={"x": "field", "y": "gate"},
    )

    try:
        host._init_heatmap_layers()
        host.image.setImage(np.ones((2, 3)), autoLevels=False)
        host.image.setRect(QtCore.QRectF(10.0, 20.0, 30.0, 40.0))
        key = next(key for key in host.heatmap_keys if host.heatmaps[key] is host)
        host.set_heatmap_style(key, replace(host.heatmap_style(key), x_axis="Top", y_axis="Right"))
        host.top_vb.setXRange(-100.0, -90.0, padding=0)
        host.right_vb.setYRange(-200.0, -190.0, padding=0)

        host.force_all_axes_autoscale()

        x_range, y_range = host.top_right_vb.viewRange()
        assert x_range[0] <= 10.0 < 40.0 <= x_range[1]
        assert y_range[0] <= 20.0 < 60.0 <= y_range[1]
        assert host._axis_scale_custom_auto_axes == {"x2", "y2"}
    finally:
        host.close()
