"""Read one bounded snapshot thumbnail at a time without importing Qt."""

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from typing import Any, Literal

import numpy as np

from qplot.tools import preview_gridding
from qplot.tools.preview_gridding import PreviewGrid
from qplot.tools.preview_raster import normalised_position

from . import snapshot_heatmap
from ._sqlite_identifiers import quote_identifier_text
from .dimensions import MAX_SUPPORTED_PLOT_DIMENSIONS
from .file_identity import DatabaseInstance
from .readonly import sqlite_read_only_connection

MAX_PREVIEW_DEPENDENCIES = 8_192
PREVIEW_ROWID_CHUNK = 900

Metadata = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class PreviewControl:
    """Share the worker's absolute deadline and cancellation signal with SQLite."""

    is_cancelled: Callable[[], bool] | None = None
    deadline: float | None = None

    def check(self) -> None:
        if self.is_cancelled is not None and self.is_cancelled():
            raise InterruptedError("Preview generation cancelled.")
        if self.deadline is not None and monotonic() >= self.deadline:
            raise TimeoutError("Preview generation deadline exceeded.")


@dataclass(frozen=True, slots=True)
class _Measurement:
    parameter: str
    axes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Line(_Measurement):
    x: np.ndarray
    y: np.ndarray


@dataclass(frozen=True, slots=True)
class Heatmap(_Measurement):
    cells: PreviewGrid | None
    spatial_mean: bool


@dataclass(frozen=True, slots=True)
class ArrayImage(_Measurement):
    rgba: bytes
    complex_mode: str | None


@dataclass(frozen=True, slots=True)
class Unavailable(_Measurement):
    is_complex: bool | None = None


SnapshotPreview = Line | Heatmap | ArrayImage | Unavailable


def read_snapshot_previews(
    database: DatabaseInstance, metadata: Metadata, size: int, *,
    consume: Callable[[SnapshotPreview], None], control: PreviewControl = PreviewControl(),
    connection_callback: Callable[[sqlite3.Connection | None], None] | None = None,
    complex_modes: tuple[str, str] = ("magnitude", "magnitude"),
) -> None:
    """Keep the cursor scoped to one protected snapshot and reduce each result before the next."""
    control.check()
    table_name = metadata.get("result_table_name")
    dependencies = _dependencies_from_metadata(metadata)
    if not table_name or not dependencies:
        return
    options: dict[str, Any] = {"timeout": 10, "expected_database_identity": database.identity}
    if control.is_cancelled is not None:
        options["cancelled_callback"] = control.is_cancelled
    if control.deadline is not None:
        options["deadline"] = control.deadline
    # The protected opener installs its progress handler during snapshot
    # acquisition. Retain it for every query, including exact replay.
    with closing(sqlite_read_only_connection(database.logical_path, **options)) as connection:
        try:
            if connection_callback is not None:
                connection_callback(connection)
            control.check()
            with closing(connection.cursor()) as cursor:
                types = column_types(cursor, table_name)
                if not metadata.get("run_description"):
                    # A compact run's sweep union can mix distinct layouts.
                    dependencies = _dependencies_from_result_layout(cursor, table_name)
                for parameter, axes in dependencies.items():
                    control.check()
                    result = read_parameter(
                        cursor, table_name, metadata, parameter, axes, size,
                        types=types, complex_modes=complex_modes, check_cancelled=control.check,
                    )
                    if result is not None:
                        control.check()
                        consume(result)
                        del result
                control.check()
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                control.check()
            raise
        finally:
            if connection_callback is not None:
                connection_callback(None)
    control.check()


def column_types(cursor: sqlite3.Cursor, table_name: str) -> dict[str, str]:
    """Resolve available parameters and native QCoDeS types in one read."""
    cursor.execute(f"PRAGMA table_info({quote_identifier_text(table_name)})")
    return {row[1]: str(row[2]).lower() for row in cursor.fetchall()}


def read_parameter(
    cursor: sqlite3.Cursor, table_name: str, metadata: Metadata, parameter: str,
    axes: Sequence[str], size: int, *, types: Mapping[str, str],
    complex_modes: tuple[str, str] = ("magnitude", "magnitude"),
    check_cancelled: Callable[[], None] = lambda: None,
) -> SnapshotPreview | None:
    """Read a declared measurement using its own available setpoints."""
    if parameter not in types:
        return None
    declared = tuple(str(axis) for axis in axes)
    if len(declared) > MAX_SUPPORTED_PLOT_DIMENSIONS:
        return Unavailable(parameter, declared)
    located = tuple(axis for axis in declared if axis in types)
    if not located:
        return None
    if len(located) in (1, 2) and any(types.get(name) in ("complex", "array") for name in (*located, parameter)):
        return _preview_complex_or_array(
            cursor, table_name, parameter, located, types, size, complex_modes[len(located) - 1], check_cancelled,
            grid_shape=_preview_grid_shape(metadata, parameter),
        )
    if len(located) == 1:
        columns = (located[0], parameter)
        x, y = sample_columns(cursor, table_name, columns, metadata, eligible_columns=columns)
        return Line(parameter, located, x, y)

    y_axis, x_axis = located[:2]
    # QCoDeS leaves this output NULL on rows belonging to sibling outputs.
    # Recorded non-finite signals still locate cells and determine direction.
    shared_table = bool(set(types).difference(("id", parameter, *declared)))
    shape = _preview_grid_shape(metadata, parameter)
    if _preview_requires_spatial_aggregation(cursor, table_name, metadata, shape):
        aggregate = snapshot_heatmap.spatial_preview(
            cursor, table_name, parameter, x_axis=x_axis, y_axis=y_axis,
            grid_shape=shape, size=size, check_cancelled=check_cancelled, require_signal=shared_table,
        )
        if aggregate is not None:
            return Heatmap(parameter, located[:2], aggregate, spatial_mean=True)

    x, y, z = sample_columns(
        cursor, table_name, (x_axis, y_axis, parameter), metadata,
        max_rows=preview_gridding.row_limit(shape), sampling="stratified",
        eligible_columns=(parameter,) if shared_table else None,
    )
    check_cancelled()
    cells = preview_gridding.sampled_grid(x, y, z, size=size, grid_shape=shape, check_cancelled=check_cancelled)
    return Heatmap(parameter, located[:2], cells, spatial_mean=False)


def _dependencies_from_result_layout(cursor, table_name):
    rows = cursor.execute(
        "SELECT measured.parameter, axis.parameter "
        "FROM dependencies AS dependency "
        "JOIN layouts AS measured ON measured.layout_id = dependency.dependent "
        "JOIN layouts AS axis ON axis.layout_id = dependency.independent "
        "JOIN runs ON runs.run_id = measured.run_id "
        "WHERE runs.result_table_name = ? "
        "ORDER BY measured.layout_id, dependency.axis_num LIMIT ?",
        (table_name, MAX_PREVIEW_DEPENDENCIES + 1),
    ).fetchall()
    if len(rows) > MAX_PREVIEW_DEPENDENCIES:
        raise ValueError("The measurement dependencies exceed the preview limit.")
    dependencies: dict[str, list[str]] = {}
    for parameter, axis in rows:
        dependencies.setdefault(parameter, []).append(axis)
    return dependencies


def _preview_complex_or_array(cursor, table_name, parameter, axes, column_types,
                              size, mode, check, *, grid_shape):
    from qplot.datahandling._trusted_preview_raster import _UnsupportedNumericData
    from qplot.datahandling.trusted_array_preview import render_array_samples
    from qplot.datahandling.trusted_query_types import TRUSTED_DERIVED_MAX_ARRAY_BYTES

    # Bound transferred NPY bytes before decoding. Native complex scalars and
    # array records have different useful row budgets; neither uses SQL AVG.
    columns = (*axes, parameter)
    row_limit = 8 if any(column_types.get(name) == "array" for name in columns) else 1_024
    blob_limit = TRUSTED_DERIVED_MAX_ARRAY_BYTES // (len(columns) * row_limit)
    selected = ", ".join(
        f"CASE WHEN typeof({quoted}) IN ('integer', 'real') OR "
        f"(typeof({quoted})='blob' AND length({quoted}) <= {blob_limit}) "
        f"THEN {quoted} ELSE NULL END AS {quoted}"
        for quoted in map(quote_identifier_text, columns)
    )
    check()
    # Only a missing signal excludes the row. A missing X breaks the trace.
    eligible = (parameter,) if len(axes) == 1 else columns
    rows, complete = _select_eligible_rows(cursor, quote_identifier_text(table_name), selected, eligible, row_limit)
    check()
    try:
        rgba, _, complex_mode = render_array_samples(
            columns, rows, axes, parameter, size, size, check, complex_mode=mode,
            grid_shape=grid_shape if complete else None,
        )
    except _UnsupportedNumericData:
        return Unavailable(parameter, axes, is_complex=column_types.get(parameter) == "complex")
    return ArrayImage(parameter, axes, bytes(rgba), complex_mode)


def _preview_requires_spatial_aggregation(
        cursor,
        table_name,
        metadata,
        grid_shape,
        ):
    shape = preview_gridding.normalise_grid_shape(grid_shape)
    if shape is not None and shape[0] * shape[1] > preview_gridding.MAX_PREVIEW_GRID_CELLS:
        return True

    row_limit = preview_gridding.row_limit(shape)
    if _metadata_result_count(metadata) > row_limit:
        return True

    rowid_span = snapshot_heatmap.rowid_span(cursor, table_name)
    if rowid_span is not None:
        first_rowid, last_rowid = rowid_span
        return last_rowid - first_rowid + 1 > row_limit

    table = quote_identifier_text(table_name)
    cursor.execute(f"SELECT COUNT(*) FROM {table}")
    row = cursor.fetchone()
    return bool(row and row[0] and int(row[0]) > row_limit)


def _preview_grid_shape(metadata, parameter):
    run_description = _json_dict(metadata.get("run_description"))
    shapes = run_description.get("shapes")
    if isinstance(shapes, dict):
        shape = shapes.get(parameter)
        normalised = preview_gridding.normalise_grid_shape(shape)
        if normalised is not None:
            return normalised

    for key in ("setpoint_shape", "point_shape"):
        normalised = preview_gridding.normalise_grid_shape(metadata.get(key))
        if normalised is not None:
            return normalised

    return None


def sample_columns(
    cursor: sqlite3.Cursor, table_name: str, columns: Sequence[str], metadata: Metadata, *,
    max_rows: int | None = None, sampling: Literal["stride", "stratified"] = "stride",
    eligible_columns: Sequence[str] | None = None,
) -> list[np.ndarray]:
    """Sample records in id order while preserving small steps on large counters."""
    max_rows = int(max_rows or preview_gridding.MAX_PREVIEW_ROWS)
    count = _metadata_result_count(metadata)

    selected_columns = ", ".join(quote_identifier_text(column) for column in columns)
    table = quote_identifier_text(table_name)
    if eligible_columns:
        rows, _ = _select_eligible_rows(
            cursor,
            table,
            selected_columns,
            eligible_columns,
            max_rows,
            )
        return _rows_to_float_arrays(rows, len(columns))

    rowid_span = snapshot_heatmap.rowid_span(cursor, table_name)
    if rowid_span is None:
        cursor.execute(
            f"SELECT {selected_columns} FROM {table} LIMIT ?",
            (max_rows, )
            )
    else:
        first_rowid, last_rowid = rowid_span
        span = max(0, last_rowid - first_rowid + 1)
        # QCoDeS reserves id as its primary key. A measurement may itself
        # be named rowid, shadowing SQLite's implicit record identifier.
        if span <= max_rows:
            cursor.execute(f"SELECT {selected_columns} FROM {table} ORDER BY id LIMIT ?", (max_rows,))
        elif sampling == "stratified":
            rows = _select_stratified_rows(
                cursor,
                table,
                selected_columns,
                first_rowid,
                last_rowid,
                max_rows,
                )
            return _rows_to_float_arrays(rows, len(columns))
        else:
            step_source = max(count, span)
            step = max(1, (step_source + max_rows - 1) // max_rows)
            cursor.execute(
                f"""
                WITH RECURSIVE sample(rowid) AS (
                    VALUES(?)
                    UNION ALL
                    SELECT rowid + ? FROM sample WHERE rowid + ? <= ?
                )
                SELECT {selected_columns}
                FROM {table}
                WHERE id IN (SELECT rowid FROM sample)
                ORDER BY id
                LIMIT ?
                """,
                (first_rowid, step, step, last_rowid, max_rows),
                )

    rows = cursor.fetchall()
    if not rows:
        return [np.array([], dtype=float) for _ in columns]

    return _rows_to_float_arrays(rows, len(columns))


def _select_eligible_rows(
        cursor,
        table,
        selected_columns,
        eligible_columns,
        max_rows,
        ):
    predicate = " AND ".join(
        f"{quote_identifier_text(column)} IS NOT NULL"
        for column in dict.fromkeys(eligible_columns)
        )
    cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE {predicate}")
    eligible_count = int(cursor.fetchone()[0] or 0)
    if eligible_count <= max_rows:
        cursor.execute(
            f"SELECT {selected_columns} FROM {table} "
            f"WHERE {predicate} ORDER BY id LIMIT ?", (max_rows,),
            )
        return cursor.fetchall(), True

    step = max(1, (eligible_count + max_rows - 1) // max_rows)
    cursor.execute(
        f"""
        WITH eligible AS (
            SELECT {selected_columns},
                   ROW_NUMBER() OVER (ORDER BY id) AS id
            FROM {table}
            WHERE {predicate}
        )
        SELECT {selected_columns}
        FROM eligible
        WHERE (id - 1) % ? = 0
        ORDER BY id
        LIMIT ?
        """,
        (step, max_rows),
        )
    return cursor.fetchall(), False


def _select_stratified_rows(
        cursor,
        table,
        selected_columns,
        first_rowid,
        last_rowid,
        max_rows,
        ):
    rowids = _sample_rowids(first_rowid, last_rowid, max_rows)
    rows = []
    for start in range(0, len(rowids), PREVIEW_ROWID_CHUNK):
        chunk = [int(value) for value in rowids[start:start + PREVIEW_ROWID_CHUNK]]
        placeholders = ", ".join("?" for _ in chunk)
        cursor.execute(
            (
                f"SELECT {selected_columns} FROM {table} "
                f"WHERE id IN ({placeholders}) ORDER BY id"
                ),
            chunk,
            )
        rows.extend(cursor.fetchall())

    return rows


def _sample_rowids(first_rowid, last_rowid, max_rows):
    span = max(0, last_rowid - first_rowid + 1)
    count = min(max_rows, span)
    if count <= 0:
        return np.array([], dtype=np.int64)

    starts = (np.arange(count, dtype=np.int64) * span) // count
    ends = ((np.arange(1, count + 1, dtype=np.int64) * span) // count) - 1
    widths = np.maximum(ends - starts + 1, 1)
    jitter = (
        np.arange(count, dtype=np.int64) * 1_103_515_245 + 12_345
        ) % widths
    rowids = first_rowid + starts + jitter
    rowids[0] = first_rowid
    rowids[-1] = last_rowid
    return np.unique(rowids)


def _metadata_result_count(metadata):
    count = metadata.get("result_count")
    try:
        return int(count)
    except (TypeError, ValueError):
        return 0


def _rows_to_float_arrays(rows, column_count):
    columns = []
    for index in range(column_count):
        values: list[int | float] = []
        wide_integer = False
        for row in rows:
            value = row[index]
            if isinstance(value, int):
                wide_integer |= abs(value) > 2**53
                values.append(value)
                continue
            try:
                values.append(float(value))
            except (TypeError, ValueError):
                values.append(np.nan)
        if wide_integer:
            # Normalise sampled SQLite integers before converting to Qt's
            # floating coordinates. Adjacent counter values can otherwise
            # become indistinguishable on either axis or the colour scale.
            # A sibling output can share the axis but use a different range.
            # Only rows carrying this output contribute to its scale.
            finite = [value for value, row in zip(values, rows, strict=True)
                      if row[-1] is not None and isfinite(value)]
            if finite:
                low, high = min(finite), max(finite)
                values = [
                    normalised_position(value, low, high)
                    if row[-1] is not None and isfinite(value) else np.nan
                    for value, row in zip(values, rows, strict=True)
                ]
        columns.append(np.asarray(values, dtype=float))
    return columns


def preview_placeholder_dimensions(metadata):
    """Use known per-measurement dependencies, never guess from global axes."""
    dimensions = metadata.get("preview_dimensions")
    if isinstance(dimensions, (list, tuple)):
        return [value if type(value) is int and value > 0 else None for value in dimensions]
    if dimensions is None:
        dimensions = {}
        raw_description = metadata.get("run_description")
        description = (
            raw_description if isinstance(raw_description, dict)
            else _json_dict(raw_description)
        )
        interdependencies = description.get("interdependencies_", {})
        dependencies = (
            interdependencies.get("dependencies", {})
            if isinstance(interdependencies, dict) else {}
        )
        if not dependencies:
            dependencies = _legacy_dependencies(description)
        if isinstance(dependencies, dict):
            dimensions = {
                name: len(axes) for name, axes in dependencies.items()
                if isinstance(axes, (list, tuple))
            }
    return [dimensions.get(name) for name in metadata.get("measure_parameters") or []]


def _dependencies_from_metadata(metadata):
    run_description = _json_dict(metadata.get("run_description"))
    dependencies = (
        run_description
        .get("interdependencies_", {})
        .get("dependencies", {})
        )
    if not dependencies:
        dependencies = _legacy_dependencies(run_description)

    normalised = {}
    for parameter, axes in dependencies.items():
        parameter = _parameter_name(parameter)
        if axes is None:
            axes = []
        elif isinstance(axes, (str, dict)):
            axes = [axes]
        axes = [_parameter_name(axis) for axis in axes]
        axes = [axis for axis in axes if axis]
        if parameter and axes:
            normalised[parameter] = axes

    if normalised:
        return normalised

    measure_parameters = metadata.get("measure_parameters") or []
    sweep_parameters = metadata.get("sweep_parameters") or []
    return {
        parameter: list(sweep_parameters)
        for parameter in measure_parameters
        if sweep_parameters
        }


def _legacy_dependencies(run_description):
    out = {}
    paramspecs = run_description.get("interdependencies", {}).get("paramspecs", [])
    for paramspec in paramspecs:
        if not isinstance(paramspec, dict):
            continue
        name = paramspec.get("name")
        depends_on = paramspec.get("depends_on") or []
        if name and depends_on:
            out[name] = depends_on
    return out


def _parameter_name(value):
    if isinstance(value, dict):
        return value.get("name", "")
    return str(value)


def _json_dict(value):
    if not value:
        return {}

    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}

    return decoded if isinstance(decoded, dict) else {}
