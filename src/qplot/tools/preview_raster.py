"""Qt-free display policy for heatmap thumbnails.

Every heatmap preview colours its cells here: the legacy snapshot preview,
the provisional thumbnail drawn from an open plot and the trusted live
renderers. They share one viridis table, one min-max normalisation and one
missing colour, so equal values have equal colours in every thumbnail. The
snapshot preview also takes its planned-extent framing from this module.
Cell assignment and means belong to :mod:`qplot.tools.heatmap_gridding`; Qt
image assembly stays with the caller.

Previews never invent values. Missing, non-finite and not-yet-measured cells
keep the neutral missing colour.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction

import numpy as np

MISSING_CELL_RGB = (230, 230, 230)
# Matplotlib's 256-entry viridis table, as packed RGB bytes.
VIRIDIS_RGB = bytes.fromhex(
    "44015444025544035745055845065a45085b46095c460b5e460c5f460e61470f62471163471265471466471567471669"
    "47186a48196b481a6c481c6e481d6f481e70482071482172482273482374472575472676472777472878472a79472b7a"
    "472c7b462d7c462f7c46307d46317e45327f45347f453580453681443781443982433a83433b83433c84423d84423e85"
    "4240854141864142864043874044873f45873f47883e48883e49893d4a893d4b893d4c893c4d8a3c4e8a3b508a3b518a"
    "3a528b3a538b39548b39558b38568b38578c37588c37598c365a8c365b8c355c8c355d8c345e8d345f8d33608d33618d"
    "32628d32638d31648d31658d31668d30678d30688d2f698d2f6a8d2e6b8e2e6c8e2e6d8e2d6e8e2d6f8e2c708e2c718e"
    "2c728e2b738e2b748e2a758e2a768e2a778e29788e29798e287a8e287a8e287b8e277c8e277d8e277e8e267f8e26808e"
    "26818e25828e25838d24848d24858d24868d23878d23888d23898d22898d228a8d228b8d218c8d218d8c218e8c208f8c"
    "20908c20918c1f928c1f938b1f948b1f958b1f968b1e978a1e988a1e998a1e998a1e9a891e9b891e9c891e9d881e9e88"
    "1e9f881ea0871fa1871fa2861fa38620a48520a58521a68521a78422a78423a88323a98224aa8225ab8126ac8127ad80"
    "28ae7f29af7f2ab07e2bb17d2cb17d2eb27c2fb37b30b47a32b57a33b67935b77836b87738b97639b9763bba753dbb74"
    "3ebc7340bd7242be7144be7045bf6f47c06e49c16d4bc26c4dc26b4fc36951c46853c56755c66657c66559c7645bc862"
    "5ec96160c96062ca5f64cb5d67cc5c69cc5b6bcd596dce5870ce5672cf5574d05477d05279d1517cd24f7ed24e81d34c"
    "83d34b86d44988d5478bd5468dd64490d64392d74195d73f97d83e9ad83c9dd93a9fd938a2da37a5da35a7db33aadb32"
    "addc30afdc2eb2dd2cb5dd2bb7dd29bade27bdde26bfdf24c2df22c5df21c7e01fcae01ecde01dcfe11cd2e11bd4e11a"
    "d7e219dae218dce218dfe318e1e318e4e318e7e419e9e419ece41aeee51bf1e51cf3e51ef6e61ff8e621fae622fde724"
)
_VIRIDIS_TABLE = np.frombuffer(VIRIDIS_RGB, dtype=np.uint8).reshape(256, 3)
_MISSING_CELL = np.asarray(MISSING_CELL_RGB, dtype=np.uint8)

ASCENDING = 1
DESCENDING = -1
UNKNOWN_DIRECTION = 0


def sweep_direction(values) -> int:
    """Return the direction of the first change in acquisition order.

    ``values`` are one axis's finite coordinates in acquisition order. The
    first two distinct values decide; with fewer, the direction is unknown.
    """
    values = np.asarray(values)
    if not values.size:
        return UNKNOWN_DIRECTION
    changed = np.flatnonzero(values != values[0])
    if not changed.size:
        return UNKNOWN_DIRECTION
    return ASCENDING if values[changed[0]] > values[0] else DESCENDING


@dataclass(frozen=True, slots=True)
class AxisFrame:
    """Where the observed cells of one axis sit in the displayed axis."""

    length: int
    offset: int


def planned_axis_frame(observed: int, planned: int, direction: int) -> AxisFrame:
    """Frame ``observed`` cells (sorted by coordinate) in a planned extent.

    A complete axis fills its planned extent. An incomplete axis reserves
    the unmeasured cells at the end its sweep has not reached yet: after the
    data for an ascending sweep and before it for a descending one. When the
    direction is unknown, no future space is reserved and only the acquired
    extent is shown.
    """
    observed = max(1, int(observed))
    planned = max(observed, int(planned))
    if observed == planned:
        return AxisFrame(planned, 0)
    if direction == ASCENDING:
        return AxisFrame(planned, 0)
    if direction == DESCENDING:
        return AxisFrame(planned, planned - observed)
    return AxisFrame(observed, 0)


def normalised_position(value, low, high):
    """Map a finite sample to [0, 1] before pixel or colour scaling can overflow.

    Exact integers and fractions are subtracted exactly, so a recorded step
    between adjacent floats survives normalisation.
    """
    if high == low:
        return 0.
    samples = (value, low, high)
    integer_count = sum(isinstance(sample, int) for sample in samples)
    if (any(isinstance(sample, Fraction) for sample in samples)
            or (0 < integer_count < 3 and max(map(abs, samples)) >= 2**53)):
        # Mixed array records can retain an integer between adjacent floats.
        # Subtract exactly before normalizing, rather than rounding that
        # integer to its neighbouring float and losing a recorded step.
        # Repeated integer heatmap cells retain their exact fractional means.
        value, low, high = map(Fraction, samples)
        return float((value - low) / (high - low))
    span = high - low
    if math.isfinite(span):
        return (value - low) / span
    scale = max(abs(low), abs(high))
    return (value / scale - low / scale) / (high / scale - low / scale)


def colour_index(fraction: float) -> int:
    """Return the viridis table index of one normalised value."""
    return min(255, int(max(0.0, min(1.0, fraction)) * 256.0))


def viridis_rgb(value, low, high) -> tuple[int, int, int]:
    """Colour one finite value on the ``[low, high]`` scale; a flat scale is mid-table."""
    fraction = 0.5 if high == low else normalised_position(value, low, high)
    offset = colour_index(fraction) * 3
    return VIRIDIS_RGB[offset], VIRIDIS_RGB[offset + 1], VIRIDIS_RGB[offset + 2]


def normalised_grid(values) -> np.ndarray:
    """Min-max normalise the finite floats of ``values``; others become NaN.

    This is :func:`normalised_position` for floats, applied to a whole grid.
    """
    values = np.asarray(values, dtype=float)
    finite = np.isfinite(values)
    result = np.full(values.shape, np.nan)
    if not finite.any():
        return result
    samples = values[finite]
    low, high = float(samples.min()), float(samples.max())
    if high == low:
        result[finite] = 0.5
        return result
    span = high - low
    if math.isfinite(span):
        result[finite] = (samples - low) / span
    else:
        # Finite opposite-sign endpoints can have a span too large to subtract.
        scale = max(abs(low), abs(high))
        result[finite] = (samples / scale - low / scale) / (high / scale - low / scale)
    return result


def viridis_rgb_grid(values) -> np.ndarray:
    """Return ``uint8`` RGB colours for a grid; non-finite cells get the missing colour."""
    fractions = normalised_grid(values)
    missing = np.isnan(fractions)
    indices = np.minimum(255, (np.clip(np.nan_to_num(fractions), 0.0, 1.0) * 256.0).astype(np.intp))
    rgb = _VIRIDIS_TABLE[indices]
    rgb[missing] = _MISSING_CELL
    return rgb
