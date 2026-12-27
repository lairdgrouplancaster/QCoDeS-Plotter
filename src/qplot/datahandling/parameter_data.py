"""QCoDeS parameter-tree decoding shared by plotting and raw export.

Keep QCoDeS' row selection and scalar expansion, but collect unequal array
shapes explicitly. NumPy's ``array(records, dtype=object)`` still attempts to
broadcast nested dimensions and cannot represent all valid QCoDeS records.
"""

from collections.abc import Callable
from contextlib import closing
from math import prod

import numpy as np
from qcodes.dataset.data_set import DataSet
from qcodes.dataset.sqlite.queries import _expand_data_to_arrays
from qcodes.dataset.sqlite.query_helpers import many_many

from qplot.datahandling._sqlite_identifiers import quote_identifier
from qplot.datahandling.numeric_samples import (
    concatenate_record_samples as concatenate_record_samples,
)
from qplot.datahandling.numeric_samples import (
    integer_preserving_dtype as integer_preserving_dtype,
)
from qplot.datahandling.numeric_samples import (
    numeric_isfinite as numeric_isfinite,
)
from qplot.datahandling.numeric_samples import (
    numeric_isnan as numeric_isnan,
)

_NUMERIC_BATCH_SIZE = 1024
_NUMERIC_DTYPE = np.dtype(np.float64)


def _check_noop():
    pass


def _numeric_batches(records, check_cancelled):
    for start in range(0, len(records), _NUMERIC_BATCH_SIZE):
        check_cancelled()
        yield start, records[start:start + _NUMERIC_BATCH_SIZE]


def _numeric_storage(records, specs, check_cancelled) -> tuple[set[str], bool]:
    """Identify exact integer columns and trees safe to convert as scalar batches."""
    exact = set()
    scalar = True
    for index, spec in enumerate(specs):
        if spec.type != "numeric":
            scalar = False
            continue
        for _, batch in _numeric_batches(records, check_cancelled):
            for record in batch:
                value = record[index]
                if isinstance(value, int):
                    if abs(value) >= 2**53:
                        exact.add(spec.name)
                elif value is not None and not isinstance(value, float):
                    # SQLite storage classes can differ from declared types.
                    scalar = False
    return exact, scalar and not exact


def _numeric_columns(records, names, check_cancelled):
    """Convert bounded slices directly into dense columns. SQL NULL becomes NaN."""
    data = {}
    for index, name in enumerate(names):
        check_cancelled()
        column = np.empty(len(records), dtype=_NUMERIC_DTYPE)
        for start, batch in _numeric_batches(records, check_cancelled):
            column[start:start + len(batch)] = [record[index] for record in batch]
        data[name] = column
    check_cancelled()
    return data


def _record_column(values, dtype, check_cancelled, *, preserve_integers=True):
    """Keep equal shapes dense and unequal shapes in separate object cells."""
    shapes = set()
    dtypes = set()
    arrays = []
    for value in values:
        check_cancelled()
        array = np.asarray(value, dtype=dtype)
        shapes.add(array.shape)
        dtypes.add(array.dtype)
        arrays.append(array)
    if len(shapes) <= 1:
        check_cancelled()
        if preserve_integers:
            dtype = integer_preserving_dtype(dtypes)
            if dtype.kind == "O" and shapes == {()}:
                # Extract Python numbers from zero-dimensional arrays.
                return np.array([array.item() for array in arrays], dtype=object)
        return np.array(arrays, dtype=dtype)

    column = np.empty(len(values), dtype=object)
    for index, array in enumerate(arrays):
        check_cancelled()
        # Assign one cell at a time: slice assignment also tries broadcasting.
        column[index] = array
    return column


def _restore_missing_record_fields(record, specs, expanded, check_cancelled):
    # The selected output is always first and non-NULL. Its expanded shape
    # includes the zero-sample case, so absent cells cannot create samples.
    shape = np.shape(expanded[0])
    values = iter(expanded)
    restored = []
    for value, spec in zip(record, specs, strict=True):
        check_cancelled()
        if value is not None:
            restored.append(next(values))
        else:
            missing = (None if spec.type == "text" else
                       complex(np.nan, np.nan) if spec.type == "complex" else np.nan)
            # Retain only a scalar until the final column is assembled. This
            # avoids allocating a second full buffer for every absent field.
            restored.append(np.broadcast_to(np.asarray(missing), shape))
    return tuple(restored)


def _project_record_expansion(record, specs, check_cancelled, exact_columns):
    """Apply QCoDeS' broadcast shapes and dtypes using allocation-free views."""
    present = []
    for value, spec in zip(record, specs, strict=True):
        if value is None:
            continue
        if spec.type == "numeric" and not (spec.name in exact_columns and isinstance(value, int)):
            value = _NUMERIC_DTYPE.type(value)
        present.append((value, spec))
    array_shapes = [np.shape(value) for value, spec in present if spec.type == "array"]
    if not array_shapes:
        projected = [value for value, _spec in present]
    else:
        # QCoDeS first expands scalar storage to the first present array's
        # shape, then expands one-element arrays to the first largest shape.
        # A view has the same dtype/size without allocating its repeated cells.
        projected = []
        for value, spec in present:
            check_cancelled()
            if spec.type == "array":
                projected.append(np.asarray(value))
            else:
                dtype = (None if spec.type == "numeric" else
                         np.complex128 if spec.type == "complex" else f"U{len(value)}")
                projected.append(np.broadcast_to(np.asarray(value, dtype=dtype), array_shapes[0]))
        largest = max(projected, key=lambda value: value.size)
        if largest.size > 1:
            # np.full accepts a singleton of any rank as its fill value;
            # broadcast_to alone rejects extra leading singleton dimensions.
            projected = [np.broadcast_to(value.reshape(()), largest.shape) if value.size == 1 else value
                         for value in projected]
    return _restore_missing_record_fields(record, specs, projected, check_cancelled)


def _expand_record(record, specs, check_cancelled):
    """Expand acquired fields before restoring absent ancillary cells."""
    if all(value is not None for value in record):
        expanded = [record]
        _expand_data_to_arrays(expanded, specs)
        return expanded[0]

    # Inferred values can be stored with several basis parameters in separate
    # rows. Their other basis cells are SQL NULL, which QCoDeS' expansion does
    # not accept. Keep those fields out of expansion; retain every present
    # value and let QCoDeS apply its ordinary scalar/array rules unchanged.
    present = [(value, spec) for value, spec in zip(record, specs, strict=True)
               if value is not None]
    expanded = [tuple(value for value, _spec in present)]
    _expand_data_to_arrays(expanded, tuple(spec for _value, spec in present))
    return _restore_missing_record_fields(record, specs, expanded[0], check_cancelled)


def _column_layout(parts, check_cancelled):
    """Project scalar storage without materializing record-shaped columns."""
    count, text_bytes = 0, 0
    dtypes = set()
    for index, part in enumerate(parts):
        if index % 1024 == 0:
            check_cancelled()
        array = np.asarray(part)
        # Empty acquired records still participate in the decoder's dtype
        # promotion, even though they add no samples.
        dtypes.add(array.dtype)
        if not array.size:
            continue
        count += array.size
        if array.dtype.kind in "US":
            text_bytes = max(text_bytes, array.dtype.itemsize)
        elif array.dtype.kind == "O":
            for cell_index, value in enumerate(array.flat):
                if cell_index % 1024 == 0:
                    check_cancelled()
                if isinstance(value, (str, bytes)):
                    text_bytes = max(text_bytes, 4 * len(value))
    return count, dtypes, text_bytes


def _cached_column_parts(column):
    if column.dtype.kind == "O" and column.ndim == 1:
        # Ragged records retain whole arrays in object cells. Dense object
        # scalar cells must retain their object allocation cost instead.
        for value in column:
            yield value if isinstance(value, np.ndarray) else np.asarray(value, dtype=object)
    else:
        yield column


def _check_materialization_budget(
    records, specs, rundescriber, output_param, existing_data, written_count,
    max_decode_bytes, check_cancelled, *, scalar_numeric,
):
    """Bound the expanded tree and its eventual incremental cache allocation."""
    if max_decode_bytes is None:
        return
    existing_data = {} if existing_data is None else existing_data
    shape = (rundescriber.shapes or {}).get(output_param)
    planned_count = prod(shape) if shape is not None else 0
    projected_bytes = 0
    for index, spec in enumerate(specs):
        check_cancelled()
        if scalar_numeric:
            count, text_bytes = len(records), 0
            dtypes = {_NUMERIC_DTYPE} if records else set()
        else:
            count, dtypes, text_bytes = _column_layout(
                (record[index] for record in records), check_cancelled,
            )
        previous = existing_data.get(spec.name)
        prior_count = 0
        if previous is not None and previous.size:
            prior_count, prior_dtypes, prior_text = _column_layout(
                _cached_column_parts(previous), check_cancelled,
            )
            dtypes.update(prior_dtypes)
            text_bytes = max(text_bytes, prior_text)
        dtype = integer_preserving_dtype(dtypes)
        # Object cells retain Python numbers/strings as well as array slots.
        # Dense numeric columns use their actual itemsize, including extended
        # floats. Missing fields participate in the same promotion as data.
        item_bytes = max(128, text_bytes + 128) if dtype.kind == "O" else dtype.itemsize
        if shape is not None:
            count = max(planned_count, (written_count or 0) + count)
        else:
            count += prior_count
        projected_bytes += count * item_bytes
        if projected_bytes > max_decode_bytes:
            raise ValueError(
                "Expanded parameter data exceeds the plot decoding budget. "
                "No measurement fields have been omitted."
            )
    check_cancelled()


def get_parameter_data_for_one_paramtree(
    conn, table_name, rundescriber, output_param, start=None, end=None,
    *, check_cancelled: Callable[[], None] = _check_noop,
    preserve_integers=True,
    max_decode_bytes=None, existing_data=None, written_count=None,
):
    """Decode one tree on an existing read-only connection.

    start/end and the returned count refer to non-NULL storage records, not
    flattened samples. No connections, transactions or cache writes are added.
    Errors from reading, expansion or dtype conversion propagate unchanged.
    Plotting and CSV retain the precision of arrays and stored integers.
    """
    check_cancelled()
    interdeps = rundescriber.interdeps
    output, dependencies, inferences = interdeps.all_parameters_in_tree_by_group(
        interdeps._id_to_paramspec[output_param],
    )
    if output.name != output_param:
        raise ValueError("The output parameter must be first in its parameter tree.")
    specs = (output, *dependencies, *inferences)
    names = tuple(spec.name for spec in specs)
    # Select numeric cells as expressions to bypass QCoDeS' declared-type
    # converter, which parses even SQLite INTEGER values through float.
    columns = ", ".join(
        f"+result.{quote_identifier(spec.name)} AS {quote_identifier(spec.name)}"
        if spec.type == "numeric" else f"result.{quote_identifier(spec.name)}"
        for spec in specs
    )
    offset = max(start - 1, 0) if start is not None else 0
    limit = max(end - offset, 0) if end is not None else -1
    # QCoDeS's tree query leaves the output name bare in its non-NULL filter.
    # A valid measurement name such as 'order' needs quoting there as well.
    sql = (
        f"SELECT {columns} FROM {quote_identifier(table_name)} AS result "
        f"WHERE result.{quote_identifier(output.name)} IS NOT NULL "
        "ORDER BY result.id LIMIT ? OFFSET ?"
    )
    with closing(conn.cursor()) as cursor:
        cursor.execute(sql, (limit, offset))
        records = many_many(cursor, *names)
    check_cancelled()

    # Scalar text and one-element arrays can expand far beyond their stored
    # size. Check the complete projected tree before QCoDeS allocates any of
    # those broadcasts, including retained cache data and planned padding.
    exact_columns, scalar_numeric = _numeric_storage(records, specs, check_cancelled)
    if max_decode_bytes is not None or exact_columns:
        projected = records
        if not scalar_numeric:
            projected = []
            for record in records:
                check_cancelled()
                projected.append(_project_record_expansion(record, specs, check_cancelled, exact_columns))
        _check_materialization_budget(
            projected, specs, rundescriber, output_param, existing_data, written_count,
            max_decode_bytes, check_cancelled, scalar_numeric=scalar_numeric,
        )
        if exact_columns:
            # QCoDeS expands scalars through float64. These views already
            # implement its broadcast rules without rounding integer cells.
            records = projected
        del projected

    if scalar_numeric:
        return _numeric_columns(records, names, check_cancelled), len(records)

    # Expand within each acquisition record, never across record boundaries.
    if not exact_columns:
        for index, record in enumerate(records):
            check_cancelled()
            records[index] = _expand_record(record, specs, check_cancelled)

    data = {}
    for index, spec in enumerate(specs):
        check_cancelled()
        values = [record[index] for record in records]
        dtype = _NUMERIC_DTYPE if spec.type == "numeric" and spec.name not in exact_columns else None
        data[spec.name] = _record_column(
            values, dtype, check_cancelled, preserve_integers=preserve_integers,
        )
    check_cancelled()
    return data, len(records)


def parameter_data_for_export(dataset, parameter_name, *, check_cancelled=_check_noop):
    """Read DB-backed trees locally; in-memory datasets provide their own data."""
    if isinstance(dataset, DataSet):
        data, _ = get_parameter_data_for_one_paramtree(
            dataset.conn, dataset.table_name, dataset.description, parameter_name,
            preserve_integers=True, check_cancelled=check_cancelled,
        )
        return data
    return dataset.get_parameter_data(parameter_name).get(parameter_name, {})


def flatten_record_columns(data, check_cancelled=_check_noop):
    """Flatten aligned record cells before inserting into a planned scan shape."""
    empty_records = set()
    for index, record in enumerate(zip(*data.values(), strict=True)):
        check_cancelled()
        sizes = [np.size(value) for value in record]
        # Decoded trees are output-first. A zero-sample output may retain
        # singleton setpoints; they cannot contribute an acquired cache slot.
        # Keep empty slices below so their dtypes still take part in promotion.
        if sizes[0] == 0 and all(size in (0, 1) for size in sizes):
            empty_records.add(index)
        elif len(set(sizes)) > 1:
            raise ValueError("Setpoint and measurement shapes do not match.")
    flattened = {}
    for name, column in data.items():
        check_cancelled()
        if column.dtype.kind != "O" and not empty_records:
            flattened[name] = column.reshape(-1)
            continue
        parts = []
        for index, record in enumerate(column):
            check_cancelled()
            samples = np.asarray(record).ravel()
            parts.append(samples[:0] if index in empty_records else samples)
        flattened[name] = concatenate_record_samples(parts)
    check_cancelled()
    return flattened
