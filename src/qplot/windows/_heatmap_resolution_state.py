"""Publish resolution explanations with the heatmap image they describe."""

from qplot.tools.heatmap_resolution import HeatmapResolutionReport

from ._plot_publication import CLEARED_HEATMAP_OUTCOMES, StagedDisplay


class HeatmapResolutionState(StagedDisplay[HeatmapResolutionReport | None]):
    clear_on = CLEARED_HEATMAP_OUTCOMES

    def reset(self) -> None:
        self.clear()
