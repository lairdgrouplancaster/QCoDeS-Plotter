"""Display quantities for PyQtGraph's native PlotDataItem mappings.

Input parameters describe samples after qPlot operations. These immutable
descriptions never replace measurement or operation metadata.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from qplot.datahandling.complex_data import Quantity, quantity_of
from qplot.tools.operation_registry import derivative_label, quotient_unit


@dataclass(frozen=True)
class AxisQuantity:
    label: str
    unit: str
    qplot_quantity: Quantity = Quantity.SCALAR

    @classmethod
    def shared(cls, quantities: Sequence["AxisQuantity"], *, combine_labels: bool = False) -> "AxisQuantity":
        """Never attach a single unit to a shared scale with unlike units."""
        if not quantities:
            return cls("", "")
        if len({item.unit for item in quantities}) > 1:
            return cls(", ".join(dict.fromkeys(
                f"{item.label} ({item.unit or 'unitless'})" for item in quantities
            )), "")
        if combine_labels:
            return cls(", ".join(dict.fromkeys(item.label for item in quantities)), quantities[0].unit)
        return quantities[0]

    @classmethod
    def from_parameter(cls, parameter: Any) -> "AxisQuantity":
        return cls(
            str(getattr(parameter, "label", None) or getattr(parameter, "name", "")),
            str(getattr(parameter, "unit", "") or ""),
            quantity_of(parameter),
        )


def statistics_row(text: str) -> str:
    """Keep embedded line breaks in QCoDeS metadata inside one report field."""
    return " ".join(text.splitlines())


def quantity_text(parameter: object) -> str:
    name = getattr(parameter, "name", "")
    label = getattr(parameter, "label", "") or name
    if name and name != label:
        label = f"{label} ({name})"
    unit = getattr(parameter, "unit", "")
    return f"{label} [{unit or 'no unit recorded'}]" if label else ""


def displays_spectrum(options: dict[str, Any]) -> bool:
    """Phase map and derivative use the recorded samples even if FFT is checked."""
    return bool(options.get("fftMode") and not options.get("phasemapMode")
                and not options.get("derivativeMode"))


def native_axis_quantities(
        x_parameter: Any, y_parameter: Any, options: dict[str, Any],
        ) -> dict[str, AxisQuantity]:
    """Mirror native mapping order, including mappings that reset to input.

    PyQtGraph 0.14 subtracts the mean, then computes abs(rfft(y)/N).
    Derivative mode uses diff(input Y)/diff(input X) at the left-hand
    input coordinates. Phase-map mode replaces both coordinates with input Y
    and its derivative. Log ticking still describes these physical quantities.
    """
    input_x = AxisQuantity.from_parameter(x_parameter)
    input_y = AxisQuantity.from_parameter(y_parameter)
    x, y = input_x, input_y
    if options.get("subtractMeanMode"):
        y = AxisQuantity(f"{y.label} - mean({y.label})", y.unit, Quantity.OFFSET)
    if displays_spectrum(options):
        x = AxisQuantity(f"Frequency of {input_x.label}", quotient_unit("", input_x.unit))
        fft_input = f"({y.label})" if options.get("subtractMeanMode") else y.label
        method = " (linear resampling)" if options.get("fftResampled") else ""
        if options.get("fftMixedSampling"):
            method = " (includes linear resampling)"
        y = AxisQuantity(f"FFT magnitude of {fft_input}{method}", y.unit)
    if options.get("derivativeMode") or options.get("phasemapMode"):
        y = AxisQuantity(
            derivative_label(input_y.label, input_x.label),
            quotient_unit(input_y.unit, input_x.unit),
            Quantity.SLOPE,
        )
    if options.get("phasemapMode"):
        x = input_y
    return {"x": x, "y": y}
