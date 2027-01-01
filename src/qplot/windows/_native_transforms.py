"""qPlot's coordinate-safe mapping for PyQtGraph's native line controls."""

from collections.abc import Callable
from typing import Any

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore
from pyqtgraph.graphicsItems.PlotDataItem import PlotDataset

from qplot.datahandling.complex_data import Quantity
from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.tools.display_precision import coarse_display_scale
from qplot.tools.native_transform_math import _fft_sample_ratio as _fft_sample_ratio

# Keep the existing helper import surface while arithmetic lives separately.
from qplot.tools.native_transform_math import (
    _FFTCoordinatesError,
    _safe_secant,
    centred_trace,
    native_spectrum,
    reduced_line_samples,
)
from qplot.tools.native_transform_math import (
    _interpolate_fft_samples as _interpolate_fft_samples,
)
from qplot.tools.native_transform_math import _safe_difference as _safe_difference
from qplot.tools.native_transform_math import (
    native_fft_coordinate_error as native_fft_coordinate_error,
)
from qplot.tools.plot_csv import TransformedTrace

from ._display_precision import (
    DISPLAY_PRECISION_MESSAGE,
    float_display_loses_distinctions,
)

LINE_DISPLAY_RANGE_MESSAGE = (
    "The line coordinate range cannot be displayed safely. "
    "Recorded samples remain available for CSV export and processing."
)


def physical_trace_samples(
    x: np.ndarray, y: np.ndarray, options: dict,
) -> tuple[np.ndarray, np.ndarray]:
    """Apply native processing, independent of view mapping and reduction."""
    return TransformedTrace(
        np.asarray(x), np.asarray(y), ("", ""), fft=options.get("fftMode", False),
        derivative=options.get("derivativeMode", False),
        phase=options.get("phasemapMode", False),
        subtract_mean=options.get("subtractMeanMode", False),
    ).values()


def log_coordinates(values: np.ndarray) -> np.ndarray:
    """Map physical samples at display precision, leaving gaps outside the domain."""
    with np.errstate(divide="ignore", invalid="ignore"):
        mapped = np.log10(np.asarray(values, dtype=float))
    mapped[~np.isfinite(mapped)] = np.nan
    return mapped


def log_loses_distinctions(visible: np.ndarray) -> bool:
    """Detect collisions after mapping, including non-adjacent revisits."""
    values = np.asarray(visible, dtype=float)
    sites = np.unique(values[(values > 0) & np.isfinite(values)])
    mapped = log_coordinates(sites)
    ties = np.flatnonzero(mapped[1:] == mapped[:-1])
    if not ties.size:
        return False
    # A whole count lost to the logarithm is material even alongside an
    # outlier. Rounded floating revisits on a broad scale need no refusal.
    return coarse_display_scale(float(mapped[0]), float(mapped[-1])) or bool(
        np.any(sites[ties + 1] - sites[ties] >= 1)
    )


class NativePlotDataItem(pg.PlotDataItem):
    """Keep acquisition order while preparing native derivatives and FFTs."""

    sigDisplayChanged = QtCore.pyqtSignal(object)
    display_quantity: Callable[[Any], Quantity] = staticmethod(lambda _: Quantity.SCALAR)
    _datasetMapped: PlotDataset | None
    _adsLastValue: int
    _qplot_fft_error: str | None = None
    _qplot_precision_error: str | None = None

    def setLogMode(self, xState: bool, yState: bool):
        previous = tuple(self.opts["logMode"])
        super().setLogMode(xState, yState)
        # The native setter updates the curve without a data-change signal.
        # Notify the precision overlay and averages even on fixed axes.
        if previous != (xState, yState):
            self.sigDisplayChanged.emit(self)

    def clear(self):
        self._qplot_range_dataset = None
        self._qplot_clip_dataset = None
        super().clear()

    def axisDataBounds(self, ax, frac=1.0, orthoRange=None):
        """Keep rejected mapped bounds available to qPlot's axis preflight."""
        if self._qplot_precision_error != LINE_DISPLAY_RANGE_MESSAGE or self._datasetMapped is None:
            return self.dataBounds(ax, frac, orthoRange)
        # Hidden painting children report no bounds. Measure the processed
        # samples in an unattached item so autoscale can reject the actual
        # range without installing unsafe data on a scene renderer.
        mapped = self._datasetMapped
        bounds_item = pg.PlotCurveItem(
            x=mapped.x, y=mapped.y, pen=self.opts["pen"],
            shadowPen=self.opts["shadowPen"], fillLevel=self.opts["fillLevel"],
            stepMode=self.opts["stepMode"],
        )
        return bounds_item.dataBounds(ax, frac, orthoRange)

    def viewChanged(self, view, oldView):
        super().viewChanged(view, oldView)
        self._watch_display_range(view if isinstance(view, pg.ViewBox) else None)

    def _watch_display_range(self, viewbox):
        prior = getattr(self, "_qplot_range_viewbox", None)
        if prior is viewbox:
            return
        if prior is not None:
            try:
                prior.sigTransformChanged.disconnect(self._schedule_display_range_check)
            except (RuntimeError, TypeError):
                # A replaced or deleted viewbox needs no further transform-signal
                # disconnection.
                pass
        self._qplot_range_viewbox = viewbox
        timer = getattr(self, "_qplot_range_timer", None)
        if timer is not None:
            timer.stop()
        self._qplot_view_range_rejected = False
        if viewbox is not None:
            if not hasattr(self, "_qplot_range_timer"):
                self._qplot_range_timer = QtCore.QTimer(self)
                self._qplot_range_timer.setSingleShot(True)
                self._qplot_range_timer.timeout.connect(self._check_display_range)
            viewbox.sigTransformChanged.connect(self._schedule_display_range_check)
            self._schedule_display_range_check()

    def _schedule_display_range_check(self, *_args):
        if not self._qplot_range_timer.isActive():
            self._qplot_range_timer.start(0)

    def _check_display_range(self):
        # Mixed plots finish mirroring their axis owners after range signals.
        # Inspect the composed drawing transform on the next event-loop turn.
        if not isinstance(self.getViewBox(), pg.ViewBox):
            return
        transform = self.sceneTransform()
        previous = self._qplot_precision_error
        self._qplot_view_range_rejected = not bool(np.all(np.isfinite((
            transform.m11(), transform.m12(), transform.m13(),
            transform.m21(), transform.m22(), transform.m23(),
            transform.m31(), transform.m32(), transform.m33(),
        ))))
        self._getDisplayDataset()
        if previous != self._qplot_precision_error:
            self.updateItems(styleUpdate=False)
            self.sigDisplayChanged.emit(self)

    def _mapped_range_is_displayable(self, dataset, viewbox):
        # Cache extrema with the mapped dataset, not the viewport. Resizing
        # and mouse movement must not repeatedly scan a large acquired trace.
        if getattr(self, "_qplot_range_dataset", None) is not dataset:
            x, y = dataset.x, dataset.y
            if x.shape == y.shape:
                paired = numeric_isfinite(x) & numeric_isfinite(y)
                x, y = x[paired], y[paired]
            span_values = []
            for values in (x, y):
                numeric = np.asarray(values, dtype=float)
                finite = numeric[np.isfinite(numeric)]
                span_values.append(float(np.max(finite)) - float(np.min(finite)) if finite.size else 0.)
            self._qplot_range_spans = np.asarray(span_values)
            self._qplot_range_dataset = dataset
        spans = self._qplot_range_spans
        pixels = np.array([max(1., viewbox.width()), max(1., viewbox.height())])
        with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
            return bool(np.all(np.isfinite(spans))
                        and np.all(np.isfinite(pixels[spans > 0] / spans[spans > 0])))

    def viewRangeChanged(self, vb=None, ranges=None, changed=None):
        if not isinstance(self.getViewBox(), pg.ViewBox):
            # Axis reassignment briefly leaves the trace in the scene alone.
            # GraphicsItem then reports the GraphicsView, which lacks native
            # clipping's axis API. Reattachment rebuilds the display normally.
            self._datasetDisplay = None
            self._watch_display_range(None)
            return
        super().viewRangeChanged(vb, ranges, changed)
        self.sigDisplayChanged.emit(self)

    def _precision_checked_samples(self, x, y):
        self._qplot_precision_error = None
        if not any(self.opts["logMode"]) and all(values.dtype.kind not in "iuO"
               and not (values.dtype.kind == "f" and values.dtype.itemsize > 8)
               for values in (x, y)):
            return x, y
        # Only paired finite samples can be drawn. Derivatives and phase maps
        # can leave an exact coordinate opposite a missing slope; its rounded
        # position must not reject unrelated finite plotted samples.
        visible_x, visible_y = x, y
        if x.shape == y.shape:
            paired = numeric_isfinite(x) & numeric_isfinite(y)
            for values, logarithmic in zip((x, y), self.opts["logMode"], strict=True):
                if logarithmic:
                    # Log mapping also hides nonpositive samples. Compare only
                    # finite partners: Decimal NaN comparisons can raise.
                    paired[paired] &= values[paired] > 0
            visible_x, visible_y = x[paired], y[paired]
        # Centre-step plots supply N+1 edges and N values. Keep their existing
        # conservative precision check without inventing sample pairings.
        if (float_display_loses_distinctions(visible_x)
                or float_display_loses_distinctions(visible_y)):
            self._qplot_precision_error = DISPLAY_PRECISION_MESSAGE
            return np.array([], dtype=float), np.array([], dtype=float)
        for values, logarithmic in zip((visible_x, visible_y), self.opts["logMode"], strict=True):
            if logarithmic and log_loses_distinctions(values):
                self._qplot_precision_error = (
                    "Distinct values coincide on a logarithmic axis. Use a linear axis to inspect them."
                )
                return np.array([], dtype=float), np.array([], dtype=float)
        return x, y

    def _fourierTransform(self, x, y, *, subtract_mean=False):
        """Share the exact native FFT arithmetic with numeric exports."""
        self._qplot_fft_error = None
        self.opts["fftResampled"] = False
        try:
            spectrum = native_spectrum(x, y, subtract_mean=subtract_mean)
            self.opts["fftResampled"] = spectrum.resampled
            return spectrum.frequencies, spectrum.magnitudes
        except _FFTCoordinatesError as error:
            self._qplot_fft_error = str(error)
            return np.array([], dtype=float), np.array([], dtype=float)

    def _getDisplayDataset(self) -> PlotDataset | None:
        if self._datasetMapped is None:
            # New data or processing can restore a representable range. Let
            # native autorange consume those bounds before settled validation.
            self._qplot_view_range_rejected = False
            self._qplot_clip_dataset = None
        if self._qplot_precision_error == LINE_DISPLAY_RANGE_MESSAGE:
            self._qplot_precision_error = None
        dataset = self._get_mapped_display_dataset()
        if getattr(self, "_qplot_range_dataset", None) is not self._datasetMapped:
            self._qplot_range_dataset = None
        viewbox = self.getViewBox()
        if not isinstance(viewbox, pg.ViewBox):
            viewbox = None
        self._watch_display_range(viewbox)
        if dataset is None or viewbox is None or self._qplot_precision_error:
            return dataset
        mapped = self._datasetMapped
        if (getattr(self, "_qplot_view_range_rejected", False)
                or (mapped is not None and not self._mapped_range_is_displayable(mapped, viewbox))):
            self._qplot_precision_error = LINE_DISPLAY_RANGE_MESSAGE
            return None
        return dataset

    def _get_coordinate_safe_display_dataset(self) -> PlotDataset | None:
        """Use native viewport slicing only for ordered mapped coordinates."""
        clipping = self.opts["clipToView"]
        downsample, auto = self.opts["downsample"], self.opts["autoDownsample"]
        reducing = downsample > 1 or auto
        if self._dataset is None or not (clipping or reducing):
            return super()._getDisplayDataset()
        method = self.opts["downsampleMethod"]
        limit = self.opts["dynamicRangeLimit"]
        previous = self._datasetDisplay
        try:
            # Retain PyQtGraph's viewport margin and automatic group size,
            # but bypass its whole-block reducers and pre-aggregation Y clamp.
            if reducing and (self.display_quantity(self) is Quantity.DIRECTION
                             or isinstance(self.opts["connect"], np.ndarray)):
                self.opts["downsample"], self.opts["autoDownsample"] = 1, False
                reducing = False
            grouped = reducing and method in ("peak", "mean")
            if grouped:
                self.opts["downsampleMethod"] = None
                self.opts["dynamicRangeLimit"] = None
            if self._datasetMapped is None:
                dataset = super()._getDisplayDataset()
                if self._datasetMapped is None or not (clipping or reducing):
                    return dataset
            mapped = self._datasetMapped
            if self._qplot_clip_dataset is not mapped:
                x = mapped.x
                finite_x = bool(np.all(numeric_isfinite(x)))
                self._qplot_clip_ordered = finite_x and bool(np.all(x[1:] >= x[:-1]))
                self._qplot_has_gaps = not finite_x or not np.all(numeric_isfinite(mapped.y))
                self._qplot_clip_dataset = mapped
                if (clipping and not self._qplot_clip_ordered) or (reducing and self._qplot_has_gaps):
                    self._datasetDisplay = None
            # PyQtGraph bisects X assuming increasing order. A stride may
            # skip missing Y, and mean/peak select one X per block even
            # when a different sample has no valid coordinate.
            self.opts["clipToView"] = clipping and self._qplot_clip_ordered
            if reducing and self._qplot_has_gaps:
                self.opts["downsample"], self.opts["autoDownsample"] = 1, False
            dataset = super()._getDisplayDataset()
            # Auto estimates a group from the current view, which can still
            # be in the previous domain. Fewer than two groups leave no X
            # span for autoscale. Retry at full-trace pixel density, keeping
            # the selected method and the mapped samples.
            if self.opts["autoDownsample"] and 1 < len(mapped.x) < 2 * self._adsLastValue:
                view = self.getViewBox()
                if view is not None:
                    target = max(2., view.width() * self.opts["autoDownsampleFactor"])
                    self._adsLastValue = max(1, int((len(mapped.x) - 1) / target))
                    self.opts["downsample"], self.opts["autoDownsample"] = self._adsLastValue, False
                    self._datasetDisplay = None
                    dataset = super()._getDisplayDataset()
            if (grouped and dataset is not None and dataset is not previous
                    and not self._qplot_has_gaps):
                group = self._adsLastValue if self.opts["autoDownsample"] else self.opts["downsample"]
                if group > 1:
                    x, y = reduced_line_samples(dataset.x, dataset.y, group, method)
                    dataset = self._datasetDisplay = PlotDataset(x, y)
            if grouped and dataset is not None and limit is not None:
                return self._limit_display_range(dataset, mapped, limit)
            return dataset
        finally:
            self.opts["downsampleMethod"] = method
            self.opts["dynamicRangeLimit"] = limit
            self.opts["clipToView"] = clipping
            self.opts["downsample"], self.opts["autoDownsample"] = downsample, auto

    def _limit_display_range(self, dataset: PlotDataset, mapped: PlotDataset, limit: float) -> PlotDataset:
        """Apply PyQtGraph's Y limit after grouping, leaving the cached samples intact."""
        view = self.getViewBox()
        if view is None:
            return dataset
        rect = view.viewRect()
        height = rect.height()
        bounds = mapped.dataRect()
        if (bounds is None or height <= 0 or bounds.bottom() < rect.top() or bounds.top() > rect.bottom()
                or bounds.height() <= 2 * self.opts["dynamicRangeHyst"] * limit * height):
            return dataset
        # In view coordinates bottom is the larger Y. A more distant point
        # can make Qt discard the entire path, even at a group size of one.
        y = np.clip(dataset.y, rect.bottom() - limit * height, rect.top() + limit * height)
        return PlotDataset(dataset.x, y, dataset.xAllFinite, dataset.yAllFinite, dataset.connect)

    def _get_mapped_display_dataset(self) -> PlotDataset | None:
        # Isolate the private PyQtGraph mapping hook here. Seed only the mapped
        # cache; upstream still owns clipping, automatic group size, curve
        # updates and cache invalidation through its ordinary native setters.
        source = self._dataset
        if source is None:
            self._qplot_precision_error = None
        if source is not None and self._datasetMapped is None:
            centre = self.opts["subtractMeanMode"] and source.y.dtype.kind in "biufO"
            if self.opts["derivativeMode"] or self.opts["phasemapMode"]:
                # Native derivative/phase mapping uses original samples,
                # overriding mean subtraction and (in phase mode) FFT. Phase
                # mode replaces both coordinates, so FFT/log-X must not
                # discard its first sample.
                x = source.y[:-1] if self.opts["phasemapMode"] else source.x[:-1]
                y = _safe_secant(source.x, source.y)
            elif centre and self.opts["fftMode"]:
                x, y = self._fourierTransform(source.x, source.y, subtract_mean=True)
                if self.opts["logMode"][0]:
                    x, y = x[1:], y[1:]
            elif centre:
                x, y = source.x, centred_trace(source.y)
            elif source.y.dtype.kind == "O" or source.x.dtype.kind == "O":
                # PyQtGraph's painter cannot call isfinite on object cells.
                # Keep the original dataset exact for CSV/cursor access and
                # map only the on-screen values to float.
                x = source.x
                y = source.y
                if self.opts["fftMode"]:
                    x, y = self._fourierTransform(x, y)
                    if self.opts["logMode"][0]:
                        x, y = x[1:], y[1:]
            elif any(self.opts["logMode"]) and not self.opts["fftMode"]:
                x, y = source.x, source.y
            else:
                # Upstream retains dense integer samples until QPainter
                # converts them to doubles. Reject only conversions that
                # merge distinct values, keeping originals for processing.
                self._qplot_precision_error = None
                if not self.opts["fftMode"]:
                    x, y = self._precision_checked_samples(source.x, source.y)
                    if self._qplot_precision_error:
                        self._datasetMapped = PlotDataset(x, y)
                return self._get_coordinate_safe_display_dataset()
            x, y = self._precision_checked_samples(x, y)
            if x.dtype.kind == "O":
                x = x.astype(np.float64)
            if y.dtype.kind == "O":
                y = y.astype(np.float64)
            log_x, log_y = self.opts["logMode"]
            self._datasetMapped = PlotDataset(
                log_coordinates(x) if log_x else x,
                log_coordinates(y) if log_y else y,
            )
        return self._get_coordinate_safe_display_dataset()
