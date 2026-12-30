"""Choose physical axes for a dropped dataset before mutating the plot."""

from dataclasses import dataclass
from typing import Any

from PyQt6 import QtWidgets as qtw

from ._config_persistence import persist_config_value
from ._native_averaging import visible_trace
from ._plot_axes import X_SIDES, Y_SIDES, displayed_axis_names
from ._plot_transform_labels import native_axis_quantities
from ._window_controls import CONFIRM_INCOMPATIBLE_AXES_KEY


def displayed_axis_parameter(window: Any, axis: str) -> Any:
    parameters = getattr(window, "axis_param", {})
    parameter = parameters.get(axis)
    if parameter is not None:
        return parameter
    name = displayed_axis_names(window).get(axis)
    if name == getattr(window.param, "name", None):
        return getattr(window, "display_param", None) or window.param
    return getattr(window, "param_dict", {}).get(name)


def window_display_unit(window: Any) -> str | None:
    """Return the displayed dependent-value unit without reopening the source."""
    try:
        state = window.__dict__
    except (AttributeError, RuntimeError):
        state = {}
    parameter = state.get("display_param") or state.get("param")
    if parameter is None:
        try:
            parameter = getattr(window, "display_param", None) or getattr(window, "param", None)
        except RuntimeError:
            parameter = None
    unit = getattr(parameter, "unit", None)
    return None if unit is None else str(unit).strip()


def heatmap_colour_source(target: Any) -> Any:
    """Line plots use the first heatmap as the reference for unit comparisons."""
    if getattr(target, "operation_kind", None) != "plot1d":
        return target
    first = next(iter(target.__dict__.get("heatmaps", {}).values()), None)
    return first.from_win if first is not None else None


def heatmap_colour_units(target: Any, source: Any) -> tuple[str | None, str | None]:
    reference = heatmap_colour_source(target)
    return window_display_unit(reference if reference is not None else source), window_display_unit(source)


def heatmap_colour_unit_error(target_unit: str | None, source_unit: str | None) -> str | None:
    if target_unit is None or source_unit is None:
        return "the displayed value units are unavailable"
    if target_unit != source_unit:
        return "the displayed value units do not match"
    return None


@dataclass(frozen=True)
class _AxisIdentity:
    name: Any
    unit: str | None
    independent: bool


def _axis_identity(window: Any, axis: str, parameter: Any) -> _AxisIdentity:
    """Coordinates match by name and unit; measured values match by unit."""
    unit = getattr(parameter, "unit", None)
    name = displayed_axis_names(window).get(axis)
    independent = name in getattr(window.param, "depends_on_", ())
    return _AxisIdentity(
        name,
        None if unit is None else str(unit or "").strip(),
        independent,
    )


def _axes_match(existing: _AxisIdentity | None, incoming: _AxisIdentity) -> bool:
    return (existing is not None and incoming.unit is not None
            and existing.unit == incoming.unit
            and (existing.name == incoming.name
                 or not (existing.independent or incoming.independent)))


def dataset_axis_entries(target: Any, kind: str, key: Any):
    """Yield the axes currently assigned to one dataset."""
    if kind == "trace":
        trace = target.lines[key]
        style = target.trace_style(key)
        source = target.plot_source(kind, key)
        order = getattr(trace, "choose_from", None) or ("x", "y")
        for axis, side, source_axis in zip(
            ("x", "y"), (style.x_axis, style.y_axis), order, strict=True,
        ):
            parameter = target._trace_axis_parameter(trace, axis)
            yield side, _axis_identity(source, source_axis, parameter), parameter
    else:
        layer = target.heatmaps[key]
        source = target.plot_source(kind, key)
        order = ("x", "y") if source is target else layer.source_axis_order()
        if order is not None:
            for side, source_axis in zip(target._heatmap_axis_sides(layer), order, strict=True):
                parameter = displayed_axis_parameter(source, source_axis)
                yield side, _axis_identity(source, source_axis, parameter), parameter


def plot_axis_entries(target: Any, *, visible_only: bool = False):
    """Yield each dataset's physical axis, identity and displayed metadata."""
    def line_entries():
        for key, line in target.__dict__.get("lines", {}).items():
            if not visible_only or visible_trace(line):
                yield from dataset_axis_entries(target, "trace", key)

    def heatmap_entries():
        for key, layer in target.__dict__.get("heatmaps", {}).items():
            if not visible_only or target.heatmap_contributes(layer):
                yield from dataset_axis_entries(target, "heatmap", key)

    # Follow the same renderer priority and registry order as the axis labels.
    generators = (line_entries, heatmap_entries) if target.operation_kind == "plot1d" else (
        heatmap_entries, line_entries,
    )
    for entries in generators:
        yield from entries()


@dataclass(frozen=True)
class AxisWarning:
    """One incompatible displayed axis and its Plot Appearance explanation."""

    axis: str
    message: str


def dataset_axis_warning_details(target: Any, kind: str, key: Any) -> tuple[AxisWarning, ...]:
    """Share the exact mismatch decision between Plot Appearance and hovering."""
    references: dict[str, tuple[_AxisIdentity, Any]] = {}
    for side, identity, parameter in plot_axis_entries(target):
        references.setdefault(side, (identity, parameter))

    def quantity(parameter):
        name = getattr(parameter, "label", None) or getattr(parameter, "name", None) or "Unknown quantity"
        unit = getattr(parameter, "unit", None)
        return f"{name} ({'unknown units' if unit is None else str(unit).strip() or 'unitless'})"

    reasons = []
    for side, identity, parameter in dataset_axis_entries(target, kind, key):
        reference, plot_parameter = references[side]
        if not _axes_match(reference, identity):
            reason = f"{side} axis: dataset {quantity(parameter)} does not match plot {quantity(plot_parameter)}."
            if identity.name != reference.name and (identity.independent or reference.independent):
                reason += f" Coordinate names differ (dataset: {identity.name}; plot: {reference.name})."
            reasons.append(AxisWarning(side.lower(), reason))
    if kind == "heatmap":
        source = target.plot_source(kind, key)
        parameter = getattr(source, "display_param", None) or source.param
        reference_map = heatmap_colour_source(target)
        plot_parameter = getattr(reference_map, "display_param", None) or reference_map.param
        if heatmap_colour_unit_error(*heatmap_colour_units(target, source)):
            reasons.append(AxisWarning(
                "colour_scale",
                f"Colour scale: dataset {quantity(parameter)} does not match plot {quantity(plot_parameter)}.",
            ))
    return tuple(reasons)


def dataset_axis_warnings(target: Any, kind: str, key: Any) -> tuple[str, ...]:
    """Explain mismatches with the quantities labelling the assigned plot axes."""
    return tuple(warning.message for warning in dataset_axis_warning_details(target, kind, key))


def _occupied_axes(target: Any) -> dict[str, _AxisIdentity]:
    occupied: dict[str, _AxisIdentity] = {}
    for side, identity, _parameter in plot_axis_entries(target):
        occupied.setdefault(side, identity)
    return occupied


@dataclass(frozen=True)
class DropAxisPlan:
    axis_order: tuple[str, str]
    x_side: str
    y_side: str
    incompatible: tuple[str, ...]
    colour_unit_override: tuple[str | None, str | None] | None = None

    def approve(self, target: Any, source: Any) -> bool:
        if not self.incompatible or not target.config.get(CONFIRM_INCOMPATIBLE_AXES_KEY):
            return True
        reasons = "\n".join(f"• {reason}" for reason in self.incompatible)
        box = qtw.QMessageBox(
            qtw.QMessageBox.Icon.Warning,
            "Incompatible axes",
            f"Dataset to add: {source.label}\n"
            f"Target plot: {getattr(target, 'label', 'current plot')}\n\n"
            f"The axes are incompatible:\n\n{reasons}\n\n"
            f"Add {source.label} using the {self.x_side.lower()} and "
            f"{self.y_side.lower()} axes?",
            qtw.QMessageBox.StandardButton.Ok | qtw.QMessageBox.StandardButton.Cancel,
            target,
        )
        proceed = box.button(qtw.QMessageBox.StandardButton.Ok)
        if proceed is not None:
            proceed.setText("Add dataset anyway")
        box.setDefaultButton(qtw.QMessageBox.StandardButton.Cancel)
        do_not_show_again = qtw.QCheckBox("Do not show again", box)
        do_not_show_again.setToolTip("Disable future incompatible-axis warnings. Re-enable them in Preferences.")
        box.setCheckBox(do_not_show_again)
        result = box.exec()
        if result == qtw.QMessageBox.StandardButton.Ok and do_not_show_again.isChecked():
            persist_config_value(
                target, target.config, CONFIRM_INCOMPATIBLE_AXES_KEY, False,
                "the incompatible-axis warning preference",
            )
        return result == qtw.QMessageBox.StandardButton.Ok


@dataclass(frozen=True)
class _DropAxisCandidate:
    compatible_count: int
    unused_count: int
    plan: DropAxisPlan

    @property
    def priority(self) -> tuple[int, int]:
        return self.compatible_count, self.unused_count


def approved_drop_axes(target: Any, source: Any) -> DropAxisPlan | None:
    """Confirm the plan and recheck the initiating edit after the modal warning."""
    session = getattr(target, "appearance_session", None)
    plan = plan_drop_axes(target, source)
    if not plan.approve(target, source):
        return None
    if session is not None and not session.accepts_addition(target):
        return None
    return plan


def plan_drop_axes(target: Any, source: Any) -> DropAxisPlan:
    occupied = _occupied_axes(target)
    candidates = []
    for order in (("x", "y"), ("y", "x")):
        sides = []
        incompatible = []
        compatible_count = unused_count = 0
        parameters = {
            axis: displayed_axis_parameter(source, source_axis)
            for axis, source_axis in zip(("x", "y"), order, strict=True)
        }
        if getattr(source, "operation_kind", None) == "plot1d" and target.__dict__.get("lines"):
            # New traces inherit the host's native processing controls. Match
            # their resulting quantities rather than the source's raw units.
            parameters = native_axis_quantities(
                parameters["x"], parameters["y"], next(iter(target.lines.values())).opts,
            )
        for axis, source_axis, choices in zip(
            ("x", "y"), order, (X_SIDES, Y_SIDES), strict=True,
        ):
            parameter = parameters[axis]
            identity = _axis_identity(source, source_axis, parameter)
            matching = next((side for side in choices if _axes_match(occupied.get(side), identity)), None)
            unused = next((side for side in choices if side not in occupied), None)
            if matching is not None:
                sides.append(matching)
                compatible_count += 1
            elif unused is not None:
                sides.append(unused)
                unused_count += 1
            else:
                sides.append(choices[0])
                name = getattr(parameter, "label", None) or displayed_axis_names(source)[source_axis]
                incompatible.append(f"{name} does not match the {choices[0].lower()} axis.")
        candidates.append(_DropAxisCandidate(compatible_count, unused_count, DropAxisPlan(
            order, sides[0], sides[1], tuple(incompatible),
        )))
    # Stable ties keep the source's existing orientation.
    plan = max(candidates, key=lambda candidate: candidate.priority).plan
    heatmaps = target.__dict__.get("heatmaps", {})
    if getattr(source, "operation_kind", None) == "plot2d" and heatmaps:
        units = heatmap_colour_units(target, source)
        if heatmap_colour_unit_error(*units):
            target_unit, source_unit = units
            plan = DropAxisPlan(plan.axis_order, plan.x_side, plan.y_side, plan.incompatible + (
                f"The colour scale units do not match (source: {source_unit or 'unitless'}; "
                f"plot: {target_unit or 'unitless'}).",
            ), units)
    return plan


class DroppedAxisMapping:
    """Retain an approved mapping through source refreshes and X/Y swaps."""

    def __init__(self, target: Any, source: Any, order: tuple[str, str]):
        self.target = target
        self.source = source
        self.target_names = self._target_names()
        options = self._source_axis_options()
        self.source_names = tuple(options[axis] for axis in order)

    def _target_names(self) -> tuple[str, str]:
        options = displayed_axis_names(self.target)
        return options["x"], options["y"]

    def _source_axis_options(self) -> dict[str, str]:
        options = displayed_axis_names(self.source)
        if getattr(self.source, "operation_kind", None) == "sweeper":
            # A cut selects its fixed coordinate in axis_options['y'], but
            # its plotted Y samples remain the measured signal. A cut-axis
            # change must never transpose that signal into the old coordinate.
            options["y"] = self.source.param.name
        return options

    def axis_order(self) -> tuple[str, str] | None:
        options = self._source_axis_options()
        names = self.source_names
        target_names = self._target_names()
        if not getattr(self.target, "cursor_has_depth", False) and target_names == self.target_names[::-1]:
            names = names[::-1]
        axes = tuple(next((axis for axis in ("x", "y") if options[axis] == name), "")
                     for name in names)
        return (axes[0], axes[1]) if all(axes) else None
