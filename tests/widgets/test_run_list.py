import traceback
import unittest
from unittest.mock import patch

import numpy as np
from PyQt6 import QtCore, QtGui
from PyQt6 import QtWidgets as qtw
from PyQt6.QtTest import QTest

from qplot.datahandling.trusted_presentation import (
    TRUSTED_PRESENTATION_MAX_FIELD_VALUE_BYTES,
    bounded_selected_run_fields,
)
from qplot.windows._widgets import treeWidgets
from qplot.windows._widgets.preview import (
    DraggablePreviewImageLabel,
    render_sparkline_preview,
)


def test_metadata_lookup_returns_independent_fields_for_the_current_row():
    tree = treeWidgets.RunList()
    try:
        tree.addRuns({7: {"guid": "one", "result_count": 12}})
        fields = tree.metadata_for_guid("one")
        fields["result_count"] = -1
        assert tree.metadata_for_guid("one")["result_count"] == 12
        tree.updateRuns({7: {"guid": "one", "result_count": 18}})
        assert tree.metadata_for_guid("one")["result_count"] == 18
        assert fields["result_count"] == -1
        tree.clear()
        assert tree.metadata_for_guid("one") == {}
    finally:
        tree.deleteLater()


def test_preview_threshold_applies_only_after_page_acceptance(monkeypatch):
    monkeypatch.setattr(treeWidgets, "MAX_RUN_PREVIEW_WIDGETS", 2)
    tree = treeWidgets.RunList()
    try:
        tree.addRuns({1: {"guid": "a", "measure_parameters": ["signal"]}})
        selected = tree.item_for_run_id(1)
        tree.setCurrentItem(selected)
        tree.set_run_previews("a", [{
            "parameter": "signal",
            "axes": ["x"],
            "title": "signal vs x",
            "image": render_sparkline_preview(np.arange(2.), np.arange(2.), size=40),
        }])
        assert tree.run_preview_is_ready("a")
        page = {2: {"guid": "b"}, 3: {"guid": "c"}}
        for gate in ("continue_loading", "commit_check"):
            assert not tree.addRuns(page, **{gate: lambda: False})
            assert tree.topLevelItemCount() == tree.maxRunId == 1
            assert tree.isSortingEnabled() and not tree.uniformRowHeights()
            assert tree.currentItem() is selected and tree.watching == [selected]
            assert tree.accepts_run_preview("a") and tree.run_preview_is_ready("a")
        assert tree.addRuns(page)
        assert tree.topLevelItemCount() == tree.maxRunId == 3
        assert tree.currentItem() is selected and tree.uniformRowHeights()
        assert not tree.accepts_run_preview("a")
        assert selected.text(tree.cols.index("Measurements")) == "1"
    finally:
        tree.deleteLater()


def test_threshold_crossing_does_not_compact_a_replacement_view(monkeypatch):
    monkeypatch.setattr(treeWidgets, "MAX_RUN_PREVIEW_WIDGETS", 2)
    monkeypatch.setattr(treeWidgets, "RUN_LIST_EVENT_YIELD_ROWS", 1)
    tree = treeWidgets.RunList()
    try:
        tree.addRuns({1: {"guid": "a"}})

        def replace():
            tree.clear()
            tree.addRuns({7: {"guid": "new"}})

        QtCore.QTimer.singleShot(0, replace)
        assert not tree.addRuns({2: {"guid": "b"}, 3: {"guid": "c"}})
        assert tree.topLevelItemCount() == 1 and tree.maxRunId == 7
        assert tree.accepts_run_preview("new") and not tree.uniformRowHeights()
    finally:
        tree.deleteLater()


def test_detail_completion_keeps_id_layout_and_sorts_updated_sizes(qapplication):
    tree = treeWidgets.RunList()
    try:
        tree.addRuns({1: {"guid": "a"}, 2: {"guid": "b", "storage_bytes": 10}})
        tree.sortItems(0, QtCore.Qt.SortOrder.AscendingOrder)
        selected = tree.item_for_run_id(1)
        tree.setCurrentItem(selected)
        tree.set_metadata_loading(("a",))
        qapplication.processEvents()
        layouts = []
        tree.model().layoutChanged.connect(lambda: layouts.append(True))
        tree.updateRuns({1: {"guid": "a", "storage_bytes": 20}})
        tree.set_metadata_loading(("a",), loading=False)
        qapplication.processEvents()
        assert not layouts
        column = tree.cols.index("Size")
        tree.sortItems(column, QtCore.Qt.SortOrder.AscendingOrder)
        assert tree.topLevelItem(1) is selected
        tree.set_metadata_loading(("a",), columns=("Size",))
        tree.updateRuns({1: {"guid": "a", "storage_bytes": 5}})
        tree.set_metadata_loading(("a",), columns=("Size",), loading=False)
        assert tree.topLevelItem(0) is tree.currentItem() is selected
        assert "Loading" not in selected.text(column)
    finally:
        tree.deleteLater()


class RunListTooltipTestCase(unittest.TestCase):
    def test_hovered_pending_selection_uses_the_same_colours_as_ordinary_cells(self):
        tree = treeWidgets.RunList()
        try:
            tree.setStyleSheet(
                "QTreeView::item:selected:hover { background: #dcecff; color: black; }"
            )
            tree.addRuns({1: {"guid": "pending", "is_completed": True}})
            tree.set_metadata_loading(("pending",))
            tree.ensurePolished()
            item = tree._item_for_guid("pending")
            state = qtw.QStyle.StateFlag
            option = qtw.QStyleOptionViewItem()
            option.initFrom(tree)
            option.widget = tree
            option.state = state.State_Enabled | state.State_Selected | state.State_MouseOver
            option.rect = QtCore.QRect(0, 0, 180, 32)

            def render(delegate, index):
                image = QtGui.QImage(180, 32, QtGui.QImage.Format.Format_RGB32)
                image.fill(QtGui.QColor("white"))
                painter = QtGui.QPainter(image)
                try:
                    delegate.paint(painter, option, index)
                finally:
                    painter.end()
                return image

            for column in ("Setpoints", "Size"):
                index = tree.indexFromItem(item, tree.cols.index(column))
                self.assertTrue(index.data(treeWidgets.METADATA_LOADING_ROLE))
                self.assertEqual(
                    render(tree.itemDelegateForIndex(index), index),
                    render(qtw.QStyledItemDelegate(tree), index),
                )
        finally:
            tree.close()

    def test_pending_metadata_is_muted_without_changing_known_values_or_run_data(self):
        run_list = treeWidgets.RunList()
        runs = {1: {"guid": "pending", "name": "unknown", "is_completed": True, "result_count": 12}}
        run_list.addRuns(runs)
        item = run_list._item_for_guid("pending")
        original = run_list.all_run_metadata()
        column = run_list.cols.index
        duration = column("Duration")
        try:
            run_list.set_metadata_loading(("pending",))

            self.assertEqual(item.text(duration), "Loading…")
            points = column("Setpoints")
            self.assertEqual(item.text(points), "Pending")
            self.assertTrue(item.data(points, treeWidgets.METADATA_LOADING_ROLE))
            self.assertIn("Pending", item.data(points, QtCore.Qt.ItemDataRole.AccessibleTextRole))
            self.assertEqual(item.text(column("Status")), "Completed")
            self.assertEqual(item.text(column("Name")), "unknown")
            self.assertTrue(item.data(duration, treeWidgets.METADATA_LOADING_ROLE))
            self.assertEqual(item.data(duration, QtCore.Qt.ItemDataRole.AccessibleTextRole),
                             "Loading run metadata")
            self.assertEqual(run_list.all_run_metadata(), original)

            run_list.updateRuns({1: {"guid": "pending", "run_timestamp": 100.,
                                    "completed_timestamp": 102., "storage_bytes": 4096}})
            self.assertEqual(item.text(duration), "2.0 s")
            self.assertEqual(item.text(column("Size")), "4.0 KB")
            self.assertFalse(item.data(duration, treeWidgets.METADATA_LOADING_ROLE))
            self.assertIsNone(item.data(duration, QtCore.Qt.ItemDataRole.AccessibleTextRole))
            self.assertEqual(item.data(duration, QtCore.Qt.ItemDataRole.UserRole), 2.)

            run_list.set_metadata_loading(("pending",), loading=False)
            self.assertEqual(item.text(duration), "2.0 s")
            self.assertEqual(item.text(points), "Unknown")
            self.assertFalse(item.data(points, treeWidgets.METADATA_LOADING_ROLE))
            self.assertFalse(item.loading_columns)
        finally:
            run_list.deleteLater()

    def test_partial_loading_survives_refresh_and_clears_on_cancellation(self):
        run_list = treeWidgets.RunList()
        run_list.addRuns({1: {"guid": "pending", "is_completed": 0},
                          2: {"guid": "unavailable"}})
        item = run_list._item_for_guid("pending")
        unavailable = run_list._item_for_guid("unavailable")
        column = run_list.cols.index
        try:
            run_list.set_metadata_loading(run_ids=(1,), columns=("Size", "Started"))
            run_list.checkWatching({"pending": {"result_count": 3}})
            self.assertEqual(item.text(column("Size")), "Loading…")
            self.assertEqual(unavailable.text(column("Size")), "Unknown")
            self.assertEqual(unavailable.text(column("Completed")), "Unknown")
            self.assertEqual(item.text(column("Completed")), "Ongoing")

            run_list.set_metadata_loading(("pending",), columns=("Started",), loading=False)
            self.assertEqual(item.text(column("Started")), "Unknown")
            self.assertEqual(item.text(column("Size")), "Loading…")
            run_list.set_metadata_loading(loading=False)
            self.assertEqual(item.text(column("Size")), "Unknown")
            self.assertNotIn("Loading", item.toolTip(column("Size")))
        finally:
            run_list.deleteLater()

    def test_controller_data_paths_do_not_open_database(self):
        database_access = AssertionError("RunList attempted database access")
        with (
            patch(
                "qcodes.dataset.sqlite.database.get_DB_location",
                side_effect=database_access,
            ),
            patch(
                "qplot.datahandling.get_runs_via_sql",
                side_effect=database_access,
            ),
            patch(
                "qplot.datahandling.get_run_status",
                side_effect=database_access,
            ),
        ):
            run_list = treeWidgets.RunList(initalize=True)
            runs = {
                1: {
                    "guid": "controller-guid",
                    "sweep_parameters": ["x"],
                    "measure_parameters": ["signal"],
                    "is_completed": False,
                    "result_count": 1,
                },
            }
            self.assertIs(run_list.setRuns(runs), runs)

            updated = run_list.checkWatching(
                {
                    "controller-guid": {
                        "is_completed": True,
                        "completed_timestamp": 120.0,
                        "result_count": 2,
                    },
                }
            )

        self.assertEqual(run_list.topLevelItemCount(), 1)
        self.assertTrue(updated[1]["is_completed"])

    def test_large_basic_run_publication_yields_to_qt_timers(self):
        run_list = treeWidgets.RunList()
        ticks = []
        timer = QtCore.QTimer()
        timer.setInterval(0)
        timer.timeout.connect(lambda: ticks.append(True))
        runs = {
            run_id: {
                "guid": f"guid-{run_id}",
                "sweep_parameters": [],
                "measure_parameters": [],
                "is_completed": True,
            }
            for run_id in range(1, 602)
        }
        try:
            timer.start()
            run_list.addRuns(runs)
            timer.stop()

            self.assertEqual(run_list.topLevelItemCount(), len(runs))
            self.assertTrue(ticks)
        finally:
            timer.stop()
            run_list.deleteLater()
            qtw.QApplication.sendPostedEvents(
                None,
                QtCore.QEvent.Type.DeferredDelete,
            )
            qtw.QApplication.processEvents()

    def test_large_basic_run_publication_rolls_back_an_aborted_page(self):
        run_list = treeWidgets.RunList()
        initial_run = {
            1: {
                "guid": "guid-1",
                "sweep_parameters": [],
                "measure_parameters": [],
                "is_completed": True,
            }
        }
        page = {
            run_id: {
                "guid": f"guid-{run_id}",
                "sweep_parameters": [],
                "measure_parameters": [],
                "is_completed": True,
            }
            for run_id in range(2, 303)
        }
        continuation_checks = 0

        def continue_loading():
            nonlocal continuation_checks
            continuation_checks += 1
            # The 251st check follows the nested Qt event-loop yield after
            # the first 250 rows have already been staged.
            return continuation_checks <= 250

        try:
            self.assertTrue(run_list.addRuns(initial_run))

            self.assertFalse(run_list.addRuns(page, continue_loading=continue_loading))

            self.assertEqual(continuation_checks, 251)
            self.assertEqual(run_list.maxRunId, 1)
            self.assertEqual(run_list.topLevelItemCount(), 1)
            self.assertEqual(run_list.topLevelItem(0).guid, "guid-1")
            self.assertIsNone(run_list._item_for_guid("guid-251"))
            self.assertEqual(run_list.watching, [])
        finally:
            run_list.deleteLater()
            qtw.QApplication.sendPostedEvents(
                None,
                QtCore.QEvent.Type.DeferredDelete,
            )
            qtw.QApplication.processEvents()

    def test_selection_signals_distinguish_single_and_non_single_rows(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False
        try:
            run_list = treeWidgets.RunList()
            run_list.resize(640, 180)
            run_list.addRuns(
                {
                    1: {
                        "guid": "guid-1",
                        "sweep_parameters": [],
                        "measure_parameters": [],
                    },
                    2: {
                        "guid": "guid-2",
                        "sweep_parameters": [],
                        "measure_parameters": [],
                    },
                }
            )
            selected = []
            non_single = []
            run_list.selected.connect(selected.append)
            run_list.nonSingleSelection.connect(lambda: non_single.append(True))

            first = run_list.topLevelItem(0)
            second = run_list.topLevelItem(1)
            run_list.show()
            qtw.QApplication.processEvents()

            # Keyboard navigation remains a valid one-row selection.
            run_list.setCurrentItem(first)
            QTest.keyClick(run_list, QtCore.Qt.Key.Key_Down)
            self.assertEqual(selected[-1], run_list.currentItem().guid)
            self.assertGreaterEqual(len(selected), 2)
            self.assertEqual(non_single, [])

            # Ctrl-clicking the current item leaves no selected row.
            second_rect = run_list.visualItemRect(second)
            QTest.mouseClick(
                run_list.viewport(),
                QtCore.Qt.MouseButton.LeftButton,
                QtCore.Qt.KeyboardModifier.ControlModifier,
                second_rect.center(),
            )
            self.assertEqual(run_list.selectedItems(), [])
            self.assertEqual(non_single, [True])

            # Multiple selected rows also explicitly invalidate a single target.
            run_list.setSelectionMode(
                qtw.QAbstractItemView.SelectionMode.ExtendedSelection
            )
            first.setSelected(True)
            second.setSelected(True)
            self.assertCountEqual(run_list.selectedItems(), [first, second])
            self.assertEqual(non_single, [True, True])

            run_list.setCurrentItem(first)
            self.assertEqual(selected[-1], "guid-1")

            # Database-load code can still clear programmatically without an
            # invalidation signal while source signals are blocked.
            run_list.blockSignals(True)
            run_list.clearSelection()
            run_list.blockSignals(False)
            self.assertEqual(non_single, [True, True])
        finally:
            if "run_list" in locals():
                # QTest.mouseClick leaves the synthetic Ctrl modifier on
                # QApplication, affecting later ExtendedSelection widgets.
                QTest.keyRelease(run_list, QtCore.Qt.Key.Key_Control)
                run_list.hide()
                run_list.deleteLater()
                qtw.QApplication.sendPostedEvents(
                    None,
                    QtCore.QEvent.Type.DeferredDelete,
                )
                qtw.QApplication.processEvents()
            treeWidgets.isfile = old_isfile

    def test_format_timestamp_tolerates_malformed_database_values(self):
        self.assertEqual(treeWidgets.format_timestamp("not-a-timestamp"), "unknown")
        self.assertEqual(treeWidgets.format_timestamp(float("nan")), "unknown")
        self.assertEqual(treeWidgets.format_timestamp(10**30), "unknown")

    def test_add_runs_displays_run_with_missing_timestamp(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    2: {
                        "run_timestamp": None,
                        "completed_timestamp": None,
                        "is_completed": False,
                        "guid": "guid-2",
                        "sweep_parameters": [],
                        "measure_parameters": [],
                        "result_count": 0,
                    },
                    3: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "guid-3",
                        "sweep_parameters": [],
                        "measure_parameters": ["signal"],
                        "result_count": 1,
                    },
                }
            )

            self.assertEqual(run_list.maxRunId, 3)
            self.assertEqual(run_list.topLevelItemCount(), 2)
            missing_timestamp_item = next(
                run_list.topLevelItem(index)
                for index in range(run_list.topLevelItemCount())
                if run_list.topLevelItem(index).guid == "guid-2"
            )
            self.assertEqual(
                missing_timestamp_item.text(run_list.cols.index("Started")),
                "Unknown",
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_run_tooltip_summarises_parameters(self):
        tooltip = treeWidgets.run_tooltip_text(
            {
                "sweep_parameters": ["dac_ch1", "dac_ch2"],
                "measure_parameters": ["dmm_v1", "dmm_v2"],
                "run_timestamp": 100.0,
                "completed_timestamp": None,
                "is_completed": False,
                "result_count": 25,
                "expected_results": 100,
                "setpoint_count": 100,
                "setpoint_count_source": "planned",
                "read_setpoint_count": 25,
            }
        )

        self.assertTrue(tooltip.startswith("<table"))
        self.assertEqual(tooltip.count("<tr>"), 3)
        self.assertIn("<td style='padding:0 0.5em 0 0'>Sweep</td>", tooltip)
        self.assertIn(
            "<td nowrap='nowrap' style='padding:0; white-space:nowrap'>"
            "(dac_ch1,&nbsp;dac_ch2)</td>",
            tooltip,
        )
        self.assertIn("<td style='padding:0 0.5em 0 0'>Measure</td>", tooltip)
        self.assertIn(
            "<td nowrap='nowrap' style='padding:0; white-space:nowrap'>"
            "(dmm_v1,&nbsp;dmm_v2)</td>",
            tooltip,
        )
        self.assertIn("Status</td>", tooltip)
        self.assertIn("Running (25.0%)</td>", tooltip)
        self.assertNotIn("Duration", tooltip)

    def test_format_point_count_summarises_multidimensional_sweeps(self):
        self.assertEqual(
            treeWidgets.format_point_count(
                {
                    "point_shape": [10, 100],
                    "expected_results": 1000,
                }
            ),
            "1,000 = 10 × 100",
        )

    def test_format_point_count_suppresses_duplicate_one_dimensional_shape(self):
        self.assertEqual(
            treeWidgets.format_point_count(
                {
                    "setpoint_shape": [10],
                    "setpoint_count": 10,
                    "point_shape": [10],
                    "expected_results": 10,
                }
            ),
            "10",
        )

    def test_format_point_count_keeps_non_duplicate_one_dimensional_shape(self):
        self.assertEqual(
            treeWidgets.format_point_count(
                {
                    "point_shape": [10],
                    "expected_results": 20,
                }
            ),
            "20 = 10",
        )

    def test_format_point_count_uses_setpoint_shape_without_measurement_factor(self):
        self.assertEqual(
            treeWidgets.format_point_count(
                {
                    "setpoint_shape": [108, 861],
                    "setpoint_count": 92_988,
                    "point_shape": [108, 861, 2],
                    "expected_results": 185_976,
                }
            ),
            "92,988 = 108 × 861",
        )

    def test_format_point_count_distinguishes_acquired_from_planned_grid(self):
        self.assertEqual(
            treeWidgets.format_point_count(
                {
                    "setpoint_shape": [108, 861],
                    "setpoint_shape_source": "planned",
                    "setpoint_count": 92_988,
                    "setpoint_count_source": "planned",
                    "read_setpoint_count": 92_564,
                    "result_count": 92_564,
                }
            ),
            "92,564 / 92,988 = 108 × 861",
        )

    def test_format_point_count_never_falls_back_to_physical_result_watermark(self):
        self.assertEqual(
            treeWidgets.format_point_count({"result_count": 185_976}),
            "unknown",
        )

    def test_unplanned_live_run_cannot_report_a_completed_fraction(self):
        live = {
            "is_completed": False,
            "result_count": 7,
            "setpoint_count_source": "observed",
            "read_setpoint_count": 7,
            "setpoint_count": 7,
        }
        self.assertEqual(treeWidgets.format_complete_cell(live), "Running (unknown)")
        self.assertIsNone(treeWidgets.complete_cell_sort_value(live))
        self.assertIn("Running (unknown)", treeWidgets.run_tooltip_plain_text(live))
        live.update(expected_results=14, expected_results_source="planned")
        self.assertEqual(treeWidgets.format_complete_cell(live), "Running (50.0%)")

    def test_running_status_uses_measured_setpoints_not_result_rows(self):
        metadata = {
            "setpoint_shape": [10, 100],
            "setpoint_count": 1000,
            "point_shape": [10, 100],
            "expected_results": 2000,
            "result_count": 1000,
            "read_setpoint_count": 600,
            "is_completed": False,
        }

        self.assertEqual(treeWidgets.format_point_count(metadata), "1,000 = 10 × 100")
        self.assertEqual(
            treeWidgets.format_complete_cell(metadata),
            "Running (60.0%)",
        )

    def test_running_status_can_report_all_planned_setpoints_as_measured(self):
        self.assertEqual(
            treeWidgets.format_complete_cell(
                {
                    "expected_results": 100,
                    "result_count": 100,
                    "setpoint_count": 100,
                    "read_setpoint_count": 100,
                    "is_completed": False,
                }
            ),
            "Running (100.0%)",
        )

    def test_running_status_uses_result_progress_while_setpoints_load(self):
        self.assertEqual(
            treeWidgets.format_complete_cell(
                {
                    "expected_results": 185_976,
                    "result_count": 185_976,
                    "is_completed": False,
                }
            ),
            "Running (100.0%)",
        )

    def test_interrupted_completed_run_reports_setpoint_progress(self):
        metadata = {
            "completed_timestamp": 12_345.6,
            "is_completed": True,
            "measurement_exception": "Traceback...\nKeyboardInterrupt\n",
            "result_count": 800,
            "read_setpoint_count": 400,
            "setpoint_count": 1000,
            "expected_results": 2000,
        }

        self.assertEqual(
            treeWidgets.format_complete_cell(metadata), "Interrupted (40.0%)"
        )
        self.assertEqual(treeWidgets.format_run_status(metadata), "Interrupted (40.0%)")
        self.assertEqual(treeWidgets.complete_cell_sort_value(metadata), 40.0)

    def test_array_record_count_is_not_scientific_progress(self):
        for exception, state in (
            (None, "Running"), ("KeyboardInterrupt", "Interrupted"), ("OSError: test", "Failed")
        ):
            with self.subTest(state=state):
                metadata = {
                    "is_completed": exception is not None,
                    "measurement_exception": exception,
                    "setpoint_count": 12,
                    "setpoint_count_source": "planned",
                    "read_setpoint_count": None,
                    "result_count": 2,
                    "expected_results": 2 if exception else None,
                    "expected_results_source": "observed" if exception else None,
                }
                self.assertEqual(treeWidgets.format_run_status(metadata), f"{state} (unknown)")
                self.assertIsNone(treeWidgets.complete_cell_sort_value(metadata))
                self.assertIn(f"{state} (unknown)", treeWidgets.run_tooltip_plain_text(metadata))

    def test_failed_percentage_pairs_counts_with_their_own_plan(self):
        metadata = {
            "is_completed": True,
            "measurement_exception": "OSError: acquisition stopped",
            "setpoint_count": 10,
            "setpoint_count_source": "planned",
            "result_count": 6,
            "expected_results": 20,
            "expected_results_source": "planned",
        }
        self.assertEqual(treeWidgets.complete_cell_sort_value(metadata), 30)
        self.assertEqual(treeWidgets.format_run_status(metadata), "Failed (30.0%)")
        metadata["read_setpoint_count"] = 4
        self.assertEqual(treeWidgets.complete_cell_sort_value(metadata), 40)
        self.assertEqual(treeWidgets.format_run_status(metadata), "Failed (40.0%)")

    def test_interrupted_run_can_use_observed_setpoint_total(self):
        metadata = {
            "is_completed": True,
            "measurement_exception": "KeyboardInterrupt",
            "result_count": 5,
            "read_setpoint_count": 5,
            "setpoint_count": 5,
            "setpoint_count_source": "observed",
            "expected_results": 5,
            "expected_results_source": "observed",
        }

        self.assertEqual(
            treeWidgets.format_run_status(metadata),
            "Interrupted (100.0%)",
        )
        self.assertEqual(treeWidgets.complete_cell_sort_value(metadata), 100.0)

    def test_completed_non_keyboard_measurement_exception_is_failed(self):
        metadata = {
            "completed_timestamp": 12_345.6,
            "is_completed": True,
            "measurement_exception": "Traceback...\nValueError: bad value\n",
            "result_count": 40,
            "expected_results": 100,
            "setpoint_count": 100,
        }

        self.assertEqual(treeWidgets.format_complete_cell(metadata), "Failed")
        self.assertEqual(treeWidgets.format_run_status(metadata), "Failed (40.0%)")
        self.assertEqual(treeWidgets.complete_cell_sort_value(metadata), 40.0)

    def test_terminal_exception_survives_bounded_run_publication(self):
        fault = "TimeoutError: No trigger; KeyboardInterrupt is available for manual abort."
        frame = '  File "meter.py", line 3, in read\n    read_trigger()\n'
        for depth in (1, 24):
            for terminal, expected in (
                ("TimeoutError: Trigger expired", "Failed"),
                (fault, "Failed"),
                ("KeyboardInterrupt", "Interrupted"),
            ):
                with self.subTest(depth=depth, terminal=terminal):
                    recorded = "Traceback (most recent call last):\n" + depth * frame + terminal + "\n"
                    fields = dict(bounded_selected_run_fields({
                        "completed_timestamp": 12.0,
                        "measurement_exception": recorded,
                    }))
                    self.assertLessEqual(
                        len(fields["measurement_exception"].encode()),
                        TRUSTED_PRESENTATION_MAX_FIELD_VALUE_BYTES,
                    )
                    self.assertTrue(treeWidgets.format_run_state(fields).startswith(expected))
                    tooltip = treeWidgets.run_tooltip_text(fields)
                    if expected == "Failed":
                        self.assertIn(terminal, tooltip)

    def test_terminal_exception_type_excludes_causes_message_lines_and_notes(self):
        for error, expected in (
            (ValueError("Trigger fault\nKeyboardInterrupt"), "Failed"),
            (KeyboardInterrupt("Stop requested"), "Interrupted"),
        ):
            with self.subTest(error=type(error).__name__):
                error.add_note("Operator log: KeyboardInterrupt")
                try:
                    try:
                        raise KeyboardInterrupt("Earlier event")
                    except KeyboardInterrupt as cause:
                        raise error from cause
                except (ValueError, KeyboardInterrupt) as caught:
                    recorded = "".join(traceback.format_exception(caught))
                fields = {"measurement_exception": recorded}
                for published in (fields, dict(bounded_selected_run_fields(fields))):
                    self.assertTrue(treeWidgets.format_run_state(published).startswith(expected))

    def test_oversized_multiline_fault_preserves_final_diagnosis_and_terminal_type(self):
        frame = '  File "bridge.py", line 10, in read\n    wait_for_lock()\n'
        recorded = "Traceback (most recent call last):\n" + frame
        for diagnosis in ("CAL-913: sense resistor disconnected", "KeyboardInterrupt"):
            with self.subTest(diagnosis=diagnosis):
                exception = recorded + "ValueError: " + "µ" * 700 + "\n" + diagnosis + "\n"
                fields = {"measurement_exception": exception}
                published = dict(bounded_selected_run_fields(fields))
                self.assertLessEqual(
                    len(published["measurement_exception"].encode()),
                    TRUSTED_PRESENTATION_MAX_FIELD_VALUE_BYTES,
                )
                for metadata in (fields, published):
                    self.assertTrue(treeWidgets.format_run_state(metadata).startswith("Failed"))
                    self.assertIn(diagnosis, treeWidgets.run_tooltip_text(metadata))

    def test_completed_run_without_exception_uses_completed_label(self):
        self.assertEqual(
            treeWidgets.format_complete_cell(
                {
                    "completed_timestamp": 12_345.6,
                    "is_completed": True,
                }
            ),
            "Completed",
        )

    def test_empty_measurement_exceptions_are_not_failures(self):
        for exception in (None, "", " \n\t "):
            with self.subTest(exception=exception):
                metadata = {
                    "completed_timestamp": 12_345.6,
                    "is_completed": True,
                    "measurement_exception": exception,
                }
                self.assertFalse(treeWidgets.run_failed(metadata))
                self.assertEqual(
                    treeWidgets.format_complete_cell(metadata),
                    "Completed",
                )

    def test_exception_state_takes_precedence_over_completed_state(self):
        base_metadata = {
            "completed_timestamp": 12_345.6,
            "is_completed": True,
        }

        self.assertEqual(
            treeWidgets.format_complete_cell(
                {
                    **base_metadata,
                    "measurement_exception": "KeyboardInterrupt",
                }
            ),
            "Interrupted (unknown)",
        )
        self.assertEqual(
            treeWidgets.format_complete_cell(
                {
                    **base_metadata,
                    "measurement_exception": "ValueError: bad value",
                }
            ),
            "Failed",
        )

    def test_failed_run_tooltip_has_escaped_concise_exception(self):
        metadata = {
            "completed_timestamp": 12_345.6,
            "is_completed": True,
            "measurement_exception": (
                "Traceback (most recent call last):\n"
                "  internal implementation detail\n"
                "ValueError: x < 2 & y > 1\n"
            ),
            "result_count": 40,
            "expected_results": 100,
            "setpoint_count": 100,
        }

        tooltip = treeWidgets.run_tooltip_text(metadata)
        self.assertIn("Failed (40.0%)", tooltip)
        self.assertIn("ValueError: x &lt; 2 &amp; y &gt; 1", tooltip)
        self.assertNotIn("internal implementation detail", tooltip)

        plain_text = treeWidgets.run_tooltip_plain_text(metadata)
        self.assertIn("Status  Failed (40.0%)", plain_text)
        self.assertIn("Exception ValueError: x < 2 & y > 1", plain_text)
        self.assertNotIn("internal implementation detail", plain_text)

    def test_duration_uses_commas(self):
        self.assertEqual(
            treeWidgets.format_time_taken_seconds(
                {
                    "run_timestamp": 100.0,
                    "completed_timestamp": 12_345.6,
                    "is_completed": True,
                }
            ),
            "12,245.6 s",
        )

    def test_setpoints_delegate_left_aligns_shape_text(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            delegate = run_list.itemDelegateForColumn(run_list.cols.index("Setpoints"))

            self.assertEqual(
                int(delegate.right_text_alignment),
                (
                    QtCore.Qt.AlignmentFlag.AlignLeft
                    | QtCore.Qt.AlignmentFlag.AlignVCenter
                ).value,
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_setpoints_delegate_treats_zero_as_left_count_text(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "sweep-guid",
                        "sweep_parameters": ["x", "y"],
                        "measure_parameters": ["signal"],
                        "setpoint_count": 100,
                        "setpoint_shape": [10, 10],
                        "result_count": 100,
                    },
                    2: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "empty-guid",
                        "sweep_parameters": [],
                        "measure_parameters": ["signal"],
                        "result_count": 0,
                    },
                }
            )
            delegate = run_list.itemDelegateForColumn(run_list.cols.index("Setpoints"))
            items = {
                run_list.topLevelItem(row).guid: run_list.topLevelItem(row)
                for row in range(run_list.topLevelItemCount())
            }
            zero_item = items["empty-guid"]
            setpoints_col = run_list.cols.index("Setpoints")
            metrics = QtGui.QFontMetrics(run_list.font())

            self.assertEqual(zero_item.text(setpoints_col), "0")
            self.assertEqual(delegate._display_sections("0"), ("0", None))
            self.assertGreater(
                delegate._max_right_width(
                    run_list.indexFromItem(zero_item, setpoints_col),
                    metrics,
                ),
                0,
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_setpoints_delegate_uses_widest_shape_text_for_equals_alignment(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "small-guid",
                        "sweep_parameters": ["x", "y"],
                        "measure_parameters": ["signal"],
                        "setpoint_count": 100,
                        "setpoint_shape": [10, 10],
                        "result_count": 100,
                    },
                    2: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "medium-guid",
                        "sweep_parameters": ["x", "y"],
                        "measure_parameters": ["signal"],
                        "setpoint_count": 10_000,
                        "setpoint_shape": [100, 100],
                        "result_count": 10_000,
                    },
                    3: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "large-guid",
                        "sweep_parameters": ["x", "y"],
                        "measure_parameters": ["signal"],
                        "setpoint_count": 1_000_000,
                        "setpoint_shape": [1000, 1000],
                        "result_count": 1_000_000,
                    },
                }
            )
            delegate = run_list.itemDelegateForColumn(run_list.cols.index("Setpoints"))
            item = run_list.topLevelItem(0)
            setpoints_col = run_list.cols.index("Setpoints")
            metrics = QtGui.QFontMetrics(run_list.font())

            self.assertEqual(
                delegate._max_right_width(
                    run_list.indexFromItem(item, setpoints_col),
                    metrics,
                ),
                metrics.horizontalAdvance("1,000 × 1,000"),
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_setpoints_delegate_reserves_space_for_one_dimensional_count(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "trace-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                        "setpoint_count": 1000,
                        "setpoint_shape": [1000],
                        "result_count": 1000,
                    },
                }
            )
            delegate = run_list.itemDelegateForColumn(run_list.cols.index("Setpoints"))
            item = run_list.topLevelItem(0)
            setpoints_col = run_list.cols.index("Setpoints")
            metrics = QtGui.QFontMetrics(run_list.font())

            self.assertEqual(item.text(setpoints_col), "1,000")
            self.assertEqual(
                delegate._max_right_width(
                    run_list.indexFromItem(item, setpoints_col),
                    metrics,
                ),
                metrics.horizontalAdvance("1,000"),
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_resize_columns_keeps_narrow_width_inside_viewport(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.resize(583, 300)
            run_list.show()
            qtw.QApplication.processEvents()
            run_list._resize_columns()

            widths = {
                name: run_list.columnWidth(col)
                for col, name in enumerate(run_list.cols)
                if not run_list.isColumnHidden(col)
            }

            self.assertLessEqual(sum(widths.values()), run_list.viewport().width())
            self.assertGreaterEqual(
                widths["Started"],
                treeWidgets.RunList.readable_column_widths["Started"],
            )
            self.assertGreaterEqual(
                widths["Measurements"],
                treeWidgets.RunList.readable_column_widths["Measurements"],
            )
            run_list.hide()
        finally:
            treeWidgets.isfile = old_isfile

    def test_resize_columns_uses_roomy_main_window_widths(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.resize(780, 300)
            run_list.show()
            qtw.QApplication.processEvents()
            preferred_widths = {
                name: width
                for name, width in run_list._preferred_column_widths().items()
                if name in run_list.visible_columns()
            }
            frame_width = run_list.width() - run_list.viewport().width()
            run_list.resize(sum(preferred_widths.values()) + frame_width, 300)
            qtw.QApplication.processEvents()
            run_list._resize_columns()

            widths = {
                name: run_list.columnWidth(col)
                for col, name in enumerate(run_list.cols)
                if not run_list.isColumnHidden(col)
            }

            for name, width in treeWidgets.RunList.column_widths.items():
                if name in widths:
                    self.assertGreaterEqual(widths[name], width)
            for name, width in treeWidgets.RunList.elastic_column_widths.items():
                if name in widths:
                    self.assertGreaterEqual(widths[name], width)
            self.assertGreater(widths["Setpoints"], widths["Started"])

            run_list.resize(run_list.width() + 400, 300)
            qtw.QApplication.processEvents()
            run_list._resize_columns()
            self.assertEqual(
                run_list.columnWidth(run_list.cols.index("Started")),
                widths["Started"],
            )
            self.assertGreater(
                run_list.columnWidth(run_list.cols.index("Setpoints")),
                widths["Setpoints"],
            )

            metrics = QtGui.QFontMetrics(run_list.font())
            for name, value in run_list.representative_column_values.items():
                if name in widths:
                    self.assertGreaterEqual(
                        widths[name],
                        metrics.horizontalAdvance(value) + 12,
                    )
            run_list.hide()
        finally:
            treeWidgets.isfile = old_isfile

    def test_manual_column_widths_persist_until_reset(self):
        class MemoryConfig:
            def __init__(self):
                self.values = {
                    treeWidgets.RUN_TABLE_COLUMN_WIDTHS_KEY: [],
                    treeWidgets.RUN_TABLE_VISIBLE_COLUMNS_KEY: list(
                        treeWidgets.RunList.default_visible_column_ids
                    ),
                }

            def get(self, key):
                return self.values[key]

            def update(self, key, value):
                self.values[key] = value

        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            cfg = MemoryConfig()
            first = treeWidgets.RunList(config=cfg)
            saved_widths = [48, 112, 205, 154, 146, 104, 68]
            for name, width in zip(
                first.default_visible_columns,
                saved_widths,
                strict=True,
            ):
                first.setColumnWidth(first.cols.index(name), width)
            first._persist_column_widths()

            self.assertEqual(
                cfg.values[treeWidgets.RUN_TABLE_COLUMN_WIDTHS_KEY],
                [first._column_width_cache[name] for name in first.cols],
            )

            restored = treeWidgets.RunList(config=cfg)
            self.assertTrue(restored._manual_column_widths)
            self.assertEqual(
                [
                    restored.columnWidth(restored.cols.index(name))
                    for name in restored.default_visible_columns
                ],
                saved_widths,
            )
            self.assertTrue(
                all(width >= 32 for width in restored._column_width_cache.values())
            )

            self.assertTrue(restored.reset_column_widths())
            self.assertEqual(cfg.values[treeWidgets.RUN_TABLE_COLUMN_WIDTHS_KEY], [])
            self.assertFalse(restored._manual_column_widths)

            defaults = treeWidgets.RunList(config=cfg)
            self.assertFalse(defaults._manual_column_widths)
            self.assertNotEqual(
                [
                    defaults.columnWidth(defaults.cols.index(name))
                    for name in defaults.default_visible_columns
                ],
                saved_widths,
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_resize_columns_preserves_manual_width_until_reset(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.resize(780, 300)
            run_list.show()
            qtw.QApplication.processEvents()
            column = run_list.cols.index("Started")
            manual_width = run_list.columnWidth(column) + 37

            run_list.setColumnWidth(column, manual_width)
            run_list.resize(900, 300)
            qtw.QApplication.processEvents()
            run_list._resize_columns()

            self.assertEqual(run_list.columnWidth(column), manual_width)

            run_list.reset_column_widths()

            self.assertFalse(run_list._manual_column_widths)
            self.assertNotEqual(run_list.columnWidth(column), manual_width)
            run_list.hide()
        finally:
            treeWidgets.isfile = old_isfile

    def test_columns_do_not_shrink_below_declared_minimums(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            widths = run_list._grow_column_widths(
                run_list.minimum_column_widths,
                run_list.readable_column_widths,
                available_width=100,
                order=run_list.compact_growth_order,
            )

            self.assertEqual(widths, run_list.minimum_column_widths)
            self.assertEqual(
                run_list.horizontalScrollBarPolicy(),
                QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded,
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_full_saved_widths_follow_display_order(self):
        saved_widths = [41, 82, 123, 164, 205, 246, 287, 328, 369, 410, 451, 492]

        class MemoryConfig:
            def __init__(self):
                self.values = {
                    treeWidgets.RUN_TABLE_COLUMN_WIDTHS_KEY: saved_widths,
                    treeWidgets.RUN_TABLE_VISIBLE_COLUMNS_KEY: list(
                        treeWidgets.RunList.default_visible_column_ids
                    ),
                }

            def get(self, key):
                return self.values[key]

            def update(self, key, value):
                self.values[key] = value

        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList(config=MemoryConfig())

            self.assertEqual(
                {name: run_list._column_width_cache[name] for name in run_list.cols},
                dict(
                    zip(
                        run_list.cols,
                        saved_widths,
                        strict=True,
                    )
                ),
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_column_visibility_persists_and_restores_defaults(self):
        class MemoryConfig:
            def __init__(self):
                self.values = {
                    treeWidgets.RUN_TABLE_COLUMN_WIDTHS_KEY: [],
                    treeWidgets.RUN_TABLE_VISIBLE_COLUMNS_KEY: list(
                        treeWidgets.RunList.default_visible_column_ids
                    ),
                }

            def get(self, key):
                return self.values[key]

            def update(self, key, value):
                self.values[key] = value

        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            cfg = MemoryConfig()
            first = treeWidgets.RunList(config=cfg)

            self.assertTrue(first.set_column_visible("experiment", True))
            self.assertTrue(first.set_column_visible("size", False))

            restored = treeWidgets.RunList(config=cfg)
            self.assertEqual(
                restored.visible_columns(),
                [
                    "ID",
                    "Experiment",
                    "Measurements",
                    "Setpoints",
                    "Started",
                    "Status",
                    "Duration",
                ],
            )

            menu = restored._build_header_menu()
            columns_menu = menu.actions()[0].menu()
            actions_by_id = {
                action.property("runTableColumnId"): action
                for action in columns_menu.actions()
                if action.property("runTableColumnId") is not None
            }
            self.assertEqual(set(actions_by_id), set(restored.column_ids))
            self.assertTrue(actions_by_id["experiment"].isChecked())
            self.assertFalse(actions_by_id["size"].isChecked())

            old_persist_config_value = treeWidgets.persist_config_value
            treeWidgets.persist_config_value = lambda *args, **kwargs: False
            try:
                actions_by_id["sample"].trigger()
            finally:
                treeWidgets.persist_config_value = old_persist_config_value
            self.assertFalse(actions_by_id["sample"].isChecked())
            self.assertNotIn("Sample", restored.visible_columns())
            self.assertNotIn(
                "sample",
                cfg.values[treeWidgets.RUN_TABLE_VISIBLE_COLUMNS_KEY],
            )

            self.assertTrue(restored.reset_column_visibility())
            self.assertEqual(
                restored.visible_column_ids(),
                list(restored.default_visible_column_ids),
            )
            self.assertEqual(
                cfg.values[treeWidgets.RUN_TABLE_VISIBLE_COLUMNS_KEY],
                list(restored.default_visible_column_ids),
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_all_optional_columns_can_scroll_horizontally(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            for column_id in run_list.column_ids:
                run_list.set_column_visible(column_id, True)
            run_list.resize(420, 260)
            run_list.show()
            qtw.QApplication.processEvents()
            run_list._resize_columns(force=True)
            qtw.QApplication.processEvents()

            visible_width = sum(
                run_list.columnWidth(column)
                for column in range(run_list.columnCount())
                if not run_list.isColumnHidden(column)
            )
            self.assertGreater(visible_width, run_list.viewport().width())
            self.assertGreater(run_list.horizontalScrollBar().maximum(), 0)

            for column_id in tuple(run_list.visible_column_ids()):
                run_list.set_column_visible(column_id, False)
            self.assertEqual(run_list.visible_columns(), [])
            qtw.QApplication.processEvents()
            self.assertGreater(run_list.header().height(), 0)

            menu = run_list._build_header_menu()
            columns_menu = menu.actions()[0].menu()
            restore_action = next(
                action
                for action in columns_menu.actions()
                if action.text() == "Restore defaults"
            )
            restore_action.trigger()
            self.assertEqual(
                run_list.visible_columns(),
                list(run_list.default_visible_columns),
            )
            run_list.hide()
        finally:
            treeWidgets.isfile = old_isfile

    def test_optional_metadata_columns_are_available_without_run_id_alias(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            metadata_ids = {
                "run_id",
                "experiment",
                "sample",
                "name",
                "started",
                "completed",
                "guid",
            }
            for column_id in run_list.column_ids:
                run_list.set_column_visible(column_id, column_id in metadata_ids)

            self.assertEqual(
                run_list.visible_columns(),
                [
                    "ID",
                    "Experiment",
                    "Sample",
                    "Name",
                    "Started",
                    "Completed",
                    "GUID",
                ],
            )
            menu = run_list._build_header_menu()
            columns_menu = menu.actions()[0].menu()
            self.assertNotIn(
                "Run ID",
                [action.text() for action in columns_menu.actions()],
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_guid_index_tracks_added_and_cleared_rows(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "indexed-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                        "result_count": 1,
                    },
                }
            )
            item = run_list.topLevelItem(0)

            self.assertIs(run_list._item_for_guid("indexed-guid"), item)

            run_list.clear()

            self.assertIsNone(run_list._item_for_guid("indexed-guid"))
            self.assertEqual(run_list._items_by_guid, {})
        finally:
            treeWidgets.isfile = old_isfile

    def test_unknown_completion_duration_uses_database_modified_time(self):
        self.assertEqual(
            treeWidgets.format_complete_cell(
                {
                    "run_timestamp": 100.0,
                    "completed_timestamp": None,
                    "is_completed": None,
                    "result_count": 185_976,
                    "expected_results": None,
                }
            ),
            "unknown",
        )
        self.assertEqual(
            treeWidgets.format_time_taken_seconds(
                {
                    "run_timestamp": 100.0,
                    "completed_timestamp": None,
                    "is_completed": None,
                    "result_count": 185_976,
                    "expected_results": None,
                    "database_modified_timestamp": 12_345.6,
                }
            ),
            "12,245.6 s",
        )

    def test_incomplete_duration_uses_database_modified_time(self):
        self.assertEqual(
            treeWidgets.format_complete_cell(
                {
                    "run_timestamp": 100.0,
                    "completed_timestamp": None,
                    "is_completed": False,
                    "result_count": 25,
                    "expected_results": 100,
                }
            ),
            "Running (25.0%)",
        )
        self.assertEqual(
            treeWidgets.format_time_taken_seconds(
                {
                    "run_timestamp": 100.0,
                    "completed_timestamp": None,
                    "is_completed": False,
                    "result_count": 25,
                    "expected_results": 100,
                    "database_modified_timestamp": 12_345.6,
                }
            ),
            "12,245.6 s",
        )

    def test_add_runs_only_watches_unfinished_rows(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": None,
                        "is_completed": False,
                        "exp_name": "exp",
                        "sample_name": "sample",
                        "name": "unfinished",
                        "result_table_name": "results_1",
                        "guid": "unfinished-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["y"],
                        "result_count": 1,
                        "expected_results": 10,
                        "point_shape": [10],
                        "setpoint_count": 10,
                        "setpoint_count_source": "planned",
                        "read_setpoint_count": 1,
                        "storage_bytes": 102_400,
                    },
                    2: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "exp_name": "exp",
                        "sample_name": "sample",
                        "name": "finished",
                        "result_table_name": "results_2",
                        "guid": "finished-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["z", "w"],
                        "result_count": 10,
                        "expected_results": 1000,
                        "point_shape": [10, 100],
                        "storage_bytes": 1536,
                    },
                }
            )

            self.assertEqual(
                [
                    run_list.headerItem().text(col)
                    for col in range(run_list.columnCount())
                ],
                [
                    "Run",
                    "Experiment",
                    "Sample",
                    "Measurements",
                    "Setpoints",
                    "Name",
                    "Started",
                    "Completed",
                    "Status",
                    "Duration",
                    "Size",
                    "GUID",
                ],
            )
            self.assertEqual(
                run_list.visible_columns(),
                [
                    "ID",
                    "Measurements",
                    "Setpoints",
                    "Started",
                    "Status",
                    "Duration",
                    "Size",
                ],
            )
            self.assertIsInstance(
                run_list.itemDelegateForColumn(run_list.cols.index("Setpoints")),
                treeWidgets.EqualsAlignedDelegate,
            )
            self.assertFalse(run_list.rootIsDecorated())
            self.assertEqual(run_list.indentation(), 0)
            self.assertEqual(
                run_list.horizontalScrollBarPolicy(),
                QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded,
            )
            self.assertTrue(
                all(
                    run_list.header().sectionResizeMode(col)
                    == qtw.QHeaderView.ResizeMode.Interactive
                    for col in range(run_list.columnCount())
                )
            )
            items = {
                run_list.topLevelItem(row).guid: run_list.topLevelItem(row)
                for row in range(run_list.topLevelItemCount())
            }
            column = run_list.cols.index
            measurements_col = column("Measurements")
            setpoints_col = column("Setpoints")
            status_col = column("Status")
            duration_col = column("Duration")
            size_col = column("Size")

            self.assertEqual(
                [item.guid for item in run_list.watching], ["unfinished-guid"]
            )
            self.assertEqual(items["unfinished-guid"].text(measurements_col), "")
            self.assertEqual(
                items["unfinished-guid"].data(
                    measurements_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                ),
                1,
            )
            self.assertEqual(
                items["unfinished-guid"].data(
                    measurements_col,
                    QtCore.Qt.ItemDataRole.AccessibleTextRole,
                ),
                "1 measurement: y",
            )
            self.assertIsInstance(
                run_list.itemWidget(items["unfinished-guid"], measurements_col),
                treeWidgets.RunPreviewCell,
            )
            self.assertEqual(
                run_list.itemWidget(
                    items["unfinished-guid"],
                    measurements_col,
                ).accessibleName(),
                "1 measurement: y",
            )
            self.assertEqual(
                len(
                    run_list.itemWidget(
                        items["unfinished-guid"], measurements_col
                    ).findChildren(qtw.QLabel, "measurementPreviewPlaceholder")
                ),
                1,
            )
            self.assertEqual(items["unfinished-guid"].text(setpoints_col), "1 acquired / 10 planned")
            self.assertEqual(
                items["unfinished-guid"].text(status_col), "Running (10.0%)"
            )
            self.assertEqual(items["unfinished-guid"].text(duration_col), "Unknown")
            self.assertEqual(items["unfinished-guid"].text(size_col), "100 KB")
            self.assertEqual(items["unfinished-guid"].text(column("Experiment")), "exp")
            self.assertEqual(items["unfinished-guid"].text(column("Sample")), "sample")
            self.assertEqual(
                items["unfinished-guid"].text(column("Name")), "unfinished"
            )
            self.assertEqual(
                items["unfinished-guid"].text(column("Completed")), "Ongoing"
            )
            self.assertEqual(
                items["unfinished-guid"].text(column("GUID")), "unfinished-guid"
            )
            self.assertEqual(items["finished-guid"].text(measurements_col), "")
            self.assertEqual(
                items["finished-guid"].data(
                    measurements_col,
                    QtCore.Qt.ItemDataRole.UserRole,
                ),
                2,
            )
            self.assertEqual(
                items["finished-guid"].data(
                    measurements_col,
                    QtCore.Qt.ItemDataRole.AccessibleTextRole,
                ),
                "2 measurements: z, w",
            )
            self.assertEqual(
                len(
                    run_list.itemWidget(
                        items["finished-guid"], measurements_col
                    ).findChildren(qtw.QLabel, "measurementPreviewPlaceholder")
                ),
                2,
            )
            self.assertEqual(
                items["finished-guid"].text(setpoints_col), "1,000 = 10 × 100"
            )
            self.assertEqual(items["finished-guid"].text(status_col), "Completed")
            self.assertEqual(items["finished-guid"].text(duration_col), "10.0 s")
            self.assertEqual(
                items["finished-guid"].text(column("Completed")),
                treeWidgets.format_timestamp(110.0),
            )
            self.assertEqual(
                int(items["finished-guid"].textAlignment(column("ID"))),
                (
                    QtCore.Qt.AlignmentFlag.AlignRight
                    | QtCore.Qt.AlignmentFlag.AlignVCenter
                ).value,
            )
            self.assertEqual(
                int(items["finished-guid"].textAlignment(setpoints_col)),
                (
                    QtCore.Qt.AlignmentFlag.AlignRight
                    | QtCore.Qt.AlignmentFlag.AlignVCenter
                ).value,
            )
            self.assertEqual(
                int(items["finished-guid"].textAlignment(status_col)),
                QtCore.Qt.AlignmentFlag.AlignCenter.value,
            )
            self.assertEqual(
                int(items["finished-guid"].textAlignment(duration_col)),
                (
                    QtCore.Qt.AlignmentFlag.AlignRight
                    | QtCore.Qt.AlignmentFlag.AlignVCenter
                ).value,
            )
            self.assertEqual(
                int(items["finished-guid"].textAlignment(size_col)),
                (
                    QtCore.Qt.AlignmentFlag.AlignRight
                    | QtCore.Qt.AlignmentFlag.AlignVCenter
                ).value,
            )
            self.assertIn("Measure</td>", items["unfinished-guid"].toolTip(0))
            self.assertIn("(y)</td>", items["unfinished-guid"].toolTip(0))
            self.assertIn("Status</td>", items["finished-guid"].toolTip(0))
            self.assertIn("Completed</td>", items["finished-guid"].toolTip(0))

            run_list.sortItems(measurements_col, QtCore.Qt.SortOrder.DescendingOrder)
            self.assertEqual(
                [
                    run_list.topLevelItem(row).guid
                    for row in range(run_list.topLevelItemCount())
                ],
                ["finished-guid", "unfinished-guid"],
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_update_runs_merges_background_detail_metadata(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": None,
                        "is_completed": False,
                        "guid": "run-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                    },
                }
            )

            item = run_list.topLevelItem(0)
            updated = run_list.updateRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "run-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                        "result_count": 10,
                        "setpoint_count": 10,
                        "setpoint_shape": [10],
                        "storage_bytes": 2048,
                    },
                }
            )

            self.assertEqual(run_list.topLevelItemCount(), 1)
            self.assertIs(run_list.topLevelItem(0), item)
            self.assertEqual(updated[1]["result_count"], 10)
            self.assertEqual(item.text(run_list.cols.index("Setpoints")), "10")
            self.assertEqual(item.text(run_list.cols.index("Status")), "Completed")
            self.assertEqual(item.text(run_list.cols.index("Duration")), "10.0 s")
            self.assertEqual(item.text(run_list.cols.index("Size")), "2.0 KB")
            self.assertEqual(
                item.text(run_list.cols.index("Completed")),
                treeWidgets.format_timestamp(110.0),
            )
            self.assertEqual(
                item.data(
                    run_list.cols.index("Completed"),
                    QtCore.Qt.ItemDataRole.UserRole,
                ),
                110.0,
            )
            self.assertEqual(run_list.watching, [])
        finally:
            treeWidgets.isfile = old_isfile

    def test_update_runs_does_not_replace_exact_size_with_later_estimate(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "run-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                    },
                }
            )

            run_list.updateRuns(
                {
                    1: {
                        "guid": "run-guid",
                        "storage_bytes": 4096,
                        "storage_bytes_estimated": False,
                    },
                }
            )
            updated = run_list.updateRuns(
                {
                    1: {
                        "guid": "run-guid",
                        "result_count": 10,
                        "storage_bytes": 1024,
                        "storage_bytes_estimated": True,
                    },
                }
            )

            item = run_list.topLevelItem(0)
            self.assertEqual(updated[1]["storage_bytes"], 4096)
            self.assertFalse(updated[1]["storage_bytes_estimated"])
            self.assertEqual(item.text(run_list.cols.index("Size")), "4.0 KB")
        finally:
            treeWidgets.isfile = old_isfile

    def test_update_runs_replaces_prompt_estimate_with_later_exact_size(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "run-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                    },
                }
            )

            estimated = run_list.updateRuns(
                {
                    1: {
                        "guid": "run-guid",
                        "storage_bytes": 1024,
                        "storage_bytes_estimated": True,
                    },
                }
            )
            exact = run_list.updateRuns(
                {
                    1: {
                        "guid": "run-guid",
                        "storage_bytes": 4096,
                        "storage_bytes_estimated": False,
                    },
                }
            )

            item = run_list.topLevelItem(0)
            self.assertEqual(estimated[1]["storage_bytes"], 1024)
            self.assertTrue(estimated[1]["storage_bytes_estimated"])
            self.assertEqual(exact[1]["storage_bytes"], 4096)
            self.assertFalse(exact[1]["storage_bytes_estimated"])
            self.assertEqual(item.text(run_list.cols.index("Size")), "4.0 KB")
        finally:
            treeWidgets.isfile = old_isfile

    def test_check_watching_reports_finished_interrupted_run(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": None,
                        "is_completed": False,
                        "exp_name": "exp",
                        "sample_name": "sample",
                        "name": "interrupted",
                        "result_table_name": "results_1",
                        "guid": "interrupted-guid",
                        "sweep_parameters": ["x", "y"],
                        "measure_parameters": ["signal", "other"],
                        "result_count": 100,
                        "read_setpoint_count": 100,
                        "setpoint_count": 1000,
                        "expected_results": 2000,
                        "point_shape": [10, 100],
                        "setpoint_shape": [10, 100],
                    }
                }
            )
            item = run_list.topLevelItem(0)

            updated_runs = run_list.checkWatching(
                {
                    "interrupted-guid": {
                        "completed_timestamp": 120.0,
                        "is_completed": True,
                        "result_count": 800,
                        "read_setpoint_count": 400,
                        "measurement_exception": "Traceback...\nKeyboardInterrupt\n",
                        "database_modified_timestamp": 120.0,
                    },
                }
            )

            self.assertEqual(
                item.text(run_list.cols.index("Status")), "Interrupted (40.0%)"
            )
            self.assertEqual(
                item.data(
                    run_list.cols.index("Status"), QtCore.Qt.ItemDataRole.UserRole
                ),
                40.0,
            )
            self.assertEqual(run_list.watching, [])
            self.assertEqual(
                updated_runs[1]["measurement_exception"],
                "Traceback...\nKeyboardInterrupt\n",
            )
            self.assertEqual(
                item.text(run_list.cols.index("Completed")),
                treeWidgets.format_timestamp(120.0),
            )
        finally:
            treeWidgets.isfile = old_isfile

    def test_appended_rows_clear_only_observations_for_the_shorter_prefix(self):
        run_list = treeWidgets.RunList()
        self.addCleanup(run_list.deleteLater)
        initial = {
            "guid": "grid", "is_completed": False, "result_count": 6,
            "point_shape": [2, 3], "setpoint_shape": [2, 3],
            "setpoint_shape_source": "observed", "setpoint_count": 6,
            "setpoint_count_source": "observed", "read_setpoint_count": 6,
        }
        run_list.addRuns({1: initial, 2: {**initial, "guid": "detail"}})
        run_list.checkWatching({"grid": {"result_count": 106}})
        run_list.updateRuns({2: {"guid": "detail", "result_count": 106}})
        for guid in ("grid", "detail"):
            metadata = run_list.metadata_for_guid(guid)
            self.assertEqual(metadata["result_count"], 106)
            for field in (
                "read_setpoint_count", "point_shape", "setpoint_shape",
                "setpoint_shape_source", "setpoint_count", "setpoint_count_source",
            ):
                self.assertIsNone(metadata[field])

    def test_watched_storage_keeps_size_and_provenance_together(self):
        run_list = treeWidgets.RunList()
        self.addCleanup(run_list.deleteLater)
        run_list.addRuns({1: {"guid": "grid", "is_completed": False}})
        estimate = {"storage_bytes": 2048, "storage_bytes_estimated": True}
        exact = {"storage_bytes": 1024, "storage_bytes_estimated": False}
        run_list.checkWatching({"grid": estimate})
        self.assertIs(run_list.metadata_for_guid("grid").get("storage_bytes_estimated"), True)
        run_list.checkWatching({"grid": exact})
        run_list.checkWatching({"grid": {**estimate, "result_count": 7}})
        metadata = run_list.metadata_for_guid("grid")
        self.assertIs(metadata["storage_bytes_estimated"], False)
        self.assertEqual(metadata["storage_bytes"], 1024)
        self.assertEqual(metadata["result_count"], 7)

    def test_acquired_grid_progress_tracks_only_the_latest_prefix(self):
        run_list = treeWidgets.RunList()
        self.addCleanup(run_list.deleteLater)
        initial = {
            "guid": "grid", "is_completed": False,
            "setpoint_shape_source": "planned", "setpoint_shape": [2, 3],
            "setpoint_count": 6, "read_setpoint_count": 2, "result_count": 4,
        }
        run_list.addRuns({1: initial})
        item = run_list._item_for_guid("grid")
        points = run_list.cols.index("Setpoints")
        # Two dependents contribute two physical rows per acquired point.
        current = {**initial, "result_count": 8, "read_setpoint_count": 4}
        run_list.checkWatching({"grid": current})
        self.assertEqual(item.text(points), "4 / 6 = 2 × 3")
        self.assertFalse(run_list.updateRuns({1: initial}))
        self.assertFalse(run_list.checkWatching({"grid": initial}))
        self.assertEqual(item.text(points), "4 / 6 = 2 × 3")

        # Finishing without another append preserves the verified count.
        run_list.checkWatching({"grid": {"result_count": 8, "is_completed": True}})
        self.assertFalse(run_list.updateRuns({1: current}))
        self.assertTrue(item.run_metadata["is_completed"])
        self.assertEqual(item.run_metadata["read_setpoint_count"], 4)
        self.assertEqual(run_list.watching, [])

    def test_check_watching_replaces_stale_observed_live_shape(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": None,
                        "is_completed": False,
                        "guid": "growing-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                        "result_count": 1,
                        "point_shape": [1],
                        "setpoint_shape": [1],
                        "setpoint_shape_source": "observed",
                        "setpoint_count": 1,
                        "setpoint_count_source": "observed",
                        "expected_results": 1,
                        "expected_results_source": "observed",
                    },
                }
            )
            item = run_list.topLevelItem(0)

            run_list.checkWatching(
                {
                    "growing-guid": {
                        "is_completed": False,
                        "result_count": 5,
                        "read_setpoint_count": 5,
                        "point_shape": [5],
                        "setpoint_shape": [5],
                        "setpoint_shape_source": "observed",
                        "setpoint_count": 5,
                        "setpoint_count_source": "observed",
                        "expected_results": None,
                        "expected_results_source": None,
                    },
                }
            )

            self.assertEqual(item.text(run_list.cols.index("Setpoints")), "5")
            self.assertEqual(
                item.text(run_list.cols.index("Status")),
                "Running (unknown)",
            )
            self.assertIsNone(item.run_metadata["expected_results"])

            run_list.checkWatching(
                {
                    "growing-guid": {
                        "completed_timestamp": 120.0,
                        "is_completed": True,
                        "result_count": 5,
                        "point_shape": [5],
                        "setpoint_shape": [5],
                        "setpoint_shape_source": "observed",
                        "setpoint_count": 5,
                        "setpoint_count_source": "observed",
                        "expected_results": 5,
                        "expected_results_source": "observed",
                    },
                }
            )

            self.assertEqual(item.text(run_list.cols.index("Setpoints")), "5")
            self.assertEqual(item.text(run_list.cols.index("Status")), "Completed")
            self.assertEqual(item.run_metadata["expected_results"], 5)
            self.assertEqual(run_list.watching, [])
        finally:
            treeWidgets.isfile = old_isfile

    def test_check_watching_updates_finished_failed_run(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": None,
                        "is_completed": False,
                        "guid": "failed-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                        "result_count": 10,
                        "setpoint_count": 100,
                        "expected_results": 100,
                    }
                }
            )
            item = run_list.topLevelItem(0)

            updated_runs = run_list.checkWatching(
                {
                    "failed-guid": {
                        "completed_timestamp": 120.0,
                        "is_completed": True,
                        "result_count": 40,
                        "measurement_exception": "Traceback...\nValueError: bad <value>\n",
                        "database_modified_timestamp": 120.0,
                    },
                }
            )

            status_col = run_list.cols.index("Status")
            self.assertEqual(item.text(status_col), "Failed")
            self.assertEqual(
                item.data(status_col, QtCore.Qt.ItemDataRole.UserRole),
                40.0,
            )
            self.assertEqual(run_list.watching, [])
            self.assertEqual(
                updated_runs[1]["measurement_exception"],
                "Traceback...\nValueError: bad <value>\n",
            )
            self.assertIn("Status</td>", item.toolTip(0))
            self.assertIn("Failed (40.0%)", item.toolTip(0))
            self.assertIn("ValueError: bad &lt;value&gt;", item.toolTip(0))
        finally:
            treeWidgets.isfile = old_isfile

    def test_check_watching_stops_completed_run_without_completion_timestamp(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": None,
                        "is_completed": False,
                        "guid": "completed-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                        "result_count": 10,
                        "setpoint_count": 100,
                        "expected_results": 100,
                    }
                }
            )
            item = run_list.topLevelItem(0)

            updated_runs = run_list.checkWatching(
                {
                    "completed-guid": {
                        "completed_timestamp": None,
                        "is_completed": True,
                        "result_count": 100,
                        "database_modified_timestamp": 120.0,
                    },
                }
            )

            self.assertEqual(run_list.watching, [])
            self.assertTrue(updated_runs[1]["is_completed"])
            self.assertIsNone(updated_runs[1]["completed_timestamp"])
            self.assertEqual(
                item.text(run_list.cols.index("Status")),
                "Completed",
            )
            self.assertEqual(
                item.text(run_list.cols.index("Duration")),
                "Unknown",
            )
            self.assertIn("Completed</td>", item.toolTip(0))
        finally:
            treeWidgets.isfile = old_isfile

    def test_run_table_measurement_previews_use_preview_metadata(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            requested = []
            run_list.previewPlotRequested.connect(
                lambda guid, parameter: requested.append((guid, parameter))
            )
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "result_table_name": "results_1",
                        "guid": "run-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal", "other"],
                        "result_count": 2,
                        "expected_results": 2,
                        "storage_bytes": 2048,
                    },
                }
            )

            item = run_list.topLevelItem(0)
            cell = run_list.itemWidget(
                item,
                run_list.cols.index("Measurements"),
            )
            self.assertEqual(
                len(cell.findChildren(qtw.QLabel, "measurementPreviewPlaceholder")), 2
            )

            run_list.set_run_previews(
                "run-guid",
                [
                    {
                        "parameter": "signal",
                        "axes": ["x"],
                        "title": "signal vs x",
                        "image": render_sparkline_preview(
                            np.array([0, 1], dtype=float),
                            np.array([1, 2], dtype=float),
                            size=40,
                        ),
                    }
                ],
            )

            images = cell.findChildren(qtw.QLabel, "measurementPreviewImage")
            placeholders = cell.findChildren(
                qtw.QLabel, "measurementPreviewPlaceholder"
            )
            self.assertEqual(len(images), 1)
            self.assertEqual(len(placeholders), 1)
            self.assertIsInstance(images[0], DraggablePreviewImageLabel)
            self.assertEqual(images[0].guid, "run-guid")
            self.assertEqual(images[0].parameter, "signal")
            self.assertEqual(images[0].axes, ["x"])
            self.assertEqual(images[0].toolTip(), "<b>signal</b> vs<br><b>x</b>")
            self.assertEqual(images[0].width(), treeWidgets.MEASUREMENT_PREVIEW_SIZE)
            self.assertEqual(images[0].height(), treeWidgets.MEASUREMENT_PREVIEW_SIZE)

            event = QtGui.QMouseEvent(
                QtCore.QEvent.Type.MouseButtonDblClick,
                QtCore.QPointF(5, 5),
                QtCore.Qt.MouseButton.LeftButton,
                QtCore.Qt.MouseButton.LeftButton,
                QtCore.Qt.KeyboardModifier.NoModifier,
            )
            qtw.QApplication.sendEvent(images[0], event)

            self.assertEqual(requested, [("run-guid", "signal")])
            self.assertIs(run_list.currentItem(), item)

            export_requested = []
            run_list.previewExportRequested.connect(
                lambda guid, parameter: export_requested.append((guid, parameter))
            )
            images[0].exportRequested.emit("signal")

            self.assertEqual(export_requested, [("run-guid", "signal")])
            self.assertIs(run_list.currentItem(), item)

            run_list.set_run_previews(
                "run-guid",
                [
                    {
                        "parameter": "signal",
                        "axes": ["x", "y", "z"],
                        "dimension_count": 3,
                        "title": "signal has 3 independent axes",
                        "unsupported": True,
                    }
                ],
            )
            unsupported = cell.findChildren(
                qtw.QLabel,
                "measurementPreviewUnsupported",
            )
            self.assertEqual(len(unsupported), 1)
            self.assertEqual(unsupported[0].text(), "3D")
            self.assertEqual(
                unsupported[0].accessibleName(),
                "Open 3D slice viewer",
            )
            self.assertEqual(
                unsupported[0].toolTip(),
                "Open the 3D slice viewer",
            )
            qtw.QApplication.sendEvent(unsupported[0], event)
            self.assertEqual(requested, [("run-guid", "signal")] * 2)
        finally:
            treeWidgets.isfile = old_isfile

    def test_unloaded_placeholders_are_grey_except_while_generating(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "result_table_name": "results_1",
                        "guid": "run-guid",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["a", "b", "c"],
                        "preview_dimensions": [1, 2, 3],
                        "result_count": 2,
                        "expected_results": 2,
                        "storage_bytes": 2048,
                    },
                }
            )

            item = run_list.topLevelItem(0)
            cell = run_list.itemWidget(
                item,
                run_list.cols.index("Measurements"),
            )

            placeholders = cell.findChildren(
                qtw.QLabel, "measurementPreviewPlaceholder"
            )
            waiting_styles = [placeholder.styleSheet() for placeholder in placeholders]
            self.assertEqual(waiting_styles[0], waiting_styles[1])
            self.assertIn("color: #808080", waiting_styles[0])

            run_list.set_run_preview_generating("run-guid", True)
            styles = [placeholder.styleSheet() for placeholder in placeholders]

            self.assertEqual(len(placeholders), 3)
            self.assertTrue(all("background-color" in style for style in styles))
            self.assertGreater(len(set(styles)), 1)
            self.assertNotEqual(styles[0], waiting_styles[0])
            self.assertNotEqual(styles[1], waiting_styles[1])

            run_list.set_run_preview_generating("run-guid", False)

            self.assertEqual([placeholder.styleSheet() for placeholder in placeholders],
                             waiting_styles)
        finally:
            treeWidgets.isfile = old_isfile

    def test_run_table_keeps_existing_thumbnail_while_regenerating(self):
        cell = treeWidgets.RunPreviewCell("run-guid", 1)
        old_image = render_sparkline_preview(
            np.array([0, 1], dtype=float),
            np.array([1, 2], dtype=float),
            size=40,
        )
        new_image = render_sparkline_preview(
            np.array([0, 1], dtype=float),
            np.array([2, 1], dtype=float),
            size=40,
        )
        try:
            cell.show_previews(
                [
                    {
                        "parameter": "signal",
                        "image": old_image,
                    }
                ]
            )
            old_label = cell.findChild(qtw.QLabel, "measurementPreviewImage")
            old_cache_key = old_label.pixmap().cacheKey()

            cell.set_generating(True)

            self.assertIs(
                cell.findChild(qtw.QLabel, "measurementPreviewImage"),
                old_label,
            )
            self.assertEqual(
                cell.findChildren(qtw.QLabel, "measurementPreviewPlaceholder"),
                [],
            )

            cell.show_previews(
                [
                    {
                        "parameter": "signal",
                        "image": new_image,
                    }
                ]
            )
            new_label = cell.findChild(qtw.QLabel, "measurementPreviewImage")
            self.assertIsNot(new_label, old_label)
            self.assertNotEqual(new_label.pixmap().cacheKey(), old_cache_key)
        finally:
            cell.deleteLater()

    def test_large_run_list_uses_compact_cells_instead_of_widgets_per_run(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        old_limit = treeWidgets.MAX_RUN_PREVIEW_WIDGETS
        treeWidgets.isfile = lambda _: False
        treeWidgets.MAX_RUN_PREVIEW_WIDGETS = 2

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    run_id: {
                        "run_timestamp": 100.0 + run_id,
                        "completed_timestamp": 110.0 + run_id,
                        "is_completed": True,
                        "guid": f"guid-{run_id}",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                        "result_count": 10,
                    }
                    for run_id in range(1, 4)
                }
            )

            self.assertFalse(run_list._preview_widgets_enabled)
            self.assertEqual(run_list.preview_cells, {})
            self.assertTrue(run_list.uniformRowHeights())
            measurements_col = run_list.cols.index("Measurements")
            for row in range(run_list.topLevelItemCount()):
                item = run_list.topLevelItem(row)
                self.assertIsNone(run_list.itemWidget(item, measurements_col))
                self.assertEqual(item.text(measurements_col), "1")
        finally:
            treeWidgets.MAX_RUN_PREVIEW_WIDGETS = old_limit
            treeWidgets.isfile = old_isfile

    def test_setpoint_width_scan_is_cached_until_run_data_changes(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        try:
            run_list = treeWidgets.RunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": 110.0,
                        "is_completed": True,
                        "guid": "guid-1",
                        "sweep_parameters": ["x", "y"],
                        "measure_parameters": ["signal"],
                        "setpoint_count": 100,
                        "setpoint_shape": [10, 10],
                        "result_count": 100,
                    },
                }
            )
            item = run_list.topLevelItem(0)
            column = run_list.cols.index("Setpoints")
            index = run_list.indexFromItem(item, column)
            delegate = run_list.itemDelegateForColumn(column)
            metrics = QtGui.QFontMetrics(run_list.font())

            first_width = delegate._max_right_width(index, metrics)
            item.setText(column, "100 = 1000000 × 1000000")
            cached_width = delegate._max_right_width(index, metrics)
            delegate.invalidate_width_cache()
            refreshed_width = delegate._max_right_width(index, metrics)

            self.assertEqual(cached_width, first_width)
            self.assertGreater(refreshed_width, first_width)
        finally:
            treeWidgets.isfile = old_isfile

    def test_detail_batches_do_not_resort_when_sort_key_is_unchanged(self):
        old_isfile = getattr(treeWidgets, "isfile", None)
        treeWidgets.isfile = lambda _: False

        class RecordingRunList(treeWidgets.RunList):
            def __init__(self):
                self.sorting_changes = []
                super().__init__()

            def setSortingEnabled(self, enabled):
                self.sorting_changes.append(enabled)
                super().setSortingEnabled(enabled)

        try:
            run_list = RecordingRunList()
            run_list.addRuns(
                {
                    1: {
                        "run_timestamp": 100.0,
                        "completed_timestamp": None,
                        "is_completed": False,
                        "guid": "guid-1",
                        "sweep_parameters": ["x"],
                        "measure_parameters": ["signal"],
                        "result_count": 1,
                    },
                }
            )
            run_list.sortItems(0, QtCore.Qt.SortOrder.DescendingOrder)
            run_list.sorting_changes.clear()

            run_list.updateRuns(
                {
                    1: {
                        "guid": "guid-1",
                        "result_count": 2,
                    },
                }
            )

            self.assertEqual(run_list.sorting_changes, [])
            self.assertTrue(run_list.isSortingEnabled())
        finally:
            treeWidgets.isfile = old_isfile


def test_planned_trace_shows_count_even_when_shape_duplicates_plan():
    for acquired in (0, 3, 13):
        metadata = dict(setpoint_shape=[4], setpoint_count=4, setpoint_shape_source="planned",
                        read_setpoint_count=acquired)
        assert treeWidgets.format_point_count(metadata) == f"{acquired} acquired / 4 planned"


def test_unverified_plan_is_never_presented_as_the_actual_count():
    for shape in ((4,), (2, 2)):
        metadata = dict(setpoint_shape=shape, setpoint_count=4, setpoint_shape_source="planned",
                        setpoint_count_source="planned", result_count=13, is_completed=True)
        assert treeWidgets.format_point_count(metadata).endswith(" planned")
