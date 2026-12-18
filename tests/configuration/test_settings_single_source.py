"""The settings schema is the single source of settings keys and bounds."""

import ast
import importlib.util
import json
from collections import defaultdict
from importlib.resources import files
from pathlib import Path

import pytest

from qplot.tools.heatmap_geometry import MAX_AGGREGATED_HEATMAP_CELLS

SCHEMA = json.loads(files("qplot.configuration").joinpath("config_schema.json").read_text(encoding="utf-8"))
SCHEMA_KEYS = tuple(
    f"{section}.{name}"
    for section, section_schema in SCHEMA["properties"].items()
    for name in section_schema["properties"]
)


def _schema_node(key):
    section, name = key.split(".")
    return SCHEMA["properties"][section]["properties"][name]


def _package_root():
    spec = importlib.util.find_spec("qplot")
    assert spec is not None and spec.origin is not None
    return Path(spec.origin).parent


def _settings_key_literals():
    """Map each schema key to the places that spell it as an exact string literal."""
    root = _package_root()
    keys = set(SCHEMA_KEYS)
    found = defaultdict(list)
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and node.value in keys:
                found[node.value].append(f"{path.relative_to(root.parent).as_posix()}:{node.lineno}")
    return found


@pytest.mark.pure
def test_every_settings_key_is_spelled_exactly_once_in_the_application():
    found = _settings_key_literals()
    problems = []
    for key in SCHEMA_KEYS:
        locations = found.get(key, [])
        if not locations:
            problems.append(
                f"{key} is in config_schema.json but no module in qplot names it. "
                "If the setting is no longer used, remove it from the schema (settings files "
                "containing it will then be reset once); otherwise define its key as a constant "
                "in the module that owns the behaviour."
            )
        elif len(locations) > 1:
            problems.append(
                f"{key} is written as a string literal {len(locations)} times "
                f"({', '.join(locations)}). Keep one constant in the module that owns the "
                "behaviour, or the lowest layer that needs it, and import it everywhere else."
            )
    assert not problems, "\n".join(problems)


@pytest.mark.pure
def test_aggregated_heatmap_cell_limit_matches_the_schema_maximum():
    assert _schema_node("runtime_settings.max_heatmap_grid_cells")["maximum"] == MAX_AGGREGATED_HEATMAP_CELLS, (
        "Change runtime_settings.max_heatmap_grid_cells' schema maximum and "
        "MAX_AGGREGATED_HEATMAP_CELLS together: numerical modules cannot import the configuration."
    )


def test_numeric_preference_controls_use_schema_bounds():
    from PyQt6 import QtWidgets as qtw

    from qplot.windows._preferences import PreferencesDialog
    from tests.support.windows.preferences import FakeConfig

    dialog = PreferencesDialog(FakeConfig())
    try:
        numeric = [binding for binding in dialog._bindings
                   if isinstance(binding.control, (qtw.QSpinBox, qtw.QDoubleSpinBox))]
        assert numeric, "Preferences should have numeric controls."
        problems = []
        for binding in numeric:
            control, node = binding.control, _schema_node(binding.key)
            resolution = 1 if isinstance(control, qtw.QSpinBox) else 10 ** -control.decimals()
            for side, value, inclusive, exclusive, direction in (
                ("minimum", control.minimum(), "minimum", "exclusiveMinimum", 1),
                ("maximum", control.maximum(), "maximum", "exclusiveMaximum", -1),
            ):
                if inclusive in node:
                    matches = value == node[inclusive]
                elif exclusive in node:
                    # The control's closest value inside an exclusive bound.
                    matches = 0 < direction * (value - node[exclusive]) <= resolution
                else:
                    problems.append(f"{binding.key} needs a schema {side} for its Preferences control.")
                    continue
                if not matches:
                    problems.append(
                        f"{binding.key}: Preferences {side} {value!r} does not match the schema. "
                        "Change the schema, not the widget."
                    )
        assert not problems, "\n".join(problems)
    finally:
        dialog.deleteLater()
