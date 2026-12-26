"""Choose the documentation, routine, intermediate or comprehensive CI tier for one run.

Each path belongs to one tier, and a run uses the highest tier of any changed
path. Only native code needs comprehensive CI before merging. The nightly run
gives every other change the same checks after it reaches main.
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

# Compiled for each platform, so only the whole matrix can check it.
NATIVE_DIRECTORY = "native/"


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
    """Return the tier that a change to one path needs before it is merged."""
    if documentation_path(path):
        return "documentation"
    if routine_path(path):
        return "routine"
    return "comprehensive" if path.startswith(NATIVE_DIRECTORY) else "intermediate"


def git_output(*arguments: str) -> bytes | None:
    try:
        return subprocess.run(["git", *arguments], capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def merge_matches_pull_request(base_sha: str) -> bool:
    """Whether a push only merged a branch whose files already equal the result.

    The pull request run tested exactly those files. A squashed or direct push
    has no second parent, and a merge that combined changes has a new tree.
    """
    revisions = git_output("rev-parse", "HEAD^1", "HEAD^{tree}", "HEAD^2^{tree}")
    if revisions is None:
        return False
    match revisions.decode("ascii", "replace").split():
        case [previous_tip, merged_tree, branch_tree]:
            return previous_tip == base_sha and merged_tree == branch_tree
    return False


def comparison_base(event_name: str, pushed_from: str) -> str:
    """Return the commit of main that the checked-out change is compared with.

    A pull request run checks out its merge with the current main, whose tip is
    the first parent. The base that GitHub records with the pull request can be
    older, and is then missing from the shallow checkout.
    """
    if event_name != "pull_request":
        return pushed_from
    # Only a merge has a second parent. For anything else HEAD^1 could hide
    # earlier commits, so report no base.
    parents = git_output("rev-parse", "HEAD^1", "HEAD^2")
    return parents.decode("ascii", "replace").split()[0] if parents else ""


def diff_tier(base_sha: str) -> str:
    """Require a complete, non-empty comparison before reducing coverage."""
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha) or base_sha == "0" * 40:
        return "comprehensive"
    # Include both paths of a rename, even when a build input moves into docs.
    diff = git_output("diff", "--no-renames", "--name-only", "-z", base_sha, "HEAD", "--")
    if not diff or not diff.endswith(b"\0"):
        return "comprehensive"
    paths = os.fsdecode(diff[:-1]).split("\0")
    if not all(paths):
        return "comprehensive"
    return max(map(path_tier, paths), key=TIERS.index)


DIFF_REASONS = {
    "documentation": "Only documentation changed, so no application tests are needed.",
    "routine": "Only routine files changed.",
    "intermediate": "Changes outside the routine and native areas.",
    "comprehensive": "Native code changed, or there is no reliable comparison.",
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
        return "comprehensive", "Nightly validation."
    if full_validation == "true":
        return "comprehensive", "Comprehensive validation explicitly requested."
    if full_validation != "false" or intermediate_validation not in {"true", "false"}:
        return "comprehensive", "Validation override unavailable or invalid."
    intermediate_requested = intermediate_validation == "true"
    if event_name in {"push", "pull_request"}:
        if event_name == "push" and merge_matches_pull_request(base_sha):
            return "documentation", "This merge is identical to the pull request that was tested."
        tier = diff_tier(base_sha)
        if intermediate_requested and TIERS.index(tier) < TIERS.index("intermediate"):
            return "intermediate", "Intermediate validation explicitly requested."
        return tier, DIFF_REASONS[tier]
    if event_name in {"workflow_dispatch", "workflow_call"}:
        # A manual run has no diff, so it always tests the application.
        requested = "intermediate" if intermediate_requested else "routine"
        return requested, f"{requested.capitalize()} validation explicitly requested."
    return "comprehensive", "Unknown event requires comprehensive validation."


# Routine and intermediate runs use one macOS job per architecture, which builds
# the native wheel itself instead of waiting for a separate runner. Comprehensive
# runs have several consumers of each wheel and keep the dedicated native jobs,
# whose artifacts release preparation consumes.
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
# The Python versions whose compiler-free installation each tier must check. Rows
# of check_matrix marked "installation" check theirs on the same runner, after the
# tests, because GitHub limits how many jobs run at once and has few macOS runners.
# The checks create their own virtual environment, scrub PIP_*/PYTHON* variables
# and install only the audited wheels, so sharing a runner does not share an
# environment. installation_matrix gives every pair that no row took its own job.
ONE_INSTALLATION_PER_MAC = {"macos-arm64": ("3.14",), "macos-intel": ("3.12",)}
INSTALLATION_CHECKS = {
    "documentation": {},
    "routine": {"windows-x64": ("3.14",), **ONE_INSTALLATION_PER_MAC},
    "intermediate": {"windows-x64": PYTHON_VERSIONS, "linux-x86_64": PYTHON_VERSIONS,
                     **ONE_INSTALLATION_PER_MAC},
    "comprehensive": dict.fromkeys(RUNNERS, PYTHON_VERSIONS),
}


def check_matrix(tier: str) -> dict[str, list[dict[str, str]]]:
    minimum = minimum_pyqt6_version()
    entries = []

    def add(platform: str, version: str, qt: str, partitions: int = 0, *,
            inline_native: bool = False, installation: bool = False) -> None:
        assert not installation or not partitions
        assert not installation or version in INSTALLATION_CHECKS[tier][platform]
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

    def add_all_versions(platform: str, *, installation: bool) -> None:
        for version in PYTHON_VERSIONS:
            add(platform, version, "latest", PARTITIONS.get(platform, 0))
        for version in PYTHON_VERSIONS:
            add(platform, version, minimum, installation=installation)

    if tier == "comprehensive":
        for platform in RUNNERS:
            add_all_versions(platform, installation=platform.startswith("macos"))
    elif tier in {"routine", "intermediate"}:
        add("windows-x64", "3.14", "latest", PARTITIONS["windows-x64"])
        add("windows-x64", "3.12", minimum, installation=tier == "intermediate")
        add("windows-x64", "3.13", "latest", installation=tier == "intermediate")
        add("macos-arm64", "3.14", "latest", inline_native=True, installation=True)
        add("macos-intel", "3.12", "latest", inline_native=True, installation=True)
        if tier == "intermediate":
            # These jobs last a few minutes. Linux coverage and packaging add full
            # suites on Python 3.14 and 3.12.
            add_all_versions("linux-x86_64", installation=True)
    elif tier != "documentation":  # No application checks for documentation.
        raise ValueError(f"Unknown CI tier: {tier!r}")
    return {"include": entries}


def installation_matrix(tier: str) -> dict[str, list[dict[str, str]]]:
    """Give each installation check that no compatibility row performs its own job."""
    shared = {(row["native-artifact"], row["python-version"])
              for row in check_matrix(tier)["include"] if row.get("installation")}
    entries = []
    for platform, versions in INSTALLATION_CHECKS[tier].items():
        runner, name = RUNNERS[platform]
        artifact = f"qplotter-native-{platform}"
        entries.extend({
            "platform": platform,
            "os-name": name,
            "os": runner,
            "native-artifact": artifact,
            "python-version": version,
        } for version in versions if (artifact, version) not in shared)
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
        comparison_base(event, os.environ.get("QPLOT_PUSH_BASE_SHA", "")),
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
