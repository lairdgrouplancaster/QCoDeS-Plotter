import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import numpy as np
from PyQt6 import QtCore, QtGui, QtTest
from PyQt6 import QtWidgets as qtw

from qplot.datahandling._trusted_query_metadata import (
    bounded_parameter_presentation,
    bounded_setpoint_presentation,
)
from qplot.datahandling.trusted_presentation import (
    TRUSTED_PRESENTATION_MAX_KEY_BYTES,
    TRUSTED_PRESENTATION_MAX_RENDERED_NODES,
    TRUSTED_PRESENTATION_MAX_TOOLTIP_BYTES,
    TRUSTED_PRESENTATION_MAX_VALUE_BYTES,
    build_selected_run_presentation,
)
from qplot.datahandling.trusted_query_types import (
    TrustedParameterView,
    TrustedRunRecord,
    TrustedSelectedRunDetail,
    TrustedSetpointSummary,
)
from qplot.datahandling.trusted_snapshot import (
    TRUSTED_SNAPSHOT_LOAD_MORE_TEXT,
    TRUSTED_SNAPSHOT_MAX_NODE_VALUE_BYTES,
    TRUSTED_SNAPSHOT_MAX_RENDERED_NODES,
    TRUSTED_SNAPSHOT_PAGE_MAX_CHILDREN,
    normalize_trusted_snapshot,
)
from qplot.windows._widgets import preview as preview_module
from qplot.windows._widgets import treeWidgets
from qplot.windows._widgets.details_tables import (
    SnapshotTreePageRequest,
    SnapshotTreeValueRequest,
)
from qplot.windows._widgets.preview import (
    PREVIEW_BACKGROUND_COLOR,
    PREVIEW_SELECTED_PRIORITY,
    PREVIEW_SELECTED_PROPERTY,
    PREVIEW_SIZE,
    DraggablePreviewImageLabel,
    PreviewTab,
    generate_run_previews,
    render_heatmap_preview,
    render_sparkline_preview,
)
from tests.support.widgets.preview_jobs import seed_preview_job


def _tree_items(tree):
    pending = [tree.topLevelItem(index) for index in range(tree.topLevelItemCount())]
    while pending:
        item = pending.pop(0)
        yield item
        pending[0:0] = [item.child(index) for index in range(item.childCount())]


def _tree_item(tree, key):
    return next(item for item in _tree_items(tree) if item.text(0) == key)


class RunDetailsTabsTestCase(unittest.TestCase):
    def setUp(self):
        # These synchronous tests share one QApplication without app.exec().
        # Service native clipboard/OLE messages left by the preceding test
        # before another test replaces its clipboard data (notably on Windows).
        qtw.QApplication.processEvents()

    @staticmethod
    def _trusted_detail():
        return TrustedSelectedRunDetail(
            run=TrustedRunRecord(
                7,
                (
                    ("exp_name", "Trusted experiment"),
                    ("sample_name", "sample A"),
                    ("name", "trusted run"),
                    ("guid", "trusted-guid-7"),
                    ("run_timestamp", 1_000.0),
                    ("completed_timestamp", 1_012.0),
                    ("is_completed", True),
                    ("result_count", 6),
                    ("setpoint_shape", (6,)),
                    ("setpoint_shape_source", "observed"),
                    ("setpoint_count", 6),
                    ("setpoint_count_source", "observed"),
                    ("read_setpoint_count", 6),
                    ("measure_parameters", ("signal", "standalone")),
                    ("sweep_parameters", ("gate",)),
                ),
            ),
            parameters=(
                TrustedParameterView("gate", "Gate", "V", (), "numeric"),
                TrustedParameterView(
                    "signal",
                    "Current",
                    "A",
                    ("gate",),
                    "numeric",
                ),
                TrustedParameterView(
                    "standalone",
                    "Temperature",
                    "K",
                    (),
                    "numeric",
                ),
            ),
            metadata=(
                ("operator", "Ada"),
                ("tags", ("alpha", "beta")),
            ),
            snapshot=normalize_trusted_snapshot(
                json.dumps(
                    {
                        "station": {
                            "parameters": {
                                "gate": {
                                    "full_name": "gate",
                                    "post_delay": 0.02,
                                    "instrument_name": "dac",
                                }
                            }
                        }
                    }
                )
            ),
            setpoint_summaries=(TrustedSetpointSummary("gate", -1.0, 1.0, 3),),
            presentation=build_selected_run_presentation(
                run_fields={
                    "run_id": 7,
                    "exp_name": "Trusted experiment",
                    "sample_name": "sample A",
                    "name": "trusted run",
                    "guid": "trusted-guid-7",
                    "run_timestamp": 1_000.0,
                    "completed_timestamp": 1_012.0,
                    "is_completed": True,
                    "result_count": 6,
                    "setpoint_shape": (6,),
                    "setpoint_shape_source": "observed",
                    "setpoint_count": 6,
                    "setpoint_count_source": "observed",
                    "read_setpoint_count": 6,
                    "measure_parameters": ("signal", "standalone"),
                    "sweep_parameters": ("gate",),
                },
                metadata_fields={"operator": "Ada", "tags": ("alpha", "beta")},
                parameters=(
                    {"name": "gate", "label": "Gate", "unit": "V"},
                    {"name": "signal", "label": "Current", "unit": "A"},
                    {
                        "name": "standalone",
                        "label": "Temperature",
                        "unit": "K",
                    },
                ),
                snapshot_summary={"Status": "available"},
                setpoint_summaries=(
                    {"name": "gate", "from": -1.0, "to": 1.0, "steps": 3},
                ),
                unavailable_fields=(),
            ),
        )

    def test_trusted_detail_renders_plain_view_without_database_or_dataset_io(self):
        widget = treeWidgets.moreInfo()
        detail = self._trusted_detail()

        with (
            patch.object(
                treeWidgets,
                "sqlite_read_only_connection",
                side_effect=AssertionError("trusted details queried SQLite"),
                create=True,
            ),
            patch.object(
                widget.preview,
                "set_current_run",
                side_effect=AssertionError("trusted details loaded a dataset"),
            ),
        ):
            widget.set_trusted_run_detail(detail)

        overview = {
            widget.overview.item(row, 0).text(): widget.overview.item(row, 1).text()
            for row in range(widget.overview.rowCount())
        }
        self.assertEqual(overview["Status"], "Completed")
        self.assertEqual(overview["Data points"], "6")
        self.assertEqual(overview["Measured parameters"], "signal, standalone")
        self.assertEqual(overview["Setpoints"], "gate")
        self.assertEqual(overview["Experiment"], "Trusted experiment")
        self.assertEqual(overview["Sample"], "sample A")
        self.assertEqual(overview["Name"], "trusted run")
        self.assertEqual(overview["GUID"], "trusted-guid-7")

        self.assertEqual(widget.parameters.rowCount(), 5)
        self.assertEqual(widget.parameters.item(1, 0).text(), "gate")
        self.assertEqual(widget.parameters.item(1, 3).text(), "-1")
        self.assertEqual(widget.parameters.item(1, 4).text(), "1")
        self.assertEqual(widget.parameters.item(1, 5).text(), "3")
        self.assertEqual(widget.parameters.item(1, 6).text(), "0.02")
        self.assertEqual(widget.parameters.item(1, 7).text(), "dac")
        self.assertEqual(widget.parameters.item(3, 0).text(), "signal")
        self.assertEqual(widget.parameters.item(4, 0).text(), "standalone")

        self.assertEqual(widget.metadata.topLevelItem(0).text(0), "operator")
        self.assertEqual(widget.metadata.topLevelItem(0).text(1), "Ada")
        metadata_tags = widget.metadata.topLevelItem(1)
        self.assertEqual(metadata_tags.text(0), "tags")
        self.assertEqual(metadata_tags.child(0).text(1), "alpha")
        self.assertEqual(metadata_tags.child(1).text(1), "beta")
        self.assertEqual(widget.snapshot.topLevelItem(0).text(0), "station")
        self.assertEqual(widget.raw.topLevelItem(0).text(0), "Run")

        preview_message = widget.preview.content_layout.itemAt(0).widget()
        self.assertIsInstance(preview_message, qtw.QLabel)
        self.assertIn("deferred", preview_message.text().lower())
        self.assertIsNone(widget.preview.current_guid)

    def test_snapshot_decode_finishes_off_gui_and_qt_builds_only_bounded_model(self):
        widget = treeWidgets.moreInfo()
        gui_thread_id = threading.get_ident()
        deep_json = '{"child":' * 10_000 + "0" + "}" * 10_000

        def decode_off_thread(snapshot_json):
            return threading.get_ident(), normalize_trusted_snapshot(snapshot_json)

        with ThreadPoolExecutor(max_workers=1) as executor:
            base_detail = executor.submit(self._trusted_detail).result(timeout=2)
            decoder_thread_id, view = executor.submit(
                decode_off_thread,
                deep_json,
            ).result(timeout=2)
        self.assertNotEqual(decoder_thread_id, gui_thread_id)
        self.assertEqual(view.status, "truncated")

        detail = replace(base_detail, snapshot=view)
        with patch.object(
            json,
            "loads",
            side_effect=AssertionError("Qt attempted to decode snapshot JSON"),
        ):
            widget.set_trusted_run_detail(detail)

        pending = [
            widget.snapshot.topLevelItem(index)
            for index in range(widget.snapshot.topLevelItemCount())
        ]
        rendered = []
        while pending:
            item = pending.pop()
            rendered.append(item)
            pending.extend(item.child(index) for index in range(item.childCount()))

        self.assertLessEqual(len(rendered), TRUSTED_SNAPSHOT_MAX_RENDERED_NODES)
        self.assertTrue(any(item.text(0) == "[truncated]" for item in rendered))
        self.assertTrue(
            all(
                len(item.toolTip(1).encode("utf-8"))
                <= TRUSTED_SNAPSHOT_MAX_NODE_VALUE_BYTES
                for item in rendered
            )
        )

        malformed = '{"secret":"' + "x" * (2 * 1024 * 1024)
        with ThreadPoolExecutor(max_workers=1) as executor:
            _thread_id, malformed_view = executor.submit(
                decode_off_thread,
                malformed,
            ).result(timeout=5)
        widget.set_trusted_run_detail(replace(base_detail, snapshot=malformed_view))
        diagnostic = widget.snapshot.topLevelItem(0)
        self.assertEqual(diagnostic.text(0), "Snapshot unavailable")
        self.assertNotIn("x" * 100, diagnostic.text(1))
        self.assertNotIn("x" * 100, diagnostic.toolTip(1))

    def test_nonfinite_snapshot_values_render_in_both_detail_modes(self):
        for token in ("NaN", "Infinity", "-Infinity"):
            snapshot = normalize_trusted_snapshot(
                '{"station":{"parameters":{"gate":{"value":'
                + token + ',"label":"Gate"},"other":{"value":2.5}}}}'
            )
            detail = replace(
                self._trusted_detail(), snapshot=snapshot, setpoint_summaries=()
            )
            source = snapshot.source
            self.assertIsNotNone(source)
            for method_name in ("set_trusted_run_detail", "set_snapshot_run_detail"):
                with self.subTest(token=token, method=method_name):
                    widget = treeWidgets.moreInfo()
                    requests = []
                    widget.snapshotPageRequested.connect(requests.append)
                    getattr(widget, method_name)(detail)
                    self.assertEqual(widget.parameters.item(1, 3).text(), token)
                    self.assertEqual(widget.parameters.item(1, 4).text(), token)
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        for key in ("station", "parameters", "gate"):
                            container = _tree_item(widget.snapshot, key)
                            container.setExpanded(True)
                            self.assertEqual(len(requests), 1)
                            request = requests.pop()
                            page = executor.submit(
                                source.page,
                                request.parent_handle,
                                request.continuation,
                            ).result(timeout=5)
                            self.assertTrue(widget.accept_snapshot_page(page))
                    gate = _tree_item(widget.snapshot, "gate")
                    self.assertEqual(gate.child(0).text(1), token)
                    self.assertEqual(gate.child(0).toolTip(1), token)

    def test_snapshot_container_expansion_and_load_more_use_exact_bounded_pages(self):
        widget = treeWidgets.moreInfo()
        snapshot_json = json.dumps(
            {
                "container": {f"field-{index:03d}": index for index in range(140)},
                "tail": "root field",
            },
            separators=(",", ":"),
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            view = executor.submit(
                normalize_trusted_snapshot,
                snapshot_json,
            ).result(timeout=5)
        source = view.source
        self.assertIsNotNone(source)
        detail = replace(self._trusted_detail(), snapshot=view)
        requests = []
        widget.snapshotPageRequested.connect(requests.append)

        widget.set_snapshot_run_detail(detail)

        container = _tree_item(widget.snapshot, "container")
        self.assertEqual(container.childCount(), 0)
        self.assertEqual(
            container.childIndicatorPolicy(),
            qtw.QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator,
        )
        self.assertTrue(
            all(value is not source for value in widget.snapshot.__dict__.values())
        )

        container.setExpanded(True)
        self.assertEqual(len(requests), 1)
        first_request = requests[0]
        self.assertIsInstance(first_request, SnapshotTreePageRequest)
        self.assertIsNone(first_request.continuation)

        container.setExpanded(False)
        container.setExpanded(True)
        self.assertEqual(requests, [first_request])

        with ThreadPoolExecutor(max_workers=1) as executor:
            first_page = executor.submit(
                source.page,
                first_request.parent_handle,
                first_request.continuation,
            ).result(timeout=5)
        self.assertTrue(widget.accept_snapshot_page(first_page))
        self.assertFalse(widget.accept_snapshot_page(first_page))
        self.assertEqual(container.childCount(), 128)
        load_more = container.child(container.childCount() - 1)
        self.assertEqual(load_more.text(0), TRUSTED_SNAPSHOT_LOAD_MORE_TEXT)

        widget.snapshot.itemActivated.emit(load_more, 0)
        widget.snapshot.itemActivated.emit(load_more, 0)
        self.assertEqual(len(requests), 2)
        second_request = requests[-1]
        self.assertEqual(second_request.parent_handle, first_request.parent_handle)
        self.assertEqual(second_request.continuation, first_page.continuation)

        with ThreadPoolExecutor(max_workers=1) as executor:
            second_page = executor.submit(
                source.page,
                second_request.parent_handle,
                second_request.continuation,
            ).result(timeout=5)
        self.assertTrue(widget.accept_snapshot_page(second_page))
        self.assertFalse(widget.accept_snapshot_page(second_page))
        self.assertEqual(container.childCount(), 140)
        self.assertEqual(container.child(139).text(0), "field-139")

        with ThreadPoolExecutor(max_workers=1) as executor:
            replacement_view = executor.submit(
                normalize_trusted_snapshot,
                snapshot_json,
            ).result(timeout=5)
        widget.set_snapshot_run_detail(replace(detail, snapshot=replacement_view))
        replacement_container = _tree_item(widget.snapshot, "container")
        replacement_container.setExpanded(True)
        replacement_request = requests[-1]
        self.assertNotEqual(
            replacement_request.session_token,
            first_request.session_token,
        )
        self.assertFalse(widget.accept_snapshot_page(second_page))
        self.assertEqual(replacement_container.childCount(), 0)
        self.assertTrue(widget.reject_snapshot_request(replacement_request))
        self.assertFalse(widget.reject_snapshot_request(replacement_request))

    def test_snapshot_opens_station_first_page_without_opening_deeper_nodes(self):
        widget = treeWidgets.moreInfo()
        snapshot_json = json.dumps(
            {
                "station": {
                    "parameters": {"signal": {"name": "signal"}},
                    "run_id": 7,
                },
                "other": {"remains": "collapsed"},
            },
            separators=(",", ":"),
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            view = executor.submit(
                normalize_trusted_snapshot,
                snapshot_json,
            ).result(timeout=5)
        source = view.source
        self.assertIsNotNone(source)
        requests = []
        widget.snapshotPageRequested.connect(requests.append)

        widget.set_snapshot_run_detail(replace(self._trusted_detail(), snapshot=view))

        station = _tree_item(widget.snapshot, "station")
        other = _tree_item(widget.snapshot, "other")
        self.assertTrue(station.isExpanded())
        self.assertFalse(other.isExpanded())
        self.assertEqual(station.childCount(), 0)
        self.assertLessEqual(
            len(tuple(_tree_items(widget.snapshot))),
            TRUSTED_SNAPSHOT_PAGE_MAX_CHILDREN,
        )
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertIsNone(request.continuation)

        with ThreadPoolExecutor(max_workers=1) as executor:
            page = executor.submit(
                source.page,
                request.parent_handle,
                request.continuation,
            ).result(timeout=5)
        self.assertTrue(widget.accept_snapshot_page(page))

        parameters = _tree_item(widget.snapshot, "parameters")
        self.assertFalse(parameters.isExpanded())
        self.assertEqual(parameters.childCount(), 0)
        self.assertEqual(requests, [request])

    def test_snapshot_scalar_full_value_waits_for_exact_result_and_keeps_metadata(self):
        widget = treeWidgets.moreInfo()
        snapshot_value = "snapshot-value-" * 300
        metadata_value = "metadata-value-" * 300
        with ThreadPoolExecutor(max_workers=1) as executor:
            view = executor.submit(
                normalize_trusted_snapshot,
                json.dumps(snapshot_value),
            ).result(timeout=5)
        source = view.source
        self.assertIsNotNone(source)
        self.assertIsNone(view.root_handle)
        presentation = build_selected_run_presentation(
            run_fields={"run_id": 7, "guid": "trusted-guid-7"},
            metadata_fields={"long_metadata": metadata_value},
            parameters=(),
            snapshot_summary={"Status": "available"},
            setpoint_summaries=(),
            unavailable_fields=(),
        )
        base_detail = self._trusted_detail()
        detail = replace(
            base_detail,
            snapshot=view,
            metadata=presentation.metadata_fields,
            presentation=presentation,
        )
        requests = []
        widget.snapshotFullValueRequested.connect(requests.append)
        widget.set_snapshot_run_detail(detail)

        metadata_item = _tree_item(widget.metadata, "long_metadata")
        widget.metadata.itemActivated.emit(metadata_item, 1)
        dialog = widget._full_value_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.text_edit.toPlainText(), metadata_value)

        scalar_item = widget.snapshot.topLevelItem(0)
        widget.snapshot.itemActivated.emit(scalar_item, 1)
        widget.snapshot.itemActivated.emit(scalar_item, 1)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertIsInstance(request, SnapshotTreeValueRequest)
        self.assertIsNone(request.parent_handle)
        self.assertIsNone(request.continuation)
        self.assertIs(widget._full_value_dialog, dialog)
        self.assertEqual(dialog.text_edit.toPlainText(), metadata_value)

        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(
                source.full_value,
                request.handle,
            ).result(timeout=5)
        self.assertTrue(widget.show_snapshot_full_value(request, result))
        self.assertFalse(widget.show_snapshot_full_value(request, result))
        self.assertIs(widget._full_value_dialog, dialog)
        self.assertEqual(dialog.text_edit.toPlainText(), snapshot_value)

        widget.metadata.itemActivated.emit(metadata_item, 1)
        self.assertEqual(dialog.text_edit.toPlainText(), metadata_value)
        widget.snapshot.itemActivated.emit(scalar_item, 1)
        retry = requests[-1]
        self.assertTrue(widget.reject_snapshot_request(retry))
        self.assertFalse(widget.reject_snapshot_request(retry))
        self.assertEqual(dialog.text_edit.toPlainText(), metadata_value)

    def test_selected_presentation_bounds_all_qt_cells_before_publication(self):
        widget = treeWidgets.moreInfo()
        base_detail = self._trusted_detail()
        huge_run_description = "run-description-secret-" * 150_000
        huge_metadata = "metadata-secret-" * 150_000
        nested: object = "leaf"
        for _index in range(2_000):
            nested = {"child": nested}
        wide = {f"dynamic-{index}": index for index in range(20_000)}

        def normalize_off_thread():
            raw_parameters = tuple(
                TrustedParameterView(
                    f"parameter-{index}",
                    huge_metadata,
                    huge_metadata,
                    tuple(f"axis-{axis}" for axis in range(100)),
                    huge_metadata,
                )
                for index in range(300)
            )
            parameters, parameters_truncated = bounded_parameter_presentation(
                raw_parameters
            )
            summaries, _summaries_truncated = bounded_setpoint_presentation(
                (
                    TrustedSetpointSummary(
                        "parameter-0",
                        huge_metadata,
                        huge_metadata,
                        1,
                    ),
                )
            )
            presentation = build_selected_run_presentation(
                run_fields={
                    "run_id": 7,
                    "guid": "trusted-guid-7",
                    "name": huge_metadata,
                    "run_description": huge_run_description,
                    "measure_parameters": tuple(
                        parameter.name for parameter in parameters
                    ),
                },
                metadata_fields={
                    "large": huge_metadata,
                    "deep": nested,
                    "wide": wide,
                },
                parameters=tuple(
                    {
                        "name": parameter.name,
                        "label": parameter.label,
                        "unit": parameter.unit,
                        "depends_on": parameter.depends_on,
                        "type": parameter.paramtype,
                    }
                    for parameter in parameters
                ),
                snapshot_summary={"Status": "available"},
                setpoint_summaries=tuple(
                    {
                        "name": summary.name,
                        "from": summary.first,
                        "to": summary.last,
                        "steps": summary.steps,
                    }
                    for summary in summaries
                ),
                unavailable_fields=("parameters.presentation",),
                parameters_truncated=parameters_truncated,
            )
            return parameters, summaries, presentation

        with ThreadPoolExecutor(max_workers=1) as executor:
            parameters, summaries, presentation = executor.submit(
                normalize_off_thread
            ).result(timeout=5)
        detail = replace(
            base_detail,
            run=TrustedRunRecord(7, presentation.run_fields),
            parameters=parameters,
            metadata=presentation.metadata_fields,
            setpoint_summaries=summaries,
            presentation=presentation,
        )
        self.assertNotIn(huge_run_description, repr(detail))
        self.assertNotIn(huge_metadata, repr(detail))

        started = time.monotonic()
        widget.set_trusted_run_detail(detail)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)

        for tree in (widget.metadata, widget.raw):
            pending = [
                tree.topLevelItem(index) for index in range(tree.topLevelItemCount())
            ]
            rendered = []
            while pending:
                item = pending.pop()
                rendered.append(item)
                pending.extend(item.child(index) for index in range(item.childCount()))
            self.assertLessEqual(len(rendered), TRUSTED_PRESENTATION_MAX_RENDERED_NODES)
            self.assertTrue(any(item.text(0) == "[truncated]" for item in rendered))
            self.assertTrue(
                all(
                    len(item.text(0).encode("utf-8"))
                    <= TRUSTED_PRESENTATION_MAX_KEY_BYTES
                    for item in rendered
                )
            )
            self.assertTrue(
                all(
                    len(item.text(1).encode("utf-8"))
                    <= TRUSTED_PRESENTATION_MAX_VALUE_BYTES
                    for item in rendered
                )
            )
            self.assertTrue(
                all(
                    len(item.toolTip(1).encode("utf-8"))
                    <= TRUSTED_PRESENTATION_MAX_TOOLTIP_BYTES
                    for item in rendered
                )
            )

        self.assertLessEqual(widget.parameters.rowCount(), 259)
        for row in range(widget.parameters.rowCount()):
            for column in range(widget.parameters.columnCount()):
                item = widget.parameters.item(row, column)
                if item is not None:
                    self.assertLessEqual(
                        len(item.toolTip().encode("utf-8")),
                        512,
                    )

    def test_shortened_selected_values_open_one_exact_read_only_viewer(self):
        widget = treeWidgets.moreInfo()
        base_detail = self._trusted_detail()
        run_description = '{"interdependencies_":{"payload":"' + "r" * 1_220 + '"}}'
        measurement_exception = (
            "Traceback (most recent call last):\r\n"
            + "x" * 1_200
            + "\r\nKeyboardInterrupt"
        )
        presentation = build_selected_run_presentation(
            run_fields={
                "run_id": 7,
                "guid": "trusted-guid-7",
                "run_description": run_description,
            },
            metadata_fields={
                "measurement_exception": measurement_exception,
                "operator": "Ada",
            },
            parameters=(),
            snapshot_summary={"Status": "available"},
            setpoint_summaries=(),
            unavailable_fields=(),
        )
        detail = replace(
            base_detail,
            run=TrustedRunRecord(7, presentation.run_fields),
            metadata=presentation.metadata_fields,
            presentation=presentation,
        )

        clipboard = qtw.QApplication.clipboard()
        clipboard.setText("clipboard-sentinel")
        # Establish the precondition before publishing details or opening UI.
        self.assertEqual(clipboard.text(), "clipboard-sentinel")
        widget.set_snapshot_run_detail(detail)

        description_item = _tree_item(widget.raw, "run_description")
        exception_item = _tree_item(widget.metadata, "measurement_exception")
        self.assertIn("[view full]", description_item.text(1))
        self.assertIn("KeyboardInterrupt", exception_item.text(1))

        widget.raw.itemDoubleClicked.emit(description_item, 1)
        dialog = widget._full_value_dialog
        self.assertIsNotNone(dialog)
        self.assertTrue(dialog.text_edit.isReadOnly())
        self.assertEqual(dialog.text_edit.toPlainText(), run_description)
        self.assertEqual(clipboard.text(), "clipboard-sentinel")
        qtw.QApplication.processEvents()
        self.assertEqual(clipboard.text(), "clipboard-sentinel")

        dialog.select_all_button.click()
        self.assertTrue(dialog.text_edit.textCursor().hasSelection())
        self.assertEqual(clipboard.text(), "clipboard-sentinel")
        qtw.QApplication.processEvents()
        self.assertEqual(clipboard.text(), "clipboard-sentinel")
        dialog.copy_button.click()
        self.assertEqual(clipboard.text(), run_description)
        qtw.QApplication.processEvents()
        self.assertEqual(clipboard.text(), run_description)

        widget.metadata.itemActivated.emit(exception_item, 1)
        self.assertIs(widget._full_value_dialog, dialog)
        self.assertEqual(dialog._exact_text, measurement_exception)
        self.assertTrue(dialog.text_edit.toPlainText().endswith("KeyboardInterrupt"))
        clipboard.setText("second-clipboard-sentinel")
        self.assertEqual(clipboard.text(), "second-clipboard-sentinel")
        dialog.copy_button.click()
        self.assertEqual(clipboard.text(), measurement_exception)
        qtw.QApplication.processEvents()
        self.assertEqual(clipboard.text(), measurement_exception)

        # Closing and deleting the viewer must also preserve copied text after
        # deferred Qt destruction and native clipboard notifications run.
        dialog.close()
        widget.deleteLater()
        qtw.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        qtw.QApplication.processEvents()
        self.assertEqual(clipboard.text(), measurement_exception)

    def test_full_value_viewer_preserves_external_windows_clipboard(self):
        if qtw.QApplication.platformName() != "windows":
            self.skipTest("Requires the native Windows clipboard")

        # Let a separate Qt process publish and flush text on exit so this
        # process reads real external clipboard data, not its own QMimeData.
        subprocess.run(
            [
                sys.executable,
                "-c",
                textwrap.dedent("""
                    from PyQt6 import QtWidgets
                    app = QtWidgets.QApplication([])
                    app.clipboard().setText('external-clipboard-sentinel')
                    app.processEvents()
                    assert app.clipboard().text() == 'external-clipboard-sentinel'
                """),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        qtw.QApplication.processEvents()
        clipboard = qtw.QApplication.clipboard()
        self.assertFalse(clipboard.ownsClipboard())
        self.assertEqual(clipboard.text(), "external-clipboard-sentinel")

        dialog = treeWidgets.TrustedFullValueDialog()
        dialog.show_value(path="synthetic metadata", text="full value", utf8_bytes=10)
        qtw.QApplication.processEvents()
        self.assertEqual(clipboard.text(), "external-clipboard-sentinel")
        dialog.select_all_button.click()
        qtw.QApplication.processEvents()
        self.assertEqual(clipboard.text(), "external-clipboard-sentinel")
        dialog.close()
        dialog.deleteLater()
        qtw.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        qtw.QApplication.processEvents()
        self.assertFalse(clipboard.ownsClipboard())
        self.assertEqual(clipboard.text(), "external-clipboard-sentinel")

    def test_full_value_ownership_invalidates_and_does_not_accumulate_dialogs(self):
        widget = treeWidgets.moreInfo()
        base_detail = self._trusted_detail()
        full_value = "selected-value-" * 100
        presentation = build_selected_run_presentation(
            run_fields={
                "run_id": 7,
                "guid": "trusted-guid-7",
                "run_description": full_value,
            },
            metadata_fields={},
            parameters=(),
            snapshot_summary={"Status": "available"},
            setpoint_summaries=(),
            unavailable_fields=(),
        )
        detail = replace(
            base_detail,
            run=TrustedRunRecord(7, presentation.run_fields),
            metadata=(),
            presentation=presentation,
        )

        widget.set_snapshot_run_detail(detail)
        item = _tree_item(widget.raw, "run_description")
        widget.raw.itemActivated.emit(item, 1)
        first_dialog = widget._full_value_dialog
        self.assertEqual(len(widget._trusted_full_values), 1)

        for _index in range(5):
            widget.set_snapshot_run_detail(detail)
            self.assertIsNone(widget._full_value_dialog)
            self.assertEqual(len(widget._trusted_full_values), 1)
        self.assertFalse(first_dialog.isVisible())
        qtw.QApplication.sendPostedEvents(
            None,
            QtCore.QEvent.Type.DeferredDelete,
        )
        self.assertFalse(widget.findChildren(qtw.QDialog))

        item = _tree_item(widget.raw, "run_description")
        widget.raw.itemActivated.emit(item, 1)
        self.assertEqual(len(widget.findChildren(qtw.QDialog)), 1)
        widget.invalidate_trusted_full_values()
        self.assertFalse(widget._trusted_full_values)
        self.assertIsNone(widget._full_value_dialog)

    def test_shortened_key_cell_opens_its_exact_backing_text(self):
        widget = treeWidgets.moreInfo()
        base_detail = self._trusted_detail()
        long_key = "custom-metadata-key-" + "k" * 600
        presentation = build_selected_run_presentation(
            run_fields={"run_id": 7, "guid": "trusted-guid-7"},
            metadata_fields={long_key: "ordinary value"},
            parameters=(),
            snapshot_summary={"Status": "available"},
            setpoint_summaries=(),
            unavailable_fields=(),
        )
        detail = replace(
            base_detail,
            run=TrustedRunRecord(7, presentation.run_fields),
            metadata=presentation.metadata_fields,
            presentation=presentation,
        )

        widget.set_snapshot_run_detail(detail)
        item = next(
            item
            for item in _tree_items(widget.metadata)
            if "[view full key]" in item.text(0)
        )
        widget.metadata.itemActivated.emit(item, 0)

        dialog = widget._full_value_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.text_edit.toPlainText(), long_key)
        self.assertIn("(key)", dialog.path_label.text())

    def test_raw_categories_are_discoverable_and_same_run_expansion_is_preserved(self):
        widget = treeWidgets.moreInfo()
        detail = self._trusted_detail()

        widget.set_snapshot_run_detail(detail)

        raw_categories = [
            widget.raw.topLevelItem(index)
            for index in range(widget.raw.topLevelItemCount())
            if widget.raw.topLevelItem(index).childCount()
        ]
        self.assertTrue(raw_categories)
        self.assertTrue(all(item.isExpanded() for item in raw_categories))
        snapshot_root = widget.snapshot.topLevelItem(0)
        self.assertEqual(snapshot_root.childCount(), 0)
        self.assertEqual(
            snapshot_root.childIndicatorPolicy(),
            qtw.QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator,
        )
        self.assertTrue(snapshot_root.isExpanded())

        run_category = _tree_item(widget.raw, "Run")
        run_category.setExpanded(False)
        widget.set_snapshot_run_detail(detail)
        self.assertFalse(_tree_item(widget.raw, "Run").isExpanded())

    def test_snapshot_basic_only_state_uses_allowed_guid_preview_api(self):
        widget = treeWidgets.moreInfo()
        detail = self._trusted_detail()

        with (
            patch.object(
                widget.preview,
                "set_current_run",
                side_effect=AssertionError("snapshot detail used a DataSet"),
            ),
            patch.object(widget.preview, "set_current_guid") as set_guid,
            patch.object(
                treeWidgets,
                "sqlite_read_only_connection",
                side_effect=AssertionError("snapshot basics opened SQLite"),
                create=True,
            ),
        ):
            widget.set_snapshot_run_unavailable(detail.run)

        set_guid.assert_called_once_with("trusted-guid-7")
        self.assertEqual(
            widget.parameters.item(0, 0).text(),
            "Detailed run metadata unavailable",
        )
        self.assertIn(
            "unavailable in snapshot mode",
            widget.metadata.topLevelItem(0).text(1),
        )
        requests = []
        widget.openSnapshotPlots.connect(lambda: requests.append("plots"))
        widget.exportSnapshotCsv.connect(lambda: requests.append("csv"))
        actions = widget.overview.cellWidget(0, 1)
        for button in actions.findChildren(qtw.QPushButton):
            button.click()
        self.assertEqual(requests, ["plots", "csv"])

    def test_trusted_detail_loading_error_and_clear_states_retain_basic_run(self):
        widget = treeWidgets.moreInfo()
        run = self._trusted_detail().run
        loading_metadata = run.as_dict()
        loading_metadata["run_id"] = run.run_id

        widget.set_trusted_run_loading(loading_metadata)

        overview = {
            widget.overview.item(row, 0).text(): widget.overview.item(row, 1).text()
            for row in range(widget.overview.rowCount())
        }
        self.assertEqual(overview["Name"], "trusted run")
        self.assertEqual(overview["GUID"], "trusted-guid-7")
        self.assertEqual(widget.parameters.rowCount(), 1)
        self.assertEqual(widget.parameters.item(0, 0).text(), "Loading run details...")
        self.assertEqual(widget.parameters.columnSpan(0, 0), 8)
        self.assertEqual(widget.metadata.topLevelItem(0).text(0), "Status")

        widget.set_trusted_run_error(RuntimeError("bounded detail failure"), run)

        self.assertEqual(widget.parameters.item(0, 0).text(), "Run details unavailable")
        self.assertEqual(widget.metadata.topLevelItem(0).text(0), "Error")
        self.assertEqual(
            widget.metadata.topLevelItem(0).text(1),
            "bounded detail failure",
        )
        self.assertEqual(widget.raw.topLevelItem(1).text(0), "Error")

        widget.clear()
        self.assertEqual(widget.overview.rowCount(), 0)
        self.assertEqual(widget.parameters.rowCount(), 0)
        self.assertEqual(widget.metadata.topLevelItemCount(), 0)

    def test_loading_unavailable_and_error_views_bound_raw_rows_and_tooltips(self):
        widget = treeWidgets.moreInfo()
        marker = "placeholder-private-value-" * 100_000
        parameter_names = tuple(
            f"parameter-{index}-" + "x" * 600 for index in range(10_000)
        )
        raw_run = {
            "run_id": 7,
            "guid": "trusted-guid-7",
            "name": marker,
            "run_description": marker,
            "snapshot": marker,
            "parameters": marker,
            "parent_datasets": marker,
            "measure_parameters": parameter_names,
        }
        huge_error = RuntimeError("placeholder-private-error-" * 100_000)
        states = (
            (widget.set_trusted_run_loading, (raw_run,)),
            (widget.set_snapshot_run_loading, (raw_run,)),
            (widget.set_snapshot_run_unavailable, (raw_run,)),
            (widget.set_trusted_run_error, (huge_error, raw_run)),
            (widget.set_snapshot_run_error, (huge_error, raw_run)),
        )

        for setter, args in states:
            with self.subTest(setter=setter.__name__):
                started = time.monotonic()
                setter(*args)
                self.assertLess(time.monotonic() - started, 2.0)

                rendered = []
                for tree in (widget.metadata, widget.snapshot, widget.raw):
                    tree_rendered = []
                    pending = [
                        tree.topLevelItem(index)
                        for index in range(tree.topLevelItemCount())
                    ]
                    while pending:
                        item = pending.pop()
                        tree_rendered.append(item)
                        pending.extend(
                            item.child(index) for index in range(item.childCount())
                        )
                    rendered.extend(tree_rendered)
                    self.assertLessEqual(
                        len(tree_rendered),
                        TRUSTED_PRESENTATION_MAX_RENDERED_NODES,
                    )

                self.assertNotIn(
                    marker,
                    "".join(
                        item.text(0) + item.text(1) + item.toolTip(1)
                        for item in rendered
                    ),
                )
                self.assertTrue(
                    all(
                        len(item.toolTip(1).encode("utf-8"))
                        <= TRUSTED_PRESENTATION_MAX_TOOLTIP_BYTES
                        for item in rendered
                    )
                )
                for row in range(widget.overview.rowCount()):
                    for column in range(widget.overview.columnCount()):
                        item = widget.overview.item(row, column)
                        if item is not None:
                            self.assertLessEqual(
                                len(item.toolTip().encode("utf-8")),
                                TRUSTED_PRESENTATION_MAX_TOOLTIP_BYTES,
                            )

    def test_overview_status_matches_the_run_table_label(self):
        widget = treeWidgets.moreInfo()
        states = [
            (
                "Running (25.0%)",
                {
                    "is_completed": False,
                    "setpoint_count": 100,
                    "read_setpoint_count": 25,
                },
            ),
            (
                "Running (25.0%)",
                {
                    "is_completed": 0,
                    "setpoint_count": 100,
                    "read_setpoint_count": 25,
                },
            ),
            (
                "Running (100.0%)",
                {
                    "is_completed": False,
                    "setpoint_count": 25,
                    "setpoint_count_source": "observed",
                    "read_setpoint_count": 25,
                },
            ),
            ("Completed", {"is_completed": True}),
            (
                "Interrupted (25.0%)",
                {
                    "is_completed": True,
                    "measurement_exception": "KeyboardInterrupt",
                    "setpoint_count": 100,
                    "read_setpoint_count": 25,
                },
            ),
            (
                "Failed",
                {
                    "is_completed": True,
                    "measurement_exception": "ValueError: bad value",
                },
            ),
        ]

        for expected, metadata in states:
            with self.subTest(expected=expected, metadata=metadata):
                self.assertEqual(
                    treeWidgets.format_complete_cell(metadata),
                    expected,
                )
                self.assertEqual(widget._status_text(None, metadata), expected)

    def test_trusted_overview_never_labels_physical_watermark_as_data_points(self):
        widget = treeWidgets.moreInfo()
        metadata = {
            "guid": "two-dependent-guid",
            "is_completed": False,
            "result_count": 185_128,
            "setpoint_shape": [108, 861],
            "setpoint_shape_source": "planned",
            "setpoint_count": 92_988,
            "setpoint_count_source": "planned",
            "read_setpoint_count": 92_564,
        }

        widget.set_trusted_derived_metadata(metadata, (), (), {})

        overview = {
            widget.overview.item(row, 0).text(): widget.overview.item(row, 1).text()
            for row in range(widget.overview.rowCount())
        }
        self.assertEqual(
            overview["Data points"],
            "92,564 / 92,988 = 108 × 861",
        )
        self.assertNotIn("185,128", overview["Data points"])

        widget.update_live_run_details(
            {
                **metadata,
                "result_count": 185_976,
                "read_setpoint_count": 92_988,
            }
        )
        overview = {
            widget.overview.item(row, 0).text(): widget.overview.item(row, 1).text()
            for row in range(widget.overview.rowCount())
        }
        self.assertEqual(overview["Data points"], "92,988 = 108 × 861")
        self.assertNotIn("185,976", overview["Data points"])

    def test_axisless_standalone_parameter_is_reported_as_measured(self):
        class Param:
            def __init__(self, name, axes=()):
                self.name = name
                self.label = name
                self.unit = ""
                self.depends_on_ = axes

        class Dataset:
            running = False

            def get_parameters(self):
                return [
                    Param("x"),
                    Param("signal", ("x",)),
                    Param("standalone"),
                ]

        widget = treeWidgets.moreInfo()
        widget.setInfo(
            {
                "Data Structure": {
                    "x": {},
                    "signal": {"axes": ["x"]},
                    "standalone": {},
                },
            },
            Dataset(),
        )
        overview = {
            widget.overview.item(row, 0).text(): widget.overview.item(row, 1).text()
            for row in range(widget.overview.rowCount())
        }

        self.assertEqual(overview["Measured parameters"], "signal, standalone")
        self.assertEqual(overview["Setpoints"], "x")

    def test_run_details_show_overview_parameters_metadata_and_raw_tabs(self):
        class Param:
            def __init__(self, name, label, unit, axes=()):
                self.name = name
                self.label = label
                self.unit = unit
                self.depends_on_ = axes

        class Dataset:
            run_id = 2
            name = "results"
            exp_name = "Demo_experiment"
            sample_name = "no sample"
            running = False
            guid = "abc-123"
            run_timestamp_raw = 1_768_129_603
            completed_timestamp_raw = 1_768_129_626.1

            def get_parameters(self):
                return [
                    Param("dac_ch1", "Gate ch1", "V"),
                    Param("dmm_v1", "Gate v1", "V", ("dac_ch1",)),
                ]

            def run_timestamp(self):
                return 1_768_129_603

            def completed_timestamp(self):
                return 1_768_129_626.1

            def get_parameter_data(self, name):
                raise AssertionError("Details pane should not load parameter data")

        widget = treeWidgets.moreInfo()
        widget.setInfo(
            {
                "Data Structure": {
                    "Data points": 200,
                    "dac_ch1": {"unit": "V", "label": "Gate ch1"},
                    "dmm_v1": {"unit": "V", "label": "Gate v1", "axes": ["dac_ch1"]},
                },
                "MetaData": {"export_info": "x" * 300},
                "Snapshot": {
                    "station": {
                        "parameters": {
                            "ch1": {
                                "full_name": "dac_ch1",
                                "value": 25.0,
                                "instrument_name": "dac",
                                "vals": "<Numbers -800<=v<=400>",
                            },
                            "v1": {
                                "full_name": "dmm_v1",
                                "value": -0.0048,
                                "instrument_name": "dmm",
                                "vals": "<Numbers -800<=v<=400>",
                            },
                        }
                    }
                },
            },
            Dataset(),
        )

        self.assertEqual(
            [widget.tabText(i) for i in range(widget.count())],
            [
                "Overview",
                "Sweep parameters",
                "Preview",
                "Metadata",
                "Snapshot",
                "Raw key-value",
            ],
        )
        self.assertEqual(
            [
                widget.overview.item(row, 0).text()
                for row in range(widget.overview.rowCount())
            ],
            [
                "Status",
                "Data points",
                "Duration",
                "Measured parameters",
                "Setpoints",
                "Started",
                "Completed",
                "Experiment",
                "Sample",
                "Name",
                "GUID",
            ],
        )
        self.assertEqual(
            [
                widget.parameters.horizontalHeaderItem(col).text()
                for col in range(widget.parameters.columnCount())
            ],
            ["Name", "Label", "Unit", "From", "To", "Steps", "Delay", "Instrument"],
        )
        self.assertEqual(widget.parameters.rowCount(), 4)
        self.assertEqual(widget.parameters.item(0, 0).text(), "Set parameters")
        self.assertTrue(widget.parameters.item(0, 0).font().bold())
        self.assertEqual(widget.parameters.item(1, 0).text(), "dac_ch1")
        self.assertEqual(widget.parameters.item(1, 3).text(), "25")
        self.assertEqual(widget.parameters.item(1, 4).text(), "25")
        self.assertEqual(widget.parameters.item(1, 5).text(), "")
        self.assertEqual(widget.parameters.item(1, 6).text(), "")
        self.assertEqual(widget.parameters.item(1, 7).text(), "dac")
        self.assertFalse(widget.parameters.item(1, 0).font().bold())
        self.assertFalse(widget.parameters.item(1, 0).font().italic())
        self.assertEqual(widget.parameters.item(2, 0).text(), "Measure parameters")
        self.assertTrue(widget.parameters.item(2, 0).font().bold())
        self.assertEqual(widget.parameters.item(3, 0).text(), "dmm_v1")
        self.assertEqual(widget.parameters.item(3, 3).text(), "")
        self.assertEqual(widget.parameters.item(3, 4).text(), "")
        self.assertEqual(widget.parameters.item(3, 5).text(), "")
        self.assertEqual(widget.parameters.item(3, 6).text(), "")
        self.assertEqual(widget.parameters.item(3, 7).text(), "dmm")
        self.assertFalse(widget.parameters.item(3, 0).font().bold())
        self.assertFalse(widget.parameters.item(3, 0).font().italic())
        self.assertEqual(
            widget.overview.item(2, 1).text(), "23.10 s\t(0d 0h 0m 23s; 0.115 s/point)"
        )
        self.assertLessEqual(len(widget.metadata.topLevelItem(0).text(1)), 180)
        self.assertTrue(widget.metadata.wordWrap())
        self.assertTrue(widget.raw.wordWrap())
        self.assertEqual(
            widget.metadata.textElideMode(), QtCore.Qt.TextElideMode.ElideNone
        )
        self.assertEqual(widget.raw.textElideMode(), QtCore.Qt.TextElideMode.ElideNone)
        self.assertEqual(
            widget.metadata.horizontalScrollBarPolicy(),
            QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff,
        )
        self.assertIsInstance(
            widget.raw.itemDelegateForColumn(1), treeWidgets.WrappedValueDelegate
        )
        self.assertEqual(
            widget.metadata.header().sectionResizeMode(1),
            qtw.QHeaderView.ResizeMode.Stretch,
        )
        self.assertEqual(
            widget.raw.header().sectionResizeMode(1), qtw.QHeaderView.ResizeMode.Stretch
        )
        snapshot_station = widget.snapshot.topLevelItem(0)
        self.assertEqual(snapshot_station.text(0), "station")
        self.assertTrue(snapshot_station.isExpanded())
        self.assertTrue(snapshot_station.child(0).isExpanded())
        self.assertTrue(snapshot_station.child(0).child(0).isExpanded())
        self.assertEqual(
            widget.parameters.horizontalHeader().sectionResizeMode(7),
            qtw.QHeaderView.ResizeMode.Stretch,
        )
        widget.parameters.selectRow(3)
        widget.parameters.copySelection()
        self.assertEqual(
            qtw.QApplication.clipboard().text(), "dmm_v1\tGate v1\tV\t\t\t\t\tdmm"
        )
        self.assertEqual(
            widget.parameters.copy_selection_action.shortcuts()[0].toString(), "Ctrl+C"
        )
        self.assertEqual(
            widget.parameters.copy_cell_action.shortcuts()[0].toString(), "Ctrl+Shift+C"
        )
        widget.parameters.setCurrentCell(3, 0)
        widget.parameters.copyCell()
        self.assertEqual(qtw.QApplication.clipboard().text(), "dmm_v1")

        widget.metadata.setCurrentItem(widget.metadata.topLevelItem(0))
        widget.metadata.copySelection()
        self.assertTrue(qtw.QApplication.clipboard().text().startswith("export_info\t"))
        widget.metadata.copyValue()
        self.assertTrue(qtw.QApplication.clipboard().text().startswith("xxx"))

        widget.setInfo({"Data Structure": {"Data points": 0}}, Dataset())
        self.assertEqual(
            widget.parameters.horizontalHeader().sectionResizeMode(7),
            qtw.QHeaderView.ResizeMode.Stretch,
        )

    def test_run_details_renders_precomputed_setpoint_summaries_without_db_io(self):
        class Param:
            def __init__(self, name, label, unit, axes=()):
                self.name = name
                self.label = label
                self.unit = unit
                self.depends_on_ = axes

        class Dataset:
            table_name = "results-1-1"
            running = False

            def get_parameters(self):
                return [
                    Param("dac_ch1", "Gate ch1", "V"),
                    Param("dac_ch2", "Gate ch2", "V"),
                    Param("dmm_v1", "Gate v1", "V", ("dac_ch1", "dac_ch2")),
                ]

            def get_parameter_data(self, name):
                raise AssertionError("Details pane should not load parameter data")

        widget = treeWidgets.moreInfo()
        with patch.object(
            treeWidgets,
            "sqlite_read_only_connection",
            side_effect=AssertionError("details widget opened SQLite"),
            create=True,
        ):
            widget.setInfo(
                {
                    "Data Structure": {
                        "Data points": 9,
                        "dac_ch1": {"unit": "V", "label": "Gate ch1"},
                        "dac_ch2": {"unit": "V", "label": "Gate ch2"},
                        "dmm_v1": {
                            "unit": "V",
                            "label": "Gate v1",
                            "axes": ["dac_ch1", "dac_ch2"],
                        },
                    },
                    "Snapshot": {
                        "station": {},
                        "parameters": {
                            "dac_ch1": {
                                "full_name": "dac_ch1",
                                "post_delay": 0.02,
                                "instrument_name": "dac",
                            },
                            "dac_ch2": {
                                "full_name": "dac_ch2",
                                "post_delay": 0.03,
                                "instrument_name": "dac",
                            },
                        },
                    },
                },
                Dataset(),
                run_metadata={
                    "result_table_name": "results-1-1",
                    "result_count": 9,
                },
                setpoint_summaries={
                    "dac_ch1": {"from": -1.0, "to": 1.0, "steps": 3},
                    "dac_ch2": {"from": -2.0, "to": 1.0, "steps": 3},
                },
            )

        self.assertEqual(widget.parameters.item(1, 0).text(), "dac_ch1")
        self.assertEqual(widget.parameters.item(1, 3).text(), "-1")
        self.assertEqual(widget.parameters.item(1, 4).text(), "1")
        self.assertEqual(widget.parameters.item(1, 5).text(), "3")
        self.assertEqual(widget.parameters.item(1, 6).text(), "0.02")
        self.assertEqual(widget.parameters.item(1, 7).text(), "dac")
        self.assertEqual(widget.parameters.item(2, 0).text(), "dac_ch2")
        self.assertEqual(widget.parameters.item(2, 3).text(), "-2")
        self.assertEqual(widget.parameters.item(2, 4).text(), "1")
        self.assertEqual(widget.parameters.item(2, 5).text(), "3")
        self.assertEqual(widget.parameters.item(2, 6).text(), "0.03")
        self.assertEqual(widget.parameters.item(2, 7).text(), "dac")
        self.assertEqual(widget.parameters.item(4, 0).text(), "dmm_v1")
        self.assertEqual(widget.parameters.item(4, 3).text(), "")
        self.assertEqual(widget.parameters.item(4, 5).text(), "")

    def test_preview_renderers_make_square_images(self):
        sparkline = render_sparkline_preview(
            np.array([0, 1, 2, 3], dtype=float),
            np.array([1, 4, 2, 3], dtype=float),
        )
        heatmap = render_heatmap_preview(
            np.array([0, 1, 0, 1], dtype=float),
            np.array([0, 0, 1, 1], dtype=float),
            np.array([1, 2, 3, 4], dtype=float),
        )

        self.assertEqual(sparkline.width(), PREVIEW_SIZE)
        self.assertEqual(sparkline.height(), PREVIEW_SIZE)
        self.assertEqual(heatmap.width(), PREVIEW_SIZE)
        self.assertEqual(heatmap.height(), PREVIEW_SIZE)

    def test_sparkline_preview_uses_subtle_non_white_background(self):
        sparkline = render_sparkline_preview(
            np.array([], dtype=float),
            np.array([], dtype=float),
            size=20,
        )

        background = QtGui.QColor(sparkline.pixel(0, 0))
        self.assertEqual(background, QtGui.QColor(PREVIEW_BACKGROUND_COLOR))
        self.assertNotEqual(background, QtGui.QColor("white"))

    def test_heatmap_preview_keeps_x_horizontal_and_y_vertical(self):
        heatmap = render_heatmap_preview(
            np.array([0, 1, 0, 1], dtype=float),
            np.array([0, 0, 1, 1], dtype=float),
            np.array([0, 255, 0, 0], dtype=float),
            size=20,
        )

        high = QtGui.QColor(heatmap.pixel(15, 15))
        above = QtGui.QColor(heatmap.pixel(15, 5))
        left = QtGui.QColor(heatmap.pixel(5, 15))

        self.assertGreater(high.green(), 200)
        self.assertGreater(high.red(), 200)
        self.assertLess(high.blue(), 80)
        self.assertLess(above.green(), 80)
        self.assertLess(left.green(), 80)

    def test_heatmap_preview_uses_full_setpoint_shape_for_partial_data(self):
        heatmap = render_heatmap_preview(
            np.array([0, 1], dtype=float),
            np.array([0, 0], dtype=float),
            np.array([1, 2], dtype=float),
            size=40,
            grid_shape=(2, 4),
        )

        measured = QtGui.QColor(heatmap.pixel(15, 30))
        empty_future_column = QtGui.QColor(heatmap.pixel(35, 30))
        acquired_row = QtGui.QColor(heatmap.pixel(15, 5))

        self.assertNotEqual(measured, QtGui.QColor(230, 230, 230))
        self.assertEqual(empty_future_column, QtGui.QColor(230, 230, 230))
        # One slow value gives no sweep direction, so no future rows are
        # reserved: the acquired row fills the height.
        self.assertEqual(acquired_row, measured)

    def test_heatmap_preview_does_not_allocate_oversized_grid_shape(self):
        old_max_cells = preview_module.MAX_PREVIEW_GRID_CELLS
        preview_module.MAX_PREVIEW_GRID_CELLS = 1
        try:
            heatmap = render_heatmap_preview(
                np.array([0, 1, 0, 1], dtype=float),
                np.array([0, 0, 1, 1], dtype=float),
                np.array([0, 255, 0, 0], dtype=float),
                size=20,
                grid_shape=(1000, 1000),
            )
        finally:
            preview_module.MAX_PREVIEW_GRID_CELLS = old_max_cells

        self.assertEqual(heatmap.width(), 20)
        self.assertEqual(heatmap.height(), 20)

    def test_heatmap_preview_downsamples_grid_by_averaging(self):
        grid = np.array(
            [
                [0.0, 0.0],
                [100.0, 100.0],
                [0.0, 0.0],
                [100.0, 100.0],
            ]
        )

        display_grid = preview_module._prepare_heatmap_display_grid(grid, size=2)

        np.testing.assert_allclose(display_grid, np.full((2, 2), 50.0))

    def test_heatmap_preview_never_fills_rendering_gaps(self):
        # Previews never invent values, however complete the rest of the grid.
        mostly_complete = np.arange(16, dtype=float).reshape(4, 4)
        mostly_complete[1, 1] = np.nan
        sparse = np.full((4, 4), np.nan)
        sparse[0, 0] = 1.0
        sparse[0, 1] = 2.0

        display = preview_module._prepare_heatmap_display_grid(
            mostly_complete,
            size=4,
        )
        sparse_display = preview_module._prepare_heatmap_display_grid(
            sparse,
            size=4,
        )

        expected = mostly_complete.copy()
        np.testing.assert_array_equal(display, expected)
        self.assertTrue(np.isnan(sparse_display[1:, :]).all())
        np.testing.assert_array_equal(sparse_display[0, :2], [1.0, 2.0])

    def test_generate_2d_preview_matches_full_plot_axis_defaults(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = os.path.join(temp_dir, "preview.db")
            conn = sqlite3.connect(database_path)
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "CREATE TABLE results (slow_y REAL, fast_x REAL, signal REAL)"
                )
                cursor.executemany(
                    "INSERT INTO results VALUES (?, ?, ?)",
                    [
                        (0.0, 0.0, 0.0),
                        (0.0, 1.0, 255.0),
                        (1.0, 0.0, 0.0),
                        (1.0, 1.0, 0.0),
                    ],
                )
                conn.commit()
            finally:
                cursor.close()
                conn.close()

            previews = generate_run_previews(
                database_path,
                {
                    "run_id": 8,
                    "result_table_name": "results",
                    "result_count": 4,
                    "measure_parameters": ["signal"],
                    "sweep_parameters": ["slow_y", "fast_x"],
                    "run_description": """
                {
                  "interdependencies_": {
                    "dependencies": {
                      "signal": ["slow_y", "fast_x"]
                    }
                  }
                }
                """,
                },
                size=20,
            )

        heatmap = previews[0]["image"]
        high = QtGui.QColor(heatmap.pixel(15, 15))
        left = QtGui.QColor(heatmap.pixel(5, 15))
        self.assertGreater(high.green(), 200)
        self.assertLess(left.green(), 80)

    def test_generate_2d_preview_uses_metadata_setpoint_shape_for_partial_run(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = os.path.join(temp_dir, "preview.db")
            conn = sqlite3.connect(database_path)
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "CREATE TABLE results (slow_y REAL, fast_x REAL, signal REAL)"
                )
                cursor.executemany(
                    "INSERT INTO results VALUES (?, ?, ?)",
                    [
                        (0.0, 0.0, 1.0),
                        (0.0, 1.0, 2.0),
                    ],
                )
                conn.commit()
            finally:
                cursor.close()
                conn.close()

            previews = generate_run_previews(
                database_path,
                {
                    "run_id": 8,
                    "result_table_name": "results",
                    "result_count": 2,
                    "setpoint_shape": [2, 4],
                    "measure_parameters": ["signal"],
                    "sweep_parameters": ["slow_y", "fast_x"],
                    "run_description": """
                {
                  "interdependencies_": {
                    "dependencies": {
                      "signal": ["slow_y", "fast_x"]
                    }
                  }
                }
                """,
                },
                size=40,
            )

        heatmap = previews[0]["image"]
        measured = QtGui.QColor(heatmap.pixel(15, 30))
        empty_future_column = QtGui.QColor(heatmap.pixel(35, 30))
        acquired_row = QtGui.QColor(heatmap.pixel(15, 5))

        self.assertNotEqual(measured, QtGui.QColor(230, 230, 230))
        self.assertEqual(empty_future_column, QtGui.QColor(230, 230, 230))
        # One slow value gives no sweep direction, so no future rows are
        # reserved: the acquired row fills the height.
        self.assertEqual(acquired_row, measured)

    def test_preview_tab_arranges_images_horizontally_with_tooltips(self):
        preview = PreviewTab(preview_size=150)
        self.assertLessEqual(preview.minimumHeight(), 50)
        preview._show_previews(
            [
                {
                    "parameter": "signal",
                    "axes": ["x"],
                    "title": "signal vs x",
                    "image": render_sparkline_preview(
                        np.array([0, 1], dtype=float),
                        np.array([1, 2], dtype=float),
                        size=150,
                    ),
                },
                {
                    "parameter": "image",
                    "axes": ["x", "y"],
                    "title": "image vs x and y",
                    "image": render_heatmap_preview(
                        np.array([0, 1, 0, 1], dtype=float),
                        np.array([0, 0, 1, 1], dtype=float),
                        np.array([1, 2, 3, 4], dtype=float),
                        size=150,
                    ),
                },
            ]
        )

        self.assertIsInstance(preview.content_layout, qtw.QHBoxLayout)
        cards = [
            preview.content_layout.itemAt(index).widget()
            for index in range(preview.content_layout.count())
            if preview.content_layout.itemAt(index).widget() is not None
        ]
        self.assertEqual(len(cards), 2)
        for card, title in zip(
            cards,
            ["<b>signal</b> vs<br><b>x</b>", "<b>image</b> vs<br><b>x</b><br><b>y</b>"],
            strict=False,
        ):
            labels = card.findChildren(qtw.QLabel)
            self.assertEqual(len(labels), 1)
            self.assertEqual(labels[0].toolTip(), title)
            self.assertEqual(labels[0].width(), 150)
            self.assertEqual(labels[0].height(), 150)
            self.assertIsInstance(labels[0], DraggablePreviewImageLabel)

    def test_preview_tab_images_carry_drag_metadata_for_current_run(self):
        preview = PreviewTab(preview_size=100)
        preview.current_guid = "run-guid"
        preview._show_previews(
            [
                {
                    "parameter": "signal",
                    "axes": ["x"],
                    "title": "signal vs x",
                    "image": render_sparkline_preview(
                        np.array([0, 1], dtype=float),
                        np.array([1, 2], dtype=float),
                        size=100,
                    ),
                },
            ]
        )

        image = preview.findChild(qtw.QLabel, "previewImage")

        self.assertIsInstance(image, DraggablePreviewImageLabel)
        self.assertEqual(image.guid, "run-guid")
        self.assertEqual(image.parameter, "signal")
        self.assertEqual(image.axes, ["x"])

    def test_preview_tab_requeues_cached_preview_when_run_metadata_changes(self):
        preview = PreviewTab(preview_size=100)
        preview.database_path = "previews.db"
        preview._start_next = lambda: None

        old_metadata = {
            "guid": "run-guid",
            "run_id": 7,
            "result_table_name": "results",
            "result_count": 1,
            "is_completed": False,
        }
        preview.run_metadata = {"run-guid": old_metadata}
        preview.current_guid = "run-guid"
        preview.metadata_signatures = {
            "run-guid": preview._metadata_signature(old_metadata)
        }
        preview.cache = {"run-guid": ["stale preview"]}
        preview.errors = {"run-guid": "stale error"}

        preview.add_runs(
            {
                7: {
                    **old_metadata,
                    "result_count": 100,
                    "is_completed": True,
                    "completed_timestamp": 123.0,
                },
            }
        )

        self.assertNotIn("run-guid", preview.cache)
        self.assertNotIn("run-guid", preview.errors)
        self.assertIn("run-guid", preview.queue)

    def test_preview_tab_cancels_and_requeues_active_preview_when_metadata_changes(
        self,
    ):
        preview = PreviewTab(preview_size=100)
        started_workers = []

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs(
            "previews.db",
            {
                7: {
                    "guid": "run-guid",
                    "result_table_name": "results",
                    "result_count": 1,
                },
            },
        )
        preview.set_current_run(type("Dataset", (), {"guid": "run-guid"})())
        old_worker = started_workers[0]

        preview.add_runs(
            {
                7: {
                    "guid": "run-guid",
                    "result_table_name": "results",
                    "result_count": 2,
                },
            }
        )
        preview.prioritize_runs(selected_run_ids=[7])

        self.assertTrue(old_worker.is_cancelled())
        self.assertEqual(
            preview.queue["run-guid"],
            preview_module.PREVIEW_SELECTED_THUMBNAIL_PRIORITY,
        )

        preview._worker_finished(preview.generation, "run-guid", [], None)

        self.assertEqual(len(started_workers), 2)
        self.assertFalse(started_workers[1].is_cancelled())

    def test_preview_signature_tracks_shape_but_not_storage_metadata(self):
        preview = PreviewTab(preview_size=100)
        metadata = {
            "result_table_name": "results",
            "result_count": 10,
            "run_description": '{"shapes": {"signal": [2, 5]}}',
            "measure_parameters": ["signal"],
            "sweep_parameters": ["x", "y"],
            "setpoint_shape": [2, 5],
            "point_shape": [2, 5],
            "storage_bytes": 100,
        }

        signature = preview._metadata_signature(metadata)

        self.assertEqual(
            signature,
            preview._metadata_signature({**metadata, "storage_bytes": 999}),
        )
        self.assertNotEqual(
            signature,
            preview._metadata_signature({**metadata, "setpoint_shape": [5, 2]}),
        )
        self.assertNotEqual(
            signature,
            preview._metadata_signature(
                {
                    **metadata,
                    "run_description": '{"shapes": {"signal": [5, 2]}}',
                }
            ),
        )

    def test_preview_tab_can_update_metadata_without_queueing_preview(self):
        preview = PreviewTab(preview_size=100)
        preview.database_path = "previews.db"
        preview._start_next = lambda: None

        old_metadata = {
            "guid": "run-guid",
            "run_id": 7,
            "result_table_name": "results",
            "result_count": 1,
        }
        preview.run_metadata = {"run-guid": old_metadata}
        preview.metadata_signatures = {
            "run-guid": preview._metadata_signature(old_metadata)
        }

        preview.add_runs(
            {
                7: {
                    **old_metadata,
                    "result_count": 100,
                },
            },
            queue_previews=False,
        )

        self.assertEqual(preview.queue, {})
        self.assertEqual(preview.run_metadata["run-guid"]["result_count"], 100)

    def test_preview_tab_does_not_eagerly_queue_every_run_on_database_load(self):
        preview = PreviewTab(preview_size=100)
        preview._start_next = lambda: None
        generation_changes = []
        preview.previewGenerationChanged.connect(
            lambda *args: generation_changes.append(args)
        )

        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1", "run_timestamp": 100.0},
                2: {"guid": "guid-2", "run_timestamp": 101.0},
            },
        )

        self.assertEqual(preview.queue, {})
        self.assertEqual(generation_changes, [])

    def test_preview_tab_shutdown_cancels_workers_without_waiting(self):
        preview = PreviewTab(preview_size=100)

        class Worker:
            cancelled = False

            def cancel(self):
                self.cancelled = True

        worker = Worker()
        preview._preview_controller.enqueue("queued-guid", PREVIEW_SELECTED_PRIORITY)
        seed_preview_job(preview, "active-guid", worker)

        preview.shutdown()

        self.assertTrue(preview._shutting_down)
        self.assertTrue(worker.cancelled)
        self.assertEqual(preview.queue, {})
        self.assertEqual(preview.active, set())

    def test_cancelled_preview_worker_ignores_deleted_signal_during_shutdown(self):
        worker = preview_module.PreviewWorker(
            1,
            "previews.db",
            "run-guid",
            {},
            100,
        )

        events = []

        class DeletedFinishedSignal:
            def emit(self, *args):
                events.append("finished-signal")
                raise RuntimeError(
                    "wrapped C/C++ object of type PreviewSignals has been deleted"
                )

        worker.signals = type(
            "DeletedSignals",
            (),
            {"finished": DeletedFinishedSignal()},
        )()

        def interrupt_preview(*args, **kwargs):
            events.append("preview-cancelled")
            worker.cancel()
            raise sqlite3.OperationalError("interrupted")

        with patch.object(
            preview_module,
            "generate_run_previews",
            side_effect=interrupt_preview,
        ):
            worker.run()

        self.assertTrue(worker.is_cancelled())
        self.assertEqual(events, ["preview-cancelled", "finished-signal"])

    def test_preview_worker_cancel_interrupts_its_active_sql_connection(self):
        worker = preview_module.PreviewWorker(
            1,
            "previews.db",
            "run-guid",
            {},
            100,
        )

        class Connection:
            interrupts = 0

            def interrupt(self):
                self.interrupts += 1

        connection = Connection()
        worker._set_connection(connection)
        worker.cancel()

        self.assertTrue(worker.is_cancelled())
        self.assertEqual(connection.interrupts, 1)

    def test_cancelled_preview_worker_interrupts_a_new_sql_connection(self):
        worker = preview_module.PreviewWorker(
            1,
            "previews.db",
            "run-guid",
            {},
            100,
        )
        worker.cancel()

        class Connection:
            interrupts = 0

            def interrupt(self):
                self.interrupts += 1

        connection = Connection()
        worker._set_connection(connection)

        self.assertEqual(connection.interrupts, 1)

    def test_deleting_preview_does_not_wait_for_python_worker(self):
        script = textwrap.dedent("""
            import threading
            import time

            from PyQt6 import QtCore, QtWidgets, sip

            from qplot.windows._widgets.preview import PreviewTab

            app = QtWidgets.QApplication([])
            started = threading.Event()

            class Worker(QtCore.QRunnable):
                def run(self):
                    started.set()
                    time.sleep(0.2)

            preview = PreviewTab(preview_size=100)
            worker = Worker()
            preview.thread_pool.start(worker)
            if not started.wait(2):
                raise RuntimeError("Preview worker did not start")

            sip.delete(preview)
            if not QtCore.QThreadPool.globalInstance().waitForDone(2000):
                raise RuntimeError("Preview worker did not finish")
            """)
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"

        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            check=False,
            env=env,
            text=True,
            timeout=30,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_preview_tab_marks_only_active_worker_as_generating(self):
        preview = PreviewTab(preview_size=100)
        preview._schedule_start_next = lambda: None
        generation_changes = []
        started_workers = []
        preview.previewGenerationChanged.connect(
            lambda *args: generation_changes.append(args)
        )

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1", "run_timestamp": 100.0},
                2: {"guid": "guid-2", "run_timestamp": 101.0},
            },
        )
        preview.set_current_run(type("Dataset", (), {"guid": "guid-2"})())

        self.assertEqual(generation_changes, [("guid-2", True)])
        self.assertEqual(started_workers[0].guid, "guid-2")

        preview._start_next = lambda: None
        preview._worker_finished(preview.generation, "guid-2", [], None)

        self.assertIn(("guid-2", False), generation_changes)

    def test_preview_tab_runs_one_selected_and_one_visible_worker(self):
        preview = PreviewTab(preview_size=100)
        started_workers = []

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1"},
                2: {"guid": "guid-2"},
                3: {"guid": "guid-3"},
            },
        )

        preview.prioritize_runs(
            selected_run_ids=[2],
            visible_run_ids=[1, 2, 3],
        )

        self.assertEqual(
            [worker.guid for worker in started_workers],
            ["guid-2", "guid-1"],
        )
        self.assertEqual(
            preview.queue, {"guid-3": preview_module.PREVIEW_VISIBLE_PRIORITY}
        )

        preview._start_next()

        self.assertEqual(len(started_workers), 2)

        preview._worker_finished(preview.generation, "guid-2", [], None)

        self.assertEqual(
            [worker.guid for worker in started_workers],
            ["guid-2", "guid-1", "guid-2"],
        )
        self.assertEqual(started_workers[-1].preview_size, 100)

        preview._worker_finished(preview.generation, "guid-1", [], None)

        self.assertEqual(
            [worker.guid for worker in started_workers],
            ["guid-2", "guid-1", "guid-2", "guid-3"],
        )

    def test_visible_thumbnail_and_selected_preview_use_separate_sizes(self):
        preview = PreviewTab(preview_size=200)
        started_workers = []

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs("previews.db", {1: {"guid": "guid-1"}})
        preview.prioritize_runs(visible_run_ids=[1])
        thumbnail_worker = started_workers[-1]
        self.assertEqual(
            thumbnail_worker.preview_size, preview_module.PREVIEW_THUMBNAIL_SIZE
        )

        preview._worker_finished(preview.generation, "guid-1", [], None)
        self.assertIn("guid-1", preview.thumbnail_cache)
        self.assertNotIn("guid-1", preview.cache)

        preview.set_current_run(type("Dataset", (), {"guid": "guid-1"})())
        self.assertEqual(started_workers[-1].preview_size, 200)

    def test_preview_resize_regeneration_uses_selected_then_viewport_order_once(self):
        preview = PreviewTab(preview_size=200)
        started_workers = []

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1"},
                2: {"guid": "guid-2"},
                3: {"guid": "guid-3"},
            },
        )
        preview.set_current_run(type("Dataset", (), {"guid": "guid-2"})())
        old_worker = started_workers.pop()

        preview.set_preview_size(300)
        preview.prioritize_runs(
            selected_run_ids=[2, 2],
            visible_run_ids=[2, 1, 1, 3],
        )

        self.assertTrue(old_worker.is_cancelled())
        self.assertEqual(
            [worker.guid for worker in started_workers],
            ["guid-2", "guid-1"],
        )
        self.assertEqual(
            preview.queue, {"guid-3": preview_module.PREVIEW_VISIBLE_PRIORITY}
        )

    def test_same_preview_size_keeps_workers_and_cache(self):
        preview = PreviewTab(preview_size=200)
        preview.cache = {"guid": ["preview"]}
        preview._preview_controller.enqueue("queued", PREVIEW_SELECTED_PRIORITY)
        generation = preview.generation

        preview.set_preview_size(200)

        self.assertEqual(preview.cache, {"guid": ["preview"]})
        self.assertEqual(preview.queue, {"queued": PREVIEW_SELECTED_PRIORITY})
        self.assertEqual(preview.generation, generation)

    def test_rapid_preview_resizes_reject_late_old_size_result(self):
        preview = PreviewTab(preview_size=200)
        preview._schedule_start_next = lambda: None
        started_workers = []

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs("previews.db", {1: {"guid": "guid-1"}})
        preview.set_current_run(type("Dataset", (), {"guid": "guid-1"})())
        old_generation = preview.generation

        preview.set_preview_size(300)
        preview.set_preview_size(400)
        preview._start_next()
        final_generation = preview.generation
        final_worker = started_workers[-1]

        preview._worker_finished(old_generation, "guid-1", ["old"], None)
        self.assertNotIn("guid-1", preview.cache)

        preview.current_guid = None
        preview._worker_finished(final_generation, "guid-1", ["final"], None)
        self.assertEqual(final_worker.preview_size, 400)
        self.assertEqual(preview.cache["guid-1"], ["final"])

    def test_selected_preview_starts_while_visible_preview_is_active(self):
        preview = PreviewTab(preview_size=100)
        started_workers = []

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1"},
                2: {"guid": "guid-2"},
                3: {"guid": "guid-3"},
            },
        )
        preview.prioritize_runs(visible_run_ids=[1, 2])

        self.assertEqual(
            [worker.guid for worker in started_workers],
            ["guid-1", "guid-2"],
        )

        preview.prioritize_runs(
            selected_run_ids=[3],
            visible_run_ids=[1, 2],
        )

        cancelled_workers = [
            worker for worker in started_workers if worker.is_cancelled()
        ]
        self.assertEqual(len(cancelled_workers), 1)
        preview._worker_finished(
            preview.generation,
            cancelled_workers[0].guid,
            [],
            None,
        )
        self.assertEqual(
            started_workers[-1].guid,
            "guid-3",
        )

    def test_plotted_preview_request_survives_viewport_reprioritisation(self):
        preview = PreviewTab(preview_size=100)
        started_workers = []

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1"},
                2: {"guid": "guid-2"},
            },
        )
        preview.prioritize_runs(selected_run_ids=[2])

        preview.request_guids(["guid-1"])
        preview.prioritize_runs(selected_run_ids=[2], visible_run_ids=[2])

        self.assertEqual(started_workers[-1].guid, "guid-1")
        self.assertEqual(
            preview._active_priorities[(preview.generation, "guid-1")],
            preview_module.PREVIEW_PLOTTED_PRIORITY,
        )
        self.assertIn("guid-1", preview._explicit_guids)

        preview._worker_finished(preview.generation, "guid-2", [], None)

        self.assertEqual(
            [worker.guid for worker in started_workers],
            ["guid-2", "guid-1", "guid-2"],
        )

        preview._worker_finished(preview.generation, "guid-1", [], None)

        self.assertNotIn("guid-1", preview._explicit_guids)

    def test_obsolete_visible_preview_is_cancelled_before_next_visible_run(self):
        preview = PreviewTab(preview_size=100)
        started_workers = []
        ready = []
        preview.previewsReady.connect(lambda *args: ready.append(args))

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1"},
                2: {"guid": "guid-2"},
            },
        )
        preview.prioritize_runs(visible_run_ids=[2])
        obsolete_worker = started_workers[0]

        preview.prioritize_runs(visible_run_ids=[1])

        self.assertTrue(obsolete_worker.is_cancelled())
        self.assertEqual(
            [worker.guid for worker in started_workers],
            ["guid-2", "guid-1"],
        )

        preview._worker_finished(preview.generation, "guid-2", [], None)

        self.assertEqual(
            [worker.guid for worker in started_workers], ["guid-2", "guid-1"]
        )
        self.assertNotIn("guid-2", preview.cache)
        self.assertEqual(ready, [])

    def test_moving_selection_releases_interactive_slot_after_cancellation(self):
        preview = PreviewTab(preview_size=100)
        started_workers = []

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1"},
                2: {"guid": "guid-2"},
                3: {"guid": "guid-3"},
            },
        )
        preview.prioritize_runs(
            selected_run_ids=[3],
            visible_run_ids=[2, 3],
        )
        old_selected_worker = started_workers[0]

        preview.prioritize_runs(
            selected_run_ids=[1],
            visible_run_ids=[2, 3],
        )

        self.assertTrue(old_selected_worker.is_cancelled())
        self.assertEqual(len(started_workers), 2)

        preview._worker_finished(preview.generation, "guid-3", [], None)

        self.assertEqual(
            [worker.guid for worker in started_workers],
            ["guid-3", "guid-2", "guid-1"],
        )

    def test_stale_preview_callback_keeps_current_generation_active(self):
        preview = PreviewTab(preview_size=100)
        preview._schedule_start_next = lambda: None
        generation_changes = []
        started_workers = []
        preview.previewGenerationChanged.connect(
            lambda *args: generation_changes.append(args)
        )

        class ThreadPool:
            def start(self, worker):
                started_workers.append(worker)

        preview.thread_pool = ThreadPool()
        runs = {1: {"guid": "shared-guid", "run_timestamp": 100.0}}

        preview.set_database_runs("old.db", runs)
        preview.set_current_run(type("Dataset", (), {"guid": "shared-guid"})())
        stale_generation = preview.generation

        preview.set_database_runs("current.db", runs)
        preview.set_current_run(type("Dataset", (), {"guid": "shared-guid"})())
        current_generation = preview.generation

        preview._worker_finished(stale_generation, "shared-guid", [], None)

        self.assertEqual(len(started_workers), 2)
        self.assertEqual(
            preview.active,
            {(current_generation, "shared-guid")},
        )
        self.assertEqual(
            generation_changes,
            [("shared-guid", True), ("shared-guid", True)],
        )

        preview._start_next = lambda: None
        preview._worker_finished(current_generation, "shared-guid", [], None)

        self.assertEqual(preview.active, set())
        self.assertEqual(generation_changes[-1], ("shared-guid", False))

    def test_preview_tab_queues_only_selected_and_visible_runs_by_priority(self):
        preview = PreviewTab(preview_size=100)
        preview._start_next = lambda: None
        preview.set_database_runs(
            "previews.db",
            {
                1: {"guid": "guid-1", "run_timestamp": 100.0},
                2: {"guid": "guid-2", "run_timestamp": 101.0},
                3: {"guid": "guid-3", "run_timestamp": 102.0},
            },
        )

        preview.prioritize_runs(
            selected_run_ids=[2],
            visible_run_ids=[1, 2],
        )

        self.assertEqual(
            preview.queue["guid-2"],
            preview_module.PREVIEW_SELECTED_THUMBNAIL_PRIORITY,
        )
        self.assertEqual(
            preview.queue["guid-1"],
            preview_module.PREVIEW_VISIBLE_PRIORITY,
        )
        self.assertNotIn("guid-3", preview.queue)

        preview.prioritize_runs(visible_run_ids=[3])

        self.assertNotIn("guid-1", preview.queue)
        self.assertNotIn("guid-2", preview.queue)
        self.assertEqual(
            preview.queue["guid-3"],
            preview_module.PREVIEW_VISIBLE_PRIORITY,
        )

    def test_preview_tab_retries_a_transient_error_when_run_is_reselected(self):
        preview = PreviewTab(preview_size=100)
        preview.database_path = "previews.db"
        preview.run_metadata = {"run-guid": {"guid": "run-guid"}}
        preview.errors = {"run-guid": "database was temporarily locked"}
        preview._start_next = lambda: None

        preview.set_current_run(type("Dataset", (), {"guid": "run-guid"})())

        self.assertNotIn("run-guid", preview.errors)
        self.assertEqual(
            preview.queue["run-guid"],
            preview_module.PREVIEW_SELECTED_THUMBNAIL_PRIORITY,
        )

    def test_preview_cache_evicts_least_recently_used_noncurrent_entry(self):
        preview = PreviewTab(preview_size=100)
        old_max_entries = preview_module.PREVIEW_CACHE_MAX_ENTRIES
        preview_module.PREVIEW_CACHE_MAX_ENTRIES = 2
        image = QtGui.QImage(2, 2, QtGui.QImage.Format.Format_ARGB32)
        payload = [{"image": image}]
        try:
            preview._store_cached("guid-1", payload)
            preview._store_cached("guid-2", payload)
            preview._cached_previews("guid-1")
            preview._store_cached("guid-3", payload)
        finally:
            preview_module.PREVIEW_CACHE_MAX_ENTRIES = old_max_entries

        self.assertEqual(list(preview.cache), ["guid-1", "guid-3"])
        self.assertEqual(preview.cache_bytes, image.sizeInBytes() * 2)

    def test_preview_sampling_uses_record_ids_even_when_setpoints_shadow_sql_names(self):
        conn = sqlite3.connect(":memory:")
        try:
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, RowID REAL, qplot_preview_row_number REAL)")
            cursor.executemany(
                "INSERT INTO results (RowID, qplot_preview_row_number) VALUES (?, ?)",
                [(3, 30), (1, 10), (2, 20)],
            )
            columns = ["RowID", "qplot_preview_row_number"]
            for options in ({}, {"sampling": "stratified"}, {"eligible_columns": columns}):
                with self.subTest(options=options):
                    x, y = preview_module._select_arrays(
                        cursor, "results", columns, {}, max_rows=2, **options,
                    )
                    self.assertEqual(x.tolist(), [3, 2])
                    self.assertEqual(y.tolist(), [30, 20])
        finally:
            conn.close()

    def test_preview_sampling_is_limited_without_result_count(self):
        old_max_preview_rows = preview_module.MAX_PREVIEW_ROWS
        preview_module.MAX_PREVIEW_ROWS = 3
        conn = sqlite3.connect(":memory:")
        try:
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, x REAL, signal REAL)")
            cursor.executemany(
                "INSERT INTO results (x, signal) VALUES (?, ?)",
                [(float(index), float(index * 10)) for index in range(10)],
            )

            x, signal = preview_module._select_arrays(
                cursor,
                "results",
                ["x", "signal"],
                {},
            )

            self.assertLessEqual(x.size, 3)
            self.assertEqual(x.tolist(), [0.0, 4.0, 8.0])
            self.assertEqual(signal.tolist(), [0.0, 40.0, 80.0])
        finally:
            conn.close()
            preview_module.MAX_PREVIEW_ROWS = old_max_preview_rows

    def test_1d_preview_samples_only_rows_for_selected_measurement(self):
        old_max_preview_rows = preview_module.MAX_PREVIEW_ROWS
        preview_module.MAX_PREVIEW_ROWS = 3
        conn = sqlite3.connect(":memory:")
        try:
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, x REAL, signal REAL, other REAL)")
            values = []
            for index in range(6):
                values.extend(
                    [
                        (float(index), None, float(index + 100)),
                        (float(index), float(index * 10), None),
                    ]
                )
            cursor.executemany("INSERT INTO results (x, signal, other) VALUES (?, ?, ?)", values)

            with patch.object(
                preview_module,
                "render_sparkline_preview",
                side_effect=lambda x, y, size: (x, y),
            ):
                preview = preview_module._preview_1d(
                    cursor,
                    "results",
                    {"result_count": len(values)},
                    "signal",
                    "x",
                    size=100,
                )

            x, signal = preview["image"]
            self.assertEqual(x.tolist(), [0.0, 2.0, 4.0])
            self.assertEqual(signal.tolist(), [0.0, 20.0, 40.0])
            self.assertTrue(np.isfinite(signal).all())
        finally:
            conn.close()
            preview_module.MAX_PREVIEW_ROWS = old_max_preview_rows

    def test_2d_preview_reads_complete_modest_known_grid(self):
        old_max_preview_rows = preview_module.MAX_PREVIEW_ROWS
        old_max_grid_cells = preview_module.MAX_PREVIEW_GRID_CELLS
        preview_module.MAX_PREVIEW_ROWS = 3
        preview_module.MAX_PREVIEW_GRID_CELLS = 4
        conn = sqlite3.connect(":memory:")
        try:
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE results (id INTEGER PRIMARY KEY, x REAL, y REAL, signal REAL)")
            cursor.executemany(
                "INSERT INTO results (x, y, signal) VALUES (?, ?, ?)",
                [
                    (0.0, 0.0, 1.0),
                    (1.0, 0.0, 2.0),
                    (0.0, 1.0, 3.0),
                    (1.0, 1.0, 4.0),
                ],
            )

            x, y, signal = preview_module._select_arrays(
                cursor,
                "results",
                ["x", "y", "signal"],
                {"result_count": 4},
                max_rows=preview_module._preview_2d_row_limit((2, 2)),
                sampling="stratified",
            )

            self.assertEqual(x.size, 4)
            self.assertEqual(y.size, 4)
            self.assertEqual(signal.size, 4)
        finally:
            conn.close()
            preview_module.MAX_PREVIEW_ROWS = old_max_preview_rows
            preview_module.MAX_PREVIEW_GRID_CELLS = old_max_grid_cells

    def test_large_known_grid_preview_uses_spatial_means_independent_of_row_order(self):
        old_max_preview_rows = preview_module.MAX_PREVIEW_ROWS
        old_max_grid_cells = preview_module.MAX_PREVIEW_GRID_CELLS
        preview_module.MAX_PREVIEW_ROWS = 16
        preview_module.MAX_PREVIEW_GRID_CELLS = 4
        conn = sqlite3.connect(":memory:")
        try:
            cursor = conn.cursor()
            values = [
                (float(row), float(column), float(column % 2))
                for row in range(4)
                for column in range(40)
            ]
            metadata = {
                "result_count": len(values),
                "setpoint_shape": [4, 40],
                "measure_parameters": ["signal"],
                "sweep_parameters": ["slow_y", "fast_x"],
            }
            grids = []
            with patch.object(
                preview_module,
                "render_heatmap_grid_preview",
                side_effect=lambda grid, size: np.array(grid, copy=True),
            ):
                for table_name, table_values in (
                    ("forward_results", values),
                    ("reverse_results", list(reversed(values))),
                ):
                    cursor.execute(
                        f"CREATE TABLE {table_name} "
                        "(slow_y REAL, fast_x REAL, signal REAL)"
                    )
                    cursor.executemany(
                        f"INSERT INTO {table_name} VALUES (?, ?, ?)",
                        table_values,
                    )
                    preview = preview_module._preview_2d(
                        cursor,
                        table_name,
                        metadata,
                        "signal",
                        ["slow_y", "fast_x"],
                        size=4,
                    )
                    grids.append(preview["image"])
        finally:
            conn.close()
            preview_module.MAX_PREVIEW_ROWS = old_max_preview_rows
            preview_module.MAX_PREVIEW_GRID_CELLS = old_max_grid_cells

        for grid in grids:
            self.assertEqual(grid.shape, (4, 4))
            np.testing.assert_allclose(grid, np.full((4, 4), 0.5))
        np.testing.assert_array_equal(grids[0], grids[1])

    def test_large_partial_preview_preserves_unmeasured_grid_area(self):
        old_max_preview_rows = preview_module.MAX_PREVIEW_ROWS
        old_max_grid_cells = preview_module.MAX_PREVIEW_GRID_CELLS
        preview_module.MAX_PREVIEW_ROWS = 16
        preview_module.MAX_PREVIEW_GRID_CELLS = 4
        conn = sqlite3.connect(":memory:")
        try:
            cursor = conn.cursor()
            cursor.execute(
                "CREATE TABLE results "
                "(id INTEGER PRIMARY KEY, slow_y REAL, fast_x REAL, signal REAL)"
            )
            # Two of four planned slow rows, swept upwards.
            values = [
                (float(row), float(column), float(column % 2))
                for row in range(2)
                for column in range(40)
            ]
            cursor.executemany(
                "INSERT INTO results (slow_y, fast_x, signal) VALUES (?, ?, ?)",
                values,
            )
            metadata = {
                "result_count": len(values),
                "setpoint_shape": [4, 40],
                "measure_parameters": ["signal"],
                "sweep_parameters": ["slow_y", "fast_x"],
            }
            with patch.object(
                preview_module,
                "render_heatmap_grid_preview",
                side_effect=lambda grid, size: np.array(grid, copy=True),
            ):
                preview = preview_module._preview_2d(
                    cursor,
                    "results",
                    metadata,
                    "signal",
                    ["slow_y", "fast_x"],
                    size=4,
                )
        finally:
            conn.close()
            preview_module.MAX_PREVIEW_ROWS = old_max_preview_rows
            preview_module.MAX_PREVIEW_GRID_CELLS = old_max_grid_cells

        grid = preview["image"]
        self.assertEqual(grid.shape, (4, 4))
        np.testing.assert_allclose(grid[:2], np.full((2, 4), 0.5))
        self.assertTrue(np.isnan(grid[2:]).all())

    def test_large_preview_without_shape_uses_spatial_means(self):
        old_max_preview_rows = preview_module.MAX_PREVIEW_ROWS
        old_max_grid_cells = preview_module.MAX_PREVIEW_GRID_CELLS
        preview_module.MAX_PREVIEW_ROWS = 16
        preview_module.MAX_PREVIEW_GRID_CELLS = 4
        conn = sqlite3.connect(":memory:")
        try:
            cursor = conn.cursor()
            values = [
                (float(row), float(column), float(column % 2))
                for row in range(4)
                for column in range(40)
            ]
            metadata = {
                "result_count": len(values),
                "measure_parameters": ["signal"],
                "sweep_parameters": ["slow_y", "fast_x"],
            }
            grids = []
            with patch.object(
                preview_module,
                "render_heatmap_grid_preview",
                side_effect=lambda grid, size: np.array(grid, copy=True),
            ):
                for table_name, table_values in (
                    ("forward_results", values),
                    ("reverse_results", list(reversed(values))),
                ):
                    cursor.execute(
                        f"CREATE TABLE {table_name} "
                        "(slow_y REAL, fast_x REAL, signal REAL)"
                    )
                    cursor.executemany(
                        f"INSERT INTO {table_name} VALUES (?, ?, ?)",
                        table_values,
                    )
                    preview = preview_module._preview_2d(
                        cursor,
                        table_name,
                        metadata,
                        "signal",
                        ["slow_y", "fast_x"],
                        size=4,
                    )
                    grids.append(preview["image"])
        finally:
            conn.close()
            preview_module.MAX_PREVIEW_ROWS = old_max_preview_rows
            preview_module.MAX_PREVIEW_GRID_CELLS = old_max_grid_cells

        for grid in grids:
            self.assertEqual(grid.shape, (4, 4))
            np.testing.assert_allclose(grid, np.full((4, 4), 0.5))
        np.testing.assert_array_equal(grids[0], grids[1])

    def test_large_preview_falls_back_to_streaming_spatial_means(self):
        old_max_preview_rows = preview_module.MAX_PREVIEW_ROWS
        old_max_grid_cells = preview_module.MAX_PREVIEW_GRID_CELLS
        preview_module.MAX_PREVIEW_ROWS = 16
        preview_module.MAX_PREVIEW_GRID_CELLS = 4
        conn = sqlite3.connect(":memory:")
        try:
            cursor = conn.cursor()
            values = [
                (float(row), float(column), float(column % 2))
                for row in range(4)
                for column in range(40)
            ]
            metadata = {
                "result_count": len(values),
                "setpoint_shape": [4, 40],
                "measure_parameters": ["signal"],
                "sweep_parameters": ["slow_y", "fast_x"],
            }
            grids = []
            with (
                patch.object(
                    preview_module,
                    "_spatial_mean_preview_grid",
                    side_effect=sqlite3.OperationalError("unsupported"),
                ),
                patch.object(preview_module, "log_exception") as logged,
                patch.object(
                    preview_module,
                    "render_heatmap_grid_preview",
                    side_effect=lambda grid, size: np.array(grid, copy=True),
                ),
            ):
                for table_name, table_values in (
                    ("forward_results", values),
                    ("reverse_results", list(reversed(values))),
                ):
                    cursor.execute(
                        f"CREATE TABLE {table_name} "
                        "(slow_y REAL, fast_x REAL, signal REAL)"
                    )
                    cursor.executemany(
                        f"INSERT INTO {table_name} VALUES (?, ?, ?)",
                        table_values,
                    )
                    preview = preview_module._preview_2d(
                        cursor,
                        table_name,
                        metadata,
                        "signal",
                        ["slow_y", "fast_x"],
                        size=4,
                    )
                    grids.append(preview["image"])
        finally:
            conn.close()
            preview_module.MAX_PREVIEW_ROWS = old_max_preview_rows
            preview_module.MAX_PREVIEW_GRID_CELLS = old_max_grid_cells

        self.assertEqual(logged.call_count, 2)
        for grid in grids:
            self.assertEqual(grid.shape, (4, 4))
            np.testing.assert_allclose(grid, np.full((4, 4), 0.5))
        np.testing.assert_array_equal(grids[0], grids[1])

    def test_sampled_2d_preview_bins_to_avoid_sparse_grid_artifacts(self):
        old_samples_per_cell = preview_module.PREVIEW_SAMPLES_PER_CELL
        preview_module.PREVIEW_SAMPLES_PER_CELL = 4
        try:
            _, y_centres, grid = preview_module._binned_preview_grid(
                np.arange(20, dtype=float),
                np.zeros(20, dtype=float),
                np.arange(20, dtype=float),
                size=20,
                grid_shape=(20, 20),
            )
        finally:
            preview_module.PREVIEW_SAMPLES_PER_CELL = old_samples_per_cell

        self.assertLessEqual(grid.size, 5)
        # The single slow value keeps one exact row rather than an empty bin.
        np.testing.assert_array_equal(y_centres, [0.0])
        self.assertTrue(np.isfinite(grid).all())

    def test_double_clicking_preview_requests_matching_parameter_plot(self):
        preview = PreviewTab(preview_size=100)
        requested = []
        preview.plotRequested.connect(requested.append)
        preview._show_previews(
            [
                {
                    "parameter": "dmm_v2",
                    "title": "dmm_v2 vs dac_ch1 and dac_ch2",
                    "image": render_heatmap_preview(
                        np.array([0, 1, 0, 1], dtype=float),
                        np.array([0, 0, 1, 1], dtype=float),
                        np.array([1, 2, 3, 4], dtype=float),
                        size=100,
                    ),
                },
            ]
        )

        image = preview.findChild(qtw.QLabel, "previewImage")
        event = QtGui.QMouseEvent(
            QtCore.QEvent.Type.MouseButtonDblClick,
            QtCore.QPointF(10, 10),
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )
        qtw.QApplication.sendEvent(image, event)

        self.assertEqual(requested, ["dmm_v2"])

    def test_preview_is_accessible_and_keyboard_activatable(self):
        preview = PreviewTab(preview_size=100)
        requested = []
        preview.plotRequested.connect(requested.append)
        preview._show_previews(
            [
                {
                    "parameter": "signal",
                    "title": "signal vs x",
                    "image": render_sparkline_preview(
                        np.array([0, 1], dtype=float),
                        np.array([1, 2], dtype=float),
                        size=100,
                    ),
                }
            ]
        )

        image = preview.findChild(qtw.QLabel, "previewImage")
        self.assertEqual(image.focusPolicy(), QtCore.Qt.FocusPolicy.StrongFocus)
        self.assertEqual(image.accessibleName(), "Plot preview: signal vs x")
        self.assertIn("Enter to plot", image.accessibleDescription())
        self.assertIn("Space toggles selection", image.accessibleDescription())
        self.assertIn("Shift+F10", image.accessibleDescription())

        QtTest.QTest.keyClick(image, QtCore.Qt.Key.Key_Return)
        self.assertEqual(requested, ["signal"])
        self.assertTrue(image.property(PREVIEW_SELECTED_PROPERTY))
        QtTest.QTest.keyClick(image, QtCore.Qt.Key.Key_Space)
        self.assertEqual(requested, ["signal"])
        self.assertFalse(image.property(PREVIEW_SELECTED_PROPERTY))
        QtTest.QTest.keyClick(image, QtCore.Qt.Key.Key_Space)
        self.assertTrue(image.property(PREVIEW_SELECTED_PROPERTY))

    def test_preview_keyboard_menu_keys_open_plot_export_and_stats_actions(self):
        original_exec_descriptor = qtw.QMenu.__dict__["exec"]
        captured_action_texts = []
        preview = PreviewTab(preview_size=100)
        image = None

        def capture_menu(menu, *_args, **_kwargs):
            captured_action_texts.append(
                [action.text().replace("&", "") for action in menu.actions()]
            )

        try:
            preview._show_previews(
                [
                    {
                        "parameter": "signal",
                        "title": "signal vs x",
                        "image": render_sparkline_preview(
                            np.array([0, 1], dtype=float),
                            np.array([1, 2], dtype=float),
                            size=100,
                        ),
                    }
                ]
            )
            image = preview.findChild(qtw.QLabel, "previewImage")

            with patch.object(qtw.QMenu, "exec", capture_menu):
                QtTest.QTest.keyClick(
                    image,
                    QtCore.Qt.Key.Key_Menu,
                )
                QtTest.QTest.keyClick(
                    image,
                    QtCore.Qt.Key.Key_F10,
                    QtCore.Qt.KeyboardModifier.ShiftModifier,
                )
            self.assertIs(qtw.QMenu.__dict__["exec"], original_exec_descriptor)
        finally:
            if image is not None:
                # On macOS QtTest leaves the synthetic modifier globally
                # pressed, changing selection behaviour in later table tests.
                QtTest.QTest.keyRelease(image, QtCore.Qt.Key.Key_Shift)

        self.assertEqual(
            captured_action_texts,
            [
                ["Plot", "Export this measurement as CSV…", "Measurement statistics…"],
                ["Plot", "Export this measurement as CSV…", "Measurement statistics…"],
            ],
        )

    def test_right_clicking_preview_can_request_export(self):
        original_exec_descriptor = qtw.QMenu.__dict__["exec"]
        captured_actions = []
        preview = PreviewTab(preview_size=100)
        requested = []
        preview.exportRequested.connect(requested.append)

        def capture_menu(menu, *_args, **_kwargs):
            captured_actions.extend(menu.actions())

        try:
            preview._show_previews(
                [
                    {
                        "parameter": "signal",
                        "title": "signal vs x",
                        "image": render_sparkline_preview(
                            np.array([0, 1], dtype=float),
                            np.array([1, 2], dtype=float),
                            size=100,
                        ),
                    },
                ]
            )

            image = preview.findChild(qtw.QLabel, "previewImage")
            event = QtGui.QContextMenuEvent(
                QtGui.QContextMenuEvent.Reason.Mouse,
                QtCore.QPoint(10, 10),
                QtCore.QPoint(10, 10),
            )
            with patch.object(qtw.QMenu, "exec", capture_menu):
                qtw.QApplication.sendEvent(image, event)
            self.assertIs(qtw.QMenu.__dict__["exec"], original_exec_descriptor)

            export_action = next(
                action
                for action in captured_actions
                if action.text().replace("&", "") == "Export this measurement as CSV…"
            )
            export_action.trigger()

            self.assertEqual(requested, ["signal"])
        finally:
            self.assertIs(qtw.QMenu.__dict__["exec"], original_exec_descriptor)

    def test_clicking_preview_marks_it_selected(self):
        preview = PreviewTab(preview_size=80)
        preview._show_previews(
            [
                {
                    "parameter": "signal",
                    "title": "signal vs x",
                    "image": render_sparkline_preview(
                        np.array([0, 1], dtype=float),
                        np.array([1, 2], dtype=float),
                        size=80,
                    ),
                },
                {
                    "parameter": "image",
                    "title": "image vs x and y",
                    "image": render_heatmap_preview(
                        np.array([0, 1, 0, 1], dtype=float),
                        np.array([0, 0, 1, 1], dtype=float),
                        np.array([1, 2, 3, 4], dtype=float),
                        size=80,
                    ),
                },
            ]
        )

        images = preview.findChildren(qtw.QLabel, "previewImage")
        first_press = QtGui.QMouseEvent(
            QtCore.QEvent.Type.MouseButtonPress,
            QtCore.QPointF(10, 10),
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )
        second_press = QtGui.QMouseEvent(
            QtCore.QEvent.Type.MouseButtonPress,
            QtCore.QPointF(10, 10),
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.MouseButton.LeftButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
        )

        qtw.QApplication.sendEvent(images[0], first_press)
        self.assertTrue(images[0].property(PREVIEW_SELECTED_PROPERTY))
        self.assertFalse(images[1].property(PREVIEW_SELECTED_PROPERTY))

        qtw.QApplication.sendEvent(images[1], second_press)
        self.assertFalse(images[0].property(PREVIEW_SELECTED_PROPERTY))
        self.assertTrue(images[1].property(PREVIEW_SELECTED_PROPERTY))

    def test_generate_run_previews_reads_1d_and_2d_sql_data(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = os.path.join(temp_dir, "previews.db")
            conn = sqlite3.connect(database_path)
            try:
                cursor = conn.cursor()
                cursor.execute("""
                  CREATE TABLE results (
                      id INTEGER PRIMARY KEY,
                      x REAL,
                      y REAL,
                      signal_1d REAL,
                      signal_2d REAL
                  )
                """)
                cursor.executemany(
                    "INSERT INTO results (x, y, signal_1d, signal_2d) VALUES (?, ?, ?, ?)",
                    [
                        (0.0, 0.0, 1.0, 1.0),
                        (1.0, 0.0, 2.0, 2.0),
                        (0.0, 1.0, 3.0, 3.0),
                        (1.0, 1.0, 4.0, 4.0),
                    ],
                )
                conn.commit()
            finally:
                cursor.close()
                conn.close()

            previews = generate_run_previews(
                database_path,
                {
                    "run_id": 7,
                    "result_table_name": "results",
                    "result_count": 4,
                    "measure_parameters": ["signal_1d", "signal_2d"],
                    "sweep_parameters": ["x", "y"],
                    "run_description": """
                {
                  "interdependencies_": {
                    "dependencies": {
                      "signal_1d": ["x"],
                      "signal_2d": ["x", "y"]
                    }
                  }
                }
                """,
                },
            )

        self.assertEqual(
            [preview["title"] for preview in previews],
            [
                "signal_1d vs x",
                "signal_2d vs x and y",
            ],
        )
        self.assertEqual(
            [preview["parameter"] for preview in previews],
            [
                "signal_1d",
                "signal_2d",
            ],
        )
        self.assertEqual(
            [preview["axes"] for preview in previews],
            [
                ["x"],
                ["x", "y"],
            ],
        )
        self.assertTrue(
            all(preview["image"].width() == PREVIEW_SIZE for preview in previews)
        )

    def test_generate_run_previews_rejects_three_dimensional_measurement(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = os.path.join(temp_dir, "previews.db")
            conn = sqlite3.connect(database_path)
            try:
                conn.execute(
                    "CREATE TABLE results (x REAL, y REAL, z REAL, signal REAL)"
                )
                conn.execute("INSERT INTO results VALUES (0, 0, 0, 1)")
                conn.commit()
            finally:
                conn.close()

            previews = generate_run_previews(
                database_path,
                {
                    "result_table_name": "results",
                    "result_count": 1,
                    "run_description": """
                {
                  "interdependencies_": {
                    "dependencies": {"signal": ["x", "y", "z"]}
                  }
                }
                """,
                },
            )

        self.assertEqual(len(previews), 1)
        self.assertTrue(previews[0]["unsupported"])
        self.assertEqual(previews[0]["dimension_count"], 3)
        self.assertNotIn("image", previews[0])


if __name__ == "__main__":
    unittest.main()
