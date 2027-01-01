"""Publish averages of visible measurements in physical coordinates."""

from collections.abc import Callable
from functools import partial
from typing import Any

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from qplot.datahandling.complex_data import Quantity
from qplot.tools.trace_average import physical_average

from ._fenced_work import quietly
from ._native_transforms import NativePlotDataItem, physical_trace_samples
from ._plot_data_viewbox import coordinate_viewbox
from ._plot_transform_labels import displays_spectrum


def draws_pen(value: Any) -> bool:
    if value is None:
        return False
    pen = value if isinstance(value, QtGui.QPen) else pg.mkPen(value)
    return pen.style() != QtCore.Qt.PenStyle.NoPen and pen.color().alpha() > 0


def visible_trace(curve: pg.PlotDataItem) -> bool:
    """Use the same drawn contributors for figures, annotation and means."""
    if not isinstance(curve, pg.PlotDataItem):
        # Standalone plugin curves need not implement Qt graphics effects.
        visible = getattr(curve, "isVisible", None)
        return bool(visible()) if callable(visible) else True
    if not curve.isVisible() or curve.effectiveOpacity() <= 0:
        return False
    effect = curve.graphicsEffect()
    if isinstance(effect, QtWidgets.QGraphicsOpacityEffect) and effect.isEnabled() and effect.opacity() == 0:
        return False
    options = curve.opts
    # PyQtGraph represents a disabled line by a QPen with style NoPen.
    if draws_pen(options["pen"]):
        return True
    if options["symbol"] is None or not np.any(np.asarray(options["symbolSize"]) > 0):
        return False
    brush = pg.mkBrush(options["symbolBrush"])
    return (draws_pen(options["symbolPen"]) or
            (brush.style() != QtCore.Qt.BrushStyle.NoBrush and brush.color().alpha() > 0))


class _AveragePlotDataItem(NativePlotDataItem):
    """Apply only display controls to the already transformed physical mean."""

    def __init__(self, quantity: Quantity):
        super().__init__()
        self.display_quantity = lambda _: quantity


def is_native_source_curve(item: object) -> bool:
    """Generated averages are render results, never transform/validation inputs."""
    return isinstance(item, pg.PlotDataItem) and not isinstance(item, _AveragePlotDataItem)


class NativePlotItem(pg.PlotItem):
    """Group measured traces, then publish each physical mean as one result."""

    averageChanged = QtCore.pyqtSignal()
    sourceVisibilityChanged = QtCore.pyqtSignal()
    average_units: Callable[[Any], tuple[str, str]] = staticmethod(lambda _: ("", ""))
    average_quantity: Callable[[Any], Quantity] = staticmethod(lambda _: Quantity.SCALAR)
    average_error: str = ""
    _qplot_recomputing_averages = False
    avgCurves: dict[tuple, list[Any]]
    _qplot_average_display_sources: tuple[tuple[Any, Any, Any], ...]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._qplot_average_display_sources = ()
        self._skipped: set[Any] = set()
        self._set_average_error("")
        self.ctrl.forgetTracesCheck.hide()
        self.ctrl.forgetTracesCheck.setEnabled(False)
        self.ctrl.maxTracesCheck.setToolTip("Limit the number of traces drawn from those marked visible in Plot settings.")
        self.ctrl.meanRadio.setText("Mean (except wrapped phase)")
        self.ctrl.meanRadio.setToolTip(
            "Show each group's arithmetic mean at its middle sample, in display coordinates. "
            "On a log Y axis this represents a geometric mean. Wrapped phase stays at full resolution."
        )
        self.ctrl.peakRadio.setToolTip(
            "Keep each group's minimum and maximum at their measured positions, including the last partial group."
        )
        # An owned timer is cancelled with the plot's QObject, including a
        # close before the queued display update reaches the event loop.
        self._qplot_average_refresh_timer = QtCore.QTimer(self)
        self._qplot_average_refresh_timer.setSingleShot(True)
        self._qplot_average_refresh_timer.timeout.connect(self._refresh_view_averages)

    hidden_traces: Callable[[], set[Any]] = staticmethod(set)

    def apply_trace_visibility(self, curve: pg.PlotDataItem, visible: bool) -> None:
        """Editing an axis or style must leave unrelated curves alone."""
        if self.ctrl.maxTracesCheck.isChecked():
            self.updateDecimation()
        else:
            curve.setVisible(visible)

    def _handle_max_traces_toggle(self, check_state):
        # PyQtGraph normally calls show() on every curve when unchecked.
        if check_state:
            self.updateDecimation()
        else:
            self._limit_visible_traces(len(self.curves))

    def updateDecimation(self):
        if self.ctrl.maxTracesCheck.isChecked():
            self._limit_visible_traces(self.ctrl.maxTracesSpin.value())

    def _limit_visible_traces(self, remaining: int) -> None:
        """Apply a temporary limit without changing the saved contributor set."""
        hidden = self.hidden_traces()
        for curve in reversed(self.curves):
            visible = remaining > 0 and curve not in hidden
            curve.setVisible(visible)
            if visible:
                remaining -= 1

    def addItem(self, item, *args, **kwargs):
        if is_native_source_curve(item) and item not in self.items:
            if isinstance(item, NativePlotDataItem):
                item.display_quantity = self.average_quantity
            if "skipAverage" in kwargs:
                self._skipped.add(item)
            super().addItem(item, *args, **kwargs)
            item.sigPlotChanged.connect(self.recomputeAverages)
            item.visibleChanged.connect(self._visibility_changed)
            item.opacityChanged.connect(self._visibility_changed)
            display_changed = getattr(item, "sigDisplayChanged", None)
            if display_changed is not None:
                display_changed.connect(self._queue_view_averages)
        else:
            super().addItem(item, *args, **kwargs)

    def _disconnect_curve(self, item: pg.PlotDataItem) -> None:
        self._skipped.discard(item)
        for signal, slot in (
            (item.sigPlotChanged, self.recomputeAverages),
            (item.visibleChanged, self._visibility_changed),
            (item.opacityChanged, self._visibility_changed),
            (getattr(item, "sigDisplayChanged", None), self._queue_view_averages),
        ):
            if signal is not None:
                quietly(partial(signal.disconnect, slot), "Disconnecting curve signal failed", __name__)

    def removeItem(self, item):
        source = is_native_source_curve(item) and item in self.items
        if source:
            self._disconnect_curve(item)
        super().removeItem(item)
        if source:
            self.recomputeAverages()

    def retire_trace(self, item: pg.PlotDataItem) -> None:
        """Never let Max Traces restore a measurement after its lease ends."""
        try:
            self.removeItem(item)
        except Exception:
            if item in self.items:
                # The normal removal path failed before reaching PyQtGraph.
                self._disconnect_curve(item)
                quietly(partial(super().removeItem, item), "Removing retired curve failed", __name__)
            # PyQtGraph drops items and dataItems before asking the view box
            # to detach the item. On failure it can still be in curves.
            if item in self.curves:
                self.curves.remove(item)
                # Restore any surviving trace hidden by the previous limit.
                quietly(self.updateDecimation, "Restoring visible curves failed", __name__)
                quietly(self.updateParamList, "Restoring curve parameters failed", __name__)
            quietly(item.hide, "Hiding retired trace failed", __name__)
            quietly(self.refresh_contributors, "Refreshing trace contributors failed", __name__)
            raise

    def clear(self):
        # Removing every source is one action. Intermediate averages cannot
        # be displayed and can otherwise stall clearing a large grouped plot.
        recomputing = self._qplot_recomputing_averages
        self._qplot_recomputing_averages = True
        try:
            self._remove_averages()
            super().clear()
        finally:
            self._qplot_recomputing_averages = recomputing
        self._qplot_average_display_sources = ()
        self._qplot_average_refresh_timer.stop()

    def _visibility_changed(self) -> None:
        self.sourceVisibilityChanged.emit()
        self.refresh_contributors()

    def refresh_contributors(self) -> None:
        """Refresh contributors after changing visibility, style or axis assignments."""
        if self.ctrl.averageGroup.isChecked():
            self.recomputeAverages()
        else:
            self.averageChanged.emit()

    def _set_average_error(self, error):
        self.average_error = error
        self.ctrl.averageGroup.setTitle("Average unavailable" if error else "Average")
        self.ctrl.averageGroup.setToolTip(error or (
            "Mean of visible traces at matching physical coordinates (circular for phase), "
            "before log scaling and display downsampling. Missing partners leave gaps."
        ))

    def avgToggled(self, enabled):
        super().avgToggled(enabled)
        if not enabled:
            self._set_average_error("")
        self.averageChanged.emit()

    def addAvgCurve(self, curve):
        # PyQtGraph requests an incremental addition, which cannot validate
        # the complete set after a refusal or a change of visibility.
        if is_native_source_curve(curve):
            self._rebuild_averages()

    def recomputeAverages(self, *_args):
        if not self.ctrl.averageGroup.isChecked():
            self._qplot_average_display_sources = ()
            return
        self._rebuild_averages()

    def _remove_averages(self):
        for _count, average in self.avgCurves.values():
            view = coordinate_viewbox(average.getViewBox())
            if view is not None:
                view.removeItem(average)
        self.avgCurves = {}

    def _rebuild_averages(self):
        if self._qplot_recomputing_averages:
            return
        self._qplot_recomputing_averages = True
        try:
            self._remove_averages()
            self._qplot_average_display_sources = self._average_display_sources()
            groups: dict[tuple, list[Any]] = {}
            for curve, available, _ in self._qplot_average_display_sources:
                key = self._group_key(curve)
                if key is None:
                    continue
                if not available:
                    self._set_average_error("A visible trace has no displayable samples.")
                    return
                groups.setdefault(key, []).append(curve)
            try:
                means = {key: self._physical_mean(curves) for key, curves in groups.items()}
            except (ValueError, ArithmeticError) as error:
                self._set_average_error(str(error))
                return
            self._set_average_error("")
            for key, (x, y, quantity) in means.items():
                curves = groups[key]
                average = _AveragePlotDataItem(quantity)
                average.setPen(self.avgPen)
                average.setShadowPen(self.avgShadowPen)
                average.setZValue(100)
                # Register only with the drawing view. Generated curves must
                # never displace measurements under Max Traces or enter CSV.
                view = coordinate_viewbox(curves[0].getViewBox())
                (view if isinstance(view, pg.ViewBox) else self.vb).addItem(average)
                opts = curves[0].opts
                average.setDynamicRangeLimit(opts["dynamicRangeLimit"])
                average.setLogMode(*opts["logMode"])
                average.setClipToView(opts["clipToView"])
                average.setDownsampling(opts["downsample"], opts["autoDownsample"], opts["downsampleMethod"])
                average.setData(x, y, connect="finite")
                self.avgCurves[key] = [len(curves), average]
            self.replot()
        finally:
            self._qplot_recomputing_averages = False
            self.averageChanged.emit()

    def _physical_mean(self, curves):
        first = curves[0]
        units = self.average_units(first)
        quantity = self.average_quantity(first)
        traces = []
        for curve in curves:
            if self.average_units(curve) != units:
                raise ValueError("X and Y units must match across all visible traces.")
            if self.average_quantity(curve) != quantity:
                raise ValueError("Visible traces must represent the same kind of quantity.")
            if coordinate_viewbox(curve.getViewBox()) is not coordinate_viewbox(first.getViewBox()):
                raise ValueError("Assign the visible traces to the same pair of axes.")
            x, y = curve.getOriginalDataset()
            traces.append(physical_trace_samples(x, y, curve.opts))
        x, y = physical_average(traces, quantity=quantity)
        if displays_spectrum(first.opts) and first.opts["logMode"][0]:
            x, y = x[1:], y[1:]
        return x, y, quantity

    def _average_display_sources(self):
        # Data changes use sigPlotChanged. A viewport change only needs a
        # rebuild if it changed availability or the mapping controls. The
        # average item handles its own view clipping and downsampling.
        sources = []
        for curve in self.curves:
            if not is_native_source_curve(curve) or curve in self._skipped or not visible_trace(curve):
                continue
            x, y = curve.getData()
            available = x is not None and y is not None and len(y) > 0
            opts = curve.opts
            controls = (
                opts["fftMode"], opts["derivativeMode"], opts["phasemapMode"], opts["subtractMeanMode"],
                tuple(opts["logMode"]), opts["dynamicRangeLimit"], opts["clipToView"],
                opts["downsample"], opts["autoDownsample"], opts["downsampleMethod"],
            )
            sources.append((curve, available, controls))
        return tuple(sources)

    def _queue_view_averages(self, *_args):
        if (self.ctrl.averageGroup.isChecked()
                and not self._qplot_average_refresh_timer.isActive()):
            self._qplot_average_refresh_timer.start(0)

    def _refresh_view_averages(self):
        if not self.ctrl.averageGroup.isChecked():
            return
        if self._average_display_sources() == self._qplot_average_display_sources:
            return
        self.recomputeAverages()

    def _group_key(self, curve):
        removed: list[str] = []
        retained: list[str] = []
        for index in range(self.ctrl.avgParamList.count()):
            item = self.ctrl.avgParamList.item(index)
            target = removed if item.checkState() == QtCore.Qt.CheckState.Checked else retained
            target.append(str(item.text()))
        if self.ctrl.avgParamList.count() and not removed:
            return
        params = {
            ".".join(key) if isinstance(key, tuple) else key: value
            for key, value in self.itemMeta.get(curve, {}).items()
        }
        for key in removed:
            params.pop(key, None)
        for key in retained:
            params.setdefault(key, None)
        return tuple(params.items())
