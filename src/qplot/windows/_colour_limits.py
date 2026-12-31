"""Manual colour limits shared by heatmaps, overlays and volume planes."""

from dataclasses import dataclass
from math import isfinite
from typing import Any

from ._plot_host import PlotHost
from ._plot_publication import Absent, PlotSnapshot


class ColourLimits(PlotHost):
    """Retain accepted limits independently of the bar and any in-progress edit."""

    _colorbar_manual_levels: tuple[float, float] | None = None

    @property
    def manual_colour_limits(self) -> tuple[float, float] | None:
        return self._colorbar_manual_levels

    @property
    def uses_automatic_colour_limits(self) -> bool:
        return self._colorbar_manual_levels is None

    def retain_colour_limits(self, levels: tuple[float, float]) -> None:
        """Remember a validated edit or an existing display without redrawing."""
        self._colorbar_manual_levels = levels

    def release_colour_limits(self) -> None:
        """Allow automatic fitting when the caller next updates the display."""
        self._colorbar_manual_levels = None

    @staticmethod
    def _normalise_colorbar_levels(levels: Any) -> tuple[float, float] | None:
        """Read finite, ordered endpoints. Rendering checks the span separately."""
        try:
            low, high = levels
            low, high = float(low), float(high)
        except (TypeError, ValueError):
            return None
        if not isfinite(low) or not isfinite(high) or low >= high:
            return None
        return low, high

    def _colorbar_levels_from_bar(self, bar: Any) -> tuple[float, float] | None:
        try:
            levels = bar.levels()
        except (AttributeError, TypeError, ValueError):
            return None
        return self._normalise_colorbar_levels(levels)


@dataclass(frozen=True, eq=False)
class ColourLimitsSnapshot(PlotSnapshot):
    """Include the manual range when a publication can change the colour unit."""

    _colorbar_manual_levels: tuple[float, float] | None | Absent
