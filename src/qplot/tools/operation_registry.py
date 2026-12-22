"""
Operation metadata for plot refresh processing.

The functions live in ``plot_tools``; this module records which operations are
available for each plot surface and what kind of user input they need.
"""

from collections.abc import Callable, Iterable, Mapping
from copy import copy
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import Any

import numpy as np

from qplot.tools.plot_tools import (
    DEFAULT_FILL_DEPTH,
    differentiate,
    fill_heatmap,
    pass_filter,
    subtract_mean,
)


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

    def bind(self, value: object, *, label: str) -> "OperationCall":
        """Capture the validated input while keeping the displayed name for errors."""
        function = self.func if self.input_type is None else partial(self.func, value)
        return OperationCall(label, function, self.derivative_axis, cooperative=True)


@dataclass(frozen=True)
class OperationCall:
    """A configured operation and the metadata needed after it succeeds."""

    name: str
    func: Callable
    derivative_axis: str | None = None
    cooperative: bool = False

    def __call__(self, data):
        return self.func(data)

    def execute(self, data, cancelled_callback):
        """Run qPlot operations cooperatively while retaining one-arg calls."""

        if self.cooperative:
            return self.func(data, cancelled_callback=cancelled_callback)
        return self.func(data)


class OperationValidationError(ValueError):
    """Raised when an enabled operation has missing or invalid input."""


class OperationExecutionError(RuntimeError):
    """Raised when an operation pipeline cannot be completed atomically."""


def execute_operations(
    operations: Iterable[Callable], data: dict[str, np.ndarray | None], *,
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


def operated_parameter(
    parameter: Any, axes: Mapping[str, Any], operations: Iterable[Callable],
) -> Any:
    """Derive a display parameter from completed operations in execution order."""
    displayed = copy(parameter)
    for operation in operations:
        axis = getattr(operation, "derivative_axis", None)
        if axis not in ("x", "y") or axis not in axes:
            continue
        coordinate = axes[axis]
        value_label = getattr(displayed, "label", "") or getattr(displayed, "name", "")
        axis_label = getattr(coordinate, "label", "") or getattr(coordinate, "name", axis)
        displayed.label = f"d({value_label})/d({axis_label})"
        displayed.unit = quotient_unit(getattr(displayed, "unit", ""), getattr(coordinate, "unit", ""))
    return displayed


COMMON_OPERATION_SPECS = (
    OperationSpec(
        "limit_maximum", "Limit Maximum",
        lambda limit, data, cancelled_callback=None: pass_filter(
            "low", limit, data, cancelled_callback=cancelled_callback
            ),
        Decimal,
        input_help="Replace values above this limit with the limit.",
        ),
    OperationSpec(
        "limit_minimum", "Limit Minimum",
        lambda limit, data, cancelled_callback=None: pass_filter(
            "high", limit, data, cancelled_callback=cancelled_callback
            ),
        Decimal,
        input_help="Replace values below this limit with the limit.",
        ),
    )

PLOT_OPERATION_SPECS = {
    "plot1d": (
        OperationSpec(
            "line_derivative", "dy/dx",
            lambda data, cancelled_callback=None: differentiate(
                "x", data, cancelled_callback=cancelled_callback
                ),
            None,
            derivative_axis="x",
            ),
        ),
    "plot2d": (
        OperationSpec(
            "row_mean", "Subtract Row Mean",
            lambda data, cancelled_callback=None: subtract_mean(
                "x", data, cancelled_callback=cancelled_callback
                ),
            None,
            transposed_key="column_mean",
            ),
        OperationSpec(
            "column_mean", "Subtract Column Mean",
            lambda data, cancelled_callback=None: subtract_mean(
                "y", data, cancelled_callback=cancelled_callback
                ),
            None,
            transposed_key="row_mean",
            ),
        OperationSpec(
            "derivative_x", "dz/dx",
            lambda data, cancelled_callback=None: differentiate(
                "x", data, cancelled_callback=cancelled_callback
                ),
            None,
            derivative_axis="x",
            transposed_key="derivative_y",
            ),
        OperationSpec(
            "derivative_y", "dz/dy",
            lambda data, cancelled_callback=None: differentiate(
                "y", data, cancelled_callback=cancelled_callback
                ),
            None,
            derivative_axis="y",
            transposed_key="derivative_x",
            ),
        OperationSpec(
            "fill_below", "Fill Below",
            lambda value, data, cancelled_callback=None: fill_heatmap(
                "below",
                data,
                max_depth=value,
                cancelled_callback=cancelled_callback,
                ),
            int,
            DEFAULT_FILL_DEPTH,
            transposed_key="fill_right",
            input_help=(
                "Fill gaps down each column with the preceding value, up to this many cells. "
                "Only gaps bounded by data are filled. Zero disables filling."
            ),
            ),
        OperationSpec(
            "fill_right", "Fill Right",
            lambda value, data, cancelled_callback=None: fill_heatmap(
                "right",
                data,
                max_depth=value,
                cancelled_callback=cancelled_callback,
                ),
            int,
            DEFAULT_FILL_DEPTH,
            transposed_key="fill_below",
            input_help=(
                "Fill gaps along each row with the preceding value, up to this many cells. "
                "Only gaps bounded by data are filled. Zero disables filling."
            ),
            ),
        ),
    "sweeper": (
        OperationSpec(
            "cut_mean", "Subtract Cut Mean",
            lambda data, cancelled_callback=None: subtract_mean(
                "x", data, cancelled_callback=cancelled_callback
                ),
            None,
            ),
        OperationSpec(
            "fixed_mean", "Subtract Fixed Mean",
            lambda data, cancelled_callback=None: subtract_mean(
                "y", data, cancelled_callback=cancelled_callback
                ),
            None,
            ),
        OperationSpec(
            "cut_derivative", "Differentiate Cut",
            lambda data, cancelled_callback=None: differentiate(
                "x", data, cancelled_callback=cancelled_callback
                ),
            None,
            derivative_axis="x",
            ),
        OperationSpec(
            "fixed_derivative", "Differentiate Fixed",
            lambda data, cancelled_callback=None: differentiate(
                "y", data, cancelled_callback=cancelled_callback
                ),
            None,
            derivative_axis="y",
            ),
        ),
    }


def operation_specs_for(plot_type: str) -> tuple[OperationSpec, ...]:
    """
    Return common and plot-specific operations for a plot widget class name.

    """
    return COMMON_OPERATION_SPECS + PLOT_OPERATION_SPECS[plot_type]
