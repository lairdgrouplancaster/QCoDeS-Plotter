"""Bounded QCoDeS array previews using stored coordinates within each record."""

import io
import sys
from fractions import Fraction

import numpy as np

from qplot.datahandling.complex_data import project_complex, projected_quantity
from qplot.tools.plot_tools import _fraction_as_extended_float
from qplot.tools.preview_raster import (
    direction_from_ends,
    nearest_coordinate_bins,
    planned_axis_frame,
    preview_frame_shape,
    sampled_line_indices,
)

from ._numeric_arrays import read_npy_header
from ._trusted_preview_raster import (
    _cell_mean,
    _finite_number,
    _normalised_position,
    _render_cells,
    _render_line_points,
    _spans,
    _UnsupportedNumericData,
)
from .trusted_query_types import TRUSTED_DERIVED_MAX_SAMPLE_ROWS

MAX_SAMPLES = 131_072
# Exact extended ratios can be much larger than their stored NPY samples.
# Bound retained Fraction/integer storage before adding each decoded cell.
MAX_EXACT_SAMPLE_BYTES = 64 * 1024 * 1024


def _decode(value, *, allow_complex=False):
    if not isinstance(value, bytes):
        return np.asarray([value])
    try:
        stream = io.BytesIO(value)
        header = read_npy_header(stream)
        if header.dtype.kind not in ("biufc" if allow_complex else "biuf") or not 0 <= header.size <= MAX_SAMPLES:
            raise ValueError("Unsupported array dtype or size")
        if header.total_bytes != len(value):
            raise ValueError("Invalid array payload size")
        # Validate the header and exact payload length before allocating. Never
        # load pickled object arrays or allocate from an unchecked NPY shape.
        return np.frombuffer(value, dtype=header.dtype, offset=header.offset).reshape(
            header.shape, order="F" if header.fortran_order else "C",
        ).ravel()
    except (ValueError, KeyError, EOFError, OverflowError) as error:
        raise _UnsupportedNumericData("The array sample cannot be decoded safely.") from error


def render_array_preview(observation, dependencies, dependent, width, height, check,
                         *, complex_mode="magnitude"):
    # A bounded selection of non-contiguous rows cannot establish an
    # acquired prefix. A shared run shape may belong to another output.
    plan = observation.planned_shape
    complete_sample = (len(observation.sample_rows) == observation.result_watermark
                       and len(observation.dependent_parameters) == 1)
    return render_array_samples(
        observation.sample_columns, observation.sample_rows, dependencies, dependent,
        width, height, check, complex_mode=complex_mode, grid_shape=plan if complete_sample else None,
    )


def _decoded_records(sample_rows, indexes, check):
    """Validate shapes and the total sample budget before retaining decoded views."""
    expanded_count = 0
    for row in sample_rows:
        check()
        if row[indexes[-1]] is None or (len(indexes) > 2 and any(row[index] is None for index in indexes)):
            continue
        # A known signal with an invalid X is a break, not an unrelated
        # output. Preserve the signal too, since I/Q plots supply their own X.
        columns = [_decode(row[index], allow_complex=position == len(indexes) - 1)
                   for position, index in enumerate(indexes)]
        # QCoDeS expands scalar storage and singleton arrays to the largest
        # acquired array. Scalar storage does not make an empty array record
        # into one sample. Index singleton cells below without allocating the
        # repeated arrays; the sample budget applies to their expanded extent.
        array_sizes = [column.size for source, column in zip(indexes, columns, strict=True)
                       if isinstance(row[source], bytes)]
        # The selected output is first in QCoDeS' tree. A scalar output is
        # initially expanded to the first array dependency. An empty output
        # contributes no samples even when its setpoints are singleton arrays.
        first_size = (columns[-1].size if isinstance(row[indexes[-1]], bytes)
                      else array_sizes[0] if array_sizes else 1)
        size = 0 if first_size == 0 else max(array_sizes, default=1)
        if any(column.size not in (1, size) for column in columns):
            raise _UnsupportedNumericData("Array measurement and setpoint sizes differ.")
        expanded_count += size
        if expanded_count > MAX_SAMPLES:
            raise _UnsupportedNumericData("The array preview exceeds its sample budget.")
        yield columns, size


def _project_preview_values(values, mode):
    if values.dtype.kind in "biu":
        # Integer packets alongside complex packets can exceed binary64's
        # precision. The magnitude of the signed minimum also exceeds int64.
        if mode == "real":
            return values
        if mode == "magnitude":
            return np.abs(values.astype(object)) if values.dtype.kind == "i" else values
    return project_complex(values, mode)


def render_array_samples(sample_columns, sample_rows, dependencies, dependent,
                         width, height, check, *, complex_mode="magnitude", grid_shape=None):
    """Render bounded primitive/NPY samples without owning a database handle."""
    indexes = [sample_columns.index(name)
               for name in (*dependencies, dependent)]
    points = []
    exact_sample_bytes = 0

    def preview_number(value):
        nonlocal exact_sample_bytes
        if isinstance(value, np.floating):
            if not np.isfinite(value):
                return None
            narrowed = float(value)
            if value == narrowed:
                return narrowed
            # longdouble.item() remains a NumPy scalar on platforms with
            # extended precision. Preserve its ratio until normalization;
            # narrowing can merge cells or lose a finite exponent range.
            exact = Fraction(*value.as_integer_ratio())
            exact_sample_bytes += sum(map(sys.getsizeof, (
                exact, exact.numerator, exact.denominator,
            )))
            if exact_sample_bytes > MAX_EXACT_SAMPLE_BYTES:
                raise _UnsupportedNumericData("The array preview exceeds its precision storage budget.")
            return exact
        return int(value) if isinstance(value, (bool, int)) else _finite_number(value)

    records = list(_decoded_records(sample_rows, indexes, check))
    complex_measurement = any(np.iscomplexobj(columns[-1]) for columns, _ in records)
    complex_grid = complex_measurement and len(dependencies) == 2
    extended_grid = complex_grid and any(columns[-1].real.dtype.itemsize > 8 for columns, _ in records)
    for columns, size in records:
        check()
        if complex_measurement:
            values = columns[-1]
            if complex_grid:
                # Keep both components until all readings in a cell are known.
                columns[-1:] = [values.real, values.imag]
            elif complex_mode == "imag_vs_real":
                columns[0] = _project_preview_values(values, "real")
                columns[-1] = _project_preview_values(values, "imag")
            else:
                columns[-1] = _project_preview_values(values, complex_mode)
        for index in range(size):
            if index % 128 == 0:
                check()
            # NPY Boolean arrays are numeric acquired samples. Preserve
            # integers too: rounding before grouping can merge adjacent
            # recorded coordinates above float64's integer precision.
            record_samples = (column.item(0 if column.size == 1 else index)
                              for column in columns)
            values = tuple(preview_number(value) for value in record_samples)
            if complex_grid:
                pair = values[-2:]
                values = (*values[:-2], pair if None not in pair else None)
            if len(dependencies) == 1 or all(value is not None for value in values[:-1]):
                points.append(values)
    if not points:
        raise _UnsupportedNumericData("No bounded numeric array samples are available.")
    if len(dependencies) == 1:
        valid = np.fromiter((None not in point for point in points), dtype=bool)
        selected = sampled_line_indices(valid, TRUSTED_DERIVED_MAX_SAMPLE_ROWS)
        pairs = [points[index] for index in selected]
        rgba, count = _render_line_points(pairs, width, height, check)
        return rgba, count, complex_mode if complex_measurement else None

    # Build cells from actual paired coordinates, never from planned shapes or
    # physical row IDs (one QCoDeS row can contain an entire oscilloscope trace).
    vertical = sorted({point[0] for point in points})
    horizontal = sorted({point[1] for point in points})
    if len(vertical) * len(horizontal) > MAX_SAMPLES:
        raise _UnsupportedNumericData("The array preview grid exceeds its cell budget.")
    cells: dict[tuple, list] = {}
    for y, x, z in points:
        if z is not None:
            cells.setdefault((y, x), []).append(z)
    values = {}
    to_project = {}
    for key, samples in cells.items():
        check()
        if not complex_grid:
            values[key] = _cell_mean(samples, check)
            continue
        real, imag = samples[0] if len(samples) == 1 else (
            _cell_mean(component, check) for component in zip(*samples, strict=True)
        )
        if complex_mode == "real":
            values[key] = real
        elif complex_mode == "imag":
            values[key] = imag
        elif complex_mode == "magnitude" and not imag:
            # A purely real packet may still need all 64 recorded integer bits.
            values[key] = abs(real)
        elif extended_grid:
            # A Python complex would narrow both components before projection.
            # Restore exact fractions to the original component precision.
            to_project[key] = tuple(
                _fraction_as_extended_float(part, np.dtype(np.longdouble))
                if isinstance(part, Fraction) else part for part in (real, imag)
            )
        else:
            to_project[key] = complex(real, imag)
    if to_project:
        # Project all remaining cells in one NumPy call, including the common
        # case of a densely sampled map with no repeated coordinates.
        if extended_grid:
            samples = np.asarray(list(to_project.values()), dtype=np.longdouble).view(np.clongdouble).ravel()
        else:
            samples = np.fromiter(to_project.values(), complex)
        projected = project_complex(samples, complex_mode)
        for index, (key, value) in enumerate(zip(to_project, projected.tolist(), strict=True)):
            if index % 1024 == 0:
                check()
            number = preview_number(value)
            if number is not None:
                values[key] = number
    if not values:
        raise _UnsupportedNumericData("No finite array measurements are available.")

    plan = preview_frame_shape(grid_shape, len(points), (len(vertical), len(horizontal)))

    def pixel_axis(axis, count, dimension):
        frame = planned_axis_frame(
            len(axis), plan[dimension] if plan else len(axis),
            direction_from_ends(points[0][dimension], points[-1][dimension], len(axis)),
        )
        # Reserve space without allocating a grid the size of a declared plan.
        visible = max(1, (count * len(axis) + frame.length // 2) // frame.length)
        positions = [_normalised_position(value, axis[0], axis[-1]) for value in axis]
        nearest = nearest_coordinate_bins(visible, positions)
        acquired = _spans(nearest, len(axis), positions)
        missing = (range(0),) * (count - visible)
        return missing + acquired if frame.offset else acquired + missing

    rows = pixel_axis(vertical, height, 0)[::-1]
    columns = pixel_axis(horizontal, width, 1)
    grid = tuple(values.get((y, x)) for y in vertical for x in horizontal)
    quantity = projected_quantity(complex_mode if complex_grid else None)
    rgba = _render_cells(grid, len(horizontal), rows, columns, check, quantity=quantity)
    return rgba, sum(len(cells[key]) for key in values), complex_mode if complex_measurement else None
