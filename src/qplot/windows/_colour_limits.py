"""Manual colour limits shared by heatmaps, overlays and volume planes."""

from dataclasses import dataclass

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


@dataclass(frozen=True, eq=False)
class ColourLimitsSnapshot(PlotSnapshot):
    """Include the manual range when a publication can change the colour unit."""

    _colorbar_manual_levels: tuple[float, float] | None | Absent
