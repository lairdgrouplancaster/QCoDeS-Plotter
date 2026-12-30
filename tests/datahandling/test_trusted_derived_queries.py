from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from qplot.datahandling.file_identity import DatabaseInstance, database_instance
from qplot.datahandling.trusted_live import (
    TrustedLiveQueryError,
    TrustedQuery,
    TrustedQueryResult,
)
from qplot.datahandling.trusted_live_queries import (
    TrustedMetadataQueryAdapter,
    quote_sqlite_identifier,
)
from qplot.datahandling.trusted_query_types import (
    TRUSTED_DERIVED_MAX_SAMPLE_ROWS,
    Trusted2DGridLayout,
    TrustedMetadataQueryError,
    TrustedSourceRevisionNamespace,
    trusted_derived_source_revision,
)
from tests.support.datahandling.qcodes_measurement_layouts import (
    _load_basic_runs,
    _ReadOnlySqliteExecutor,
)
from tests.support.datahandling.trusted_plot import protected_state
from tests.support.workers.measurement_routes import write_records, write_scan


@pytest.mark.parametrize("large", [False, True])
def test_verification_reads_bounded_run_fields_once_per_page(tmp_path, large):
    path = tmp_path / "progress.db"
    run, guid = write_scan(path, [(y, x, x + y) for y in range(3) for x in range(2000)],
                           "scalar", live=False)
    if large:
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("UPDATE runs SET run_description=run_description || printf('%140000s','')")
    before = protected_state(path)
    with closing(_ReadOnlySqliteExecutor(path)) as executor:
        adapter = TrustedMetadataQueryAdapter(executor, path)
        _load_basic_runs(adapter)
        namespace = TrustedSourceRevisionNamespace.create()
        for pending in (True, False):
            start = len(executor.queries)
            observation = adapter.derived_source_observation(
                run, database_instance=database_instance(path), namespace=namespace,
            )
            assert observation.progressive_layout_pending == pending
            assert bool(observation.sample_rows) == (not pending)
            assert observation.run_guid == guid
            assert "run_description" not in dict(observation.run_fields)
            # One run-field projection and a separate identity check with
            # the watermark. Oversized fields retain the guarded preflight.
            statements = [q.sql for q in executor.queries[start:]
                          if 'FROM "runs"' in q.sql and '"run_description"' in q.sql]
            assert any("AS sql_bytes" in q.sql for q in executor.queries[start:])
            # Only the initial watermark can share a transaction with the
            # fields. The last one still fences the schema and samples.
            assert any("AS result_watermark" in q.sql for q in executor.queries[start:])
            separate = [q for q in executor.queries[start:] if "AS result_count" in q.sql]
            assert len(separate) == int(large or pending)
            if large:
                assert any('AS "value_bytes"' in sql for sql in statements)
            else:
                assert len(statements) == 2
                assert ("MAX(" in statements[0]) == (not pending)
        assert dict(observation.run_fields)["read_setpoint_count"] == 6000
    assert protected_state(path) == before


@pytest.mark.parametrize("change", ["guid", "result_table_name", "raw_data_db_path"])
def test_warm_verification_rechecks_identity_and_storage_before_reading_results(tmp_path, change):
    path = tmp_path / "changed.db"
    run, _ = write_scan(path, [(y, x, x + y) for y in range(3) for x in range(2000)],
                        "scalar", live=False)
    with closing(sqlite3.connect(path)) as writer:
        if "raw_data_db_path" not in {row[1] for row in writer.execute("PRAGMA table_info(runs)")}:
            writer.execute("ALTER TABLE runs ADD COLUMN raw_data_db_path TEXT")
        if change == "result_table_name":
            # Another table with the same high ID cannot inherit a partial proof.
            writer.execute("CREATE TABLE replacement(id INTEGER PRIMARY KEY, slow, fast, signal)")
            writer.execute("INSERT INTO replacement VALUES(6000,0,0,1)")
            writer.commit()

        class ChangingExecutor(_ReadOnlySqliteExecutor):
            armed = False

            def query(self, sql, *args, **kwargs):
                if self.armed:
                    self.armed = False
                    with writer:
                        writer.execute(f"UPDATE runs SET {quote_sqlite_identifier(change)}='replacement'")
                return super().query(sql, *args, **kwargs)

        with closing(ChangingExecutor(path)) as executor:
            adapter = TrustedMetadataQueryAdapter(executor, path)
            _load_basic_runs(adapter)
            adapter.refresh_derived_metadata(run)
            start = len(executor.queries)
            executor.armed = True
            error = TrustedLiveQueryError if change == "raw_data_db_path" else TrustedMetadataQueryError
            with pytest.raises(error, match="identity changed|sqlite_per_dataset_db"):
                adapter.refresh_derived_metadata(run)
            assert len(executor.queries[start:]) == 1


@pytest.mark.parametrize("name", ['quote"inside', "genuine...", "long" * 180])
def test_warm_verification_uses_only_exact_result_identifiers(tmp_path, name):
    path = tmp_path / "identifier.db"
    run, _ = write_scan(path, [(y, x, x + y) for y in range(2) for x in range(3)],
                        "scalar", live=False)
    with closing(sqlite3.connect(path)) as writer, writer:
        old = writer.execute("SELECT result_table_name FROM runs").fetchone()[0]
        writer.execute(
            f"ALTER TABLE {quote_sqlite_identifier(old)} RENAME TO {quote_sqlite_identifier(name)}"
        )
        writer.execute("UPDATE runs SET result_table_name=?", (name,))
    before = protected_state(path)
    with closing(_ReadOnlySqliteExecutor(path)) as executor:
        adapter = TrustedMetadataQueryAdapter(executor, path)
        _load_basic_runs(adapter)
        adapter.refresh_derived_metadata(run)
        start = len(executor.queries)
        observation = adapter.derived_source_observation(
            run, database_instance=database_instance(path), namespace=TrustedSourceRevisionNamespace.create(),
        )
        assert observation.result_table_name == name
        assert observation.result_watermark == len(observation.sample_rows) == 6
        combined = any("AS initial_watermark" in q.sql for q in executor.queries[start:])
        assert combined == (name == 'quote"inside')
    assert protected_state(path) == before


def test_empty_verified_table_has_a_zero_watermark_without_an_extra_query(tmp_path):
    path = tmp_path / "empty.db"
    run, _ = write_records(path, [], "scalar", live=False)
    before = protected_state(path)
    with closing(_ReadOnlySqliteExecutor(path)) as executor:
        adapter = TrustedMetadataQueryAdapter(executor, path)
        _load_basic_runs(adapter)
        adapter.refresh_derived_metadata(run)
        start = len(executor.queries)
        observation = adapter.derived_source_observation(
            run, database_instance=database_instance(path), namespace=TrustedSourceRevisionNamespace.create(),
        )
        assert observation.result_watermark == 0 and not observation.sample_rows
        assert any("AS initial_watermark" in q.sql for q in executor.queries[start:])
        assert not any("AS result_count" in q.sql for q in executor.queries[start:])
    assert protected_state(path) == before


def test_nested_refresh_revalidates_schema_without_losing_the_run(tmp_path):
    path = tmp_path / "refresh.db"
    run, guid = write_scan(path, [(y, x, x + y) for y in range(2) for x in range(3)],
                           "scalar", live=True)

    class RefreshingExecutor(_ReadOnlySqliteExecutor):
        armed = False

        def query(self, sql, *args, **kwargs):
            if self.armed:
                self.armed = False
                # The broker can admit a refresh just before the submitted
                # statement runs. Only the schema cache has become invalid.
                adapter.refresh_new_runs()
            return super().query(sql, *args, **kwargs)

    with closing(RefreshingExecutor(path)) as executor:
        adapter = TrustedMetadataQueryAdapter(executor, path)
        _load_basic_runs(adapter)
        adapter.refresh_derived_metadata(run)
        with closing(sqlite3.connect(path)) as writer, writer:
            writer.execute("UPDATE runs SET name='renamed'")
        before = protected_state(path)
        start = len(executor.queries)
        executor.armed = True
        observation = adapter.derived_source_observation(
            run, database_instance=database_instance(path), namespace=TrustedSourceRevisionNamespace.create(),
        )
        assert observation.run_guid == guid
        assert observation.result_watermark == len(observation.sample_rows) == 6
        assert dict(observation.run_fields)["name"] == "renamed"
        queries = executor.queries[start:]
        assert any("AS initial_watermark" in q.sql for q in queries)
        assert any("AS result_count" in q.sql for q in queries)
        assert protected_state(path) == before


def test_unsampled_page_stays_pending_when_nested_read_finishes_verification(tmp_path):
    path = tmp_path / "nested.db"
    run, _ = write_scan(path, [(y, x, x + y) for y in range(3) for x in range(2000)],
                        "scalar", live=False)
    before = protected_state(path)

    class NestedExecutor(_ReadOnlySqliteExecutor):
        advanced = False

        def query_batch(self, queries, **kwargs):
            if not self.advanced and any("AS result_watermark" in query.sql for query in queries):
                self.advanced = True
                adapter.expensive_run(run)
            return super().query_batch(queries, **kwargs)

    with closing(NestedExecutor(path)) as executor:
        adapter = TrustedMetadataQueryAdapter(executor, path)
        _load_basic_runs(adapter)
        namespace = TrustedSourceRevisionNamespace.create()
        first = adapter.derived_source_observation(
            run, database_instance=database_instance(path), namespace=namespace,
        )
        assert executor.advanced
        assert first.progressive_layout_pending and not first.sample_rows
        final = adapter.derived_source_observation(
            run, database_instance=database_instance(path), namespace=namespace,
        )
        assert not final.progressive_layout_pending and final.sample_rows
        assert dict(final.run_fields)["read_setpoint_count"] == 6000
    assert protected_state(path) == before


@pytest.mark.parametrize("during_capture", [False, True])
def test_derived_capture_uses_grown_unplanned_shape_immediately(tmp_path, during_capture):
    path = tmp_path / "growing.db"
    run, _ = write_scan(path, [(y, x, x + y) for y in range(2) for x in range(3)],
                        "scalar", live=True)
    def append_row():
        with writer:
            writer.executemany(
                f'INSERT INTO {table} (slow,fast,signal) VALUES (2,?,?)',
                [(x, x + 2) for x in range(3)],
            )

    class AppendingExecutor(_ReadOnlySqliteExecutor):
        armed = False

        def query_batch(self, queries, **kwargs):
            if self.armed and any("AS result_watermark" in query.sql for query in queries):
                self.armed = False
                append_row()
            return super().query_batch(queries, **kwargs)

    with closing(sqlite3.connect(path)) as writer, closing(AppendingExecutor(path)) as executor:
        with writer:
            writer.execute("UPDATE runs SET is_completed=0, completed_timestamp=NULL")
        table = quote_sqlite_identifier(writer.execute("SELECT result_table_name FROM runs").fetchone()[0])
        adapter = TrustedMetadataQueryAdapter(executor, path)
        _load_basic_runs(adapter)
        namespace = TrustedSourceRevisionNamespace.create()
        for rows in (2, 3):
            if rows == 3:
                if during_capture:
                    executor.armed = True
                    growing = adapter.derived_source_observation(
                        run, database_instance=database_instance(path), namespace=namespace,
                    )
                    assert growing.result_watermark == 9
                    assert not growing.validated_2d_layouts
                    fields = dict(growing.run_fields)
                    assert fields["result_count"] == 9
                    assert fields["read_setpoint_count"] is None
                    assert fields["setpoint_shape"] is None
                    assert fields["setpoint_count"] is None
                    assert growing.planned_shape is None
                    assert not growing.setpoint_summaries
                    cached = adapter.cheap_run(run).as_dict()
                    assert cached["read_setpoint_count"] is None
                    assert cached["setpoint_shape"] is None
                else:
                    append_row()
            before = protected_state(path)
            observation = adapter.derived_source_observation(
                run, database_instance=database_instance(path), namespace=namespace,
            )
            assert protected_state(path) == before
            assert [layout.shape for layout in observation.validated_2d_layouts] == [(rows, 3)]
            assert observation.planned_shape is None
            assert observation.setpoint_summaries
            assert dict(observation.run_fields)["read_setpoint_count"] == rows * 3


def test_derived_capture_rechecks_split_storage_after_layout_queries(tmp_path):
    path = tmp_path / "split-change.db"
    run, _ = write_scan(path, [(y, x, x + y) for y in range(2) for x in range(3)],
                        "scalar", live=False)
    with closing(sqlite3.connect(path)) as writer:
        if "raw_data_db_path" not in {row[1] for row in writer.execute("PRAGMA table_info(runs)")}:
            writer.execute("ALTER TABLE runs ADD COLUMN raw_data_db_path TEXT")

        class SwitchingExecutor(_ReadOnlySqliteExecutor):
            def query_batch(self, queries, **kwargs):
                if any("AS result_watermark" in query.sql for query in queries):
                    with writer:
                        writer.execute("UPDATE runs SET raw_data_db_path='elsewhere.db'")
                return super().query_batch(queries, **kwargs)

        with closing(SwitchingExecutor(path)) as executor:
            adapter = TrustedMetadataQueryAdapter(executor, path)
            _load_basic_runs(adapter)
            with pytest.raises(TrustedLiveQueryError, match="sqlite_per_dataset_db"):
                adapter.derived_source_observation(
                    run, database_instance=database_instance(path), namespace=TrustedSourceRevisionNamespace.create(),
                )
    assert not (tmp_path / "elsewhere.db").exists()


def _description() -> str:
    return json.dumps(
        {
            "interdependencies_": {
                "parameters": {
                    "x": {"name": "x", "type": "numeric", "label": "X"},
                    "signal": {
                        "name": "signal",
                        "type": "numeric",
                        "label": "Signal",
                    },
                },
                "dependencies": {"signal": ["x"]},
                "inferences": {},
                "standalones": [],
            },
            "shapes": {"signal": [1000000000]},
        }
    )


class _Executor:
    incarnation = 7

    def __init__(self) -> None:
        self.batches: list[tuple[TrustedQuery, ...]] = []
        self.on_batch: Any = None

    def data_version(self, **_kwargs: Any) -> int:
        return 13

    def query(self, *_args: Any, **_kwargs: Any) -> TrustedQueryResult:
        raise AssertionError("Derived extraction must use one bounded query batch")

    def query_batch(
        self,
        queries: tuple[TrustedQuery, ...],
        **_kwargs: Any,
    ) -> tuple[TrustedQueryResult, ...]:
        self.batches.append(queries)
        if self.on_batch is not None:
            callback = self.on_batch
            self.on_batch = None
            callback()
        identity = TrustedQueryResult(
            ("run_id", "guid", "result_table_name", "parameters", "run_description"),
            ((1, "guid-1", "results", "x,signal", _description()),),
        )
        schema = TrustedQueryResult(("id", "x", "signal"), ())
        schema_sql = TrustedQueryResult(
            ("sql", "sql_bytes"),
            (
                (
                    'CREATE TABLE "results" ("id" INTEGER PRIMARY KEY, '
                    '"x" numeric, "signal" numeric)',
                    94,
                ),
            ),
        )
        watermark = TrustedQueryResult(("result_watermark",), ((1_000_000_000,),))
        windows = []
        for index, _query in enumerate(queries[4:]):
            row_id = (
                1_000_000_000
                if index == len(queries[4:]) - 1
                else min(1_000_000_000, index * 62_500_000 + 1)
            )
            windows.append(
                TrustedQueryResult(
                    ("id", "x", "signal"),
                    ((row_id, float(row_id), float(row_id * 2)),),
                )
            )
        return (identity, schema, schema_sql, watermark, *windows)


class _DerivedAdapter(TrustedMetadataQueryAdapter):
    """Keep fixed-query unit probes focused on the repeatable-read batch.

    Real integration tests exercise the actual cheap/expensive metadata plans.
    """

    def refresh_derived_metadata(self, run_id: int) -> None:
        pass


def test_derived_extraction_is_indexed_bounded_and_prefix_consistent(
    tmp_path: Path,
) -> None:
    executor = _Executor()
    adapter = _DerivedAdapter(executor, tmp_path / "large.db")
    adapter._runs[1] = {  # type: ignore[attr-defined]
        "guid": "guid-1",
        "result_table_name": "results",
        "result_count": 1_000_000_000,
        "measure_parameters": ("signal",),
        "sweep_parameters": ("x",),
    }
    adapter._result_columns["results"] = (  # type: ignore[attr-defined]
        "id",
        "x",
        "signal",
    )
    instance = DatabaseInstance(
        str(tmp_path / "large.db"), str(tmp_path / "large.db"), (7, 11)
    )
    namespace = TrustedSourceRevisionNamespace(b"test-service")

    observation = adapter.derived_source_observation(
        1,
        database_instance=instance,
        namespace=namespace,
    )

    assert observation.result_watermark == 1_000_000_000
    assert len(observation.sample_rows) <= TRUSTED_DERIVED_MAX_SAMPLE_ROWS
    assert observation.sample_rows[-1][0] == observation.result_watermark
    assert all(
        0 < row[0] <= observation.result_watermark for row in observation.sample_rows
    )
    assert observation.dependent_parameters == ("signal",)
    assert observation.parameters[-1].depends_on == ("x",)
    assert trusted_derived_source_revision(
        observation
    ) == trusted_derived_source_revision(observation)
    batch = executor.batches[-1]
    sample_sql = tuple(query.sql.upper() for query in batch[4:])
    assert all(
        'WHERE "ID" IN (' in sql
        for sql in sample_sql
    )
    assert all("LIMIT 256" in sql for sql in sample_sql)
    assert all("OFFSET" not in sql for sql in sample_sql)
    assert all("DISTINCT" not in sql and "GROUP BY" not in sql for sql in sample_sql)
    assert all("COUNT(" not in sql for sql in sample_sql)


def test_revision_separates_database_prefix_and_helper_incarnation(
    tmp_path: Path,
) -> None:
    executor = _Executor()
    adapter = _DerivedAdapter(executor, tmp_path / "source.db")
    adapter._runs[1] = {  # type: ignore[attr-defined]
        "guid": "guid-1",
        "result_table_name": "results",
        "result_count": 1,
    }
    adapter._result_columns["results"] = ("id", "x", "signal")  # type: ignore[attr-defined]
    instance = DatabaseInstance("/data/source.db", "/data/source.db", (1, 2))
    observation = adapter.derived_source_observation(
        1,
        database_instance=instance,
        namespace=TrustedSourceRevisionNamespace(b"namespace-a"),
    )
    first = trusted_derived_source_revision(observation)

    executor.incarnation = 8
    changed = adapter.derived_source_observation(
        1,
        database_instance=instance,
        namespace=TrustedSourceRevisionNamespace(b"namespace-a"),
    )

    assert trusted_derived_source_revision(changed) != first


def test_progressive_cursor_is_validated_and_part_of_source_revision(
    tmp_path: Path,
) -> None:
    executor = _Executor()
    adapter = _DerivedAdapter(executor, tmp_path / "progress.db")
    adapter._runs[1] = {  # type: ignore[attr-defined]
        "guid": "guid-1",
        "result_table_name": "results",
        "result_count": 1,
    }
    adapter._result_columns["results"] = (  # type: ignore[attr-defined]
        "id",
        "x",
        "signal",
    )
    observation = adapter.derived_source_observation(
        1,
        database_instance=DatabaseInstance(
            "/data/progress.db",
            "/data/progress.db",
            (1, 3),
        ),
        namespace=TrustedSourceRevisionNamespace(b"progress"),
    )

    first = replace(
        observation,
        progressive_layout_pending=True,
        progressive_layout_cursor=4_096,
    )
    second = replace(first, progressive_layout_cursor=8_192)

    assert trusted_derived_source_revision(first) != trusted_derived_source_revision(
        second
    )
    with pytest.raises(ValueError, match="progress cursor"):
        replace(observation, progressive_layout_cursor=1)
    with pytest.raises(ValueError, match="progress cursor"):
        replace(observation, progressive_layout_pending=True)


def test_live_interleaved_layout_growth_changes_render_source_revision(
    tmp_path: Path,
) -> None:
    executor = _Executor()
    adapter = _DerivedAdapter(executor, tmp_path / "interleaved.db")
    adapter._runs[1] = {  # type: ignore[attr-defined]
        "guid": "guid-1",
        "result_table_name": "results",
        "result_count": 1,
    }
    adapter._result_columns["results"] = (  # type: ignore[attr-defined]
        "id",
        "x",
        "signal",
    )
    observation = adapter.derived_source_observation(
        1,
        database_instance=DatabaseInstance(
            "/data/interleaved.db",
            "/data/interleaved.db",
            (1, 4),
        ),
        namespace=TrustedSourceRevisionNamespace(b"interleaved"),
    )

    def layouts(slow_count: int) -> tuple[Trusted2DGridLayout, ...]:
        return tuple(
            Trusted2DGridLayout(
                dependent=dependent,
                dependencies=("slow", "fast"),
                shape=(slow_count, 861),
                fast_axis_index=1,
                first_row_id=phase,
                fast_id_stride=2,
                slow_id_stride=1_722,
                sample_slow_indexes=(0, 1, slow_count - 2, slow_count - 1),
                sample_fast_indexes=(0, 1, 859, 860),
                slow_reversed=False,
                fast_reversed=False,
                serpentine=False,
                complete=False,
                source="observed",
            )
            for dependent, phase in (("signal", 1), ("signal_2", 2))
        )

    initial = replace(
        observation,
        result_columns=("id", "slow", "fast", "signal", "signal_2"),
        result_watermark=107 * 861 * 2,
        dependent_parameters=("signal", "signal_2"),
        planned_shape=(107, 861),
        sample_columns=("id", "slow", "fast", "signal", "signal_2"),
        sample_rows=(),
        validated_2d_layouts=layouts(107),
    )
    appended = replace(
        initial,
        result_watermark=108 * 861 * 2,
        planned_shape=(108, 861),
        validated_2d_layouts=layouts(108),
    )

    assert len(initial.validated_2d_layouts) == 2
    assert all(not layout.complete for layout in initial.validated_2d_layouts)
    assert {layout.dependent for layout in appended.validated_2d_layouts} == {
        "signal",
        "signal_2",
    }
    assert trusted_derived_source_revision(initial) != trusted_derived_source_revision(
        appended
    )


def test_sampling_windows_do_not_depend_on_cached_expensive_result_count(
    tmp_path: Path,
) -> None:
    executor = _Executor()
    adapter = _DerivedAdapter(executor, tmp_path / "large.db")
    adapter._runs[1] = {  # type: ignore[attr-defined]
        "guid": "guid-1",
        "result_table_name": "results",
        "measure_parameters": ("signal",),
        "sweep_parameters": ("x",),
    }
    adapter._result_columns["results"] = (  # type: ignore[attr-defined]
        "id",
        "x",
        "signal",
    )
    instance = DatabaseInstance(
        str(tmp_path / "large.db"), str(tmp_path / "large.db"), (7, 11)
    )

    observation = adapter.derived_source_observation(
        1,
        database_instance=instance,
        namespace=TrustedSourceRevisionNamespace(b"self-contained"),
    )

    sample_queries = executor.batches[-1][4:]
    assert len(sample_queries) == 16
    assert observation.sample_rows[0][0] == 1
    assert observation.sample_rows[-1][0] == observation.result_watermark
    assert all('MAX("id")' in query.sql for query in sample_queries)
    assert all("OFFSET" not in query.sql.upper() for query in sample_queries)
    assert observation.run_fields
    assert dict(observation.run_fields)["result_count"] == 1_000_000_000


def test_derived_extraction_never_regresses_newer_adapter_metadata(
    tmp_path: Path,
) -> None:
    executor = _Executor()
    adapter = _DerivedAdapter(executor, tmp_path / "ordering.db")
    adapter._runs[1] = {  # type: ignore[attr-defined]
        "guid": "guid-1",
        "result_table_name": "results",
        "name": "old-name",
        "is_completed": False,
        "completed_timestamp": None,
        "point_shape": (8,),
        "measure_parameters": ("signal",),
        "sweep_parameters": ("x",),
    }
    adapter._result_columns["results"] = ("id", "x", "signal")  # type: ignore[attr-defined]

    def publish_newer_metadata() -> None:
        adapter._runs[1] = {  # type: ignore[attr-defined]
            **adapter._runs[1],  # type: ignore[attr-defined]
            "name": "new-name",
            "is_completed": True,
            "completed_timestamp": 1234.5,
            "point_shape": (10,),
            "setpoint_shape": (10,),
            "setpoint_count": 10,
            "read_setpoint_count": 10,
        }

    executor.on_batch = publish_newer_metadata
    instance = DatabaseInstance(
        str(tmp_path / "ordering.db"), str(tmp_path / "ordering.db"), (7, 13)
    )
    observation = adapter.derived_source_observation(
        1,
        database_instance=instance,
        namespace=TrustedSourceRevisionNamespace(b"ordering"),
    )
    fields = dict(observation.run_fields)

    assert fields["name"] == "new-name"
    assert fields["is_completed"] is True
    assert fields["completed_timestamp"] == 1234.5
    assert fields["point_shape"] == (10,)
    assert fields["setpoint_count"] == 10


def test_sqlite_plans_use_primary_key_searches_for_every_sample_window(
    tmp_path: Path,
) -> None:
    executor = _Executor()
    adapter = _DerivedAdapter(executor, tmp_path / "plan.db")
    adapter._runs[1] = {  # type: ignore[attr-defined]
        "guid": "guid-1",
        "result_table_name": "results",
    }
    adapter._result_columns["results"] = ("id", "x", "signal")  # type: ignore[attr-defined]
    instance = DatabaseInstance("/data/plan.db", "/data/plan.db", (7, 12))
    adapter.derived_source_observation(
        1,
        database_instance=instance,
        namespace=TrustedSourceRevisionNamespace(b"query-plan"),
    )

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            'CREATE TABLE "results" ('
            '"id" INTEGER PRIMARY KEY, "x" numeric, "signal" numeric)'
        )
        for query in executor.batches[-1][4:]:
            details = tuple(
                row[3]
                for row in connection.execute(
                    f"EXPLAIN QUERY PLAN {query.sql}",
                    query.bindings or (),
                )
            )
            assert details[0].startswith("SEARCH results USING INTEGER PRIMARY KEY")
            assert all(not detail.startswith("SCAN results") for detail in details)
    finally:
        connection.close()
