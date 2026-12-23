"""Display axis identities shared by the renderers, cursor and range editor."""

from dataclasses import dataclass
from typing import Literal

AxisName = Literal["x", "y", "x2", "y2"]
TRANSPOSED_AXIS: dict[AxisName, AxisName] = {"x": "y", "y": "x", "x2": "y2", "y2": "x2"}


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
