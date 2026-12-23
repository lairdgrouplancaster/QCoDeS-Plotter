"""Retire a closed Qt plot after its last consumer and refresh callback."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PyQt6 import QtCore

if TYPE_CHECKING:
    from ._plot_refresh import PlotRefreshMixin


def close_superseded_plot(window: Any) -> None:
    """Retire a replaced source or temporary preview during internal cleanup."""
    from ._export_tasks import cancel_owner_exports

    cancel_owner_exports(window)
    window.close()


def retire_closed_plot(window: PlotRefreshMixin) -> None:
    """Queue native deletion; retained overlay sources stay available."""
    if not isinstance(window, QtCore.QObject):
        return
    state = window.__dict__
    if (not state.get("_closed", False) or state.get("_merged_trace_users", 0) > 0
            or state.get("_plot_retirement_timer") is not None):
        return
    timer = QtCore.QTimer(window)
    timer.setInterval(25)
    state["_plot_retirement_timer"] = timer

    def retire() -> None:
        if not state.get("_closed", False) or state.get("_merged_trace_users", 0) > 0:
            timer.stop()
            state.pop("_plot_retirement_timer", None)
            timer.deleteLater()
            return
        if window.refresh_blocks_retirement:
            return
        timer.stop()
        window.deleteLater()

    timer.timeout.connect(retire)
    timer.start()
