"""Shared host requirements for the plot-window feature mixins.

A mixin requires these methods; it does not supply a second implementation of
another feature's methods. The cooperative base shares the closed state
and the optional commands for database-backed compositions.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._plot_lifetime import PlotLifetime

if TYPE_CHECKING:
    import pyqtgraph as pg
    from PyQt6 import QtGui

    from ._axis_edit_session import AxisEditSession
    from ._commands import CommandSpec
    from ._dataset_handle import TraceKey
    from ._mixed_plots import MixedPlotMixin
    from ._plot_appearance import PlotEntry, PlotKind


@dataclass(frozen=True, slots=True)
class PlotSourceActions:
    """Database operations bound to the plot receiving an edit."""

    candidates: Callable[[PlotKind], list[tuple[str, TraceKey]]]
    add_trace: Callable[[TraceKey], bool | None]
    add_heatmap: Callable[[TraceKey], bool | None]
    promote: Callable[[Sequence[PlotEntry]], MixedPlotMixin | None]


class PlotClosedDuringSetup(InterruptedError):
    """A synchronous callback closed the plot before setup could commit."""


class PlotHost:
    source_actions: PlotSourceActions | None = None
    _closing = False
    _closed = False
    _source_lifetime: PlotLifetime | None = None

    @property
    def source_lifetime(self) -> PlotLifetime:
        if self._source_lifetime is None:
            self._source_lifetime = PlotLifetime()
        return self._source_lifetime

    @property
    def is_closed(self) -> bool:
        """A closed plot may still supply samples to an overlay or cut."""
        return self._closed

    @property
    def appearance_session(self) -> AxisEditSession | None:
        """Standalone editors apply changes directly, without a preview."""
        return None

    def accepts_plot_edits(self, session: AxisEditSession | None = None) -> bool:
        """Cancel belongs to the initiating editor, even after the dialog clears it."""
        return (not self._closing and not self.is_closed
                and (session is None or session.accepts_addition(self)))

    def require_open_for_setup(self, session: AxisEditSession | None = None) -> None:
        if not self.accepts_plot_edits(session):
            raise PlotClosedDuringSetup("The plot was closed during initialisation.")

    if TYPE_CHECKING:
        def show_status(self, message: str, timeout: int = 5000) -> None: ...
        def show_plot_state(
            self, title: object, detail: object | None = None, kind: str = "info",
        ) -> None: ...
        def hide_plot_state(self) -> None: ...
        def show_error(
            self, title: str, message: str, details: str | None = None,
        ) -> None: ...
        def register_shortcut(
            self, action: QtGui.QAction,
            shortcut: str | QtGui.QKeySequence | list[QtGui.QKeySequence]
                | tuple[QtGui.QKeySequence, ...] | CommandSpec,
            status_tip: str | None = None,
        ) -> None: ...
        @staticmethod
        def formatNum(num: float, sf: int = 3) -> str: ...
        def format_cursor_number(self, value: float) -> str: ...
        def _set_cursor_index_label(self, text: str) -> None: ...
        def _cursor_1d_x_data(self) -> Any: ...
        def axis_pair_viewbox(self, x_side: str, y_side: str) -> pg.ViewBox: ...
        def ensure_axis_views(self, *, top: bool = False, right: bool = False) -> None: ...
        def refresh_auto_ranges(self) -> None: ...
        def apply_axis_major_tick_count_preference(self) -> None: ...
        def _update_plot_annotation(self) -> None: ...
        def _add_plot_overlay(self, item: Any, viewbox: Any = None) -> None: ...
        def _marquee_viewbox(self) -> Any: ...
        def _marquee_axis_assignment_changed(self) -> None: ...
        def _update_native_precision_status(self) -> None: ...
        def _heatmap_colorbar_items(self) -> list[Any]: ...
        def current_colour_map_name(self) -> str: ...
        def available_colour_maps(self) -> tuple[str, ...]: ...
        def setColorbarColorMap(self, name: str) -> bool: ...
        def _colour_fit_options(self) -> tuple[bool, int]: ...
        def _data_colorbar_levels(self) -> tuple[float, float] | None: ...
        def refreshWindow(self, force: bool = False) -> None: ...
        def require_stable_display(self) -> None: ...
        def clear_marquee(self) -> None: ...
        def _cursor_inside_plot(self, pos: Any) -> bool: ...
        def _highlight_cursor_trace(self, line: Any) -> None: ...
        def _refresh_cursor_hover(self) -> None: ...
        def _clear_cursor_hover(self) -> None: ...
