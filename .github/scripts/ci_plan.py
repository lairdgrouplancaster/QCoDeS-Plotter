"""Keep routine desktop CI lean; validate every Python fully before releases."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

PYTHON_VERSIONS = ("3.12", "3.13", "3.14")
PROJECT_FILE = Path(__file__).resolve().parents[2] / "pyproject.toml"


def minimum_pyqt6_version(project_file: Path = PROJECT_FILE) -> str:
    """Test the runtime floor declared by the application, without a second pin."""
    project = tomllib.loads(project_file.read_text(encoding="utf-8"))["project"]
    for requirement in project["dependencies"]:
        match = re.fullmatch(r"PyQt6>=([0-9]+(?:\.[0-9]+)+)", requirement)
        if match:
            return match[1]
    raise ValueError("CI requires an explicit PyQt6>=VERSION runtime dependency.")


def routine_path(path: str) -> bool:
    """Allow ordinary UI, analysis, test and documentation changes only."""
    if path in {"README.md", "CHANGELOG.md", "CONTRIBUTING.md"}:
        return True
    if path.startswith((
        "tests/infrastructure/", "tests/ci_timings.json", "tests/_ci_", "tests/conftest.py",
        "tests/datahandling/", "tests/lifecycle/",
        "src/qplot/tools/worker.py", "src/qplot/tools/volume_worker.py",
        "src/qplot/windows/_database", "src/qplot/windows/_trusted",
        "src/qplot/windows/_snapshot", "src/qplot/windows/_shutdown",
        "src/qplot/windows/_test_database", "src/qplot/windows/_export_paths",
    )):
        return False
    return path.startswith((
        "src/qplot/windows/", "src/qplot/tools/", "src/qplot/configuration/",
        "src/qplot/assets/", "src/qplot/resources/", "tests/", "docs/",
    ))


def routine_diff(base_sha: str) -> bool:
    """Require a complete, non-empty comparison before reducing coverage."""
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha) or base_sha == "0" * 40:
        return False
    # Include both paths of a rename, even when a build input moves into docs.
    try:
        result = subprocess.run(
            ["git", "diff", "--no-renames", "--name-only", "-z", base_sha, "HEAD", "--"],
            capture_output=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return False
    if not result.stdout.endswith(b"\0"):
        return False
    return all(routine_path(path) for path in os.fsdecode(result.stdout[:-1]).split("\0"))


def validation_mode(
    event_name: str,
    ref: str,
    full_validation: str,
    base_sha: str = "",
) -> tuple[bool, str]:
    """A release, schedule or explicit full request always wins over the diff."""
    if ref.startswith("refs/tags/"):
        return True, "Release tag requires full validation."
    if event_name == "schedule":
        return True, "Weekly validation."
    if full_validation == "true":
        return True, "Full validation explicitly requested."
    if full_validation != "false":
        return True, "Validation override unavailable or invalid."
    if event_name in {"push", "pull_request"}:
        if routine_diff(base_sha):
            return False, "Only routine application, test or documentation files changed."
        return True, "Sensitive or unrecognised changes, or no reliable comparison."
    if event_name in {"workflow_dispatch", "workflow_call"}:
        return False, "Routine validation explicitly requested."
    return True, "Unknown event requires full validation."


# macOS runners are the scarce resource, so each macOS runner also performs the
# compiler-free installation checks for its Python version. Those checks create
# their own virtual environment, scrub PIP_*/PYTHON* variables and install only
# the audited wheels, so sharing a runner does not share an environment. Other
# platforms keep separate installation jobs.
FOLDED_INSTALLATIONS = frozenset({"macos-arm64", "macos-intel"})
# Routine runs build the native wheel inside the single macOS job instead of
# waiting for a separate runner. Full and release runs keep the dedicated native
# jobs, which publish the artifacts that release preparation consumes.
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


def check_matrix(full_validation: bool) -> dict[str, list[dict[str, str]]]:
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
            test_list = "pytest-compatibility.txt" if full_validation else "pytest-compatibility-routine.txt"
            entries.append({**row, "suite": "compatibility", "test-list": f".github/{test_list}"})

    if full_validation:
        for platform in RUNNERS:
            for version in PYTHON_VERSIONS:
                add(platform, version, "latest", PARTITIONS.get(platform, 0))
            for version in PYTHON_VERSIONS:
                add(platform, version, minimum, installation=platform in FOLDED_INSTALLATIONS)
    else:
        add("windows-x64", "3.14", "latest", PARTITIONS["windows-x64"])
        add("windows-x64", "3.12", minimum)
        add("windows-x64", "3.13", "latest")
        add("macos-arm64", "3.14", "latest", inline_native=True, installation=True)
        add("macos-intel", "3.12", "latest", inline_native=True, installation=True)
    return {"include": entries}


def installation_matrix(full_validation: bool) -> dict[str, list[dict[str, str]]]:
    entries = []
    for platform, (runner, name) in RUNNERS.items():
        if platform in FOLDED_INSTALLATIONS:
            continue  # Performed by that platform's check rows marked "installation".
        versions = PYTHON_VERSIONS if full_validation else ROUTINE_INSTALLATIONS.get(platform, ())
        entries.extend({
            "platform": platform,
            "os-name": name,
            "os": runner,
            "native-artifact": f"qplotter-native-{platform}",
            "python-version": version,
        } for version in versions)
    return {"include": entries}


def platform_matrices(full_validation: bool) -> dict[str, dict]:
    """Keep each consumer dependent only on its own platform's native build."""
    checks = check_matrix(full_validation)["include"]
    installations = installation_matrix(full_validation)["include"]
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
    full_validation, reason = validation_mode(
        event,
        os.environ.get("GITHUB_REF", ""),
        os.environ.get("QPLOT_FULL_VALIDATION", ""),
        os.environ.get("QPLOT_BASE_SHA", ""),
    )
    platforms = platform_matrices(full_validation)
    outputs = {
        "full-validation": str(full_validation).lower(),
        "platforms": json.dumps(platforms, separators=(",", ":")),
        "reason": reason,
    }
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for key, value in outputs.items():
            output.write(f"{key}={value}\n")
    summary = f"CI mode: {'full' if full_validation else 'routine'}. {reason}"
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as output:
            print(summary, file=output)


if __name__ == "__main__":
    main()
