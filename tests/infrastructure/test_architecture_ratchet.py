"""Known complexity patterns in src/qplot may fall but never grow."""

import json
import textwrap
from pathlib import Path

import pytest

from scripts.check_architecture_ratchet import analyse_source, main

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
