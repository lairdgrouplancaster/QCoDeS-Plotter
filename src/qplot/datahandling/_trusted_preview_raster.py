"""Shared numeric raster primitives for scalar and array trusted previews.

The renderers share exact normalization, colors and line drawing without
importing one another. Colours and normalisation come from
``qplot.tools.preview_raster``, which the snapshot preview also uses. This
module does not open databases or create payloads.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from fractions import Fraction
from typing import TypeAlias

from qplot.tools.preview_raster import MISSING_CELL_RGB, viridis_rgb
from qplot.tools.preview_raster import normalised_position as _normalised_position

from .trusted_query_types import TrustedDerivedSourceObservation

CancelCheck: TypeAlias = Callable[[], None]

_MISSING_CELL_RGBA = (*MISSING_CELL_RGB, 255)


class TrustedDerivedRenderingError(RuntimeError):
    """A bounded source could not be converted into a safe payload."""


class _UnsupportedNumericData(TrustedDerivedRenderingError):
    pass


def _finite_number(value: object) -> int | float | Fraction | None:
    # Previews construct exact finite ratios internally. These never
    # enter the captured source or exported primitive/PNG payload format.
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _render_1d(
    observation: TrustedDerivedSourceObservation,
    x_name: str,
    y_name: str,
    width: int,
    height: int,
    cancel_check: CancelCheck,
) -> tuple[bytearray, int]:
    indexes = {name: index for index, name in enumerate(observation.sample_columns)}
    points: list[tuple[int | float | Fraction | None, int | float | Fraction | None]] = []
    peers = [indexes[name] for name in observation.dependent_parameters
             if name != y_name and name in indexes]
    for index, row in enumerate(observation.sample_rows):
        if index % 128 == 0:
            cancel_check()
        if len(row) != len(observation.sample_columns):
            raise _UnsupportedNumericData(
                "The bounded numeric sample has inconsistent vector lengths."
            )
        # QCoDeS can interleave rows from independent dependents. A NULL
        # slot on another trace's row is not a break in this acquisition.
        if row[indexes[y_name]] is None and any(row[column] is not None for column in peers):
            continue
        x = _finite_number(row[indexes[x_name]])
        y = _finite_number(row[indexes[y_name]])
        points.append((x, y))
    return _render_line_points(points, width, height, cancel_check)


def _render_line_points(points, width, height, cancel_check):
    """Rasterise finite acquired pairs in their original order."""
    rgba = bytearray(b"\xff" * (width * height * 4))
    finite = [(x, y) for x, y in points if x is not None and y is not None]
    if not finite:
        return rgba, 0
    x_values, y_values = zip(*finite, strict=True)
    x_min, x_max = min(x_values), max(x_values)
    y_min, y_max = min(y_values), max(y_values)
    margin = max(2, min(width, height) // 20)
    prior: tuple[int, int] | None = None
    for index, (x, y) in enumerate(points):
        if index % 128 == 0:
            cancel_check()
        if x is None or y is None:
            prior = None
            continue
        raw_px = _normalised_position(x, x_min, x_max) * (width - 1 - 2 * margin)
        raw_py = _normalised_position(y, y_min, y_max) * (height - 1 - 2 * margin)
        if not math.isfinite(raw_px) or not math.isfinite(raw_py):
            raise _UnsupportedNumericData(
                "The bounded numeric sample exceeds the supported finite range."
            )
        px = margin + round(raw_px)
        py = height - 1 - margin - round(raw_py)
        if prior is not None:
            _line(rgba, width, height, prior[0], prior[1], px, py, (24, 92, 170, 255))
        else:
            _pixel(rgba, width, px, py, (24, 92, 170, 255))
        prior = (px, py)
    return rgba, len(finite)


def _viridis_rgba(
    value: float | Fraction,
    low: float | Fraction,
    high: float | Fraction,
) -> tuple[int, int, int, int]:
    return (*viridis_rgb(value, low, high), 255)


def _pixel(
    rgba: bytearray,
    width: int,
    x: int,
    y: int,
    color: tuple[int, int, int, int],
) -> None:
    offset = (y * width + x) * 4
    rgba[offset : offset + 4] = bytes(color)


def _line(
    rgba: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    color: tuple[int, int, int, int],
) -> None:
    dx, sx = abs(x1 - x0), 1 if x0 < x1 else -1
    dy, sy = -abs(y1 - y0), 1 if y0 < y1 else -1
    error = dx + dy
    while True:
        if 0 <= x0 < width and 0 <= y0 < height:
            _pixel(rgba, width, x0, y0, color)
        if x0 == x1 and y0 == y1:
            break
        doubled = 2 * error
        if doubled >= dy:
            error += dy
            x0 += sx
        if doubled <= dx:
            error += dx
            y0 += sy

