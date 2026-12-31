"""Immediate plot sources and the overlays retaining them.

The source owns its lifetime. Each consumer owns its warning and interval connection.
Line and heatmap owners retain their distinct monitor/reload/cancellation policies on release.
All operations run on the GUI thread.
"""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from PyQt6 import QtCore, QtWidgets

from ._dataset_handle import INCOMPLETE_VIEW_WARNING
from ._fenced_work import quietly
from ._refresh_interval import refresh_interval_value, set_refresh_interval

if TYPE_CHECKING:
    from ._plot_refresh import PlotRefreshMixin


def attached_plot_sources(window: Any, *, per_entry: bool = False) -> tuple[Any, ...]:
    """Snapshot immediate overlays in registry order, including hidden entries.

    A title counts measurements. A per-plot action visits each source once,
    without following the source's own overlays or a volume cut's parent.
    """
    state = window.__dict__
    line = state.get("line")
    seen = {id(window)}
    sources = []
    for name in ("lines", "heatmaps"):
        registry = state.get(name)
        if not isinstance(registry, Mapping):
            continue
        for item in tuple(registry.values()):
            if item is line or item is window:
                continue
            source = getattr(item, "from_win", None)
            if source is None or (not per_entry and id(source) in seen):
                continue
            sources.append(source)
            seen.add(id(source))
    return tuple(sources)


def is_frozen_plot(window: Any) -> bool:
    """A detached snapshot retains the samples and projection it captured."""
    return getattr(window, "is_frozen_plot", False)


class _SourceWarning(QtWidgets.QLabel):
    """Keep a retained source's failure visible through unrelated host loads."""

    def __init__(self, source, parent):
        super().__init__(parent)
        self.source = source
        self.sync_shared_warning = parent.sync_source_warning if source.dataset_key == parent.dataset_key else None
        self.setObjectName("plotSourceStartFailure")
        self.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setMargin(5)
        self.failure = (
            f"Plot update failed or was cancelled for {source.param.name}. "
            f"Data may be out of date ({source.name}). "
            "Use Refresh runs and live plots in the database window to retry."
        )
        source.end_wait.connect(self.sync)
        source.closed.connect(self.sync)

    def retire(self) -> None:
        # Even queued signals must no longer refresh the warning or its host.
        self.source = None
        quietly(lambda: self.hide(), "Hiding plot source warning failed", __name__)
        quietly(lambda: self.deleteLater(), "Deleting plot source warning failed", __name__)

    @QtCore.pyqtSlot()
    def sync(self):
        if self.source is None:
            return
        messages = []
        if self.sync_shared_warning is not None:
            self.sync_shared_warning()
        elif self.source.source_may_be_incomplete:
            messages.append(f"{self.source.name} · {INCOMPLETE_VIEW_WARNING}")
        if self.source is None:
            return
        if self.source.plot_update_failed:
            messages.append(self.failure)
        self.setText("\n".join(messages))
        if self.source is not None:
            self.setVisible(bool(messages))


class SourceConsumerRegistration:
    def __init__(self, source: "PlotRefreshMixin") -> None:
        self.source = source
        self._release: Callable[[], int] | None = None
        self._warning: _SourceWarning | None = None
        self._disconnect_interval: Callable[[], None] | None = None

    def register(self, parent: Any) -> bool:
        """Retain before callbacks so the caller can roll back partial setup."""
        if self._release is not None:
            return False
        source = self.source
        release = source.source_lifetime.retain()
        self._release = release
        from ._plotWin import plotWidget

        if isinstance(source, plotWidget) and isinstance(parent, plotWidget):
            warning = _SourceWarning(source, parent)
            if self._release is not release:
                warning.retire()
                return False
            self._warning = warning
            parent.add_source_warning(warning)
            if self._release is not release:
                return False
            warning.sync()
            if self._release is not release:
                return False
        if not source.visible:
            parent_spinbox = getattr(parent, "spinBox", None)
            source_spinbox = getattr(source, "spinBox", None)
            if parent_spinbox is not None and source_spinbox is not None:
                def sync_interval(_interval: float | None = None) -> None:
                    if self._release is not release:
                        return
                    interval = refresh_interval_value(parent_spinbox)
                    if self._release is not release:
                        return
                    set_refresh_interval(source_spinbox, interval)
                    if self._release is release:
                        source.monitorIntervalChanged(interval)

                sync_interval()
                if self._release is not release:
                    return False
                signal = parent_spinbox.valueChanged

                def disconnect() -> None:
                    quietly(
                        lambda: signal.disconnect(sync_interval),
                        "Plot source interval disconnection failed",
                        __name__,
                    )

                signal.connect(sync_interval)
                if self._release is not release:
                    disconnect()
                    return False
                self._disconnect_interval = disconnect
        return True

    def stop_refresh(self) -> bool:
        """Stop the source clock and report whether its owner handles cancellation."""
        cancel = getattr(self.source, "cancel_plot_refresh", None)
        if callable(cancel):
            cancel()
            return True
        monitor = getattr(self.source, "monitor", None)
        if monitor is not None:
            monitor.stop()
        return False

    def release(self) -> int | None:
        """Detach first, then count the consumers that survived cleanup callbacks."""
        release, self._release = self._release, None
        if release is None:
            return None
        warning, self._warning = self._warning, None
        disconnect, self._disconnect_interval = self._disconnect_interval, None
        if disconnect is not None:
            disconnect()
        if warning is not None:
            warning.retire()
        return release()
