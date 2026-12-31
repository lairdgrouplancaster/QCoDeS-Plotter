import json
import unittest
from types import SimpleNamespace

import pytest
from PyQt6 import QtCore
from PyQt6 import QtWidgets as qtw

from qplot.windows import _plot_actions
from qplot.windows import main as main_window
from qplot.windows._axis_edit_session import AxisEditSession
from qplot.windows._dataset_handle import DatasetKey, TraceKey
from qplot.windows._dragdrop import (
    RUN_PREVIEW_MIME,
    make_run_preview_mime,
    make_run_previews_mime,
    preview_drop_is_compatible,
    run_preview_payload_from_mime,
    run_preview_payloads_from_mime,
)
from qplot.windows._mixed_plots import MixedPlotMixin
from qplot.windows._plot_actions import PlotActionsMixin
from qplot.windows._plot_host import PlotHost
from qplot.windows._plotWin import plotWidget
from tests.support.windows.run_actions import RunActionHost


class _PlotActionHarness(RunActionHost):
    shutdown_started = False
    _defer_trusted_plot_action = main_window.MainWindow._defer_trusted_plot_action


def test_multiple_preview_payload_preserves_sources_pending_axes_and_order():
    previews = [{"guid": "first", "parameter": "a", "axes": ["x"]},
                {"guid": "second", "parameter": "b", "axes_pending": True, "database_path": "other.db"}]
    mime = make_run_previews_mime([*previews, previews[0]])
    decoded = run_preview_payloads_from_mime(mime)
    assert len(decoded) == 2
    assert decoded[0] == previews[0]
    assert decoded[1] == {**previews[1], "axes": []}
    assert run_preview_payload_from_mime(mime) is None


@pytest.mark.parametrize("payload", [[], None, {"previews": []}, {"previews": [None]},
                                      {"previews": [{"guid": "run", "parameter": "a"}, {}]}])
def test_malformed_preview_group_is_not_partly_accepted(payload):
    mime = QtCore.QMimeData()
    mime.setData(RUN_PREVIEW_MIME, json.dumps(payload).encode())
    assert run_preview_payloads_from_mime(mime) is None


def test_group_drop_dispatches_one_ordered_batch():
    requests = []
    target = SimpleNamespace(
        operation_kind="plot1d", param=SimpleNamespace(depends_on_=("x",)),
        previewTracesDropRequested=SimpleNamespace(emit=lambda *args: requests.append(args)),
    )
    target.accepts_preview_trace_drop = lambda payload: plotWidget.accepts_preview_trace_drop(target, payload)
    previews = [{"guid": "one", "parameter": "a", "axes": ["x"]},
                {"guid": "two", "parameter": "b", "axes_pending": True}]
    mime = make_run_previews_mime(previews)
    event = SimpleNamespace(type=lambda: QtCore.QEvent.Type.Drop, mimeData=lambda: mime)
    event.setDropAction = lambda action: setattr(event, "action", action)
    event.accept = lambda: setattr(event, "accepted", True)
    assert plotWidget._handle_preview_drag_drop(target, event)
    assert event.accepted
    assert requests == [(target, run_preview_payloads_from_mime(mime))]


class _GroupDropHost(RunActionHost, PlotActionsMixin):
    shutdown_started = False

    def __init__(self, add, defer=None):
        self.add_dropped_preview_to_plot = add
        self.defer = defer

    def _current_dataset_key(self, guid):
        return DatasetKey("database.db", guid)

    def _defer_trusted_plot_action(self, key, resume, *, target_window):
        return self.defer is not None and self.defer(key, resume)


@pytest.mark.parametrize("keep", [None, False, True])
def test_group_add_waits_for_metadata_without_hitting_pending_request_limit(keep):
    pending, added, loaded = [], [], set()
    target = MixedPlotMixin()
    dialog = SimpleNamespace(axis_edits=AxisEditSession(target))
    if keep is not None:
        target.bind_appearance_dialog(dialog)

    def defer(key, resume):
        if key in loaded:
            return False
        pending.append((key, resume))
        return True

    harness = _GroupDropHost(lambda win, key, name: added.append((win, key.guid, name)), defer)
    previews = [{"guid": f"run-{index}", "parameter": "signal"} for index in range(20)]
    harness.add_dropped_previews_to_plot(target, previews)
    assert len(pending) == 1
    if keep is not None:
        dialog.axis_edits.begin_finish(keep=keep)
        dialog.axis_edits = None
    while pending:
        assert len(pending) == 1
        key, resume = pending.pop()
        loaded.add(key)
        resume()
    if keep is False:
        assert len(loaded) == 1
        assert not added
    else:
        assert added == [(target, f"run-{index}", "signal") for index in range(20)]


@pytest.mark.parametrize("cancel", [False, True])
def test_group_add_follows_promoted_window_and_stops_after_source_switch(cancel):
    original, replacement = MixedPlotMixin(), MixedPlotMixin()
    added = []

    def add(target, key, name):
        added.append((target, name))
        if target is original:
            original.hand_over_drops(replacement)
            if cancel:
                harness.plot_launches.cancel()

    harness = _GroupDropHost(add)
    harness.add_dropped_previews_to_plot(original, [
        {"guid": "run", "parameter": "volume"}, {"guid": "run", "parameter": "line"},
    ])
    assert added == [(original, "volume")] + ([] if cancel else [(replacement, "line")])


@pytest.mark.parametrize(("during", "heatmap"), [
    ("group", False), ("trace", False), ("parameter", False), ("source", False), ("approval", False),
    ("heatmap", True), ("source", True), ("approval", True),
])
@pytest.mark.parametrize("stop", ["close", "shutdown", "switch", "cancel", "keep"])
def test_group_add_rechecks_before_attaching_to_the_target(monkeypatch, during, heatmap, stop):
    class Target(MixedPlotMixin):
        is_closed = False
        operation_kind = "plot1d"
        option_boxes = ()
        label = "target"
        param = SimpleNamespace(depends_on_=("x",))

        def add_heatmap(self, source, *, axis_plan):
            added.append(source)
            return True

        def _has_trace_window(self, source):
            return False

        def add_preview_trace(self, source, plan):
            added.append(source)
            return True

    def interrupt(stage):
        if stage != during:
            return
        interruptions.append(stage)
        if stop == "switch":
            host.plot_launches.cancel()
        elif stop in ("cancel", "keep"):
            dialog.axis_edits.begin_finish(keep=stop == "keep")
            dialog.axis_edits = None
        elif stop == "close":
            target.is_closed = True
        else:
            host.shutdown_started = True

    class Host(RunActionHost, PlotActionsMixin):
        shutdown_started = False

        def show_status(self, message, timeout=5000):
            assert message == "Added source to target."

        def _defer_trusted_plot_action(self, key, resume, *, target_window):
            interrupt(next(lookups))
            return False

        def _parameter_from_key(self, key, name):
            interrupt("parameter")
            axes = ("x", "y") if heatmap else ("x",)
            return SimpleNamespace(name=name, depends_on=", ".join(axes), depends_on_=axes)

        def _plot_window_for_param(self, key, param, **kwargs):
            interrupt("source")
            return SimpleNamespace(visible=False, label="source", close=lambda: closed.append(param.name))

    def approve(target, source):
        interrupt("approval")
        return object()

    target, host = Target(), Host()
    dialog = SimpleNamespace(axis_edits=AxisEditSession(target))
    target.bind_appearance_dialog(dialog)
    lookups = iter(("group", "trace", "heatmap"))
    added, interruptions, closed = [], [], []
    monkeypatch.setattr(_plot_actions, "approved_drop_axes", approve)
    host.add_dropped_previews_to_plot(target, [
        {"database_path": "absent.db", "guid": "run", "parameter": "line"},
    ])
    assert interruptions == [during]
    if stop == "keep":
        assert [source.label for source in added] == ["source"]
    else:
        assert not added
    assert closed == (["line"] if stop == "keep" or during in ("source", "approval") else [])


@pytest.mark.parametrize("heatmap", [False, True])
@pytest.mark.parametrize("destroy", ["target", "source", "all"])
def test_axis_approval_outlives_plot(qapplication, monkeypatch, heatmap, destroy):
    class Target(MixedPlotMixin, QtCore.QObject):
        operation_kind = "plot1d"
        param = SimpleNamespace(depends_on_=("x",))
        option_boxes = ()

        def _has_trace_window(self, source):
            return False

        def add_heatmap(self, source, *, axis_plan):
            pytest.fail("Attached retired heatmap")

        def add_preview_trace(self, source, plan):
            pytest.fail("Attached retired line")

    class Host(RunActionHost, PlotActionsMixin):
        shutdown_started = False

        def _defer_trusted_plot_action(self, key, resume, *, target_window):
            return False

        def _plot_window_for_param(self, key, param, **kwargs):
            return source

    def approve(target, hidden):
        if destroy == "all":
            host.plot_launches.cancel()
        victim = target if destroy == "target" else hidden
        victim.destroyed.connect(lambda: destroyed.append(True))
        victim.deleteLater()
        qtw.QApplication.sendPostedEvents(victim, QtCore.QEvent.Type.DeferredDelete)
        return object()

    monkeypatch.setattr(_plot_actions, "approved_drop_axes", approve)
    target, host = Target(), Host()
    source = qtw.QWidget()
    source.visible = False
    destroyed = []
    axes = ("x", "y") if heatmap else ("x",)
    param = SimpleNamespace(name="signal", depends_on=", ".join(axes), depends_on_=axes)
    key = DatasetKey("absent.db", "run")
    assert not host.add_trace_to_plot(target, key, param.name, param=param, axes_from_drop=True)
    assert destroyed == [True]


class RunPreviewDragDropTestCase(unittest.TestCase):
    def test_pending_preview_drop_dispatches_without_rendered_axes(self):
        requests = []
        target = type("Target", (), {
            "operation_kind": "plot1d",
            "param": type("Param", (), {"depends_on_": ("gate",)})(),
            "accepts_preview_trace_drop": plotWidget.accepts_preview_trace_drop,
            "previewTraceDropRequested": type("Signal", (), {
                "emit": lambda _self, *args: requests.append(args),
            })(),
        })()
        event = type("DropEvent", (), {
            "type": lambda _self: QtCore.QEvent.Type.Drop,
            "mimeData": lambda _self: make_run_preview_mime(
                "source-guid", "signal", axes_pending=True,
            ),
            "setDropAction": lambda self, action: setattr(self, "action", action),
            "accept": lambda self: setattr(self, "accepted", True),
        })()

        self.assertTrue(plotWidget._handle_preview_drag_drop(target, event))
        self.assertTrue(event.accepted)
        self.assertEqual(event.action, QtCore.Qt.DropAction.CopyAction)
        self.assertEqual(requests, [(target, "source-guid", "signal")])

    def test_pending_drop_checks_loaded_parameter_before_creating_source_plot(self):
        messages = []
        source_key = DatasetKey("database.db", "source-guid")
        incompatible = type("Param", (), {
            "depends_on": "bias", "depends_on_": ("bias",),
        })()
        target = type("Target", (MixedPlotMixin,), {
            "operation_kind": "plot1d",
            "option_boxes": [],
            "param": type("Param", (), {"depends_on_": ("gate",)})(),
        })()

        def unexpected_source_plot(*_args):
            self.fail("An incompatible drop must not create a source plot")

        harness = type("Harness", (_PlotActionHarness,), {
            "_parameter_from_key": lambda _self, key, parameter: incompatible,
            "_plot_window_for_param": unexpected_source_plot,
            "show_status": lambda _self, *args: messages.append(args),
        })()
        self.assertFalse(main_window.MainWindow.add_trace_to_plot(
            harness, target, source_key, "signal",
        ))
        self.assertEqual(messages, [(
            "Cannot add signal; the plot axes do not match.", 5000,
        )])

    def test_preview_drop_target_keeps_pyqtgraph_view_out_of_drag_delivery(self):
        class DropState:
            def __init__(self):
                self.accept_drops = None

            def setAcceptDrops(self, value):
                self.accept_drops = value

            def installEventFilter(self, _filter):
                raise AssertionError("The graphics view must not be filtered")

        viewport = DropState()
        widget = DropState()
        widget.viewport = lambda: viewport
        target = type(
            "Target",
            (),
            {
                "widget": widget,
                "setAcceptDrops": lambda self, value: setattr(
                    self, "accept_drops", value
                ),
            },
        )()

        plotWidget._install_preview_drop_target(target)

        self.assertTrue(target.accept_drops)
        self.assertFalse(widget.accept_drops)
        self.assertFalse(viewport.accept_drops)

    def test_run_preview_drag_payload_round_trips_and_checks_axes(self):
        payload = run_preview_payload_from_mime(
            make_run_preview_mime("run-guid", "signal", ["x"])
            )

        self.assertEqual(payload, {
            "guid": "run-guid",
            "parameter": "signal",
            "axes": ["x"],
            })
        self.assertTrue(preview_drop_is_compatible(("x",), payload))
        self.assertTrue(preview_drop_is_compatible(("y",), payload))
        self.assertTrue(preview_drop_is_compatible(("x", "y"), payload))
        self.assertIsNone(run_preview_payload_from_mime(QtCore.QMimeData()))

        heatmap_payload = run_preview_payload_from_mime(
            make_run_preview_mime(
                "heatmap-guid",
                "conductance",
                ["gate", "bias"],
                )
            )
        self.assertTrue(
            preview_drop_is_compatible(("gate", "bias"), heatmap_payload)
            )
        self.assertTrue(
            preview_drop_is_compatible(("bias", "gate"), heatmap_payload)
            )
        self.assertTrue(
            preview_drop_is_compatible(("gate", "field"), heatmap_payload)
            )

    def test_heatmap_drop_target_accepts_different_axes_in_either_order(self):
        target = type(
            "Target",
            (),
            {
                "operation_kind": "plot2d",
                "param": type(
                    "Param",
                    (),
                    {"depends_on_": ("gate", "bias")},
                    )(),
            },
        )()

        same_order = {"axes": ["gate", "bias"]}
        reversed_order = {"axes": ["bias", "gate"]}
        mismatched = {"axes": ["gate", "field"]}

        self.assertTrue(plotWidget.accepts_preview_trace_drop(target, same_order))
        self.assertTrue(
            plotWidget.accepts_preview_trace_drop(target, reversed_order)
            )
        self.assertTrue(plotWidget.accepts_preview_trace_drop(target, mismatched))

    def test_wrong_dimension_preview_drop_shows_reason_on_target_plot(self):
        messages = []
        target = type(
            "Target",
            (),
            {
                "operation_kind": "plot1d",
                "param": type(
                    "Param",
                    (),
                    {"depends_on_": ("gate",)},
                    )(),
                "accepts_preview_trace_drop": (
                    plotWidget.accepts_preview_trace_drop
                ),
                "_preview_drop_rejection_message": (
                    plotWidget._preview_drop_rejection_message
                ),
                "show_status": lambda _self, message, timeout: messages.append(
                    (message, timeout)
                ),
            },
        )()

        class DropEvent:
            def __init__(self):
                self.ignored = False

            def type(self):
                return QtCore.QEvent.Type.Drop

            def mimeData(self):
                return make_run_preview_mime("source-guid", "signal", ["gate", "bias", "field", "time"])

            def ignore(self):
                self.ignored = True

        event = DropEvent()

        self.assertTrue(plotWidget._handle_preview_drag_drop(target, event))
        self.assertTrue(event.ignored)
        self.assertEqual(messages, [(
            "Cannot add signal; plots support 1D, 2D or 3D measurements.",
            5000,
        )])

    def test_preview_drop_feedback_is_mirrored_to_target_plot(self):
        main_messages = []
        plot_messages = []

        class StatusLabel:
            def show_message(self, message):
                main_messages.append(message)

        class Target(MixedPlotMixin):
            def show_status(self, message, timeout):
                plot_messages.append((message, timeout))

        class Host(PlotActionsMixin):
            status_label = StatusLabel()
            show_status = main_window.MainWindow.show_status

            def add_trace_to_plot(self, *args, **kwargs):
                self.show_status("Drop rejected", 5000)
                raise RuntimeError("interrupted")

        harness = Host()
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            harness.add_dropped_preview_to_plot(Target(), "run", "line")
        harness.show_status("Done")
        self.assertEqual(main_messages, ["Drop rejected", "Done"])
        self.assertEqual(plot_messages, [("Drop rejected", 5000)])

    def test_add_trace_to_plot_uses_existing_add_path(self):
        class Param:
            def __init__(self, name, depends_on):
                self.name = name
                self.depends_on = depends_on
                self.depends_on_ = (depends_on,)

        class Dataset:
            def __init__(self, guid):
                self.guid = guid
                self.running = False

        class Combo:
            def __init__(self, items):
                self.items = items
                self.index = None

            def findText(self, text):
                try:
                    return self.items.index(text)
                except ValueError:
                    return -1

            def setCurrentIndex(self, index):
                self.index = index

        class Box:
            def __init__(self, items):
                self.option_box = Combo(items)

            def isEnabled(self):
                return True

        class Window(PlotHost):

            def __init__(self, guid, param, label):
                self.ds = Dataset(guid)
                self._dataset_key = DatasetKey("database.db", guid)
                self._trace_key = (self._dataset_key, param.name)
                self.param = param
                self.label = label
                self.visible = True
                self.closed = False

            def close(self):
                self.closed = True

        class Harness(_PlotActionHarness):
            _plot_window_for_param = main_window.MainWindow._plot_window_for_param
            add_trace_to_plot = main_window.MainWindow.add_trace_to_plot

            def __init__(self):
                self.status_messages = []
                self.errors = []

            def show_status(self, message, timeout=5000):
                self.status_messages.append((message, timeout))

            def show_error(self, title, message, details=None):
                self.errors.append((title, message, details))

            def get_1d_wins(self, win):
                pass

        source_param = Param("signal", "x")
        target_param = Param("target", "x")
        source = Window("source-guid", source_param, "ID:1 signal")
        target = Window("target-guid", target_param, "ID:2 target")
        target.option_boxes = [Box([source.label])]

        harness = Harness()
        harness.windows = [target, source]

        added = harness.add_trace_to_plot(
            target,
            source._dataset_key,
            "signal",
            param=source_param
            )

        self.assertTrue(added)
        self.assertEqual(target.option_boxes[0].option_box.index, 0)
        self.assertFalse(source.closed)
        self.assertEqual(harness.status_messages, [])

    def test_add_trace_selects_exact_same_label_source_and_keeps_it_open(self):
        class Param:
            name = "signal"
            depends_on = "x"
            depends_on_ = ("x",)

        class Box:
            def __init__(self, items):
                self.option_box = qtw.QComboBox()
                for label, trace_key in items:
                    self.option_box.addItem(label, trace_key)

            def isEnabled(self):
                return True

        class Window:
            def __init__(self, database_path):
                self._dataset_key = DatasetKey(database_path, "shared-guid")
                self._trace_key = TraceKey(self._dataset_key, Param.name)
                self.param = Param()
                self.label = "ID:1 signal"
                self.visible = True
                self.closed = False

            def close(self):
                self.closed = True

        class Harness(_PlotActionHarness):
            _plot_window_for_param = main_window.MainWindow._plot_window_for_param
            add_trace_to_plot = main_window.MainWindow.add_trace_to_plot

            def show_status(self, *_args):
                pass

            def show_error(self, *_args):
                self.errors.append(_args)

            def get_1d_wins(self, _win):
                pass

        first = Window("database-a.db")
        second = Window("database-b.db")
        target = type(
            "Target",
            (PlotHost,),
            {
                "param": Param(),
                "label": "ID:2 target",
                "option_boxes": [
                    Box([
                        (first.label, first._trace_key),
                        (second.label, second._trace_key),
                    ])
                ],
            },
        )()
        harness = Harness()
        harness.errors = []
        harness.windows = [target, first, second]

        added = harness.add_trace_to_plot(
            target,
            second._dataset_key,
            Param.name,
            param=second.param,
        )

        self.assertTrue(added)
        self.assertEqual(target.option_boxes[0].option_box.currentIndex(), 1)
        self.assertEqual(
            target.option_boxes[0].option_box.currentData(),
            second._trace_key,
        )
        self.assertFalse(second.closed)
        self.assertEqual(harness.errors, [])

    def test_add_trace_closes_temporary_hidden_source(self):
        class Param:
            name = "signal"
            depends_on = "x"
            depends_on_ = ("x",)

        class Combo:
            def __init__(self, trace_key):
                self.trace_key = trace_key
                self.index = None

            def count(self):
                return 1

            def itemData(self, _index):
                return self.trace_key

            def findText(self, _text):
                return -1

            def setCurrentIndex(self, index):
                self.index = index

        class Box:
            def __init__(self, trace_key):
                self.option_box = Combo(trace_key)

            def isEnabled(self):
                return True

        source_key = DatasetKey("database.db", "source-guid")
        source = type(
            "Source",
            (),
            {
                "_dataset_key": source_key,
                "_trace_key": (source_key, Param.name),
                "param": Param(),
                "label": "ID:1 signal",
                "visible": False,
                "closed": False,
                "close": lambda self: setattr(self, "closed", True),
            },
        )()
        target = type(
            "Target",
            (PlotHost,),
            {
                "param": Param(),
                "label": "ID:2 target",
                "option_boxes": [Box(source._trace_key)],
            },
        )()
        harness = type(
            "Harness",
            (_PlotActionHarness,),
            {
                "add_trace_to_plot": main_window.MainWindow.add_trace_to_plot,
                "_plot_window_for_param": lambda *_args: source,
                "get_1d_wins": lambda *_args: None,
                "show_status": lambda *_args: None,
                "show_error": lambda *_args: None,
                "windows": [target, source],
            },
        )()

        added = harness.add_trace_to_plot(
            target,
            source_key,
            Param.name,
            param=source.param,
        )

        self.assertTrue(added)
        self.assertTrue(source.closed)

    def test_add_trace_dispatches_2d_source_to_heatmap_layer_path(self):
        class Param:
            def __init__(self, name, unit):
                self.name = name
                self.depends_on = "gate, bias"
                self.depends_on_ = ("gate", "bias")
                self.unit = unit

        source_key = DatasetKey("database.db", "source-guid")
        source_param = Param("conductance_b", "S")
        source_display_param = type("DisplayParam", (), {"unit": "A/V"})()
        source = type(
            "Source",
            (),
            {
                "_dataset_key": source_key,
                "_trace_key": TraceKey(source_key, source_param.name),
                "param": source_param,
                "display_param": source_display_param,
                "axis_options": {"x": "bias", "y": "gate"},
                "param_dict": {
                    "gate": type("Gate", (), {"unit": "V"})(),
                    "bias": type("Bias", (), {"unit": "V"})(),
                },
                "label": "ID:2 conductance_b",
                "visible": False,
                "closed": False,
                "close": lambda self: setattr(self, "closed", True),
            },
        )()

        target_key = DatasetKey("database.db", "target-guid")
        target_param = Param("conductance_a", "A")
        target_display_param = type("DisplayParam", (), {"unit": "A/V"})()
        added_sources = []
        target = type(
            "Target",
            (PlotHost,),
            {
                "operation_kind": "plot2d",
                "_trace_key": TraceKey(target_key, target_param.name),
                "param": target_param,
                "display_param": target_display_param,
                "axis_options": {"x": "bias", "y": "gate"},
                "param_dict": {
                    "gate": type("Gate", (), {"unit": "V"})(),
                    "bias": type("Bias", (), {"unit": "V"})(),
                },
                "label": "ID:1 conductance_a",
                "heatmaps": {},
                "add_heatmap": lambda self, window: (
                    added_sources.append(window) or True
                    ),
            },
        )()

        class Harness(_PlotActionHarness):
            add_trace_to_plot = main_window.MainWindow.add_trace_to_plot
            add_heatmap_to_plot = main_window.MainWindow.add_heatmap_to_plot

            def _plot_window_for_param(self, *_args, **_kwargs):
                return source

            def show_status(self, *_args):
                pass

            def show_error(self, *_args):
                self.errors.append(_args)

        harness = Harness()
        harness.errors = []

        added = harness.add_trace_to_plot(
            target,
            source_key,
            source_param.name,
            param=source_param,
        )

        self.assertTrue(added)
        self.assertEqual(added_sources, [source])
        self.assertTrue(source.closed)
        self.assertEqual(harness.errors, [])

        # A pending image cannot bypass the shared-colour-scale unit check.
        # Show both units so a normal-looking drop has an actionable reason.
        source_display_param.unit = "uS"
        target_display_param.unit = "a.u."
        source.closed = False
        added_sources.clear()
        messages = []
        harness.show_status = lambda *args: messages.append(args)
        self.assertFalse(harness.add_trace_to_plot(
            target, source_key, source_param.name, param=source_param,
        ))
        self.assertEqual(added_sources, [])
        self.assertTrue(source.closed)
        self.assertIn("source: uS; target: a.u.", messages[-1][0])
