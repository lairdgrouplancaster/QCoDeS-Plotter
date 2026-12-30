import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import numpy as np
from _database_load_fakes import PreviewPublicationGate
from PyQt6 import QtCore, QtGui, sip
from PyQt6 import QtWidgets as qtw
from qcodes.dataset.sqlite.database import get_DB_location

from qplot.datahandling import database as database_module
from qplot.datahandling.file_identity import (
    DatabaseInstance,
    canonical_database_path,
    database_instance,
    logical_database_path,
)
from qplot.datahandling.readonly import (
    UnverifiableDatabaseWalError,
    set_qcodes_database_location,
)
from qplot.datahandling.trusted_live_supervisor import (
    TrustedLiveReaderSupervisor,
)
from qplot.windows import _database_actions as database_actions
from qplot.windows import main as main_window
from qplot.windows._commands import command_spec
from qplot.windows._database_detail_state import detail_channel
from qplot.windows._database_load_state import DatabaseLoadSession
from qplot.windows._dataset_handle import (
    DatasetHandle,
    DatasetKey,
    TraceKey,
    database_file_identity,
)
from qplot.windows._plot_actions import PlotActionsMixin
from qplot.windows._plotWin import plotWidget
from qplot.windows._run_controls import AUTO_PLOT_KEY
from qplot.windows._widgets import treeWidgets
from qplot.windows._window_controls import (
    CONFIRM_CLOSE_ALL_KEY,
    CONFIRM_QUIT_KEY,
    DO_NOT_ASK_AGAIN_LABEL,
    add_confirmation_options,
    add_restore_defaults_option,
    ask_confirmation_with_dont_ask_again,
)
from qplot.windows.plot1d import plot1d
from qplot.windows.plot3d import plot3d
from tests._database_load_fakes import IdleShutdown, LoadObservations, seed_load
from tests._database_refresh_fakes import RefreshObservations, seed_refresh
from tests._shutdown_harness import attach_shutdown
from tests.support.fences import advance_to
from tests.support.windows.dataset_registry import registry_for
from tests.support.windows.plot_integration import wait_for
from tests.support.windows.run_actions import RunActionHost
from tests.support.windows.run_selection import run_selection, seed_run_selection


class _FailedTrustedRequest:
    def __init__(self, error):
        self.error = error

    def wait(self):
        raise self.error


class _RejectedTrustedService:
    """Deterministically select the legacy snapshot-fallback test path."""

    accepted = False
    close_error = None

    def __init__(self):
        self.closed = False

    def submit_bootstrap(self, *, deadline=None):
        del deadline
        return _FailedTrustedRequest(
            database_module.TrustedLiveUnsupportedSourceError(
                "trusted live reading is unavailable in this snapshot test"
            )
        )

    def close_async(self):
        self.closed = True

    def wait_closed(self, timeout):
        del timeout
        return self.closed


class _CsvTaskHarness(qtw.QMainWindow, RunActionHost, PlotActionsMixin):
    """Exercise CSV routing with a real task owner and injected backend reads."""

    def __init__(self, database_path):
        super().__init__()
        self.fileTextbox = qtw.QLineEdit(str(database_path), self)
        self.RunList = SimpleNamespace(run_id_for_guid=lambda _guid: 3, metadata_for_guid=lambda _guid: {})
        self.threadPool = QtCore.QThreadPool(self)
        self.status_messages = []
        self.error_messages = []
        self.replacement_handled = False
        attach_shutdown(self)

    def show_status(self, *args):
        self.status_messages.append(args)

    def show_error(self, *args):
        self.error_messages.append(args)

    def _handle_run_csv_source_replaced(self, _dataset_key):
        self.replacement_handled = True

    def dispose(self):
        manager = getattr(self, "_export_task_manager", None)
        if manager is not None:
            manager.cancel_all()
            assert manager.pool.waitForDone(5000)
            manager.poll()
        self.deleteLater()
        qtw.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)


class MeasurementExportDataFrameTestCase(unittest.TestCase):
    def test_measurement_dataframe_broadcasts_scalars_within_each_record(self):
        data = {
            "signal": np.array([np.arange(2), 10 + np.arange(3)], dtype=object),
            "x": [7, 8],
        }
        dataset = SimpleNamespace(get_parameter_data=lambda name: {name: data})
        frame = PlotActionsMixin._measurement_dataframe(
            object(), dataset, [SimpleNamespace(name="signal")],
        )
        self.assertEqual(frame["signal"].tolist(), [0, 1, 10, 11, 12])
        self.assertEqual(frame["x"].tolist(), [7, 7, 8, 8, 8])

    def test_measurement_dataframe_rejects_unpaired_array_samples(self):
        data = {
            "signal": np.array([np.arange(2), np.arange(3)], dtype=object),
            "x": np.array([np.arange(3), np.arange(2)], dtype=object),
        }
        dataset = SimpleNamespace(get_parameter_data=lambda name: {name: data})
        with self.assertRaisesRegex(ValueError, "Cannot align CSV record"):
            PlotActionsMixin._measurement_dataframe(
                object(), dataset, [SimpleNamespace(name="signal")],
            )

    def test_measurement_dataframe_flattens_and_prefixes_multiple_parameters(self):
        class Param:
            def __init__(self, name):
                self.name = name

        class Dataset:
            def __init__(self):
                self.data = {
                    "signal": {
                        "x": [[0.0, 1.0], [0.0, 1.0]],
                        "signal": [[10.0, 11.0], [12.0, 13.0]],
                    },
                    "current": {
                        "gate": [0.0, 1.0, 2.0, 3.0],
                        "current": [20.0, 21.0, 22.0, 23.0],
                    },
                }

            def get_parameter_data(self, name):
                return {name: self.data[name]}

        frame = PlotActionsMixin._measurement_dataframe(
            object(),
            Dataset(),
            [Param("signal"), Param("current")],
        )

        self.assertEqual(
            list(frame.columns),
            ["signal.x", "signal.signal", "current.gate", "current.current"],
        )
        self.assertEqual(frame["signal.signal"].tolist(), [10.0, 11.0, 12.0, 13.0])
        self.assertEqual(frame["current.current"].tolist(), [20.0, 21.0, 22.0, 23.0])

    def test_default_export_filename_uses_database_folder_and_safe_measurement_name(
        self,
    ):
        class Field:
            def text(self):
                return str(Path("C:/data/source.db"))

        class Host(RunActionHost, PlotActionsMixin):
            fileTextbox = Field()

        class Dataset:
            run_id = 7

        class Param:
            name = "gate/current"

        filename = Host()._default_export_filename(Dataset(), [Param()])

        self.assertEqual(Path(filename).name, "run_7_gate_current.csv")
        self.assertEqual(Path(filename).parent, Path("C:/data"))

    def test_run_csv_sidecar_replacement_in_destination_dialog_prevents_load(self):
        class Harness(_CsvTaskHarness):
            def _choose_csv_export_filename(self, _default_name):
                os.replace(replacement_wal, wal_path)
                return str(export_path)

        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            wal_path = Path(f"{database_path}-wal")
            replacement_wal = Path(temp_dir) / "replacement-wal"
            export_path = Path(temp_dir) / "export.csv"
            database_path.write_bytes(b"main")
            wal_path.write_bytes(b"accepted wal")
            replacement_wal.write_bytes(b"replacement wal")
            dataset_key = DatasetKey(database_path, "guid")
            harness = Harness(database_path)
            self.addCleanup(harness.dispose)

            with patch("qplot.datahandling.csv_export.export_raw_csv") as read:
                harness._export_measurement_csv(dataset_key, ("signal",), run_id=1)
                read.assert_not_called()

            self.assertTrue(harness.replacement_handled)
            self.assertFalse(export_path.exists())
            self.assertFalse(hasattr(harness, "_export_task_manager"))

    def test_run_csv_sidecar_replacement_after_materialisation_prevents_publish(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            wal_path = Path(f"{database_path}-wal")
            replacement_wal = Path(temp_dir) / "replacement-wal"
            export_path = Path(temp_dir) / "export.csv"
            database_path.write_bytes(b"main")
            wal_path.write_bytes(b"accepted wal")
            replacement_wal.write_bytes(b"replacement wal")
            dataset_key = DatasetKey(database_path, "guid")
            harness = _CsvTaskHarness(database_path)
            self.addCleanup(harness.dispose)

            def write_then_replace(filename, **_kwargs):
                Path(filename).write_text("signal\n3\n", encoding="utf-8")
                os.replace(replacement_wal, wal_path)
                return SimpleNamespace(row_count=1)

            with (
                patch.object(qtw.QFileDialog, "getSaveFileName",
                             return_value=(str(export_path), "CSV files (*.csv)")),
                patch("qplot.datahandling.csv_export.export_raw_csv", side_effect=write_then_replace),
            ):
                harness._export_measurement_csv(dataset_key, ("signal",), run_id=1)
                wait_for(lambda: not harness._export_task_manager.tasks)

            self.assertTrue(harness.replacement_handled)
            self.assertFalse(export_path.exists())
            self.assertFalse(list(Path(temp_dir).glob(".export.csv.*")))


class PreviewExportLifecycleTestCase(unittest.TestCase):
    class Connection:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class HeldDataset:
        guid = "preview-guid"

        def __init__(self):
            self.conn = PreviewExportLifecycleTestCase.Connection()

        def __bool__(self):
            raise AssertionError("Dataset presence must not query row count")

    class Harness(_CsvTaskHarness):
        def __init__(self, database_path):
            super().__init__(database_path)
            dataset = PreviewExportLifecycleTestCase.HeldDataset()
            seed_run_selection(
                self,
                dataset=dataset,
                dataset_key=DatasetKey(self.fileTextbox.text(), dataset.guid),
            )
            self.dataset_holder = registry_for(self)
            self.held_handle = self.dataset_holder.retain(self.run_selection.dataset_key, dataset)
    def test_selected_preview_cancel_does_not_acquire_a_fresh_dataset(self):
        harness = self.Harness("preview.db")
        self.addCleanup(harness.dispose)

        with (
            patch.object(qtw.QFileDialog, "getSaveFileName",
                         return_value=("", "CSV files (*.csv)")),
            patch("qplot.datahandling.csv_export.export_raw_csv") as read,
        ):
            harness.export_preview_csv("signal")
            read.assert_not_called()

        self.assertFalse(hasattr(harness, "_export_task_manager"))
        self.assertFalse(harness.held_handle.closed)
        self.assertFalse(harness.run_selection.dataset.conn.closed)
        self.assertIs(
            harness.dataset_holder[harness.run_selection.dataset_key],
            harness.held_handle,
        )
        self.assertEqual(harness.error_messages, [])
        self.assertIn("cancelled", harness.status_messages[-1][0].lower())

    def test_run_preview_data_error_preserves_held_handle_and_discards_stage(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "preview.db"
            database_path.write_bytes(b"source")
            harness = self.Harness(database_path)
            self.addCleanup(harness.dispose)
            export_path = Path(temp_dir) / "preview.csv"
            with (
                patch.object(qtw.QFileDialog, "getSaveFileName",
                             return_value=(str(export_path), "CSV files (*.csv)")),
                patch("qplot.datahandling.csv_export.export_raw_csv",
                      side_effect=RuntimeError("broken export")) as read,
            ):
                harness.export_run_preview_csv("preview-guid", "signal")
                wait_for(lambda: not harness._export_task_manager.tasks)
                read.assert_called_once()
                self.assertEqual(read.call_args.kwargs["guid"], "preview-guid")
                self.assertEqual(read.call_args.kwargs["parameter_names"], ("signal",))

            self.assertFalse(export_path.exists())
            self.assertFalse(list(Path(temp_dir).glob(".preview.csv.*")))

        self.assertFalse(harness.held_handle.closed)
        self.assertFalse(harness.run_selection.dataset.conn.closed)
        self.assertIs(
            harness.dataset_holder[harness.run_selection.dataset_key],
            harness.held_handle,
        )
        task = harness._export_task_manager.history[0]
        self.assertIsInstance(task.error, RuntimeError)
        self.assertIn("broken export", task.row.toolTip(1))
        self.assertEqual(task.row.text(1), "Failed")
        self.assertEqual(harness.error_messages, [])


class DatasetHandleTestCase(unittest.TestCase):
    def test_database_identity_changes_on_replacement_but_not_content_updates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            replacement_path = Path(temp_dir) / "replacement.db"
            database_path.write_bytes(b"first")
            replacement_path.write_bytes(b"replacement")

            original_identity = database_file_identity(database_path)
            database_path.write_bytes(b"ordinary database update")

            self.assertEqual(
                database_file_identity(database_path),
                original_identity,
            )

            os.replace(replacement_path, database_path)

            self.assertNotEqual(
                database_file_identity(database_path),
                original_identity,
            )

    def test_dataset_key_preserves_logical_symlink_and_accepted_target(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target_a = root / "target-a.db"
            target_b = root / "target-b.db"
            view_path = root / "view.db"
            next_link = root / "next-view.db"
            target_a.write_bytes(b"a")
            target_b.write_bytes(b"b")
            try:
                view_path.symlink_to(target_a)
                next_link.symlink_to(target_b)
            except OSError as error:
                self.skipTest(f"This platform cannot create symlinks: {error}")

            old_key = DatasetKey(view_path, "shared-guid")
            os.replace(next_link, view_path)

            self.assertEqual(
                old_key.database_path,
                logical_database_path(view_path),
            )
            self.assertEqual(
                old_key.resolved_database_path,
                canonical_database_path(target_a),
            )
            self.assertFalse(PlotActionsMixin.plot_source_current(old_key))
            self.assertNotEqual(old_key, DatasetKey(view_path, "shared-guid"))

    def test_dataset_key_distinguishes_explicit_empty_sidecar_baseline(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            wal_path = Path(f"{database_path}-wal")
            database_path.write_bytes(b"main")
            wal_path.write_bytes(b"wal")

            captured = DatasetKey(database_path, "captured-guid")
            explicitly_empty = DatasetKey(
                database_path,
                "empty-guid",
                sidecar_identities=frozenset(),
            )

            self.assertTrue(captured.sidecar_identities)
            self.assertEqual(explicitly_empty.sidecar_identities, frozenset())
            self.assertTrue(PlotActionsMixin.plot_source_current(explicitly_empty))

    def test_dataset_key_rejects_accepted_sidecar_removal_or_replacement(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            wal_path = Path(f"{database_path}-wal")
            replacement_wal = Path(temp_dir) / "replacement-wal"
            database_path.write_bytes(b"main")
            wal_path.write_bytes(b"accepted wal")
            replacement_wal.write_bytes(b"replacement wal")
            accepted = DatasetKey(database_path, "guid")

            self.assertTrue(PlotActionsMixin.plot_source_current(accepted))
            wal_path.unlink()
            self.assertFalse(PlotActionsMixin.plot_source_current(accepted))
            os.replace(replacement_wal, wal_path)
            self.assertFalse(PlotActionsMixin.plot_source_current(accepted))

    def test_current_dataset_key_uses_loaded_sidecars_without_recapturing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            database_path.write_bytes(b"main")
            accepted = database_instance(database_path)
            Path(f"{database_path}-wal").write_bytes(b"later wal")

            harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
            run_selection(harness)
            harness.fileTextbox = type(
                "Field",
                (),
                {"text": lambda _self: str(database_path)},
            )()
            harness._loaded_database_instance = accepted

            key = harness._current_dataset_key("guid")

            self.assertEqual(key.sidecar_identities, frozenset())

    def test_plot_target_uses_guid_and_rejects_sidecar_swap_during_load(self):
        class Connection:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class Harness(RunActionHost, PlotActionsMixin):
            def __init__(self, database_path, accepted):
                self.fileTextbox = SimpleNamespace(text=lambda: str(database_path))
                seed_run_selection(self, run_id=7)
                self.RunList = SimpleNamespace(
                    metadata_for_id=lambda run_id: {"guid": "selected-guid"} if run_id == 7 else {}
                )
                self._loaded_database_instance = accepted
                self.dataset_holder = registry_for(self)
                seed_run_selection(self, dataset=None)
                self.reload_checks = []
                self.status_messages = []
                self.error_messages = []

            def reload_if_database_instance_changed(self, path):
                self.reload_checks.append(path)
                return False

            def show_status(self, *args):
                self.status_messages.append(args)

            def show_error(self, *args):
                self.error_messages.append(args)

        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            wal_path = Path(f"{database_path}-wal")
            replacement_wal = Path(temp_dir) / "replacement-wal"
            database_path.write_bytes(b"main")
            wal_path.write_bytes(b"accepted wal")
            replacement_wal.write_bytes(b"replacement wal")
            accepted = database_instance(database_path)
            harness = Harness(database_path, accepted)
            connection = Connection()
            loaded = SimpleNamespace(
                guid="selected-guid",
                run_id=7,
                conn=connection,
            )

            def load_and_replace(guid, path, **kwargs):
                self.assertEqual(guid, "selected-guid")
                self.assertEqual(path, logical_database_path(database_path))
                approved = kwargs["expected_database_instance"]
                self.assertEqual(approved, accepted)
                self.assertEqual(approved.sidecar_identities, accepted.sidecar_identities)
                os.replace(replacement_wal, wal_path)
                return loaded

            with patch(
                "qplot.windows._plot_actions.load_by_guid_read_only",
                side_effect=load_and_replace,
            ) as guid_loader:
                result = harness._dataset_for_plot_target()

            self.assertIsNone(result)
            guid_loader.assert_called_once()
            self.assertTrue(connection.closed)
            self.assertTrue(harness.reload_checks)
            self.assertIn("replaced", harness.status_messages[-1][0].lower())
            self.assertEqual(harness.error_messages, [])

    def test_open_run_rechecks_plot_source_after_parameter_enumeration(self):
        class Harness(RunActionHost, PlotActionsMixin):
            def __init__(self, dataset, dataset_key, wal_path, replacement_wal):
                self.dataset = dataset
                self.key = dataset_key
                seed_run_selection(self, run_id=7, guid=dataset_key.guid)
                self.wal_path = wal_path
                self.replacement_wal = replacement_wal
                self.replaced_datasets = []
                self.opened = []
                self.closed = []
                self.reload_checks = []
                self.status_messages = []

            def _dataset_for_plot_target(self):
                return self.dataset, self.key

            def _selected_measurement_params(self, _dataset, _measurement):
                os.replace(self.replacement_wal, self.wal_path)
                return (object(),)

            def _replace_selected_dataset(self, *args):
                self.replaced_datasets.append(args)

            def openPlot(self, *args, **kwargs):
                self.opened.append((args, kwargs))

            def _close_dataset_if_unowned(self, dataset, **_kwargs):
                self.closed.append(dataset)

            def _handle_plot_database_replaced(self, path):
                self.reload_checks.append(path)
                return False

            def show_status(self, *args):
                self.status_messages.append(args)

        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            wal_path = Path(f"{database_path}-wal")
            replacement_wal = Path(temp_dir) / "replacement-wal"
            database_path.write_bytes(b"main")
            wal_path.write_bytes(b"accepted wal")
            replacement_wal.write_bytes(b"replacement wal")
            dataset_key = DatasetKey(database_path, "selected-guid")
            dataset = SimpleNamespace(guid="selected-guid", run_id=7)
            harness = Harness(
                dataset,
                dataset_key,
                wal_path,
                replacement_wal,
            )

            harness.openRun()

            self.assertEqual(harness.replaced_datasets, [])
            self.assertEqual(harness.opened, [])
            self.assertEqual(harness.closed, [dataset])
            self.assertTrue(harness.reload_checks)
            self.assertIn("replaced", harness.status_messages[-1][0].lower())

    def test_open_preview_plot_keeps_the_guarded_plot_target_key(self):
        class Harness(RunActionHost, PlotActionsMixin):
            def __init__(self, dataset, dataset_key, wal_path, replacement_wal):
                seed_run_selection(self, dataset=None)
                self.dataset = dataset
                self.key = dataset_key
                seed_run_selection(self, run_id=7, guid=dataset_key.guid)
                self.wal_path = wal_path
                self.replacement_wal = replacement_wal
                self.replaced_datasets = []
                self.closed = []
                self.reload_checks = []
                self.status_messages = []

            def _dataset_for_plot_target(self):
                os.replace(self.replacement_wal, self.wal_path)
                return self.dataset, self.key

            def _replace_selected_dataset(self, *args):
                self.replaced_datasets.append(args)

            def _close_dataset_if_unowned(self, dataset, **_kwargs):
                self.closed.append(dataset)

            def _handle_plot_database_replaced(self, path):
                self.reload_checks.append(path)
                return False

            def show_status(self, *args):
                self.status_messages.append(args)

        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            wal_path = Path(f"{database_path}-wal")
            replacement_wal = Path(temp_dir) / "replacement-wal"
            database_path.write_bytes(b"main")
            wal_path.write_bytes(b"accepted wal")
            replacement_wal.write_bytes(b"replacement wal")
            dataset_key = DatasetKey(database_path, "selected-guid")
            dataset = SimpleNamespace(guid="selected-guid", run_id=7)
            harness = Harness(dataset, dataset_key, wal_path, replacement_wal)

            harness.open_preview_plot("signal")

            self.assertEqual(harness.replaced_datasets, [])
            self.assertEqual(harness.closed, [dataset])
            self.assertTrue(harness.reload_checks)
            self.assertIn("replaced", harness.status_messages[-1][0].lower())

    def test_close_is_idempotent_and_closes_backing_connection(self):
        class Connection:
            def __init__(self):
                self.close_count = 0

            def close(self):
                self.close_count += 1

        dataset = type("Dataset", (), {"conn": Connection()})()
        handle = DatasetHandle(dataset)

        self.assertTrue(handle.close())
        self.assertFalse(handle.close())
        self.assertEqual(dataset.conn.close_count, 1)

    def test_retain_cancels_pending_delete_timer(self):
        class Timer:
            def __init__(self):
                self.stopped = False

            def stop(self):
                self.stopped = True

        timer = Timer()
        handle = DatasetHandle(object(), delete_timer=timer)

        handle.retain()

        self.assertEqual(handle.users, 2)
        self.assertTrue(timer.stopped)
        self.assertIsNone(handle.delete_timer)

    def test_plot_actions_manage_dataset_handles(self):
        class Config:
            def get(self, key):
                if key == "runtime_settings.del_grace_period":
                    return 0
                raise KeyError(key)

        class Dataset:
            guid = "guid"

        class Harness(RunActionHost, PlotActionsMixin):
            def __init__(self):
                run_selection(self)
                self.dataset_holder = registry_for(self)
                self.config = Config()
                self.status_messages = []

            def show_status(self, message, timeout=5000):
                self.status_messages.append((message, timeout))

        harness = Harness()
        dataset = Dataset()
        dataset_key = DatasetKey("database.db", "guid")

        harness.add_ds_at(dataset_key, dataset)
        self.assertIs(harness.dataset_holder[dataset_key].dataset, dataset)
        self.assertEqual(harness.dataset_holder[dataset_key].users, 1)

        harness.add_ds_at(dataset_key, dataset)
        self.assertEqual(harness.dataset_holder[dataset_key].users, 2)

        harness.remove_ds_at(dataset_key)
        self.assertEqual(harness.dataset_holder[dataset_key].users, 1)

        harness.remove_ds_at(dataset_key)
        self.assertEqual(harness.dataset_holder, {})

    def test_evicting_unselected_handle_closes_connection(self):
        class Config:
            def get(self, key):
                self.assert_key = key
                return 0

        class Connection:
            closed = False

            def close(self):
                self.closed = True

        dataset = type("Dataset", (), {"guid": "guid", "conn": Connection()})()
        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        harness.config = Config()
        harness.dataset_holder = registry_for(harness)
        seed_run_selection(harness, dataset=None)
        harness.show_status = lambda *args: None
        key = DatasetKey("database.db", "guid")
        harness.dataset_holder.retain(key, dataset)

        harness.remove_ds_at(key)

        self.assertTrue(dataset.conn.closed)
        self.assertEqual(harness.dataset_holder, {})

    def test_new_instance_key_discards_same_path_guid_handle_from_old_instance(self):
        class Connection:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            replacement_path = Path(temp_dir) / "replacement.db"
            database_path.write_bytes(b"first")
            replacement_path.write_bytes(b"replacement")
            old_key = DatasetKey(database_path, "shared-guid")
            dataset = type("Dataset", (), {"conn": Connection()})()
            # Its plot has closed; the handle waits out its grace period.
            harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
            harness.dataset_holder = registry_for(harness)
            old_handle = harness.dataset_holder.retain(old_key, dataset)
            harness.dataset_holder.release(old_key, lambda: 60)
            seed_run_selection(harness, dataset=None)

            os.replace(replacement_path, database_path)
            new_key = DatasetKey(database_path, "shared-guid")

            self.assertNotEqual(new_key, old_key)
            self.assertIsNone(harness._dataset_handle_for_key(new_key))
            self.assertTrue(old_handle.closed)
            self.assertTrue(dataset.conn.closed)
            self.assertEqual(harness.dataset_holder, {})

    def test_failed_plot_close_preserves_handle_until_release(self):
        key = DatasetKey("database-a.db", "guid-a")
        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        harness.dataset_holder = registry_for(harness)
        handle = harness.dataset_holder.retain(key, object())

        class Window:
            def __init__(self):
                self._dataset_key = key

            def close(self):
                raise RuntimeError("Plot close failed")

        harness.windows = [Window()]
        harness._invalidate_database_runtime_state(key)

        self.assertIs(harness.dataset_holder[key], handle)
        self.assertFalse(handle.closed)
        harness.dataset_holder.release(key, lambda: 60)
        self.assertTrue(harness._evict_dataset_handle(key))
        self.assertTrue(handle.closed)

    def test_replaced_database_invalidation_closes_only_matching_state(self):
        class Connection:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class Window:
            def __init__(self, dataset_key):
                self._dataset_key = dataset_key
                self.closed = False

            def close(self):
                self.closed = True
                # A real plot emits closed, releasing its registry user.
                harness.dataset_holder.release(self._dataset_key, lambda: 60)

        key_a = DatasetKey("database-a.db", "guid-a")
        key_b = DatasetKey("database-b.db", "guid-b")
        dataset_a = type("Dataset", (), {"conn": Connection()})()
        dataset_b = type("Dataset", (), {"conn": Connection()})()
        window_a = Window(key_a)
        window_b = Window(key_b)
        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        seed_run_selection(harness, run_id=1, dataset=dataset_a, dataset_key=key_a)
        harness.dataset_holder = registry_for(harness, {key_a: dataset_a, key_b: dataset_b})
        harness.windows = [window_a, window_b]

        harness._invalidate_database_runtime_state("database-a.db")

        self.assertIsNone(harness.run_selection.dataset)
        self.assertIsNone(harness.run_selection.dataset_key)
        self.assertIsNone(harness.run_selection.run_id)
        self.assertTrue(window_a.closed)
        self.assertFalse(window_b.closed)
        self.assertTrue(dataset_a.conn.closed)
        self.assertFalse(dataset_b.conn.closed)
        self.assertEqual(harness.dataset_holder, {key_b: harness.dataset_holder[key_b]})

    def test_replacing_selected_dataset_closes_only_unheld_previous_dataset(self):
        class Connection:
            closed = False

            def close(self):
                self.closed = True

        old_dataset = type("Dataset", (), {"conn": Connection()})()
        new_dataset = type("Dataset", (), {"conn": Connection()})()
        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        seed_run_selection(harness, dataset=old_dataset)
        harness.dataset_holder = registry_for(harness)

        harness._replace_selected_dataset(
            new_dataset,
            DatasetKey("database.db", "new-guid"),
        )

        self.assertTrue(old_dataset.conn.closed)
        self.assertFalse(new_dataset.conn.closed)

    def test_dataset_view_does_not_allow_changing_user_count(self):
        key = DatasetKey("database.db", "guid")
        registry = registry_for(self)
        view = registry.retain(key, object())
        # Frozen slotted dataclasses on Python 3.12 raise TypeError here.
        with self.assertRaises((AttributeError, TypeError)):
            view.users = 5
        self.assertEqual(registry[key].users, 1)

    def test_failed_plot_construction_preserves_existing_dataset_ownership(self):
        class Connection:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class Dataset:
            guid = "guid"

            def __init__(self):
                self.conn = Connection()

        class Harness(RunActionHost, PlotActionsMixin):
            def __init__(self, dataset_key, dataset):
                self.config = object()
                self.dataset_holder = registry_for(self, {dataset_key: dataset}, timer_factory=lambda: timer)
                self.dataset_holder.release(dataset_key, lambda: 60)
                self.threadPool = object()
                self.windows = []

        def failing_widget(*args, **kwargs):
            construction_handle = args[-1][dataset_key]
            self.assertIs(construction_handle.dataset, dataset)
            raise RuntimeError("plot construction failed")

        timer = QtCore.QTimer()
        self.addCleanup(timer.stop)
        dataset = Dataset()
        dataset_key = DatasetKey("database.db", "guid")
        harness = Harness(dataset_key, dataset)
        handle = harness.dataset_holder[dataset_key]

        with self.assertRaisesRegex(RuntimeError, "plot construction failed"):
            harness.openWin(failing_widget, dataset_key, show=False)

        self.assertEqual(harness.dataset_holder, {dataset_key: handle})
        self.assertIs(harness.dataset_holder[dataset_key].dataset.conn, dataset.conn)
        self.assertEqual(handle.users, 0)
        self.assertTrue(timer.isActive())
        self.assertFalse(dataset.conn.closed)
        self.assertEqual(harness.windows, [])


class OpenPlotDatasetOwnershipTestCase(unittest.TestCase):
    class Connection:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class Dataset:
        guid = "guid"

        def __init__(self, params=()):
            self.conn = OpenPlotDatasetOwnershipTestCase.Connection()
            self.params = list(params)

        def get_parameters(self):
            return self.params

    class Field:
        def text(self):
            return "database.db"

    class SpinBox:
        def value(self):
            return 1.0

    class Param:
        def __init__(self, name, depends_on="x"):
            self.name = name
            self.depends_on = depends_on
            self.depends_on_ = ("x",) if depends_on else ()

    class Harness(RunActionHost, PlotActionsMixin):
        def __init__(self, dataset, selected=False):
            self.fileTextbox = OpenPlotDatasetOwnershipTestCase.Field()
            self.spinBox = OpenPlotDatasetOwnershipTestCase.SpinBox()
            self.dataset_holder = registry_for(self)
            self.windows = []
            seed_run_selection(
                self,
                dataset=dataset if selected else None,
                dataset_key=(
                    self._current_dataset_key(dataset.guid) if selected else None
                ),
            )
            self.loaded_dataset = dataset
            self.load_count = 0
            self.open_win = lambda *args, **kwargs: None
            self.errors = []
            self.status_messages = []
            self.preview_requests = []

            preview_requests = self.preview_requests

            class Preview:
                def request_guids(self, guids):
                    preview_requests.append(list(guids))

            self.infoBox = type("InfoBox", (), {"preview": Preview()})()

        def _load_dataset(self, dataset_key):
            self.load_count += 1
            return self.loaded_dataset

        def openWin(self, *args, **kwargs):
            return self.open_win(*args, **kwargs)

        def post_admin(self):
            pass

        def show_error(self, *args):
            self.errors.append(args)

        def show_status(self, *args):
            self.status_messages.append(args)

    @staticmethod
    def fail_plot_open(*args, **kwargs):
        raise RuntimeError("plot construction failed")

    def test_failure_does_not_close_selected_dataset(self):
        param = self.Param("signal")
        dataset = self.Dataset([param])
        harness = self.Harness(dataset, selected=True)
        harness.open_win = self.fail_plot_open

        harness.openPlot(params=[param], show=False)

        self.assertFalse(dataset.conn.closed)
        self.assertEqual(harness.load_count, 0)
        self.assertEqual(len(harness.errors), 1)
        self.assertEqual(harness.preview_requests, [])

    def test_visible_plot_requests_preview_for_its_run(self):
        param = self.Param("signal")
        dataset = self.Dataset([param])
        harness = self.Harness(dataset, selected=True)

        harness.openPlot(params=[param])

        self.assertEqual(harness.preview_requests, [[dataset.guid]])

    def test_hidden_plot_does_not_request_preview(self):
        param = self.Param("signal")
        dataset = self.Dataset([param])
        harness = self.Harness(dataset, selected=True)

        harness.openPlot(params=[param], show=False)

        self.assertEqual(harness.preview_requests, [])

    def test_failure_does_not_close_cached_dataset_handle(self):
        param = self.Param("signal")
        dataset = self.Dataset([param])
        harness = self.Harness(dataset)
        dataset_key = harness._current_dataset_key(dataset.guid)
        handle = harness.dataset_holder.retain(dataset_key, dataset)
        harness.open_win = self.fail_plot_open

        harness.openPlot(dataset_key, params=[param], show=False)

        self.assertFalse(dataset.conn.closed)
        self.assertIs(harness.dataset_holder[dataset_key], handle)
        self.assertEqual(harness.load_count, 0)
        self.assertEqual(len(harness.errors), 1)

    def test_partial_success_keeps_published_dataset_connection_open(self):
        params = [self.Param("first"), self.Param("second")]
        dataset = self.Dataset(params)
        harness = self.Harness(dataset)
        dataset_key = harness._current_dataset_key(dataset.guid)
        opened_window = type(
            "OpenedWindow",
            (),
            {"_dataset_key": dataset_key, "ds": dataset, "param": params[0]},
        )()

        def open_then_fail(widget, opened_dataset, param, **kwargs):
            if param is params[0]:
                harness.dataset_holder.retain(dataset_key, opened_dataset)
                harness.windows.append(opened_window)
                return
            raise RuntimeError("plot construction failed")

        harness.open_win = open_then_fail

        harness.openPlot(dataset_key, params=params, show=False)

        self.assertFalse(dataset.conn.closed)
        self.assertIs(harness.dataset_holder[dataset_key].dataset, dataset)
        self.assertEqual(harness.windows, [opened_window])
        self.assertIs(opened_window.ds, dataset)
        self.assertEqual(len(harness.errors), 1)

    def test_failure_before_ownership_is_published_closes_transient_dataset(self):
        param = self.Param("signal")
        dataset = self.Dataset([param])
        harness = self.Harness(dataset)
        dataset_key = harness._current_dataset_key(dataset.guid)
        harness.open_win = self.fail_plot_open

        harness.openPlot(dataset_key, params=[param], show=False)

        self.assertTrue(dataset.conn.closed)
        self.assertNotIn(dataset_key, harness.dataset_holder)
        self.assertEqual(harness.load_count, 1)
        self.assertEqual(len(harness.errors), 1)

    def test_transient_dataset_without_plottable_parameters_is_closed(self):
        independent = self.Param("setpoint", depends_on="")
        dataset = self.Dataset([independent])
        harness = self.Harness(dataset)
        dataset_key = harness._current_dataset_key(dataset.guid)

        harness.openPlot(dataset_key, show=False)

        self.assertTrue(dataset.conn.closed)
        self.assertNotIn(dataset_key, harness.dataset_holder)
        self.assertEqual(harness.load_count, 1)
        self.assertEqual(harness.errors, [])

    def test_three_dimensional_parameter_opens_slice_viewer(self):
        param = self.Param("volume")
        param.depends_on = "x, y, z"
        param.depends_on_ = ("x", "y", "z")
        dataset = self.Dataset([param])
        harness = self.Harness(dataset)
        dataset_key = harness._current_dataset_key(dataset.guid)
        opened = []

        def open_volume(widget, opened_dataset, opened_param, *, launch_current, **kwargs):
            self.assertTrue(launch_current())
            opened.append((widget, opened_dataset, opened_param, kwargs))
            harness.dataset_holder.retain(dataset_key, opened_dataset)

        harness.open_win = open_volume

        harness.openPlot(dataset_key, show=False)

        self.assertEqual(opened, [(
            plot3d, dataset, param,
            {"refrate": 1.0, "show": False, "dataset_key": dataset_key},
        )])
        self.assertFalse(dataset.conn.closed)
        self.assertIs(harness.dataset_holder[dataset_key].dataset, dataset)
        self.assertEqual(harness.errors, [])
        self.assertEqual(harness.status_messages[-1][0], "Opened 1 plot.")

    def test_four_dimensional_parameter_is_rejected_before_window_creation(self):
        param = self.Param("volume")
        param.depends_on = "x, y, z, t"
        param.depends_on_ = ("x", "y", "z", "t")
        dataset = self.Dataset([param])
        harness = self.Harness(dataset)
        harness.open_win = lambda *args, **kwargs: self.fail(
            "Unsupported parameter must not create a plot window"
        )

        harness.openPlot(harness._current_dataset_key(dataset.guid), show=False)

        self.assertTrue(dataset.conn.closed)
        self.assertEqual(harness.windows, [])
        self.assertIn("4 independent axes", harness.status_messages[-1][0])


class DatabaseAwareDatasetCacheTestCase(unittest.TestCase):
    class Field:
        def __init__(self, value):
            self.value = value

        def text(self):
            return self.value

        def setText(self, value):
            self.value = value

        def blockSignals(self, _blocked):
            return False

    class Config:
        def get(self, key):
            if key == "runtime_settings.del_grace_period":
                return 0
            raise KeyError(key)

    class Dataset:
        guid = "shared-guid"

        def __init__(self, database_name, run_id=1):
            self.database_name = database_name
            self.run_id = run_id
            self.metadata = {}
            self.snapshot = None

        def get_parameters(self):
            return []

    class Param:
        name = "signal"

    def test_cut_compatibility_changes_refresh_add_to_plot_candidates(self):
        class Signal:
            def __init__(self):
                self.slots = []

            def connect(self, slot):
                self.slots.append(slot)

            def emit(self, *args):
                for slot in list(self.slots):
                    slot(*args)

        class sweeper:
            def __init__(self, dataset_key, *_args, **_kwargs):
                holder = _args[-1]
                self._dataset_key = dataset_key
                self.ds = holder[dataset_key].dataset
                self.param = object()
                self.closed = Signal()
                self.make_ds = Signal()
                self.previewTraceDropRequested = Signal()
                self.previewTracesDropRequested = Signal()
                self.merge_compatibility_changed = Signal()
                self.sweep_moved = Signal()
                self.remove_sweep = Signal()

        class Harness(RunActionHost, PlotActionsMixin):
            def __init__(self):
                self.config = DatabaseAwareDatasetCacheTestCase.Config()
                self.threadPool = object()
                self.dataset_holder = registry_for(self)
                self.windows = []
                self.fileTextbox = DatabaseAwareDatasetCacheTestCase.Field(
                    "database.db"
                )
                self.admin_calls = 0

            def post_admin(self):
                self.admin_calls += 1

        harness = Harness()
        dataset = self.Dataset("database.db")
        dataset_key = DatasetKey("database.db", dataset.guid)

        harness.openWin(sweeper, dataset, show=False, dataset_key=dataset_key)
        cut = harness.windows[0]

        self.assertEqual(harness.admin_calls, 1)
        cut.merge_compatibility_changed.emit()
        self.assertEqual(harness.admin_calls, 2)

    def test_database_path_aliases_produce_the_same_key(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            database_path.touch()

            direct = DatasetKey(str(database_path), "shared-guid")
            aliased = DatasetKey(
                str(database_path.parent / "." / database_path.name),
                "shared-guid",
            )

        self.assertEqual(direct, aliased)

    def test_same_guid_in_two_databases_creates_distinct_cache_entries(self):
        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        harness.dataset_holder = registry_for(harness)
        harness.config = self.Config()
        key_a = DatasetKey("database-a.db", "shared-guid")
        key_b = DatasetKey("database-b.db", "shared-guid")
        dataset_a = self.Dataset("A")
        dataset_b = self.Dataset("B")

        harness.add_ds_at(key_a, dataset_a)
        harness.add_ds_at(key_b, dataset_b)

        self.assertEqual(len(harness.dataset_holder), 2)
        self.assertIs(harness.dataset_holder[key_a].dataset, dataset_a)
        self.assertIs(harness.dataset_holder[key_b].dataset, dataset_b)

    def test_clear_selected_run_state_releases_previous_selected_row(self):
        class RunList:
            def __init__(self):
                self.signals_blocked = False
                self.selection_cleared = False
                self.current_item = object()

            def blockSignals(self, blocked):
                previous = self.signals_blocked
                self.signals_blocked = blocked
                return previous

            def clearSelection(self):
                self.selection_cleared = True

            def setCurrentItem(self, item):
                self.current_item = item

        class InfoBox:
            def __init__(self):
                self.cleared = False

            def clear(self):
                self.cleared = True

        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        old_dataset = self.Dataset("database.db", run_id=7)
        old_key = DatasetKey("database.db", old_dataset.guid)
        harness.fileTextbox = self.Field("database.db")
        harness.run_idBox = self.Field("7")
        harness.RunList = RunList()
        harness.infoBox = InfoBox()
        seed_run_selection(harness, run_id=7, dataset=old_dataset, dataset_key=old_key)
        harness.dataset_holder = registry_for(harness, {old_key: old_dataset})
        harness._clear_selected_run_state()

        self.assertIsNone(harness.run_selection.dataset)
        self.assertIsNone(harness.run_selection.dataset_key)
        self.assertIsNone(harness.run_selection.run_id)
        self.assertEqual(harness.run_idBox.text(), "")
        self.assertTrue(harness.RunList.selection_cleared)
        self.assertIsNone(harness.RunList.current_item)
        self.assertTrue(harness.infoBox.cleared)
        self.assertIn(old_key, harness.dataset_holder)

    def test_same_guid_and_parameter_plots_in_different_databases_coexist(self):
        class PlotWindow:
            pass

        class SpinBox:
            def value(self):
                return 1.0

        key_a = DatasetKey("database-a.db", "shared-guid")
        key_b = DatasetKey("database-b.db", "shared-guid")
        param = self.Param()
        param.depends_on = "x"
        param.depends_on_ = ("x",)
        dataset_b = self.Dataset("B")
        window_a = PlotWindow()
        window_a._dataset_key = key_a
        window_a.param = param

        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        harness.fileTextbox = self.Field("database-b.db")
        harness.dataset_holder = registry_for(harness, {key_b: dataset_b})
        seed_run_selection(harness, dataset=None, dataset_key=None)
        harness.windows = [window_a]
        harness.spinBox = SpinBox()
        harness.status_messages = []
        harness.show_status = lambda *args: harness.status_messages.append(args)
        harness.show_error = lambda *args: self.fail("plot load failed")
        harness.post_admin = lambda: None
        opened = []
        harness.openWin = lambda *args, **kwargs: opened.append((args, kwargs))

        with patch("qplot.windows._plot_actions.plot1d", PlotWindow):
            harness.openPlot("shared-guid", params=[param], show=False)

        self.assertEqual(len(opened), 1)
        self.assertIs(opened[0][0][1], dataset_b)

    def test_open_plot_preserves_explicit_noncurrent_database_key(self):
        class Signal:
            def __init__(self):
                self.slots = []

            def connect(self, slot):
                self.slots.append(slot)

        class SpinBox:
            def value(self):
                return 1.0

        class plot1d:
            def __init__(
                self,
                dataset_key,
                param,
                _config,
                _thread_pool,
                dataset_holder,
                **_kwargs,
            ):
                self._dataset_key = dataset_key
                self.param = param
                self.dataset = dataset_holder[dataset_key].dataset
                self.closed = Signal()
                self.make_ds = Signal()
                self.previewTraceDropRequested = Signal()
                self.previewTracesDropRequested = Signal()
                self.get_mergables = Signal()
                self.remove_dataset = Signal()

        key_a = DatasetKey("database-a.db", "shared-guid")
        key_b = DatasetKey("database-b.db", "shared-guid")
        dataset_a = self.Dataset("A")
        dataset_b = self.Dataset("B")
        param = self.Param()
        param.depends_on = "x"
        param.depends_on_ = ("x",)

        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        harness.fileTextbox = self.Field(key_b.database_path)
        harness.spinBox = SpinBox()
        harness.config = object()
        harness.threadPool = object()
        harness.dataset_holder = registry_for(harness, {key_b: dataset_b})
        harness.windows = []
        seed_run_selection(harness, dataset=None, dataset_key=None)
        harness._load_dataset = lambda key: (
            dataset_a if key == key_a else self.fail(f"unexpected dataset load: {key}")
        )
        harness.post_admin = lambda: None
        harness.show_status = lambda *_args: None
        harness.show_error = lambda *_args: self.fail("plot load failed")

        with patch("qplot.windows._plot_actions.plot1d", plot1d):
            harness.openPlot(key_a, params=[param], show=False)

        self.assertEqual(len(harness.windows), 1)
        self.assertEqual(harness.windows[0]._dataset_key, key_a)
        self.assertIs(harness.windows[0].dataset, dataset_a)
        self.assertIs(harness.dataset_holder[key_a].dataset, dataset_a)
        self.assertIs(harness.dataset_holder[key_b].dataset, dataset_b)

    def test_same_label_plot_from_another_database_is_a_merge_candidate(self):
        class Combo:
            def __init__(self, text):
                self._text = text

            def currentText(self):
                return self._text

        key_a = DatasetKey("database-a.db", "shared-guid")
        key_b = DatasetKey("database-b.db", "shared-guid")
        param_a = self.Param()
        param_a.depends_on = "x"
        param_b = self.Param()
        param_b.depends_on = "x"

        target = plot1d.__new__(plot1d)
        target._trace_key = TraceKey(key_a, param_a.name)
        target.param = param_a
        target.label = "ID:1 signal"
        target.line = object()
        target.lines = {target.label: target.line}
        target.axis_dropdown = {"x": Combo("x"), "y": Combo("signal")}
        candidates = []
        target.update_line_picker = lambda wins: candidates.extend(wins)

        source = plot1d.__new__(plot1d)
        source._trace_key = TraceKey(key_b, param_b.name)
        source.param = param_b
        source.label = target.label
        source.axis_dropdown = {"x": Combo("x"), "y": Combo("signal")}

        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        harness.windows = [target, source]

        harness.get_1d_wins(target)

        self.assertEqual(candidates, [source])

    def test_sibling_heatmap_cuts_remain_distinct_merge_candidates(self):
        class Combo:
            def __init__(self, text):
                self._text = text

            def currentText(self):
                return self._text

        dataset_key = DatasetKey("database.db", "guid")

        target_param = self.Param()
        target_param.name = "line_signal"
        target_param.depends_on = "gate"
        target = plot1d.__new__(plot1d)
        target._trace_key = TraceKey(dataset_key, target_param.name)
        target.param = target_param
        target.label = "ID:1 line_signal"
        target.line = object()
        target.axis_dropdown = {
            "x": Combo("gate"),
            "y": Combo("line_signal"),
        }

        heatmap_param = self.Param()
        heatmap_param.name = "heatmap_signal"
        heatmap_param.depends_on = "gate, field"

        class sweeper:
            def __init__(self, sweep_id):
                self._trace_key = TraceKey(
                    dataset_key,
                    heatmap_param.name,
                    sweep_id=sweep_id,
                )
                self.param = heatmap_param
                self.label = f"ID:1 heatmap_signal [cut {sweep_id + 1}]"
                self.axis_options = {"x": target_param.depends_on}

        first_cut = sweeper(0)
        second_cut = sweeper(1)
        first_line = type("Line", (), {"from_win": first_cut})()
        target.lines = {
            target.label: target.line,
            first_cut._trace_key: first_line,
        }
        candidates = []
        target.update_line_picker = lambda wins: candidates.extend(wins)

        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        harness.windows = [target, first_cut, second_cut]

        harness.get_1d_wins(target)

        self.assertNotEqual(first_cut._trace_key, second_cut._trace_key)
        self.assertEqual(candidates, [second_cut])

    def test_closing_one_database_plot_keeps_other_database_handle(self):
        harness = type("Harness", (RunActionHost, PlotActionsMixin), {})()
        run_selection(harness)
        harness.config = self.Config()
        harness.status_messages = []
        harness.show_status = lambda message, timeout=5000: (
            harness.status_messages.append((message, timeout))
        )
        key_a = DatasetKey("database-a.db", "shared-guid")
        key_b = DatasetKey("database-b.db", "shared-guid")
        harness.dataset_holder = registry_for(harness, {key_a: self.Dataset("A")})
        handle_b = harness.dataset_holder.retain(key_b, self.Dataset("B"))
        window_a = type("Window", (), {"_dataset_key": key_a, "label": "A"})()
        window_b = type("Window", (), {"_dataset_key": key_b, "label": "B"})()
        harness.windows = [window_a, window_b]
        harness.post_admin = lambda: None

        harness.onClose(window_a)

        self.assertNotIn(key_a, harness.dataset_holder)
        self.assertIs(harness.dataset_holder[key_b], handle_b)
        self.assertEqual(harness.windows, [window_b])

    def test_database_a_plot_keeps_using_database_a_handle_after_switch(self):
        key_a = DatasetKey("database-a.db", "shared-guid")
        key_b = DatasetKey("database-b.db", "shared-guid")
        dataset_a = self.Dataset("A")
        dataset_b = self.Dataset("B")
        window = plotWidget.__new__(plotWidget)
        window._guid = key_a.guid
        window._dataset_key = key_a
        window._dataset_holder = {
            key_a: DatasetHandle(dataset_a),
            key_b: DatasetHandle(dataset_b),
        }

        self.assertIs(window.ds, dataset_a)

    def test_failed_plot_construction_does_not_publish_new_dataset(self):
        class Connection:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class Dataset:
            guid = "guid"

            def __init__(self):
                self.conn = Connection()

        class Harness(RunActionHost, PlotActionsMixin):
            def __init__(self):
                self.config = object()
                self.dataset_holder = registry_for(self)
                self.threadPool = object()
                self.windows = []
                self.fileTextbox = DatabaseAwareDatasetCacheTestCase.Field(
                    "database.db"
                )

        constructor_connections = []

        def failing_widget(*args, **kwargs):
            construction_holder = args[-1]
            key = DatasetKey("database.db", "guid")
            constructor_connections.append(construction_holder[key].dataset.conn)
            raise RuntimeError("plot construction failed")

        dataset = Dataset()
        harness = Harness()

        with self.assertRaisesRegex(RuntimeError, "plot construction failed"):
            harness.openWin(failing_widget, dataset, show=False)

        self.assertEqual(constructor_connections, [dataset.conn])
        self.assertFalse(dataset.conn.closed)
        self.assertEqual(harness.dataset_holder, {})
        self.assertEqual(harness.windows, [])

    def test_failed_plot_construction_closes_transient_loaded_connection(self):
        class Connection:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class Dataset:
            guid = "guid"

            def __init__(self):
                self.conn = Connection()

        class Harness(RunActionHost, PlotActionsMixin):
            def __init__(self):
                self.config = object()
                self.dataset_holder = registry_for(self)
                self.threadPool = object()
                self.windows = []

        def failing_widget(*args, **kwargs):
            raise RuntimeError("plot construction failed")

        dataset = Dataset()
        harness = Harness()
        dataset_key = DatasetKey("database.db", "guid")

        with (
            patch(
                "qplot.windows._plot_actions.load_by_guid_read_only",
                return_value=dataset,
            ),
            self.assertRaisesRegex(RuntimeError, "plot construction failed"),
        ):
            harness.openWin(failing_widget, dataset_key, show=False)

        self.assertTrue(dataset.conn.closed)
        self.assertEqual(harness.dataset_holder, {})
        self.assertEqual(harness.windows, [])


class DatabaseOpenDirectoryTestCase(unittest.TestCase):
    def test_database_open_directory_prefers_current_database_folder(self):
        class Field:
            def __init__(self, text):
                self._text = text

            def text(self):
                return self._text

        class FakeConfig:
            def __init__(self, default_path):
                self.default_path = default_path

            def get(self, key):
                if key == "file.default_load_path":
                    return self.default_path
                raise KeyError(key)

        class Harness:
            database_open_directory = main_window.MainWindow.database_open_directory

            def __init__(self, database_path, default_path):
                self.fileTextbox = Field(database_path)
                self.config = FakeConfig(default_path)

        with (
            tempfile.TemporaryDirectory() as current_dir,
            tempfile.TemporaryDirectory() as default_dir,
        ):
            database_path = str(Path(current_dir) / "current.db")
            Path(database_path).touch()

            harness = Harness(database_path, default_dir)

            self.assertEqual(harness.database_open_directory(), current_dir)

    def test_database_open_directory_falls_back_to_default_load_path(self):
        class Field:
            def text(self):
                return ""

        class FakeConfig:
            def __init__(self, default_path):
                self.default_path = default_path

            def get(self, key):
                if key == "file.default_load_path":
                    return self.default_path
                raise KeyError(key)

        class Harness:
            database_open_directory = main_window.MainWindow.database_open_directory

            def __init__(self, default_path):
                self.fileTextbox = Field()
                self.config = FakeConfig(default_path)

        with tempfile.TemporaryDirectory() as default_dir:
            harness = Harness(default_dir)

            self.assertEqual(harness.database_open_directory(), default_dir)


class OptionsMenuTestCase(unittest.TestCase):
    class FakeConfig:
        def get(self, key):
            if key == "user_preference.theme":
                return "light"
            raise KeyError(key)

    class Harness(qtw.QMainWindow):
        initMenu = main_window.MainWindow.initMenu
        sync_database_actions = main_window.MainWindow.sync_database_actions

        def __init__(self):
            super().__init__()
            self.config = OptionsMenuTestCase.FakeConfig()
            self.preview_size = 200
            self.close_database_commands = 0
            self.quit_commands = 0

        def refresh_recent_database_menu(self):
            pass

        def getfile(self):
            pass

        def open_database_location(self):
            pass

        def close_current_database(self):
            self.close_database_commands += 1

        def refresh_all(self):
            pass

        def open_bundled_test_database_csv_folder(self):
            pass

        def create_test_database_csv(self):
            pass

        def export_test_database_csv_collection(self):
            pass

        def export_selected_runs_csv(self):
            pass

        def show_csv_exports(self):
            pass

        def generate_test_database_from_csv(self):
            pass

        def closeAll(self):
            pass

        def quit_application(self):
            self.quit_commands += 1

        def restore_default_settings(self):
            pass

        def show_preferences_dialog(self):
            pass

    def test_main_options_menu_uses_preferences_for_shared_settings(self):
        window = self.Harness()

        try:
            window.initMenu()
            menus = {
                action.text().replace("&", ""): action.menu()
                for action in window.menuBar().actions()
            }
            option_texts = [
                action.text().replace("&", "")
                for action in menus["Settings"].actions()
                if not action.isSeparator()
            ]
            preferences_action = next(
                action
                for action in menus["Settings"].actions()
                if action.text().replace("&", "") == "Preferences…"
            )

            self.assertIn("Preferences…", option_texts)
            self.assertEqual(
                preferences_action.menuRole(),
                QtGui.QAction.MenuRole.PreferencesRole,
            )
            advanced = next(a.menu() for a in menus["Settings"].actions() if a.text() == "Advanced")
            self.assertIn("Reset all settings…", [a.text() for a in advanced.actions()])
            self.assertNotIn("Open Location", option_texts)
            self.assertNotIn("Theme", option_texts)
            self.assertNotIn("Preview Size", option_texts)
            self.assertNotIn("Confirm before closing all plot windows", option_texts)
            self.assertNotIn("Confirm before quit", option_texts)
        finally:
            window.deleteLater()

    def test_file_menu_exposes_test_data_generation_actions(self):
        window = self.Harness()

        try:
            window.initMenu()
            menus = {
                action.text().replace("&", ""): action.menu()
                for action in window.menuBar().actions()
            }
            file_menu = menus["File"]
            test_data_menu = next(
                action.menu()
                for action in file_menu.actions()
                if action.text().replace("&", "") == "Test data"
            )
            actions = [
                None if action.isSeparator() else (action.objectName(), action.text().replace("&", ""))
                for action in test_data_menu.actions()
            ]

            self.assertEqual(
                actions,
                [
                    ("generateTestDatabaseAction", "Generate test database…"),
                    None,
                    ("openBundledTestdataFolderAction", "Open template folder"),
                    ("createTestDatabaseCsvAction", "Save example CSV template…"),
                    ("exportTestDatabaseCsvCollectionAction", "Save bundled CSV templates…"),
                ],
            )
        finally:
            window.deleteLater()

    def test_file_menu_exposes_close_database_and_quit_commands(self):
        window = self.Harness()

        try:
            window.initMenu()
            file_menu = next(
                action.menu()
                for action in window.menuBar().actions()
                if action.text().replace("&", "") == "File"
            )
            actions = {
                action.text().replace("&", ""): action
                for action in file_menu.actions()
                if not action.isSeparator()
            }

            access_keys = [
                action.text().split("&", 1)[1][0].casefold()
                for action in file_menu.actions() if "&" in action.text()
            ]
            self.assertEqual(len(access_keys), len(set(access_keys)))
            close_shortcuts = command_spec("window.close").resolved_shortcuts()
            close_action = next(a for a in window.actions() if a.shortcuts() == close_shortcuts)
            self.assertNotIn(close_action, file_menu.actions())
            self.assertNotIn("Close window", actions)

            actions["Close database"].trigger()
            actions["Quit qPlot"].trigger()
            close_action.trigger()

            self.assertEqual(window.close_database_commands, 1)
            self.assertEqual(window.quit_commands, 2)
            self.assertEqual(
                actions["Quit qPlot"].shortcuts(),
                command_spec("app.quit").resolved_shortcuts(),
            )
        finally:
            window.deleteLater()


class CloseAllPlotsTestCase(unittest.TestCase):
    def test_close_current_database_closes_plots_before_database(self):
        calls = []

        class Field:
            def text(self):
                return "test.db"

        class Harness:
            close_current_database = main_window.MainWindow.close_current_database

            def __init__(self):
                self.fileTextbox = Field()

            def close_plot_windows(self, confirm=True, status=True):
                calls.append(("plots", confirm, status))
                return True

            def close_database(self, status=True):
                calls.append(("database", status))

            def show_status(self, message, timeout=5000):
                calls.append(("status", message, timeout))

        Harness().close_current_database()

        self.assertEqual(calls, [("plots", True, False), ("database", True)])

    def test_close_current_database_can_be_cancelled_with_plots_open(self):
        calls = []

        class Field:
            def text(self):
                return "test.db"

        class Harness:
            close_current_database = main_window.MainWindow.close_current_database

            def __init__(self):
                self.fileTextbox = Field()

            def close_plot_windows(self, confirm=True, status=True):
                calls.append(("plots", confirm, status))
                return False

            def close_database(self, status=True):
                raise AssertionError("Database should stay open after cancelling")

            def show_status(self, message, timeout=5000):
                calls.append(("status", message, timeout))

        Harness().close_current_database()

        self.assertEqual(
            calls,
            [
                ("plots", True, False),
                ("status", "Database close cancelled.", 3000),
            ],
        )

    def test_close_all_can_be_cancelled_when_warning_enabled(self):
        old_confirmation = main_window.ask_confirmation_with_dont_ask_again
        confirmation_keys = []
        closed = []

        class FakeConfig:
            def get(self, key):
                if key == CONFIRM_CLOSE_ALL_KEY:
                    return True
                raise KeyError(key)

        class FakeWindow:
            def close(self):
                closed.append(self)

        class Harness(PlotActionsMixin):
            closeAll = main_window.MainWindow.closeAll
            close_plot_windows = main_window.MainWindow.close_plot_windows

            def __init__(self):
                self.plot_launches = main_window.PlotLaunches(QtCore.QObject(), lambda: None)
                self.config = FakeConfig()
                self.windows = [FakeWindow()]
                self.status_messages = []

            def show_status(self, message, timeout=5000):
                self.status_messages.append((message, timeout))

        try:

            def fake_confirmation(window, title, message, config_key, *args):
                confirmation_keys.append(config_key)
                return qtw.QMessageBox.StandardButton.No

            main_window.ask_confirmation_with_dont_ask_again = fake_confirmation
            harness = Harness()
            harness.closeAll()
        finally:
            main_window.ask_confirmation_with_dont_ask_again = old_confirmation

        self.assertEqual(closed, [])
        self.assertEqual(confirmation_keys, [CONFIRM_CLOSE_ALL_KEY])
        self.assertEqual(
            harness.status_messages[-1][0], "Close all plot windows cancelled."
        )

    def test_close_all_without_warning_closes_each_window(self):
        closed = []

        class FakeConfig:
            def get(self, key):
                if key == CONFIRM_CLOSE_ALL_KEY:
                    return False
                raise KeyError(key)

        class FakeWindow:
            def close(self):
                closed.append(self)

        class Harness(PlotActionsMixin):
            closeAll = main_window.MainWindow.closeAll
            close_plot_windows = main_window.MainWindow.close_plot_windows

            def __init__(self):
                self.plot_launches = main_window.PlotLaunches(QtCore.QObject(), lambda: None)
                self.config = FakeConfig()
                self.windows = [FakeWindow(), FakeWindow()]
                self.status_messages = []

            def show_status(self, message, timeout=5000):
                self.status_messages.append((message, timeout))

        harness = Harness()
        harness.closeAll()

        self.assertEqual(closed, harness.windows)
        self.assertEqual(harness.status_messages[-1][0], "Closing plot windows...")

    def test_close_sweeps_from_plot_closes_matching_cut_windows(self):
        closed = []
        source_ds = object()
        source_param = object()

        class Plot:
            def __init__(self, ds, param):
                self.ds = ds
                self.param = param

        class sweeper:
            def __init__(self, ds, param, sweep_id):
                self.ds = ds
                self.param = param
                self.sweep_id = sweep_id

            def close(self):
                closed.append(self)

        class Harness:
            close_sweeps_from_plot = main_window.MainWindow.close_sweeps_from_plot

            def __init__(self, windows):
                self.windows = windows

        source = Plot(source_ds, source_param)
        target = sweeper(source_ds, source_param, 2)
        other_id = sweeper(source_ds, source_param, 3)
        other_plot = sweeper(object(), source_param, 2)
        harness = Harness([target, other_id, other_plot])

        harness.close_sweeps_from_plot(source, (2,))

        self.assertEqual(closed, [target])

    def test_confirmation_dialog_can_disable_future_warning_after_confirm(self):
        self.assertNotIn("exec", qtw.QMessageBox.__dict__)
        updates = []
        labels = []

        class FakeConfig:
            def update(self, key, value):
                updates.append((key, value))

        window = qtw.QMainWindow()
        window.config = FakeConfig()

        def fake_exec(box):
            labels.append(box.checkBox().text())
            box.checkBox().setChecked(True)
            return qtw.QMessageBox.StandardButton.Yes

        try:
            with patch.object(qtw.QMessageBox, "exec", fake_exec):
                reply = ask_confirmation_with_dont_ask_again(
                    window,
                    "Close All Plot Windows",
                    "Close 2 plot windows?",
                    CONFIRM_CLOSE_ALL_KEY,
                )
        finally:
            window.deleteLater()

        self.assertNotIn("exec", qtw.QMessageBox.__dict__)
        self.assertEqual(reply, qtw.QMessageBox.StandardButton.Yes)
        self.assertEqual(labels, [DO_NOT_ASK_AGAIN_LABEL])
        self.assertEqual(updates, [(CONFIRM_CLOSE_ALL_KEY, False)])

    def test_confirmation_dialog_cancel_does_not_disable_future_warning(self):
        self.assertNotIn("exec", qtw.QMessageBox.__dict__)
        updates = []

        class FakeConfig:
            def update(self, key, value):
                updates.append((key, value))

        window = qtw.QMainWindow()
        window.config = FakeConfig()

        def fake_exec(box):
            box.checkBox().setChecked(True)
            return qtw.QMessageBox.StandardButton.No

        try:
            with patch.object(qtw.QMessageBox, "exec", fake_exec):
                reply = ask_confirmation_with_dont_ask_again(
                    window,
                    "Confirm Exit",
                    "Are you sure you want to exit?",
                    CONFIRM_QUIT_KEY,
                )
        finally:
            window.deleteLater()

        self.assertNotIn("exec", qtw.QMessageBox.__dict__)
        self.assertEqual(reply, qtw.QMessageBox.StandardButton.No)
        self.assertEqual(updates, [])

    def test_close_event_can_disable_future_quit_warning_after_confirm(self):
        old_confirmation = main_window.ask_confirmation_with_dont_ask_again
        old_close_all_windows = qtw.QApplication.closeAllWindows
        confirmations = []
        closed_all_windows = []
        shutdown_order = []
        updates = []

        class FakeConfig:
            def __init__(self):
                self.values = {CONFIRM_QUIT_KEY: True}

            def get(self, key):
                return self.values[key]

            def update(self, key, value):
                updates.append((key, value))
                self.values[key] = value

        class Timer:
            def __init__(self):
                self.stopped = False

            def stop(self):
                self.stopped = True

        class Worker:
            def __init__(self):
                self.cancelled = False

            def cancel(self):
                self.cancelled = True

        class Preview:
            def __init__(self):
                self.shut_down = False

            def shutdown(self):
                self.shut_down = True

        class Event:
            def __init__(self):
                self.accepted = False
                self.ignored = False

            def accept(self):
                self.accepted = True

            def ignore(self):
                self.ignored = True

        class Harness(LoadObservations):
            closeEvent = main_window.MainWindow.closeEvent

            def __init__(self):
                run_selection(self)
                self.config = FakeConfig()
                self.startupDatabaseTimer = Timer()
                seed_load(self, worker=Worker())
                seed_load(self, generation=0)
                seed_load(self, active=True)
                seed_load(self, state=DatabaseLoadSession(
                    abspath="pending.db",
                    load_instance=database_instance("pending.db"),
                ))
                self.monitor = Timer()
                self.infoBox = type("InfoBox", (), {"preview": Preview()})()

            def close_plot_windows(self, confirm=True, status=True):
                shutdown_order.append(("plots", confirm, status))
                return True

            def finish_database_shutdown(self):
                shutdown_order.append(("database", False))

        def fake_confirmation(window, title, message, config_key, *args):
            confirmations.append((title, message, config_key))
            window.config.update(config_key, False)
            return qtw.QMessageBox.StandardButton.Yes

        try:
            main_window.ask_confirmation_with_dont_ask_again = fake_confirmation

            def close_all_windows():
                shutdown_order.append(("windows",))
                closed_all_windows.append(True)

            qtw.QApplication.closeAllWindows = close_all_windows
            harness = Harness()
            worker = harness._database_load_worker
            event = Event()

            attach_shutdown(harness)
            harness.closeEvent(event)
        finally:
            main_window.ask_confirmation_with_dont_ask_again = old_confirmation
            qtw.QApplication.closeAllWindows = old_close_all_windows

        self.assertTrue(event.accepted)
        self.assertFalse(event.ignored)
        self.assertEqual(
            confirmations,
            [("Confirm Exit", "Are you sure you want to exit?", CONFIRM_QUIT_KEY)],
        )
        self.assertEqual(updates, [(CONFIRM_QUIT_KEY, False)])
        self.assertTrue(harness.startupDatabaseTimer.stopped)
        self.assertTrue(worker.cancelled)
        self.assertFalse(harness._database_load_active)
        self.assertIsNone(harness._database_load_state)
        self.assertIsNone(harness._database_load_worker)
        self.assertTrue(harness.infoBox.preview.shut_down)
        self.assertTrue(harness.monitor.stopped)
        self.assertEqual(closed_all_windows, [True])
        self.assertEqual(
            shutdown_order,
            [
                ("plots", False, False),
                ("database", False),
                ("windows",),
            ],
        )

    def test_cancelled_quit_leaves_database_open(self):
        old_confirmation = main_window.ask_confirmation_with_dont_ask_again

        class FakeConfig:
            def get(self, key):
                return True

        class Event:
            accepted = False
            ignored = False

            def accept(self):
                self.accepted = True

            def ignore(self):
                self.ignored = True

        class Harness(LoadObservations):
            closeEvent = main_window.MainWindow.closeEvent

            def __init__(self):
                self.config = FakeConfig()

            def close_plot_windows(self, confirm=True, status=True):
                raise AssertionError("Plot windows should stay open after cancelling")

            def close_database(self, status=True):
                raise AssertionError("Database should stay open after cancelling")

        try:
            main_window.ask_confirmation_with_dont_ask_again = lambda *args, **kwargs: (
                qtw.QMessageBox.StandardButton.No
            )
            event = Event()
            harness = Harness()
            attach_shutdown(harness)
            harness.closeEvent(event)
        finally:
            main_window.ask_confirmation_with_dont_ask_again = old_confirmation

        self.assertFalse(event.accepted)
        self.assertTrue(event.ignored)

    def test_quit_application_closes_the_main_window(self):
        calls = []

        class Harness:
            quit_application = main_window.MainWindow.quit_application

            def close(self):
                calls.append("close")

        Harness().quit_application()

        self.assertEqual(calls, ["close"])

    def test_shutdown_waits_for_owned_pools_and_preview_workers(self):
        class Pool:
            def __init__(self, active):
                self.active = active

            def activeThreadCount(self):
                return self.active

        preview = type("Preview", (), {"_workers": {}})()
        harness = type(
            "Harness",
            (),
            {
                "threadPool": Pool(1),
                "infoBox": type("InfoBox", (), {"preview": preview})(),
            },
        )()

        self.assertTrue(
            attach_shutdown(harness).background_work_active()
        )

        harness.threadPool.active = 0
        preview._workers = {("generation", "guid"): object()}
        self.assertTrue(
            attach_shutdown(harness).background_work_active()
        )

        preview._workers = {}
        self.assertFalse(
            attach_shutdown(harness).background_work_active()
        )

    def test_shutdown_waits_for_retained_supervisor_resources(self):
        class Service:
            def __init__(self):
                self.resource_cleanup_pending = True

            def liveness(self):
                return type(
                    "Liveness",
                    (),
                    {
                        "dispatcher_alive": False,
                        "control_alive": False,
                        "helper_alive": False,
                        "resource_cleanup_pending": self.resource_cleanup_pending,
                        "outstanding_requests": 0,
                        "closed": True,
                    },
                )()

        service = Service()
        preview = type("Preview", (), {"_workers": {}})()
        harness = type(
            "Harness",
            (),
            {
                "database_read_services": lambda self: {service},
                "infoBox": type("InfoBox", (), {"preview": preview})(),
            },
        )()

        self.assertTrue(
            attach_shutdown(harness).background_work_active()
        )
        service.resource_cleanup_pending = False
        self.assertFalse(
            attach_shutdown(harness).background_work_active()
        )

    def test_shutdown_poll_does_not_wait_for_supervisor_close_lock(self):
        supervisor = TrustedLiveReaderSupervisor("not-opened.db")
        lock_held = threading.Event()
        release_lock = threading.Event()

        def hold_supervisor_lock():
            with supervisor._lock:
                lock_held.set()
                release_lock.wait(1.0)

        class Service:
            def liveness(self):
                snapshot = supervisor.resource_liveness()
                return SimpleNamespace(
                    dispatcher_alive=False,
                    control_alive=False,
                    helper_alive=snapshot.process_alive,
                    resource_cleanup_pending=snapshot.resources_owned,
                    outstanding_requests=0,
                    closed=snapshot.closed,
                )

        holder = threading.Thread(target=hold_supervisor_lock)
        holder.start()
        self.assertTrue(lock_held.wait(1.0))
        harness = SimpleNamespace(
            database_read_services=lambda: {Service()},
            infoBox=SimpleNamespace(preview=SimpleNamespace(_workers={})),
        )
        started = time.monotonic()
        try:
            active = attach_shutdown(harness).background_work_active()
            elapsed = time.monotonic() - started
        finally:
            release_lock.set()
            holder.join(timeout=1.0)
            supervisor.close()

        self.assertLess(elapsed, 0.25)
        self.assertFalse(holder.is_alive())
        self.assertTrue(active)

    def test_shutdown_cancels_all_plot_workers_and_drains_queued_work(self):
        class Worker:
            def __init__(self):
                self.cancelled = False

            def cancel(self):
                self.cancelled = True

        class Pool:
            def __init__(self):
                self.cleared = False

            def clear(self):
                self.cleared = True

        active_worker = Worker()
        queued_worker = Worker()
        harness = type(
            "Harness",
            (),
            {
                "_plot_workers": {active_worker, queued_worker},
                "windows": [type("Window", (), {"worker": active_worker})()],
                "threadPool": Pool(),
            },
        )()

        attach_shutdown(harness).resources.cancel_plot_work()

        self.assertTrue(active_worker.cancelled)
        self.assertTrue(queued_worker.cancelled)
        self.assertFalse(harness.threadPool.cleared)

    def test_deferred_shutdown_finishes_after_workers_return(self):
        old_close_all_windows = qtw.QApplication.closeAllWindows
        closed = []

        class Timer:
            stopped = False

            def stop(self):
                self.stopped = True

        class Harness:
            _finish_deferred_shutdown = main_window.MainWindow._finish_deferred_shutdown

            def __init__(self):
                self._shutdown_timer = Timer()
                self.infoBox = type(
                    "InfoBox",
                    (),
                    {"preview": type("Preview", (), {"_workers": {}})()},
                )()

        try:
            qtw.QApplication.closeAllWindows = lambda: closed.append(True)
            harness = Harness()
            attach_shutdown(harness, waiting=True)
            harness._finish_deferred_shutdown()
        finally:
            qtw.QApplication.closeAllWindows = old_close_all_windows

        self.assertTrue(harness._shutdown_timer.stopped)
        self.assertFalse(harness._shutdown.waiting)
        self.assertTrue(harness._shutdown.ready)
        self.assertEqual(closed, [True])

    def test_confirmation_options_use_shared_labels_and_config_keys(self):
        updates = []

        class FakeConfig:
            values = {
                "user_preference.confirm_close_all": True,
                "user_preference.confirm_close": False,
            }

            def get(self, key):
                return self.values[key]

            def update(self, key, value):
                updates.append((key, value))
                self.values[key] = value

        window = qtw.QMainWindow()
        window.config = FakeConfig()
        menu = qtw.QMenu(window)

        try:
            add_confirmation_options(window, menu)
            actions = [action for action in menu.actions() if not action.isSeparator()]

            self.assertEqual(
                [action.text() for action in actions],
                [
                    "Confirm before closing all plot windows",
                    "Confirm before quit",
                ],
            )
            self.assertTrue(actions[0].isChecked())
            self.assertFalse(actions[1].isChecked())

            actions[0].setChecked(False)
            actions[1].setChecked(True)

            self.assertEqual(
                updates,
                [
                    ("user_preference.confirm_close_all", False),
                    ("user_preference.confirm_close", True),
                ],
            )
        finally:
            window.deleteLater()

    def test_restore_defaults_option_requests_main_window_reset(self):
        called = []
        window = qtw.QMainWindow()
        window.restore_default_settings = lambda: called.append(True)
        menu = qtw.QMenu(window)

        try:
            action = add_restore_defaults_option(window, menu)
            self.assertEqual(action.text(), "Reset all settings…")

            action.trigger()

            self.assertEqual(called, [True])
        finally:
            window.deleteLater()

    def test_restore_default_settings_can_be_cancelled(self):
        old_question = main_window.confirm_action

        class FakeConfig:
            def __init__(self):
                self.reset_called = False

            def reset_to_defaults(self):
                self.reset_called = True

        class Harness:
            restore_default_settings = main_window.MainWindow.restore_default_settings

            def __init__(self):
                self.config = FakeConfig()
                self.status_messages = []

            def close_plot_windows(self, confirm=True, status=True):
                raise AssertionError("Plot windows should not close after cancelling")

            def close_database(self, status=True):
                raise AssertionError("Database should not close after cancelling")

            def apply_current_settings(self):
                raise AssertionError("Settings should not be applied after cancelling")

            def show_status(self, message, timeout=5000):
                self.status_messages.append((message, timeout))

        try:
            main_window.confirm_action = lambda *args, **kwargs: (
                False
            )
            harness = Harness()
            self.assertFalse(harness.restore_default_settings())
        finally:
            main_window.confirm_action = old_question

        self.assertFalse(harness.config.reset_called)
        self.assertEqual(harness.status_messages[-1][0], "Settings reset cancelled.")

    def test_restore_default_settings_resets_and_applies_defaults(self):
        old_question = main_window.confirm_action
        questions = []

        class FakeConfig:
            def __init__(self):
                self.reset_called = False

            def reset_to_defaults(self):
                self.reset_called = True

        class Harness:
            restore_default_settings = main_window.MainWindow.restore_default_settings

            def __init__(self):
                self.config = FakeConfig()
                self.applied = False
                self.closed_plots = []
                self.closed_database = []
                self.status_messages = []
                self.recentDatabaseNotice = Mock()
                self.refresh_recent_database_menu = Mock()

            def close_plot_windows(self, confirm=True, status=True):
                self.closed_plots.append((confirm, status))

            def close_database(self, status=True):
                self.closed_database.append(status)

            def apply_current_settings(self):
                self.applied = True

            def show_status(self, message, timeout=5000):
                self.status_messages.append((message, timeout))

        try:

            def answer_yes(*args, **kwargs):
                questions.append((args, kwargs))
                return True

            main_window.confirm_action = answer_yes
            harness = Harness()
            harness.restore_default_settings()
        finally:
            main_window.confirm_action = old_question

        self.assertTrue(harness.config.reset_called)
        self.assertTrue(harness.applied)
        self.assertEqual(harness.closed_plots, [(False, False)])
        self.assertEqual(harness.closed_database, [False])
        self.assertEqual(harness.status_messages[-1][0], "Settings reset to defaults.")
        self.assertIn("close the current database", questions[0][0][2])
        self.assertIn("all plot windows", questions[0][0][2])

    def test_close_database_clears_loaded_database_state(self):
        class Field:
            def __init__(self, text=""):
                self.value = text

            def setText(self, text):
                self.value = text

            def text(self):
                return self.value

        class Timer:
            def __init__(self):
                self.stopped = False

            def stop(self):
                self.stopped = True

        class RunList:
            def __init__(self):
                self.signals_blocked = None
                self.cleared = False
                self.selection_cleared = False
                self.scrolled = False
                self.watching = ["run"]
                self.maxRunId = 123

            def blockSignals(self, blocked):
                self.signals_blocked = blocked

            def clearSelection(self):
                self.selection_cleared = True

            def clear(self):
                self.cleared = True
                self.watching = []
                self.maxRunId = 0

            def scrollToTop(self):
                self.scrolled = True

            def topLevelItemCount(self):
                return 0

        class EmptyState:
            def __init__(self):
                self.visible = None

            def setVisible(self, visible):
                self.visible = visible

        class Preview:
            def __init__(self):
                self.database_path = ""
                self.database_runs = None

            def set_database_runs(self, database_path, runs):
                self.database_path = database_path
                self.database_runs = (database_path, runs)

        class InfoBox:
            def __init__(self):
                self.preview = Preview()
                self.cleared = False
                self.scrolled = False

            def clear(self):
                self.cleared = True

            def scrollToTop(self):
                self.scrolled = True

        class Harness(database_actions.DatabaseActionsMixin, RunActionHost):
            _sync_empty_state = main_window.MainWindow._sync_empty_state

            def __init__(self):
                self.monitor = Timer()
                self.fileTextbox = Field("test.db")
                self.run_idBox = Field("7")
                self.measurementBox = Field("x")
                self.connection = Mock()
                dataset = SimpleNamespace(conn=self.connection)
                key = DatasetKey("test.db", "guid")
                seed_run_selection(
                    self, run_id=7, dataset=dataset, dataset_key=key,
                    close_dataset=lambda ds, *, context: self.dataset_holder.close_unowned(ds, context=context),
                )
                self.localLastFile = "test.db"
                self.timer = QtCore.QTimer()
                self.dataset_holder = registry_for(self, {key: dataset}, timer_factory=lambda: self.timer)
                self.dataset_holder.release(key, lambda: 60)
                self.reader_retirement = database_actions.ReaderRetirement(
                    self.dataset_holder.retains_service, QtCore.QTimer(),
                )
                self.RunList = RunList()
                self.infoBox = InfoBox()
                self.emptyStateFrame = EmptyState()

            def show_status(self, message, timeout=5000):
                raise AssertionError("Status should not be shown when disabled")

        harness = Harness()
        self.assertTrue(harness.timer.isActive())
        seed_load(harness)

        harness.close_database(status=False)

        self.assertTrue(harness.monitor.stopped)
        self.assertEqual(harness.fileTextbox.text(), "")
        self.assertEqual(harness.run_idBox.text(), "")
        self.assertEqual(harness.measurementBox.text(), "*")
        self.assertIsNone(harness.run_selection.run_id)
        self.assertIsNone(harness.run_selection.dataset)
        self.assertIsNone(harness.localLastFile)
        self.assertFalse(harness.timer.isActive())
        harness.connection.close.assert_called_once_with()
        self.assertEqual(harness.dataset_holder, {})
        self.assertTrue(harness.RunList.selection_cleared)
        self.assertTrue(harness.RunList.cleared)
        self.assertEqual(harness.RunList.watching, [])
        self.assertEqual(harness.RunList.maxRunId, 0)
        self.assertTrue(harness.infoBox.cleared)
        self.assertEqual(harness.infoBox.preview.database_runs, ("", {}))
        self.assertTrue(harness.emptyStateFrame.visible)


class DatabaseAccessProbeTestCase(unittest.TestCase):
    def test_database_access_error_returns_none_for_readable_database(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = str(Path(temp_dir) / "readable.db")
            conn = sqlite3.connect(database_path)
            try:
                conn.execute("PRAGMA user_version")
            finally:
                conn.close()

            self.assertIsNone(database_module.database_access_error(database_path))

    def test_database_access_error_reports_timeout(self):
        old_run = database_module.subprocess.run

        def run(*args, **kwargs):
            raise database_module.subprocess.TimeoutExpired(
                cmd=args[0],
                timeout=kwargs["timeout"],
            )

        database_module.subprocess.run = run
        try:
            error = database_module.database_access_error("locked.db", timeout=0.5)
        finally:
            database_module.subprocess.run = old_run

        self.assertIn("Timed out after 0.5 s", error)
        self.assertIn("locked", error)

    def test_structured_access_error_parser_skips_invalid_later_markers(self):
        prefix = database_module._DATABASE_ACCESS_ERROR_PREFIX
        output = "\n".join(
            (
                prefix + '{"type":"ExpectedError","message":"useful details"}',
                prefix + "null",
                prefix + "{malformed",
            )
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "probe.db"
            path.touch()
            reply = SimpleNamespace(returncode=1, stderr=output, stdout="")
            with patch.object(database_module.subprocess, "run", return_value=reply):
                error = database_module.database_access_error(str(path))

        self.assertEqual(str(error), "useful details")
        self.assertEqual(error.error_type, "ExpectedError")


class DatabaseLoadUiTestCase(unittest.TestCase):
    class Field:
        def __init__(self, text=""):
            self.value = text
            self.signals_blocked = False

        def setText(self, text):
            self.value = text

        def text(self):
            return self.value

        def blockSignals(self, blocked):
            previous = self.signals_blocked
            self.signals_blocked = blocked
            return previous

    class Button:
        def __init__(self):
            self.enabled = True
            self.visible = True

        def setEnabled(self, enabled):
            self.enabled = enabled

        def setVisible(self, visible):
            self.visible = visible

    class Frame:
        def __init__(self):
            self.visible = False

        def setVisible(self, visible):
            self.visible = visible

    class SpinBox:
        def __init__(self, value=1.5):
            self._value = value

        def value(self):
            return self._value

        def setValue(self, value):
            self._value = value

    class Label:
        def __init__(self):
            self.text = ""
            self.tooltip = ""

        def setText(self, text):
            self.text = text

        def setToolTip(self, tooltip):
            self.tooltip = tooltip

    class Timer:
        def __init__(self):
            self.started = []
            self.stopped = False

        def start(self, interval):
            self.started.append(interval)

        def stop(self):
            self.stopped = True

    class RunList(PreviewPublicationGate):
        def __init__(self):
            self.runs = {}
            self.signals_blocked = False
            self.selection_cleared = False
            self.scrolled = False
            self.watching = ["old"]
            self.maxRunId = 9
            self.selected_ids = [8]
            self.visible_ids = [9, 7, 6]

        def clearSelection(self):
            self.selection_cleared = True

        def blockSignals(self, blocked):
            previous = self.signals_blocked
            self.signals_blocked = blocked
            return previous

        def clear(self):
            self.runs = {}
            self.watching = []
            self.maxRunId = 0

        def addRuns(self, runs, *, continue_loading=None):
            if callable(continue_loading) and not continue_loading():
                return False
            self.runs = runs
            self.maxRunId = max(runs, default=0)
            return True

        def scrollToTop(self):
            self.scrolled = True

        def topLevelItemCount(self):
            return len(self.runs)

        def all_run_metadata(self):
            return self.runs

        def selected_run_ids(self):
            return list(self.selected_ids)

        def visible_run_ids(self):
            return list(self.visible_ids)

    class Preview:
        def __init__(self):
            self.database_path = ""
            self.database_runs = None

        def set_database_runs(self, database_path, runs):
            self.database_path = database_path
            self.database_runs = (database_path, runs)

        def has_database(self, database_path):
            return (
                self.database_runs is not None
                and self.database_runs[0] == database_path
            )

    class InfoBox:
        def __init__(self):
            self.preview = DatabaseLoadUiTestCase.Preview()
            self.cleared = False
            self.database_cache_cleared = False
            self.scrolled = False

        def clear(self):
            self.cleared = True

        def clear_database_cache(self):
            self.database_cache_cleared = True

        def scrollToTop(self):
            self.scrolled = True

    class Worker:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    class ThreadPool:
        def __init__(self):
            self.started = []

        def start(self, worker):
            self.started.append(worker)

    class Config:
        def __init__(self, values=None):
            self.values = {"file.recent_file_paths": []}
            self.values.update(values or {})

        def get(self, key):
            if key == "runtime_settings.cloud_sync_timeout":
                return 30
            return self.values[key]

    class Harness(database_actions.DatabaseActionsMixin, RunActionHost, QtCore.QObject):
        def apply_database_availability(self, *, reads_enabled, generation_enabled):
            for button in (self.refreshDatabaseButton, self.databaseInfoButton):
                button.setEnabled(reads_enabled)

        _sync_empty_state = main_window.MainWindow._sync_empty_state
        _sync_no_database_empty_state = (
            main_window.MainWindow._sync_no_database_empty_state
        )
        _sync_loaded_empty_state = main_window.MainWindow._sync_loaded_empty_state
        _set_empty_state_button_visible = (
            main_window.MainWindow._set_empty_state_button_visible
        )
        _loaded_empty_database_detail = (
            main_window.MainWindow._loaded_empty_database_detail
        )
        _current_refresh_interval = main_window.MainWindow._current_refresh_interval
        _apply_refresh_interval = main_window.MainWindow._apply_refresh_interval
        _update_automatic_refresh_timer = main_window.MainWindow._update_automatic_refresh_timer
        _update_refresh_state_label = main_window.MainWindow._update_refresh_state_label
        _committed_refresh_database_instance = main_window.MainWindow._committed_refresh_database_instance
        _automatic_refresh_should_run = main_window.MainWindow._automatic_refresh_should_run

        def __init__(self):
            super().__init__()
            seed_load(self, generation=2)
            seed_load(self, active=False)
            seed_load(self, state=None)
            seed_load(self, worker=None)
            advance_to(detail_channel(self).fence, 4)
            detail_channel(self).active = False
            detail_channel(self).worker = None
            advance_to(detail_channel(self, True).fence, 6)
            detail_channel(self, True).active = False
            detail_channel(self, True).worker = None
            self.fileTextbox = DatabaseLoadUiTestCase.Field()
            self.run_idBox = DatabaseLoadUiTestCase.Field()
            self.measurementBox = DatabaseLoadUiTestCase.Field()
            seed_run_selection(self, run_id=3, dataset=object())
            self.RunList = DatabaseLoadUiTestCase.RunList()
            self.infoBox = DatabaseLoadUiTestCase.InfoBox()
            self.monitor = DatabaseLoadUiTestCase.Timer()
            self.loadDatabaseButton = DatabaseLoadUiTestCase.Button()
            self.refreshDatabaseButton = DatabaseLoadUiTestCase.Button()
            self.databaseInfoButton = DatabaseLoadUiTestCase.Button()
            self.openDatabaseFolderButton = DatabaseLoadUiTestCase.Button()
            self.databaseLoadFrame = DatabaseLoadUiTestCase.Frame()
            self.databaseLoadLabel = DatabaseLoadUiTestCase.Label()
            self.emptyStateFrame = DatabaseLoadUiTestCase.Frame()
            self.emptyStateTitle = DatabaseLoadUiTestCase.Label()
            self.emptyStateDetail = DatabaseLoadUiTestCase.Label()
            self.emptyStateRefreshButton = DatabaseLoadUiTestCase.Button()
            self.emptyStateHelpButton = DatabaseLoadUiTestCase.Button()
            self.spinBox = DatabaseLoadUiTestCase.SpinBox()
            self.config = DatabaseLoadUiTestCase.Config()
            self.databaseLoadThreadPool = DatabaseLoadUiTestCase.ThreadPool()
            self.dataset_holder = registry_for(self)
            self.reader_retirement = database_actions.ReaderRetirement(
                self.dataset_holder.retains_service, QtCore.QTimer(self),
            )
            self.localLastFile = None
            self.startup_database_path = None
            self.status_messages = []
            self.error_messages = []
            self.remembered_databases = []
            self.detail_loads = []
            self.invalidated = []

        def pause_automatic_refresh(self):
            self.monitor.stop()

        def _invalidate_database_runtime_state(self, source):
            self.invalidated.append(source)

        def _cancel_plot_work(self):
            pass

        def show_status(self, message, timeout=5000):
            self.status_messages.append((message, timeout))

        def show_error(self, title, message, details=None):
            self.error_messages.append((title, message, details))

        def select_default_run(self):
            self.database_at_default_selection = get_DB_location()

        def remember_loaded_database(self, database_path):
            self.remembered_databases.append(database_path)

        def _start_database_detail_load(self, database_path, runs):
            self.detail_loads.append((database_path, runs))

    @staticmethod
    def _database_view(harness):
        return {
            "path": harness.fileTextbox.text(),
            "run_id": harness.run_idBox.text(),
            "measurement": harness.measurementBox.text(),
            "selected_run_id": harness.run_selection.run_id,
            "dataset": harness.run_selection.dataset,
            "runs": harness.RunList.runs,
            "selected_ids": harness.RunList.selected_ids,
            "selection_cleared": harness.RunList.selection_cleared,
            "run_list_signals_blocked": harness.RunList.signals_blocked,
            "run_id_signals_blocked": harness.run_idBox.signals_blocked,
            "watching": harness.RunList.watching,
            "max_run_id": harness.RunList.maxRunId,
            "previews": harness.infoBox.preview.database_runs,
            "info_cleared": harness.infoBox.cleared,
            "monitor_stopped": harness.monitor.stopped,
            "detail_worker": detail_channel(harness).worker,
            "detail_active": detail_channel(harness).active,
            "expensive_detail_worker": detail_channel(harness, True).worker,
            "expensive_detail_active": detail_channel(harness, True).active,
        }

    def _active_database_harness(self):
        old_runs = {5: {"guid": "guid-5", "run_timestamp": 123.0}}
        harness = self.Harness()
        harness.fileTextbox.setText("database-a.db")
        harness.run_idBox.setText("5")
        harness.measurementBox.setText("signal")
        seed_run_selection(harness, run_id=5, dataset=object())
        harness.RunList.runs = old_runs
        harness.RunList.selected_ids = [5]
        harness.infoBox.preview.set_database_runs("database-a.db", old_runs)
        detail_channel(harness).active = True
        detail_channel(harness).worker = self.Worker()
        detail_channel(harness, True).active = True
        detail_channel(harness, True).worker = self.Worker()
        return harness

    def test_current_view_remains_unchanged_while_another_database_is_pending(self):
        active_database = get_DB_location()
        set_qcodes_database_location("database-a.db")
        try:
            harness = self._active_database_harness()
            previous_view = self._database_view(harness)

            self.assertTrue(harness.load_file("database-b.db"))

            expected_view = dict(previous_view)
            # A pending load intentionally pauses automatic refresh, while
            # preserving the visible committed database view.
            expected_view["monitor_stopped"] = True
            self.assertEqual(self._database_view(harness), expected_view)
            self.assertEqual(get_DB_location(), "database-a.db")
            self.assertTrue(harness._database_load_active)
            self.assertEqual(harness._database_load_state.abspath, "database-b.db")
            self.assertEqual(len(harness.databaseLoadThreadPool.started), 1)
            self.assertFalse(harness.loadDatabaseButton.enabled)
            self.assertFalse(harness.refreshDatabaseButton.enabled)
            self.assertFalse(harness.databaseInfoButton.enabled)
            self.assertFalse(harness.openDatabaseFolderButton.enabled)
        finally:
            set_qcodes_database_location(active_database)

    def test_database_without_stable_identity_is_rejected_before_loading(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "unidentifiable.db"
            database_path.write_bytes(b"database")
            harness = self.Harness()
            unavailable = DatabaseInstance(
                logical_path=str(database_path),
                resolved_path=str(database_path.resolve()),
                identity=None,
            )

            with patch.object(
                database_actions,
                "database_instance",
                return_value=unavailable,
            ):
                self.assertFalse(harness.load_file(str(database_path)))

            self.assertEqual(harness.databaseLoadThreadPool.started, [])
            self.assertEqual(
                harness.error_messages[-1][0],
                "Database Identity Unavailable",
            )

    def test_symlink_replacement_during_load_retries_without_committing_stale_runs(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target_a = root / "target-a.db"
            target_b = root / "target-b.db"
            view_path = root / "view.db"
            next_link = root / "next-view.db"
            target_a.write_bytes(b"a")
            target_b.write_bytes(b"b")
            try:
                view_path.symlink_to(target_a)
                next_link.symlink_to(target_b)
            except OSError as error:
                self.skipTest(f"This platform cannot create symlinks: {error}")

            harness = self.Harness()
            self.assertTrue(harness.load_file(str(view_path)))
            generation = harness.database_load_generation
            stale_runs = {1: {"guid": "stale-guid"}}
            os.replace(next_link, view_path)

            with patch.object(
                database_actions.QtCore.QTimer,
                "singleShot",
                side_effect=lambda _delay, callback: callback(),
            ):
                harness.database_load_finished(
                    generation,
                    str(view_path),
                    stale_runs,
                    None,
                )

            self.assertTrue(harness._database_load_active)
            self.assertEqual(len(harness.databaseLoadThreadPool.started), 2)
            self.assertEqual(harness.RunList.runs, {})
            self.assertEqual(
                harness._database_load_state.load_instance.resolved_path,
                canonical_database_path(target_b),
            )

    def test_existing_qcodes_database_is_not_displayed_before_it_is_loaded(self):
        class Harness(qtw.QMainWindow):
            load_database_path = lambda *_args: True
            copy_database_path = lambda *_args: None
            show_database_info = lambda *_args: None
            getfile = lambda *_args: None
            open_database_location = lambda *_args: None
            cancel_database_load = lambda *_args: None

            def __init__(self):
                super().__init__()
                self.closeAllPlotsButton = qtw.QToolButton()

        active_database = get_DB_location()
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            set_qcodes_database_location(database.name)
            harness = Harness()
            try:
                main_window.MainWindow.initFile(harness)
                self.assertEqual(harness.fileTextbox.text(), "")
            finally:
                harness.deleteLater()
                set_qcodes_database_location(active_database)

    def test_startup_first_recent_file_equal_to_qcodes_database_starts_worker(self):
        active_database = get_DB_location()
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            database_path = os.path.abspath(database.name)
            set_qcodes_database_location(database_path)
            try:
                harness = self.Harness()
                harness.config = self.Config(
                    {
                        "file.recent_file_paths": [database_path],
                    }
                )

                self.assertTrue(harness.load_startup_database())

                self.assertEqual(harness.fileTextbox.text(), "")
                self.assertTrue(harness._database_load_active)
                self.assertEqual(harness._database_load_state.abspath, database_path)
                self.assertEqual(len(harness.databaseLoadThreadPool.started), 1)
            finally:
                set_qcodes_database_location(active_database)

    def test_startup_uses_existing_qcodes_database_without_recent_files(self):
        active_database = get_DB_location()
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            database_path = os.path.abspath(database.name)
            set_qcodes_database_location(database_path)
            try:
                harness = self.Harness()

                self.assertTrue(harness.load_startup_database())

                self.assertEqual(harness._database_load_state.abspath, database_path)
                self.assertEqual(len(harness.databaseLoadThreadPool.started), 1)
            finally:
                set_qcodes_database_location(active_database)

    def test_startup_missing_first_recent_file_falls_back_to_qcodes_database(self):
        active_database = get_DB_location()
        with tempfile.TemporaryDirectory() as temp_dir:
            qcodes_database = Path(temp_dir) / "qcodes.db"
            qcodes_database.touch()
            missing_database = Path(temp_dir) / "missing.db"
            set_qcodes_database_location(str(qcodes_database))
            try:
                harness = self.Harness()
                harness.config = self.Config(
                    {"file.recent_file_paths": [str(missing_database)]}
                )

                self.assertTrue(harness.load_startup_database())

                self.assertEqual(
                    harness._database_load_state.abspath,
                    str(qcodes_database),
                )
            finally:
                set_qcodes_database_location(active_database)

    def test_explicit_startup_database_takes_precedence_over_fallbacks(self):
        active_database = get_DB_location()
        with tempfile.TemporaryDirectory() as temp_dir:
            startup_database = Path(temp_dir) / "startup.db"
            recent_database = Path(temp_dir) / "recent.db"
            qcodes_database = Path(temp_dir) / "qcodes.db"
            for database in (startup_database, recent_database, qcodes_database):
                database.touch()
            set_qcodes_database_location(str(qcodes_database))
            try:
                harness = self.Harness()
                harness.startup_database_path = str(startup_database)
                harness.config = self.Config(
                    {"file.recent_file_paths": [str(recent_database)]}
                )

                self.assertTrue(harness.load_startup_database())

                self.assertEqual(
                    harness._database_load_state.abspath,
                    str(startup_database),
                )
            finally:
                set_qcodes_database_location(active_database)

    def test_invalid_explicit_startup_database_does_not_fall_back(self):
        active_database = get_DB_location()
        with tempfile.TemporaryDirectory() as temp_dir:
            missing_database = Path(temp_dir) / "missing.db"
            qcodes_database = Path(temp_dir) / "qcodes.db"
            qcodes_database.touch()
            set_qcodes_database_location(str(qcodes_database))
            try:
                harness = self.Harness()
                harness.startup_database_path = str(missing_database)

                self.assertFalse(harness.load_startup_database())

                self.assertEqual(harness.databaseLoadThreadPool.started, [])
                self.assertEqual(harness.error_messages[0][0], "Database Load Failed")
                self.assertEqual(harness.error_messages[0][2], str(missing_database))
            finally:
                set_qcodes_database_location(active_database)

    def test_unverifiable_wal_load_shows_actionable_error(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            database_path = os.path.abspath(database.name)
            harness = self.Harness()
            self.assertTrue(harness.load_file(database_path))
            error = UnverifiableDatabaseWalError(
                "Standard SQLite WAL files contain no main-file lineage "
                "identifier; close every owning writer cleanly, then refresh."
            )

            harness.database_load_finished(
                harness.database_load_generation,
                database_path,
                {},
                error,
            )

        self.assertEqual(len(harness.error_messages), 1)
        title, message, details = harness.error_messages[0]
        self.assertEqual(title, "Unverifiable Database WAL")
        self.assertIn("Close every owning QCoDeS/SQLite connection", message)
        self.assertIn("retry loading the database", message)
        self.assertEqual(details, str(error))

    def test_successful_startup_load_commits_complete_database_view(self):
        active_database = get_DB_location()
        runs = {9: {"guid": "guid-9", "run_timestamp": 456.0}}
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            database_path = os.path.abspath(database.name)
            set_qcodes_database_location(database_path)
            try:
                harness = self.Harness()
                harness.config = self.Config(
                    {
                        "file.recent_file_paths": [database_path],
                    }
                )

                self.assertTrue(harness.load_startup_database())
                generation = harness.database_load_generation
                harness.database_load_finished(
                    generation,
                    database_path,
                    runs,
                    None,
                )

                self.assertEqual(harness.fileTextbox.text(), database_path)
                self.assertEqual(harness.RunList.runs, runs)
                self.assertEqual(
                    harness.infoBox.preview.database_runs,
                    (database_path, runs),
                )
                self.assertEqual(harness.detail_loads, [(database_path, runs)])
                self.assertEqual(harness.monitor.started, [1500])
            finally:
                set_qcodes_database_location(active_database)

    def test_committed_empty_database_uses_already_loaded_shortcut(self):
        active_database = get_DB_location()
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            database_path = os.path.abspath(database.name)
            try:
                harness = self.Harness()
                self.assertTrue(harness.load_database_path(database_path))
                generation = harness.database_load_generation
                harness.database_load_finished(generation, database_path, {}, None)
                started_workers = list(harness.databaseLoadThreadPool.started)

                self.assertTrue(harness.load_database_path(database_path))

                self.assertEqual(
                    harness.databaseLoadThreadPool.started,
                    started_workers,
                )
                self.assertIn(
                    "Database is already loaded", harness.status_messages[-1][0]
                )
            finally:
                set_qcodes_database_location(active_database)

    def test_generation_reserves_output_without_releasing_an_unrelated_view(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as output:
            harness = self.Harness()
            harness.fileTextbox.setText("unrelated.db")
            job = harness.database_generation
            token = job.begin(output.name)

            self.assertFalse(harness.load_file(output.name))
            self.assertFalse(harness.databaseLoadThreadPool.started)
            self.assertIsNone(job.replacement)
            self.assertFalse(job.blocks(harness.fileTextbox.text()))

            job.finish(token, replaced=False, guarded=False)
            self.assertFalse(job.blocks(output.name))

    def test_generation_gate_blocks_released_same_file_reload(self):
        active_database = get_DB_location()
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            database_path = os.path.abspath(database.name)
            runs = {5: {"guid": "guid-5", "run_timestamp": 123.0}}
            try:
                harness = self.Harness()
                self.assertTrue(harness.load_database_path(database_path))
                generation = harness.database_load_generation
                harness.database_load_finished(
                    generation,
                    database_path,
                    runs,
                    None,
                )
                started_workers = len(harness.databaseLoadThreadPool.started)

                harness.database_generation.begin(database_path)
                harness._prepare_test_database_replacement(database_path)
                self.assertEqual(harness.RunList.runs, {})

                self.assertFalse(harness.load_file(database_path))
                self.assertFalse(harness.load_file(database_path, generation_recovery=True))

                self.assertFalse(harness._database_load_active)
                self.assertEqual(
                    len(harness.databaseLoadThreadPool.started),
                    started_workers,
                )
                self.assertIn(
                    "test-database generation",
                    harness.status_messages[-1][0],
                )
            finally:
                set_qcodes_database_location(active_database)

    def test_cancelled_generation_recovery_does_not_restart_the_same_load(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            path = os.path.abspath(database.name)
            harness = self.Harness()
            harness.fileTextbox.setText(path)
            retained_key = DatasetKey("unrelated.db", "retained")
            reader = Mock()
            dataset = SimpleNamespace(service=reader)
            harness.dataset_holder.retain(retained_key, dataset)
            harness.retire_database_reader(reader)
            job = harness.database_generation
            token = job.begin(path)
            harness._prepare_test_database_replacement(path)
            job.finish(token, replaced=False, guarded=False)
            self.assertTrue(harness.load_file(path, force=True, generation_recovery=True))

            harness.cancel_database_load()

            self.assertFalse(harness._database_load_active)
            self.assertEqual(len(harness.databaseLoadThreadPool.started), 1)
            self.assertIsNone(job.replacement)
            self.assertFalse(harness.fileTextbox.text())
            self.assertTrue(harness.dataset_holder.holds(dataset))
            reader.close_async.assert_not_called()

    def test_generation_recovery_can_be_cancelled_during_staging_or_retry(self):
        for stage in ("staging", "retry", "identity"):
            with self.subTest(stage=stage), tempfile.NamedTemporaryFile(suffix=".db") as database:
                path = os.path.abspath(database.name)
                harness = self.Harness()
                harness.fileTextbox.setText(path)
                job = harness.database_generation
                token = job.begin(path)
                harness._prepare_test_database_replacement(path)
                job.finish(token, replaced=False, guarded=False)
                if stage == "identity":
                    from dataclasses import replace

                    unknown = replace(database_actions.database_instance(path), identity=None)
                    with patch.object(database_actions, "database_instance", return_value=unknown):
                        self.assertFalse(harness.load_file(path, force=True, generation_recovery=True))
                    self.assertEqual(harness.error_messages[-1][0], "Database Identity Unavailable")
                else:
                    self.assertTrue(harness.load_file(path, force=True, generation_recovery=True))
                    generation = harness.database_load_generation
                    if stage == "retry":
                        error = database_actions.DatabaseInstanceChangedError("source changed")
                        harness.database_load_finished(generation, path, {}, error)
                        harness.cancel_database_load()
                    else:
                        add_runs = harness.RunList.addRuns

                        def cancel_loading(runs, harness=harness, add_runs=add_runs, **kwargs):
                            if runs:
                                harness.cancel_database_load()
                            return add_runs(runs, **kwargs)

                        with patch.object(harness.RunList, "addRuns", side_effect=cancel_loading):
                            harness.database_load_finished(generation, path, {1: {"guid": "one"}}, None)
                    self.assertEqual(len(harness.databaseLoadThreadPool.started), 1)
                    self.assertFalse(harness.error_messages)
                self.assertFalse(job.reserved)
                self.assertFalse(harness.fileTextbox.text())
                self.assertTrue(harness.load_file(path))
                harness.cancel_database_load()

    def test_queued_commands_after_shutdown_cannot_submit_database_work(self):
        class ClosingWindow(self.Harness):
            _shutdown_started = True

            def __init__(self):
                super().__init__()
                self.databaseDetailThreadPool = self.databaseLoadThreadPool
                self.databaseRefreshThreadPool = self.databaseLoadThreadPool

        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            window = ClosingWindow()
            window.fileTextbox.setText(database.name)
            window.show_database_info()
            window.refreshMain()
            window.load_database_path(database.name)
            window.load_file(database.name)
            self.assertFalse(window.databaseLoadThreadPool.started)

    def test_database_information_startup_failure_releases_worker(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            window = self.Harness()
            window.fileTextbox.setText(database.name)
            window.databaseDetailThreadPool = window.databaseLoadThreadPool
            with patch.object(window.databaseDetailThreadPool, "start", side_effect=RuntimeError("pool failed")):
                window.show_database_info()
            self.assertFalse(window.database_info_active)
            self.assertIn("pool failed", window.error_messages[-1][-1])
            window.show_database_info()
            self.assertEqual(len(window.databaseDetailThreadPool.started), 1)

    def test_generation_release_records_the_accepted_database_instance(self):
        active_database = get_DB_location()
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            replacement_path = Path(temp_dir) / "replacement.db"
            database_path.write_bytes(b"accepted database instance")
            replacement_path.write_bytes(b"concurrent replacement instance")
            try:
                harness = self.Harness()
                self.assertTrue(harness.load_database_path(str(database_path)))
                generation = harness.database_load_generation
                harness.database_load_finished(
                    generation,
                    str(database_path),
                    {},
                    None,
                )
                accepted_instance = harness._loaded_database_instance

                os.replace(replacement_path, database_path)
                harness.database_generation.begin(database_path)
                state = harness._prepare_test_database_replacement(database_path)

                self.assertEqual(state.original_instance, accepted_instance)
                self.assertNotEqual(
                    state.original_instance,
                    database_actions.database_instance(database_path),
                )
            finally:
                set_qcodes_database_location(active_database)

    def test_replaced_same_path_database_starts_full_reload_and_invalidation(self):
        active_database = get_DB_location()
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            replacement_path = Path(temp_dir) / "replacement.db"
            database_path.write_bytes(b"first database")
            replacement_path.write_bytes(b"replacement database with new identity")
            try:
                harness = self.Harness()
                self.assertTrue(harness.load_database_path(str(database_path)))
                generation = harness.database_load_generation
                harness.database_load_finished(
                    generation,
                    str(database_path),
                    {},
                    None,
                )
                old_instance = harness._loaded_database_instance
                started_workers = len(harness.databaseLoadThreadPool.started)
                invalidated = harness.invalidated

                os.replace(replacement_path, database_path)
                self.assertTrue(harness.load_database_path(str(database_path)))

                self.assertEqual(
                    len(harness.databaseLoadThreadPool.started),
                    started_workers + 1,
                )
                self.assertTrue(harness._database_load_state.reload_same_path)
                generation = harness.database_load_generation
                harness.database_load_finished(
                    generation,
                    str(database_path),
                    {},
                    None,
                )
                self.assertEqual(invalidated, [old_instance])
                self.assertTrue(harness.infoBox.database_cache_cleared)
            finally:
                set_qcodes_database_location(active_database)

    def test_close_then_reopen_same_empty_database_starts_new_load(self):
        active_database = get_DB_location()
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            database_path = os.path.abspath(database.name)
            try:
                harness = self.Harness()
                self.assertTrue(harness.load_database_path(database_path))
                generation = harness.database_load_generation
                harness.database_load_finished(generation, database_path, {}, None)

                harness.close_database(status=False)
                self.assertTrue(harness.load_database_path(database_path))

                self.assertEqual(harness.fileTextbox.text(), "")
                self.assertTrue(harness._database_load_active)
                self.assertEqual(len(harness.databaseLoadThreadPool.started), 2)
            finally:
                set_qcodes_database_location(active_database)

    def test_active_load_blocks_already_loaded_shortcut(self):
        active_database = get_DB_location()
        try:
            set_qcodes_database_location("committed.db")
            harness = self.Harness()
            harness.fileTextbox.setText("committed.db")
            harness.infoBox.preview.set_database_runs("committed.db", {})

            self.assertTrue(harness.load_file("pending.db"))
            self.assertFalse(harness.load_file("committed.db"))

            self.assertEqual(
                harness.status_messages[-1],
                ("Wait for the current database load to finish.", 5000),
            )
            self.assertEqual(len(harness.databaseLoadThreadPool.started), 1)
        finally:
            set_qcodes_database_location(active_database)

    def test_close_from_loaded_status_cannot_start_snapshot_details(self):
        class CloseOnStatus(self.Harness):
            def show_status(self, message, timeout=5000):
                super().show_status(message, timeout)
                if message.startswith("Loaded 1 run"):
                    self.close_database(status=False)

        active_database = get_DB_location()
        try:
            with tempfile.NamedTemporaryFile(suffix=".db") as database:
                window = CloseOnStatus()
                self.assertTrue(window.load_file(database.name))
                window.database_load_finished(
                    window.database_load_generation, database.name, {1: {"guid": "one"}}, None,
                )
                self.assertFalse(window.fileTextbox.text())
                self.assertFalse(window.detail_loads)
        finally:
            set_qcodes_database_location(active_database)

    def test_successful_load_commits_path_runs_and_previews_together(self):
        active_database = get_DB_location()
        new_runs = {9: {"guid": "guid-9", "run_timestamp": 456.0}}
        set_qcodes_database_location("database-a.db")
        try:
            harness = self._active_database_harness()
            harness.load_file("database-b.db")
            generation = harness.database_load_generation

            harness.database_load_finished(
                generation,
                "database-b.db",
                new_runs,
                None,
            )

            self.assertEqual(get_DB_location(), "database-b.db")
            self.assertEqual(harness.fileTextbox.text(), "database-b.db")
            self.assertEqual(harness.RunList.runs, new_runs)
            self.assertEqual(
                harness.infoBox.preview.database_runs,
                ("database-b.db", new_runs),
            )
            self.assertEqual(harness.database_at_default_selection, "database-b.db")
            self.assertFalse(harness.RunList.signals_blocked)
            self.assertFalse(harness.run_idBox.signals_blocked)
        finally:
            set_qcodes_database_location(active_database)

    def test_cancellation_preserves_existing_database_state(self):
        active_database = get_DB_location()
        set_qcodes_database_location("database-a.db")
        try:
            harness = self._active_database_harness()
            previous_view = self._database_view(harness)
            harness.load_file("database-b.db")

            harness.cancel_database_load()

            expected_view = dict(previous_view)
            expected_view["monitor_stopped"] = True
            self.assertEqual(self._database_view(harness), expected_view)
            self.assertEqual(get_DB_location(), "database-a.db")
            self.assertFalse(harness._database_load_active)
        finally:
            set_qcodes_database_location(active_database)

    def test_failure_preserves_existing_database_state(self):
        active_database = get_DB_location()
        set_qcodes_database_location("database-a.db")
        try:
            harness = self._active_database_harness()
            previous_view = self._database_view(harness)
            harness.load_file("database-b.db")
            generation = harness.database_load_generation

            harness.database_load_finished(
                generation,
                "database-b.db",
                {},
                RuntimeError("broken database"),
            )

            expected_view = dict(previous_view)
            expected_view["monitor_stopped"] = True
            self.assertEqual(self._database_view(harness), expected_view)
            self.assertEqual(get_DB_location(), "database-a.db")
            self.assertFalse(harness._database_load_active)
        finally:
            set_qcodes_database_location(active_database)

    def test_stale_callbacks_cannot_commit(self):
        active_database = get_DB_location()
        stale_runs = {12: {"guid": "guid-12"}}
        set_qcodes_database_location("database-a.db")
        try:
            harness = self._active_database_harness()
            previous_view = self._database_view(harness)
            seed_load(harness, generation=20)
            seed_load(harness, active=False)
            seed_load(harness, state=None)

            harness.database_load_finished(
                20,
                "database-b.db",
                stale_runs,
                None,
            )

            self.assertEqual(self._database_view(harness), previous_view)
            self.assertEqual(get_DB_location(), "database-a.db")
            self.assertEqual(harness.remembered_databases, [])
            self.assertEqual(harness.detail_loads, [])
        finally:
            set_qcodes_database_location(active_database)

    def test_database_load_status_shows_inline_progress(self):
        harness = self.Harness()
        seed_load(harness, active=True)

        harness.database_load_status(2, "Waiting for OneDrive sync...")

        self.assertTrue(harness.databaseLoadFrame.visible)
        self.assertEqual(harness.databaseLoadLabel.text, "Waiting for OneDrive sync...")
        self.assertEqual(
            harness.databaseLoadLabel.tooltip, "Waiting for OneDrive sync..."
        )
        self.assertEqual(
            harness.status_messages,
            [("Waiting for OneDrive sync...", 0)],
        )

    def test_database_detail_batch_updates_rows_and_previews(self):
        class RunList:
            def __init__(self):
                self.updated_runs = []

            def updateRuns(self, runs):
                self.updated_runs.append(runs)
                return runs

        class Preview:
            def __init__(self):
                self.added_runs = []

            def add_runs(self, runs, queue_previews=True):
                self.added_runs.append((runs, queue_previews))

        class InfoBox:
            def __init__(self):
                self.preview = Preview()

        class Harness(database_actions.DatabaseActionsMixin, IdleShutdown):

            def __init__(self):
                seed_load(self)
                advance_to(detail_channel(self).fence, 4)
                detail_channel(self).active = True
                self.fileTextbox = DatabaseLoadUiTestCase.Field("loaded.db")
                self.RunList = RunList()
                self.infoBox = InfoBox()
                self.refreshed_runs = []

            def _refresh_selected_run_details(self, runs):
                self.refreshed_runs.append(runs)

        harness = Harness()
        runs = {1: {"guid": "guid-1", "result_count": 10}}

        harness.database_detail_batch_ready(4, "loaded.db", runs)

        self.assertEqual(harness.RunList.updated_runs, [runs])
        self.assertEqual(harness.infoBox.preview.added_runs, [(runs, False)])
        self.assertEqual(harness.refreshed_runs, [runs])

    def test_database_detail_batch_drops_results_from_a_replaced_instance(self):
        class RunList:
            def __init__(self):
                self.updated_runs = []

            def updateRuns(self, runs):
                self.updated_runs.append(runs)
                return runs

        class Harness(database_actions.DatabaseActionsMixin, IdleShutdown):

            def __init__(self):
                seed_load(self)
                advance_to(detail_channel(self).fence, 4)
                detail_channel(self).active = True
                self._loaded_database_instance = DatabaseInstance(
                    "loaded.db", "loaded.db", (1, 1),
                )
                self.fileTextbox = DatabaseLoadUiTestCase.Field("loaded.db")
                self.RunList = RunList()
                self.reloads = []

            def _reload_replaced_database(self, database_path):
                self.reloads.append(database_path)

        harness = Harness()
        runs = {1: {"guid": "guid-1", "result_count": 10}}

        with patch.object(
            database_actions,
            "database_instance",
            return_value=DatabaseInstance("loaded.db", "loaded.db", (1, 2)),
        ):
            harness.database_detail_batch_ready(4, "loaded.db", runs)

        self.assertEqual(harness.reloads, ["loaded.db"])
        self.assertEqual(harness.RunList.updated_runs, [])

    def test_database_detail_batch_rejects_a_retargeted_symlink(self):
        class RunList:
            def __init__(self):
                self.updated_runs = []

            def updateRuns(self, runs):
                self.updated_runs.append(runs)
                return runs

        class Harness(database_actions.DatabaseActionsMixin, IdleShutdown):

            def __init__(self, view_path):
                seed_load(self)
                advance_to(detail_channel(self).fence, 4)
                detail_channel(self).active = True
                self._loaded_database_instance = database_actions.database_instance(
                    view_path
                )
                self.fileTextbox = DatabaseLoadUiTestCase.Field(str(view_path))
                self.RunList = RunList()
                self.reloads = []

            def _reload_replaced_database(self, database_path):
                self.reloads.append(database_path)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target_a = root / "target-a.db"
            target_b = root / "target-b.db"
            view_path = root / "view.db"
            next_link = root / "next-view.db"
            target_a.write_bytes(b"a")
            target_b.write_bytes(b"b")
            try:
                view_path.symlink_to(target_a)
                next_link.symlink_to(target_b)
            except OSError as error:
                self.skipTest(f"This platform cannot create symlinks: {error}")
            harness = Harness(view_path)
            os.replace(next_link, view_path)

            harness.database_detail_batch_ready(
                4,
                str(view_path),
                {1: {"guid": "stale-guid", "result_count": 3}},
            )

            self.assertEqual(harness.reloads, [str(view_path)])
            self.assertEqual(harness.RunList.updated_runs, [])

    def test_database_detail_priority_uses_explicit_selected_and_visible_runs(self):
        harness = self.Harness()
        priority = harness._database_detail_priority_run_ids(run_ids=[7, 8])

        self.assertEqual(priority, [7, 8, 9, 6])

    def test_cancel_database_load_cancels_worker_and_preserves_current_view(self):
        previous_runs = {5: {"guid": "guid-5", "run_timestamp": 123.0}}
        worker = self.Worker()
        harness = self.Harness()
        harness.fileTextbox.setText("old.db")
        harness.RunList.runs = previous_runs
        harness.infoBox.preview.set_database_runs("old.db", previous_runs)
        seed_load(harness, active=True)
        seed_load(harness, worker=worker)
        seed_load(harness, state=DatabaseLoadSession(
            abspath="pending.db",
            load_instance=database_instance("pending.db"),
        ))

        harness.cancel_database_load()

        self.assertTrue(worker.cancelled)
        self.assertEqual(harness.database_load_generation, 3)
        self.assertFalse(harness._database_load_active)
        self.assertIsNone(harness._database_load_state)
        self.assertIsNone(harness._database_load_worker)
        self.assertEqual(harness.fileTextbox.text(), "old.db")
        self.assertEqual(harness.RunList.runs, previous_runs)
        self.assertEqual(
            harness.infoBox.preview.database_runs,
            ("old.db", previous_runs),
        )
        self.assertEqual(harness.RunList.watching, ["old"])
        self.assertEqual(harness.RunList.maxRunId, 9)
        self.assertEqual(harness.monitor.started, [])
        self.assertFalse(harness.databaseLoadFrame.visible)
        self.assertEqual(harness.databaseLoadLabel.text, "")
        self.assertTrue(harness.loadDatabaseButton.enabled)
        self.assertTrue(harness.refreshDatabaseButton.enabled)
        self.assertFalse(harness.emptyStateFrame.visible)
        self.assertEqual(
            harness.status_messages[-1], ("Database load cancelled.", 3000)
        )

    def test_empty_state_is_visible_only_without_database_runs_or_loading(self):
        harness = self.Harness()

        harness._sync_empty_state()
        self.assertTrue(harness.emptyStateFrame.visible)
        self.assertEqual(harness.emptyStateTitle.text, "No database loaded")
        self.assertFalse(harness.emptyStateRefreshButton.visible)
        self.assertTrue(harness.emptyStateHelpButton.visible)

        harness.fileTextbox.setText("loaded.db")
        harness._sync_empty_state()
        self.assertTrue(harness.emptyStateFrame.visible)
        self.assertEqual(harness.emptyStateTitle.text, "Waiting for measurements")
        self.assertIn("loaded.db is loaded", harness.emptyStateDetail.text)
        self.assertIn("checking every 1.5 s", harness.emptyStateDetail.text)
        self.assertTrue(harness.emptyStateRefreshButton.visible)
        self.assertFalse(harness.emptyStateHelpButton.visible)

        harness.fileTextbox.setText("")
        harness.RunList.addRuns({1: {"guid": "guid-1"}})
        harness._sync_empty_state()
        self.assertFalse(harness.emptyStateFrame.visible)

        harness.RunList.clear()
        seed_load(harness, active=True)
        harness._sync_empty_state()
        self.assertFalse(harness.emptyStateFrame.visible)

    def test_loaded_empty_state_reports_manual_refresh(self):
        harness = self.Harness()
        harness.spinBox.setValue(0)

        detail = harness._loaded_empty_database_detail("manual.db")
        status = harness._loaded_empty_database_status("manual.db", 0.25)

        self.assertIn("Refresh is set to manual", detail)
        self.assertIn("refresh manually", status)
        self.assertEqual(
            harness._empty_database_refresh_status(),
            "No measurements found yet.",
        )


class RefreshMainEmptyDatabaseTestCase(unittest.TestCase):
    class ThreadPool:
        def __init__(self):
            self.workers = []

        def start(self, worker):
            self.workers.append(worker)

    class RunList:
        def __init__(self):
            self.maxRunId = 0
            self.checked_watching = False
            self.watching = []

        def checkWatching(self, statuses=None):
            self.checked_watching = True
            return {}

        def topLevelItemCount(self):
            return 0

    class Harness(QtCore.QObject, RefreshObservations, RunActionHost):
        refreshMain = main_window.MainWindow.refreshMain
        database_refresh_finished = main_window.MainWindow.database_refresh_finished
        _apply_database_refresh_result = (
            main_window.MainWindow._apply_database_refresh_result
        )
        _empty_database_refresh_status = (
            main_window.MainWindow._empty_database_refresh_status
        )
        _main_refresh_interval = main_window.MainWindow._main_refresh_interval
        _current_refresh_interval = main_window.MainWindow._current_refresh_interval

        def __init__(self):
            super().__init__()
            run_selection(self)
            seed_load(self)
            self.fileTextbox = DatabaseLoadUiTestCase.Field("empty.db")
            self.RunList = RefreshMainEmptyDatabaseTestCase.RunList()
            self.spinBox = DatabaseLoadUiTestCase.SpinBox(1.5)
            self.status_messages = []
            self.sync_count = 0
            self.databaseRefreshThreadPool = (
                RefreshMainEmptyDatabaseTestCase.ThreadPool()
            )

        def _sync_empty_state(self):
            self.sync_count += 1

        def show_status(self, message, timeout=5000):
            self.status_messages.append((message, timeout))

        def show_error(self, title, message, details=None):
            raise AssertionError((title, message, details))

    @patch.object(database_actions, "datetime")
    def test_refresh_empty_database_reports_waiting_state(self, clock):
        clock.now.return_value.astimezone.return_value.strftime.return_value = "12:23:40"
        harness = self.Harness()
        harness.refreshMain()
        harness.database_refresh_finished(
            harness._database_refresh_generation,
            "empty.db",
            {},
            {},
            None,
        )

        self.assertTrue(harness.RunList.checked_watching)
        self.assertEqual(harness.sync_count, 1)
        self.assertEqual(
            harness.status_messages,
            [
                ("Checking for new runs...", 0),
                ("Last checked 12:23:40 · No measurements found yet; still waiting for new runs.", 3000),
            ],
        )

    def test_destroyed_receiver_disconnects_its_worker_completion(self):
        harness = self.Harness()
        harness.refreshMain()
        worker = harness.databaseRefreshThreadPool.workers[0]
        self.assertEqual(worker.signals.receivers(worker.signals.finished), 1)

        sip.delete(harness)

        self.assertEqual(worker.signals.receivers(worker.signals.finished), 0)

    def test_repeated_refresh_requests_are_coalesced_while_worker_is_active(self):
        harness = self.Harness()

        harness.refreshMain()
        harness.refreshMain()

        self.assertEqual(len(harness.databaseRefreshThreadPool.workers), 1)
        self.assertTrue(harness._database_refresh_active)
        self.assertTrue(harness._database_refresh_pending)
        self.assertEqual(
            harness.status_messages[-1],
            ("Database refresh queued.", 3000),
        )

    def test_refresh_request_during_error_dialog_is_coalesced(self):
        harness = self.Harness()
        harness.refreshMain()

        def show_error(_title, _message, _details=None):
            harness.refreshMain()

        harness.show_error = show_error
        with patch.object(
            harness._database_refresher, "schedule",
            side_effect=lambda callback: callback(),
        ):
            harness.database_refresh_finished(
                harness._database_refresh_generation,
                "empty.db",
                {},
                {},
                RuntimeError("database temporarily unavailable"),
            )

        self.assertEqual(len(harness.databaseRefreshThreadPool.workers), 2)
        self.assertTrue(harness._database_refresh_active)

    def test_replacement_during_active_worker_discards_result_and_pending_refresh(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "database.db"
            replacement_path = Path(temp_dir) / "replacement.db"
            database_path.write_bytes(b"first")
            replacement_path.write_bytes(b"replacement")
            harness = self.Harness()
            harness.fileTextbox.setText(str(database_path))
            reloads = []

            def reload_replacement(path, **_kwargs):
                reloads.append(path)
                main_window.MainWindow._cancel_database_refresh(harness)
                return True

            harness._reload_replaced_database = reload_replacement
            harness.refreshMain()
            worker = harness.databaseRefreshThreadPool.workers[0]
            harness.refreshMain()
            os.replace(replacement_path, database_path)

            with patch.object(
                harness._database_refresher,
                "schedule",
            ) as single_shot:
                harness.database_refresh_finished(
                    harness._database_refresh_generation,
                    str(database_path),
                    {1: {"guid": "stale-guid"}},
                    {},
                    None,
                )

            self.assertEqual(reloads, [str(database_path)])
            self.assertTrue(worker._cancelled.is_set())
            self.assertFalse(harness.RunList.checked_watching)
            self.assertFalse(harness._database_refresh_active)
            self.assertFalse(harness._database_refresh_pending)
            self.assertEqual(len(harness.databaseRefreshThreadPool.workers), 1)
            single_shot.assert_not_called()

    def test_window_destruction_discards_queued_coalesced_refresh(self):
        harness = self.Harness()
        harness.refreshMain()
        harness.refreshMain()
        harness.database_refresh_finished(
            harness._database_refresh_generation, "empty.db", {}, {}, None,
        )
        pool = harness.databaseRefreshThreadPool
        assert len(pool.workers) == 1
        sip.delete(harness)
        QtCore.QCoreApplication.processEvents()
        assert len(pool.workers) == 1


class RefreshMainPreviewUpdateTestCase(unittest.TestCase):
    class RunList:
        def __init__(self, updated_runs):
            self.maxRunId = 3
            self.updated_runs = updated_runs
            self.watching = []

        def checkWatching(self, statuses=None):
            return self.updated_runs

        def topLevelItemCount(self):
            return 1

    class Preview:
        def __init__(self):
            self.added_runs = []

        def add_runs(self, runs):
            self.added_runs.append(runs)

    class InfoBox:
        def __init__(self):
            self.preview = RefreshMainPreviewUpdateTestCase.Preview()

    class Harness(QtCore.QObject, RefreshObservations, RunActionHost):
        refreshMain = main_window.MainWindow.refreshMain
        database_refresh_finished = main_window.MainWindow.database_refresh_finished
        _apply_database_refresh_result = (
            main_window.MainWindow._apply_database_refresh_result
        )
        _refresh_selected_run_details = (
            main_window.MainWindow._refresh_selected_run_details
        )

        def __init__(self, updated_runs):
            super().__init__()
            run_selection(self)
            seed_load(self)
            self.fileTextbox = DatabaseLoadUiTestCase.Field("loaded.db")
            self.RunList = RefreshMainPreviewUpdateTestCase.RunList(updated_runs)
            self.infoBox = RefreshMainPreviewUpdateTestCase.InfoBox()
            self.status_messages = []
            self.sync_count = 0
            self.databaseRefreshThreadPool = (
                RefreshMainEmptyDatabaseTestCase.ThreadPool()
            )

        def _sync_empty_state(self):
            self.sync_count += 1

        def show_status(self, message, timeout=5000):
            self.status_messages.append((message, timeout))

        def show_error(self, title, message, details=None):
            raise AssertionError((title, message, details))

    @patch.object(database_actions, "datetime")
    def test_refresh_requeues_previews_for_updated_watched_runs(self, clock):
        clock.now.return_value.astimezone.return_value.strftime.return_value = "12:23:40"
        updated_runs = {
            4: {
                "guid": "guid-4",
                "result_count": 1000,
                "is_completed": True,
            },
        }
        harness = self.Harness(updated_runs)
        harness.refreshMain()
        harness.database_refresh_finished(
            harness._database_refresh_generation,
            "loaded.db",
            {},
            {"guid-4": updated_runs[4]},
            None,
        )

        self.assertEqual(harness.infoBox.preview.added_runs, [updated_runs])
        self.assertEqual(
            harness.status_messages[-1],
            ("Last checked 12:23:40 · No new runs", 3000),
        )


class RefreshMainLiveDetailsTestCase(unittest.TestCase):
    class Param:
        name = "signal"
        label = "Signal"
        unit = "V"
        depends_on = ""
        depends_on_ = ()

    class StaleDataset:
        guid = "selected-guid"
        run_id = 7
        name = "static-name"
        exp_name = "static-experiment"
        sample_name = "static-sample"
        running = True
        completed = False
        number_of_results = 1
        metadata = {"static": "metadata"}
        snapshot = {"station": {"static": "snapshot"}}

        def __init__(self):
            self.parameter_reads = 0

        def get_parameters(self):
            self.parameter_reads += 1
            return [RefreshMainLiveDetailsTestCase.Param()]

    class RunList:
        def __init__(self):
            self.maxRunId = 7
            self.watching = []
            self.updated_runs = {}

        def checkWatching(self, statuses=None):
            return self.updated_runs

        def topLevelItemCount(self):
            return 1

    class Preview:
        def __init__(self):
            self.added_runs = []

        def add_runs(self, runs):
            self.added_runs.append(runs)

    class InfoBox:
        def __init__(self):
            self.details = treeWidgets.moreInfo()
            self.preview = RefreshMainLiveDetailsTestCase.Preview()
            self.live_updates = []

        def update_live_run_details(self, metadata):
            self.live_updates.append(dict(metadata))
            self.details.update_live_run_details(metadata)

    class Harness(RefreshObservations):
        _database_access_mode = database_actions.SNAPSHOT_FALLBACK_MODE
        database_refresh_finished = main_window.MainWindow.database_refresh_finished
        _apply_database_refresh_result = (
            main_window.MainWindow._apply_database_refresh_result
        )
        _refresh_selected_run_details = (
            main_window.MainWindow._refresh_selected_run_details
        )

        def __init__(self):
            self.fileTextbox = DatabaseLoadUiTestCase.Field("loaded.db")
            self.RunList = RefreshMainLiveDetailsTestCase.RunList()
            self.infoBox = RefreshMainLiveDetailsTestCase.InfoBox()
            dataset = RefreshMainLiveDetailsTestCase.StaleDataset()
            seed_run_selection(
                self, guid=dataset.guid, dataset=dataset, dataset_key=SimpleNamespace(guid=dataset.guid),
            )
            self.status_messages = []
            self.sync_count = 0
            seed_load(self)
            seed_refresh(self, generation=4)
            seed_refresh(self, active=True)

            initial_metadata = {
                "guid": self.run_selection.dataset.guid,
                "is_completed": False,
                "result_count": 1,
                "run_timestamp": 100.0,
                "completed_timestamp": None,
                "measure_parameters": ["signal"],
                "sweep_parameters": [],
            }
            self.infoBox.details.setInfo(
                {
                    "Data Structure": {
                        "Data points": 1,
                        "signal": {"label": "Signal", "unit": "V"},
                    },
                    "MetaData": self.run_selection.dataset.metadata,
                    "Snapshot": self.run_selection.dataset.snapshot,
                },
                self.run_selection.dataset,
                run_metadata=initial_metadata,
            )

        def _sync_empty_state(self):
            self.sync_count += 1

        def show_status(self, message, timeout=5000):
            self.status_messages.append((message, timeout))

        def updateSelected(self, guid):
            raise AssertionError(f"Periodic refresh reselected {guid}")

        @staticmethod
        def overview_values(details):
            return {
                details.overview.item(row, 0).text(): details.overview.item(
                    row, 1
                ).text()
                for row in range(details.overview.rowCount())
            }

    def test_physical_count_does_not_replace_proven_live_overview_points(self):
        harness = self.Harness()
        details = harness.infoBox.details
        details.setCurrentIndex(details.indexOf(details.metadata))
        details.parameters.selectRow(1)
        static_parameter_item = details.parameters.item(1, 0)
        static_metadata_item = details.metadata.topLevelItem(0)
        static_raw_item = details.raw.topLevelItem(0)
        initial_parameter_reads = harness.run_selection.dataset.parameter_reads

        running_metadata = {
            "guid": "selected-guid",
            "is_completed": False,
            "result_count": 2,
            "run_timestamp": 100.0,
            "completed_timestamp": None,
        }
        harness.RunList.updated_runs = {7: running_metadata}
        harness._apply_database_refresh_result({}, {"selected-guid": running_metadata}, is_current=lambda: True)

        running_overview = harness.overview_values(details)
        self.assertEqual(running_overview["Status"], "Running (unknown)")
        self.assertEqual(running_overview["Data points"], "1")
        self.assertEqual(harness.run_selection.dataset.number_of_results, 1)
        self.assertTrue(harness.run_selection.dataset.running)

        completed_metadata = {
            "guid": "selected-guid",
            "is_completed": True,
            "result_count": 3,
            "run_timestamp": 100.0,
            "completed_timestamp": 130.0,
        }
        harness.RunList.updated_runs = {7: completed_metadata}
        harness._apply_database_refresh_result(
            {}, {"selected-guid": completed_metadata}, is_current=lambda: True,
        )

        completed_overview = harness.overview_values(details)
        self.assertEqual(completed_overview["Status"], "Completed")
        self.assertEqual(completed_overview["Data points"], "1")
        self.assertTrue(completed_overview["Duration"].startswith("30.00 s"))
        self.assertEqual(
            completed_overview["Completed"],
            details._run_timestamp(None, completed_metadata, "completed_timestamp"),
        )
        self.assertTrue(harness.run_selection.dataset.running)
        self.assertFalse(harness.run_selection.dataset.completed)
        self.assertEqual(harness.run_selection.dataset.number_of_results, 1)
        self.assertEqual(harness.run_selection.dataset.parameter_reads, initial_parameter_reads)
        self.assertEqual(details.currentWidget(), details.metadata)
        self.assertTrue(details.parameters.item(1, 0).isSelected())
        self.assertIs(details.parameters.item(1, 0), static_parameter_item)
        self.assertIs(details.metadata.topLevelItem(0), static_metadata_item)
        self.assertIs(details.raw.topLevelItem(0), static_raw_item)
        self.assertFalse(
            any(
                message.startswith("Selected run")
                for message, _timeout in harness.status_messages
            )
        )

    def test_unrelated_disappeared_and_unselected_runs_do_not_change_details(self):
        harness = self.Harness()
        before = harness.overview_values(harness.infoBox.details)

        unrelated = {
            "guid": "other-guid",
            "is_completed": True,
            "result_count": 99,
            "run_timestamp": 100.0,
            "completed_timestamp": 200.0,
        }
        harness.RunList.updated_runs = {8: unrelated}
        harness._apply_database_refresh_result({}, {"other-guid": unrelated}, is_current=lambda: True)
        self.assertEqual(harness.overview_values(harness.infoBox.details), before)
        self.assertEqual(harness.infoBox.live_updates, [])

        harness.RunList.updated_runs = {}
        harness._apply_database_refresh_result({}, {}, is_current=lambda: True)
        self.assertEqual(harness.overview_values(harness.infoBox.details), before)

        harness.run_selection.clear()
        harness.RunList.updated_runs = {
            7: {
                "guid": "selected-guid",
                "is_completed": True,
                "result_count": 3,
                "run_timestamp": 100.0,
                "completed_timestamp": 130.0,
            }
        }
        harness._apply_database_refresh_result({}, {}, is_current=lambda: True)
        self.assertEqual(harness.overview_values(harness.infoBox.details), before)

    def test_refresh_result_from_previous_database_path_is_ignored(self):
        harness = self.Harness()
        before = harness.overview_values(harness.infoBox.details)
        stale = {
            "guid": "selected-guid",
            "is_completed": True,
            "result_count": 100,
            "run_timestamp": 1.0,
            "completed_timestamp": 2.0,
        }
        harness.fileTextbox.setText("replacement.db")

        harness.database_refresh_finished(
            harness._database_refresh_generation,
            "loaded.db",
            {},
            {"selected-guid": stale},
            None,
        )

        self.assertEqual(harness.overview_values(harness.infoBox.details), before)
        self.assertEqual(harness.infoBox.live_updates, [])


class RefreshMainAutoPlotTestCase(unittest.TestCase):
    class RunList:
        def __init__(self):
            self.maxRunId = 10
            self.checked_watching = False
            self.added_runs = None
            self.watching = []

        def checkWatching(self, statuses=None):
            self.checked_watching = True
            return {}

        def addRuns(self, runs, *, continue_loading, commit_check):
            if not continue_loading() or (commit_check and not commit_check()):
                return False
            self.added_runs = runs
            self.maxRunId = max(self.maxRunId, max(runs))
            return True

        def all_run_metadata(self):
            return self.added_runs or {}

        def topLevelItemCount(self):
            return 1

    class Preview:
        def __init__(self):
            self.added_runs = None

        def add_runs(self, runs):
            self.added_runs = runs

    class InfoBox:
        def __init__(self):
            self.preview = RefreshMainAutoPlotTestCase.Preview()

    class AutoPlotBox:
        def __init__(self, checked):
            self.checked = checked

        def isChecked(self):
            return self.checked

    class Harness(QtCore.QObject, RefreshObservations, RunActionHost):
        refreshMain = main_window.MainWindow.refreshMain
        database_refresh_finished = main_window.MainWindow.database_refresh_finished
        _apply_database_refresh_result = (
            main_window.MainWindow._apply_database_refresh_result
        )

        def __init__(self, auto_plot_checked):
            super().__init__()
            run_selection(self)
            seed_load(self)
            self.fileTextbox = DatabaseLoadUiTestCase.Field("loaded.db")
            self.RunList = RefreshMainAutoPlotTestCase.RunList()
            self.details = []
            self.infoBox = RefreshMainAutoPlotTestCase.InfoBox()
            self.autoPlotBox = RefreshMainAutoPlotTestCase.AutoPlotBox(
                auto_plot_checked
            )
            self.status_messages = []
            self.plotted_guids = []
            self.sync_count = 0
            self.databaseRefreshThreadPool = (
                RefreshMainEmptyDatabaseTestCase.ThreadPool()
            )
            self._database_access_mode = database_actions.SNAPSHOT_FALLBACK_MODE

        def _sync_empty_state(self):
            self.sync_count += 1

        def show_status(self, message, timeout=5000):
            self.status_messages.append((message, timeout))

        def show_error(self, title, message, details=None):
            raise AssertionError((title, message, details))

        def openPlot(self, guid):
            self.plotted_guids.append(guid)

        def _start_database_detail_load(self, path, runs):
            self.details.append((path, runs))

        def switch_view(self, path):
            self._cancel_database_refresh()
            self.fileTextbox.setText(path)
            self.RunList.clear()

    def test_snapshot_refresh_abandons_rows_when_the_view_changes(self):
        additions = {
            run_id: {"guid": f"old-{run_id}", "is_completed": False}
            for run_id in range(11, 12 + treeWidgets.RUN_LIST_EVENT_YIELD_ROWS)
        }
        for change, cursor, watching in (
            ("close", 0, []),
            ("switch", 3, ["replacement"]),
            ("change path", 10, ["original"]),
        ):
            with self.subTest(change=change):
                harness = self.Harness(auto_plot_checked=True)
                tree = treeWidgets.RunList()
                self.addCleanup(tree.deleteLater)
                harness.RunList = tree
                tree.addRuns({10: {"guid": "original", "is_completed": False}})
                harness.refreshMain()

                def switch(*_args, change=change, harness=harness):
                    if change == "change path":
                        # Keep the original tree. Only its staged rows must be removed.
                        harness.fileTextbox.setText("other.db")
                    elif change == "close":
                        harness.switch_view("")
                    else:
                        harness.switch_view("other.db")
                        harness.RunList.addRuns({3: {"guid": "replacement", "is_completed": False}})

                with patch.object(QtCore.QCoreApplication, "processEvents", side_effect=switch):
                    harness.database_refresh_finished(
                        harness._database_refresh_generation, "loaded.db", additions, {}, None,
                    )

                self.assertEqual(tree.topLevelItemCount(), len(watching))
                self.assertEqual(tree.maxRunId, cursor)
                self.assertEqual([item.guid for item in tree.watching], watching)
                self.assertTrue(tree.isSortingEnabled())
                self.assertIsNone(harness.infoBox.preview.added_runs)
                self.assertEqual(harness.details, [])
                self.assertEqual(harness.plotted_guids, [])
                self.assertEqual(harness.sync_count, 0)

    def test_snapshot_refresh_rechecks_ownership_after_status_before_auto_plot(self):
        harness = self.Harness(auto_plot_checked=True)
        harness.refreshMain()
        harness.RunList = treeWidgets.RunList()
        self.addCleanup(harness.RunList.deleteLater)
        with patch.object(harness, "show_status", side_effect=lambda *_: harness.switch_view("other.db")):
            harness.database_refresh_finished(
                harness._database_refresh_generation, "loaded.db", {11: {"guid": "old"}}, {}, None,
            )
        self.assertEqual(harness.plotted_guids, [])

    def test_refresh_auto_plots_new_runs_when_enabled(self):
        new_runs = {
            11: {"guid": "guid-11", "run_timestamp": None},
            12: {"guid": "guid-12", "run_timestamp": 12.5},
            13: {"guid": "guid-13", "run_timestamp": 12.5},
        }
        harness = self.Harness(auto_plot_checked=True)
        harness.refreshMain()
        worker = harness.databaseRefreshThreadPool.workers[0]
        self.assertEqual(worker.last_run_id, 10)
        harness.database_refresh_finished(
            harness._database_refresh_generation,
            "loaded.db",
            new_runs,
            {},
            None,
        )
        self.assertTrue(harness.RunList.checked_watching)
        self.assertEqual(harness.RunList.maxRunId, 13)
        expected_runs = new_runs
        self.assertEqual(harness.RunList.added_runs, expected_runs)
        self.assertEqual(harness.infoBox.preview.added_runs, expected_runs)
        self.assertEqual(harness.sync_count, 1)
        self.assertEqual(
            harness.plotted_guids,
            ["guid-11", "guid-12", "guid-13"],
        )
        self.assertEqual(len(harness.status_messages), 2)
        self.assertEqual(harness.status_messages[0], ("Checking for new runs...", 0))
        self.assertRegex(
            harness.status_messages[1][0],
            r"^Last checked \d{2}:\d{2}:\d{2} · Found 3 new runs$",
        )
        self.assertEqual(harness.status_messages[1][1], 5000)

    def test_refresh_does_not_auto_plot_new_runs_when_disabled(self):
        new_runs = {
            11: {"guid": "guid-11", "run_timestamp": 11.0},
        }
        harness = self.Harness(auto_plot_checked=False)
        harness.refreshMain()
        harness.database_refresh_finished(
            harness._database_refresh_generation,
            "loaded.db",
            new_runs,
            {},
            None,
        )

        self.assertEqual(harness.plotted_guids, [])
        self.assertRegex(
            harness.status_messages[-1][0],
            r"^Last checked \d{2}:\d{2}:\d{2} · Found 1 new run$",
        )
        self.assertEqual(harness.status_messages[-1][1], 5000)

    @patch.object(database_actions, "enqueue_auto_plot")
    def test_trusted_refresh_queues_new_runs(self, enqueue):
        new_runs = {
            11: {"guid": "guid-11", "run_timestamp": 11.0},
        }
        harness = self.Harness(auto_plot_checked=True)
        harness._database_access_mode = database_actions.TRUSTED_LIVE_MODE
        harness._apply_database_refresh_result(new_runs, {}, is_current=lambda: True)

        enqueue.assert_called_once_with(harness, ["guid-11"])


class AutoPlotToggleTestCase(unittest.TestCase):
    class Config:
        def __init__(self, auto_plot):
            self.values = {AUTO_PLOT_KEY: auto_plot}
            self.updates = []

        def get(self, key):
            return self.values[key]

        def update(self, key, value):
            self.values[key] = value
            self.updates.append((key, value))

    class RunList:
        def __init__(self, metadata):
            self.metadata = metadata

        def all_run_metadata(self):
            return self.metadata

    class Harness(RunActionHost):
        _auto_plot_changed = main_window.MainWindow._auto_plot_changed
        _auto_plot_current_running_run = (
            main_window.MainWindow._auto_plot_current_running_run
        )

        def __init__(self, metadata, auto_plot=False, access_mode=None):
            self.config = AutoPlotToggleTestCase.Config(auto_plot)
            self.autoPlotBox = SimpleNamespace(isChecked=lambda: self.config.get(AUTO_PLOT_KEY))
            self.RunList = AutoPlotToggleTestCase.RunList(metadata)
            self.plotted_guids = []
            self._database_access_mode = access_mode

        def openPlot(self, guid):
            self.plotted_guids.append(guid)

    def test_enabling_auto_plot_opens_newest_incomplete_run(self):
        harness = self.Harness(
            {
                1: {
                    "guid": "older-running",
                    "run_timestamp": 10.0,
                    "is_completed": False,
                },
                2: {
                    "guid": "complete",
                    "run_timestamp": 12.0,
                    "is_completed": True,
                },
                3: {
                    "guid": "newer-running",
                    "run_timestamp": 15.0,
                    "is_completed": False,
                },
            }
        )

        harness._auto_plot_changed(True)

        self.assertEqual(harness.config.updates, [(AUTO_PLOT_KEY, True)])
        self.assertEqual(harness.plotted_guids, ["newer-running"])

    def test_disabling_auto_plot_does_not_open_running_run(self):
        harness = self.Harness(
            {
                1: {
                    "guid": "running",
                    "run_timestamp": 10.0,
                    "is_completed": False,
                },
            },
            auto_plot=True,
        )

        harness._auto_plot_changed(False)

        self.assertEqual(harness.config.updates, [(AUTO_PLOT_KEY, False)])
        self.assertEqual(harness.plotted_guids, [])

    @patch("qplot.windows._run_controls.enqueue_auto_plot")
    def test_enabling_auto_plot_queues_trusted_running_run(self, enqueue):
        harness = self.Harness(
            {
                1: {
                    "guid": "running",
                    "run_timestamp": 10.0,
                    "is_completed": False,
                },
            },
            access_mode=database_actions.TRUSTED_LIVE_MODE,
        )

        harness._auto_plot_changed(True)

        self.assertEqual(harness.config.updates, [(AUTO_PLOT_KEY, True)])
        enqueue.assert_called_once_with(harness, ["running"])


class DatabaseRefreshWorkerTestCase(unittest.TestCase):
    def test_worker_fetches_new_runs_and_lightweight_live_statuses(self):
        results = []
        seen_status_calls = []

        def get_status(guid, **kwargs):
            seen_status_calls.append((guid, kwargs))
            return {"is_completed": True, "result_count": 12}

        worker = database_module.DatabaseRefreshWorker(
            4,
            "example.db",
            10,
            ["guid-1", "guid-2"],
        )
        worker.signals.finished.connect(lambda *args: results.append(args))

        with (
            patch.object(
                database_module,
                "find_new_runs",
                return_value={11: {"guid": "guid-11"}},
            ) as find_runs,
            patch.object(database_module, "get_run_status", side_effect=get_status),
        ):
            worker.run()

        find_runs.assert_called_once_with(
            10,
            database_path="example.db",
            cancelled_callback=ANY,
            connection_callback=ANY,
        )
        self.assertEqual(
            seen_status_calls,
            [
                (
                    "guid-1",
                    {
                        "database_path": "example.db",
                        "include_storage_bytes": False,
                        "cancelled_callback": ANY,
                        "connection_callback": ANY,
                    },
                ),
                (
                    "guid-2",
                    {
                        "database_path": "example.db",
                        "include_storage_bytes": False,
                        "cancelled_callback": ANY,
                        "connection_callback": ANY,
                    },
                ),
            ],
        )
        self.assertEqual(
            results,
            [
                (
                    4,
                    "example.db",
                    {11: {"guid": "guid-11"}},
                    {
                        "guid-1": {"is_completed": True, "result_count": 12},
                        "guid-2": {"is_completed": True, "result_count": 12},
                    },
                    None,
                )
            ],
        )


class DatabaseLoadWorkerTestCase(unittest.TestCase):
    def test_database_worker_cancel_interrupts_active_sql_connection(self):
        worker = main_window.DatabaseLoadWorker(7, "example.db")

        class Connection:
            interrupts = 0

            def interrupt(self):
                self.interrupts += 1

        connection = Connection()
        worker._set_sql_connection(connection)
        worker.cancel()

        self.assertEqual(connection.interrupts, 1)
        self.assertTrue(worker.trusted_service.wait_closed(5))

    def _snapshot_source(self, name):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / name
        path.touch()
        self.assertIsNotNone(database_file_identity(path))
        return logical_database_path(path)

    def test_database_load_worker_opens_database_read_only_and_returns_runs(self):
        path = self._snapshot_source("example.db")
        identity = database_file_identity(path)
        calls = []

        def access_error(database_path, *, expected_database_identity, **_kwargs):
            self.assertEqual(expected_database_identity, identity)
            calls.append(("access", database_path))
            return None

        def get_runs(
            database_path,
            *,
            expected_database_identity,
            cancelled_callback=None,
            connection_callback=None,
        ):
            self.assertEqual(expected_database_identity, identity)
            self.assertTrue(callable(cancelled_callback))
            self.assertTrue(callable(connection_callback))
            calls.append(("basic_runs", database_path))
            return {1: {"guid": "guid-1", "run_timestamp": 123.0}}

        with (
            patch.object(database_module, "database_access_error", access_error),
            patch.object(database_module, "get_runs_basic_via_sql", get_runs),
        ):
            service = _RejectedTrustedService()
            worker = main_window.DatabaseLoadWorker(7, path, trusted_service=service)
            statuses = []
            finished = []
            worker.signals.status.connect(lambda *args: statuses.append(args))
            worker.signals.finished.connect(lambda *args: finished.append(args))

            worker.run()

        self.assertTrue(service.closed)
        self.assertEqual(calls, [("access", path), ("basic_runs", path)])
        self.assertEqual(
            statuses,
            [
                (7, "Opening trusted live database..."),
                (7, "Checking database access for snapshot fallback..."),
                (7, "Opening snapshot fallback read-only..."),
                (7, "Loading basic run list..."),
            ],
        )
        self.assertEqual(
            finished,
            [(7, path, {1: {"guid": "guid-1", "run_timestamp": 123.0}}, None)],
        )

    def test_database_load_worker_reports_access_error(self):
        path = self._snapshot_source("locked.db")
        with patch.object(database_module, "database_access_error", return_value="locked database"):
            worker = main_window.DatabaseLoadWorker(3, path, trusted_service=_RejectedTrustedService())
            finished = []
            worker.signals.finished.connect(lambda *args: finished.append(args))

            worker.run()

        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0][:3], (3, path, {}))
        self.assertEqual(finished[0][3], "locked database")

    def test_database_load_worker_preserves_unverifiable_wal_error_type(self):
        path = self._snapshot_source("unverifiable.db")
        access_error = database_module._DatabaseAccessErrorMessage(
            "unverifiable WAL with owner-checkpoint guidance",
            UnverifiableDatabaseWalError.__name__,
        )
        with patch.object(database_module, "database_access_error", return_value=access_error):
            worker = main_window.DatabaseLoadWorker(3, path, trusted_service=_RejectedTrustedService())
            finished = []
            worker.signals.finished.connect(lambda *args: finished.append(args))

            worker.run()

        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0][:3], (3, path, {}))
        self.assertIsInstance(finished[0][3], UnverifiableDatabaseWalError)
        self.assertEqual(str(finished[0][3]), str(access_error))

    def test_unverifiable_wal_skips_cloud_hydration_retry(self):
        access_error = database_module._DatabaseAccessErrorMessage(
            "unverifiable WAL with owner-checkpoint guidance",
            UnverifiableDatabaseWalError.__name__,
        )
        with tempfile.NamedTemporaryFile(
            prefix="OneDrive-",
            suffix=".db",
        ) as database:
            with (
                patch.object(
                    database_module,
                    "database_is_likely_cloud_placeholder",
                    return_value=False,
                ),
                patch.object(
                    database_module,
                    "database_access_error",
                    return_value=access_error,
                ) as probe,
                patch.object(
                    database_module,
                    "prefetch_database_file_with_timeout",
                ) as prefetch,
            ):
                worker = main_window.DatabaseLoadWorker(
                    4,
                    database.name,
                    trusted_service=_RejectedTrustedService(),
                )
                finished = []
                worker.signals.finished.connect(lambda *args: finished.append(args))

                worker.run()

        probe.assert_called_once()
        prefetch.assert_not_called()
        self.assertEqual(len(finished), 1)
        self.assertIsInstance(finished[0][3], UnverifiableDatabaseWalError)

    def test_failed_database_load_preserves_active_database(self):
        active_database = get_DB_location()
        old_access_error = database_module.database_access_error
        old_get_runs = database_module.get_runs_basic_via_sql

        set_qcodes_database_location("active.db")
        database_module.database_access_error = lambda _path, **_kwargs: None

        def fail_to_get_runs(_database_path, cancelled_callback=None):
            self.assertTrue(callable(cancelled_callback))
            raise RuntimeError("broken run table")

        database_module.get_runs_basic_via_sql = fail_to_get_runs
        try:
            worker = main_window.DatabaseLoadWorker(10, "failed.db")
            worker.run()

            self.assertEqual(get_DB_location(), "active.db")
        finally:
            database_module.database_access_error = old_access_error
            database_module.get_runs_basic_via_sql = old_get_runs
            set_qcodes_database_location(active_database)

    def test_cancelled_database_load_preserves_active_database(self):
        active_database = get_DB_location()
        old_access_error = database_module.database_access_error
        old_get_runs = database_module.get_runs_basic_via_sql

        set_qcodes_database_location("active.db")
        database_module.database_access_error = lambda _path, **_kwargs: None
        try:
            worker = main_window.DatabaseLoadWorker(11, "cancelled.db")

            def cancel_while_getting_runs(_database_path, cancelled_callback=None):
                self.assertTrue(callable(cancelled_callback))
                worker.cancel()
                return {}

            database_module.get_runs_basic_via_sql = cancel_while_getting_runs
            worker.run()

            self.assertEqual(get_DB_location(), "active.db")
        finally:
            database_module.database_access_error = old_access_error
            database_module.get_runs_basic_via_sql = old_get_runs
            set_qcodes_database_location(active_database)

    def test_stale_database_load_preserves_active_database(self):
        active_database = get_DB_location()
        old_access_error = database_module.database_access_error
        old_get_runs = database_module.get_runs_basic_via_sql

        set_qcodes_database_location("active.db")
        database_module.database_access_error = lambda _path, **_kwargs: None
        database_module.get_runs_basic_via_sql = lambda _path, **_kwargs: {}
        try:
            harness = DatabaseLoadUiTestCase.Harness()
            seed_load(harness, generation=13)
            worker = main_window.DatabaseLoadWorker(12, "stale.db")
            worker.signals.finished.connect(
                lambda *args: harness.database_load_finished(*args)
            )

            worker.run()

            self.assertEqual(get_DB_location(), "active.db")
        finally:
            database_module.database_access_error = old_access_error
            database_module.get_runs_basic_via_sql = old_get_runs
            set_qcodes_database_location(active_database)

    def test_current_successful_database_load_commits_database(self):
        active_database = get_DB_location()
        path = self._snapshot_source("committed.db")
        runs = {1: {"guid": "guid-1", "run_timestamp": 123.0}}

        self.addCleanup(set_qcodes_database_location, active_database)
        set_qcodes_database_location("active.db")
        with (
            patch.object(database_module, "database_access_error", return_value=None),
            patch.object(database_module, "get_runs_basic_via_sql", return_value=runs),
        ):
            harness = DatabaseLoadUiTestCase.Harness()
            seed_load(harness, generation=14)
            seed_load(harness, active=True)
            seed_load(harness, state=DatabaseLoadSession(
                abspath=path,
                load_instance=database_instance(path),
            ))
            harness.fileTextbox.setText("active.db")
            worker = main_window.DatabaseLoadWorker(14, path, trusted_service=_RejectedTrustedService())
            worker.signals.finished.connect(
                lambda *args: harness.database_load_finished(*args)
            )

            worker.run()

            self.assertEqual(get_DB_location(), path)
            self.assertEqual(harness.remembered_databases, [path])
            self.assertEqual(harness.detail_loads, [(path, runs)])

    def test_database_load_worker_does_not_start_when_cancelled(self):
        old_placeholder = database_module.database_is_likely_cloud_placeholder
        old_access_error = database_module.database_access_error
        calls = []

        database_module.database_is_likely_cloud_placeholder = lambda _path: (
            calls.append("placeholder")
        )
        database_module.database_access_error = lambda _path, **_kwargs: calls.append(
            "access"
        )
        try:
            worker = main_window.DatabaseLoadWorker(4, "example.db")
            finished = []
            worker.signals.finished.connect(lambda *args: finished.append(args))

            worker.cancel()
            worker.run()
        finally:
            database_module.database_is_likely_cloud_placeholder = old_placeholder
            database_module.database_access_error = old_access_error

        self.assertEqual(calls, [])
        self.assertEqual(finished, [])

    def test_database_load_worker_stops_after_cancelled_prefetch(self):
        old_placeholder = database_module.database_is_likely_cloud_placeholder
        old_prefetch = database_module.prefetch_database_file_with_timeout
        old_access_error = database_module.database_access_error
        calls = []

        def prefetch(
            database_path,
            timeout=None,
            status_callback=None,
            cancelled_callback=None,
        ):
            calls.append(("prefetch", database_path, timeout))
            raise InterruptedError("Database load cancelled.")

        database_module.database_is_likely_cloud_placeholder = lambda _path: True
        database_module.prefetch_database_file_with_timeout = prefetch
        database_module.database_access_error = lambda _path, **_kwargs: calls.append(
            "access"
        )
        try:
            worker = main_window.DatabaseLoadWorker(5, "cloud.db", 8)
            finished = []
            worker.signals.finished.connect(lambda *args: finished.append(args))

            worker.run()
        finally:
            worker.cancel()
            self.assertTrue(worker.trusted_service.wait_closed(5))
            database_module.database_is_likely_cloud_placeholder = old_placeholder
            database_module.prefetch_database_file_with_timeout = old_prefetch
            database_module.database_access_error = old_access_error

        self.assertEqual(calls, [("prefetch", "cloud.db", 8)])
        self.assertEqual(finished, [])

    def test_database_load_worker_ignores_deleted_qt_signals_at_shutdown(self):
        class DeletedSignal:
            def emit(self, *args):
                raise RuntimeError(
                    "wrapped C/C++ object of type DatabaseLoadSignals has been deleted"
                )

        class DeletedSignals:
            status = DeletedSignal()
            finished = DeletedSignal()

        worker = main_window.DatabaseLoadWorker(6, "example.db")
        worker.signals = DeletedSignals()

        worker._emit_status("Checking database access...")
        worker._emit_finished({}, None)
        worker.cancel()
        self.assertTrue(worker.trusted_service.wait_closed(5))

    def test_database_load_worker_waits_for_cloud_sync_and_retries_probe(self):
        old_access_error = database_module.database_access_error
        old_label = database_module.database_cloud_storage_label
        old_placeholder = database_module.database_is_likely_cloud_placeholder
        old_prefetch = database_module.prefetch_database_file_with_timeout
        old_get_runs = database_module.get_runs_basic_via_sql
        calls = []

        access_results = iter(["timed out", None])

        def access_error(database_path, **_kwargs):
            calls.append(("access", database_path))
            return next(access_results)

        def prefetch(
            database_path,
            timeout=None,
            status_callback=None,
            cancelled_callback=None,
        ):
            calls.append(("prefetch", database_path, timeout))
            self.assertIsNotNone(cancelled_callback)
            status_callback("Waiting for OneDrive sync... 100% available")
            return 10

        database_module.database_access_error = access_error
        database_module.database_cloud_storage_label = lambda _path: "OneDrive"
        database_module.database_is_likely_cloud_placeholder = lambda _path: False
        database_module.prefetch_database_file_with_timeout = prefetch
        database_module.get_runs_basic_via_sql = lambda _path, **_kwargs: {}
        try:
            with tempfile.NamedTemporaryFile(suffix=".db") as database:
                worker = main_window.DatabaseLoadWorker(
                    9,
                    database.name,
                    12,
                    trusted_service=_RejectedTrustedService(),
                )
                statuses = []
                finished = []
                worker.signals.status.connect(lambda *args: statuses.append(args))
                worker.signals.finished.connect(lambda *args: finished.append(args))

                worker.run()
                expected_path = database.name
        finally:
            database_module.database_access_error = old_access_error
            database_module.database_cloud_storage_label = old_label
            database_module.database_is_likely_cloud_placeholder = old_placeholder
            database_module.prefetch_database_file_with_timeout = old_prefetch
            database_module.get_runs_basic_via_sql = old_get_runs

        self.assertEqual(
            calls,
            [
                ("access", expected_path),
                ("prefetch", expected_path, 12),
                ("access", expected_path),
            ],
        )
        self.assertIn((9, "Waiting for OneDrive sync... 100% available"), statuses)
        self.assertEqual(finished, [(9, expected_path, {}, None)])

    def test_database_detail_worker_emits_incremental_batches(self):
        old_iter_details = database_module.iter_run_detail_batches_via_sql
        calls = []

        def iter_details(
            database_path,
            run_ids,
            batch_size=1,
            infer_missing_shapes=True,
            include_storage_bytes=True,
            include_storage_estimate=False,
            include_read_setpoint_count=True,
            cancelled_callback=None,
            connection_callback=None,
        ):
            self.assertTrue(callable(cancelled_callback))
            self.assertTrue(callable(connection_callback))
            calls.append(
                (
                    database_path,
                    run_ids,
                    batch_size,
                    infer_missing_shapes,
                    include_storage_bytes,
                    include_storage_estimate,
                    include_read_setpoint_count,
                )
            )
            for run_id in run_ids:
                if run_id == 2:
                    yield {
                        2: {
                            "guid": "guid-2",
                            "result_count": 20,
                            "storage_bytes": 1000,
                            "storage_bytes_estimated": True,
                        }
                    }
                elif run_id == 1:
                    yield {1: {"guid": "guid-1", "result_count": 10}}

        database_module.iter_run_detail_batches_via_sql = iter_details
        try:
            worker = main_window.DatabaseDetailWorker(
                11,
                "details.db",
                [2, 1],
                batch_size=1,
            )
            statuses = []
            batches = []
            finished = []
            worker.signals.status.connect(lambda *args: statuses.append(args))
            worker.signals.batch_ready.connect(lambda *args: batches.append(args))
            worker.signals.finished.connect(lambda *args: finished.append(args))
            worker.prioritize_run_ids([1])

            worker.run()
        finally:
            database_module.iter_run_detail_batches_via_sql = old_iter_details

        self.assertEqual(
            calls,
            [
                ("details.db", [1], 1, False, False, True, True),
                ("details.db", [2], 1, False, False, True, True),
            ],
        )
        self.assertEqual(
            batches,
            [
                (11, "details.db", {1: {"guid": "guid-1", "result_count": 10}}),
                (
                    11,
                    "details.db",
                    {
                        2: {
                            "guid": "guid-2",
                            "result_count": 20,
                            "storage_bytes": 1000,
                            "storage_bytes_estimated": True,
                        },
                    },
                ),
            ],
        )
        self.assertEqual(
            statuses,
            [
                (11, "Loading run details... 0/2"),
                (11, "Loading run details... 1/2"),
                (11, "Loading run details... 2/2"),
            ],
        )
        self.assertEqual(finished, [(11, "details.db", None)])

    def test_database_expensive_detail_worker_prioritizes_shape_and_storage_batches(
        self,
    ):
        old_iter_shapes = database_module.iter_run_shape_batches_via_sql
        old_iter_storage = database_module.iter_run_storage_batches_via_sql
        calls = []

        def iter_shapes(
            database_path,
            run_ids,
            batch_size=1,
            cancelled_callback=None,
            connection_callback=None,
        ):
            self.assertTrue(callable(cancelled_callback))
            self.assertTrue(callable(connection_callback))
            calls.append(("shapes", database_path, run_ids, batch_size))
            if 1 in run_ids:
                yield {
                    1: {"guid": "guid-1", "setpoint_shape": [10], "setpoint_count": 10}
                }

        def iter_storage(
            database_path,
            run_ids,
            batch_size=25,
            cancelled_callback=None,
            connection_callback=None,
        ):
            self.assertTrue(callable(cancelled_callback))
            self.assertTrue(callable(connection_callback))
            calls.append(("storage", database_path, run_ids, batch_size))
            if 1 in run_ids:
                yield {
                    1: {
                        "guid": "guid-1",
                        "storage_bytes": 2000,
                        "storage_bytes_estimated": False,
                    }
                }

        database_module.iter_run_shape_batches_via_sql = iter_shapes
        database_module.iter_run_storage_batches_via_sql = iter_storage
        try:
            worker = main_window.DatabaseExpensiveDetailWorker(
                12,
                "details.db",
                [2, 1],
                batch_size=2,
            )
            statuses = []
            batches = []
            finished = []
            worker.signals.status.connect(lambda *args: statuses.append(args))
            worker.signals.batch_ready.connect(lambda *args: batches.append(args))
            worker.signals.finished.connect(lambda *args: finished.append(args))
            worker.prioritize_run_ids([1])

            worker.run()
        finally:
            database_module.iter_run_shape_batches_via_sql = old_iter_shapes
            database_module.iter_run_storage_batches_via_sql = old_iter_storage

        self.assertEqual(
            calls,
            [
                ("shapes", "details.db", [1, 2], 2),
                ("storage", "details.db", [1, 2], 25),
            ],
        )
        self.assertEqual(
            batches,
            [
                (
                    12,
                    "details.db",
                    {
                        1: {
                            "guid": "guid-1",
                            "setpoint_shape": [10],
                            "setpoint_count": 10,
                        }
                    },
                ),
                (
                    12,
                    "details.db",
                    {
                        1: {
                            "guid": "guid-1",
                            "storage_bytes": 2000,
                            "storage_bytes_estimated": False,
                        },
                    },
                ),
            ],
        )
        self.assertEqual(
            statuses,
            [
                (12, "Loading setpoint shapes... 0/2"),
                (12, "Loading setpoint shapes... 2/2"),
                (12, "Loading exact run sizes... 0/2"),
                (12, "Loading exact run sizes... 2/2"),
            ],
        )
        self.assertEqual(finished, [(12, "details.db", None)])


class DatabaseLoadRequestTestCase(unittest.TestCase):
    def test_load_database_path_rejects_missing_file_before_starting_worker(self):
        class Harness(database_actions.DatabaseActionsMixin, RunActionHost):
            def __init__(self):
                seed_load(self)
                self.errors = []

            def show_error(self, title, message, details=None):
                self.errors.append((title, message, details))

        harness = Harness()

        self.assertFalse(harness.load_database_path("missing.db"))
        self.assertEqual(harness.errors[0][0], "Database Load Failed")
        self.assertIn("could not be found", harness.errors[0][1])


class DatabaseDropTestCase(unittest.TestCase):
    def test_database_field_shows_hint_until_leave_or_drop(self):
        field = main_window.DatabasePathLineEdit()
        field.setReadOnly(True)
        field.setText(os.path.abspath("current.db"))
        field.show()
        self.addCleanup(field.close)
        hint = field.findChild(qtw.QLabel)
        self.assertFalse(hint.isVisible())
        opened = []
        field.databaseDropped.connect(opened.append)
        actions = QtCore.Qt.DropAction.CopyAction | QtCore.Qt.DropAction.MoveAction
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            mime = QtCore.QMimeData()
            mime.setUrls([QtCore.QUrl.fromLocalFile(database.name)])
            args = (actions, mime, QtCore.Qt.MouseButton.LeftButton,
                    QtCore.Qt.KeyboardModifier.ShiftModifier)
            for finish in ("leave", "drop"):
                with self.subTest(finish=finish):
                    for event_type in (QtGui.QDragEnterEvent, QtGui.QDragMoveEvent):
                        event = event_type(QtCore.QPoint(3, 3), *args)
                        qtw.QApplication.sendEvent(field, event)
                        self.assertTrue(event.isAccepted())
                        self.assertEqual(event.dropAction(), QtCore.Qt.DropAction.CopyAction)
                        self.assertTrue(hint.isVisible())
                        self.assertEqual(hint.text(), "Drop to open database")
                        self.assertEqual(hint.geometry(), field.rect())
                        self.assertEqual(field.text(), os.path.abspath("current.db"))
                    if finish == "leave":
                        qtw.QApplication.sendEvent(field, QtGui.QDragLeaveEvent())
                        self.assertEqual(opened, [])
                    else:
                        drop = QtGui.QDropEvent(QtCore.QPointF(3, 3), *args)
                        qtw.QApplication.sendEvent(field, drop)
                        self.assertTrue(drop.isAccepted())
                        self.assertEqual(drop.dropAction(), QtCore.Qt.DropAction.CopyAction)
                        self.assertEqual(opened, [database.name])
                    self.assertFalse(hint.isVisible())
                    self.assertEqual(field.displayText(), "current.db")

    def test_database_field_rejects_invalid_files_and_move_only_drags(self):
        field = main_window.DatabasePathLineEdit()
        field.show()
        self.addCleanup(field.close)
        with (
            tempfile.NamedTemporaryFile(suffix=".db") as database,
            tempfile.NamedTemporaryFile(suffix=".txt") as other_file,
        ):
            for path, action in ((database.name, QtCore.Qt.DropAction.MoveAction),
                                 (other_file.name, QtCore.Qt.DropAction.CopyAction)):
                with self.subTest(path=path, action=action):
                    mime = QtCore.QMimeData()
                    mime.setUrls([QtCore.QUrl.fromLocalFile(path)])
                    event = QtGui.QDragEnterEvent(
                        QtCore.QPoint(3, 3), action, mime, QtCore.Qt.MouseButton.LeftButton,
                        QtCore.Qt.KeyboardModifier.NoModifier,
                    )
                    qtw.QApplication.sendEvent(field, event)
                    self.assertFalse(event.isAccepted())
                    self.assertFalse(field.findChild(qtw.QLabel).isVisible())

    def test_database_info_report_summarises_qcodes_tables(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = str(Path(temp_dir) / "info.db")
            conn = sqlite3.connect(database_path)
            try:
                conn.execute(
                    "CREATE TABLE experiments (exp_id INTEGER PRIMARY KEY, name TEXT, sample_name TEXT)"
                )
                conn.execute("""
                  CREATE TABLE runs (
                      run_id INTEGER PRIMARY KEY,
                      name TEXT,
                      run_timestamp REAL,
                      completed_timestamp REAL,
                      is_completed INTEGER,
                      guid TEXT
                  )
                """)
                conn.execute(
                    "INSERT INTO experiments (exp_id, name, sample_name) VALUES (1, 'exp', 'sample')"
                )
                conn.execute(
                    """
                    INSERT INTO runs
                    (run_id, name, run_timestamp, completed_timestamp, is_completed, guid)
                    VALUES (3, 'measurement', 1768129603, 1768129626, 1, 'guid-3')
                    """
                )
                conn.commit()
            finally:
                conn.close()

            report = main_window.database_info_report(database_path)
            rows = database_module.database_info_rows(database_path)

        self.assertIn("Runs: 1", report)
        self.assertIn("Experiments: 1", report)
        self.assertIn("Latest run ID: 3", report)
        self.assertIn("Latest run GUID: guid-3", report)
        self.assertIn(("Runs", "1"), rows)
        self.assertIn(("Latest run GUID", "guid-3"), rows)
        self.assertIn("Database schema version:", report)
        self.assertIn("Last modified:", report)
        self.assertNotIn("Selected run ID:", report)
        self.assertNotIn("Installed QCoDeS version:", report)
        self.assertNotIn("QCoDeS active database:", report)
        self.assertNotIn("SQLite version:", report)

    def test_database_info_dialog_displays_copyable_table(self):
        dialog = database_actions.DatabaseInfoDialog(
            [
                ("Database", "demo.db"),
                ("Path", "C:/data/demo.db"),
            ]
        )

        try:
            table = dialog.table

            self.assertIsInstance(table, database_actions.CopyableTableWidget)
            self.assertEqual(dialog.windowTitle(), "Database information")
            self.assertEqual(table.objectName(), "databaseInfoTable")
            self.assertEqual(
                [table.horizontalHeaderItem(col).text() for col in range(2)],
                ["Field", "Value"],
            )
            self.assertEqual(
                table.selectionBehavior(),
                qtw.QAbstractItemView.SelectionBehavior.SelectRows,
            )
            self.assertEqual(table.item(0, 0).text(), "Database")
            self.assertEqual(table.item(0, 1).text(), "demo.db")

            table.selectRow(1)
            table.copySelection()

            self.assertEqual(
                qtw.QApplication.clipboard().text(), "Path\tC:/data/demo.db"
            )

            dialog.copyAll()

            self.assertEqual(
                qtw.QApplication.clipboard().text(),
                "Database\tdemo.db\nPath\tC:/data/demo.db",
            )
        finally:
            dialog.deleteLater()

    def test_database_path_from_mime_data_accepts_one_local_db_file(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as database:
            mime_data = QtCore.QMimeData()
            mime_data.setUrls([QtCore.QUrl.fromLocalFile(database.name)])

            self.assertEqual(
                main_window.database_path_from_mime_data(mime_data), database.name
            )

    def test_database_path_from_mime_data_rejects_ambiguous_or_non_db_drops(self):
        with (
            tempfile.NamedTemporaryFile(suffix=".db") as database,
            tempfile.NamedTemporaryFile(suffix=".txt") as text_file,
        ):
            text_drop = QtCore.QMimeData()
            text_drop.setUrls([QtCore.QUrl.fromLocalFile(text_file.name)])

            multiple_drop = QtCore.QMimeData()
            multiple_drop.setUrls(
                [
                    QtCore.QUrl.fromLocalFile(database.name),
                    QtCore.QUrl.fromLocalFile(text_file.name),
                ]
            )

            self.assertIsNone(main_window.database_path_from_mime_data(text_drop))
            self.assertIsNone(main_window.database_path_from_mime_data(multiple_drop))
