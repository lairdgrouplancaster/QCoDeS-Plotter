"""Stop known complexity patterns in src/qplot and tests from growing.

Each source and test file's pattern counts are compared with a committed
baseline. A count above its baseline fails, as does a count below it, so that
improvements are recorded with ``--update``. ``--update`` only lowers counts or
removes entries. CI also rejects increases relative to the PR base.
Packages other than qplot.windows must never import qplot.windows.

In tests, writes to other objects' private attributes, monkeypatching of
private names and defaulted lookups of private names are frozen. Private reads
of other objects are only reported.
"""

import argparse
import ast
import importlib.util
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

SOURCE_ROOT = "src/qplot"
TEST_ROOT = "tests"
DEFAULT_BASELINE = "scripts/architecture_baseline.json"
GUIDANCE = (
    "See the 'Architecture ratchet' section of Agents.md: fix the pattern at the "
    "owner of the invariant instead of raising the baseline. In tests, observe "
    "behaviour through owners' public operations."
)

SOURCE_METRICS = (
    "self-dict-get",
    "self-getattr-default",
    "self-hasattr",
    "foreign-private-access",
    "explicit-class-dispatch",
    "manual-signal-blocking",
    "raw-sqlite-uri",
    "cross-package-private-import",
)
TEST_METRICS = (
    "test-private-write",
    "test-private-monkeypatch",
    "test-private-default-lookup",
)
METRICS = SOURCE_METRICS + TEST_METRICS
# Reported on every run, never frozen.
TEST_PRIVATE_READ = "test-private-read"
PACKAGES = frozenset({"windows", "datahandling", "tools", "configuration"})
GUI_INDEPENDENT_PACKAGES = frozenset({"datahandling", "tools", "configuration"})
NAMEDTUPLE_API = frozenset(
    {"_replace", "_asdict", "_fields", "_make", "_field_defaults"}
)
ATTRIBUTE_BUILTINS = frozenset({"getattr", "setattr", "hasattr", "delattr"})
SIGNAL_BLOCKING_HELPER = "src/qplot/windows/_signal_blocking.py"
SQLITE_URI_HELPER = ("src/qplot/datahandling/readonly.py", "sqlite_read_only_uri")
SQLITE_MODES = ("mode=ro", "mode=rw")

# Mixins share a receiver, so a private access through self can cross an
# ownership boundary. Reserve only state with an established single owner.
STATE_OWNERS = {
    "_metadata_by_guid": "qplot.windows._trusted_derived_qt",
    "_selected_detail_publication": "qplot.windows._trusted_derived_qt",
    "_selected_detail_attempt": "qplot.windows._trusted_derived_qt",
    "_restoring_selected_run_publication": "qplot.windows._database_actions",
    "_axis_range_states": "qplot.windows._plot_axis_scaling",
    "_axis_range_revisions": "qplot.windows._plot_axis_scaling",
    "_axis_scale_custom_auto_axes": "qplot.windows._plot_axis_scaling",
    "_paused_axis_links": "qplot.windows._plot_axis_scaling",
    "_cuts": "qplot.windows.plot3d",
    "_active_volume_cut": "qplot.windows.plot3d",
    "_plot_item_order": "qplot.windows._mixed_plots",
    "_drop_successor": "qplot.windows._mixed_plots",
    "_source_lifetime": "qplot.windows._plot_host",
    "_pending_overlays": "qplot.windows._plot_lifetime",
    "_source_consumers": "qplot.windows._plot_lifetime",
    "_plot_retirement_timer": "qplot.windows._plot_lifetime",
    "_trace_controls": "qplot.windows._plot1d_traces",
    "_colorbar_colormap_name": "qplot.windows._plot2d_colorbar",
    "_colorbar_manual_levels": "qplot.windows._colour_limits",
    "_heatmap_renderer_viewboxes": "qplot.windows._plot2d_layers",
    "_initial_refresh_rate": "qplot.windows._plotWin",
    "_qplot_refresh_state": "qplot.windows._refresh_interval",
    "_plot_refresh_controller": "qplot.windows._plot_refresh",
    "_plot_publication_owner": "qplot.windows._plot_refresh",
}


@dataclass(frozen=True)
class Finding:
    """One counted or reported occurrence in a source or test file."""

    kind: str
    line: int
    name: str


@dataclass
class FileReport:
    counts: Counter = field(default_factory=Counter)
    layering: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    def record_access(self, kind: str, node: ast.AST, target: str) -> None:
        self.counts[kind] += 1
        self.findings.append(Finding(kind, node.lineno, target))


def _is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _is_name(node: ast.AST | None, *names: str) -> bool:
    return isinstance(node, ast.Name) and node.id in names


def _is_super_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _is_name(node.func, "super")


def _string_argument(call: ast.Call, index: int) -> str | None:
    if len(call.args) > index:
        argument = call.args[index]
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            return argument.value
    return None


def _dotted_name(node: ast.AST) -> list[str] | None:
    """Return ``a.b.C`` as its parts when the expression is only names."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return parts[::-1]


def module_name(relative_path: str) -> str:
    """Return the dotted module name of a path below src/."""
    parts = Path(relative_path).with_suffix("").parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def package_of(module: str) -> str:
    """Return the ratchet package of a dotted qplot module or member."""
    parts = module.split(".")
    if len(parts) > 1 and parts[1] in PACKAGES:
        return parts[1]
    return "root"


def _resolve_from(node: ast.ImportFrom, current_module: str, is_package: bool) -> str:
    if not node.level:
        return node.module or ""
    base = current_module.split(".")
    if not is_package:
        base = base[:-1]
    if node.level > 1:
        base = base[: len(base) - (node.level - 1)]
    if node.module:
        base = [*base, *node.module.split(".")]
    return ".".join(base)


def _import_member(source: str, name: str) -> str:
    return source if name == "*" else f"{source}.{name}"


def _imported_modules(node: ast.Import | ast.ImportFrom, current, is_package):
    """Yield every dotted module or member path an import statement names."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name
        return
    source = _resolve_from(node, current, is_package)
    for alias in node.names:
        yield _import_member(source, alias.name)


def _docstring_nodes(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                found.add(id(body[0].value))
    return found


def _excluded_string_nodes(tree: ast.AST, relative_path: str) -> set[int]:
    excluded = _docstring_nodes(tree)
    helper_path, helper_name = SQLITE_URI_HELPER
    if relative_path == helper_path:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                and node.name == helper_name
            ):
                excluded.update(id(child) for child in ast.walk(node))
    return excluded


@dataclass
class ImportBindings:
    """Names bound by import statements anywhere in one file."""

    module_like: set[str] = field(default_factory=set)
    third_party: set[str] = field(default_factory=set)
    targets: dict[str, str] = field(default_factory=dict)


def _import_bindings(tree, current_module, is_package) -> ImportBindings:
    """Split imported names into probable modules and third-party names.

    ``import x`` always binds a module. A capitalised name imported from a qplot
    module is a project class, so private access through it still counts.
    """
    bindings = ImportBindings()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                bindings.targets[bound] = alias.name if alias.asname else bound
                bindings.module_like.add(bound)
                if alias.name.split(".")[0] != "qplot":
                    bindings.third_party.add(bound)
        elif isinstance(node, ast.ImportFrom):
            source = _resolve_from(node, current_module, is_package)
            from_qplot = source.split(".")[0] == "qplot"
            for alias in node.names:
                bound = alias.asname or alias.name
                bindings.targets[bound] = f"{source}.{alias.name}"
                if not (from_qplot and alias.name[:1].isupper()):
                    bindings.module_like.add(bound)
                if not from_qplot:
                    bindings.third_party.add(bound)
    return bindings


def _is_foreign_receiver(node: ast.AST, imported: set[str]) -> bool:
    if _is_name(node, "self", "cls") or _is_super_call(node):
        return False
    return not (isinstance(node, ast.Name) and node.id in imported)


def _parameter_defaults(args: ast.arguments) -> dict[str, ast.expr | None]:
    """Associate each shadowing parameter with its default in the outer scope."""
    values = {arg.arg: None for arg in ast.iter_child_nodes(args) if isinstance(arg, ast.arg)}
    positional = [*args.posonlyargs, *args.args]
    for arg, default in zip(reversed(positional), reversed(args.defaults), strict=False):
        values[arg.arg] = default
    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        values[arg.arg] = default
    return values


def _class_dispatches(
    tree: ast.Module, bindings: ImportBindings, project_classes: frozenset[str],
) -> set[int]:
    """Recognise project classes even when selected through a local alias.

    Keep the existing capitalised-receiver check for unresolved names. For
    lower-case and private classes use declarations, not the spelling of a
    method that might equally belong to a module, instance or Qt parent.
    """
    declared = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    found: set[int] = set()

    def capitalised(parts):
        return bool(parts) and parts[-1][:1].isupper() and parts[0] not in bindings.third_party

    def binding(expr, local):
        if isinstance(expr, ast.IfExp):
            return binding(expr.body, local) or binding(expr.orelse, local)
        parts = _dotted_name(expr)
        if not parts:
            return None
        root = parts[0]
        if isinstance(expr, ast.Name) and root in local:
            return local[root]
        if root not in local:
            target = bindings.targets.get(root, root)
            if (".".join([target, *parts[1:]]) in project_classes
                    or len(parts) == 1 and (root in declared or capitalised(parts))):
                return "class"
        if isinstance(expr, ast.Attribute) and not expr.attr[:1].isupper() and binding(expr.value, local) == "class":
            return "method"
        return None

    def walk(node, local):
        if isinstance(node, ast.ClassDef):
            local = local.copy()
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            local = local | {
                name: binding(default, local) if default is not None else None
                for name, default in _parameter_defaults(node.args).items()
            }
        elif isinstance(node, ast.Call) and node.args and _is_name(node.args[0], "self"):
            func = node.func
            # Preserve direct capitalised dispatches even for unresolved dotted names.
            parts = _dotted_name(func.value) if isinstance(func, ast.Attribute) else []
            if (capitalised(parts) and not func.attr[:1].isupper()) or binding(func, local) == "method":
                found.add(id(func))
        for child in ast.iter_child_nodes(node):
            walk(child, local)
        # The right-hand side uses the previous binding, including x = x.method(self).
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            selected = binding(node.value, local)
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    local[target.id] = selected

    walk(tree, {})
    return found


def _call_target(call: ast.Call, imports: dict[str, str]) -> str:
    parts = _dotted_name(call.func)
    if not parts:
        return ""
    return ".".join([imports.get(parts[0], parts[0]), *parts[1:]])


def _literal_imports(call: ast.Call, bindings: ImportBindings, current: str, is_package: bool):
    target = _call_target(call, bindings.targets)
    if target not in {"__import__", "builtins.__import__", "importlib.import_module"}:
        return
    name = _constant_string(_argument(call, 0, "name"))
    if name is None:
        return
    if target != "importlib.import_module":
        level = _argument(call, 4, "level")
        if isinstance(level, ast.Constant) and isinstance(level.value, int) and level.value > 0:
            relative = ast.ImportFrom(module=name, names=[], level=level.value)
            name = _resolve_from(relative, current, is_package)
        requested = _argument(call, 3, "fromlist")
        if isinstance(requested, ast.List | ast.Tuple):
            members = [_import_member(name, member) for item in requested.elts if (member := _constant_string(item))]
            if members:
                yield from members
                return
    elif name.startswith("."):
        package = _constant_string(_argument(call, 1, "package"))
        if not package:
            return
        try:
            name = importlib.util.resolve_name(name, package)
        except ImportError:
            return
    yield name


def analyse_source(
    source: str, relative_path: str, project_classes: frozenset[str] = frozenset(),
) -> FileReport:
    """Count every ratchet metric in one source file."""
    tree = ast.parse(source, filename=relative_path)
    report = FileReport()
    counts = report.counts
    excluded_strings = _excluded_string_nodes(tree, relative_path)
    current = module_name(relative_path)
    is_package = relative_path.endswith("/__init__.py")
    source_package = package_of(current)
    bindings = _import_bindings(tree, current, is_package)
    imported = bindings.module_like.difference(
        name for name, target in bindings.targets.items() if target in project_classes
    )
    # A dispatched callee is counted once, as explicit-class-dispatch.
    dispatched = _class_dispatches(tree, bindings, project_classes)

    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.Constant):
            name = node.value
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            # Includes annotated and unannotated class defaults in a mixin.
            name = node.id
        owner = STATE_OWNERS.get(name)
        if owner is not None and current != owner:
            report.layering.append(
                f"{relative_path}:{node.lineno}: {name} belongs to {owner}"
            )
        if id(node) in dispatched:
            report.record_access("explicit-class-dispatch", node, ast.unparse(node))
        elif isinstance(node, ast.Attribute):
            if _is_private_member(node.attr) and _is_foreign_receiver(node.value, imported):
                report.record_access("foreign-private-access", node, ast.unparse(node))
        elif isinstance(node, ast.Call):
            _count_call(node, report, imported, relative_path)
            for target in _literal_imports(node, bindings, current, is_package):
                _count_import(target, node, source_package, report, relative_path)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in excluded_strings and any(
                mode in node.value for mode in SQLITE_MODES
            ):
                counts["raw-sqlite-uri"] += 1
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for target in _imported_modules(node, current, is_package):
                _count_import(target, node, source_package, report, relative_path)
    return report


def _self_dict_key(call: ast.Call, mapping: ast.AST | None) -> str | None:
    if (isinstance(call.func, ast.Attribute) and call.func.attr == "get"
            and _is_name(_dict_owner(mapping), "self")):
        return ast.unparse(call.args[0]) if call.args else ""
    return None


def _count_call(node: ast.Call, report: FileReport, imported, relative_path) -> None:
    func = node.func
    builtin = _builtin_name(func)
    if builtin in ATTRIBUTE_BUILTINS and node.args:
        receiver = node.args[0]
        name = _string_argument(node, 1)
        if _is_name(receiver, "self"):
            if builtin == "getattr" and name is not None and len(node.args) == 3:
                report.record_access("self-getattr-default", node, name)
            elif builtin == "hasattr" and name is not None:
                report.record_access("self-hasattr", node, name)
        if (
            name is not None
            and _is_private(name)
            and name not in NAMEDTUPLE_API
            and _is_foreign_receiver(receiver, imported)
        ):
            report.record_access("foreign-private-access", node, f"{builtin} {ast.unparse(receiver)}.{name}")
        return
    if not isinstance(func, ast.Attribute):
        return
    if (key := _self_dict_key(node, func.value)) is not None:
        report.record_access("self-dict-get", node, key)
    if (
        func.attr == "blockSignals"
        and relative_path != SIGNAL_BLOCKING_HELPER
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value is True
    ):
        report.counts["manual-signal-blocking"] += 1


def _count_import(target, node, source_package, report, relative_path) -> None:
    parts = target.split(".")
    if parts[0] != "qplot":
        return
    target_package = package_of(target)
    if source_package in GUI_INDEPENDENT_PACKAGES and target_package == "windows":
        report.layering.append(
            f"{relative_path}:{node.lineno}: qplot.{source_package} must not import "
            f"{target}"
        )
    if target_package != source_package and any(map(_is_private, parts[1:])):
        report.record_access("cross-package-private-import", node, target)


# Test metrics. A test, or a double's own class, may use its own private state
# through ``self``/``cls``; other objects are reached through public operations.
PRIVATE_WRITE, PRIVATE_MONKEYPATCH, PRIVATE_DEFAULT_LOOKUP = TEST_METRICS
UNBOUND_ATTRIBUTE_OWNERS = ("object", "type")
DUNDER_ATTRIBUTE_SETTERS = frozenset({"__setattr__", "__delattr__"})
MONKEYPATCH_ATTRIBUTE_METHODS = frozenset({"setattr", "delattr"})
MONKEYPATCH_ITEM_METHODS = frozenset({"setitem", "delitem"})
# Methods of ``obj.__dict__`` or ``vars(obj)`` that set or remove keys.
DICT_WRITERS = frozenset({"update", "setdefault", "pop", "__setitem__", "__delitem__"})
# Container methods that mutate their receiver.
MUTATORS = DICT_WRITERS | frozenset({
    "append", "extend", "insert", "remove", "clear",
    "add", "discard", "sort", "reverse", "popitem",
    "difference_update", "intersection_update", "symmetric_difference_update",
})
# Interpreter-provided private names that tests may probe defensively.
LOOKUP_EXEMPT_RECEIVERS = ("sys",)


@dataclass
class SuiteBindings:
    """What one test file's imports and annotations bind."""

    patch: set[str] = field(default_factory=set)
    mock_modules: set[str] = field(default_factory=set)
    namespace: set[str] = field(default_factory=set)
    types_modules: set[str] = field(default_factory=set)
    # Names bound to a private qplot module, or to a member of one.
    private_names: set[str] = field(default_factory=set)
    # The dotted path each imported name is bound to.
    imported: dict[str, str] = field(default_factory=dict)
    # Modules named by import statements, including unaliased dotted imports.
    module_imports: set[str] = field(default_factory=set)
    # Only the base comparison tracks aliases of private paths and instance dictionaries.
    aliases: dict[str, ast.expr] = field(default_factory=dict)
    # Every qplot module and package, as dotted names.
    modules: frozenset[str] = frozenset()
    # Targets of annotations without a value, which write nothing.
    annotation_only: set[int] = field(default_factory=set)


def _is_private_qplot_path(path: str) -> bool:
    parts = path.split(".")
    return parts[0] == "qplot" and any(map(_is_private, parts[1:]))


def _bind_import(node: ast.Import, bindings: SuiteBindings) -> None:
    for alias in node.names:
        root = alias.name.split(".")[0]
        bindings.imported[alias.asname or root] = (
            alias.name if alias.asname else root
        )
        bindings.module_imports.add(alias.asname or root)
        if not alias.asname:
            bindings.module_imports.add(alias.name)
        if alias.name in ("mock", "unittest.mock") and alias.asname:
            bindings.mock_modules.add(alias.asname)
        elif alias.name == "mock":
            bindings.mock_modules.add("mock")
        elif alias.name == "types":
            bindings.types_modules.add(alias.asname or "types")
        elif alias.asname and _is_private_qplot_path(alias.name):
            bindings.private_names.add(alias.asname)


def _bind_import_from(node: ast.ImportFrom, bindings: SuiteBindings) -> None:
    module = node.module or ""
    for alias in node.names:
        bound = alias.asname or alias.name
        if alias.name == "*":
            continue
        bindings.imported[bound] = "." * node.level + f"{module}.{alias.name}"
        if node.level:
            continue
        if module in ("mock", "unittest.mock") and alias.name == "patch":
            bindings.patch.add(bound)
        elif module == "unittest" and alias.name == "mock":
            bindings.mock_modules.add(bound)
        elif module == "types" and alias.name == "SimpleNamespace":
            bindings.namespace.add(bound)
        elif _is_private_qplot_path(f"{module}.{alias.name}"):
            bindings.private_names.add(bound)


def _test_bindings(tree: ast.AST, modules: frozenset[str]) -> SuiteBindings:
    bindings = SuiteBindings(modules=modules)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            _bind_import(node, bindings)
        elif isinstance(node, ast.ImportFrom):
            _bind_import_from(node, bindings)
        elif isinstance(node, ast.AnnAssign) and node.value is None:
            bindings.annotation_only.add(id(node.target))
    return bindings


def _is_private_member(name: str | None) -> bool:
    return name is not None and _is_private(name) and name not in NAMEDTUPLE_API


def _is_own(node: ast.AST) -> bool:
    return _is_name(node, "self", "cls") or _is_super_call(node)


def _constant_string(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _argument(call: ast.Call, index: int, keyword: str) -> ast.AST | None:
    if len(call.args) > index:
        return call.args[index]
    for candidate in call.keywords:
        if candidate.arg == keyword:
            return candidate.value
    return None


def _has_private_segment(node: ast.AST | None, bindings: SuiteBindings) -> bool:
    """Whether an expression reaches through another object's private member.

    A name imported from a private qplot module, or bound to one, is such a
    segment unless it is only called: the result of ``helper(window)`` is a new
    receiver. A test's own private helpers are never such a segment.
    """
    called = False
    while isinstance(node, ast.Attribute | ast.Subscript | ast.Call):
        if isinstance(node, ast.Attribute):
            if _is_private_member(node.attr) and not _is_own(node.value):
                return True
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        else:
            called, node = True, node.func
    return (
        not called and isinstance(node, ast.Name) and node.id in bindings.private_names
    )


def _qplot_module_length(parts: list[str], modules: frozenset[str]) -> int:
    """Count the leading segments of a qplot path that name modules."""
    length = 0
    while length < len(parts) and ".".join(parts[: length + 1]) in modules:
        length += 1
    return length


def _is_private_target(text: str | None, modules: frozenset[str]) -> bool:
    """Whether a dotted patch target names a private member of an object.

    Module segments do not count, so patching a public name where a private
    module looks it up is free. A non-qplot path is taken to be modules up to
    its final name.
    """
    if text is None:
        return False
    parts = text.split(".")
    if parts[0] == "qplot":
        start = _qplot_module_length(parts, modules)
    else:
        start = len(parts) - 1
    return any(map(_is_private_member, parts[start:]))


def _reaches_private_attribute(node: ast.AST | None, bindings: SuiteBindings) -> bool:
    """Whether a patch receiver passes through a private attribute of an object.

    Unlike ``_has_private_segment``, module segments do not count, whether
    written out or bound by an import: ``probe.time`` reaches a private
    module's public import, not another object's private state.
    """
    beyond_call: list[ast.Attribute] = []
    direct: list[ast.Attribute] = []
    while isinstance(node, ast.Attribute | ast.Subscript | ast.Call):
        if isinstance(node, ast.Attribute):
            direct.append(node)
            node = node.value
        else:
            beyond_call.extend(direct)
            direct = []
            node = node.value if isinstance(node, ast.Subscript) else node.func
    direct.reverse()
    path = bindings.imported.get(node.id) if isinstance(node, ast.Name) else None
    if path is not None:
        root = path.split(".")
        if root[0] == "qplot":
            names = [*root, *(item.attr for item in direct)]
            skipped = _qplot_module_length(names, bindings.modules) - len(root)
        elif node.id in bindings.module_imports:
            skipped = len(direct)
        else:
            # ``from x import name`` binds an object, such as a fixture.
            skipped = 0
        direct = direct[max(skipped, 0) :]
    return any(
        _is_private_member(item.attr) and not _is_own(item.value)
        for item in (*beyond_call, *direct)
    )


def _binding(node: ast.AST | None, bindings: SuiteBindings) -> ast.AST | None:
    if isinstance(node, ast.Name):
        return bindings.aliases.get(node.id, node)
    return node


def _dict_owner(node: ast.AST | None) -> ast.AST | None:
    """Return ``obj`` for ``obj.__dict__`` or ``vars(obj)``."""
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return node.value
    if (
        isinstance(node, ast.Call)
        and _builtin_name(node.func) == "vars"
        and len(node.args) == 1
        and not node.keywords
    ):
        return node.args[0]
    return None


def _dict_constructor(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Call) and _builtin_name(node.func) == "dict"


def _private_keys(mapping: ast.AST | None, keywords=()) -> list[str]:
    """Private string keys of a dict literal and of keyword arguments."""
    keys = []
    if isinstance(mapping, ast.Dict):
        for key, value in zip(mapping.keys, mapping.values, strict=True):
            if key is None:  # **mapping in a dictionary literal
                keys.extend(_private_keys(value))
            else:
                keys.append(_constant_string(key))
    elif _dict_constructor(mapping):
        keys.extend(_private_keys(mapping.args[0] if mapping.args else None, mapping.keywords))
    for keyword in keywords:
        if keyword.arg is None:
            keys.extend(_private_keys(keyword.value))
        else:
            keys.append(keyword.arg)
    return [key for key in keys if _is_private_member(key)]


def _label(name: str | None, node: ast.AST | None) -> str:
    if name:
        return name
    return ast.unparse(node) if node is not None else ""


def _builtin_name(func: ast.AST) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute) and _is_name(func.value, "builtins"):
        return func.attr
    return None


def _is_patch(node: ast.AST, bindings: SuiteBindings) -> bool:
    """Match ``unittest.mock.patch`` as imported by the test file."""
    parts = _dotted_name(node)
    if not parts:
        return False
    if len(parts) == 1:
        return parts[0] in bindings.patch
    return parts[-1] == "patch" and (
        parts[:-1] == ["unittest", "mock"]
        or (len(parts) == 2 and parts[0] in bindings.mock_modules)
    )


def _is_namespace(node: ast.AST, bindings: SuiteBindings) -> bool:
    parts = _dotted_name(node)
    if not parts:
        return False
    if len(parts) == 1:
        return parts[0] in bindings.namespace
    return parts == ["types", "SimpleNamespace"] or (
        len(parts) == 2
        and parts[0] in bindings.types_modules
        and parts[1] == "SimpleNamespace"
    )


def _attribute_builtin_findings(builtin: str, call: ast.Call):
    if not call.args or isinstance(call.args[0], ast.Starred):
        return
    receiver = call.args[0]
    name = _string_argument(call, 1)
    if not _is_private_member(name):
        return
    if builtin == "hasattr" or (builtin == "getattr" and len(call.args) > 2):
        if not _is_name(receiver, *LOOKUP_EXEMPT_RECEIVERS):
            yield PRIVATE_DEFAULT_LOOKUP, name
    elif _is_own(receiver):
        return
    elif builtin == "getattr":
        yield TEST_PRIVATE_READ, name
    else:
        yield PRIVATE_WRITE, name


def _dunder_setter_findings(call: ast.Call):
    func = call.func
    if _is_name(func.value, *UNBOUND_ATTRIBUTE_OWNERS):
        receiver = call.args[0] if call.args else None
        name = _string_argument(call, 1)
    else:
        receiver, name = func.value, _string_argument(call, 0)
    if receiver is not None and _is_private_member(name) and not _is_own(receiver):
        yield PRIVATE_WRITE, f"{ast.unparse(receiver)}.{name}"


def _dict_method_findings(call: ast.Call, owner: ast.AST):
    """Count ``obj.__dict__``/``vars(obj)`` key writes and defaulted lookups."""
    method = call.func.attr
    if method == "get":
        key = _string_argument(call, 0)
        if _is_private_member(key) and not _is_name(owner, *LOOKUP_EXEMPT_RECEIVERS):
            yield PRIVATE_DEFAULT_LOOKUP, key
    elif method in DICT_WRITERS and not _is_own(owner):
        if method == "update":
            keys = _private_keys(call.args[0] if call.args else None, call.keywords)
        else:
            key = _string_argument(call, 0)
            keys = [key] if _is_private_member(key) else []
        yield from ((PRIVATE_WRITE, f"{ast.unparse(owner)}.{key}") for key in keys)


def _patch_receiver(call: ast.Call, bindings: SuiteBindings) -> ast.AST | None:
    """Resolve the first argument of an attribute or mapping patch."""
    method = call.func.attr if isinstance(call.func, ast.Attribute) else None
    keyword = "target"
    if method in MONKEYPATCH_ITEM_METHODS:
        keyword = "dic"
    elif method == "dict":
        keyword = "in_dict"
    receiver = _argument(call, 0, keyword)
    return _resolve_alias(receiver, bindings) or _binding(receiver, bindings)


def _patch_findings(call: ast.Call, helper: str | None, bindings: SuiteBindings):
    """Count ``patch``, ``patch.object`` and ``patch.dict`` with private targets."""
    target = _patch_receiver(call, bindings)
    if helper == "object":
        name = _constant_string(_argument(call, 1, "attribute"))
        if _is_private_member(name) or _reaches_private_attribute(target, bindings):
            yield PRIVATE_MONKEYPATCH, _label(name, target)
        return
    text = _constant_string(target)
    if text is not None:
        if _is_private_target(text, bindings.modules):
            yield PRIVATE_MONKEYPATCH, text
    elif helper == "dict":
        owner = _dict_owner(target)
        if owner is not None and not _is_own(owner):
            values = _argument(call, 1, "values")
            if keys := _private_keys(values, call.keywords):
                yield from ((PRIVATE_MONKEYPATCH, key) for key in keys)
                return
        if _reaches_private_attribute(target, bindings):
            yield PRIVATE_MONKEYPATCH, _label(None, target)


def _monkeypatch_findings(call: ast.Call, bindings: SuiteBindings):
    """Count ``monkeypatch.setattr``/``delattr``/``setitem``/``delitem``."""
    method = call.func.attr
    target = _patch_receiver(call, bindings)
    if method in MONKEYPATCH_ATTRIBUTE_METHODS:
        text = _constant_string(target)
        if text is not None:
            if _is_private_target(text, bindings.modules):
                yield PRIVATE_MONKEYPATCH, text
            return
        name = _constant_string(_argument(call, 1, "name"))
        if _is_private_member(name) or _reaches_private_attribute(target, bindings):
            yield PRIVATE_MONKEYPATCH, _label(name, target)
        return
    key = _constant_string(_argument(call, 1, "name"))
    owner = _dict_owner(target)
    if (
        owner is not None and _is_private_member(key) and not _is_own(owner)
    ) or _reaches_private_attribute(target, bindings):
        yield PRIVATE_MONKEYPATCH, _label(key, target)


def _test_call_findings(call: ast.Call, bindings: SuiteBindings):
    func = call.func
    builtin = _builtin_name(func)
    if builtin in ATTRIBUTE_BUILTINS:
        yield from _attribute_builtin_findings(builtin, call)
    elif _is_namespace(func, bindings):
        yield from ((PRIVATE_WRITE, key) for key in _private_keys(None, call.keywords))
    elif _is_patch(func, bindings):
        yield from _patch_findings(call, None, bindings)
    elif not isinstance(func, ast.Attribute):
        return
    elif func.attr in DUNDER_ATTRIBUTE_SETTERS:
        yield from _dunder_setter_findings(call)
    elif func.attr in ("object", "dict") and _is_patch(func.value, bindings):
        yield from _patch_findings(call, func.attr, bindings)
    elif (owner := _dict_owner(_binding(func.value, bindings))) is not None:
        yield from _dict_method_findings(call, owner)
    elif (
        func.attr in MONKEYPATCH_ATTRIBUTE_METHODS | MONKEYPATCH_ITEM_METHODS
        and not _is_name(func.value, "operator")
    ):
        yield from _monkeypatch_findings(call, bindings)
    elif func.attr in MUTATORS and _reaches_private_attribute(func.value, bindings):
        # Mutating another object's private container, e.g.
        # ``window._cache.update(key=1)``.
        yield PRIVATE_WRITE, ast.unparse(func)


def _membership_findings(node: ast.Compare):
    """Count ``"_x" in vars(obj)`` and ``"_x" in obj.__dict__``."""
    key = _constant_string(node.left)
    if not _is_private_member(key):
        return
    for operator, comparator in zip(node.ops, node.comparators, strict=True):
        owner = _dict_owner(comparator)
        if (
            isinstance(operator, ast.In | ast.NotIn)
            and owner is not None
            and not _is_name(owner, *LOOKUP_EXEMPT_RECEIVERS)
        ):
            yield PRIVATE_DEFAULT_LOOKUP, key


def _is_write(node: ast.Attribute | ast.Subscript, bindings: SuiteBindings) -> bool:
    return (
        isinstance(node.ctx, ast.Store | ast.Del)
        and id(node) not in bindings.annotation_only
    )


def _store_findings(node: ast.Attribute | ast.Subscript, bindings: SuiteBindings):
    """Count private writes, and report private reads, of one target or load."""
    writes = _is_write(node, bindings)
    if isinstance(node, ast.Attribute):
        name, private = node.attr, _is_private_member(node.attr)
        foreign = not _is_own(node.value)
    else:
        owner = _dict_owner(node.value)
        name = _constant_string(node.slice)
        private = owner is not None and _is_private_member(name)
        foreign = owner is not None and not _is_own(owner)
    if private and foreign:
        yield (PRIVATE_WRITE if writes else TEST_PRIVATE_READ), name
    elif writes and _has_private_segment(node.value, bindings):
        # Storing through a private member, e.g. ``window._cache["k"] = 1``.
        yield PRIVATE_WRITE, ast.unparse(node)


def _test_node_findings(node: ast.AST, bindings: SuiteBindings):
    if isinstance(node, ast.Attribute | ast.Subscript):
        yield from _store_findings(node, bindings)
    elif isinstance(node, ast.Call):
        yield from _test_call_findings(node, bindings)
    elif isinstance(node, ast.Compare):
        yield from _membership_findings(node)
    elif isinstance(node, ast.AugAssign) and isinstance(node.op, ast.BitOr):
        target = _binding(node.target, bindings)
        owner = _dict_owner(target)
        if owner is not None and not _is_own(owner):
            if keys := _private_keys(node.value):
                for key in keys:
                    yield PRIVATE_WRITE, f"{ast.unparse(owner)}.{key}"
            elif isinstance(node.target, ast.Name) and _resolve_alias(target, bindings) is not None:
                yield PRIVATE_WRITE, ast.unparse(target)
        elif (owner is None and isinstance(node.target, ast.Name)
              and (isinstance(node.value, ast.Dict) or _dict_constructor(node.value))
              and (alias := _resolve_alias(node.target, bindings)) is not None):
            # Mapping union can mutate the original row. Scalar |= only rebinds a name.
            yield PRIVATE_WRITE, ast.unparse(alias)


def analyse_test_source(
    source: str, relative_path: str, modules: frozenset[str]
) -> FileReport:
    """Count the frozen test metrics, and private reads, in one test file.

    ``modules`` lists qplot's modules and packages, to tell a private module
    in a patch target from another object's private member.
    """
    tree = ast.parse(source, filename=relative_path)
    report = FileReport()
    bindings = _test_bindings(tree, modules)
    for node in ast.walk(tree):
        for kind, name in _test_node_findings(node, bindings):
            report.counts[kind] += 1
            report.findings.append(Finding(kind, node.lineno, name))
    return report


@dataclass
class Survey:
    """Frozen counts per file, layering violations and reported test reads."""

    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    layering: list[str] = field(default_factory=list)
    reads: Counter = field(default_factory=Counter)
    project_classes: frozenset[str] = frozenset()
    # Frozen findings per test file, to locate a rise.
    findings: dict[str, list[Finding]] = field(default_factory=dict)


def _analyse_file[T](path: Path, relative: str, analyse: Callable[[str, str], T]) -> T:
    try:
        return analyse(path.read_text(encoding="utf-8"), relative)
    except SyntaxError as error:
        raise ValueError(f"Cannot parse {relative}: {error}") from error


def qplot_modules(root: Path, sources: list[Path]) -> frozenset[str]:
    """Return every qplot module and package, including namespace packages."""
    found = set()
    for path in sources:
        parts = module_name(path.relative_to(root).as_posix()).split(".")
        found.update(".".join(parts[:end]) for end in range(1, len(parts) + 1))
    return frozenset(found)


def collect(root: Path) -> Survey:
    """Survey src/qplot and, when present, the tests tree."""
    survey = Survey()
    sources = sorted((root / SOURCE_ROOT).rglob("*.py"))
    if not sources:
        raise ValueError(f"No application modules found in {SOURCE_ROOT}")
    tests = sorted((root / TEST_ROOT).rglob("*.py"))
    modules = qplot_modules(root, sources)

    def declarations(source: str, relative: str) -> list[str]:
        module = module_name(relative)
        return [
            f"{module}.{node.name}" for node in ast.parse(source, filename=relative).body
            if isinstance(node, ast.ClassDef)
        ]

    survey.project_classes = frozenset(
        name for path in sources
        for name in _analyse_file(path, path.relative_to(root).as_posix(), declarations)
    )

    def analyse_module(source: str, relative: str) -> FileReport:
        return analyse_source(source, relative, survey.project_classes)

    def analyse_test(source: str, relative: str) -> FileReport:
        return analyse_test_source(source, relative, modules)

    for paths, analyse in ((sources, analyse_module), (tests, analyse_test)):
        for path in paths:
            relative = path.relative_to(root).as_posix()
            report = _analyse_file(path, relative, analyse)
            nonzero = {
                metric: report.counts[metric]
                for metric in METRICS
                if report.counts[metric]
            }
            if nonzero:
                survey.counts[relative] = nonzero
            if report.counts[TEST_PRIVATE_READ]:
                survey.reads[relative] = report.counts[TEST_PRIVATE_READ]
            frozen = [item for item in report.findings if item.kind in TEST_METRICS]
            if frozen:
                survey.findings[relative] = frozen
            survey.layering.extend(report.layering)
    return survey


def _allowed_metrics(path: str) -> tuple[str, ...]:
    return TEST_METRICS if path.startswith(f"{TEST_ROOT}/") else SOURCE_METRICS


def load_baseline(path: Path) -> dict[str, dict[str, int]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("baseline must map source paths to metric counts")
    for source, metrics in data.items():
        if not isinstance(metrics, dict):
            raise ValueError(f"{source}: baseline entry must map metrics to counts")
        for metric, count in metrics.items():
            if metric not in _allowed_metrics(source):
                raise ValueError(f"{source}: unknown metric {metric!r}")
            if type(count) is not int or count < 1:
                raise ValueError(f"{source}: {metric} must be a positive integer")
    return data


def write_baseline(path: Path, counts: dict[str, dict[str, int]]) -> None:
    ordered = {
        source: {metric: counts[source][metric] for metric in sorted(counts[source])}
        for source in sorted(counts)
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8")


def compare(baseline, current) -> tuple[list[str], list[str]]:
    """Return (increases, stale decreases) as readable lines."""
    increases, stale = [], []
    for source in sorted(set(baseline) | set(current)):
        before = baseline.get(source, {})
        after = current.get(source, {})
        for metric in METRICS:
            old, new = before.get(metric, 0), after.get(metric, 0)
            line = f"{source}: {metric}: baseline {old}, current {new}"
            if new > old:
                increases.append(line)
            elif new < old:
                stale.append(line)
    return increases, stale


def rising_findings(baseline, current, findings) -> list[str]:
    """Locate every finding of each test file and metric above its baseline."""
    lines = []
    for source in sorted(findings):
        before, after = baseline.get(source, {}), current.get(source, {})
        for metric in TEST_METRICS:
            if after.get(metric, 0) > before.get(metric, 0):
                lines.extend(
                    f"{source}:{item.line}: {metric} {item.name}"
                    for item in findings[source]
                    if item.kind == metric
                )
    return lines


def totals(counts) -> Counter:
    total = Counter()
    for metrics in counts.values():
        total.update(metrics)
    return total


def _print_totals(counts) -> None:
    total = totals(counts)
    for metric in METRICS:
        print(f"  {metric}: {total[metric]}")


def _print_reads(reads: Counter, shown: int = 5) -> None:
    """Report private reads in tests; they are never frozen or failed."""
    print(
        f"Private reads of other objects in tests (reported only): "
        f"{sum(reads.values())}"
    )
    for path, count in sorted(reads.items(), key=lambda item: (-item[1], item[0]))[
        :shown
    ]:
        print(f"  {path}: {count}")


def _report_increases(increases, located) -> None:
    print("Architecture ratchet counts rose above the baseline:", file=sys.stderr)
    for line in increases:
        print(f"  {line}", file=sys.stderr)
    if located:
        print("Findings in each rising test file and metric:", file=sys.stderr)
        for line in located:
            print(f"  {line}", file=sys.stderr)
    print("A renamed file starts with a zero baseline. Clear counted patterns before the move.", file=sys.stderr)
    print(GUIDANCE, file=sys.stderr)


# Key each operation by its lexical owner, independently of line movement.
# Reuse the frozen write and patch predicates. Reads remain advisory.
REVIEW_CALLS = frozenset({
    "sqlite3.connect", "apsw.Connection", "os.remove", "os.unlink",
    "os.rename", "os.replace", "os.link", "shutil.move", "shutil.rmtree",
})


def _review_call(node: ast.Call, bindings: SuiteBindings) -> str | None:
    target = _call_target(node, bindings.imported)
    if target in REVIEW_CALLS or (
        target.startswith("qcodes.")
        and target.rpartition(".")[2].startswith(("connect", "initialise_or_create_database_at", "load_"))
    ):
        return target
    func = node.func
    if isinstance(func, ast.Attribute) and (
        func.attr in {"unlink", "rename"}
        or (func.attr == "replace" and len(node.args) == 1 and not node.keywords)
    ):
        return ast.unparse(func)
    return None


def _mutation_target(call: ast.Call, name: str, bindings: SuiteBindings) -> str:
    """Distinguish owners of the same member without recording assigned values."""
    func = call.func
    if _builtin_name(func) in {"setattr", "delattr"} or (
        isinstance(func, ast.Attribute)
        and func.attr in MONKEYPATCH_ATTRIBUTE_METHODS | MONKEYPATCH_ITEM_METHODS | {"object", "dict"}
    ):
        receiver = _patch_receiver(call, bindings)
        if receiver is not None and not isinstance(receiver, ast.Constant):
            owner = ast.unparse(receiver)
            return owner if name == owner else f"{owner}.{name}"
    return name


def _module_receiver(receiver: ast.AST, bindings: SuiteBindings, parameters: frozenset[str]) -> bool:
    parts = _dotted_name(receiver)
    if not parts or parts[0] in parameters:
        return False
    if ".".join(parts) in bindings.module_imports:
        return True
    root = bindings.imported.get(parts[0])
    return root is not None and ".".join([root, *parts[1:]]) in bindings.modules


def _mapping_lookup(node: ast.AST | None) -> ast.Subscript | None:
    """A mapping's get can return the same nested value as indexing."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get" and 1 <= len(node.args) <= 2 and not node.keywords):
        return ast.Subscript(value=node.func.value, slice=node.args[0], ctx=ast.Load())
    return None


def _resolve_alias(node: ast.AST | None, bindings: SuiteBindings) -> ast.expr | None:
    """Substitute a known private root, keeping attribute and index paths intact."""
    if isinstance(node, ast.Name):
        # An instance dictionary alone is not private. Only its private keys are.
        alias = bindings.aliases.get(node.id)
        return alias if _has_private_segment(alias, bindings) else None
    if (receiver := _dict_owner(node)) is not None:
        # vars(row) grants the same access as row.__dict__, even for public
        # keys when the row itself belongs to another object's private state.
        root = _tracked_alias(receiver, bindings)
        if root is not None and _has_private_segment(root, bindings):
            return ast.Attribute(value=root, attr="__dict__", ctx=ast.Load())
        return None
    node = _mapping_lookup(node) or node
    if isinstance(node, ast.Subscript):
        receiver = _dict_owner(_binding(node.value, bindings))
        name = _constant_string(node.slice)
    elif isinstance(node, ast.Call) and _builtin_name(node.func) == "getattr":
        receiver = node.args[0] if node.args else None
        name = _string_argument(node, 1)
    else:
        receiver = name = None
    if receiver is not None and not _is_own(receiver) and _is_private_member(name):
        return ast.Attribute(value=_resolve_alias(receiver, bindings) or receiver, attr=name, ctx=ast.Load())
    if isinstance(node, ast.Attribute | ast.Subscript):
        owner = _resolve_alias(node.value, bindings)
        if owner is not None:
            if isinstance(node, ast.Attribute):
                return ast.Attribute(value=owner, attr=node.attr, ctx=node.ctx)
            return ast.Subscript(value=owner, slice=node.slice, ctx=node.ctx)
    return None


def _tracked_alias(value: ast.expr, bindings: SuiteBindings) -> ast.expr | None:
    """Follow private paths and instance dictionaries, never arbitrary call results."""
    if isinstance(value, ast.Name):
        return bindings.aliases.get(value.id)
    if (resolved := _resolve_alias(value, bindings)) is not None:
        return resolved
    if (lookup := _mapping_lookup(value)) is not None:
        # Do not follow independent results such as snapshot().get(key).
        if _tracked_alias(lookup.value, bindings) is None:
            return None
        value = lookup
    if _dict_owner(value) is not None:
        return value
    if isinstance(value, ast.Attribute | ast.Subscript) and _has_private_segment(value, bindings):
        return value
    return None


def _ownership_sites(path: str, source: str, modules: frozenset[str]):
    tree = ast.parse(source, filename=path)
    test = path.startswith(f"{TEST_ROOT}/")
    bindings = _test_bindings(tree, modules)
    if not test:
        # An imported helper in production is not a test replacement target.
        bindings.private_names.clear()

    def walk(node, scope, bindings, parameters):
        if isinstance(node, ast.ClassDef):
            scope = f"{scope}.{node.name}" if scope else node.name
            bindings = replace(bindings, aliases={})
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            if not isinstance(node, ast.Lambda):
                scope = f"{scope}.{node.name}" if scope else node.name
            defaults = _parameter_defaults(node.args)
            parameters = parameters.union(defaults)
            captured = {name: alias for name, default in defaults.items()
                        if default is not None and (alias := _tracked_alias(default, bindings)) is not None}
            bindings = replace(bindings, aliases={
                **{key: value for key, value in bindings.aliases.items() if key not in defaults},
                **captured,
            })

        for kind, name in _test_node_findings(node, bindings):
            if (test and kind == PRIVATE_DEFAULT_LOOKUP and isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                    and (owner := _dict_owner(bindings.aliases.get(node.func.value.id))) is not None):
                # The per-file counts see direct lookups. Aliases need lexical bindings.
                yield (scope, "private-default-lookup", node.func.attr, f"{ast.unparse(owner)}.{name}"), node.lineno
            if kind not in (PRIVATE_WRITE, PRIVATE_MONKEYPATCH):
                continue
            if isinstance(node, ast.Call):
                operation = ast.unparse(node.func)
                target = _mutation_target(node, name, bindings)
            elif isinstance(node, ast.AugAssign):
                operation, target = type(node.op).__name__, name
            else:
                operation = type(node.ctx).__name__
                target = ast.unparse(node)
            yield (scope, kind.removeprefix("test-"), operation, target), node.lineno

        if isinstance(node, ast.Attribute | ast.Subscript) and _is_write(node, bindings):
            receiver = node.value
            if owner := _resolve_alias(node, bindings):
                yield (scope, "alias-write", type(node.ctx).__name__, ast.unparse(owner)), node.lineno
            elif (test and isinstance(node, ast.Attribute) and _module_receiver(receiver, bindings, parameters)
                  and not _has_private_segment(node, bindings)):
                yield (scope, "module-replacement", "assign", ast.unparse(node)), node.lineno
        elif isinstance(node, ast.Call):
            func = node.func
            if not test and isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                key = _self_dict_key(node, bindings.aliases.get(func.value.id))
                if key is not None:
                    yield (scope, "self-dict-get", "get", key), node.lineno
            if (isinstance(func, ast.Attribute) and func.attr in MUTATORS
                    and (owner := _resolve_alias(func.value, bindings))):
                yield (scope, "alias-mutation", func.attr, ast.unparse(owner)), node.lineno
            if (_builtin_name(func) in {"setattr", "delattr"} and node.args
                    and (owner := _resolve_alias(node.args[0], bindings))
                    and not _is_private_member(_string_argument(node, 1))):
                member = _string_argument(node, 1) or "?"
                yield (scope, "alias-write", ast.unparse(func), f"{ast.unparse(owner)}.{member}"), node.lineno
            if not test and (target := _review_call(node, bindings)):
                yield (scope, "review", "file or database operation", target), node.lineno

        for child in ast.iter_child_nodes(node):
            yield from walk(child, scope, bindings, parameters)

        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = _tracked_alias(node.value, bindings)
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                bindings.aliases.pop(target.id, None)
                if value is not None:
                    bindings.aliases[target.id] = value

    yield from walk(tree, "", bindings, frozenset())


def new_ownership_sites(path: str, before: str, after: str, modules: frozenset[str]):
    """Report new operations, even when deletions offset their per-file counts."""
    previous = Counter(key for key, _ in _ownership_sites(path, before, modules))
    errors, review = [], []
    for key, line in _ownership_sites(path, after, modules):
        if previous[key]:
            previous[key] -= 1
            continue
        owner, kind, operation, target = key
        message = f"{path}:{line}: {owner or '<module>'}: {kind} {operation} {target}"
        (review if kind == "review" else errors).append(message)
    return errors, review


def new_private_accesses(
    path: str, before: str, after: str, project_classes: frozenset[str] = frozenset(),
) -> list[str]:
    """Permit moves within a file, but no substitution of one counted access for another."""
    previous = Counter((item.kind, item.name) for item in analyse_source(before, path, project_classes).findings)
    errors = []
    for item in analyse_source(after, path, project_classes).findings:
        key = item.kind, item.name
        if previous[key]:
            previous[key] -= 1
        else:
            errors.append(f"{path}:{item.line}: {item.kind} {item.name}")
    return errors


def compare_ownership(root: Path, base: str, project_classes: frozenset[str]) -> list[str]:
    """Read the base blobs directly from Git, without executing base code."""
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root).decode("utf-8")

    commit = git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    directories = (SOURCE_ROOT, TEST_ROOT)
    changed = git("diff", "--no-renames", "--name-only", "-z", "--diff-filter=AMT",
                  commit, "--", *directories)
    untracked = git("ls-files", "--others", "--exclude-standard", "-z", "--", *directories)
    previous = set(git("ls-tree", "-r", "--name-only", "-z", commit, "--", *directories).split("\0"))
    modules = qplot_modules(root, list((root / SOURCE_ROOT).rglob("*.py")))
    violations = []
    for path in sorted(set((changed + untracked).split("\0"))):
        if not path.endswith(".py"):
            continue
        before = git("show", f"{commit}:{path}") if path in previous else ""
        after = (root / path).read_text(encoding="utf-8")
        errors, review = new_ownership_sites(path, before, after, modules)
        violations.extend(errors)
        if path.startswith(f"{SOURCE_ROOT}/"):
            violations.extend(new_private_accesses(path, before, after, project_classes))
        for item in review:
            print(f"Review access and lifetime: {item}")
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument(
        "--baseline", type=Path, help=f"default: <root>/{DEFAULT_BASELINE}"
    )
    parser.add_argument(
        "--base-commit", help="compare ownership sites in changed files with this Git revision",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--compare-with", type=Path,
        help="reject counts above the baseline from the pull request base",
    )
    mode.add_argument(
        "--update",
        action="store_true",
        help="record lowered counts; refuses to raise any count or add a file",
    )
    mode.add_argument(
        "--init",
        action="store_true",
        help="write the first baseline; refuses to overwrite an existing one",
    )
    args = parser.parse_args(argv)
    baseline_path = args.baseline or args.root / DEFAULT_BASELINE

    try:
        survey = collect(args.root)
        if args.base_commit:
            violations = compare_ownership(args.root, args.base_commit, survey.project_classes)
            if violations:
                print("New ownership violations relative to the base commit:", file=sys.stderr)
                for violation in violations:
                    print(f"  {violation}", file=sys.stderr)
                return 1
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as error:
        print(f"Architecture ratchet failed: {error}", file=sys.stderr)
        return 1
    current, layering = survey.counts, survey.layering
    _print_reads(survey.reads)
    if layering:
        print("Layering violations (no baseline applies):", file=sys.stderr)
        for line in layering:
            print(f"  {line}", file=sys.stderr)

    if args.init:
        if baseline_path.exists():
            print(
                f"Refusing to overwrite existing baseline {baseline_path}; "
                "use --update to lower counts.",
                file=sys.stderr,
            )
            return 1
        if layering:
            return 1
        write_baseline(baseline_path, current)
        print(f"Wrote initial baseline {baseline_path}. Totals:")
        _print_totals(current)
        return 0

    try:
        baseline = load_baseline(baseline_path)
        if args.compare_with:
            raised, _ = compare(load_baseline(args.compare_with), baseline)
            if raised:
                print("Architecture baseline counts rose above the PR base:", file=sys.stderr)
                for line in raised:
                    print(f"  {line}", file=sys.stderr)
                return 1
    except (OSError, ValueError) as error:
        print(f"Invalid architecture baseline: {error}", file=sys.stderr)
        return 1
    increases, stale = compare(baseline, current)
    located = rising_findings(baseline, current, survey.findings)

    if args.update:
        if increases:
            print("Refusing to update: --update never raises a count.", file=sys.stderr)
            _report_increases(increases, located)
            return 1
        if stale:
            write_baseline(baseline_path, current)
            print(f"Lowered {len(stale)} baseline count(s):")
            for line in stale:
                print(f"  {line}")
        else:
            print("Baseline already matches the current counts.")
        return 1 if layering else 0

    failed = bool(layering)
    if increases:
        _report_increases(increases, located)
        failed = True
    if stale:
        print(
            "Architecture ratchet counts fell below the baseline. Lock in the "
            "improvement with: python scripts/check_architecture_ratchet.py --update",
            file=sys.stderr,
        )
        for line in stale:
            print(f"  {line}", file=sys.stderr)
        failed = True
    if failed:
        return 1
    print("Architecture ratchet holds. Totals:")
    _print_totals(current)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
