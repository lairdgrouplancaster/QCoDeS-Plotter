"""Coordinate geometry for rectilinear heatmaps.

This module deliberately has no Qt dependencies.  It defines the coordinate
contract shared by heatmap rendering and interactions: axis values are pixel
centres, while the derived edges are pixel boundaries.
"""

import math
import operator
import sys
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
import numpy.typing as npt

_DEFAULT_SINGLETON_SPAN = 1.0
DEFAULT_SINGLETON_SPANS = (_DEFAULT_SINGLETON_SPAN, _DEFAULT_SINGLETON_SPAN)
_DEFAULT_UNIFORM_REL_TOL = 1e-9
MAX_AGGREGATED_HEATMAP_CELLS = 2_000_000
MAX_PLANNED_AXIS_VALUES = 262_144


class HeatmapPrecisionError(ValueError):
    """The measured coordinates cannot be separated by display boundaries."""


def coordinate_precision_message(parameter_name: str | None = None) -> str:
    """Explain loss of precision even when the colliding point is in another record."""
    parameter = f" for parameter '{parameter_name}'" if parameter_name else ""
    return (
        f"Heatmap coordinate precision is insufficient{parameter}. "
        "Floating-point display would round coordinates and could merge distinct values."
    )


def axis_bounds(
    ranges: Mapping[str, Iterable[float]] | None, axis: str,
) -> tuple[float, float] | None:
    """Order one finite, non-degenerate axis. Propagate conversion overflow to readers."""
    if not ranges:
        return None
    try:
        low, high = sorted(float(value) for value in ranges[axis])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(low) and math.isfinite(high)) or low == high:
        return None
    return low, high


def full_axis_ranges(
    ranges: Mapping[str, Iterable[float]] | None,
) -> dict[str, tuple[float, float]] | None:
    """A viewport or full extent requires two valid axes, unlike a data crop."""
    x = axis_bounds(ranges, "x")
    if x is None:
        return None
    y = axis_bounds(ranges, "y")
    return None if y is None else {"x": x, "y": y}


def bounded_grid_shape(x_count, y_count, *, max_cells, exact=(True, True)):
    """Fit the source shape to a cell budget without clipping its aspect ratio."""
    max_cells = max(1, int(max_cells))
    x_bins = max(1, int(x_count))
    y_bins = max(1, int(y_count))
    if x_bins * y_bins <= max_cells:
        return x_bins, y_bins
    # A saturated axis has only a lower bound, so its apparent aspect
    # ratio is arbitrary. Keep the known, short axis distinct and spend
    # the remaining cells on the unresolved axis (for example, frequency).
    if exact[0] and not exact[1] and x_bins == x_count and x_bins * x_bins <= max_cells:
        return x_bins, max_cells // x_bins
    if exact[1] and not exact[0] and y_bins == y_count and y_bins * y_bins <= max_cells:
        return max_cells // y_bins, y_bins
    # Integer arithmetic avoids rounding over budget or overflowing for large
    # Cartesian counts. If one dimension would fall below one, spend the
    # remaining budget on the other rather than wasting it through clamping.
    scaled_x = math.isqrt(max_cells * x_bins // y_bins)
    scaled_y = math.isqrt(max_cells * y_bins // x_bins)
    if scaled_x == 0:
        return 1, min(y_bins, max_cells)
    if scaled_y == 0:
        return min(x_bins, max_cells), 1
    return scaled_x, scaled_y


# Interior edges are the first representable coordinates in the upper bin.
# An exact or planned axis derives its edges from its displayed centres.
SpatialEdges = tuple[np.ndarray | None, np.ndarray | None]
NO_SPATIAL_EDGES: SpatialEdges = (None, None)


@dataclass(frozen=True, slots=True)
class SpatialBins:
    """Centres and right-owned cuts computed from the same physical extent."""

    centres: npt.NDArray[np.float64]
    edges: npt.NDArray[np.float64]

    @property
    def thresholds(self) -> npt.NDArray[np.float64]:
        """Only interior boundaries decide which bin owns a reading."""
        return self.edges[1:-1]

    def indices(self, values: np.ndarray) -> np.ndarray:
        if not self.centres.size:
            return np.array([], dtype=np.int64)
        return np.searchsorted(self.thresholds, np.asarray(values, dtype=float), side="right")

    def index(self, value: float) -> int:
        return bisect_right(self.thresholds, value)


def _directed_edge(numerator: int, denominator: int, *, upward: bool = True) -> float:
    """Round an exact physical edge towards its inclusive side."""
    try:
        edge = numerator / denominator
    except OverflowError:
        # Exterior framing alone may extend beyond the binary64 domain.
        return math.nextafter(math.inf if numerator > 0 else -math.inf, 0.)
    a, b = edge.as_integer_ratio()
    difference = a * denominator - numerator * b
    if upward and difference < 0:
        return math.nextafter(edge, math.inf)
    if not upward and difference > 0:
        return math.nextafter(edge, -math.inf)
    return edge


def _upper_midpoint(left: float, right: float) -> float:
    """First representable position at or to the right of the true midpoint."""
    # Halving a subnormal or a smallest-exponent normal can lose a bit
    # before the addition. Use the same exact directed rounding as bins.
    if min(abs(left), abs(right)) < 2 * sys.float_info.min:
        a, b = left.as_integer_ratio()
        c, d = right.as_integer_ratio()
        return _directed_edge(a * d + c * b, 2 * b * d)
    middle = left / 2 + right / 2
    if math.fsum((left, -middle, right, -middle)) > 0:
        return math.nextafter(middle, math.inf)
    return middle


def _pitch_count(source_count: int) -> int:
    """Use the same nominal pitch when only a lower bound fits in a reader.

    Beyond the common distinct-coordinate budget, all routes know at
    least one more coordinate exists. This bounds the exterior padding
    without changing recorded counts or claiming an exact source pitch.
    """
    return min(source_count, MAX_PLANNED_AXIS_VALUES + 1)


def _integer_span(lower: float, upper: float) -> tuple[int, int, int]:
    """Return the left edge and width in a common exact binary unit."""
    lo, d1 = float(lower).as_integer_ratio()
    hi, d2 = float(upper).as_integer_ratio()
    unit = max(d1, d2)
    left = lo * (unit // d1)
    return left, hi * (unit // d2) - left, unit


def spatial_axis_bins(
    lower: float, upper: float, source_count: int, bin_count: int, *,
    check_cancelled: Callable[[], None] | None = None,
) -> SpatialBins:
    """Divide the measured extent, extended by half a source step at both ends.

    Evaluate each boundary once as an exact integer ratio. The first binary64
    number on or above it is the exact comparison threshold for every allowed
    coordinate. A rounded-down ratio needs one directed step, even near zero.
    Neither the pitch nor the common coordinate offset is rounded in advance.
    """
    if not np.isfinite(lower) or not np.isfinite(upper):
        return SpatialBins(np.empty(0), np.empty(0))
    if source_count <= 1 or lower == upper:
        return SpatialBins(np.array([lower], dtype=float), np.empty(0))
    n, k = _pitch_count(int(source_count)), max(1, int(bin_count))
    lo, span, unit = _integer_span(lower, upper)
    denominator = unit * 2 * (n - 1) * k
    left = (2 * (n - 1) * lo - span) * k
    half_width = span * n
    centres = np.empty(k)
    edges = np.empty(k + 1)
    for i in range(k):
        if i % 4096 == 0 and check_cancelled is not None:
            check_cancelled()
        centres[i] = (left + half_width) / denominator
        # Exterior boundaries enclose all acquired positions. Extrapolating
        # from rounded centres can remove an endpoint at a large offset.
        edges[i] = _directed_edge(left, denominator, upward=i > 0)
        left += 2 * half_width
    edges[k] = _directed_edge(left, denominator)
    return SpatialBins(centres, edges)


def spatial_singleton_width(lower, upper, count):
    """Extend the interval by half a nominal source step at each end."""
    span = float(upper) - float(lower)
    return span + span / (_pitch_count(count) - 1)


def spatial_singleton_spans(axes, source_counts, bounds) -> tuple[float, float]:
    """Retain the physical widths that cannot be inferred from one centre."""
    def width(index):
        count = source_counts[index]
        if axes[index].size != 1 or count <= 1:
            return _DEFAULT_SINGLETON_SPAN
        lower, upper = bounds[index]
        return spatial_singleton_width(lower, upper, count)

    return width(0), width(1)


@dataclass(frozen=True, slots=True, init=False)
class AxisGeometry:
    """Immutable geometry for one strictly increasing heatmap axis.

    Descending axes are rejected rather than silently reordered because axis
    indices must remain aligned with the corresponding dimension of the data
    grid.  A caller that receives descending data must reverse both together.

    Parameters
    ----------
    centres:
        Finite, strictly increasing cell-centre coordinates.
    singleton_span:
        Width assigned to an axis containing one centre.  Callers can supply a
        known neighbouring step; otherwise one coordinate unit is used.
    spatial_edges:
        Exact comparison thresholds retained by spatial reduction. Rebuilding
        them from the rounded display centres can move a boundary by one ULP.
    uniform_rel_tol, uniform_abs_tol:
        Tolerances used only when classifying an axis as uniform.
    """

    centres: tuple[float, ...]
    edges: tuple[float, ...]
    is_uniform: bool

    def __init__(
            self,
            centres: Iterable[float],
            *,
            singleton_span: float = _DEFAULT_SINGLETON_SPAN,
            spatial_edges: np.ndarray | None = None,
            uniform_rel_tol: float = _DEFAULT_UNIFORM_REL_TOL,
            uniform_abs_tol: float = 0.0,
            ) -> None:
        values = tuple(float(value) for value in centres)
        span = float(singleton_span)
        rel_tol = float(uniform_rel_tol)
        abs_tol = float(uniform_abs_tol)

        if not values:
            raise ValueError("A heatmap axis requires at least one centre.")
        if not all(math.isfinite(value) for value in values):
            raise ValueError("Heatmap axis centres must all be finite.")
        if not math.isfinite(span) or span <= 0.0:
            raise ValueError("singleton_span must be positive and finite.")
        if not math.isfinite(rel_tol) or rel_tol < 0.0:
            raise ValueError("uniform_rel_tol must be non-negative and finite.")
        if not math.isfinite(abs_tol) or abs_tol < 0.0:
            raise ValueError("uniform_abs_tol must be non-negative and finite.")

        deltas = tuple(
            right - left
            for left, right in zip(values[:-1], values[1:], strict=True)
        )
        if deltas and all(delta < 0.0 for delta in deltas):
            raise ValueError(
                "descending heatmap axes are not supported; reverse both the "
                "axis centres and the corresponding data dimension."
            )
        if any(delta <= 0.0 for delta in deltas):
            raise ValueError("Heatmap axis centres must be strictly increasing.")

        derived_edges: tuple[float, ...]
        if spatial_edges is not None and spatial_edges.size:
            if len(spatial_edges) != len(values) + 1:
                raise ValueError("Spatial heatmap boundaries do not match the displayed axis.")
            derived_edges = tuple(map(float, spatial_edges))
        elif len(values) == 1:
            half_span = span / 2.0
            derived_edges = (values[0] - half_span, values[0] + half_span)
        else:
            interior_edges = tuple(
                _upper_midpoint(left, right)
                for left, right in zip(values[:-1], values[1:], strict=True)
            )
            derived_edges = (
                values[0] - (interior_edges[0] - values[0]),
                *interior_edges,
                values[-1] + (values[-1] - interior_edges[-1]),
            )

        if not all(math.isfinite(edge) for edge in derived_edges):
            raise ValueError("Derived heatmap axis edges must all be finite.")
        # Qt scales absolute coordinates before subtracting the view offset.
        # Two adjacent floats can round to the same product at a given zoom.
        # Require a representable position between each centre and its edges.
        if any(not (left < math.nextafter(centre, -math.inf)
                    and math.nextafter(centre, math.inf) < right)
               for left, centre, right in zip(derived_edges[:-1], values, derived_edges[1:], strict=True)):
            raise HeatmapPrecisionError(
                "Heatmap cell boundaries cannot separate the centres at display precision. "
                "qPlot cannot tell whether nearby positions are distinct setpoints or rounding "
                "differences, for example on a return sweep. qPlot cannot safely merge these positions. "
                "Export the raw readings as CSV from the main window."
            )

        uniform = len(deltas) <= 1 or all(
            math.isclose(
                delta,
                deltas[0],
                rel_tol=rel_tol,
                abs_tol=abs_tol,
            )
            for delta in deltas[1:]
        )

        # ImageItem draws equal widths between the outer edges. Use the
        # mesh when rounded cuts no longer follow that same subdivision.
        if uniform and deltas:
            width = derived_edges[1] - derived_edges[0]
            uniform = all(math.isclose(right - left, width, rel_tol=rel_tol, abs_tol=abs_tol)
                          for left, right in zip(derived_edges[1:-1], derived_edges[2:], strict=True))
        object.__setattr__(self, "centres", values)
        object.__setattr__(self, "edges", derived_edges)
        object.__setattr__(self, "is_uniform", uniform)

    @property
    def count(self) -> int:
        """Number of cells along this axis."""

        return len(self.centres)

    @property
    def bounds(self) -> tuple[float, float]:
        """Inclusive outer coordinate bounds of the axis."""

        return self.edges[0], self.edges[-1]

    @property
    def span(self) -> float:
        """Positive distance between the outer axis edges."""

        return self.edges[-1] - self.edges[0]

    def centre(self, index: int) -> float:
        """Return the recorded centre coordinate of one cell."""

        return self.centres[self._checked_index(index)]

    def cell_bounds(self, index: int) -> tuple[float, float]:
        """Return the lower and upper boundary of one cell."""

        checked_index = self._checked_index(index)
        return self.edges[checked_index], self.edges[checked_index + 1]

    def pixel_mapping(self, pixels: int) -> tuple[npt.NDArray[np.intp], npt.NDArray[np.intp]]:
        """Map each sample to a pixel and each pixel midpoint to a cell."""
        if pixels < 1:
            raise ValueError("A raster axis needs at least one pixel.")
        lo, span, unit = _integer_span(*self.bounds)
        left = lo * 2 * pixels
        denominator = unit * 2 * pixels
        # Compare representable samples to exact cuts by rounding cuts up.
        # Conversely, round a midpoint down before comparing it to cell edges.
        # Both lookups give an exact tie to the interval on the right.
        cuts = [_directed_edge(left + 2 * i * span, denominator) for i in range(1, pixels)]
        midpoints = [
            _directed_edge(left + (2 * i + 1) * span, denominator, upward=False)
            for i in range(pixels)
        ]
        return (
            np.searchsorted(cuts, self.centres, side="right"),
            np.searchsorted(self.edges[1:-1], midpoints, side="right"),
        )

    def index_at(
        self, value: float, *, clamp: bool = False,
        project_edge: Callable[[int], float] | None = None,
    ) -> int | None:
        """Return the cell containing ``value``.

        An interior boundary belongs to the cell on its right.  Both outer
        boundaries are included.  Out-of-bounds coordinates return ``None``
        unless ``clamp`` is true, in which case the nearest outer cell is used.
        Non-finite coordinates always return ``None``.
        """

        coordinate = float(value)
        if not math.isfinite(coordinate):
            return None

        lower, upper = self.bounds
        if project_edge is not None:
            # The renderer may operate in pixel indices or physical units.
            # Inverting a large translation can lose a whole clock tick.
            lower, upper = project_edge(0), project_edge(self.count)
            direction = 1 if lower < upper else -1
            if lower == upper:
                return None
            lower, upper, coordinate = direction * lower, direction * upper, direction * coordinate
        if coordinate < lower:
            return 0 if clamp else None
        if coordinate > upper:
            return self.count - 1 if clamp else None
        if coordinate == upper:
            return self.count - 1

        if project_edge is not None:
            return bisect_right(range(self.count + 1), coordinate,
                                key=lambda i: direction * project_edge(i)) - 1
        return bisect_right(self.edges, coordinate) - 1

    def snap_interval(self, low: float, high: float) -> tuple[float, float]:
        """Expand an interval to the cell edges that contain it."""

        start, stop = self._cell_interval(low, high)
        return self.edges[start], self.edges[stop]

    def slice_for_interval(self, low: float, high: float) -> slice:
        """Return the cells covered by an interval as a NumPy-style slice."""

        start, stop = self._cell_interval(low, high)
        return slice(start, stop)

    def _cell_interval(self, low: float, high: float) -> tuple[int, int]:
        low_value = float(low)
        high_value = float(high)
        if not math.isfinite(low_value) or not math.isfinite(high_value):
            raise ValueError("heatmap selection coordinates must be finite.")

        low_value, high_value = sorted((low_value, high_value))
        lower_bound, upper_bound = self.bounds
        low_value = min(max(low_value, lower_bound), upper_bound)
        high_value = min(max(high_value, lower_bound), upper_bound)

        start = bisect_right(self.edges, low_value) - 1
        start = min(max(start, 0), self.count - 1)
        stop = bisect_left(self.edges, high_value)
        stop = min(max(stop, start + 1), self.count)
        return start, stop

    def _checked_index(self, index: int) -> int:
        try:
            checked_index = operator.index(index)
        except TypeError as error:
            raise TypeError("axis cell index must be an integer") from error
        if not 0 <= checked_index < self.count:
            raise IndexError(
                f"axis cell index {checked_index} is outside "
                f"0..{self.count - 1}"
            )
        return checked_index


@dataclass(frozen=True, slots=True)
class HeatmapGeometry:
    """Immutable two-dimensional rectilinear heatmap geometry."""

    x: AxisGeometry
    y: AxisGeometry

    @classmethod
    def from_centres(
            cls,
            x_centres: Iterable[float],
            y_centres: Iterable[float],
            *,
            x_singleton_span: float = _DEFAULT_SINGLETON_SPAN,
            y_singleton_span: float = _DEFAULT_SINGLETON_SPAN,
            spatial_edges: SpatialEdges = NO_SPATIAL_EDGES,
            uniform_rel_tol: float = _DEFAULT_UNIFORM_REL_TOL,
            uniform_abs_tol: float = 0.0,
            ) -> "HeatmapGeometry":
        """Build heatmap geometry from X and Y cell-centre coordinates."""

        return cls(
            x=AxisGeometry(
                x_centres,
                singleton_span=x_singleton_span,
                spatial_edges=spatial_edges[0],
                uniform_rel_tol=uniform_rel_tol,
                uniform_abs_tol=uniform_abs_tol,
            ),
            y=AxisGeometry(
                y_centres,
                singleton_span=y_singleton_span,
                spatial_edges=spatial_edges[1],
                uniform_rel_tol=uniform_rel_tol,
                uniform_abs_tol=uniform_abs_tol,
            ),
        )

    @property
    def shape(self) -> tuple[int, int]:
        """Expected data-grid shape in NumPy row-major order: ``(Y, X)``."""

        return self.y.count, self.x.count

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """Return ``(left, bottom, right, top)`` outer cell boundaries."""

        return self.x.edges[0], self.y.edges[0], self.x.edges[-1], self.y.edges[-1]

    @property
    def rect(self) -> tuple[float, float, float, float]:
        """Return a Qt-free ``(left, bottom, width, height)`` rectangle."""

        return self.x.edges[0], self.y.edges[0], self.x.span, self.y.span

    @property
    def is_uniform(self) -> bool:
        """Whether both axes use uniform cell spacing."""

        return self.x.is_uniform and self.y.is_uniform

    def index_at(
            self,
            x_value: float,
            y_value: float,
            *,
            clamp: bool = False,
            ) -> tuple[int, int] | None:
        """Return the ``(X, Y)`` cell containing a plot coordinate."""

        x_index = self.x.index_at(x_value, clamp=clamp)
        y_index = self.y.index_at(y_value, clamp=clamp)
        if x_index is None or y_index is None:
            return None
        return x_index, y_index

    def cell_bounds(
            self,
            x_index: int,
            y_index: int,
            ) -> tuple[float, float, float, float]:
        """Return ``(left, bottom, right, top)`` for one heatmap cell."""

        left, right = self.x.cell_bounds(x_index)
        bottom, top = self.y.cell_bounds(y_index)
        return left, bottom, right, top

    def cell_rect(
            self,
            x_index: int,
            y_index: int,
            ) -> tuple[float, float, float, float]:
        """Return ``(left, bottom, width, height)`` for one heatmap cell."""

        left, bottom, right, top = self.cell_bounds(x_index, y_index)
        return left, bottom, right - left, top - bottom


def canonicalize_heatmap_data(
        x_centres: npt.ArrayLike,
        y_centres: npt.ArrayLike,
        data_grid: npt.ArrayLike,
        *,
        singleton_spans: tuple[float, float] = DEFAULT_SINGLETON_SPANS,
        spatial_edges: SpatialEdges = NO_SPATIAL_EDGES,
        ) -> tuple[
            npt.NDArray[np.float64],
            npt.NDArray[np.float64],
            npt.NDArray[Any],
            ]:
    """Return increasing axes while preserving their grid-value mapping."""

    x_values = np.asarray(x_centres, dtype=float)
    y_values = np.asarray(y_centres, dtype=float)
    grid = np.asarray(data_grid)

    if x_values.ndim != 1 or y_values.ndim != 1:
        raise ValueError("Heatmap axes must be one-dimensional.")
    expected_shape = (y_values.size, x_values.size)
    if grid.ndim != 2 or grid.shape != expected_shape:
        raise ValueError(
            f"Heatmap data shape {grid.shape} does not match "
            f"axis shape {expected_shape}."
            )

    if x_values.size > 1 and not np.all(np.diff(x_values) > 0.0):
        order = np.argsort(x_values)
        x_values = x_values[order]
        grid = grid[:, order]
    if y_values.size > 1 and not np.all(np.diff(y_values) > 0.0):
        order = np.argsort(y_values)
        y_values = y_values[order]
        grid = grid[order, :]

    AxisGeometry(x_values, singleton_span=singleton_spans[0], spatial_edges=spatial_edges[0])
    AxisGeometry(y_values, singleton_span=singleton_spans[1], spatial_edges=spatial_edges[1])
    return x_values, y_values, grid
