"""Known complexity patterns in src/qplot may fall but never grow."""

import json
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

from scripts.check_architecture_ratchet import (
    analyse_source,
    analyse_test_source,
    collect,
    main,
    new_ownership_sites,
    new_private_accesses,
)

pytestmark = pytest.mark.pure

WINDOW = "src/qplot/windows/window.py"


def counts(source, path=WINDOW):
    return dict(analyse_source(textwrap.dedent(source), path).counts)


def metric(source, name, path=WINDOW):
    return counts(source, path).get(name, 0)


def write_module(root, path, source):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(textwrap.dedent(source), encoding="utf-8")


def write_baseline(root, data):
    path = root / "scripts/architecture_baseline.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def read_baseline(root):
    return json.loads(
        (root / "scripts/architecture_baseline.json").read_text(encoding="utf-8")
    )


def run(root, *args):
    return main(["--root", str(root), *args])


@pytest.mark.parametrize(
    "source,owner",
    [
        ("self._metadata_by_guid.clear()", "_trusted_derived_qt"),
        ("self._selected_detail_attempt = None", "_trusted_derived_qt"),
        ("state.get('_selected_detail_publication')", "_trusted_derived_qt"),
        ("self._restoring_selected_run_publication", "_database_actions"),
        ("self._axis_range_states.clear()", "_plot_axis_scaling"),
        ("self._axis_range_revisions[axis] = 0", "_plot_axis_scaling"),
        ("self._axis_scale_custom_auto_axes.add(axis)", "_plot_axis_scaling"),
        ("self._paused_axis_links", "_plot_axis_scaling"),
        ("self._initial_refresh_rate = 10", "_plotWin"),
        ("self._cuts.clear()", "plot3d"),
        ("self._active_volume_cut = cut", "plot3d"),
        ("state.get('_qplot_refresh_state')", "_refresh_interval"),
        ("self._plot_item_order = ()", "_mixed_plots"),
        ("class OtherMixin: _plot_item_order = ()", "_mixed_plots"),
        ("class Host: _plot_refresh_controller: object = None", "_plot_refresh"),
        ("self._colorbar_colormap_name = 'plasma'", "_plot2d_colorbar"),
        ("self._colorbar_manual_levels = None", "_colour_limits"),
        ("self.__dict__.get('_colorbar_manual_levels')", "_colour_limits"),
        ("self._trace_controls.clear()", "_plot1d_traces"),
        ("state.get('_heatmap_renderer_viewboxes')", "_plot2d_layers"),
        ("self.__dict__['_plot_publication_owner']", "_plot_refresh"),
        ("self._drop_successor = None", "_mixed_plots"),
        ("self._source_lifetime = replacement", "_plot_host"),
        ("self._pending_overlays.clear()", "_plot_lifetime"),
        ("self._source_consumers.clear()", "_plot_lifetime"),
        ("vars(self)['_plot_retirement_timer']", "_plot_lifetime"),
        ("self._plot_refresh_controller", "_plot_refresh"),
    ],
)
def test_shared_mixin_receiver_cannot_bypass_ownership(source, owner):
    violation, = analyse_source(source, WINDOW).layering
    assert violation.endswith(f" belongs to qplot.windows.{owner}")
    assert not analyse_source(source, f"src/qplot/windows/{owner}.py").layering


def test_repository_matches_its_baseline():
    assert run(Path(__file__).resolve().parents[2]) == 0


@pytest.mark.parametrize(
    "name,source,expected",
    [
        ("self-dict-get", "self.__dict__.get('_a')\nother.__dict__.get('a')", 1),
        (
            "self-getattr-default",
            "getattr(self, '_a', None)\ngetattr(self, 'a', 0)\n"
            "getattr(self, 'a')\ngetattr(self, name, None)",
            2,
        ),
        ("self-hasattr", "hasattr(self, '_a')\nhasattr(self, name)", 1),
        (
            "foreign-private-access",
            "other._a\nself.owner._b = 1\ngetattr(other, '_c', None)\n"
            "setattr(item, '_d', 1)\nhasattr(other, '_e')\n"
            "self._own\ncls._own\nother.public\nother.__dict__",
            5,
        ),
        (
            "explicit-class-dispatch",
            "PlotMixin.refresh(self)\npkg.BaseMixin._helper(self, 1)\n"
            "PlotMixin.refresh(other)\nhelper.refresh(self)",
            2,
        ),
        (
            "manual-signal-blocking",
            "box.blockSignals(True)\nbox.blockSignals(False)\nbox.blockSignals(x)",
            1,
        ),
        (
            "raw-sqlite-uri",
            "a = f'file:{path}?mode=ro'\nb = 'file:x?mode=rw&cache=private'\n"
            "c = 'mode=memory'",
            2,
        ),
    ],
)
def test_each_metric_is_detected(name, source, expected):
    assert metric(source, name) == expected


@pytest.mark.parametrize("source,kind", [
    ("vars(self).get('_mode')", "self-dict-get"),
    ("builtins.vars(self).get('_mode', None)", "self-dict-get"),
    ("builtins.getattr(self, '_mode', None)", "self-getattr-default"),
    ("builtins.hasattr(self, '_mode')", "self-hasattr"),
    ("builtins.getattr(other, '_mode')", "foreign-private-access"),
])
def test_equivalent_builtin_access_cannot_bypass_the_guard(source, kind):
    assert counts(source) == {kind: 1}
    assert len(new_private_accesses(WINDOW, source, source.replace("_mode", "_other"))) == 1


def test_builtin_checks_leave_unrelated_apis_and_required_public_attributes_alone():
    source = """
        settings.vars(self).get('mode')
        vars(other).get('mode')
        vars().get('mode')
        settings.getattr(self, 'mode', None)
        settings.hasattr(self, 'mode')
        builtins.getattr(self, 'mode')
        builtins.hasattr(other, 'mode')
    """
    assert not counts(source)


def test_private_access_excludes_imported_modules_and_namedtuple_api():
    source = """
        import os
        import sys as system
        from collections import abc
        from PyQt6 import QtCore
        os._exit(0)
        system._getframe()
        abc._private
        QtCore._internal
        point._replace(x=1)
        point._asdict()
        point._fields
        Point._make(values)
        Point._field_defaults
        super()._helper()
        super().method()._value
    """
    assert metric(source, "foreign-private-access") == 1  # Only the last line.


def test_project_classes_imported_from_qplot_are_not_module_receivers():
    source = """
        from qplot.windows.main import MainWindow
        from .worker import helpers
        MainWindow._shutdown()
        helpers._quiet()
    """
    assert metric(source, "foreign-private-access") == 1


def test_class_dispatch_excludes_super_constructors_and_third_party_classes():
    source = """
        from PyQt6 import QtCore, QtWidgets as qtw
        from qplot.windows._plot_actions import PlotActionsMixin
        super().refresh(self)
        super(Window, self).refresh()
        QtCore.QTimer(self)
        qtw.QFileDialog.getOpenFileName(self, "Open")
        PlotActionsMixin._cancel(self)
    """
    found = counts(source)
    assert found.get("explicit-class-dispatch") == 1
    # The dispatched private callee is not counted a second time.
    assert "foreign-private-access" not in found


@pytest.mark.parametrize("choice", [
    "local = _Dialog",
    "local = _Dialog if enabled else plotWidget",
    "base = plotWidget\nlocal = base",
    "local: type = _Dialog",
])
def test_dispatch_follows_local_classes_and_conditional_aliases(choice):
    source = (
        "class _Dialog: pass\nclass plotWidget: pass\n"
        f"{choice}\nlocal.render(self, 1)\n"
        "def nested(): local.render(self)\n"
        "def shadow(local): local.render(self)\n"
        "local = instance\nlocal.render(self)\n"
    )
    assert metric(source, "explicit-class-dispatch") == 2


def test_dispatch_uses_declared_imports_not_capitalisation_or_module_names(tmp_path):
    write_module(tmp_path, "src/qplot/windows/base.py", """
        class plotWidget: pass
        class _Dialog: pass
    """)
    write_module(tmp_path, WINDOW, """
        from .base import plotWidget as view, _Dialog
        from . import base as shared
        from PyQt6 import QtWidgets as qtw
        from elsewhere import plotWidget
        def run(self):
            view.apply(self)
            _Dialog.sync(self)
            shared.plotWidget.apply(self)
            owner = view if condition else shared._Dialog
            owner.sync(self)
            self.normal(self)
            run_list = window.RunList
            run_list.installEventFilter(self)
            shared.create(self)
            shared.plotWidget(self)
            qtw.QMessageBox.warning(self, 'title', 'message')
            plotWidget.apply(self)
    """)
    write_baseline(tmp_path, {})
    report = collect(tmp_path)
    assert report.counts[WINDOW]["explicit-class-dispatch"] == 4
    assert run(tmp_path, "--update") == 1
    assert read_baseline(tmp_path) == {}


@pytest.mark.parametrize("source", [
    "alias = plotWidget\nalias = alias.render(self)",
    "alias = plotWidget.render\nalias(self)",
    "alias = plotWidget\nmethod = alias.render\nlater = method\nlater(self)",
    "method = plotWidget.render\ncallback = lambda method=method: method(self)",
])
def test_dispatch_uses_the_class_binding_at_call_time(source):
    assert metric("class plotWidget: pass\n" + source, "explicit-class-dispatch") == 1


def test_instance_and_qt_method_aliases_are_not_mixin_dispatch():
    source = """
        from PyQt6 import QtWidgets
        PANEL = make_panel()
        alias = PANEL
        alias.addWidget(self)
        add = alias.addWidget
        add(self)
        dialog = QtWidgets.QMessageBox.warning
        dialog(self, 'Title', 'Message')
        class plotWidget: pass
        method = plotWidget.render
        def nested(method):
            method(self)
        method = panel.render
        method(self)
    """
    assert metric(source, "explicit-class-dispatch") == 0


@pytest.mark.parametrize("alias,mutation", [
    ("rows = w._rows\nrow = rows[0]", "row.values.clear()"),
    ("rows = w._rows.get(key)", "rows.values.reverse()"),
    ("row = w._rows.get(key)", "row |= {'sample': 3}"),
    ("row = w._rows[0]", "row |= dict(sample=3)"),
    ("row = w._rows.get(index)", "vars(row)['test'] = value"),
    ("row = w._rows.get(index)", "row.__dict__['test'] = value"),
    ("state = vars(w._rows)", "state['data'] = 3"),
    ("row = w._rows[0]\nstate = builtins.vars(row)", "state.get('data').clear()"),
    ("row = w._rows[0]", "vars(row).update(data=3)"),
    ("row = w._rows[0]", "vars(row)['_data'] = value"),
    ("state = vars(w._rows[0])", "state |= {'data': 3}"),
    ("row = w._rows[0]", "monkeypatch.setitem(vars(row), 'data', value)"),
    ("from unittest.mock import patch\nrow = w._rows[0]", "patch.dict(vars(row), {'data': value})"),
    ("rows = w._rows", "rows.get(key).items.sort()"),
    ("rows = w._rows\nrow = rows.get(key, {})", "row['data'].popitem()"),
    ("rows = builtins.getattr(w, '_rows')", "rows.clear()"),
    ("rows = vars(w).get('_rows')", "rows.clear()"),
    ("state = vars(w)\nrows = state['_rows'][0]", "monkeypatch.setattr(rows, 'data', value)"),
    ("rows = w._rows\nrow = rows", "row[0] = 5"),
    ("row = w._rows[0]", "monkeypatch.setattr(row, 'data', value)"),
    ("rows = w._rows", "monkeypatch.setitem(rows[0], 'key', value)"),
    ("row = w._rows[0].values", "row[0] = 5"),
    ("rows = getattr(w, '_rows')", "rows.clear()"),
    ("rows = vars(w)['_rows']", "rows.clear()"),
    ("rows = w.__dict__['_rows']", "rows.clear()"),
    ("row = getattr(w, '_rows')[0]", "row.data = value"),
    ("row = vars(w)['_rows'][0]", "row.values.clear()"),
    ("row = w._rows[0]", "setattr(row, 'data', value)"),
    ("row = w._rows[0]", "delattr(row, 'data')"),
    ("rows = w._rows", "rows = rows.pop()"),
    ("rows = w._rows", "callback = lambda rows=rows: rows.clear()"),
])
def test_private_alias_chains_preserve_original_owner(alias, mutation):
    source = f"{alias}\n{mutation}"
    changed = re.sub(r"\bw\b", "another", source)
    errors, review = new_ownership_sites("tests/test_plot.py", source, changed, frozenset())
    assert len(errors) == 1 and "another._rows" in errors[0]
    assert not review


@pytest.mark.parametrize("source", [
    "state = vars(w)\nstate['_flag'] = True",
    "state = vars(w)\nstate.__setitem__('_flag', True)",
    "state = w.__dict__\nstate.__delitem__('_flag')",
    "state = w.__dict__\ndel state['_flag']",
    "state = vars(w)\nother = state\nother.update(_flag=True)",
    "state = vars(w)\nstate.update(**{'_flag': None})",
    "state = vars(w)\nstate.update(dict(_flag=True))",
    "state = vars(w)\nstate |= builtins.dict(_flag=True)",
    "state = vars(w)\nstate.get('_flag')",
    "state = vars(w)\nstate |= {'_flag': None}",
    "state = w.__dict__\nstate |= {**{'_flag': None}}",
    "state = w.__dict__\ncallback = lambda state=state: state.pop('_flag')",
    "state = w.__dict__\nmonkeypatch.setitem(state, '_flag', True)",
    "from unittest.mock import patch\nstate = vars(w)\npatch.dict(state, {'_flag': True})",
])
def test_instance_dictionary_aliases_preserve_private_key_ownership(source):
    changed = re.sub(r"\bw\b", "another", source)
    errors, review = new_ownership_sites("tests/test_plot.py", source, changed, frozenset())
    assert len(errors) == 1 and "another" in errors[0] and "_flag" in errors[0]
    assert not review


@pytest.mark.parametrize("dictionary", ["vars(self)", "self.__dict__", "builtins.vars(self)"])
def test_instance_dictionary_alias_cannot_hide_new_defensive_lookups(dictionary):
    before = f"state = {dictionary}\nstate.get('old')"
    after = f"state = {dictionary}\nstate.get('other')"
    errors, review = new_ownership_sites(WINDOW, before, after, frozenset())
    assert len(errors) == 1 and "self-dict-get" in errors[0] and "other" in errors[0]
    assert not review


def test_instance_dictionary_alias_exposes_both_the_default_lookup_and_the_write():
    source = "state = w.__dict__\nrows = state.get('_rows')\nrows[0].value = 1"
    changed = source.replace("w.__dict__", "another.__dict__")
    errors, review = new_ownership_sites("tests/test_plot.py", source, changed, frozenset())
    assert len(errors) == 2
    assert "private-default-lookup get another._rows" in errors[0]
    assert "alias-write Store another._rows[0].value" in errors[1]
    assert not review


def test_private_dictionary_union_tracks_changed_key_on_a_private_row():
    before = "state = vars(w._rows[0])\nstate |= {'_old': True}"
    after = before.replace("_old", "_new")
    errors, review = new_ownership_sites("tests/test_plot.py", before, after, frozenset())
    assert len(errors) == 1 and "_new" in errors[0]
    assert not review


def test_private_aliases_do_not_follow_independent_values():
    source = """
        private = w._values
        copied = list(private)
        copied.append(1)
        copied = w._helper.snapshot().get(key)
        copied.sort()
        copied = private.copy()
        copied.reverse()
        state = vars(w)
        state['public'] = True
        state.update(public=True)
        state.update(**{'public': {'_flag': False}})
        state |= {'public': True}
        state.update(dict(public=True))
        state.get('public')
        flags = w._flags
        flags |= 4
        values = w._values.copy()
        values |= {'public': 3}
        public = w.values[0]
        public |= dict(data=True)
        vars(w.public)['data'] = 3
        vars(self._record)['data'] = 3
        result = vars(w._helper.snapshot())
        result['data'] = 3
        result |= {'public': 3}
        monkeypatch.setitem(state, 'public', True)
        state_copy = state.copy()
        state_copy['_flag'] = True
        def shadow(state):
            state['_flag'] = True
        state = {}
        state['_flag'] = True
        received = w.public.get(key)
        received.sort()
        snapshot = w._builder.snapshot()
        snapshot.clear()
        own = vars(self)
        own['_flag'] = True
        own.update(**{'_flag': 1})
        own |= {'_flag': 2}
        def inspect(own):
            own.get('mode')
        own_copy = own.copy()
        own_copy.get('mode')
        own = {}
        own.get('mode')
        public = w.public[0]
        public.clear()
        def use(private):
            child = private[0]
            child.clear()
    """
    assert new_ownership_sites(WINDOW, "", textwrap.dedent(source), frozenset()) == ([], [])



def test_signal_blocking_helper_body_is_exempt():
    source = "control.blockSignals(True)"
    assert metric(source, "manual-signal-blocking") == 1
    assert (
        metric(source, "manual-signal-blocking", "src/qplot/windows/_signal_blocking.py")
        == 0
    )


def test_sqlite_uri_helper_body_and_docstrings_are_exempt():
    source = '''
        """Module docs mention ?mode=ro."""
        def sqlite_read_only_uri(path):
            """Return file:...?mode=ro."""
            return f"file:{path}?mode=ro"
        def other(path):
            """Also ?mode=rw."""
            return f"file:{path}?mode=ro"
    '''
    helper = "src/qplot/datahandling/readonly.py"
    assert metric(source, "raw-sqlite-uri", helper) == 1
    assert metric(source, "raw-sqlite-uri", "src/qplot/datahandling/other.py") == 2


@pytest.mark.parametrize(
    "path,source,expected",
    [
        (WINDOW, "from qplot.datahandling._numeric import Reader", 1),
        (WINDOW, "from qplot.datahandling.readonly import _uri_path", 1),
        (WINDOW, "from .. import _metadata", 1),
        (WINDOW, "def lazy():\n    import qplot._icons", 1),
        (WINDOW, "from ._signal_blocking import blocked_signals", 0),
        (WINDOW, "from qplot.windows._plotWin import plotWidget", 0),
        (WINDOW, "from qplot.datahandling.readonly import sqlite_read_only_uri", 0),
        (WINDOW, "from qplot import __version__", 0),
        ("src/qplot/_cli.py", "from ._metadata import version_info", 0),
        ("src/qplot/tools/worker.py", "from ..datahandling import _ids", 1),
        ("src/qplot/datahandling/__init__.py", "from . import _ids", 0),
        ("src/qplot/datahandling/__init__.py", "from .. import _icons", 1),
    ],
)
def test_cross_package_private_imports(path, source, expected):
    assert metric(source, "cross-package-private-import", path) == expected


def project(tmp_path, source="getattr(self, '_a', None)\n" * 2):
    write_module(tmp_path, WINDOW, source)
    write_module(tmp_path, "src/qplot/__init__.py", "")
    return tmp_path


def test_matching_baseline_passes_and_prints_totals(tmp_path, capsys):
    root = project(tmp_path)
    write_baseline(root, {WINDOW: {"self-getattr-default": 2}})
    assert run(root) == 0
    assert "self-getattr-default: 2" in capsys.readouterr().out


def test_increase_fails_with_counts_and_guidance(tmp_path, capsys):
    root = project(tmp_path)
    write_baseline(root, {WINDOW: {"self-getattr-default": 1}})
    assert run(root) == 1
    error = capsys.readouterr().err
    assert f"{WINDOW}: self-getattr-default: baseline 1, current 2" in error
    assert "Architecture ratchet" in error and "Agents.md" in error
    assert "renamed" in error


def test_new_file_with_violations_fails(tmp_path, capsys):
    root = project(tmp_path)
    write_module(root, "src/qplot/tools/new.py", "box.blockSignals(True)")
    write_baseline(root, {WINDOW: {"self-getattr-default": 2}})
    assert run(root) == 1
    assert (
        "src/qplot/tools/new.py: manual-signal-blocking: baseline 0, current 1"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize(("path", "before", "after", "expected"), [
    (WINDOW, "other._old = 1", "other._new = 2", "_new"),
    (WINDOW, "other._old = 1", "other._old = 1\nother._old = 1", "_old"),
    (WINDOW, "def a(): obj._cache.clear()", "def b(): obj._cache.clear()", "b"),
    (WINDOW, "def a(): obj._cache.clear()", "def a(): obj._cache.pop(1)", "pop"),
    ("tests/test_ui.py", "w._a = 0", "w._b = 0", "_b"),
    ("tests/test_ui.py", "monkeypatch.setattr(w, '_a', 1)", "monkeypatch.setattr(w, '_b', 1)", "_b"),
    ("tests/test_ui.py", "monkeypatch.setattr(a, '_x', 1)", "monkeypatch.setattr(b, '_x', 1)", "b._x"),
    ("tests/test_ui.py", "setattr(a, '_x', 1)", "setattr(b, '_x', 2)", "b._x"),
    ("tests/test_ui.py", "object.__setattr__(a, '_x', 1)", "object.__setattr__(b, '_x', 2)", "b._x"),
    (WINDOW, "type.__delattr__(A, '_x')", "type.__delattr__(B, '_x')", "B._x"),
    ("tests/test_ui.py", "from unittest.mock import patch\npatch.object(a, '_x')",
     "from unittest.mock import patch\npatch.object(target=b, attribute='_x')", "b._x"),
    ("tests/test_ui.py", "", "import example as lib\nlib.method = fake", "method"),
    ("tests/test_ui.py", "", "import example.lib\nexample.lib.method = fake", "example.lib.method"),
    ("tests/test_ui.py", "", "jobs = w._jobs\njobs.clear()", "_jobs"),
    ("tests/test_ui.py", "", "jobs = w._jobs\ndef finish(): jobs.clear()", "w._jobs"),
    ("tests/test_ui.py", "", "jobs = w._jobs\njobs[0].state = 'done'", "w._jobs[0].state"),
    (WINDOW, "", "jobs = w._jobs\njobs[0].pending.clear()", "w._jobs[0].pending"),
    (WINDOW, "", "state = w.__dict__\njobs = state.get('_jobs')\njobs.get(key).pending.sort()", "w._jobs[key].pending"),
    (WINDOW, "", "state = vars(w)\nstate['_current'] = None", "w._current"),
    (WINDOW, "", "vars(w._record).update(data=3)", "w._record"),
    (WINDOW, "", "w._record.__dict__.update(data=3)", "w._record"),
    ("tests/test_ui.py", "jobs = w._jobs\njobs.old = 1", "jobs = w._jobs\njobs.new = 1", "w._jobs.new"),
    (WINDOW, "jobs = w._jobs\njobs['old'] = 1", "jobs = w._jobs\njobs['new'] = 1", "w._jobs['new']"),
    ("tests/test_ui.py", "", "jobs = w._jobs\nmonkeypatch.setattr(jobs, 'submit', fake)", "w._jobs.submit"),
    ("tests/test_ui.py", "", "jobs = w._jobs\nmonkeypatch.setitem(dic=jobs, name='k', value=1)", "w._jobs"),
    ("tests/test_ui.py", "", "from unittest.mock import patch\njobs = w._jobs\npatch.object(target=jobs, "
     "attribute='submit')", "w._jobs.submit"),
    ("tests/test_ui.py", "", "from unittest.mock import patch\njobs = w._jobs\npatch.dict(in_dict=jobs)", "w._jobs"),
])
def test_new_mutations_identify_owner_and_target(path, before, after, expected):
    errors, _review = new_ownership_sites(path, before, after, frozenset())
    assert len(errors) == 1 and expected in errors[0] and path in errors[0]


@pytest.mark.parametrize("source", [
    "def f(): self._x = 1",
    "obj._x",
    "obj.public.clear()",
    "jobs = obj._jobs\njobs = []\njobs.clear()",
    "jobs = obj._jobs\ndef other(jobs): jobs.clear()",
    "jobs = obj._jobs\ndef other():\n    jobs = []\n    jobs.clear()",
    "jobs = obj._jobs\nother = lambda jobs: jobs.clear()",
    "jobs = obj._jobs\njobs = public\nmonkeypatch.setattr(jobs, 'submit', fake)",
    "import example.lib\nexample.lib.config.setting = 1",
    "import module\ndef f(module): module.x = 3",
    "import module\ndef f(*, module): module.x = 3",
    "import module\nmonkeypatch.setattr(module, 'public', fake)",
])
def test_ownership_check_does_not_ban_observations_or_own_state(source):
    assert new_ownership_sites("tests/test_ui.py", "", source, frozenset()) == ([], [])


def test_ownership_check_uses_module_inventory_for_dotted_names():
    modules = frozenset({"qplot", "qplot.tools", "qplot.tools.plot_processing"})
    source = "from qplot import tools as lib\nlib.plot_processing.apply_operation = fake"
    errors, _ = new_ownership_sites("tests/test_ui.py", "", source, modules)
    assert len(errors) == 1 and "module-replacement" in errors[0]
    via_instance = source.replace("plot_processing.", "plot_processing.instance.")
    assert new_ownership_sites("tests/test_ui.py", "", via_instance, modules) == ([], [])


def test_ownership_check_ignores_line_movement_and_reports_sensitive_calls():
    before = "def f(): w._old = 1"
    after = "\n\n" + before + "\nimport sqlite3 as s\ns.connect(path)"
    errors, review = new_ownership_sites(WINDOW, before, after, frozenset())
    assert not errors
    assert len(review) == 1 and "sqlite3.connect" in review[0]


def test_ownership_comparison_preserves_receiver_when_only_value_changes():
    before, after = "setattr(w, '_x', 1)", "setattr(w, '_x', 2)"
    assert new_ownership_sites("tests/test_ui.py", before, after, frozenset()) == ([], [])


def test_git_comparison_rejects_same_count_substitution_and_untracked_bypasses(tmp_path, capsys):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)

    write_module(tmp_path, WINDOW, "def f(): other._old = 1")
    write_baseline(tmp_path, {WINDOW: {"foreign-private-access": 1}})
    git("init", "--quiet")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "Base")
    write_module(tmp_path, WINDOW, "\n\ndef f(): other._old = 2")
    assert run(tmp_path, "--base-commit", "HEAD") == 0
    write_module(tmp_path, WINDOW, "def f(): return other._new")
    assert run(tmp_path, "--base-commit", "HEAD") == 1
    assert "foreign-private-access other._new" in capsys.readouterr().err
    write_module(tmp_path, WINDOW, "def f(): other._new = 1")
    write_module(tmp_path, "tests/test_new.py", "import lib\nlib.public = fake")
    assert run(tmp_path, "--base-commit", "HEAD") == 1
    error = capsys.readouterr().err
    assert "other._new" in error and "lib.public" in error


def test_new_file_operations_are_reported_for_review():
    source = "from pathlib import Path\nfrom qcodes import load_by_id\nPath(p).unlink()\nload_by_id(4)"
    errors, review = new_ownership_sites(WINDOW, "", source, frozenset())
    assert not errors and len(review) == 2


@pytest.mark.parametrize("previous", [0, 1, 2, 3])
def test_pr_baseline_cannot_raise_even_when_code_matches(tmp_path, capsys, previous):
    root = project(tmp_path)
    before = {"src/qplot/deleted.py": {"self-dict-get": 4}}
    if previous:
        before[WINDOW] = {"self-getattr-default": previous}
    base = write_baseline(root / "base", before)
    write_baseline(root, {WINDOW: {"self-getattr-default": 2}})
    result = run(root, "--compare-with", str(base))
    if previous < 2:
        assert result == 1
        error = capsys.readouterr().err
        assert "PR base" in error
        assert f"{WINDOW}: self-getattr-default: baseline {previous}, current 2" in error
    else:
        assert result == 0


def test_decrease_demands_update(tmp_path, capsys):
    root = project(tmp_path)
    write_baseline(root, {WINDOW: {"self-getattr-default": 3}})
    assert run(root) == 1
    error = capsys.readouterr().err
    assert "--update" in error
    assert f"{WINDOW}: self-getattr-default: baseline 3, current 2" in error


def test_update_lowers_counts_and_removes_cleared_files(tmp_path):
    root = project(tmp_path)
    write_baseline(
        root,
        {
            WINDOW: {"self-getattr-default": 5, "self-hasattr": 1},
            "src/qplot/deleted.py": {"self-dict-get": 4},
        },
    )
    assert run(root, "--update") == 0
    assert read_baseline(root) == {WINDOW: {"self-getattr-default": 2}}
    assert run(root) == 0


@pytest.mark.parametrize(
    "baseline",
    [
        {WINDOW: {"self-getattr-default": 1}},
        {},
        {"src/qplot/old_name.py": {"self-getattr-default": 2}},
    ],
    ids=["raise", "add-file", "rename"],
)
def test_update_never_raises_or_adds(tmp_path, capsys, baseline):
    root = project(tmp_path)
    path = write_baseline(root, baseline)
    before = path.read_text(encoding="utf-8")
    assert run(root, "--update") == 1
    assert path.read_text(encoding="utf-8") == before
    assert "never raises" in capsys.readouterr().err


def test_init_writes_sorted_nonzero_counts_once(tmp_path, capsys):
    root = project(tmp_path)
    write_module(root, "src/qplot/clean.py", "x = 1\n")
    write_module(
        root, "src/qplot/a.py", "self.__dict__.get('a')\nhasattr(self, 'b')\n"
    )
    assert run(root, "--init") == 0
    path = root / "scripts/architecture_baseline.json"
    text = path.read_text(encoding="utf-8")
    assert json.loads(text) == {
        "src/qplot/a.py": {"self-dict-get": 1, "self-hasattr": 1},
        WINDOW: {"self-getattr-default": 2},
    }
    assert list(json.loads(text)) == sorted(json.loads(text))
    assert run(root, "--init") == 1
    assert path.read_text(encoding="utf-8") == text
    assert "Refusing to overwrite" in capsys.readouterr().err


@pytest.mark.parametrize(
    "path",
    [
        "src/qplot/datahandling/loader.py",
        "src/qplot/tools/worker.py",
        "src/qplot/configuration/config.py",
    ],
)
@pytest.mark.parametrize(
    "source",
    [
        "def open_window():\n    from qplot.windows.main import MainWindow\n",
        "def open_window():\n    import qplot.windows.main\n",
        "def open_window():\n    from ..windows import main\n",
        "def open_window():\n    from .. import windows\n",
    ],
)
def test_layering_rejects_lazy_window_imports_without_baseline(
    tmp_path, capsys, path, source
):
    root = project(tmp_path)
    write_module(root, path, source)
    write_baseline(root, {WINDOW: {"self-getattr-default": 2}})
    assert run(root) == 1
    assert f"{path}:2: qplot." in capsys.readouterr().err
    assert run(root, "--update") == 1


@pytest.mark.parametrize("statement", [
    "import importlib as lib\nlib.import_module('qplot.windows.main')",
    "from importlib import import_module as load\nload('qplot.windows')",
    "__import__('qplot.windows._plot_actions')",
    "__import__('qplot', fromlist=('windows',))",
    "__import__('windows', globals(), locals(), ('main',), 2)",
    "__import__('', globals(), locals(), fromlist=('windows',), level=2)",
    "from builtins import __import__ as load\nload('qplot', globals(), locals(), ['tools', 'windows'])",
    "import importlib\nimportlib.import_module('..windows', 'qplot.tools')",
])
def test_literal_dynamic_window_imports_cannot_bypass_layering(statement):
    path = "src/qplot/tools/planner.py"
    assert len(analyse_source(statement, path).layering) == 1
    assert not analyse_source(statement, WINDOW).layering
    assert not analyse_source(statement.replace("windows", "tools"), path).layering
    assert not analyse_source("service.import_module('qplot.windows')", path).layering


def test_layering_violation_blocks_initial_baseline(tmp_path):
    root = project(tmp_path)
    write_module(root, "src/qplot/tools/worker.py", "import qplot.windows")
    assert run(root, "--init") == 1
    assert not (root / "scripts/architecture_baseline.json").exists()


def test_windows_and_root_may_import_windows(tmp_path):
    root = project(tmp_path)
    write_module(root, "src/qplot/desktop.py", "from qplot.windows.main import run\n")
    write_module(root, "src/qplot/windows/other.py", "from .main import run\n")
    write_baseline(root, {WINDOW: {"self-getattr-default": 2}})
    assert run(root) == 0


@pytest.mark.parametrize(
    "data,expected",
    [
        ([], "must map"),
        ({WINDOW: {"invented-metric": 1}}, "unknown metric"),
        ({WINDOW: {"self-hasattr": 0}}, "positive integer"),
        ({WINDOW: {"self-hasattr": "1"}}, "positive integer"),
    ],
)
def test_malformed_baseline_fails(tmp_path, capsys, data, expected):
    root = project(tmp_path)
    write_baseline(root, data)
    assert run(root) == 1
    assert expected in capsys.readouterr().err


def test_unparsable_source_and_missing_tree_fail(tmp_path, capsys):
    assert run(tmp_path) == 1
    assert "No application modules" in capsys.readouterr().err
    root = project(tmp_path, "def broken(:\n")
    write_baseline(root, {})
    assert run(root) == 1
    assert f"Cannot parse {WINDOW}" in capsys.readouterr().err


# Test-suite metrics.

TEST_FILE = "tests/windows/test_window.py"


# The qplot modules and packages the pure test-suite cases resolve against.
MODULES = frozenset({
    "qplot",
    "qplot._icons",
    "qplot._metadata",
    "qplot._registry",
    "qplot.datahandling",
    "qplot.datahandling._database_probe",
    "qplot.windows",
    "qplot.windows._plot_axes",
    "qplot.windows._plot3d",
    "qplot.windows._plot_actions",
    "qplot.windows._plot_state",
    "qplot.windows.main",
})


def suite_counts(source, path=TEST_FILE):
    return dict(analyse_test_source(textwrap.dedent(source), path, MODULES).counts)



@pytest.mark.parametrize(
    "source",
    [
        "window._state = 1",
        "window._count += 1",
        "window._state: int = 1",
        "del window._state",
        "window.owner._state = 1",
        "type(window)._state = 1",
        "Window._state = 1",
        "first._a, second.b = 1, 2",
        "for window._index in range(2): pass",
        "with context() as window._resource: pass",
        "self.window._state = 1",
        "setattr(window, '_state', 1)",
        "delattr(window, '_state')",
        "builtins.setattr(window, '_state', 1)",
        "object.__setattr__(window, '_state', 1)",
        "type.__delattr__(Window, '_state')",
        "window.__setattr__('_state', 1)",
        "vars(window)['_state'] = 1",
        "window.__dict__['_state'] = 1",
        "del window.__dict__['_state']",
        "from types import SimpleNamespace\nSimpleNamespace(_state=1)",
        "from types import SimpleNamespace as Namespace\nNamespace(_state=1)",
        "import types\ntypes.SimpleNamespace(_state=1)",
        "import types as t\nt.SimpleNamespace(_state=1)",
        "from types import SimpleNamespace\nSimpleNamespace(**{'_state': 1})",
        # Stores and deletes through another object's private member.
        "window._loader.start = fake",
        "window._cache['key'] = 1",
        "del window._cache['key']",
        "window._holder.count += 1",
        "window._items[0].value = 1",
        "window._loader().host = 1",
        # Stores into a private qplot module, or a member of one.
        "import qplot.datahandling._database_probe as probe\nprobe.monotonic = fake",
        "from qplot.datahandling import _database_probe\n_database_probe.LIMIT = 1",
        "from qplot.windows._plot3d import DropAxisPlan\nDropAxisPlan.approve = fake",
        "from qplot.windows import _registry as registry\nregistry.ITEMS['k'] = 1",
        # Key writes through the instance dictionary.
        "window.__dict__.update(_state=1)",
        "vars(window).update({'_state': 1})",
        "vars(window).update(**{'_state': 1})",
        "window.__dict__ |= {'_state': 1}",
        "vars(window).__setitem__('_state', True)",
        "window.__dict__.__delitem__('_state')",
        "window.__dict__.setdefault('_state', 1)",
        "window.__dict__.pop('_state', None)",
        # Mutator calls on another object's private container.
        "window._cache.update(key=1)",
        "window._cache.setdefault('key', 1)",
        "window._cache.pop('key')",
        "window._items.append(1)",
        "window._items.extend([1])",
        "window._items.insert(0, 1)",
        "window._items.remove(1)",
        "window._cache.clear()",
        "window._seen.add(1)",
        "window._seen.discard(1)",
        "window._items.sort()",
        "window._items[0].data.reverse()",
        "window._cache.popitem()",
        "window._seen.difference_update(values)",
        "window._seen.intersection_update(values)",
        "window._seen.symmetric_difference_update(values)",
        "window._items.__setitem__(0, value)",
        "window._items.__delitem__(0)",
        "self._fake._items.append(1)",
        "window._loader().items.clear()",
        "from tests.support.windows.axis_scaling import dialog_plot\n"
        "dialog_plot._items.append(1)",
    ],
)
def test_private_writes_are_counted(source):
    assert suite_counts(source).get("test-private-write") == 1


@pytest.mark.parametrize(
    "source",
    [
        "self._state = 1",
        "cls._state = 1",
        "del self._state",
        "self._count += 1",
        "setattr(self, '_state', 1)",
        "object.__setattr__(self, '_state', 1)",
        "super().__setattr__('_state', 1)",
        "vars(self)['_state'] = 1",
        "self.__dict__['_state'] = 1",
        "window.__dict__ = {}",
        "window.__slots__ = ()",
        "window.state = 1",
        "setattr(window, 'state', 1)",
        "setattr(window, name, 1)",
        "window.__dict__['state'] = 1",
        "window.__dict__[name] = 1",
        "from types import SimpleNamespace\nSimpleNamespace(state=1, __file__='x')",
        "from types import SimpleNamespace\nSimpleNamespace(**fields)",
        "SimpleNamespace(_state=1)",  # Not imported from types.
        "_state = 1",
        "class Double:\n    _state = 1\n    def reset(self):\n        self._state = 0",
        "window._replace(x=1)",
        "window._x: int",  # An annotation without a value writes nothing.
        # Other method calls on a private member are reported as reads only.
        "window._cache.get('key')",
        "window._items.copy()",
        "window._loader.start()",
        # Mutators on own state, public containers or private modules.
        "self._items.append(1)",
        "self._items.sort()",
        "window.items.reverse()",
        "window.seen.difference_update(values)",
        "window.cache.popitem()",
        "cls._cache.clear()",
        "window.items.append(1)",
        "from qplot import _registry\n_registry.ITEMS.append(1)",
        "import qplot._registry as registry\nregistry.ITEMS.update(key=1)",
        "self._fake.value = 1",
        "self._fake['key'] = 1",
        "window.public.value = 1",
        "window.items['key'] = 1",
        "from qplot.windows._plot_axes import displayed_axis_names\n"
        "displayed_axis_names(window)['x'] = 'time'",
        "from qplot.windows.main import MainWindow\nMainWindow.refresh = fake",
        "from tests.support import _helpers\n_helpers.LIMIT = 1",
        "_Double.refresh = fake",
        "self.__dict__.update(_state=1)",
        "window.__dict__.update(state=1)",
        "window.__dict__ |= {'state': 1}",
        "self.__dict__ |= {'_state': 1}",
        "vars(window).__setitem__('state', True)",
        "window.__dict__.__delitem__('state')",
        "window.__dict__.update(other)",
        "registry.__dict__.update(vars(winreg))",
        "window.__dict__.pop(name, None)",
    ],
)
def test_private_write_exclusions(source):
    assert "test-private-write" not in suite_counts(source)


@pytest.mark.parametrize(
    "source",
    [
        "monkeypatch.setattr(window, '_refresh', fake)",
        "monkeypatch.setattr(window, name='_refresh', value=fake)",
        "monkeypatch.delattr(window, '_refresh')",
        "monkeypatch.setattr('qplot.windows._plot_actions._helper', fake)",
        "monkeypatch.setattr('qplot.windows.main.Window._refresh', fake)",
        "monkeypatch.setattr('qplot.datahandling._database_probe._clock.now', f)",
        "monkeypatch.setattr('qplot.windows._unknown.helper', fake)",  # No module.
        "monkeypatch.setattr('os._exit', fake)",
        "monkeypatch.delattr('qplot.windows._plot_actions._helper')",
        "monkeypatch.setattr(window._loader, 'start', fake)",
        "monkeypatch.setattr(window._loader().host, 'start', fake)",
        "scoped.setattr(self, '_refresh', fake)",
        "self.monkeypatch.setattr(window, '_refresh', fake)",
        "monkeypatch.setitem(window.__dict__, '_refresh', fake)",
        "monkeypatch.setitem(vars(window), '_refresh', fake)",
        "monkeypatch.delitem(window.__dict__, '_refresh')",
        "monkeypatch.setitem(window._cache, 'key', 1)",
        "from unittest.mock import patch\npatch('qplot.windows._plot_actions._helper')",
        "from unittest.mock import patch\npatch(target='qplot._icons._load')",
        "from unittest.mock import patch as p\np('qplot._icons._load')",
        "from unittest import mock\nmock.patch('qplot._icons._load')",
        "import unittest.mock\nunittest.mock.patch('qplot._icons._load')",
        "import unittest.mock as um\num.patch('qplot._icons._load')",
        "from unittest.mock import patch\npatch.object(window, '_refresh')",
        "from unittest.mock import patch\npatch.object(window, attribute='_refresh')",
        "from unittest.mock import patch\npatch.object(window._loader, 'start')",
        "from unittest import mock\nmock.patch.object(Window, '_refresh')",
        "from unittest.mock import patch\npatch.dict('qplot._registry._ITEMS', {})",
        "from unittest.mock import patch\npatch.dict(window._cache, {'key': 1})",
        "from unittest.mock import patch\n@patch.object(Window, '_refresh')\n"
        "def test_x(refresh): pass",
        # A private name or object attribute behind a private module.
        "from qplot.datahandling import _database_probe as probe\n"
        "monkeypatch.setattr(probe, '_LIMIT', 1)",
        "from qplot.datahandling import _database_probe as probe\n"
        "monkeypatch.setattr(probe._clock, 'now', fake)",
        "import qplot.datahandling._database_probe\n"
        "monkeypatch.setattr(qplot.datahandling._database_probe._clock, 'now', f)",
        "from qplot.windows._plot3d import DropAxisPlan\n"
        "monkeypatch.setattr(DropAxisPlan._plan, 'approve', fake)",
        "from qplot import _registry\nmonkeypatch.setitem(_registry._ITEMS, 'k', 1)",
        # Private keys patched into an instance dictionary.
        "from unittest.mock import patch\npatch.dict(window.__dict__, {'_refresh': f})",
        "from unittest.mock import patch\npatch.dict(vars(window), {'_refresh': f})",
        "from unittest.mock import patch\npatch.dict(window.__dict__, _refresh=f)",
        # A fixture imported by name is an object, not a module.
        "from tests.support.windows.axis_scaling import dialog_plot\n"
        "monkeypatch.setattr(dialog_plot._loader, 'start', fake)",
        "from unittest.mock import patch\n"
        "from tests.support.windows.axis_scaling import dialog_plot\n"
        "patch.object(dialog_plot._loader, 'start')",
        "from tests.support.windows.axis_scaling import dialog_plot\n"
        "monkeypatch.setitem(dialog_plot._cache, 'key', 1)",
        "from qplot.windows._plot3d import DropAxisPlan as Plan\n"
        "monkeypatch.setattr(Plan._plan, 'approve', fake)",
    ],
)
def test_private_monkeypatching_is_counted(source):
    assert suite_counts(source).get("test-private-monkeypatch") == 1


@pytest.mark.parametrize(
    "source",
    [
        "monkeypatch.setattr(window, 'refresh', fake)",
        "monkeypatch.setattr(window, '__call__', fake)",
        "monkeypatch.setattr('qplot.windows.main.refresh', fake)",
        # A public name where a private module looks it up is the normal seam.
        "monkeypatch.setattr('qplot.windows._plot_actions.plot1d', fake)",
        "monkeypatch.delattr('qplot.windows._plot_actions.plot1d')",
        "monkeypatch.setattr('qplot.windows._plot3d.DropAxisPlan.approve', f)",
        "monkeypatch.setattr('pkg._vendor.helper', fake)",
        "from qplot.datahandling import _database_probe\n"
        "monkeypatch.setattr(_database_probe, 'monotonic', fake)",
        "from qplot.datahandling import _database_probe as probe\n"
        "monkeypatch.setattr(probe, 'monotonic', fake)",
        "import qplot.datahandling._database_probe as probe\n"
        "monkeypatch.setattr(probe.time, 'monotonic', fake)",
        "import qplot.windows._plot_state\n"
        "monkeypatch.setattr(qplot.windows._plot_state, 'perf_counter', fake)",
        "from qplot import _metadata\nmonkeypatch.setattr(_metadata, 'VERSION', '1')",
        "from qplot.windows._plot3d import DropAxisPlan\n"
        "monkeypatch.setattr(DropAxisPlan, 'approve', fake)",
        "from unittest.mock import patch\n"
        "from qplot.datahandling import _database_probe as probe\n"
        "patch.object(probe, 'monotonic')",
        "from unittest.mock import patch\npatch('qplot.windows._plot_actions.plot1d')",
        "from unittest.mock import patch\npatch.dict('qplot._registry.ITEMS', {})",
        "from qplot import _registry\nmonkeypatch.setitem(_registry.ITEMS, 'k', 1)",
        "from unittest.mock import patch\nfrom qplot import _registry\n"
        "patch.dict(_registry.ITEMS, {'k': 1})",
        "from . import _helpers\nmonkeypatch.setattr(_helpers.clock, 'now', fake)",
        "import os\nmonkeypatch.setattr(os._private, 'helper', fake)",
        "import pkg.sub as sub\nmonkeypatch.setattr(sub._vendor, 'helper', fake)",
        "from qplot import windows\nmonkeypatch.setattr(windows._plot_state, 'x', f)",
        "monkeypatch.setattr(self._window, 'refresh', fake)",
        "monkeypatch.setattr(window, name, fake)",
        "monkeypatch.setattr(_Double, 'refresh', fake)",
        "monkeypatch.setitem(sys.modules, 'winreg', registry)",
        "monkeypatch.setitem(window.__dict__, 'refresh', fake)",
        "monkeypatch.setitem(self.__dict__, '_refresh', fake)",
        "monkeypatch.setenv('_PRIVATE', '1')",
        "operator.setitem(window._cache, 'key', 1)",
        "from unittest.mock import patch\npatch('qplot.windows.main.refresh')",
        "from unittest.mock import patch\npatch.object(window, 'refresh')",
        "from unittest.mock import patch\npatch.dict(os.environ, {'_X': '1'})",
        "patch('qplot._icons.load')",  # Not unittest.mock.patch.
        "helper.patch('qplot._icons.load')",
        "from qplot.windows.main import MainWindow\n"
        "monkeypatch.setattr(MainWindow, 'refresh', fake)",
        "from tests.support import _helpers\nmonkeypatch.setattr(_helpers, 'x', 1)",
        "from qplot.windows._plot_axes import displayed_axis_names\n"
        "monkeypatch.setitem(displayed_axis_names(window), 'x', 'time')",
        "from unittest.mock import patch\npatch.dict(window.__dict__, {'refresh': f})",
        "from unittest.mock import patch\npatch.dict(self.__dict__, {'_refresh': f})",
    ],
)
def test_private_monkeypatching_exclusions(source):
    assert "test-private-monkeypatch" not in suite_counts(source)


@pytest.mark.parametrize(
    "source",
    [
        "getattr(window, '_state', None)",
        "getattr(self, '_state', None)",
        "getattr(cls, '_state', None)",
        "hasattr(window, '_state')",
        "hasattr(self, '_state')",
        "getattr(window.owner, '_state', ())",
        "'_state' in vars(window)",
        "'_state' not in window.__dict__",
        "'_state' in self.__dict__",
        "window.__dict__.get('_state')",
        "vars(window).get('_state', None)",
    ],
)
def test_defaulted_private_lookups_are_counted(source):
    found = suite_counts(source)
    assert found.get("test-private-default-lookup") == 1
    assert "test-private-read" not in found


@pytest.mark.parametrize(
    "source",
    [
        "getattr(window, 'state', None)",
        "hasattr(window, 'state')",
        "getattr(window, '__wrapped__', None)",
        "hasattr(window, '__call__')",
        "getattr(window, '_asdict', None)",
        "hasattr(window, '_fields')",
        "getattr(window, name, None)",
        "getattr(window, '_state')",  # A read, reported only.
        "getattr(sys, '_MEIPASS', None)",
        "hasattr(sys, '_getframe')",
        "'_state' in vars(sys)",
        "'state' in vars(window)",
        "'_state' in window.mapping",
        "window.__dict__.get('state')",
        "window.__dict__.get(name)",
    ],
)
def test_defaulted_private_lookup_exclusions(source):
    assert "test-private-default-lookup" not in suite_counts(source)


def test_private_reads_are_reported_separately():
    source = """
        import os
        window._state
        window._refresh()
        getattr(window, '_state')
        window.__dict__['_state']
        os._exit
        window._cache.get('key')
        self._own
        cls._own
        super()._own
        getattr(self, '_own')
        window.__dict__
        window._replace(x=1)
        window.public
    """
    found = suite_counts(source)
    assert found == {"test-private-read": 6}


def test_test_and_source_files_use_separate_metrics():
    source = (
        "getattr(self, '_a', None)\nself.__dict__.get('a')\n"
        "box.blockSignals(True)\nwindow._b = 1"
    )
    assert suite_counts(source) == {
        "test-private-default-lookup": 1,
        "test-private-write": 1,
    }
    assert {name: count for name, count in counts(source).items() if count} == {
        "self-getattr-default": 1,
        "self-dict-get": 1,
        "manual-signal-blocking": 1,
        "foreign-private-access": 1,
    }


def suite_project(tmp_path, source="window._state = 1\ngetattr(window, '_x', None)\n"):
    root = project(tmp_path)
    write_module(root, TEST_FILE, source)
    return root


SOURCE_BASELINE = {WINDOW: {"self-getattr-default": 2}}
TEST_BASELINE = {
    TEST_FILE: {"test-private-default-lookup": 1, "test-private-write": 1}
}


def test_test_counts_match_baseline_and_print_totals(tmp_path, capsys):
    root = suite_project(tmp_path)
    write_baseline(root, SOURCE_BASELINE | TEST_BASELINE)
    assert run(root) == 0
    out = capsys.readouterr().out
    assert "test-private-write: 1" in out
    assert "test-private-default-lookup: 1" in out


def test_private_reads_are_reported_but_never_fail(tmp_path, capsys):
    root = suite_project(tmp_path, "window._a\nwindow._b\nother._c\n")
    write_module(root, "tests/test_clean.py", "x = 1\n")
    write_baseline(root, SOURCE_BASELINE)
    assert run(root) == 0
    out = capsys.readouterr().out
    assert "Private reads of other objects in tests (reported only): 3" in out
    assert f"{TEST_FILE}: 3" in out
    assert read_baseline(root) == SOURCE_BASELINE
    assert run(root, "--update") == 0
    assert read_baseline(root) == SOURCE_BASELINE


def test_reads_are_reported_when_the_check_fails(tmp_path, capsys):
    root = suite_project(tmp_path, "window._a\nwindow._b = 1\n")
    write_baseline(root, SOURCE_BASELINE)
    assert run(root) == 1
    captured = capsys.readouterr()
    assert "(reported only): 1" in captured.out
    assert f"{TEST_FILE}: test-private-write: baseline 0, current 1" in captured.err


@pytest.mark.parametrize(
    "addition,located",
    [
        ("window._extra = 1\n", ["1: test-private-write _state", "3: test-private-write _extra"]),
        (
            "monkeypatch.setattr(window, '_extra', 1)\n",
            ["3: test-private-monkeypatch _extra"],
        ),
        (
            "hasattr(window, '_extra')\n",
            ["2: test-private-default-lookup _x", "3: test-private-default-lookup _extra"],
        ),
    ],
)
def test_test_count_increase_fails_and_locates_findings(
    tmp_path, capsys, addition, located
):
    root = suite_project(
        tmp_path, "window._state = 1\ngetattr(window, '_x', None)\n" + addition
    )
    write_baseline(root, SOURCE_BASELINE | TEST_BASELINE)
    assert run(root) == 1
    error = capsys.readouterr().err
    assert f"{TEST_FILE}: test-private-" in error
    assert "Agents.md" in error and "public operations" in error
    shown = [
        line.strip()
        for line in error.splitlines()
        if re.match(rf"\s*{re.escape(TEST_FILE)}:\d+: ", line)
    ]
    assert shown == [f"{TEST_FILE}:{line}" for line in located]
    assert run(root, "--update") == 1
    assert f"{TEST_FILE}:{located[-1]}" in capsys.readouterr().err


def test_only_rising_files_and_metrics_are_located(tmp_path, capsys):
    root = suite_project(tmp_path)
    write_module(root, "tests/test_other.py", "other._a = 1\nhasattr(other, '_b')\n")
    write_baseline(
        root,
        SOURCE_BASELINE
        | TEST_BASELINE
        | {"tests/test_other.py": {"test-private-default-lookup": 1}},
    )
    assert run(root) == 1
    error = capsys.readouterr().err
    assert "tests/test_other.py:1: test-private-write _a" in error
    assert "tests/test_other.py:2:" not in error
    assert f"{TEST_FILE}:1:" not in error


def test_read_report_lists_only_the_five_busiest_files(tmp_path, capsys):
    root = suite_project(tmp_path, "x = 1\n")
    for index in range(1, 7):
        write_module(root, f"tests/test_reads_{index}.py", "window._a\n" * index)
    write_baseline(root, SOURCE_BASELINE)
    assert run(root) == 0
    out = capsys.readouterr().out
    assert "(reported only): 21" in out
    listed = [line.strip() for line in out.splitlines() if "test_reads_" in line]
    assert listed == [f"tests/test_reads_{index}.py: {index}" for index in range(6, 1, -1)]


def test_update_lowers_test_counts(tmp_path, capsys):
    root = suite_project(tmp_path)
    write_baseline(
        root,
        SOURCE_BASELINE
        | {
            TEST_FILE: {
                "test-private-write": 3,
                "test-private-default-lookup": 1,
                "test-private-monkeypatch": 2,
            }
        },
    )
    assert run(root) == 1
    assert "--update" in capsys.readouterr().err
    assert run(root, "--update") == 0
    assert read_baseline(root) == SOURCE_BASELINE | TEST_BASELINE
    assert run(root) == 0


def test_new_test_file_with_frozen_patterns_fails(tmp_path, capsys):
    root = suite_project(tmp_path)
    write_module(root, "tests/support/seeding.py", "owner._state = 1\n")
    write_baseline(root, SOURCE_BASELINE | TEST_BASELINE)
    assert run(root) == 1
    assert (
        "tests/support/seeding.py: test-private-write: baseline 0, current 1"
        in capsys.readouterr().err
    )
    assert run(root, "--update") == 1


def test_removed_test_file_is_cleared_by_update(tmp_path, capsys):
    root = suite_project(tmp_path)
    removed = "tests/windows/test_removed.py"
    write_baseline(
        root,
        SOURCE_BASELINE | TEST_BASELINE | {removed: {"test-private-monkeypatch": 4}},
    )
    assert run(root) == 1
    assert (
        f"{removed}: test-private-monkeypatch: baseline 4, current 0"
        in capsys.readouterr().err
    )
    assert run(root, "--update") == 0
    assert read_baseline(root) == SOURCE_BASELINE | TEST_BASELINE


def test_init_includes_test_counts(tmp_path):
    root = suite_project(tmp_path)
    assert run(root, "--init") == 0
    assert read_baseline(root) == SOURCE_BASELINE | TEST_BASELINE


@pytest.mark.parametrize(
    "data",
    [
        {WINDOW: {"test-private-write": 1}},
        {TEST_FILE: {"self-hasattr": 1}},
        {TEST_FILE: {"test-private-read": 1}},
    ],
)
def test_baseline_metrics_must_match_the_tree(tmp_path, capsys, data):
    root = suite_project(tmp_path)
    write_baseline(root, data)
    assert run(root) == 1
    assert "unknown metric" in capsys.readouterr().err


def test_unparsable_test_file_fails(tmp_path, capsys):
    root = suite_project(tmp_path, "def broken(:\n")
    write_baseline(root, SOURCE_BASELINE)
    assert run(root) == 1
    assert f"Cannot parse {TEST_FILE}" in capsys.readouterr().err


def test_patch_targets_resolve_modules_from_the_source_tree(tmp_path, capsys):
    root = project(tmp_path)  # qplot.windows is a namespace package here.
    write_module(root, "src/qplot/windows/_private.py", "helper = 1\n")
    write_module(
        root,
        TEST_FILE,
        "monkeypatch.setattr('qplot.windows._private.helper', fake)\n"
        "monkeypatch.setattr('qplot.windows._missing.helper', fake)\n",
    )
    write_baseline(root, SOURCE_BASELINE)
    assert run(root) == 1
    error = capsys.readouterr().err
    assert (
        f"{TEST_FILE}:2: test-private-monkeypatch qplot.windows._missing.helper"
        in error
    )
    assert f"{TEST_FILE}:1:" not in error

@pytest.mark.parametrize("replacement", [
    "other._different",
    "second._old",
    "self.child._old",
    "getattr(other, '_old')",
    "hasattr(other, '_old')",
    "getattr(self, '_other', None)",
    "AnotherMixin.display(self)",
    "self.__dict__.get('_other')",
])
def test_production_access_cannot_spend_an_existing_allowance_on_another_target(replacement):
    before = "other._old; getattr(self, '_x', 0); OneMixin.display(self); self.__dict__.get('_x')"
    errors = new_private_accesses(WINDOW, before, replacement)
    assert len(errors) == 1 and f"{WINDOW}:1" in errors[0]


def test_private_import_cannot_be_exchanged_for_another():
    assert new_private_accesses(WINDOW, "from qplot.tools import _old", "from qplot.tools import _new")


def test_private_access_comparison_ignores_line_moves_and_own_or_library_members():
    source = "other._old; getattr(self, '_x', 0); OneMixin.display(self); self.__dict__.get('_x')"
    after = "import os\nself._state = point._replace(x=1)\nos._exit(0)\n" + source
    assert new_private_accesses(WINDOW, source, after) == []
    assert len(new_private_accesses(WINDOW, source, after + "\nother._old")) == 1
