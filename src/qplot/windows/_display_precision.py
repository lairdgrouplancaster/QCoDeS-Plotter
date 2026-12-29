"""Reject renderer conversions that merge distinct recorded values."""

import math

import numpy as np
import numpy.typing as npt

from qplot.tools.finite_means import COUNTER_FLOAT_LIMIT
from qplot.tools.heatmap_geometry import HeatmapGeometry

DISPLAY_PRECISION_MESSAGE = (
    "Distinct recorded values become identical at display precision. "
    "Apply a subtraction operation to view relative values. "
    "The original samples remain available for CSV export and processing."
)

HEATMAP_PRECISION_MESSAGE = (
    "Distinct values become identical at display precision. "
    "The plot CSV retains the grid values. For original readings, export CSV from the main window. "
    "To subtract an offset, first increase the Full-resolution heatmap limit in Preferences if needed."
)

HEATMAP_DISPLAY_RANGE_MESSAGE = (
    "The heatmap coordinate range cannot be displayed safely. "
    "Recorded samples remain available for CSV export and processing."
)


def heatmap_display_range_is_finite(
    geometry: HeatmapGeometry, pixel_size: tuple[float, float] = (1., 1.),
) -> bool:
    """Require finite image and viewport scales before installing Qt transforms."""
    if not np.all(np.isfinite(geometry.rect)):
        return False
    spans = np.asarray(geometry.rect[2:])
    cells = np.asarray((geometry.x.count, geometry.y.count))
    with np.errstate(over="ignore", divide="ignore", invalid="ignore"):
        return bool(np.all(np.isfinite(spans / cells))
                    and np.all(np.isfinite(np.maximum(pixel_size, cells) / spans)))


def float_display_loses_distinctions(values: npt.ArrayLike) -> bool:
    """Check recorded values before a renderer converts to float64.

    Ordinary float64 and narrower samples are already representable. Only
    potentially inexact inputs need sorting; adjacent distinct exact values
    must remain distinct after conversion, including fractional object cells.
    """
    values = np.asarray(values)
    extended_float = values.dtype.kind == "f" and values.dtype.itemsize > 8
    if (values.dtype.kind not in "iuO" and not extended_float) or values.size < 2:
        return False
    if values.dtype.kind in "iu" and (
        values.dtype.itemsize < 8
        or (np.min(values) >= -COUNTER_FLOAT_LIMIT and np.max(values) <= COUNTER_FLOAT_LIMIT)
    ):
        return False
    rendered = values.astype(float)
    return _has_collision(values, rendered, np.isfinite(rendered))


def _has_collision(original: np.ndarray, rendered: np.ndarray, selected: np.ndarray) -> bool:
    """Compare originals only within ties, avoiding a sort of mixed Decimal cells."""
    drawn = rendered[selected]
    if drawn.size < 2:
        return False
    order = np.argsort(drawn)
    ties = np.flatnonzero(drawn[order[1:]] == drawn[order[:-1]])
    if not ties.size:
        return False
    source = original[selected]
    return bool(np.any(source[order[ties]] != source[order[ties + 1]]))


def coarse_display_scale(low: float, high: float) -> bool:
    """One rounded step must be smaller than a 16-bit display interval.

    This leaves a margin over typical pixel and colour counts. It governs
    display only, independently of the units, sample count or data storage.
    """
    return high - low <= (1 << 16) * math.ulp(max(abs(low), abs(high)))


def colour_loses_distinctions(
    values: np.ndarray, levels: tuple[float, float] | None, rendered: np.ndarray | None = None,
) -> bool:
    """Protect collapsed scales and manual zooms, tolerating sub-colour rounding."""
    if values.dtype.kind in "iu":
        return float_display_loses_distinctions(values)
    if not (values.dtype.hasobject or (values.dtype.kind == "f" and values.dtype.itemsize > 8)):
        return False
    if rendered is None:
        rendered = np.asarray(values, dtype=float)
    selected = np.isfinite(rendered)
    finite = rendered[selected]
    if finite.size < 2:
        return False
    # Judge the unpadded data as well as the active palette. A constant
    # auto-range receives artificial padding even when all counts merged.
    if not coarse_display_scale(float(finite.min()), float(finite.max())):
        # Whole steps lost in conversion are never merely a rounding revisit.
        selected &= np.abs(rendered) >= COUNTER_FLOAT_LIMIT
        if levels is not None and coarse_display_scale(*levels):
            low, high = levels
            selected |= (low <= rendered) & (rendered <= high)
    return _has_collision(values, rendered, selected)
