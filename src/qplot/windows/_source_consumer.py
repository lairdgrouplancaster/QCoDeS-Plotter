"""Immediate plot sources and the overlays retaining them.

Consumers own registration and interval connections here. The line and heatmap
owners retain their distinct monitor/reload/cancellation policies on release.
All operations run on the GUI thread.
"""

from collections.abc import Mapping
from typing import Any

from PyQt6 import QtCore, QtWidgets

from ._dataset_handle import INCOMPLETE_VIEW_WARNING
from ._plot_lifetime import retire_closed_plot
from ._refresh_interval import refresh_interval_value, set_refresh_interval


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
        parent.add_source_warning(self)
        self.sync()

    @QtCore.pyqtSlot()
    def sync(self):
        messages = []
        if self.sync_shared_warning is not None:
            self.sync_shared_warning()
        elif self.source.source_may_be_incomplete:
            messages.append(f"{self.source.name} · {INCOMPLETE_VIEW_WARNING}")
        if self.source.plot_update_failed:
            messages.append(self.failure)
        self.setText("\n".join(messages))
        self.setVisible(bool(messages))


class SourceConsumerRegistration:
    def __init__(self, source: Any) -> None:
        self.source = source
        self._registered = False
        self._warning: _SourceWarning | None = None
        self._interval_signal: Any = None
        self._interval_slot: Any = None

    def register(self, parent: Any) -> bool:
        """Retain once and follow a hidden source's host interval.

        Commit ownership before connecting: if setup raises, the consumer's
        existing cleanup can still release this registration.
        """
        if self._registered:
            return False
        source = self.source
        source._merged_trace_users = max(int(getattr(source, "_merged_trace_users", 0)), 0) + 1
        self._registered = True
        from ._plotWin import plotWidget

        if isinstance(source, plotWidget) and isinstance(parent, plotWidget):
            self._warning = _SourceWarning(source, parent)
        if not getattr(source, "visible", True):
            parent_spinbox = getattr(parent, "spinBox", None)
            source_spinbox = getattr(source, "spinBox", None)
            if parent_spinbox is not None and source_spinbox is not None:
                def sync_interval(_interval):
                    interval = refresh_interval_value(parent_spinbox)
                    set_refresh_interval(source_spinbox, interval)
                    source.monitorIntervalChanged(interval)

                sync_interval(refresh_interval_value(parent_spinbox))
                signal = getattr(parent_spinbox, "valueChanged", None)
                if signal is not None:
                    signal.connect(sync_interval)
                    self._interval_signal = signal
                    self._interval_slot = sync_interval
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
        """Disconnect once; return remaining consumers, or None if already released."""
        if not self._registered:
            return None
        remaining = max(int(getattr(self.source, "_merged_trace_users", 1)) - 1, 0)
        self.source._merged_trace_users = remaining
        self._registered = False
        if self._warning is not None:
            self._warning.hide()
            self._warning.deleteLater()
            self._warning = None
        if self._interval_signal is not None:
            try:
                self._interval_signal.disconnect(self._interval_slot)
            except (TypeError, RuntimeError):
                # A deleted sender or already disconnected signal needs no work.
                pass
            self._interval_signal = None
            self._interval_slot = None
        if remaining == 0:
            retire_closed_plot(self.source)
        return remaining
