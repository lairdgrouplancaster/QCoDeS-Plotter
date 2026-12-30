"""
Operation metadata for plot refresh processing.

The functions live in ``plot_tools``; this module records which operations are
available for each plot surface and what kind of user input they need.
"""

from collections.abc import Callable, Iterable, Mapping
from copy import copy
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from functools import partial
from types import MappingProxyType
from typing import Any, Literal, TypeAlias

import numpy as np

from qplot.datahandling.complex_data import Quantity
from qplot.tools.plot_tools import (
    DEFAULT_FILL_DEPTH,
    differentiate,
    fill_heatmap,
    pass_filter,
    subtract_mean,
)

OperationKind: TypeAlias = Literal["plot1d", "plot2d", "sweeper"]
OperationArrays: TypeAlias = dict[str, np.ndarray | None]


@dataclass(frozen=True)
class OperationSpec:
    key: str
    name: str
    func: Callable
    input_type: type | list[str] | tuple[str, ...] | None
    default: object = ""
    derivative_axis: str | None = None
    transposed_key: str | None = None
    input_help: str = ""
    requires_same_quantity: bool = False
    produces_offset: bool = False

    def __post_init__(self) -> None:
        # Preserve list inputs from callers without retaining mutable choices.
        if isinstance(self.input_type, list):
            object.__setattr__(self, "input_type", tuple(self.input_type))

    def convert_input(self, value: object) -> object:
        """Convert a value without supplying an editor default."""
        if value == "" or not isinstance(self.input_type, type) or isinstance(value, self.input_type):
            return value
        return self.input_type(value)

    def resolve_input(self, value: object, *, label: str) -> object:
        """Resolve typed or textual input without consulting editor placeholders."""
        if value == "":
            value = self.default
            if value == "":
                raise OperationValidationError(f"{label}: a value is required.")
        try:
            return self.convert_input(value)
        except (TypeError, ValueError, OverflowError, InvalidOperation) as error:
            raise OperationValidationError(f"{label}: enter a valid value.") from error

    def bind(self, value: object, *, label: str) -> "OperationCall":
        """Capture the configured input while keeping the displayed name for errors."""
        function = self.func
        if self.input_type is not None:
            function = partial(function, self.resolve_input(value, label=label))
        return OperationCall(label, function, self.derivative_axis, cooperative=True,
                             produces_offset=self.produces_offset)


@dataclass(frozen=True)
class OperationCall:
    """A configured operation and the metadata needed after it succeeds."""

    name: str
    func: Callable
    derivative_axis: str | None = None
    cooperative: bool = False
    produces_offset: bool = False

    def __call__(self, data: OperationArrays) -> Mapping[str, np.ndarray | None]:
        return self.func(data)

    def execute(
        self, data: OperationArrays, cancelled_callback: Callable[[], bool],
    ) -> Mapping[str, np.ndarray | None]:
        """Run qPlot operations cooperatively while retaining one-arg calls."""

        if self.cooperative:
            return self.func(data, cancelled_callback=cancelled_callback)
        return self.func(data)


def _quantity_change(operation: Any) -> tuple[Quantity, str | None] | None:
    """One transition for physical limit signatures and displayed sample semantics."""
    axis = getattr(operation, "derivative_axis", None)
    if axis in ("x", "y"):
        return Quantity.SLOPE, axis
    if getattr(operation, "produces_offset", False):
        return Quantity.OFFSET, None
    return None


@dataclass(frozen=True)
class OperationQuantity:
    """Physical input to a limit, independent of labels and display orientation."""

    parameter: str
    component: str | None = None
    transformations: tuple[tuple[Quantity, "OperationQuantity | None"], ...] = ()

    def after(
        self, operation: OperationSpec | OperationCall, axes: Mapping[str, "OperationQuantity"],
    ) -> "OperationQuantity":
        change = _quantity_change(operation)
        if change is None:
            return self
        quantity, axis = change
        physical = axes[axis] if axis is not None else None
        return replace(self, transformations=(*self.transformations, (quantity, physical)))


class OperationValidationError(ValueError):
    """Raised when an enabled operation has missing or invalid input."""


class OperationExecutionError(RuntimeError):
    """Raised when an operation pipeline cannot be completed atomically."""


def execute_operations(
    operations: Iterable[Callable], data: OperationArrays, *,
    check: Callable[[], None], cancelled: Callable[[], bool],
) -> None:
    """Apply ordered replacements to private working arrays.

    Lines supply x and y with z=None. Grids supply x and y coordinates and
    a z matrix. Each operation returns a mapping of the arrays it replaces.
    Ordinary callables take exactly one dictionary argument.
    Only cooperative OperationCalls receive the cancellation predicate.
    """
    for operation in operations:
        check()
        try:
            result = (operation.execute(data, cancelled)
                      if isinstance(operation, OperationCall) else operation(data))
        except Exception as error:
            check()
            raise _operation_failure(operation, error) from error
        check()
        try:
            for key in result.keys():
                data[key] = result[key]
        except Exception as error:
            check()
            raise _operation_failure(operation, error) from error
    check()


def _operation_failure(operation: Callable, error: Exception) -> OperationExecutionError:
    name = getattr(operation, "name", None)
    description = f' "{name}"' if name else ""
    return OperationExecutionError(f"Operation{description} failed: {error}")


def _unit_operand(unit: str) -> str:
    return f"({unit})" if any(char in unit for char in "/ *·×") else unit


def quotient_unit(numerator: str, denominator: str) -> str:
    """Keep compound units grouped in derivatives and reciprocal axes."""
    if not denominator:
        return numerator
    return f"{_unit_operand(numerator) if numerator else '1'}/{_unit_operand(denominator)}"


def derivative_label(value: str, coordinate: str) -> str:
    """Format the derivative shown by editors, operated parameters and native axes."""
    return f"d({value})/d({coordinate})"


def operated_parameter(
    parameter: Any, axes: Mapping[str, Any], operations: Iterable[Callable],
) -> Any:
    """Derive a display parameter from completed operations in execution order."""
    displayed = copy(parameter)
    for operation in operations:
        change = _quantity_change(operation)
        if change is None:
            continue
        displayed.qplot_quantity, axis = change
        if axis is None or axis not in axes:
            continue
        coordinate = axes[axis]
        value_label = getattr(displayed, "label", "") or getattr(displayed, "name", "")
        axis_label = getattr(coordinate, "label", "") or getattr(coordinate, "name", axis)
        displayed.label = derivative_label(value_label, axis_label)
        displayed.unit = quotient_unit(getattr(displayed, "unit", ""), getattr(coordinate, "unit", ""))
    return displayed


def _derivative(key: str, name: str, axis: Literal["x", "y"]) -> OperationSpec:
    return OperationSpec(
        key, name,
        lambda data, cancelled_callback=None: differentiate(
            axis, data, cancelled_callback=cancelled_callback,
        ),
        None, derivative_axis=axis,
    )


def _mean(key: str, name: str, axis: Literal["x", "y"]) -> OperationSpec:
    return OperationSpec(
        key, name,
        lambda data, cancelled_callback=None: subtract_mean(
            axis, data, cancelled_callback=cancelled_callback,
        ),
        None, produces_offset=True,
    )


def _fill(direction: Literal["below", "right"], name: str, path: str) -> OperationSpec:
    return OperationSpec(
        f"fill_{direction}", name,
        lambda value, data, cancelled_callback=None: fill_heatmap(
            direction, data, max_depth=value, cancelled_callback=cancelled_callback,
        ),
        int, DEFAULT_FILL_DEPTH,
        input_help=(
            f"Fill gaps {path} with the preceding value, up to this many cells. "
            "Only gaps bounded by data are filled. Zero disables filling."
        ),
    )


def _transposed_pair(first: OperationSpec, second: OperationSpec) -> tuple[OperationSpec, OperationSpec]:
    """Install the reverse mapping with the forward mapping."""
    return replace(first, transposed_key=second.key), replace(second, transposed_key=first.key)


COMMON_OPERATION_SPECS = (
    OperationSpec(
        "limit_maximum", "Limit Maximum",
        lambda limit, data, cancelled_callback=None: pass_filter(
            "low", limit, data, cancelled_callback=cancelled_callback,
        ),
        Decimal,
        requires_same_quantity=True,
        input_help="Replace values above this limit with the limit.",
    ),
    OperationSpec(
        "limit_minimum", "Limit Minimum",
        lambda limit, data, cancelled_callback=None: pass_filter(
            "high", limit, data, cancelled_callback=cancelled_callback,
        ),
        Decimal,
        requires_same_quantity=True,
        input_help="Replace values below this limit with the limit.",
    ),
)

PLOT_OPERATION_SPECS: Mapping[OperationKind, tuple[OperationSpec, ...]] = MappingProxyType({
    "plot1d": (
        _derivative("line_derivative", "dy/dx", "x"),
    ),
    "plot2d": (
        *_transposed_pair(
            _mean("row_mean", "Subtract Row Mean", "x"),
            _mean("column_mean", "Subtract Column Mean", "y"),
        ),
        *_transposed_pair(
            _derivative("derivative_x", "dz/dx", "x"),
            _derivative("derivative_y", "dz/dy", "y"),
        ),
        *_transposed_pair(
            _fill("below", "Fill Below", "down each column"),
            _fill("right", "Fill Right", "along each row"),
        ),
    ),
    "sweeper": (
        *_transposed_pair(
            _mean("cut_mean", "Subtract Cut Mean", "x"),
            _mean("fixed_mean", "Subtract Fixed Mean", "y"),
        ),
        *_transposed_pair(
            _derivative("cut_derivative", "Differentiate Cut", "x"),
            _derivative("fixed_derivative", "Differentiate Fixed", "y"),
        ),
    ),
})


def operation_specs_for(plot_type: OperationKind) -> tuple[OperationSpec, ...]:
    """Return the common and surface-specific operations in panel order."""
    return COMMON_OPERATION_SPECS + PLOT_OPERATION_SPECS[plot_type]
