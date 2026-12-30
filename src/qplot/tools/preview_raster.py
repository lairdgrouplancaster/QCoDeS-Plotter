"""Qt-free display policy for heatmap thumbnails.

Every heatmap preview colours its cells here: the legacy snapshot preview,
the provisional thumbnail drawn from an open plot and the trusted live
renderers. They share one viridis table, one min-max normalisation and one
missing colour, so equal values have equal colours in every thumbnail. The
snapshot preview also takes its planned-extent framing and its display grid
from this module. Cell assignment and means belong to
:mod:`qplot.tools.heatmap_gridding`; Qt image assembly stays with the caller.

Thumbnails map pixels by coordinate, as the plot does: a non-uniform axis
(for example, log-spaced) is drawn with physical cell widths. A uniform axis,
or one whose coordinates are unknown, is drawn with equal-width cells, which
is the same picture.

Previews never invent values. Missing, non-finite and not-yet-measured cells
keep the neutral missing colour.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction

import numpy as np

from qplot.datahandling.complex_data import Quantity, resultant_degrees
from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.tools.display_precision import coarse_display_scale
from qplot.tools.finite_means import COUNTER_FLOAT_LIMIT
from qplot.tools.heatmap_geometry import AxisGeometry, HeatmapPrecisionError
from qplot.tools.sample_statistics import packed_float_mean, sample_fraction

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


# Fewer distinct positions cannot separate a one-step sweep from read-back flicker.
MIN_DIRECTION_VALUES = 3


def direction_from_ends(first, latest, distinct_count: int) -> int:
    """Return a sweep's direction from its first and latest acquired positions.

    The direction is the sign of ``latest - first``. One noisy early step
    (for example, a read-back slow axis flickering by one LSB) cannot decide
    it, and a sweep that turns back mid-run keeps its overall direction. With
    fewer than three distinct positions, or when the latest position equals
    the first, the direction is unknown. Count and compare accepted groups
    for a grouped axis, exact coordinates for an ungrouped one.
    """
    if distinct_count < MIN_DIRECTION_VALUES or latest == first:
        return UNKNOWN_DIRECTION
    return ASCENDING if latest > first else DESCENDING


def sweep_direction(positions) -> int:
    """Return the direction of one axis's assigned positions in acquisition order."""
    positions = np.asarray(positions)
    if not positions.size:
        return UNKNOWN_DIRECTION
    return direction_from_ends(positions[0], positions[-1], np.unique(positions).size)


@dataclass(frozen=True, slots=True)
class AxisFrame:
    """Where the observed cells of one axis sit in the displayed axis."""

    length: int
    offset: int


def preview_frame_shape(
    shape: tuple[int, int] | None, acquired: int, observed: tuple[int, int],
) -> tuple[int, int] | None:
    """Stop padding a completed scan but retain its spatial bin budget."""
    if shape is None or len(shape) != 2:
        return None
    if acquired < int(shape[0]) * int(shape[1]):
        return shape
    return min(shape[0], observed[0]), min(shape[1], observed[1])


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


def display_grid(grid, size: int | tuple[int, int], *, x=None, y=None,
                 quantity: Quantity = Quantity.SCALAR) -> np.ndarray:
    """Reduce a cell grid to a square or explicit ``(rows, columns)`` pixel budget.

    ``x`` and ``y`` are the column and row cell centres, when known. A
    non-uniform axis uses its full pixel budget by coordinate. Every
    other axis keeps its cells in index order, averaged down to the
    budget for the caller to stretch evenly. Averages use finite
    cells only, and a pixel with no finite cell stays missing.
    """
    grid = np.asarray(grid, dtype=float)
    if grid.size == 0:
        return grid
    height, width = size if isinstance(size, tuple) else (size, size)
    try:
        rows = pixel_spans(y, grid.shape[0], max(1, int(height)))
        columns = pixel_spans(x, grid.shape[1], max(1, int(width)))
    except HeatmapPrecisionError:
        # An unresolved coordinate mapping cannot be replaced by index space.
        return np.full((1, 1), np.nan)
    if rows is None and columns is None:
        return grid

    def reduce(values):
        if rows is None:
            assert columns is not None
            # Only one axis changes. Keep that sweep contiguous within a strip.
            return _reduce_strips(values.T, columns, None).T
        return _reduce_strips(values, rows, columns)

    if quantity is Quantity.DIRECTION:
        radians = np.deg2rad(grid)
        return resultant_degrees(reduce(np.cos(radians)), reduce(np.sin(radians)))
    return reduce(grid)


def _reduce_strips(grid: np.ndarray, rows: list[slice], columns: list[slice] | None) -> np.ndarray:
    """Pack finite samples once per output column, preserving source order."""
    if columns is None:
        columns = [slice(i, i + 1) for i in range(grid.shape[1])]
    starts = np.array([row.start for row in rows])
    stops = np.array([row.stop for row in rows])
    multiple = np.flatnonzero(stops > starts + 1)
    result = np.empty((len(rows), len(columns)))
    offsets = np.empty(grid.shape[0] + 1, dtype=np.intp)
    offsets[0] = 0
    for i, column in enumerate(columns):
        strip = grid[:, column]
        target: np.ndarray | slice = slice(None)
        if strip.shape[1] == 1:
            # Preserve singleton cells verbatim, including signed zero.
            result[:, i] = strip[starts, 0]
            if not multiple.size:
                continue
            target = multiple
        # Each prefix counts finite cells only. Its endpoints locate the
        # original readings for a pixel, even when a wide cell repeats or
        # some rows are empty. No partial sums or means are rounded.
        finite = np.isfinite(strip)
        np.cumsum(np.count_nonzero(finite, axis=1), out=offsets[1:])
        samples = memoryview(strip[finite])
        first, last = offsets[starts[target]].tolist(), offsets[stops[target]].tolist()
        result[target, i] = [
            packed_float_mean(samples[a:b]) if a < b else math.nan
            for a, b in zip(first, last, strict=True)
        ]
    return result


def pixel_spans(centres, length: int, size: int) -> list[slice] | None:
    """Return each pixel's cell interval, or None to stretch uniform cells."""
    geometry = non_uniform_axis(centres, length)
    if geometry is None:
        if length <= size:
            return None
        owner = (2 * np.arange(length) + 1) * size // (2 * length)
        containing = None
    else:
        owner, containing = geometry.pixel_mapping(size)
    boundaries = np.searchsorted(owner, np.arange(size + 1))
    first, last = boundaries[:-1], boundaries[1:]
    if containing is not None:
        # Only a footprint with no recorded centre inherits a wider cell.
        # A recorded but invalid sample still occupies its own footprint.
        empty = first == last
        first = np.where(empty, containing, first)
        last = np.where(empty, containing + 1, last)
    return [slice(a, b) for a, b in zip(first, last, strict=True)]


def non_uniform_axis(centres, count: int) -> AxisGeometry | None:
    """Return the geometry of a non-uniform axis of ``count`` cells, else ``None``.

    Uniformity uses the plot's own tolerance (:class:`AxisGeometry`). Axes
    that are unknown, uniform, unordered or too wide to subtract stay in
    index space.
    """
    if centres is None:
        return None
    centres = np.asarray(centres)
    if centres.ndim != 1 or centres.size != count or count < 3:
        return None
    try:
        # Unlike an interactive plot, a thumbnail needs only relative
        # positions. Subtract a nearby origin before constructing edges.
        coordinates = preview_values(centres)
        geometry = AxisGeometry(relative_preview_signal(coordinates))
    except HeatmapPrecisionError:
        raise
    except (TypeError, ValueError):
        return None
    if geometry.is_uniform or not math.isfinite(geometry.span):
        return None
    return geometry


def nearest_coordinate_bins(pixel_count: int, positions) -> tuple[int, ...]:
    """Map pixels to the nearest displayed bin by normalised coordinate.

    ``positions`` are the bins' coordinates normalised to ``[0, 1]`` in
    display order. The first and last pixels are the ends of the axis, as in
    the trusted renderer's index mapping.
    """
    positions = np.asarray(positions, dtype=float)
    if pixel_count == 1:
        targets = np.array([0.5])
    else:
        targets = np.arange(pixel_count) / (pixel_count - 1)
    order = np.argsort(positions, kind="stable")
    ordered = positions[order]
    upper = np.clip(np.searchsorted(ordered, targets), 1, max(1, ordered.size - 1))
    lower = upper - 1
    if ordered.size == 1:
        return tuple(int(order[0]) for _ in targets)
    nearest = np.where(targets - ordered[lower] <= ordered[upper] - targets, lower, upper)
    return tuple(int(index) for index in order[nearest])


def normalised_position(value, low, high):
    """Map a finite sample to [0, 1] before pixel or colour scaling can overflow.

    Exact integers and fractions are subtracted exactly, so a recorded step
    between adjacent floats survives normalisation.
    """
    if high == low:
        return 0.
    samples = (value, low, high)
    integer_count = sum(isinstance(sample, int) for sample in samples)
    if (any(isinstance(sample, (Decimal, Fraction)) for sample in samples)
            or (0 < integer_count < 3 and max(map(abs, samples)) >= COUNTER_FLOAT_LIMIT)):
        # Mixed array records can retain an integer between adjacent floats.
        # Subtract exactly before normalizing, rather than rounding that
        # integer to its neighbouring float and losing a recorded step.
        # Repeated integer heatmap cells retain their exact fractional means.
        value, low, high = map(sample_fraction, samples)
        return float((value - low) / (high - low))
    span = high - low
    if math.isfinite(span):
        return (value - low) / span
    scale = max(abs(low), abs(high))
    return (value / scale - low / scale) / (high / scale - low / scale)


def colour_index(fraction: float) -> int:
    """Return the viridis table index of one normalised value.

    :func:`colour_indices` is the same arithmetic for a whole grid; the
    scalar form stays in plain Python because the trusted renderers call it
    once per pixel.
    """
    return min(255, int(max(0.0, min(1.0, fraction)) * 256.0))


def colour_indices(fractions: np.ndarray) -> np.ndarray:
    """Return :func:`colour_index` for every finite fraction; NaN maps to 0."""
    clipped = np.clip(np.nan_to_num(fractions), 0.0, 1.0)
    return np.minimum(255, (clipped * 256.0).astype(np.intp))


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
    # Float samples take normalised_position's float branches element-wise,
    # including its rescaling when the span itself overflows.
    result[finite] = normalised_position(samples, low, high)
    return result


def viridis_rgb_grid(values) -> np.ndarray:
    """Return ``uint8`` RGB colours for a grid; non-finite cells get the missing colour."""
    fractions = normalised_grid(values)
    missing = np.isnan(fractions)
    rgb = _VIRIDIS_TABLE[colour_indices(fractions)]
    rgb[missing] = _MISSING_CELL
    return rgb


def means_need_relative_precision(low: int | float, high: int | float) -> bool:
    """Preserve exact means when rounding a float can cost a colour step."""
    return high - low <= len(_VIRIDIS_TABLE) * math.ulp(max(abs(low), abs(high)))


def sampled_line_indices(valid: np.ndarray, limit: int) -> np.ndarray:
    """Keep a break for each sampled interval containing invalid readings."""
    if len(valid) <= limit:
        return np.arange(len(valid))
    indices = np.linspace(0, len(valid) - 1, limit, dtype=np.intp)
    if valid.all():
        return indices
    # Include one invalid marker even when regular sampling skips a gap.
    invalid = np.flatnonzero(~valid)
    intervals = np.searchsorted(indices, invalid)
    first = np.r_[True, intervals[1:] != intervals[:-1]]
    return np.union1d(indices, invalid[first])


def preview_values(values, *, projected: np.ndarray | None = None) -> np.ndarray:
    """Convert a bounded, autoscaled preview after preserving relative steps."""
    values = np.asarray(values)
    if values.dtype.kind in "iu" and values.size:
        low, high = int(values.min()), int(values.max())
        if max(abs(low), abs(high)) >= COUNTER_FLOAT_LIMIT and high - low <= COUNTER_FLOAT_LIMIT:
            return (values - values.min()).astype(float)
    if values.dtype.kind == "O":
        if projected is not None and not np.isinf(projected).any():
            # Judge the sampled region on its own scale. Rounded fractions
            # can use the painting buffer on a broad display scale. A lost
            # whole count still needs the exact path.
            finite_values = projected[np.isfinite(projected)]
            if finite_values.size:
                lo, hi = float(finite_values.min()), float(finite_values.max())
                scale = max(abs(lo), abs(hi))
                if scale < COUNTER_FLOAT_LIMIT and not coarse_display_scale(lo, hi):
                    return projected
        finite = numeric_isfinite(values)
        samples = values[finite].tolist()
        if samples:
            low, high = min(samples), max(samples)
            # Even when both endpoints fit, an exact average halfway between
            # adjacent floats can disappear if we round before normalisation.
            if isinstance(low, Decimal) or isinstance(high, Decimal):
                low, high = sample_fraction(low), sample_fraction(high)
            magnitude = max(abs(low), abs(high))
            if ((magnitude >= COUNTER_FLOAT_LIMIT and high - low <= COUNTER_FLOAT_LIMIT)
                    or (high - low < magnitude / 2 and any(v != float(v) for v in samples))):
                result = np.full(values.shape, np.nan)
                result[finite] = [normalised_position(value, low, high) for value in samples]
                return result
    return values.astype(float, copy=False)


def relative_preview_signal(values: np.ndarray) -> np.ndarray:
    """Remove a common offset before averaging adjacent representable samples.

    A midpoint may be unrepresentable in physical units. For autoscaled
    colours the relative value is sufficient. Subtraction is exact when
    both endpoints have the same sign and differ by at most a factor of two.
    """
    low, high = float(np.nanmin(values)), float(np.nanmax(values))
    if low < high and high - low <= max(abs(low), abs(high)) / 2:
        return values - low
    return values


def preview_grid(
    values, size: int, *, x=None, y=None, quantity: Quantity = Quantity.SCALAR,
    projected: np.ndarray | None = None,
) -> np.ndarray | None:
    """Reduce an autoscaled thumbnail, checking precision at its final pixel scale."""
    samples = preview_values(values, projected=projected)
    if not samples.size or np.all(np.isnan(samples)):
        return None
    signal = samples if quantity is Quantity.DIRECTION else relative_preview_signal(samples)
    pixels = display_grid(signal, size, x=x, y=y, quantity=quantity)
    # The helpers return their inputs unchanged when no offset was removed
    # or no reduction took place. Only recheck a projection after both.
    if samples is projected and signal is not samples and pixels is not signal:
        # Averaging adjacent cells can leave a much narrower range. Restore
        # the subtracted background for the scale test. If the projection
        # is too coarse, repeat once from the original cells.
        finite = pixels[np.isfinite(pixels)]
        if finite.size > 1:
            low = float(np.nanmin(samples))
            if coarse_display_scale(low + float(finite.min()), low + float(finite.max())):
                return preview_grid(values, size, x=x, y=y, quantity=quantity)
    return pixels
