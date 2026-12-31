"""Shared preferences and geometry for newly opened plot windows."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PyQt6.QtCore import QRect
    from PyQt6.QtWidgets import QWidget

    from qplot.configuration.config import config as Config

PLOT_TILE_ROWS_KEY = "user_preference.plot_tile_rows"
PLOT_TILE_COLUMNS_KEY = "user_preference.plot_tile_columns"


def plot_tile_grid(config: Config) -> tuple[int, int]:
    """Return the configured (rows, columns) grid."""
    return config.get(PLOT_TILE_ROWS_KEY), config.get(PLOT_TILE_COLUMNS_KEY)


def plot_tile_size(config: Config, screenrect: QRect) -> tuple[int, int]:
    """Size plots to their grid cells, retaining the configured frame margin."""
    rows, columns = plot_tile_grid(config)
    fraction = min(1.0, 2 * config.get("GUI.plot_frame_fraction"))
    return (
        max(1, int(fraction * screenrect.width() / columns)),
        max(1, int(fraction * screenrect.height() / rows)),
    )


class PlotTiling:
    """A row-major placement cursor for one main window."""

    def __init__(self, config: Config, screen: QRect) -> None:
        self._config = config
        self._screen = screen
        self._grid = plot_tile_grid(config)
        self._index = 0

    @property
    def next_position(self) -> tuple[int, int]:
        """A change to either grid dimension restarts the sequence."""
        grid = plot_tile_grid(self._config)
        if grid != self._grid:
            self._grid, self._index = grid, 0
        rows, columns = grid
        row, column = divmod(self._index, columns)
        rect = self._screen
        return (
            rect.left() + column * rect.width() // columns,
            rect.top() + row * rect.height() // rows,
        )

    def place(self, window: QWidget) -> None:
        position = self.next_position
        rows, columns = self._grid
        # Moving a widget may open another plot before this call returns.
        self._index = (self._index + 1) % (rows * columns)
        window.move(*position)
