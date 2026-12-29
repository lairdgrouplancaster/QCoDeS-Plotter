"""Explicit real display projections with the recorded complex samples retained."""

from copy import copy
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Any

import numpy as np

from qplot.datahandling.numeric_samples import numeric_isfinite
from qplot.tools.heatmap_geometry import NO_SPATIAL_EDGES, AxisGeometry
from qplot.tools.sample_statistics import finite_mean

COMPLEX_1D_KEY = "user_preference.complex_1d"
COMPLEX_ND_KEY = "user_preference.complex_nd"
COMPLEX_COMPONENT_OPTIONS = (
    ("Magnitude", "magnitude"), ("Phase (degrees)", "phase"),
    ("Re", "real"), ("Im", "imag"),
)
COMPLEX_1D_OPTIONS = (("Im vs Re", "imag_vs_real"), *COMPLEX_COMPONENT_OPTIONS)


class Quantity(Enum):
    """Meaning of values at the point where they are combined."""

    SCALAR = auto()
    COMPLEX = auto()
    DIRECTION = auto()
    OFFSET = auto()
    SLOPE = auto()


def quantity_of(parameter: Any) -> Quantity:
    """Read the projected or operated copy, never infer direction from a unit."""
    raw = Quantity.COMPLEX if getattr(parameter, "type", None) == "complex" else Quantity.SCALAR
    return getattr(parameter, "qplot_quantity", raw)


def projected_quantity(mode: str | None) -> Quantity:
    return Quantity.DIRECTION if mode == "phase" else Quantity.SCALAR


# A unit-vector mean closer to zero than projection and reconstruction
# noise has no resolvable direction, even for rotated antipodal pairs.
_PHASE_RESULTANT_NOISE = 8 * np.finfo(float).eps


def resultant_degrees(cosine, sine):
    angle = np.rad2deg(np.arctan2(sine, cosine))
    return np.where(np.hypot(cosine, sine) > _PHASE_RESULTANT_NOISE, angle, np.nan)


def direction_mean(finite, *, check=lambda: None):
    """Combine already projected finite directions with equal weights."""
    if len(finite) == 1:
        return finite[0]
    radians = np.deg2rad(np.asarray(finite, dtype=float))
    cosine = finite_mean(np.cos(radians), check_cancelled=check)
    sine = finite_mean(np.sin(radians), check_cancelled=check)
    return float(resultant_degrees(cosine, sine))


def contains_complex(values, *, check=lambda: None):
    values = np.asarray(values)
    if np.iscomplexobj(values):
        return True
    if values.dtype.kind == "O":
        for index, value in enumerate(values.flat):
            if index % 4096 == 0:
                check()
            if np.iscomplexobj(value):
                return True
    return False


def promote_complex_samples(samples, dtype, check):
    """Promote real records of a complex measurement without rounding integers."""
    if samples.dtype.kind not in "iuO":
        return samples.astype(dtype, copy=False)
    result = np.empty(samples.shape, dtype=dtype)
    for start in range(0, samples.size, 4096):
        check()
        batch = slice(start, start + 4096)
        original = samples.flat[batch]
        promoted = result.reshape(-1)[batch]
        promoted[:] = original
        if samples.dtype.kind in "iu" and samples.dtype.itemsize < 8:
            continue
        for value, sample in zip(original, promoted, strict=True):
            if isinstance(value, (int, np.integer)) and int(value) != int(sample.real):
                raise ValueError("A recorded integer cannot be represented exactly in this complex measurement.")
    return result


def complex_values(values, *, check=lambda: None):
    """Convert numeric object cells only when an explicit projection is needed."""
    values = np.asarray(values)
    return promote_complex_samples(values, complex, check) if values.dtype.kind == "O" else values


def _phase_degrees(values: np.ndarray) -> np.ndarray:
    """Keep small changes near the branch cut and ignore signs of exact zeros."""
    if contains_complex(values):
        values = complex_values(values)
        # Widen before atan2. Widening an already rounded complex64 angle
        # cannot recover a small phase difference near ±180 degrees.
        dtype = np.result_type(values.real.dtype, np.float64)
        phase = np.asarray(np.arctan2(values.imag, values.real, dtype=dtype))
        np.degrees(phase, out=phase)
    else:
        # A wholly real volume plane can contain exact integer or decimal
        # samples. Their sign can be tested without conversion to float.
        phase = np.empty(values.shape, dtype=float)
    finite = numeric_isfinite(values)
    on_axis = finite & (values.imag == 0)
    phase[on_axis] = np.where(values.real[on_axis] < 0, 180., 0.)
    phase[~finite] = np.nan
    return phase


def project_complex(values, mode):
    if mode == "phase":
        return _phase_degrees(np.asarray(values))
    values = complex_values(values)
    if mode == "magnitude":
        # The norm of two finite complex64 components can overflow float32.
        # Widen the calculation without changing the acquired cursor samples.
        result = np.abs(values, dtype=np.result_type(values.real.dtype, np.float64))
    elif mode == "real":
        result = values.real.copy()
    elif mode == "imag":
        result = values.imag.copy()
    else:
        raise ValueError(f"Unknown complex display mode: {mode}")
    # A missing component makes the whole recorded value unavailable.
    return np.where(np.isfinite(values), result, np.nan)


def complex_parameter(parameter, mode):
    result = copy(parameter)
    result.qplot_quantity = projected_quantity(mode)
    label = getattr(parameter, "label", None) or parameter.name
    result.label = {
        "magnitude": f"Magnitude of {label}", "phase": f"Phase of {label}",
        "real": f"Re({label})", "imag": f"Im({label})",
    }[mode]
    if mode == "phase":
        result.unit = "°"
    return result


@dataclass(frozen=True)
class ComplexSamples:
    """Original acquired values, aligned with their original setpoints."""

    coordinates: tuple[np.ndarray, ...]
    parameters: tuple[Any, ...]
    values: np.ndarray
    mode: str
    grid_indices: np.ndarray | None = None

    def bind_grid(self, x, y, *, check=lambda: None, bounds=(None, None), singleton_spans=(1., 1.),
                  spatial_edges=NO_SPATIAL_EDGES):
        """Index source samples off the GUI thread for constant-time hover."""
        if not len(x) or not len(y):
            return self
        x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
        boundaries = tuple(
            np.asarray(AxisGeometry(axis, singleton_span=span, spatial_edges=cuts).edges)
            for axis, span, cuts in zip((x, y), singleton_spans, spatial_edges, strict=True)
        )
        indices = np.full((y.size, x.size), -1, dtype=np.int64)
        best = np.full(indices.shape, np.inf)
        for start in range(0, self.values.size, 65_536):
            check()
            stop = min(start + 65_536, self.values.size)
            xs, ys = (np.asarray(axis[start:stop], dtype=float) for axis in self.coordinates)
            valid = np.isfinite(xs) & np.isfinite(ys) & numeric_isfinite(self.values[start:stop])
            positions, distances = [], []
            for axis, values, limits, edges in zip((x, y), (xs, ys), bounds, boundaries, strict=True):
                # Cell edges can extend past a zoom selection. Match only
                # readings eligible to contribute to the displayed grid.
                if limits is not None:
                    valid &= (values >= limits[0]) & (values <= limits[1])
                position = np.searchsorted(edges[1:-1], values, side="right")
                valid &= (values >= edges[0]) & (values <= edges[-1])
                positions.append(position)
                with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
                    distances.append((values / 2 - axis[position] / 2)
                                     / np.maximum((edges[position + 1] / 2 - edges[position] / 2),
                                                  np.finfo(float).tiny))
            cells = positions[1][valid] * x.size + positions[0][valid]
            distance = distances[0][valid]**2 + distances[1][valid]**2
            source_indices = np.arange(start, stop)[valid]
            order = np.lexsort((-source_indices, distance, cells))
            ordered = cells[order]
            first = np.r_[True, ordered[1:] != ordered[:-1]] if ordered.size else np.array([], dtype=bool)
            selected = order[first]
            cells, distance, source_indices = cells[selected], distance[selected], source_indices[selected]
            better = distance <= best.ravel()[cells]
            indices.ravel()[cells[better]] = source_indices[better]
            best.ravel()[cells[better]] = distance[better]
        check()
        return replace(self, grid_indices=indices)

    def cell_index(self, i, j):
        if self.grid_indices is None:
            return None
        index = int(self.grid_indices[j, i])
        return index if index >= 0 else None

