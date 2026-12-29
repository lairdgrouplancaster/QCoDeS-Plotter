"""Plot data captured through the application's trusted broker.

Only a run's result table is staged, never database pages or unrelated runs.
The private spool lets the existing precision-preserving QCoDeS decoder and
bounded heatmap aggregator operate on one immutable acquisition prefix. No
source transaction survives a page, a BLOB chunk, or time spent processing it.
"""

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any, cast

from qcodes.dataset.data_set_cache import DataSetCacheWithDBBackend
from qcodes.dataset.descriptions.versioning.converters import new_to_old
from qcodes.dataset.descriptions.versioning.serialization import from_json_to_current
from qcodes.dataset.sqlite.connection import AtomicConnection

from qplot.datahandling._sqlite_identifiers import quote_identifier_text as identifier

from .readonly import SEPARATE_RAW_DATA_STORAGE_MESSAGE
from .trusted_live import TrustedLiveQueryError, TrustedQuery

PAGE_ROWS = 8192
BLOB_CHUNK_BYTES = 256 * 1024
INLINE_COMPLEX_BYTES = 256
RECORD_PROGRESS_UNITS = 1_000_000
MAX_PARAMETERS = 256
PLOT_CELL_BYTES = 128


class PlotMetadataUnavailableError(TrustedLiveQueryError):
    """Run creation/start has not yet published a usable plot description.

    This is an operation-local data condition, not a fatal reader failure.
    The broker session must remain usable for other runs and later attempts.
    """


def _report_array_progress(executor, phase, row_id, watermark, copied_bytes, record_bytes):
    # Byte progress advances within this record's share of the captured range,
    # instead of repeatedly resetting the bar to 0% for each stored array.
    completed_units = (row_id - 1) * RECORD_PROGRESS_UNITS
    if record_bytes:
        completed_units += copied_bytes * RECORD_PROGRESS_UNITS // record_bytes
    executor.report_progress(phase, completed_units, watermark * RECORD_PROGRESS_UNITS)


class TrustedPlotDataset:
    """Connection-free run description and viewer-owned QCoDeS cache."""

    def __init__(self, service, row):
        (self.run_id, self.guid, self.table_name, description,
         completed, self.name, self.exp_name, self.sample_name,
         self.captured_run_id, self.parameters) = row
        self.service = service
        self.path_to_db = service.database_instance.logical_path
        self.description_json = description
        if not description:
            raise PlotMetadataUnavailableError("The run description is not available yet.")
        try:
            self.description = from_json_to_current(description)
            self._parameters = list(new_to_old(self.description.interdeps).paramspecs)
        except (ValueError, TypeError, KeyError) as error:
            raise PlotMetadataUnavailableError("The run description is not usable yet.") from error
        if not self._parameters:
            raise PlotMetadataUnavailableError("The run has no plot parameters yet.")
        if len(self._parameters) > MAX_PARAMETERS:
            raise TrustedLiveQueryError("Plot parameter count exceeds the supported bound.")
        self._completed = bool(completed)
        self.number_of_results = 0
        # Only qPlot's cache accessors are used; no DataSet database methods.
        self.cache = DataSetCacheWithDBBackend(cast(Any, self))
        self.cache.prepare()

    @property
    def completed(self):
        return self._completed

    @property
    def running(self):
        return not self._completed

    @property
    def paramspecs(self):
        return {parameter.name: parameter for parameter in self._parameters}

    def get_parameters(self):
        return list(self._parameters)


def plot_dataset(executor, service, guid):
    columns = executor.query("SELECT * FROM runs WHERE 0").columns
    if "raw_data_db_path" in columns:
        storage = executor.query(
            "SELECT raw_data_db_path IS NOT NULL FROM runs WHERE guid=? LIMIT 1",
            (guid,),
        ).rows
        if storage and storage[0][0]:
            raise TrustedLiveQueryError(SEPARATE_RAW_DATA_STORAGE_MESSAGE)
    rows = executor.query(
        "SELECT r.run_id, r.guid, r.result_table_name, r.run_description, "
        "r.is_completed, r.name, e.name, e.sample_name, r.captured_run_id, r.parameters "
        "FROM runs r JOIN experiments e ON r.exp_id=e.exp_id "
        "WHERE r.guid=? LIMIT 2", (guid,),
    ).rows
    if len(rows) != 1:
        raise TrustedLiveQueryError("The requested plot GUID does not identify one run.")
    return TrustedPlotDataset(service, rows[0])


class PlotPrefix:
    """Owned private storage, shared only after its writer has closed."""

    def __init__(self):
        self.directory = tempfile.TemporaryDirectory(prefix="qplot-plot-")
        self.path = Path(self.directory.name) / "results.db"
        self.row_count = 0
        self.decode_bytes = 0
        self.watermark = 0
        self.disk_bytes = 0

    def connect(self, *, decode_arrays=False, cancelled=lambda: False):
        if decode_arrays:
            from qcodes.dataset.sqlite import database as qcodes_database

            from .readonly import _register_qcodes_sqlite_types

            _register_qcodes_sqlite_types(qcodes_database)
        conn = sqlite3.connect(
            self.path.as_uri() + "?mode=ro&immutable=1", uri=True,
            factory=AtomicConnection,
            detect_types=sqlite3.PARSE_DECLTYPES if decode_arrays else 0,
        )
        conn.execute("PRAGMA query_only=ON")
        conn.set_progress_handler(lambda: int(cancelled()), 1000)
        return conn


def _page_projection(names, specs):
    # QCoDeS stores even a scalar complex reading as a one-element NPY BLOB.
    # Include small ones in the page, budgeting for every column in every
    # row to be populated. Arrays and larger BLOBs still travel in chunks.
    page_size = min(PAGE_ROWS, max(1, 65536 // (2 * len(names))))
    complex_columns = sum(spec.type == "complex" for spec in specs)
    inline_per_row = complex_columns * INLINE_COMPLEX_BYTES
    if 0 < inline_per_row <= BLOB_CHUNK_BYTES:
        page_size = min(page_size, BLOB_CHUNK_BYTES // inline_per_row)
    columns = []
    for index, (name, spec) in enumerate(zip(names, specs, strict=True)):
        chunked = f"typeof({name})='blob'"
        if spec.type == "complex" and inline_per_row <= BLOB_CHUNK_BYTES:
            chunked += f" AND length({name})>{INLINE_COMPLEX_BYTES}"
        # Keep the broker's result names short even for long parameters.
        columns.append(
            f"CASE WHEN {chunked} THEN NULL ELSE {name} END AS v{index}, "
            f"CASE WHEN {chunked} THEN length({name}) END AS n{index}"
        )
    return ", ".join(columns), page_size


def _numeric_projection(names, specs) -> str | None:
    """Transfer only scalar cells, without a redundant BLOB length per field.

    Numeric affinity permits text and BLOBs. An empty BLOB cannot be confused
    with a number or NULL, so it can request the general projection without
    materialising an unexpected payload in the helper.
    """
    if not all(spec.type == "numeric" for spec in specs):
        return None
    return ", ".join(
        f"CASE WHEN typeof({name}) IN ('blob','text') THEN X'' ELSE {name} END AS v{index}"
        for index, name in enumerate(names)
    )


def _write_general_page(target, prefix, executor, dataset, specs, rows):
    """Write mixed storage, yielding between BLOB chunks as in the source reader."""
    table = identifier(dataset.table_name)
    watermark = prefix.watermark
    for row in rows:
        executor.check_cancelled()
        row_id = row[0]
        expressions = ["?"]
        bindings = [row_id]
        for index in range(len(specs)):
            value, size = row[1 + 2 * index:3 + 2 * index]
            expressions.append("?" if size is None else "zeroblob(?)")
            bindings.append(value if size is None else size)
            prefix.decode_bytes += PLOT_CELL_BYTES + (size or 0)
            if isinstance(value, bytes):
                prefix.decode_bytes += len(value)
            elif isinstance(value, str):
                prefix.decode_bytes += 4 * len(value)
        target.execute(
            f"INSERT INTO {table} VALUES ({','.join(expressions)})", bindings,
        )
        record_bytes = sum(row[2 + 2 * index] or 0 for index in range(len(specs)))
        copied_bytes = 0

        for index in range(len(specs)):
            size = row[2 + 2 * index]
            if size is None:
                continue
            with target.blobopen(dataset.table_name, specs[index].name, row_id) as blob:
                array_phase = f"Reading array {specs[index].name} (record {prefix.row_count + 1:,})"
                _report_array_progress(
                    executor, array_phase, row_id, watermark, copied_bytes, record_bytes,
                )
                for offset in range(0, size, BLOB_CHUNK_BYTES):
                    chunk = executor.query(
                        "SELECT qplot_read_blob(?, ?, ?, ?, ?)",
                        (dataset.table_name, specs[index].name, row_id,
                         offset, min(BLOB_CHUNK_BYTES, size - offset)),
                    ).rows
                    if len(chunk) != 1 or len(chunk[0][0]) != min(BLOB_CHUNK_BYTES, size - offset):
                        raise TrustedLiveQueryError("A captured array record changed.")
                    blob.write(chunk[0][0])
                    copied_bytes += len(chunk[0][0])
                    _report_array_progress(
                        executor, array_phase, row_id, watermark, copied_bytes, record_bytes,
                    )
                    yield
        prefix.row_count += 1


def plot_cache_key(dataset: TrustedPlotDataset, heatmap_plan=None) -> tuple:
    """Identify a possible hit. The source transaction decides whether it is valid."""
    return dataset.run_id, dataset.guid, dataset.table_name, dataset.description_json, heatmap_plan


def plot_prefix(executor, dataset, heatmap_plan=None):
    """Capture a run in resumable steps, returning its immutable private spool.

    Yields occur with no source transaction open, after each numeric page or
    array chunk. Only the broker dispatcher may advance or close this iterator.
    """
    table = identifier(dataset.table_name)
    executor.report_progress("Checking plot data")
    metadata, extent = executor.query_batch((
        TrustedQuery(
            "SELECT guid, result_table_name, run_description, is_completed "
            "FROM runs WHERE run_id=?", (dataset.run_id,),
        ),
        TrustedQuery(f"SELECT MAX(id) FROM {table}"),
    ))
    expected = (dataset.guid, dataset.table_name, dataset.description_json)
    if len(metadata.rows) != 1 or metadata.rows[0][:3] != expected:
        raise TrustedLiveQueryError("The plot run identity changed.")
    completed = bool(metadata.rows[0][3])
    watermark = extent.rows[0][0] or 0
    cache_key = plot_cache_key(dataset, heatmap_plan)
    retained = dataset.service._plot_prefix_cache.get(cache_key)
    if retained is not None:
        if completed and retained.watermark == watermark:
            return retained
        # A preview can admit the first step of a potential cache hit.
        # On a stale entry give control back before any capture work.
        yield
        executor.check_cancelled()
    specs = dataset.get_parameters()
    names = [identifier(spec.name) for spec in specs]
    if any(spec.type not in {"numeric", "array", "complex", "text"} for spec in specs):
        raise ValueError("Unsupported plot storage type.")
    if heatmap_plan is not None and watermark > heatmap_plan.full_limit:
        plan = heatmap_plan
        if any(dataset.paramspecs[name].type != "numeric" for name in (plan.x, plan.y, plan.z)):
            raise ValueError("The numeric heatmap plan requires numeric parameters.")
        count = 0
        executor.report_progress("Checking plot size")
        for start in range(0, watermark, 65_536):
            count += executor.query(
                f"SELECT COUNT(*) FROM {table} WHERE id>? AND id<=? "
                f"AND {identifier(plan.z)} IS NOT NULL",
                (start, min(start + 65_536, watermark)),
            ).rows[0][0]
            yield
            if count > plan.full_limit:
                break
        if count > plan.full_limit:
            from .trusted_heatmap import PlotOperationLimitError, numeric_heatmap
            if plan.operations:
                raise PlotOperationLimitError(
                    "This heatmap exceeds max_full_heatmap_points. "
                    "Disable operations or increase max_full_heatmap_points.")
            heatmap = yield from numeric_heatmap(executor, dataset, plan, watermark, completed)
            final = executor.query(
                "SELECT guid, result_table_name, run_description FROM runs WHERE run_id=?",
                (dataset.run_id,),
            ).rows
            if final != (expected,):
                raise TrustedLiveQueryError("The plot run identity changed during capture.")
            heatmap.watermark = watermark
            # Object arrays report only pointer storage, excluding the
            # retained exact counters and Decimal values from this budget.
            if completed and not heatmap.grid.dtype.hasobject and heatmap.disk_bytes <= 512 * 1024 * 1024:
                _cache_prefix(dataset.service, cache_key, heatmap)
            return heatmap
    prefix = PlotPrefix()
    prefix.watermark = watermark
    executor.report_progress("Reading plot data", 0, watermark)
    # This is a newly created, private database. It contains no source metadata
    # besides the completion observation needed by the existing cache loader.
    try:
        with closing(sqlite3.connect(prefix.path)) as target, target:
            def interrupted():
                try:
                    executor.check_cancelled()
                    return 0
                except (InterruptedError, TimeoutError):
                    return 1
            target.set_progress_handler(interrupted, 1000)
            target.execute("PRAGMA cache_size=-2048")
            # Start with an empty private file, including schema creation in
            # the transaction. Numeric pages can spill to disk through the
            # bounded cache and commit together after the final identity read.
            # Each source query still ends its own transaction before yielding.
            target.execute("BEGIN")
            target.execute("CREATE TABLE runs(run_id INTEGER PRIMARY KEY, is_completed INTEGER)")
            target.execute("INSERT INTO runs VALUES (?, ?)", (dataset.run_id, completed))
            columns = ", ".join(f"{name} {spec.type}" for name, spec in zip(names, specs, strict=True))
            target.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, {columns})")
            values_sql, page_size = _page_projection(names, specs)
            numeric_sql = _numeric_projection(names, specs)
            insert = f"INSERT INTO {table} VALUES ({','.join(['?'] * (len(names) + 1))})"
            last_id = 0
            while last_id < watermark:
                rows = executor.query(
                    f"SELECT id, {numeric_sql or values_sql} FROM {table} "
                    "WHERE id>? AND id<=? ORDER BY id LIMIT ?",
                    (last_id, watermark, page_size),
                ).rows
                if not rows:
                    break
                if numeric_sql is not None:
                    executor.check_cancelled()
                    if any(b"" in row for row in rows):
                        # No row from this page has been staged. Retry from
                        # the same ID once and keep the general projection.
                        numeric_sql = None
                        yield
                        continue
                    target.executemany(insert, rows)
                    executor.check_cancelled()
                    prefix.decode_bytes += len(rows) * len(names) * PLOT_CELL_BYTES
                    prefix.row_count += len(rows)
                else:
                    yield from _write_general_page(target, prefix, executor, dataset, specs, rows)
                    # General pages may carry large BLOBs. Keep their flushes
                    # separate to bound the work deferred to finalisation.
                    target.commit()
                last_id = rows[-1][0]
                executor.report_progress("Reading plot data", last_id, watermark)
                if last_id < watermark:
                    yield
            executor.report_progress("Validating plot data")
            final = executor.query(
                "SELECT guid, result_table_name, run_description FROM runs WHERE run_id=?",
                (dataset.run_id,),
            ).rows
            if final != (expected,):
                raise TrustedLiveQueryError("The plot run identity changed during capture.")
            executor.check_cancelled()
        prefix.disk_bytes = prefix.path.stat().st_size
        executor.check_cancelled()
        if completed and prefix.disk_bytes <= 512 * 1024 * 1024:
            _cache_prefix(dataset.service, cache_key, prefix)
        return prefix
    except BaseException as error:
        prefix.directory.cleanup()
        # The private SQLite progress handler reports cancellation as a
        # generic interrupt. Restore the broker's operation-local exception
        # so a cancelled write cannot retire a healthy source reader.
        if (isinstance(error, sqlite3.OperationalError)
                and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT):
            executor.check_cancelled()
        raise


def _cache_prefix(service, key, prefix):
    cache = service._plot_prefix_cache
    cache.pop(key, None)
    while cache and (len(cache) >= 8 or
            sum(item.disk_bytes for item in cache.values()) + prefix.disk_bytes > 512 * 1024 * 1024):
        cache.pop(next(iter(cache)))
    cache[key] = prefix
