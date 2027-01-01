from collections.abc import Callable, Mapping
from math import gcd, isfinite
from os import path
from typing import TYPE_CHECKING, Any, cast, final

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw

from qplot._number_formatting import (
    cursor_field_width,
    format_cursor_number,
    format_number,
)
from qplot.datahandling.file_identity import DatabaseInstance
from qplot.datahandling.readonly import snapshot_may_be_incomplete
from qplot.tools import (
    unpack_param,
)

from ._axis_ticks import _configure_major_ticks
from ._commands import (
    COMMAND_ID_PROPERTY,
    bind_panel_toggle,
    command_spec,
    command_with_status,
    create_action,
)
from ._complex_plots import (
    apply_complex_preference,
    reformat_cursor_values,
    set_cursor_value,
)
from ._dataset_handle import INCOMPLETE_VIEW_WARNING, DatasetKey, TraceKey
from ._dataset_registry import DatasetView, retained_database_instances
from ._dragdrop import (
    preview_drop_is_compatible,
    run_preview_payloads_from_mime,
)
from ._export_paths import register_database_source_owner
from ._export_sources import database_observations
from ._export_tasks import cancel_owner_exports
from ._help import add_help_menu
from ._native_averaging import NativePlotItem, is_native_source_curve
from ._native_transforms import LINE_DISPLAY_RANGE_MESSAGE, native_fft_coordinate_error
from ._plot1d_snap import _line_snap_data
from ._plot_annotation import PlotAnnotationMixin
from ._plot_axis_scaling import (
    PlotAxisScalingMixin,
    _PowerScaledAxisItem,
)
from ._plot_chrome import install_plot_chrome
from ._plot_cursor_hover import PlotCursorHoverMixin
from ._plot_export import PlotExportMixin
from ._plot_feedback import PlotWindowFeedbackMixin
from ._plot_host import PlotSourceActions
from ._plot_marquee import PlotMarqueeMixin
from ._plot_refresh import PlotRefreshMixin
from ._plot_state import PlotStateOverlay
from ._plot_status import PlotStatusWidget
from ._plot_tiling import plot_tile_size
from ._plot_title import assign_plot_title
from ._plot_transform_labels import native_axis_quantities
from ._preferences import (
    AXIS_MAJOR_TICK_COUNT_KEY,
    CURSOR_SIGNIFICANT_FIGURES_KEY,
    PreferencesDialog,
    create_preferences_action,
)
from ._refresh_interval import (
    DEFAULT_REFRESH_RATE_KEY,
    RefreshIntervalSpinBox,
    connect_refresh_interval_edits,
    refresh_interval_value,
    refresh_milliseconds,
    remember_refresh_interval,
    set_refresh_interval,
)
from ._signal_blocking import blocked_signals
from ._small_dialogs import confirm_action
from ._subplots import custom_viewbox
from ._widgets import (
    QDock_context,
    expandingComboBox,
    operations_widget,
)
from ._window_controls import (
    add_application_quit_action,
    add_standard_window_controls,
    main_window_for,
    pending_export_message,
    window_is_retired,
)

if TYPE_CHECKING:
    import qcodes

    import qplot
    from qplot.tools.operation_registry import OperationKind
    from qplot.tools.plot_result import PlotLoadResult

    from ._plot_refresh_ui import PlotWorkerRegistry


_A4_LANDSCAPE_PLOT_AREA_SIZE = QtCore.QSize(1123, 794)
_A4_PORTRAIT_PLOT_AREA_SIZE = QtCore.QSize(794, 1123)
_POWERPOINT_STANDARD_PLOT_AREA_SIZE = QtCore.QSize(960, 720)
_POWERPOINT_WIDESCREEN_PLOT_AREA_SIZE = QtCore.QSize(1280, 720)
_SQUARE_PLOT_AREA_SIZE = QtCore.QSize(850, 850)
_PLOT_AREA_RESIZE_PRESETS = (
    (
        "A4 landscape",
        "resizePlotAreaA4LandscapeAction",
        _A4_LANDSCAPE_PLOT_AREA_SIZE,
        ),
    (
        "A4 portrait",
        "resizePlotAreaA4PortraitAction",
        _A4_PORTRAIT_PLOT_AREA_SIZE,
        ),
    (
        "PowerPoint standard",
        "resizePlotAreaPowerPointStandardAction",
        _POWERPOINT_STANDARD_PLOT_AREA_SIZE,
        ),
    (
        "PowerPoint widescreen",
        "resizePlotAreaPowerPointWidescreenAction",
        _POWERPOINT_WIDESCREEN_PLOT_AREA_SIZE,
        ),
    (
        "Square",
        "resizePlotAreaSquareAction",
        _SQUARE_PLOT_AREA_SIZE,
        ),
    )


class _PlotAreaSizeDialog(qtw.QDialog):
    """Enter canvas dimensions without resizing the plot until acceptance."""

    def __init__(self, size: QtCore.QSize, parent: qtw.QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("Custom plot canvas size")
        layout = qtw.QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        dimensions = qtw.QHBoxLayout()
        dimensions.setSpacing(6)
        self.width_spin = qtw.QSpinBox(self)
        self.height_spin = qtw.QSpinBox(self)
        for name, spin, value in (
            ("Width", self.width_spin, size.width()),
            ("Height", self.height_spin, size.height()),
        ):
            label = qtw.QLabel(f"&{name}", self)
            label.setBuddy(spin)
            dimensions.addWidget(label)
            spin.setRange(1, 20_000)
            spin.setSuffix(" px")
            spin.setValue(max(1, value))
            spin.setKeyboardTracking(False)
            spin.setAccessibleName(f"Plot area {name.lower()}")
            spin.setToolTip(
                f"{name} of the plot area in pixels, excluding toolbars and window borders."
            )
            dimensions.addWidget(spin, 1)
        layout.addLayout(dimensions)
        self.lock_ratio = qtw.QCheckBox("Lock aspect ratio", self)
        self.lock_ratio.setToolTip(
            "Keep the current width-to-height ratio, rounded to whole pixels. "
            "Clear this to change width and height independently."
        )
        self.lock_ratio.setChecked(True)
        self._ratio_lock_changed(True)
        self.lock_ratio.toggled.connect(self._ratio_lock_changed)
        layout.addWidget(self.lock_ratio)
        self.width_spin.valueChanged.connect(
            lambda value: self._dimension_changed(value, width=True),
        )
        self.height_spin.valueChanged.connect(
            lambda value: self._dimension_changed(value, width=False),
        )
        self.buttons = qtw.QDialogButtonBox(
            qtw.QDialogButtonBox.StandardButton.Ok | qtw.QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        resize_button = self.buttons.button(qtw.QDialogButtonBox.StandardButton.Ok)
        assert resize_button is not None
        resize_button.setText("Resize")
        resize_button.setDefault(True)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        button_width = max(button.sizeHint().width() for button in self.buttons.buttons())
        for button in self.buttons.buttons():
            button.setMinimumWidth(button_width)
        layout.addWidget(self.buttons)
        self.width_spin.setFocus()
        self.width_spin.selectAll()

    def plot_area_size(self) -> QtCore.QSize:
        return QtCore.QSize(self.width_spin.value(), self.height_spin.value())

    def _ratio_lock_changed(self, locked: bool) -> None:
        if locked:
            self._ratio_size = self.plot_area_size()
            width, height = self._ratio_size.width(), self._ratio_size.height()
            divisor = gcd(width, height)
            self.lock_ratio.setText(f"Lock aspect ratio ({width // divisor}:{height // divisor})")
        else:
            self.lock_ratio.setText("Lock aspect ratio")

    def _dimension_changed(self, value: int, *, width: bool) -> None:
        if not self.lock_ratio.isChecked():
            return
        edited, other = ((self.width_spin, self.height_spin) if width
                         else (self.height_spin, self.width_spin))
        factor = (self._ratio_size.height() / self._ratio_size.width() if width
                  else self._ratio_size.width() / self._ratio_size.height())
        proposed = round(value * factor)
        bounded = max(other.minimum(), min(other.maximum(), proposed))
        # If a linked dimension reaches its bound, bring the edited dimension
        # back into range too, rather than silently stretching the canvas.
        if bounded != proposed:
            value = round(bounded / factor)
        with QtCore.QSignalBlocker(edited), QtCore.QSignalBlocker(other):
            edited.setValue(value)
            other.setValue(bounded)


def _plot_area_size_icon(size):
    """
    Builds a small aspect-ratio preview icon for plot-area resize presets.

    """
    pixmap = QtGui.QPixmap(28, 18)
    pixmap.fill(QtCore.Qt.GlobalColor.transparent)

    bounds = QtCore.QSizeF(22, 14)
    aspect = size.width() / size.height()
    bounds_aspect = bounds.width() / bounds.height()
    if aspect >= bounds_aspect:
        width = bounds.width()
        height = width / aspect
    else:
        height = bounds.height()
        width = height * aspect

    rect = QtCore.QRectF(
        (pixmap.width() - width) / 2,
        (pixmap.height() - height) / 2,
        width,
        height,
        )

    painter = QtGui.QPainter(pixmap)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    painter.setPen(QtGui.QPen(QtGui.QColor(70, 70, 70), 1))
    painter.setBrush(QtGui.QColor(120, 150, 200, 70))
    painter.drawRect(rect)
    painter.end()

    return QtGui.QIcon(pixmap)


class _CursorField(qtw.QLabel):
    """Keep full text for copying and precision changes, even in a compact row."""

    changed = QtCore.pyqtSignal()
    reserved_width = 0

    def setText(self, text):
        if text != self.text():
            super().setText(text)
            self.changed.emit()

    def clear(self):
        self.setText("")

    def full_width(self):
        return max(self.reserved_width, self.fontMetrics().horizontalAdvance(self.text()) + 2)

    def display_text(self):
        if self.fontMetrics().horizontalAdvance(self.text()) > self.width():
            return "…"
        return self.text()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setPen(self.palette().windowText().color())
        painter.drawText(self.rect(), self.alignment(), self.display_text())


class _CursorReadout(qtw.QWidget):
    """Reserve room for the run and each separator before fitting whole numbers."""

    def __init__(self, labels):
        super().__init__()
        self.content = qtw.QWidget(self)
        self.content.installEventFilter(self)
        self.labels = labels
        self.description = ""

    def setToolTip(self, text):
        self.description = text
        self.update_fields()

    def update_fields(self):
        index = self.labels.get("index")
        fields = [label for key, label in self.labels.items() if key != "index" and not label.isHidden()]
        values = [label.text().strip() for label in fields]
        text = self.description
        if index is not None and any(values):
            text += f"\nCurrent: {index.text()} ({', '.join(values)})"
        super().setToolTip(text)
        self._align_content()
        self.updateGeometry()

    def _widths(self):
        fields = [label for key, label in self.labels.items() if key != "index" and not label.isHidden()]
        fixed = sum(label.minimumWidth() for label in self.content.findChildren(qtw.QLabel)
                    if label not in fields and not label.isHidden())
        return fields, fixed, self.content.fontMetrics().horizontalAdvance("…") + 2

    def sizeHint(self):
        fields, fixed, _ = self._widths()
        return QtCore.QSize(fixed + sum(label.full_width() for label in fields), self.content.sizeHint().height())

    def minimumSizeHint(self):
        fields, fixed, short = self._widths()
        return QtCore.QSize(fixed + short * len(fields), self.content.sizeHint().height())

    def _align_content(self):
        fields, fixed, short = self._widths()
        spare = self.width() - fixed - len(fields) * short
        for label in fields:
            width = label.full_width()
            if width - short > spare:
                width = short
            spare -= width - short
            if label.minimumWidth() != width:
                label.setFixedWidth(width)
        # Match the baseline of the vertically centred run description, keeping
        # the fixed-width font's descenders inside the available row.
        metrics = self.fontMetrics()
        baseline = (self.height() - metrics.height()) // 2 + metrics.ascent()
        top = baseline - self.content.fontMetrics().ascent()
        self.content.move(0, max(0, min(top, self.height() - self.content.height())))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._align_content()

    def eventFilter(self, source, event):
        if event.type() == QtCore.QEvent.Type.LayoutRequest:
            self.updateGeometry()
        if event.type() in (QtCore.QEvent.Type.LayoutRequest, QtCore.QEvent.Type.Resize):
            self._align_content()
        return super().eventFilter(source, event)


class plotWidget(
    PlotCursorHoverMixin,
    PlotAnnotationMixin,
    PlotWindowFeedbackMixin,
    PlotAxisScalingMixin,
    PlotMarqueeMixin,
    PlotExportMixin,
    PlotRefreshMixin,
    qtw.QMainWindow,
    ):
    """
    Base class for plot1d and plot2d.
    Controls common setup and functions for both windows.
    
    
    Refresh overview:
    > Refresh monitor set at Main window time or 5s if none.
    > On monitor timeout, calls self.refreshWindow() to check if refresh is needed
    > Then produce worker for thread in self.load_data(). And queues to available
      thread in self.threadPool.
      See qplot.tools.worker.loader for more detail.
    > Worker loads from SQL database inside worker and handles data to usable
      form. See qplot.datahandling.LoadFromDB for more detail.
    > On worker finish, worker callback to plot which calls self.refreshPlot().
      plotWidget.refreshPlot() fetches data from worker, plot<1/2>d.refreshPlot()
      then inherits, handles data, and renders as needed.  
    """
    
    operation_kind: "OperationKind"
    cursor_has_depth = False
    _qplot_native_fft_error_text: str | None = None
    _qplot_native_precision_error_text: str | None = None
    z_index: list[int] | None = None
    closed = QtCore.pyqtSignal([object])
    database_replaced = QtCore.pyqtSignal(str)
    end_wait = QtCore.pyqtSignal()
    make_ds = QtCore.pyqtSignal([object])
    previewTraceDropRequested = QtCore.pyqtSignal(object, object, str)
    previewTracesDropRequested = QtCore.pyqtSignal(object, object)
    trace_updated = QtCore.pyqtSignal()

    def _view_range_changed_programmatically(self) -> None:
        """Allow plot types to react to qPlot-driven range changes."""

    
    _initial_load_message = "Plot ready; loading data..."
    _label_width = 95 #About the size of 3 s.f. scientific
    def __init__(self, 
                 dataset_key: DatasetKey,
                 param : "qcodes.dataset.ParamSpec",
                 config : "qplot.configuration.config.config",
                 threadPool : "QtCore.QThreadPool",
                 dataset_holder: Mapping[DatasetKey, DatasetView],
                 refrate: float | None = None,
                 show : bool=True
                 ):
        """
        Initialize shared window state without constructing controls or reading.
        The owner calls initialize_plot_window after concrete construction.

        Parameters
        ----------
        dataset_key : DatasetKey
            The database-aware identity of the dataset to plot.
        param : qcodes.dataset.ParamSpec
            Which parameter within dataset to plot.
        config : qplot.configuration.config.config
            Holds configuration data, mainly theme and window size.
        threadPool : PyQt6.QtCore.QThreadPool
            A pool of threads for the refresh worker to be placed in.
        dataset_holder : Mapping[DatasetKey, DatasetView]
            Read-only dataset observations during setup and after retention.
        refrate : float, optional
            Initial shared refresh interval. None uses the configured value.
        show : bool, optional
            Whether to display the window or not. The default is True.
            When false reduces produced widgets to reduce workload.

        """
        super().__init__()
        
        ### CORE VARIABLES
        self._dataset_holder = dataset_holder
        self._dataset_key = dataset_key
        self._incomplete_view_seen = False
        self._guid = dataset_key.guid
        self.param = param
        self._plot_source_info = (
            dataset_key.database_path, self.ds.run_id, param.label or param.name,
        )
        self.name = str(self)
        self.label = f"ID:{self.ds.run_id} {self.param.name}"
        self._trace_key = TraceKey(self._dataset_key, self.param.name)
        self.monitor = QtCore.QTimer(self)
        self.threadPool = threadPool
        self.last_ds_len = self.ds.number_of_results
        self.config = config
        self.visible = show
        self.operations: dict[str, Callable[..., object] | None] = {}
        self._last_error_text = None
        
        self._initial_refresh_rate = refrate
        self._plot_setup_started = False
        self._plot_setup_complete = False
        self._refresh_controller()
        self._publication_owner()
        register_database_source_owner(self)

    def protected_database_instances(self) -> tuple[DatabaseInstance, ...]:
        if not self.has_source_owner:
            return ()
        return (
            *database_observations(self._dataset_key, self._refresh_controller().worker),
            *retained_database_instances(self._dataset_holder),
        )

    @final
    def add_source_warning(self, warning: qtw.QLabel) -> None:
        self._window_layout.insertWidget(0, warning)

    @property
    def source_may_be_incomplete(self) -> bool:
        """An older publication may still omit rows after a failed refresh."""
        return self._incomplete_view_seen or snapshot_may_be_incomplete(self.dataset_key.database_instance)

    @QtCore.pyqtSlot()
    def sync_source_warning(self) -> None:
        self._incomplete_view_seen = self.source_may_be_incomplete
        self._incomplete_warning.setVisible(self._incomplete_view_seen)

    def initialize_plot_window(
        self, *, defer_initial_load: bool = False, refresh_rate: float | None = None,
        workers: "PlotWorkerRegistry | None" = None,
        source_actions: PlotSourceActions | None = None,
        preview_sink: "Callable[[PlotLoadResult], None] | None" = None,
    ) -> None:
        """Build controls and start reading after every constructor has returned.

        The window owner calls this once before registering or showing the plot.
        In particular, heatmap sweep state and cut identity already exist when
        feature hooks run. A failed setup must be closed, never retried in place.
        """
        if self._plot_setup_started:
            raise RuntimeError("Plot window setup has already started.")
        self._plot_setup_started = True
        self.plot_workers = workers
        # The main window may have changed the interval during construction.
        refrate = self._initial_refresh_rate if refresh_rate is None else refresh_rate

        ### WIDGETS
        self._window_layout = qtw.QVBoxLayout()
        # The graphics widget supplies its own canvas background.  Avoid
        # exposing the window background as an unintended surround around it.
        self._window_layout.setContentsMargins(0, 0, 0, 0)
        
        # A close during frame setup can precede installation of the central widget.
        self.widget = pg.GraphicsLayoutWidget(parent=self)
        self.widget.setToolTip(
            "Left-drag to select a region. Middle-drag or Space+left-drag to pan. "
            "Hold Shift while panning to constrain movement to one axis. "
            "Scroll to zoom; right-click for actions. "
            "Drag inside a selection to move it; hold Shift to move horizontally or vertically. "
            "Drag its handles to resize it. "
            "Press Escape to clear the selection."
        )
        self._install_preview_drop_target()
        # Overwrite default viewbox to give more flexibility
        self.vb = custom_viewbox() # Mainly for linking secondary axis
        self.vb.setDefaultPadding(0)
        self.plot = NativePlotItem(
            viewBox=self.vb,
            axisItems={
                "bottom": _PowerScaledAxisItem("bottom"),
                "left": _PowerScaledAxisItem("left"),
                "top": _PowerScaledAxisItem("top"),
                "right": _PowerScaledAxisItem("right"),
                },
            )
        self.plot.average_quantity = lambda trace: self._trace_axis_parameter(trace, "y").qplot_quantity
        self.widget.addItem(self.plot)
        self.apply_axis_major_tick_count_preference()
        self.vb.setParent(self.plot)
        self.vb.set_marquee_owner(self)
        self._init_marquee()
        self._window_layout.addWidget(self.widget)
        self._incomplete_warning = qtw.QLabel(INCOMPLETE_VIEW_WARNING, self)
        self._incomplete_warning.setWordWrap(True)
        self._incomplete_warning.setMargin(5)
        self.add_source_warning(self._incomplete_warning)
        self.end_wait.connect(self.sync_source_warning)
        self.sync_source_warning()
        
        ### CORE INIT FUNCTIONS
        self.initAxes()
        self.initOperations()
        self.initRefresh(refrate)
        self.plot_state_overlay = PlotStateOverlay(self.widget, self.plot_status)
        self.show_status("Working, please wait", 0)
        self.initFrame() # See plot1d, plot2d
        self.require_open_for_setup()
        self._init_plot_annotation()
        self._init_native_transform_labels()
        
        if self.visible: #dont run non essential GUI functions if not displaying
            self.initLabels()
            self.initContextMenu()
            self.initMenu()
            
            ### FORMATING
            assign_plot_title(self)
            install_plot_chrome(self, self.plot_status)
            
            self.plot.showAxis("right")
            self.plot.showAxis("top")
            
            self.plot.getAxis('top').setStyle(showValues=False)
            self.plot.getAxis('right').setStyle(showValues=False)
            
            screen = qtw.QApplication.primaryScreen()
            assert screen is not None
            screenrect = screen.availableGeometry()
            initial_width, initial_height = plot_tile_size(self.config, screenrect)
            self.resize(initial_width, initial_height)
            
        # Hidden source plots also own their canvas and progress timer. Their
        # status must not be destroyed while an unparented canvas keeps polling.
        w = qtw.QFrame()
        w.setLayout(self._window_layout)
        self.setCentralWidget(w)
        
        # Read only after the full control tree and its callbacks are ready.
        self._plot_setup_complete = True
        # A promoted, processed source must never show an unprocessed read.
        if not defer_initial_load:
            if self.load_data():
                self.show_status(self._initial_load_message, 5000)

            # Keep the timer alive through this plot's own terminal display commit,
            # even if another parameter publishes shared dataset completion first.
            if self._refresh_monitor_required(self.ds):
                self.monitorIntervalChanged(refresh_interval_value(self.spinBox))

        # A synchronous read during construction must not publish to the run
        # table or make a provisional source available for editing.
        self.source_actions = source_actions
        self.preview_sink = preview_sink


    def close(self) -> bool:
        # Qt ignores a second close() while an export confirmation is running.
        # Source replacement and shutdown cancel exports before closing plots.
        # Finish the original event now so its specialised handler can release
        # the dataset before the caller evicts it. It also dismisses the prompt.
        pending = self.__dict__.get("_pending_export_close")
        if pending is not None and not pending_export_message(self):
            self._pending_export_close = None
            super().event(pending)
            return pending.isAccepted()
        return super().close()


    def event(self, event):
        # Menu hover tips must not create a bottom status bar or overwrite the
        # persistent operation message in the window header.
        if event.type() == QtCore.QEvent.Type.StatusTip:
            return True
        if event.type() == QtCore.QEvent.Type.Close:
            # Confirm before a specialised plot's closeEvent releases its data.
            warning = pending_export_message(self)
            if warning:
                self._pending_export_close = event
                try:
                    confirmed = confirm_action(self, "Close plot?", warning, affirmative="Close plot")
                finally:
                    self._pending_export_close = None
                if self.is_closed:
                    return True
                if not confirmed:
                    event.ignore()
                    return True
                cancel_owner_exports(self)
        return super().event(event)

    def _install_preview_drop_target(self):
        """Receive preview drops at the window, outside pyqtgraph's view.

        ``GraphicsLayoutWidget`` is a ``QGraphicsView``.  Consuming its
        drag-enter event in an event filter prevents the view from recording
        the enter, but it can still receive the matching drag-leave.  Besides
        producing Qt's "drag leave received before drag enter" warning, that
        leaves the view's drag state inconsistent.  Leave the graphics view
        out of this event sequence and let Qt deliver the drag to this
        accepting parent window instead.
        """
        self.setAcceptDrops(True)

        viewport = self.widget.viewport() if hasattr(self.widget, "viewport") else None
        self.widget.setAcceptDrops(False)
        if viewport is not None:
            viewport.setAcceptDrops(False)


    def _restore_line_display(self, line: pg.PlotDataItem, *, has_data: bool) -> None:
        # Unpublished samples must not reach trace consumers. The local
        # generated average normally follows the suppressed change signal.
        with blocked_signals(line):
            if has_data:
                line.setData(**self.axis_data)
                self._restore_display_labels()
            else:
                line.setData([], [])
        self.plot.recomputeAverages()


    def _set_param_axis_label(self, axis, param):
        self.plot.setLabel(axis=axis, text=param.label, units=param.unit)


    def _trace_axis_parameter(self, trace: Any, display_axis: str) -> Any:
        """A standalone curve such as a cut uses its published window axes."""
        return native_axis_quantities(
            self.axis_param["x"], self.axis_param["y"], trace.opts,
        )[display_axis]

    def _set_param_axis_labels(self):
        parameters = self.axis_param
        line = self.__dict__.get("line")
        if line is not None:
            parameters = {axis: self._trace_axis_parameter(line, axis) for axis in ("x", "y")}
        self._set_param_axis_label("bottom", parameters["x"])
        self._set_param_axis_label("left", parameters["y"])

    def _init_native_transform_labels(self):
        """Coordinate line transforms before any native curve update runs."""
        control_tips = {
            "fftCheck": (
                "Display |FFT| divided by the sample count against frequency. "
                "Uneven spacing uses linear resampling, which can attenuate peaks "
                "and introduce artefacts, especially near Nyquist. Large gaps or clusters prevent FFT."
            ),
            "derivativeCheck": "Display the derivative of each trace with respect to its X coordinate.",
            "phasemapCheck": "Plot the derivative of each trace against its Y value.",
            "subtractMeanCheck": "Subtract each trace's mean value before displaying it.",
            "logXCheck": "Use a base-10 logarithmic horizontal axis; non-positive values are not shown.",
            "logYCheck": "Use a base-10 logarithmic vertical axis; non-positive values are not shown.",
            "downsampleCheck": "Reduce the number of displayed samples using the selected method.",
            "pointsGroup": "Use the Appearance dialog to show dots or markers on qPlot traces.",
            "autoPointsCheck": "Use the Appearance dialog to configure point symbols on qPlot traces.",
            "xGridCheck": "Show grid lines at horizontal-axis tick positions.",
            "yGridCheck": "Show grid lines at vertical-axis tick positions.",
            "gridAlphaSlider": "Set grid-line opacity, from transparent to opaque.",
            "alphaGroup": "Enable opacity adjustment for plotted traces.",
            "autoAlphaCheck": "Use full trace opacity. Clear this option to use the opacity slider.",
            "alphaSlider": "Set trace opacity, from transparent to opaque.",
        }
        for name, tooltip in control_tips.items():
            control = getattr(self.plot.ctrl, name)
            if not control.toolTip():
                control.setToolTip(tooltip)
        self.plot.ctrl.downsampleSpin.setToolTip(
            "Number of samples per group when downsampling. The downsampling method "
            "(mean, subsample, or peak) is set by right-clicking on an individual plot."
        )
        native_slots = {
            "fftCheck": self.plot.updateSpectrumMode,
            "derivativeCheck": self.plot.updateDerivativeMode,
            "phasemapCheck": self.plot.updatePhasemapMode,
            "subtractMeanCheck": self.plot.updateSubtractMeanMode,
        }
        self._qplot_native_transform_update = False
        for name, slot in native_slots.items():
            control = getattr(self.plot.ctrl, name)
            # PlotItem connected these first. A later label/validation slot is
            # too late: its native setters synchronously rebuild curve data.
            control.toggled.disconnect(slot)
            control.toggled.connect(
                lambda value, name=name: self._native_transform_controls_changed(name, value)
            )
        self._install_native_transform_trace_handler(self.__dict__.get("line"))

    def _native_transform_controls_changed(self, name, _value):
        if self._qplot_native_transform_update:
            return
        self._qplot_native_transform_update = True
        error = None
        try:
            ctrl = self.plot.ctrl
            # Validate every curve before any synchronous native setter runs.
            # A rejected FFT must also retain an outgoing derivative mode.
            wants_fft = (ctrl.fftCheck.isChecked() and not ctrl.phasemapCheck.isChecked()
                         and (not ctrl.derivativeCheck.isChecked() or name == "fftCheck"))
            if wants_fft:
                error = self._native_fft_validation_error()
                if error:
                    ctrl.fftCheck.setChecked(False)
            if (not ctrl.phasemapCheck.isChecked()
                    and ctrl.fftCheck.isChecked() and ctrl.derivativeCheck.isChecked()):
                # Outside phase map, the newly enabled transform wins. Leaving
                # phase map retains derivative, whose input samples it used.
                incompatible = ctrl.derivativeCheck if name == "fftCheck" else ctrl.fftCheck
                incompatible.setChecked(False)
            for line in tuple(self.plot.items):
                if is_native_source_curve(line):
                    self._sync_native_trace_transforms(line)
            self.plot.enableAutoRange()
            self.plot.recomputeAverages()
        finally:
            self._qplot_native_transform_update = False
        if "pos_labels" in self.__dict__:
            self._clear_cursor_hover()
            self._retire_cursor_values()
        self._native_transform_labels_changed()
        if error:
            self._qplot_native_fft_error_text = error
            self.show_status(error, 0)
        elif self._qplot_native_fft_error_text:
            self._qplot_native_fft_error_text = None
            self.show_status("", 0)
        self._update_native_precision_status()

    def _update_native_precision_status(self):
        error = next((line._qplot_precision_error for line in tuple(self.plot.items)
                      if is_native_source_curve(line) and line.isVisible()
                      and getattr(line, "_qplot_precision_error", None)), None)
        if error:
            self._qplot_native_precision_error_text = error
            title = ("Unsupported line coordinate range" if error == LINE_DISPLAY_RANGE_MESSAGE
                     else "Cannot display recorded distinctions")
            self.show_plot_state(title, error, kind="error")
            if self._qplot_native_fft_error_text:
                self.show_status(self._qplot_native_fft_error_text, 0)
        elif self._qplot_native_precision_error_text:
            previous = self._qplot_native_precision_error_text
            self._qplot_native_precision_error_text = None
            overlay = self.plot_state_overlay
            if (overlay.title_label.text() in {"Cannot display recorded distinctions",
                                              "Unsupported line coordinate range"}
                    and overlay.detail_label.text() == previous):
                overlay.hide()
                if not self._qplot_native_fft_error_text:
                    self.show_status("", 0)

    def _native_fft_validation_error(self):
        for line in tuple(self.plot.items):
            if is_native_source_curve(line):
                error = native_fft_coordinate_error(*line.getOriginalDataset())
                if error:
                    return error
        return None

    def _native_transform_labels_changed(self, _value=None):
        if self._qplot_native_transform_update:
            return
        ctrl = self.plot.ctrl
        if (ctrl.fftCheck.isChecked() and not ctrl.phasemapCheck.isChecked()
                and self._native_fft_validation_error()):
            # setData has a safe empty FFT fallback. Its publication signal
            # now restores all curves, controls and labels to non-FFT mode.
            self._native_transform_controls_changed("fftCheck", True)
            return
        if {"x", "y"}.issubset(self.__dict__.get("axis_param", {})):
            self._set_param_axis_labels()
            self._update_coordinate_context()
        if (self._qplot_native_fft_error_text
                and self._native_fft_validation_error()):
            # A worker's load-status message may follow the initial rollback
            # during an axis change. Keep its FFT explanation after publication.
            self.show_status(self._qplot_native_fft_error_text, 0)
        self._update_native_precision_status()

    def _install_native_transform_trace_handler(self, line):
        if line is None or getattr(line, "_qplot_transform_label_handler", False):
            return
        line.sigPlotChanged.connect(self._native_transform_labels_changed)
        line.sigDisplayChanged.connect(self._update_native_precision_status)
        line._qplot_transform_label_handler = True

    def _sync_native_trace_transforms(self, line):
        """Apply validated controls through valid intermediate curve states.

        Native setters update immediately. Clear outgoing FFT/derivative modes
        first, enable phase map before combining them, and disable phase map
        last. This also covers new traces and traces on secondary viewboxes.
        """
        if not is_native_source_curve(line):
            return
        ctrl = self.plot.ctrl
        if (not self._qplot_native_transform_update and ctrl.fftCheck.isChecked()
                and not ctrl.phasemapCheck.isChecked() and self._native_fft_validation_error()):
            # New traces inherit PlotItem's controls during addItem. Include
            # them in a window-wide rollback before syncing individual modes.
            self._native_transform_controls_changed("fftCheck", True)
            return
        fft = ctrl.fftCheck.isChecked()
        derivative = ctrl.derivativeCheck.isChecked()
        phase = ctrl.phasemapCheck.isChecked()
        if not fft:
            line.setFftMode(False)
        if not derivative:
            line.setDerivativeMode(False)
        if phase:
            line.setPhasemapMode(True)
        line.setSubtractMeanMode(ctrl.subtractMeanCheck.isChecked())
        line.setFftMode(fft)
        line.setDerivativeMode(derivative)
        if not phase:
            line.setPhasemapMode(False)
        self._install_native_transform_trace_handler(line)
        if not self._qplot_native_transform_update:
            self.plot.recomputeAverages()

    def dragEnterEvent(self, event):
        if self._handle_preview_drag_drop(event):
            return
        super().dragEnterEvent(event)


    def dragMoveEvent(self, event):
        if self._handle_preview_drag_drop(event):
            return
        super().dragMoveEvent(event)


    def dropEvent(self, event):
        if self._handle_preview_drag_drop(event):
            return
        super().dropEvent(event)


    def _handle_preview_drag_drop(self, event):
        payloads = run_preview_payloads_from_mime(event.mimeData())
        if payloads is None:
            return False

        rejected = next((payload for payload in payloads if not self.accepts_preview_trace_drop(payload)), None)
        if rejected is not None:
            if event.type() == QtCore.QEvent.Type.Drop:
                self.show_status(self._preview_drop_rejection_message(rejected), 5000)
            event.ignore()
            return True

        if event.type() == QtCore.QEvent.Type.Drop:
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
            if len(payloads) > 1:
                self.previewTracesDropRequested.emit(self, payloads)
                return True
            payload = payloads[0]
            source_identity = payload["guid"]
            if payload.get("database_path"):
                source_identity = DatasetKey(
                    payload["database_path"],
                    payload["guid"],
                )
            self.previewTraceDropRequested.emit(
                self,
                source_identity,
                payload["parameter"]
                )
            return True

        event.acceptProposedAction()
        return True


    def accepts_preview_trace_drop(self, payload):
        operation_kind = self.operation_kind
        if operation_kind not in {"plot1d", "plot2d"}:
            return False

        if getattr(self, "cursor_has_depth", False) and len(payload.get("axes") or ()) == 3:
            return False
        target_axes = tuple(getattr(self.param, "depends_on_", ()))
        return preview_drop_is_compatible(target_axes, payload)


    def _preview_drop_rejection_message(self, payload):
        """Explain why a preview cannot be added to this plot."""

        parameter_name = str(payload.get("parameter") or "this measurement")
        operation_kind = self.operation_kind
        if getattr(self, "cursor_has_depth", False) and len(payload.get("axes") or ()) == 3:
            return "Each plot window can contain only one 3D measurement."
        if operation_kind in {"plot1d", "plot2d"}:
            return (
                f"Cannot add {parameter_name}; plots support 1D, 2D or 3D measurements."
            )
        return "Drop previews onto a compatible line plot or heatmap."



    def __str__(self):
        filenameStr = path.basename(self._dataset_key.database_path)
        fstr = (f"{filenameStr} | " 
                f"Run ID: {self.ds.run_id} | "
                f"{self.param.name} ({self.param.label})"
                )
        return fstr

    
    @property
    def dataset_key(self) -> DatasetKey:
        """The source identity bound at construction, without opening the dataset."""
        return self._dataset_key

    @property
    def ds(self):
        """Observe a retained dataset without acquiring a user or changing its lifetime."""
        return self._dataset_holder[self._dataset_key].dataset

###############################################################################
# Init functions   
    
    def initFrame(self) -> None:
        """Create concrete renderers; setup submits their initial read afterward."""
        raise NotImplementedError("A concrete plot must implement initFrame().")

    def initRefresh(self, refrate: float | None) -> None:
        """
        Set up internal interval storage and permanent plot status.

        Parameters
        ----------
        refrate : float
            Default value for the refresh timer.

        """
        # The main window owns the visible refresh controls. Retain exact
        # interval storage for each source's bounded, independent worker.
        self.spinBox = RefreshIntervalSpinBox(self.config.schema_for(DEFAULT_REFRESH_RATE_KEY), self)
        self.spinBox.hide()
        self.plot_status = PlotStatusWidget(self)
        self.plot_status.hide()
        
        if refrate is not None and refrate >= 0:
            set_refresh_interval(self.spinBox, refrate)
        else:
            set_refresh_interval(
                self.spinBox, self.config.get(DEFAULT_REFRESH_RATE_KEY),
            )
            
        connect_refresh_interval_edits(self.spinBox, self.monitorIntervalChanged)
        self.monitor.timeout.connect(self.refreshWindow)
            
        
    def initLabels(self):
        """
        Sets up bottom toolbar which displays cursor point.

        """
        self.toolbarCo_ord = qtw.QToolBar(self)
        bind_panel_toggle(self, self.toolbarCo_ord, "toolbar.coordinates")
        self.addToolBar(QtCore.Qt.ToolBarArea.BottomToolBarArea, self.toolbarCo_ord)
        
        self.pos_labels = {}

        font = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont)
        container = _CursorReadout(self.pos_labels)
        container.content.setFont(font)
        self.cursor_readout = container
        has_depth = self.cursor_has_depth
        values = "X, Y, depth, value" if has_depth else (
            "X, Y, value" if getattr(self, "operation_kind", None) == "plot2d" else "X, Y")
        self._cursor_readout_default_tooltip = (
            f"Square brackets show zero-based indices.\nValues in parentheses: ({values})."
        )
        container.setToolTip(self._cursor_readout_default_tooltip)
        layout = qtw.QHBoxLayout(container.content)
        layout.setSizeConstraint(qtw.QLayout.SizeConstraint.SetFixedSize)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.toolbarCo_ord.addWidget(container)
        for axis in ("index", "x", "y", "depth", "z"):
            if axis == "depth" and not has_depth:
                continue
            if axis == "z" and getattr(self, "operation_kind", None) != "plot2d":
                continue
            if axis != "index":
                separator = qtw.QLabel(" (" if axis == "x" else ",")
                separator.setFont(font)
                separator.setFixedWidth(separator.fontMetrics().horizontalAdvance(separator.text()))
                layout.addWidget(separator)
                if axis == "z":
                    self._cursor_z_separator = separator
                elif axis == "depth":
                    self._cursor_depth_separator = separator
            label = _CursorField()
            label.changed.connect(container.update_fields)
            label.setFont(font)
            label.setSizePolicy(qtw.QSizePolicy.Policy.Fixed, qtw.QSizePolicy.Policy.Preferred)
            # Leave spare index space after the text: the readout starts at
            # the left edge while the coordinates' opening bracket stays put.
            alignment = QtCore.Qt.AlignmentFlag.AlignLeft if axis == "index" else QtCore.Qt.AlignmentFlag.AlignRight
            label.setAlignment(alignment | QtCore.Qt.AlignmentFlag.AlignVCenter)
            layout.addWidget(label)
            self.pos_labels[axis] = label
        closing = qtw.QLabel(")")
        closing.setFont(font)
        closing.setFixedWidth(closing.fontMetrics().horizontalAdvance(")"))
        layout.addWidget(closing)
        layout.addStretch()
        self.apply_cursor_label_widths()
        self.trace_updated.connect(self._update_cursor_index_width)

        self._init_cursor_hover()
        self.plot.scene().sigMouseMoved.connect(self.mouseMoved)
    
    
    def initContextMenu(self):
        """
        Adjusts the default plot context menu.

        """
        self.vbMenu = self.vb.menu
        self.mouseModeAction = self._context_menu_action("Mouse Mode")
        self._remove_scene_export_context_menu()
        if getattr(self.plot, "ctrlMenu", None) is not None:
            self.plot.ctrlMenu.setTitle("Plot options")
            self.plot.ctrlMenu.menuAction().setText("Plot options")

        self.exportPlotAction = create_action("plot.export", self)
        self.register_shortcut(
            self.exportPlotAction,
            command_spec("plot.export"),
            )
        self.exportPlotAction.triggered.connect(self.open_export_dialog)

        self.savePlotPdfAction = QtGui.QAction("&Save plot as PDF…", self)
        self.savePlotPdfAction.setObjectName("savePlotPdfAction")
        self.savePlotPdfAction.setStatusTip("Save the visible plot area as a PDF")
        self.savePlotPdfAction.triggered.connect(self.save_plot_pdf)

        self.printPlotAction = create_action("plot.print", self)
        self.register_shortcut(
            self.printPlotAction,
            command_spec("plot.print"),
            )
        self.printPlotAction.triggered.connect(self.print_plot)

        self.copyPlotImageAction = create_action("plot.copy_image", self)
        self.register_shortcut(
            self.copyPlotImageAction,
            command_spec("plot.copy_image"),
            )
        self.copyPlotImageAction.triggered.connect(self.copy_plot_image)

        self.copyCoordinatesAction = create_action("plot.copy_coordinates", self)
        self.register_shortcut(
            self.copyCoordinatesAction, command_spec("plot.copy_coordinates"),
        )
        self.copyCoordinatesAction.triggered.connect(self.copy_coordinates)

        contextAction = create_action(
            "context.show",
            self,
            status_tip="Show plot context menu",
            )
        self.register_shortcut(
            contextAction,
            command_with_status("context.show", "Show plot context menu"),
            )
        contextAction.triggered.connect(self.open_context_menu)
        
        autoscale = self.vbMenu.viewAll
        spec = command_spec("plot.autoscale")
        self.register_shortcut(autoscale, spec)
        autoscale.setText(spec.text)

        x_action = self.vbMenu.actions()[1]
        
        self.autoscaleSep = self.vbMenu.insertSeparator(x_action)

        self.vbMenu.insertAction(x_action, self.savePlotPdfAction)
        self.vbMenu.insertSeparator(x_action)
        self.vbMenu.insertAction(x_action, self.copyPlotImageAction)
        self.vbMenu.insertAction(x_action, self.copyCoordinatesAction)
        self.vbMenu.insertSeparator(x_action)
        
        operations_action = getattr(self, "_slice_operations_action", None)
        if operations_action is None:
            operations_action = create_action("plot.toggle_operations", self, checkable=True)
            self.register_shortcut(operations_action, command_spec("plot.toggle_operations"))
            operations_action.triggered.connect(self.oper_dock.setVisible)
            self.oper_dock.visibilityChanged.connect(operations_action.setChecked)
        self.vbMenu.insertAction(x_action, operations_action)
        self.vbMenu.insertSeparator(x_action)

        self._init_axis_scale_dialogs()

        # PyQtGraph's root menus have no QWidget parent. Their nested widget
        # popups can remain usable after this plot's dataset is retired.
        closed = getattr(self, "closed", None)
        if closed is not None:
            closed.connect(self._release_axis_scale_links)
            for root in (self.vbMenu, self.plot.ctrlMenu):
                if root is not None:
                    for menu in (root, *root.findChildren(qtw.QMenu)):
                        closed.connect(menu.close)


    def _remove_scene_export_context_menu(self):
        """
        Removes every scene-level generic action and owns its exporter cache.

        """
        scene = self.widget.scene()
        # PyQtGraph's default list currently contains only its direct Export
        # action. Clearing the list by identity-independent ownership is safer
        # than matching translated display text.
        scene.contextMenu = []
        install_dialog = getattr(
            self,
            "_install_safe_pyqtgraph_export_dialog",
            None,
        )
        if callable(install_dialog):
            install_dialog()


    def _context_menu_action(self, text):
        """
        Returns a pyqtgraph context-menu action by display text.

        """
        for action in self.vbMenu.actions():
            if action.text().replace("&", "") == text:
                return action
        return None


    @QtCore.pyqtSlot()
    def open_context_menu(self):
        """
        Opens the plot context menu from the keyboard.

        """
        if not window_is_retired(self):
            options = self.plot.getContextMenus(None)
            if options is not None and options.menuAction() not in self.vbMenu.actions():
                self.vbMenu.addSeparator()
                self.vbMenu.addMenu(options)
            self.vbMenu.exec(self.widget.mapToGlobal(self.widget.rect().center()))


    def _add_plot_area_resize_menu(self, window_menu):
        """
        Adds fixed plot-area resize actions to the Window menu.

        """
        resize_menu = qtw.QMenu("&Resize plot canvas", self)
        resize_menu.setObjectName("plotAreaResizeMenu")

        for label, object_name, size in _PLOT_AREA_RESIZE_PRESETS:
            action = QtGui.QAction(
                _plot_area_size_icon(size),
                f"{label} ({size.width()} x {size.height()} px)",
                self,
                )
            action.setObjectName(object_name)
            action.setStatusTip(
                f"Resize the copied plot area to {size.width()} x {size.height()} px"
                )
            action.triggered.connect(
                lambda _checked=False, size=size: self.resize_plot_area(
                    size.width(),
                    size.height(),
                    )
                )
            resize_menu.addAction(action)

        resize_menu.addSeparator()
        custom_action = QtGui.QAction("&Custom…", self)
        custom_action.setObjectName("resizePlotAreaCustomAction")
        custom_action.setStatusTip("Resize the copied plot area to a custom pixel size")
        custom_action.triggered.connect(self.open_custom_plot_area_size_dialog)
        resize_menu.addAction(custom_action)

        insert_before = next(
            (
                action for action in window_menu.actions()
                if action.property(COMMAND_ID_PROPERTY) == "window.minimize"
                ),
            None,
            )
        if insert_before is None:
            window_menu.addMenu(resize_menu)
            return resize_menu

        window_menu.insertMenu(insert_before, resize_menu)
        window_menu.insertSeparator(insert_before)
        return resize_menu


    @QtCore.pyqtSlot()
    def open_custom_plot_area_size_dialog(self):
        """
        Opens a dialog for resizing the copied plot area to an exact pixel size.

        """
        dialog = _PlotAreaSizeDialog(self._current_plot_area_size(), self)
        try:
            if dialog.exec() == qtw.QDialog.DialogCode.Accepted:
                size = dialog.plot_area_size()
                self.resize_plot_area(size.width(), size.height())
        finally:
            dialog.deleteLater()


    def _current_plot_area_size(self):
        """
        Returns the current copied plot-area size.

        """
        widget = getattr(self, "widget", None)
        if widget is None:
            return QtCore.QSize(1, 1)
        return widget.size()


    def resize_plot_area(self, width, height):
        """
        Resizes the window so the copied plot area has the requested size.

        """
        target = QtCore.QSize(int(width), int(height))
        if target.width() < 1 or target.height() < 1:
            self.show_status("Plot area size must be at least 1 x 1 px.", 5000)
            return False

        widget = getattr(self, "widget", None)
        if widget is None:
            self.show_status("No plot area available to resize.", 5000)
            return False

        if self.isMaximized() or self.isFullScreen():
            self.showNormal()

        self._resize_window_for_plot_area(target)
        actual = self._current_plot_area_size()
        if actual == target:
            self.show_status(
                f"Plot area resized to {actual.width()} x {actual.height()} px.",
                3000,
                )
            return True

        self.show_status(
            "Plot area resized to "
            f"{actual.width()} x {actual.height()} px "
            f"(requested {target.width()} x {target.height()} px).",
            5000,
            )
        return False


    def _resize_window_for_plot_area(self, target):
        """
        Applies the top-level resize, refining after layouts have updated.

        """
        for _attempt in range(3):
            current = self._current_plot_area_size()
            delta = target - current
            if delta.isNull():
                return

            next_size = self.size() + delta
            next_size.setWidth(max(1, next_size.width()))
            next_size.setHeight(max(1, next_size.height()))
            self.resize(next_size)

            app = qtw.QApplication.instance()
            if app is not None:
                app.processEvents(
                    QtCore.QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
                    )
        
        
    def initAxes(self):
        """
        Sets up the Data axes dock.
        Sets up which axis parameters are placed on for both 1d, 2d and more.
        
        Refresh fetches the text of the dropdown menu to deciede which data to
        fetch

        """
        indep_params = self.param.depends_on_
        
        self.param_dict = {self.param.name: self.param}
        
        for param in indep_params:
            param_spec = unpack_param(self.ds, param)
            self.param_dict[param_spec.name] = param_spec
        
        # Use of QDockWidget over QToolbar to allow proper widget placement
        self.axes_dock = QDock_context("Data axes", self)
        self.addDockWidget(QtCore.Qt.DockWidgetArea.LeftDockWidgetArea, self.axes_dock)
        self.axes_dock.setVisible(False)
        
        # Widget production
        x_layout = self.axes_dock.addLayout()
        x_layout.addWidget(qtw.QLabel("x axis: "))
        x_dropdown = expandingComboBox()
        x_dropdown.addItems(indep_params)
        x_layout.addWidget(x_dropdown)
        
        y_layout = self.axes_dock.addLayout()
        y_layout.addWidget(qtw.QLabel("y axis: "))
        y_dropdown = expandingComboBox()
        y_dropdown.addItems(indep_params)
        y_layout.addWidget(y_dropdown)
        
        # Store for later use
        self.axis_dropdown: dict[str, qtw.QComboBox] = {"x": x_dropdown, "y": y_dropdown}
        x_dropdown.setToolTip("Choose the measurement coordinate plotted horizontally.")
        y_dropdown.setToolTip("Choose the measurement coordinate plotted vertically.")
        
        # Add options to menus and place correct axes using dataset.depends_on_. 
        # This was set to match plottr
        if len(indep_params) == 1: # 1d plot
            self.axis_dropdown["y"].addItems([self.param.name])
            self.axis_dropdown["x"].addItems([self.param.name])
            
            self.axis_dropdown["x"].setCurrentIndex(
                self.axis_dropdown["x"].findText(indep_params[0])
                )
            self.axis_dropdown["y"].setCurrentIndex(
                self.axis_dropdown["y"].findText(self.param.name)
                )
        else:
            self.axis_dropdown["x"].setCurrentIndex(
                self.axis_dropdown["x"].findText(indep_params[1])
                )
            self.axis_dropdown["y"].setCurrentIndex(
                self.axis_dropdown["y"].findText(indep_params[0])
                )
        
        # Connect slots.
        for axis in ["x", "y"]:
            self.axis_dropdown[axis].currentIndexChanged.connect(
                                        lambda index, axis=axis: self.change_axis(axis)
                                        )
        # Do not call the overridable ``axis_options`` property while the base
        # controls are still being constructed. Cut windows add their fixed-
        # axis picker only after this method returns.
        self._axis_selection = {
            axis: dropdown.currentText()
            for axis, dropdown in self.axis_dropdown.items()
            }
            
        # Produce seperations line as QDockWidget as none inbuilt
        sep = qtw.QFrame()
        sep.setFrameShape(qtw.QFrame.Shape.HLine)
        sep.setFrameShadow(qtw.QFrame.Shadow.Sunken)
        
        self.axes_dock.addWidget(sep)
        
        if self.operation_kind == "plot2d":
            self.axes_dock.content_layout.addStretch()
        
    
    def initOperations(self):
        """
        Produces a right toolbar for viewing operations to perform during 
        refresh
        
        see ._widgets.operations for setup
            and
            qplot.tools.plot_tools for functions

        """
        self.oper_dock = QDock_context(self)
        bind_panel_toggle(self, self.oper_dock, "toolbar.operations")
        self.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, self.oper_dock)
        self.oper_dock.setVisible(False)# Large window so toggle off by default
        
        self.oper_widget = operations_widget(self)
        self.oper_widget.requested.connect(self.submit_operations)
        self.oper_widget.rejected.connect(self.show_operation_error)
        self.oper_dock.addWidget(self.oper_widget)
        
    
    def initMenu(self) -> None:
        """
        Produces top menu bar.
        Allows toggle of toolbars and force refresh.

        """
        menu = self.menuBar()
        assert menu is not None

        file_menu = menu.addMenu("&File")
        assert file_menu is not None

        export_plot_action = getattr(self, "exportPlotAction", None)
        if export_plot_action is not None:
            file_menu.addAction(export_plot_action)

        save_plot_pdf_action = getattr(self, "savePlotPdfAction", None)
        if save_plot_pdf_action is not None:
            file_menu.addAction(save_plot_pdf_action)

        print_plot_action = getattr(self, "printPlotAction", None)
        if print_plot_action is not None:
            file_menu.addAction(print_plot_action)

        if any(
                action is not None
                for action in (
                    export_plot_action,
                    save_plot_pdf_action,
                    print_plot_action,
                    )
                ):
            file_menu.addSeparator()

        copy_plot_image_action = getattr(self, "copyPlotImageAction", None)
        if copy_plot_image_action is not None:
            edit_menu = menu.addMenu("&Edit")
            assert edit_menu is not None
            edit_menu.addAction(copy_plot_image_action)
            edit_menu.addAction(self.copyCoordinatesAction)

        close_action = create_action(
            "window.close",
            self,
            text="&Close this plot",
            status_tip="Close this plot window",
            )
        close_action.triggered.connect(self.close)
        file_menu.addAction(close_action)

        close_all_plots_action = create_action(
            "plots.close_all",
            self,
            status_tip="Close all open plot windows",
            )
        close_all_plots_action.triggered.connect(self.request_close_all_plots)
        file_menu.addAction(close_all_plots_action)
        file_menu.addSeparator()

        add_application_quit_action(
            self,
            file_menu,
            self.request_application_quit,
            )

        main_menu = menu.addMenu("&View")
        assert main_menu is not None

        plot_settings = getattr(self, "appearance_action", None)
        if plot_settings is not None:
            main_menu.addAction(plot_settings)
        axis_scales = main_menu.addAction("Axis scales…")
        assert axis_scales is not None
        axis_scales.triggered.connect(lambda: self.open_axis_scale_dialog("x"))
        self.vbMenu.addAction(axis_scales)
        colour_scale = getattr(self, "colorbar_scale_action", None)
        if colour_scale is not None:
            main_menu.addAction(colour_scale)
        main_menu.addSeparator()

        snap_to_trace = getattr(self, "snap_to_trace_action", None)
        if snap_to_trace is not None:
            main_menu.addAction(snap_to_trace)
            main_menu.addSeparator()

        refreshAction = create_action("plot.refresh", self)
        refreshAction.triggered.connect(self.refresh_plot_data)
        if hasattr(self, "get_mergables"): # Force refresh 1d line options
            refreshAction.triggered.connect(lambda: self.get_mergables.emit())
        main_menu.addAction(refreshAction)
        
        toolbar_menu = self.createPopupMenu()
        toolbar_menu.setTitle("Panels and toolbars")
        main_menu.addMenu(toolbar_menu)
        main_menu.addAction(self.vbMenu.viewAll)
        mouse_mode_action = getattr(self, "mouseModeAction", None)
        if mouse_mode_action is not None:
            self.vbMenu.removeAction(mouse_mode_action)

        settings_menu = menu.addMenu("&Settings")
        assert settings_menu is not None
        settings_menu.addAction(
            create_preferences_action(self, self.show_preferences_dialog)
            )
        window_menu = add_standard_window_controls(self)
        self._add_plot_area_resize_menu(window_menu)
        add_help_menu(self)
    
###############################################################################
#Other Methods  
        
    @staticmethod
    def formatNum(num: float, sf: int = 3) -> str:
        """Format summary values with the shared measurement presentation."""
        return format_number(num, sf)

    def format_cursor_number(self, value: float) -> str:
        """Format a coordinate using the current cursor precision preference."""
        figures = self.config.get(CURSOR_SIGNIFICANT_FIGURES_KEY)
        return format_cursor_number(value, figures)


    def copy_coordinates(self) -> bool:
        """Copy the instantaneous readout with its displayed precision."""
        labels = self.pos_labels
        coordinates = [
            labels[axis].text().strip()
            for axis in ("x", "y", "depth", "z")
            if axis in labels and not labels[axis].isHidden()
        ]
        # A volume can show its slice depth even without a cursor position.
        if not coordinates or not all(coordinates):
            return False
        index = labels["index"].text().strip()
        text = f"({', '.join(coordinates)})"
        if index:
            text = f"{index} {text}"
        clipboard = qtw.QApplication.clipboard()
        assert clipboard is not None
        clipboard.setText(text)
        return True

    def apply_cursor_label_widths(self) -> None:
        """Keep monospaced fields stable across signs, values and exponents."""
        labels = self.__dict__.get("pos_labels", {})
        figures = self.config.get(CURSOR_SIGNIFICANT_FIGURES_KEY)
        self._update_cursor_index_width()
        for axis, label in labels.items():
            if axis != "index":
                # Two exponent digits are enough for ordinary measurements.
                # Qt can grow a field for an exceptional three-digit exponent.
                label.reserved_width = label.fontMetrics().horizontalAdvance("0" * cursor_field_width(figures)) + 2
        if labels:
            self.cursor_readout.update_fields()

    def _update_cursor_index_width(self) -> None:
        """Reserve the largest source indices, independently of cursor position."""
        labels = self.__dict__.get("pos_labels", {})
        label = labels.get("index")
        if label is None:
            return
        # A slice resolves its volume from the displayed plane. A cut keeps
        # its own volume reference even when its source window is closed.
        volume = self.__dict__.get("volume")
        if "depth" in labels:
            volume = getattr(self, "volume", None)
        if volume is not None:
            sizes = [tuple(len(axis) for axis in volume.axes.values())]
        elif "z" in labels:
            grid = self.__dict__.get("dataGrid")
            sizes = [grid.shape if grid is not None else (1,) * (3 if "depth" in labels else 2)]
        else:
            samples = self.__dict__.get("axis_data", {}).get("x")
            sizes = [(len(samples) if samples is not None else 1,)]

        # Use full source counts, not clipped/downsampled rendering arrays.
        # Include every retained trace so switching the snapped trace cannot
        # move the parentheses. Reading lengths does not scan sample values.
        lines = list(self.__dict__.get("lines", {}).values())
        primary = self.__dict__.get("line")
        if primary is not None and not any(line is primary for line in lines):
            lines.append(primary)
        for line in lines:
            get_data = getattr(line, "getOriginalDataset", None)
            data = get_data() if callable(get_data) else None
            if data is not None and data[0] is not None and data[1] is not None:
                count = min(len(data[0]), len(data[1]))
                # 3D plots append the selected depth index to snapped traces.
                sizes.append((count, max(sizes[0])) if volume is not None else (count,))

        metrics = label.fontMetrics()
        width = max(
            metrics.horizontalAdvance("[" + ",".join(
                digit * len(str(max(0, size - 1))) for size in shape) + "]")
            for shape in sizes for digit in "0123456789"
        ) + 2
        if label.minimumWidth() != width or label.maximumWidth() != width:
            label.setFixedWidth(width)


    def _set_cursor_index_label(self, text: str) -> None:
        """
        Update the cursor index label when the toolbar includes one.

        """
        label = self.pos_labels.get("index")
        if label is not None:
            if text:
                indices = text.strip("[]").split(",")
                text = "[" + ",".join(index.strip() for index in indices) + "]"
            self._update_cursor_index_width()
            label.setText(text)


    def _cursor_1d_x_data(self):
        """
        Return full processed X samples in view coordinates for cursor indices.

        """
        line = self.__dict__.get("line")
        if line is not None:
            data = _line_snap_data(line)
            return data.x_view if data is not None else None

        return self.__dict__.get("axis_data", {}).get("x")


    def _nearest_1d_array_index(self, x_value: float) -> int | None:
        """
        Return the zero-based data index nearest to a cursor X coordinate.

        """
        if not isfinite(x_value):
            return None
        x_data = self._cursor_1d_x_data()
        if x_data is None:
            return None

        nearest_index = None
        nearest_distance = None
        for index, value in enumerate(x_data):
            try:
                numeric_value = float(value)
            except (TypeError, ValueError):
                continue

            if not isfinite(numeric_value):
                continue

            distance = abs(numeric_value - x_value)
            if nearest_distance is None or distance < nearest_distance:
                nearest_index = index
                nearest_distance = distance

        return nearest_index
        
        
    def update_theme(self, config):
        """
        Updates theme of window to match main.

        Parameters
        ----------
        config : qplot.config
            Updated config file.

        """
        self.config = config
        
        self.setStyleSheet(self.config.theme.main)
        self.config.theme.style_plotItem(self)
        self.apply_cursor_label_widths()
        reformat_cursor_values(self)


    def apply_current_settings(self):
        """
        Applies config-backed settings handled directly by plot windows.

        """
        self.update_theme(self.config)
        self.apply_axis_major_tick_count_preference()
        apply_complex_preference(self)
        apply_colorbar_width = getattr(self, "apply_colorbar_width_preference", None)
        if callable(apply_colorbar_width):
            apply_colorbar_width()


    def apply_axis_major_tick_count_preference(self):
        """Apply the target number of labelled major ticks to every plot axis."""

        for side in ("left", "bottom", "right", "top"):
            _configure_major_ticks(
                self.plot.getAxis(side),
                self.config.get(AXIS_MAJOR_TICK_COUNT_KEY),
                )

        colorbar = getattr(self, "bar", None)
        get_axis = getattr(colorbar, "getAxis", None)
        if callable(get_axis):
            for side in ("left", "bottom", "right", "top"):
                axis = get_axis(side)
                if axis is not None:
                    _configure_major_ticks(
                        axis,
                        self.config.get(AXIS_MAJOR_TICK_COUNT_KEY),
                        )

        self.plot.update()
        viewport = getattr(self.widget, "viewport", None)
        if callable(viewport):
            viewport().update()


    def show_preferences_dialog(self, initial_tab: str | None = None, *, focus_setting: str | None = None):
        """
        Opens the shared preferences dialog from a plot window.

        """
        main_window = main_window_for(self)
        owner = main_window if main_window is not None else self
        config = getattr(owner, "config", self.config)

        if config is not self.config:
            self.config = config

        dialog = PreferencesDialog(config, self)
        if initial_tab is not None:
            dialog.select_page(initial_tab, focus_setting)
        if hasattr(owner, "apply_current_settings"):
            dialog.preferencesApplied.connect(owner.apply_current_settings)
        else:
            dialog.preferencesApplied.connect(self.apply_current_settings)
        dialog.preferencesApplied.connect(
            lambda: self.show_status("Preferences saved.", 3000)
            )
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()


    @staticmethod
    def request_application_quit():
        """
        Closes the main window first so its normal quit handling still applies.

        """
        app = qtw.QApplication.instance()
        if not isinstance(app, qtw.QApplication):
            return

        for window in app.topLevelWidgets():
            if window.__class__.__name__ == "MainWindow":
                quit_application = getattr(window, "quit_application", None)
                if callable(quit_application):
                    quit_application()
                else:
                    window.close()
                return

        app.closeAllWindows()


    @staticmethod
    def request_close_all_plots():
        """
        Closes all plot windows through the main window.

        """
        app = qtw.QApplication.instance()
        if not isinstance(app, qtw.QApplication):
            return

        for window in app.topLevelWidgets():
            if hasattr(window, "closeAll"):
                window.closeAll()
                return
    
    
    #Note, this is an overwrite of core QMainWindow function
    def createPopupMenu(self) -> "qtw.QMenu":
        """
        Produces a pop-up/context menu.
        Displays all toolbars/dockwidgets to allow for toggle on/off

        Returns
        -------
        menu : PyQt6.QtWidgets.QMenu
            Context menu to be displayed.

        """
        menu = qtw.QMenu(self)
    
        # Fetching QToolBar and QDockWidget
        widgets = self.findChildren((qtw.QToolBar, qtw.QDockWidget))
    
        # Set actions
        for widget in widgets:
            assert isinstance(widget, (qtw.QToolBar, qtw.QDockWidget))
            action = widget.toggleViewAction()
            if isinstance(action, QtGui.QAction):
                menu.addAction(action)
    
        return menu
        
    @property
    def axis_options(self) -> dict[str, str]:
        """
        Returns the currently selected axis in the axis dropdown boxes

        Returns
        -------
        dict{str: str}
            Dictionary in form {axis_name: parameter_name}.

        """
        return {k: v.currentText() for k, v in self.axis_dropdown.items()}
    
    
###############################################################################
#Events

    def keyPressEvent(self, event):
        if event.key() == QtCore.Qt.Key.Key_Escape and self.__dict__.get("marquee") is not None:
            self.clear_marquee()
            event.accept()
            return

        super().keyPressEvent(event)

    
    @QtCore.pyqtSlot(bool)
    def closeEvent(self, event):
        """
        Handles close admin on close event. 
        Sends signal, closed, to Main window to further handle event.

        Parameters
        ----------
        Unused but required by slot.

        """
        self._clear_cursor_hover()
        # Qt leaves child windows visible when their parent is merely closed.
        # Hide detached panels and reject editors before releasing the dataset
        # so they cannot act on a closed plot. Keep their widgets alive for
        # retained overlay sources.
        for panel in self.findChildren((qtw.QDockWidget, qtw.QToolBar)):
            panel.hide()
        for dialog in self.findChildren(qtw.QDialog):
            dialog.reject()
        dispose_export_dialog = getattr(
            self,
            "_dispose_plot_export_dialog",
            None,
        )
        if callable(dispose_export_dialog):
            dispose_export_dialog()
        self.visible = False
        self._closed = True
        if not self.has_source_owner:
            self.cancel_plot_refresh()
        overlay = self.__dict__.get("plot_state_overlay")
        if overlay is not None:
            overlay.hide()
        self.closed.emit(self)

        self.source_lifetime.retire_after_close(self, lambda: self.refresh_blocks_retirement)

        # Recheck ownership and the lease after close listeners have run.
        self._ensure_refresh_monitor()


    def heatmap_scene_sample(
        self, view: pg.ViewBox, point: QtCore.QPointF,
    ) -> tuple[int, int, float, float, float | complex] | None:
        """Only plots with a primary heatmap supply a cell under the cursor."""
        return None

    @QtCore.pyqtSlot(object)
    def mouseMoved(self, pos):
        """
        Handles event for moving mouse over plot widget. Updates labels defined
        in self.initLabels().

        Parameters
        ----------
        pos : PyQt6.<something?>
            The cursor position object.

        """
        self._last_cursor_scene_pos = pos
        # Ignore if not in plot widget
        if not self.plot.sceneBoundingRect().contains(pos):
            self._clear_cursor_hover()
            self._set_cursor_index_label("")
            if hasattr(self, "hide_hover_pixel_outline"):
                self.hide_hover_pixel_outline()
            z_label = self.pos_labels.get("z")
            if z_label is not None:
                z_label.setText("")
            return
    
        # get x, y values.
        try:
            viewbox_getter = (
                getattr(self, "_primary_heatmap_viewbox", None)
                if getattr(self, "operation_kind", None) == "plot2d" else None
            )
        except RuntimeError:
            viewbox_getter = None
        coordinate_viewbox = (
            viewbox_getter() if callable(viewbox_getter) else self.plot.vb
        )
        if coordinate_viewbox is None:
            coordinate_viewbox = self.plot.vb
        line = self.__dict__.get("line")
        line_axes = ("x", "y")
        line_viewbox_getter = getattr(line, "getViewBox", None)
        if not callable(viewbox_getter) and callable(line_viewbox_getter):
            try:
                line_viewbox = line_viewbox_getter()
            except RuntimeError:
                line_viewbox = None
            if line_viewbox is not None:
                coordinate_viewbox = line_viewbox
                line_axes = (
                    self._axis_scale_axis_for_line(line, "x"),
                    self._axis_scale_axis_for_line(line, "y"),
                )
        mousePoint = coordinate_viewbox.mapSceneToView(pos)
        try:
            semantic_axes_getter = getattr(
                self,
                "_primary_heatmap_semantic_axes",
                None,
            ) if getattr(self, "operation_kind", None) == "plot2d" else None
        except RuntimeError:
            semantic_axes_getter = None
        semantic_x, semantic_y = (
            semantic_axes_getter()
            if callable(semantic_axes_getter)
            else line_axes
        )
        physical_x = cast(float, self.view_to_data(semantic_x, mousePoint.x()))
        physical_y = cast(float, self.view_to_data(semantic_y, mousePoint.y()))
        
        index_txt = ""
        
        if "_cursor_z_separator" in self.__dict__:
            self._cursor_z_separator.show()
            self.pos_labels["z"].show()
        # For 2d plots.
        if self.pos_labels.get("z", 0):
            sample = self.heatmap_scene_sample(coordinate_viewbox, pos)
            if sample is not None:
                self._highlight_cursor_heatmap()
                i, j, x, y, z = sample
                index_txt = f"[{i},{j}]"
                physical_x, physical_y = x, y
                set_cursor_value(
                    self, "z", z,
                    as_complex=self.__dict__.get("complex_samples") is not None or isinstance(z, complex),
                )
                if hasattr(self, "show_hover_pixel_outline"):
                    self.show_hover_pixel_outline(i, j)
                else:
                    self.z_index = [i, j]
            else:
                self._clear_cursor_highlight()
                self.pos_labels["z"].setText("")
                if hasattr(self, "hide_hover_pixel_outline"):
                    self.hide_hover_pixel_outline()
                else:
                    self.z_index = None
        else:
            self._clear_cursor_highlight()
            index = self._nearest_1d_array_index(mousePoint.x())
            if index is not None:
                index_txt = f"[{index}]"

        # Update text
        self._set_cursor_index_label(index_txt)
        set_cursor_value(self, "x", physical_x)
        set_cursor_value(self, "y", physical_y)
        
            
    @QtCore.pyqtSlot(float)
    def monitorIntervalChanged(self, interval):
        """
        Apply the shared refresh interval to this plot's reader timer.

        Parameters
        ----------
        interval : float
            Time in seconds to change refresh timer to.

        """
        remember_refresh_interval(self.spinBox, interval)
        was_monitoring = self.monitor.isActive()
        self.monitor.stop()
        if not self._can_process_refresh():
            return
        # An edit can pre-empt the tick that would explain why polling stopped.
        if was_monitoring and self._report_automatic_reader_issue():
            return
        if interval > 0 and self._refresh_monitor_required():
            self.monitor.start(refresh_milliseconds(interval))
            
            
    def add_or_remove_operations(self, key: str, func: Callable[..., object] | None = None) -> None:
        """
        Adds a callable function to be passed to the operations for the worker

        Parameters
        ----------
        key : str
            A key to track the function.
        func : callable, optional
            Function to be added to the tracker. If None is passed instead of a
            callable, the key is instead removed from the tracker.

        """
        # Remove item if func is none
        if func is None and self.operations.get(key, 0) != 0:
            self.operations.pop(key)
        else: # otherwise add to list
            self.operations[key] = func
        
        # Force update
        self.refreshWindow(force=True)
    
    
    @QtCore.pyqtSlot()
    def change_axis(self, key : str):
        """
        Event handler for axis dropdown menu selection change.
        Switches the axes based on user selection and calls a forced refresh.

        Parameters
        ----------
        key : str
            The axis label (x or y) which has been changed.

        Raises
        ------
        ValueError
            Error catch for rare cases where dropdown menus fail to correctly
            update.

        """
        previous = self._axis_selection
        duplicates = [k for k, v in self.axis_dropdown.items()
                          if self.axis_dropdown[key].currentText() == v.currentText()
                          and k != key
                     ]
        
        # If both boxes show the same value, switch second box to original value
        if len(duplicates) == 1:
            dropdown = self.axis_dropdown[duplicates[0]]
            with blocked_signals(dropdown):
                dropdown.setCurrentIndex(dropdown.findText(previous[key]))

        self._axis_selection = self.axis_options
        self.refreshWindow(force=True)
