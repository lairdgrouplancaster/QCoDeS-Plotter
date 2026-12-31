"""Display axis identities shared by the renderers, cursor and range editor."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from ._signal_blocking import blocked_signals

if TYPE_CHECKING:
    from PyQt6.QtWidgets import QComboBox

AxisName = Literal["x", "y", "x2", "y2"]
TRANSPOSED_AXIS: dict[AxisName, AxisName] = {"x": "y", "y": "x", "x2": "y2", "y2": "x2"}


def displayed_axis_names(window: Any, initial: dict[str, str] | None = None) -> dict[str, str]:
    """Match an installed heatmap, even when the selectors request a retry.

    Before the first grid there is only the initial selection. Line plots
    exchange their samples immediately and sweeps have a fixed-axis selector.
    """
    if getattr(window, "operation_kind", None) == "plot2d":
        parameters = getattr(window, "axis_param", {})
        if all(getattr(parameters.get(axis), "name", None) for axis in ("x", "y")):
            return {axis: parameters[axis].name for axis in ("x", "y")}
    return dict(window.axis_options if initial is None else initial)


@dataclass(frozen=True, slots=True)
class AxisSwap:
    """Current primary axes and the renderer's way of requesting a change."""

    names: tuple[str, str]
    request: Callable[[dict[str, str]], None]
    enabled: bool

    def target(self, swapped: bool) -> dict[str, str]:
        x, y = self.names[::-1] if swapped else self.names
        return {"x": x, "y": y}


class PlotAxisSelection:
    """Orient the primary dataset independently of the available overlays."""

    if TYPE_CHECKING:
        axis_dropdown: dict[str, QComboBox]
        axis_options: dict[str, str]

        def _axis_swap(self) -> AxisSwap | None: ...

    def can_swap_plot_axes(self) -> bool:
        swap = self._axis_swap()
        return swap is not None and swap.enabled

    def plot_axes_swapped(self) -> bool:
        swap = self._axis_swap()
        return swap is not None and self.axis_options == swap.target(True)

    def set_plot_axes_swapped(self, swapped: bool) -> bool:
        swap = self._axis_swap()
        if swap is None or not swap.enabled:
            return False
        swap.request(swap.target(swapped))
        return True

    def restore_axis_selection(self, x: str, y: str) -> None:
        """Set both physical parameters without submitting an intermediate load."""
        horizontal, vertical = self.axis_dropdown["x"], self.axis_dropdown["y"]
        with blocked_signals(horizontal, vertical):
            horizontal.setCurrentText(x)
            vertical.setCurrentText(y)
        self._axis_selection = self.axis_options


def reversible_axes(dropdowns: Mapping[str, "QComboBox"], names: tuple[str, str]) -> bool:
    return set(dropdowns) == {"x", "y"} and all(
        dropdown.findText(name) >= 0 for dropdown in dropdowns.values() for name in names
    )


@dataclass(frozen=True)
class AxisSpec:
    name: AxisName
    label: str
    side: str
    dimension: Literal["x", "y"]
    tooltip: str
    opposite: AxisName

    @property
    def assignment_side(self) -> str:
        return self.side.capitalize()

    @property
    def number(self) -> int:
        return 0 if self.dimension == "x" else 1


AXIS_SPECS = (
    AxisSpec("x", "X", "bottom", "x", "Bottom horizontal axis", "x2"),
    AxisSpec("y", "Y", "left", "y", "Left vertical axis", "y2"),
    AxisSpec("x2", "X2", "top", "x", "Top horizontal axis", "x"),
    AxisSpec("y2", "Y2", "right", "y", "Right vertical axis", "y"),
)
AXIS_BY_NAME = {spec.name: spec for spec in AXIS_SPECS}
X_SIDES = tuple(spec.assignment_side for spec in AXIS_SPECS if spec.dimension == "x")
Y_SIDES = tuple(spec.assignment_side for spec in AXIS_SPECS if spec.dimension == "y")
AXIS_ALIASES = {
    alias: spec.name for spec in AXIS_SPECS for alias in (spec.name, spec.side)
}


def axis_pair(x_side: str, y_side: str) -> tuple[AxisName, AxisName]:
    """Match the selected side within each dimension, defaulting to primary."""
    return (
        "x2" if x_side == AXIS_BY_NAME["x2"].assignment_side else "x",
        "y2" if y_side == AXIS_BY_NAME["y2"].assignment_side else "y",
    )


def normalised_sides(x_side: str, y_side: str) -> tuple[str, str]:
    x, y = axis_pair(x_side, y_side)
    return AXIS_BY_NAME[x].assignment_side, AXIS_BY_NAME[y].assignment_side


def transposed_sides(x_side: str, y_side: str) -> tuple[str, str]:
    x, y = axis_pair(x_side, y_side)
    return AXIS_BY_NAME[TRANSPOSED_AXIS[y]].assignment_side, AXIS_BY_NAME[TRANSPOSED_AXIS[x]].assignment_side
