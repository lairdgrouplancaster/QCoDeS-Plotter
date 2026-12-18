"""Stop known complexity patterns in src/qplot from growing.

Each source file's pattern counts are compared with a committed baseline. A
count above its baseline fails, as does a count below it, so that improvements
are recorded with ``--update``. ``--update`` only lowers counts or removes
entries; raising one needs a deliberate, reviewed edit of the baseline file.
Packages other than qplot.windows must never import qplot.windows.
"""

import argparse
import ast
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

SOURCE_ROOT = "src/qplot"
DEFAULT_BASELINE = "scripts/architecture_baseline.json"
GUIDANCE = (
    "See the 'Architecture ratchet' section of Agents.md: fix the pattern at the "
    "owner of the invariant instead of raising the baseline."
)

METRICS = (
    "self-dict-get",
    "self-getattr-default",
    "self-hasattr",
    "foreign-private-access",
    "explicit-class-dispatch",
    "manual-signal-blocking",
    "raw-sqlite-uri",
    "cross-package-private-import",
)
PACKAGES = frozenset({"windows", "datahandling", "tools", "configuration"})
GUI_INDEPENDENT_PACKAGES = frozenset({"datahandling", "tools", "configuration"})
NAMEDTUPLE_API = frozenset(
    {"_replace", "_asdict", "_fields", "_make", "_field_defaults"}
)
ATTRIBUTE_BUILTINS = frozenset({"getattr", "setattr", "hasattr", "delattr"})
SIGNAL_BLOCKING_HELPER = "src/qplot/windows/_signal_blocking.py"
SQLITE_URI_HELPER = ("src/qplot/datahandling/readonly.py", "sqlite_read_only_uri")
SQLITE_MODES = ("mode=ro", "mode=rw")


@dataclass
class FileReport:
    counts: Counter = field(default_factory=Counter)
    layering: list[str] = field(default_factory=list)


def _is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _is_name(node: ast.AST, *names: str) -> bool:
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


def _imported_modules(node: ast.Import | ast.ImportFrom, current, is_package):
    """Yield every dotted module or member path an import statement names."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name
        return
    source = _resolve_from(node, current, is_package)
    for alias in node.names:
        yield source if alias.name == "*" else f"{source}.{alias.name}"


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
                bindings.module_like.add(bound)
                if alias.name.split(".")[0] != "qplot":
                    bindings.third_party.add(bound)
        elif isinstance(node, ast.ImportFrom):
            source = _resolve_from(node, current_module, is_package)
            from_qplot = source.split(".")[0] == "qplot"
            for alias in node.names:
                bound = alias.asname or alias.name
                if not (from_qplot and alias.name[:1].isupper()):
                    bindings.module_like.add(bound)
                if not from_qplot:
                    bindings.third_party.add(bound)
    return bindings


def _is_foreign_receiver(node: ast.AST, imported: set[str]) -> bool:
    if _is_name(node, "self", "cls") or _is_super_call(node):
        return False
    return not (isinstance(node, ast.Name) and node.id in imported)


def _is_class_dispatch(call: ast.Call, bindings: ImportBindings) -> bool:
    """Match ``Class.method(self, ...)`` on a project class.

    Constructors (``QtCore.QTimer(self)``) and calls on third-party classes,
    such as ``QFileDialog.getOpenFileName(self, ...)``, pass ``self`` as a
    parent rather than dispatching to an inherited implementation.
    """
    func = call.func
    if not (
        isinstance(func, ast.Attribute)
        and call.args
        and _is_name(call.args[0], "self")
        and not func.attr[:1].isupper()
    ):
        return False
    parts = _dotted_name(func.value)
    return (
        bool(parts)
        and parts[-1][:1].isupper()
        and parts[0] not in bindings.third_party
    )


def analyse_source(source: str, relative_path: str) -> FileReport:
    """Count every ratchet metric in one source file."""
    tree = ast.parse(source, filename=relative_path)
    report = FileReport()
    counts = report.counts
    excluded_strings = _excluded_string_nodes(tree, relative_path)
    current = module_name(relative_path)
    is_package = relative_path.endswith("/__init__.py")
    source_package = package_of(current)
    bindings = _import_bindings(tree, current, is_package)
    imported = bindings.module_like
    # A dispatched callee is counted once, as explicit-class-dispatch.
    dispatched = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_class_dispatch(node, bindings)
    }
    counts["explicit-class-dispatch"] = len(dispatched)

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if (
                _is_private(node.attr)
                and node.attr not in NAMEDTUPLE_API
                and id(node) not in dispatched
                and _is_foreign_receiver(node.value, imported)
            ):
                counts["foreign-private-access"] += 1
        elif isinstance(node, ast.Call):
            _count_call(node, counts, imported, relative_path)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in excluded_strings and any(
                mode in node.value for mode in SQLITE_MODES
            ):
                counts["raw-sqlite-uri"] += 1
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for target in _imported_modules(node, current, is_package):
                _count_import(target, node, source_package, report, relative_path)
    return report


def _count_call(node: ast.Call, counts, imported, relative_path) -> None:
    func = node.func
    if isinstance(func, ast.Name) and func.id in ATTRIBUTE_BUILTINS and node.args:
        receiver = node.args[0]
        name = _string_argument(node, 1)
        if _is_name(receiver, "self"):
            if func.id == "getattr" and name is not None and len(node.args) == 3:
                counts["self-getattr-default"] += 1
            elif func.id == "hasattr" and name is not None:
                counts["self-hasattr"] += 1
        if (
            name is not None
            and _is_private(name)
            and name not in NAMEDTUPLE_API
            and _is_foreign_receiver(receiver, imported)
        ):
            counts["foreign-private-access"] += 1
        return
    if not isinstance(func, ast.Attribute):
        return
    if (
        func.attr == "get"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "__dict__"
        and _is_name(func.value.value, "self")
    ):
        counts["self-dict-get"] += 1
    if (
        func.attr == "blockSignals"
        and relative_path != SIGNAL_BLOCKING_HELPER
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value is True
    ):
        counts["manual-signal-blocking"] += 1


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
        report.counts["cross-package-private-import"] += 1


def collect(root: Path) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Return nonzero counts per file and every layering violation."""
    counts: dict[str, dict[str, int]] = {}
    layering: list[str] = []
    paths = sorted((root / SOURCE_ROOT).rglob("*.py"))
    if not paths:
        raise ValueError(f"No application modules found in {SOURCE_ROOT}")
    for path in paths:
        relative = path.relative_to(root).as_posix()
        try:
            report = analyse_source(path.read_text(encoding="utf-8"), relative)
        except SyntaxError as error:
            raise ValueError(f"Cannot parse {relative}: {error}") from error
        nonzero = {
            metric: report.counts[metric] for metric in METRICS if report.counts[metric]
        }
        if nonzero:
            counts[relative] = nonzero
        layering.extend(report.layering)
    return counts, layering


def load_baseline(path: Path) -> dict[str, dict[str, int]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("baseline must map source paths to metric counts")
    for source, metrics in data.items():
        if not isinstance(metrics, dict):
            raise ValueError(f"{source}: baseline entry must map metrics to counts")
        for metric, count in metrics.items():
            if metric not in METRICS:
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


def totals(counts) -> Counter:
    total = Counter()
    for metrics in counts.values():
        total.update(metrics)
    return total


def _print_totals(counts) -> None:
    total = totals(counts)
    for metric in METRICS:
        print(f"  {metric}: {total[metric]}")


def _report_increases(increases) -> None:
    print("Architecture ratchet counts rose above the baseline:", file=sys.stderr)
    for line in increases:
        print(f"  {line}", file=sys.stderr)
    print(
        "A renamed file must have its baseline entry moved by hand in the same "
        "change.",
        file=sys.stderr,
    )
    print(GUIDANCE, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument(
        "--baseline", type=Path, help=f"default: <root>/{DEFAULT_BASELINE}"
    )
    mode = parser.add_mutually_exclusive_group()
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
        current, layering = collect(args.root)
    except (OSError, ValueError) as error:
        print(f"Architecture ratchet failed: {error}", file=sys.stderr)
        return 1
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
    except (OSError, ValueError) as error:
        print(f"Invalid architecture baseline: {error}", file=sys.stderr)
        return 1
    increases, stale = compare(baseline, current)

    if args.update:
        if increases:
            print("Refusing to update: --update never raises a count.", file=sys.stderr)
            _report_increases(increases)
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
        _report_increases(increases)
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
