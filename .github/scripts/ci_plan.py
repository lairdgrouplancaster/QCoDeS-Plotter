"""Choose the documentation, routine, intermediate or comprehensive CI tier for one run.

Each path belongs to the lowest tier whose allowlist names it, and a run uses
the highest tier of any changed path. Unlisted paths need comprehensive CI.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

PYTHON_VERSIONS = ("3.12", "3.13", "3.14")
PROJECT_FILE = Path(__file__).resolve().parents[2] / "pyproject.toml"
# Ordered from least to most coverage.
TIERS = ("documentation", "routine", "intermediate", "comprehensive")

# Pages, their images and the site navigation, with everything under docs/. No
# application test reads them. The Documentation workflow builds the site, and
# CI still checks the README in the package metadata.
DOCUMENTATION_FILES = frozenset({"README.md", "CHANGELOG.md", "CONTRIBUTING.md", "mkdocs.yml"})

# Application modules outside the routine allowlist that only compute, plan
# bounded reads or present results. Modules that open databases, protect files,
# choose writable paths or supervise processes must stay out of this list.
# Calling the protected readers is fine: they own the boundary. The three modules
# that use SQLite directly open only private temporary or in-memory data.
INTERMEDIATE_MODULES = frozenset(f"src/qplot/{name}.py" for name in (
    "_desktop_associations", "_desktop_bootstrap", "_desktop_shortcut", "_desktop_sidecars",
    "_icons", "_macos_identity", "_macos_window", "_metadata", "_number_formatting",
    "_testdata_samples", "_testdata_specifications", "_update_presentation", "_version", "_windows_launcher",
    "desktop", "diagnostics", "updates",
    "datahandling/_database_info", "datahandling/_numeric_arrays",
    "datahandling/_trusted_cache_codec", "datahandling/_trusted_grid_sampling",
    "datahandling/_trusted_preview_raster", "datahandling/_trusted_query_metadata",
    "datahandling/_trusted_result_layout", "datahandling/complex_data",
    "datahandling/csv_export", "datahandling/dimensions", "datahandling/export_data",
    "datahandling/heatmap_reduction", "datahandling/measurement_exception",
    "datahandling/numeric_samples", "datahandling/parameter_data",
    "datahandling/plot_progress", "datahandling/run_metadata", "datahandling/source_activity",
    "datahandling/trusted_array_preview", "datahandling/trusted_derived_rendering",
    "datahandling/trusted_heatmap", "datahandling/trusted_live_queries",
    "datahandling/trusted_plot", "datahandling/trusted_presentation", "datahandling/trusted_query_types",
    "datahandling/trusted_snapshot", "datahandling/trusted_work_coordinator",
    "datahandling/trusted_work_scheduler", "datahandling/volume",
    "tools/volume_worker", "tools/worker",
    "windows/_database_actions", "windows/_database_detail_controller",
    "windows/_database_detail_state", "windows/_database_detail_ui",
    "windows/_database_load_controller", "windows/_database_load_publication",
    "windows/_database_load_state", "windows/_database_load_ui",
    "windows/_database_refresh_controller",
    "windows/_database_refresh_ui", "windows/_fenced_work", "windows/_run_selection",
    "windows/_snapshot_session", "windows/_trusted_derived_qt",
))
# Development files whose whole effect is exercised by intermediate CI, which
# keeps every packaging and installation check, or that no CI tier runs. The CI
# matrix, release tools and Windows privilege scripts are deliberately absent.
INTERMEDIATE_FILES = frozenset({
    ".github/coverage-combine.toml", ".github/coverage-subprocess.toml",
    ".github/pytest-compatibility.txt", ".github/pytest-compatibility-routine.txt",
    ".github/pytest-subprocess-coverage.txt",
    ".github/workflows/documentation.yml", ".github/workflows/extended-checks.yml",
    ".gitattributes", ".gitignore", "MANIFEST.in",
    ".readthedocs.yaml", "limits-mockup.html",
    "requirements/analysis.txt", "requirements/docs.txt",
    "requirements/images.txt", "requirements/screenshots.txt",
    "scripts/README.md", "scripts/benchmark_metrics.py", "scripts/benchmark_plot_launch.py",
    "scripts/capture_demo_screenshots.py", "scripts/check_typing_inventory.py",
    "scripts/docs_hooks.py", "scripts/extended_checks.py", "scripts/render_icons.py",
    "scripts/report_ci_runs.py", "scripts/update_ci_timings.py",
    "scripts/validate_distribution.py", "scripts/write_build_info.py",
})


def minimum_pyqt6_version(project_file: Path = PROJECT_FILE) -> str:
    """Test the runtime floor declared by the application, without a second pin."""
    project = tomllib.loads(project_file.read_text(encoding="utf-8"))["project"]
    for requirement in project["dependencies"]:
        match = re.fullmatch(r"PyQt6>=([0-9]+(?:\.[0-9]+)+)", requirement)
        if match:
            return match[1]
    raise ValueError("CI requires an explicit PyQt6>=VERSION runtime dependency.")


def documentation_path(path: str) -> bool:
    """Allow only files that no application, packaging or CI code runs."""
    return path in DOCUMENTATION_FILES or path.startswith("docs/")


def routine_path(path: str) -> bool:
    """Allow ordinary UI, analysis and test changes only."""
    if path == "scripts/architecture_baseline.json":
        return True
    if path.startswith((
        "tests/infrastructure/", "tests/ci_timings.json", "tests/_ci_", "tests/conftest.py",
        "tests/datahandling/", "tests/lifecycle/",
        "src/qplot/tools/worker.py", "src/qplot/tools/volume_worker.py",
        "src/qplot/windows/_database", "src/qplot/windows/_trusted",
        "src/qplot/windows/_snapshot", "src/qplot/windows/_shutdown",
        "src/qplot/windows/_test_database", "src/qplot/windows/_export_paths",
        "src/qplot/windows/_export_sources",
        # Fencing shared by the database load, refresh and detail, plot refresh
        # and preview controllers.
        "src/qplot/windows/_fenced_work",
        # The main window's selected run, shared by the database controllers.
        "src/qplot/windows/_run_selection",
    )):
        return False
    return path.startswith((
        "src/qplot/windows/", "src/qplot/tools/", "src/qplot/configuration/",
        "src/qplot/assets/", "src/qplot/resources/", "tests/",
    ))


def path_tier(path: str) -> str:
    """Return the lowest tier that adequately checks a change to one path."""
    if documentation_path(path):
        return "documentation"
    if routine_path(path):
        return "routine"
    if (
        path in INTERMEDIATE_MODULES or path in INTERMEDIATE_FILES
        # Full suites on Windows, Apple Silicon and Linux exercise test changes.
        or path.startswith("tests/")
        # Repository notes such as AGENTS.md.
        or ("/" not in path and path.endswith(".md"))
    ):
        return "intermediate"
    return "comprehensive"


def git_output(*arguments: str) -> bytes | None:
    try:
        return subprocess.run(["git", *arguments], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def only_typing_lists_changed(base_sha: str) -> bool:
    """Every new module edits the mypy lists, which all tiers check identically."""
    remaining = []
    for revision in (base_sha, "HEAD"):
        text = git_output("show", f"{revision}:pyproject.toml")
        try:
            project = tomllib.loads((text or b"").decode("utf-8"))
        except ValueError:
            return False
        if "project" not in project:
            return False
        # Only the two inventory entries are exempt, never mypy settings or overrides.
        try:
            files = project["tool"]["mypy"]["files"]
            deferred = project["tool"]["qplot"]["typing"]["deferred"]
        except (KeyError, TypeError):
            return False
        if not isinstance(files, list) or not all(isinstance(path, str) for path in files):
            return False
        if not isinstance(deferred, dict) or not all(isinstance(reason, str) for reason in deferred.values()):
            return False
        del project["tool"]["mypy"]["files"]
        del project["tool"]["qplot"]["typing"]["deferred"]
        # repr distinguishes values such as true and 1, which compare equal.
        remaining.append(repr(project))
    return remaining[0] == remaining[1]


def diff_tier(base_sha: str) -> str:
    """Require a complete, non-empty comparison before reducing coverage."""
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha) or base_sha == "0" * 40:
        return "comprehensive"
    # Include both paths of a rename, even when a build input moves into docs.
    diff = git_output("diff", "--no-renames", "--name-only", "-z", base_sha, "HEAD", "--")
    if not diff or not diff.endswith(b"\0"):
        return "comprehensive"
    tiers = {
        "intermediate" if path == "pyproject.toml" and only_typing_lists_changed(base_sha)
        else path_tier(path)
        for path in os.fsdecode(diff[:-1]).split("\0")
    }
    return max(tiers, key=TIERS.index)


DIFF_REASONS = {
    "documentation": "Only documentation changed, so no application tests are needed.",
    "routine": "Only routine files changed.",
    "intermediate": "Substantial changes outside the routine and comprehensive-only areas.",
    "comprehensive": "Sensitive or unrecognised changes, or no reliable comparison.",
}


def validation_mode(
    event_name: str,
    ref: str,
    full_validation: str,
    base_sha: str = "",
    intermediate_validation: str = "false",
) -> tuple[str, str]:
    """A release, schedule or explicit full request always wins over the diff."""
    if ref.startswith("refs/tags/"):
        return "comprehensive", "Release tag requires comprehensive validation."
    if event_name == "schedule":
        return "comprehensive", "Weekly validation."
    if full_validation == "true":
        return "comprehensive", "Comprehensive validation explicitly requested."
    if full_validation != "false" or intermediate_validation not in {"true", "false"}:
        return "comprehensive", "Validation override unavailable or invalid."
    intermediate_requested = intermediate_validation == "true"
    if event_name in {"push", "pull_request"}:
        tier = diff_tier(base_sha)
        if intermediate_requested and TIERS.index(tier) < TIERS.index("intermediate"):
            return "intermediate", "Intermediate validation explicitly requested."
        return tier, DIFF_REASONS[tier]
    if event_name in {"workflow_dispatch", "workflow_call"}:
        # A manual run has no diff, so it always tests the application.
        requested = "intermediate" if intermediate_requested else "routine"
        return requested, f"{requested.capitalize()} validation explicitly requested."
    return "comprehensive", "Unknown event requires comprehensive validation."


# macOS runners are the scarce resource, so each macOS runner also performs the
# compiler-free installation checks for its Python version. Those checks create
# their own virtual environment, scrub PIP_*/PYTHON* variables and install only
# the audited wheels, so sharing a runner does not share an environment. Other
# platforms keep separate installation jobs.
FOLDED_INSTALLATIONS = frozenset({"macos-arm64", "macos-intel"})
# Routine runs build the native wheel inside the single macOS job instead of
# waiting for a separate runner. Higher tiers have several consumers of each wheel
# and keep the dedicated native jobs, whose artifacts release preparation consumes.
INLINE_NATIVE_BUILDS = {
    "macos-arm64": ("cp311-macosx_arm64", "arm64"),
    "macos-intel": ("cp311-macosx_x86_64", "x86_64"),
}
RUNNERS = {
    "windows-x64": ("windows-2025", "Windows x64"),
    "macos-arm64": ("macos-latest", "macOS ARM64"),
    "macos-intel": ("macos-15-intel", "macOS Intel"),
    "linux-x86_64": ("ubuntu-latest", "Linux x86_64"),
}
PARTITIONS = {"windows-x64": 4, "macos-arm64": 2}
ROUTINE_INSTALLATIONS = {"windows-x64": ("3.14",)}


def check_matrix(tier: str) -> dict[str, list[dict[str, str]]]:
    minimum = minimum_pyqt6_version()
    entries = []

    def add(platform: str, version: str, qt: str, partitions: int = 0, *,
            inline_native: bool = False, installation: bool = False) -> None:
        assert not (inline_native or installation) or platform in FOLDED_INSTALLATIONS
        assert not installation or not partitions
        row = {
            "os": RUNNERS[platform][0],
            "python-version": version,
            "native-artifact": f"qplotter-native-{platform}",
            "qt-version": qt,
            "qt-requirement": "PyQt6" if qt == "latest" else f"PyQt6=={qt}",
        }
        if inline_native:
            row["native-build"], row["native-arch"] = INLINE_NATIVE_BUILDS[platform]
        if installation:
            row["installation"] = True
        if partitions:
            entries.extend({**row, "suite": "full", "partition": f"{index}/{partitions}"}
                           for index in range(1, partitions + 1))
        else:
            test_list = "pytest-compatibility-routine.txt" if tier == "routine" else "pytest-compatibility.txt"
            entries.append({**row, "suite": "compatibility", "test-list": f".github/{test_list}"})

    def add_all_versions(platform: str) -> None:
        for version in PYTHON_VERSIONS:
            add(platform, version, "latest", PARTITIONS.get(platform, 0))
        for version in PYTHON_VERSIONS:
            add(platform, version, minimum, installation=platform in FOLDED_INSTALLATIONS)

    if tier == "comprehensive":
        for platform in RUNNERS:
            add_all_versions(platform)
    elif tier == "intermediate":
        # Contains every routine combination. The full suites run on the newest
        # Python; Linux coverage and packaging add full suites on 3.14 and 3.12.
        add("windows-x64", "3.14", "latest", PARTITIONS["windows-x64"])
        add("windows-x64", "3.12", minimum)
        add("windows-x64", "3.13", "latest")
        add("macos-arm64", "3.14", "latest", PARTITIONS["macos-arm64"])
        for version in PYTHON_VERSIONS:
            add("macos-arm64", version, minimum, installation=True)
        # Intel has no full suite, so these rows alternate the two Qt versions.
        add("macos-intel", "3.12", "latest", installation=True)
        add("macos-intel", "3.13", minimum, installation=True)
        add("macos-intel", "3.14", "latest", installation=True)
        # Linux runners are plentiful and these jobs last about three minutes.
        add_all_versions("linux-x86_64")
    elif tier == "routine":
        add("windows-x64", "3.14", "latest", PARTITIONS["windows-x64"])
        add("windows-x64", "3.12", minimum)
        add("windows-x64", "3.13", "latest")
        add("macos-arm64", "3.14", "latest", inline_native=True, installation=True)
        add("macos-intel", "3.12", "latest", inline_native=True, installation=True)
    elif tier != "documentation":  # No application checks for documentation.
        raise ValueError(f"Unknown CI tier: {tier!r}")
    return {"include": entries}


def installation_matrix(tier: str) -> dict[str, list[dict[str, str]]]:
    entries = []
    if tier == "documentation":
        return {"include": entries}
    for platform, (runner, name) in RUNNERS.items():
        if platform in FOLDED_INSTALLATIONS:
            continue  # Performed by that platform's check rows marked "installation".
        versions = ROUTINE_INSTALLATIONS.get(platform, ()) if tier == "routine" else PYTHON_VERSIONS
        entries.extend({
            "platform": platform,
            "os-name": name,
            "os": runner,
            "native-artifact": f"qplotter-native-{platform}",
            "python-version": version,
        } for version in versions)
    return {"include": entries}


def platform_matrices(tier: str) -> dict[str, dict]:
    """Keep each consumer dependent only on its own platform's native build."""
    checks = check_matrix(tier)["include"]
    installations = installation_matrix(tier)["include"]
    result = {}
    for platform in RUNNERS:
        rows = [row for row in installations if row["platform"] == platform]
        result[platform] = {
            "checks": {"include": [row for row in checks
                                   if row["native-artifact"] == f"qplotter-native-{platform}"]},
            "installations": {"include": rows},
            # A reusable workflow cannot run a job over an empty matrix.
            "has-installations": bool(rows),
        }
    return result


def main() -> None:
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    tier, reason = validation_mode(
        event,
        os.environ.get("GITHUB_REF", ""),
        os.environ.get("QPLOT_FULL_VALIDATION", ""),
        os.environ.get("QPLOT_BASE_SHA", ""),
        os.environ.get("QPLOT_INTERMEDIATE_VALIDATION", ""),
    )
    outputs = {
        "tier": tier,
        "platforms": json.dumps(platform_matrices(tier), separators=(",", ":")),
        "reason": reason,
    }
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for key, value in outputs.items():
            output.write(f"{key}={value}\n")
    summary = f"CI tier: {tier}. {reason}"
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as output:
            print(summary, file=output)


if __name__ == "__main__":
    main()
