"""Reduced CI tiers need a verified diff or an explicit manual selection."""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.pure
SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/ci_plan.py"
if not SCRIPT.is_file():
    pytest.skip("CI policy is not shipped in source distributions", allow_module_level=True)
spec = importlib.util.spec_from_file_location("ci_plan", SCRIPT)
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)


TIERS = ("documentation", "routine", "intermediate", "comprehensive")


@pytest.mark.parametrize("intermediate,tier", [("false", "routine"), ("true", "intermediate")])
@pytest.mark.parametrize("event_name,ref", [
    ("workflow_dispatch", "refs/heads/topic"),
    ("workflow_call", "refs/heads/main"),
])
def test_explicit_smaller_tiers_are_available(event_name, ref, intermediate, tier):
    actual, reason = plan.validation_mode(event_name, ref, "false", "", intermediate)
    assert actual == tier and tier in reason.lower()


@pytest.mark.parametrize("intermediate", ["true", "false", "", "unexpected"])
@pytest.mark.parametrize("event_name", [
    "push", "pull_request", "workflow_dispatch", "workflow_call", "unexpected",
])
def test_explicit_full_validation_wins_for_every_event(event_name, intermediate):
    tier, reason = plan.validation_mode(event_name, "refs/heads/main", "true", "", intermediate)
    assert tier == "comprehensive" and reason


@pytest.mark.parametrize("intermediate", ["true", "false"])
@pytest.mark.parametrize("event_name", ["push", "workflow_dispatch", "workflow_call"])
@pytest.mark.parametrize("ref", ["refs/tags/v1.7.0", "refs/tags/native-and-app/v1.7.0"])
def test_release_tags_cannot_reduce_validation(event_name, ref, intermediate):
    assert plan.validation_mode(event_name, ref, "false", "", intermediate)[0] == "comprehensive"


@pytest.mark.parametrize("override", ["", "TRUE", "False", "unexpected"])
@pytest.mark.parametrize("event_name", ["push", "workflow_dispatch", "workflow_call"])
def test_missing_or_invalid_override_selects_comprehensive_validation(event_name, override):
    for arguments in ((override, "", "false"), (override, "", "true"), ("false", "", override)):
        assert plan.validation_mode(event_name, "refs/heads/main", *arguments)[0] == "comprehensive"


@pytest.mark.parametrize("intermediate", ["true", "false"])
@pytest.mark.parametrize("event_name", ["", "schedule", "unexpected", "push", "pull_request"])
def test_schedule_unknown_events_and_missing_comparisons_are_comprehensive(event_name, intermediate):
    assert plan.validation_mode(event_name, "refs/heads/main", "false", "", intermediate)[0] == "comprehensive"


@pytest.mark.parametrize("changed,expected", [
    ("documentation", "intermediate"), ("routine", "intermediate"), ("intermediate", "intermediate"), ("comprehensive", "comprehensive"),
])
def test_intermediate_request_raises_but_never_lowers_the_diff_tier(monkeypatch, changed, expected):
    monkeypatch.setattr(plan, "diff_tier", lambda base: changed)
    assert plan.validation_mode("push", "refs/heads/main", "false", "a" * 40, "true")[0] == expected
    assert plan.validation_mode("push", "refs/heads/main", "false", "a" * 40, "false")[0] == changed


# (runner, Python, Qt, suite, partitions, folded installation); "min" is the Qt floor.
WINDOWS, ARM, INTEL, LINUX = "windows-2025", "macos-latest", "macos-15-intel", "ubuntu-latest"
ALL_PYTHONS = ("3.12", "3.13", "3.14")
EXPECTED_CHECKS = {
    "documentation": set(),
    "routine": {
        (WINDOWS, "3.14", "latest", "full", 4, False),
        (WINDOWS, "3.12", "min", "compatibility", 0, False),
        (WINDOWS, "3.13", "latest", "compatibility", 0, False),
        (ARM, "3.14", "latest", "compatibility", 0, True),
        (INTEL, "3.12", "latest", "compatibility", 0, True),
    },
    "intermediate": {
        (WINDOWS, "3.14", "latest", "full", 4, False),
        (WINDOWS, "3.12", "min", "compatibility", 0, False),
        (WINDOWS, "3.13", "latest", "compatibility", 0, False),
        (ARM, "3.14", "latest", "full", 2, False),
        (ARM, "3.12", "min", "compatibility", 0, True),
        (ARM, "3.13", "min", "compatibility", 0, True),
        (ARM, "3.14", "min", "compatibility", 0, True),
        (INTEL, "3.12", "latest", "compatibility", 0, True),
        (INTEL, "3.13", "min", "compatibility", 0, True),
        (INTEL, "3.14", "latest", "compatibility", 0, True),
        *((LINUX, version, qt, "compatibility", 0, False)
          for version in ALL_PYTHONS for qt in ("min", "latest")),
    },
    "comprehensive": {
        *((runner, version, "latest", "full", count, False)
          for runner, count in ((WINDOWS, 4), (ARM, 2)) for version in ALL_PYTHONS),
        *((runner, version, "latest", "compatibility", 0, False)
          for runner in (INTEL, LINUX) for version in ALL_PYTHONS),
        *((runner, version, "min", "compatibility", 0, runner in (ARM, INTEL))
          for runner in (WINDOWS, ARM, INTEL, LINUX) for version in ALL_PYTHONS),
    },
}


@pytest.mark.parametrize("tier", TIERS)
def test_every_platform_python_and_qt_combination_is_explicit(tier):
    minimum = plan.minimum_pyqt6_version()
    expected = sorted(
        (runner, version, qt, suite, f"{index}/{partitions}" if partitions else "", folded)
        for runner, version, qt, suite, partitions, folded in EXPECTED_CHECKS[tier]
        for index in range(1, max(partitions, 1) + 1)
    )
    entries = plan.check_matrix(tier)["include"]
    assert sorted(
        (row["os"], row["python-version"], "min" if row["qt-version"] == minimum else row["qt-version"],
         row["suite"], row.get("partition", ""), row.get("installation", False)) for row in entries
    ) == expected
    assert len(entries) == {"documentation": 0, "routine": 8, "intermediate": 20, "comprehensive": 36}[tier]
    artifacts = {WINDOWS: "windows-x64", ARM: "macos-arm64", INTEL: "macos-intel", LINUX: "linux-x86_64"}
    test_list = f".github/pytest-compatibility{'-routine' if tier == 'routine' else ''}.txt"
    assert (SCRIPT.parents[2] / test_list).is_file()
    for row in entries:
        assert row["native-artifact"] == f"qplotter-native-{artifacts[row['os']]}"
        assert row["qt-requirement"] == ("PyQt6" if row["qt-version"] == "latest" else f"PyQt6=={minimum}")
        assert row.get("test-list") == (test_list if row["suite"] == "compatibility" else None)


def test_each_tier_contains_the_coverage_of_the_tier_below():
    """A full suite includes the compatibility tests for the same combination."""
    def coverage(tier):
        pairs = set()
        for row in plan.check_matrix(tier)["include"]:
            key = row["os"], row["python-version"], row["qt-version"]
            pairs.add((*key, "compatibility"))
            if row["suite"] == "full":
                pairs.add((*key, "full", row["partition"]))
        separate, folded = installation_pairs(tier)
        return pairs | separate | folded

    for lower, higher in zip(TIERS, TIERS[1:], strict=False):
        assert coverage(lower) < coverage(higher)


@pytest.mark.parametrize("tier", ["", "full", "Routine", None])
def test_unknown_tier_fails_planning(tier):
    with pytest.raises(ValueError, match="Unknown CI tier"):
        plan.platform_matrices(tier)


def test_minimum_qt_is_read_from_application_metadata(tmp_path):
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\ndependencies = ["numpy>=2", "PyQt6>=6.10.2"]\n')
    assert plan.minimum_pyqt6_version(project) == "6.10.2"


@pytest.mark.parametrize("requirements", [[], ["PyQt6"], ["PyQt6~=6.9"], ["PyQt6>=6.9,<7"]])
def test_ambiguous_qt_floor_fails_planning_instead_of_silently_omitting_coverage(tmp_path, requirements):
    project = tmp_path / "pyproject.toml"
    project.write_text(f'[project]\ndependencies = {json.dumps(requirements)}\n')
    with pytest.raises(ValueError, match="explicit PyQt6>=VERSION"):
        plan.minimum_pyqt6_version(project)


MACOS_RUNNERS = {"macos-latest", "macos-15-intel"}


def installation_pairs(tier):
    """Every (platform, Python) pair that gets a compiler-free installation check."""
    separate = {(row["platform"], row["python-version"])
                for row in plan.installation_matrix(tier)["include"]}
    runners = {runner: f"{'macos-arm64' if runner == 'macos-latest' else 'macos-intel'}"
               for runner in MACOS_RUNNERS}
    folded = [(runners[row["os"]], row["python-version"], row)
              for row in plan.check_matrix(tier)["include"] if row.get("installation")]
    assert len({(platform, version) for platform, version, _ in folded}) == len(folded)
    return separate, {(platform, version) for platform, version, _ in folded}


@pytest.mark.parametrize("tier", TIERS)
def test_every_desktop_installation_check_still_runs_in_one_place(tier):
    separate, folded = installation_pairs(tier)
    expected = set() if tier == "documentation" else {
        ("macos-arm64", "3.14"), ("macos-intel", "3.12"), ("windows-x64", "3.14"),
    } if tier == "routine" else {
        (platform, version) for platform in ("macos-arm64", "macos-intel", "windows-x64", "linux-x86_64")
        for version in ALL_PYTHONS
    }
    assert not separate & folded
    assert separate | folded == expected
    # macOS never uses a separate installation runner; other platforms always do.
    assert {platform for platform, _ in separate}.isdisjoint({"macos-arm64", "macos-intel"})
    assert {platform for platform, _ in folded} <= {"macos-arm64", "macos-intel"}
    for row in plan.installation_matrix(tier)["include"]:
        assert set(row) == {"platform", "os-name", "os", "native-artifact", "python-version"}
        assert row["native-artifact"] == f"qplotter-native-{row['platform']}"


@pytest.mark.parametrize("tier", TIERS)
def test_installation_rows_run_in_the_shared_runner_without_dropping_the_check_row(tier):
    entries = plan.check_matrix(tier)["include"]
    folded = [row for row in entries if row.get("installation")]
    assert len(folded) == {"documentation": 0, "routine": 2}.get(tier, 6)
    assert all(row["installation"] is True and row["suite"] == "compatibility"
               and "partition" not in row and row["os"] in MACOS_RUNNERS for row in folded)
    if tier == "comprehensive":
        # Attach to the minimum-Qt compatibility row, which is off the critical path.
        assert {row["qt-version"] for row in folded} == {plan.minimum_pyqt6_version()}


def test_inline_native_builds_exist_only_in_routine_macos_rows_and_match_the_native_jobs():
    for tier in ("intermediate", "comprehensive"):
        assert not [row for row in plan.check_matrix(tier)["include"] if "native-build" in row]
    rows = [row for row in plan.check_matrix("routine")["include"] if "native-build" in row]
    assert {row["os"] for row in rows} == MACOS_RUNNERS and len(rows) == 2
    ci = (SCRIPT.parents[1] / "workflows/ci.yml").read_text()
    for row in rows:
        job = ci.split(f"\n  {row['native-artifact'].replace('qplotter-native-', 'native-')}:\n", 1)[1]
        job = job.split("\n\n", 1)[0]
        assert f"build: {row['native-build']}\n" in job
        assert f"arch: {row['native-arch']}\n" in job
        assert f"artifact-name: {row['native-artifact']}\n" in job
        assert f"os: {row['os']}\n" in job


def test_inline_native_build_uses_the_same_pinned_builder_as_the_native_job():
    workflows = SCRIPT.parents[1] / "workflows"
    native = (workflows / "ci-native.yml").read_text()
    platform = (workflows / "ci-platform.yml").read_text()
    pin = "python -m pip install cibuildwheel==4.3.0 build twine"
    assert pin in native and pin in platform
    assert "CIBW_BUILD: ${{ matrix.native-build }}" in platform
    assert "python -m cibuildwheel native --output-dir dist" in platform
    # The inline wheel must be built before the test environment installs anything.
    assert platform.index("Build and repair native platform wheel") < platform.index("- name: Set up Python\n")
    assert platform.index("- name: Set up Python\n") < platform.index("Install package and test tools")


def runner_allocations(tier):
    """Matrix and native-build jobs per platform, excluding the fixed Linux jobs."""
    counts = {platform: len(matrices["checks"]["include"]) + len(matrices["installations"]["include"])
              for platform, matrices in plan.platform_matrices(tier).items()}
    for platform in counts:
        # Documentation needs no wheel. Routine macOS rows build theirs inline.
        counts[platform] += not (tier == "documentation" or tier == "routine" and platform.startswith("macos"))
    return counts


def test_runner_allocations_stay_within_the_documented_budget():
    assert {tier: runner_allocations(tier) for tier in TIERS} == {
        "documentation": {"windows-x64": 0, "macos-arm64": 0, "macos-intel": 0, "linux-x86_64": 0},
        "routine": {"windows-x64": 8, "macos-arm64": 1, "macos-intel": 1, "linux-x86_64": 1},
        "intermediate": {"windows-x64": 10, "macos-arm64": 6, "macos-intel": 4, "linux-x86_64": 10},
        "comprehensive": {"windows-x64": 19, "macos-arm64": 10, "macos-intel": 7, "linux-x86_64": 10},
    }


DOCUMENTATION_PATHS = (
    "docs/testing.md", "docs/assets/example.png", "docs/css/tables.css", "docs/new-page.md",
    "README.md", "CHANGELOG.md", "CONTRIBUTING.md", "mkdocs.yml",
)
ROUTINE_PATHS = (
    "scripts/architecture_baseline.json",
    "src/qplot/windows/plot3d.py", "src/qplot/windows/_preferences.py",
    "src/qplot/tools/plot_processing.py", "src/qplot/configuration/config_schema.json",
    "src/qplot/assets/icon.svg", "tests/windows/test_plot_lifetime.py", "tests/tools/test_general.py",
)
INTERMEDIATE_PATHS = (
    "src/qplot/datahandling/trusted_live_queries.py", "src/qplot/datahandling/trusted_heatmap.py",
    "src/qplot/datahandling/volume.py", "src/qplot/datahandling/csv_export.py",
    "src/qplot/tools/worker.py", "src/qplot/tools/volume_worker.py", "src/qplot/_metadata.py",
    "src/qplot/windows/_database_actions.py", "src/qplot/windows/_database_load_controller.py",
    "src/qplot/windows/_fenced_work.py", "src/qplot/windows/_run_selection.py",
    "src/qplot/windows/_trusted_derived_qt.py", "src/qplot/desktop.py",
    "tests/datahandling/test_readonly.py", "tests/lifecycle/test_shutdown_supervisor.py",
    "tests/conftest.py", "tests/_ci_scheduling.py", "tests/ci_timings.json",
    "tests/infrastructure/test_ci_plan.py", ".github/pytest-compatibility.txt",
    ".github/pytest-compatibility-routine.txt", ".github/workflows/documentation.yml",
    "requirements/analysis.txt", "scripts/validate_distribution.py", "scripts/update_ci_timings.py",
    "MANIFEST.in", "AGENTS.md",
    # Unlike the pages, these can change how the documentation is built or checked.
    ".readthedocs.yaml", "requirements/docs.txt", "scripts/docs_hooks.py",
)
COMPREHENSIVE_PATHS = (
    "scripts/check_architecture_ratchet.py", "scripts/architecture_baseline.json.bak",
    # Native reader, database access and source protection.
    "native/src/qplot_native/reader.c", "native/README.md",
    "src/qplot/datahandling/trusted_live.py", "src/qplot/datahandling/_trusted_live_helper.py",
    "src/qplot/datahandling/_trusted_live_protocol.py", "src/qplot/datahandling/trusted_live_service.py",
    "src/qplot/datahandling/trusted_live_supervisor.py", "src/qplot/datahandling/trusted_derived_cache.py",
    "src/qplot/datahandling/file_identity.py", "src/qplot/datahandling/readonly.py",
    "src/qplot/datahandling/readSQL.py", "src/qplot/datahandling/database.py",
    "src/qplot/datahandling/database_export.py", "src/qplot/datahandling/_database_probe.py",
    "src/qplot/datahandling/cloud_files.py", "src/qplot/datahandling/qcodes_cache.py",
    # Choosing which files qPlot may write.
    "src/qplot/_auxiliary_paths.py", "src/qplot/windows/_database_export.py",
    "src/qplot/windows/_export_paths.py", "src/qplot/windows/_export_sources.py",
    "src/qplot/windows/_test_database.py", "src/qplot/testdata.py",
    # Process supervision and startup.
    "src/qplot/__main__.py", "src/qplot/_shutdown_supervisor.py", "src/qplot/_process_shutdown.py",
    "src/qplot/_shutdown_protocol.py", "src/qplot/_windows_shutdown_job.py",
    "src/qplot/windows/_shutdown_coordinator.py", "src/qplot/windows/_shutdown_resources.py",
    # CI selection, matrices and Windows privileges.
    ".github/workflows/ci.yml", ".github/workflows/ci-platform.yml", ".github/workflows/ci-native.yml",
    ".github/scripts/ci_plan.py", ".github/scripts/run-unprivileged-windows.ps1",
    # Releases and dependencies.
    ".github/workflows/release.yml", ".github/workflows/release-preparation.yml",
    ".github/workflows/revalidate-published.yml", "scripts/release.py", "scripts/screenshot_support.py",
    "scripts/revalidate_published_release.py", "scripts/validate_compiler_free_install.py",
    # Unknown files, including new modules beside reviewed ones.
    "new-build-config.toml", "src/qplot/new_module.py", "src/qplot/datahandling/new_module.py",
    "src/qplot/windows/_database_new.py", "src/qplot/windows/_trusted_new.py", "tools/README.md", "",
    "docs", "docs-tools/build.py", "src/docs/page.md", "other/mkdocs.yml",
)
PATHS = {"documentation": DOCUMENTATION_PATHS, "routine": ROUTINE_PATHS,
         "intermediate": INTERMEDIATE_PATHS, "comprehensive": COMPREHENSIVE_PATHS}


@pytest.mark.parametrize("tier,path", [(tier, path) for tier in TIERS for path in PATHS[tier]])
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_highest_tier_of_any_path_selects_the_whole_run(monkeypatch, tier, path, event):
    for companion_tier, companions in PATHS.items():
        expected = max(tier, companion_tier, key=TIERS.index)
        for paths in ((companions[0], path), (path, companions[0])):
            diff = b"".join(name.encode() + b"\0" for name in paths)
            monkeypatch.setattr(
                subprocess, "run",
                lambda *args, diff=diff, **kwargs: subprocess.CompletedProcess(args, 0, diff),
            )
            assert plan.validation_mode(event, "refs/heads/main", "false", "a" * 40)[0] == expected


@pytest.mark.parametrize("diff", [b"", b"docs/file.md", b"\0", b"docs/file.md\0\0"])
def test_malformed_or_empty_diff_never_reduces_coverage(monkeypatch, diff):
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, diff))
    assert plan.diff_tier("a" * 40) == "comprehensive"


def test_allowlists_name_existing_files_and_do_not_overlap():
    root = SCRIPT.parents[2]
    intermediate = plan.INTERMEDIATE_MODULES | plan.INTERMEDIATE_FILES
    classified = intermediate | plan.DOCUMENTATION_FILES
    if (root / ".git").exists():
        # A generated file in a developer checkout can conceal a stale entry.
        # The Windows test account runs with an isolated home in a runner-owned checkout.
        tracked = subprocess.check_output(
            ["git", "-c", f"safe.directory={root.as_posix()}", "ls-files", "-z"], cwd=root,
        )
        untracked = classified.difference(os.fsdecode(tracked).split("\0"))
        assert not untracked, f"Untracked paths in the CI classification: {sorted(untracked)}"
    for path in classified:
        assert (root / path).is_file(), f"Remove or rename the stale CI classification: {path}"
        assert not plan.routine_path(path)
    assert not any(plan.documentation_path(path) for path in intermediate)


def test_intermediate_modules_do_not_open_databases_or_control_processes():
    """Reclassify a module when it gains one of these responsibilities."""
    sensitive = re.compile(
        r"sqlite3\.connect|\bapsw\b|\bmultiprocessing\b|os\.kill|\.kill\(|\.terminate\("
        r"|TrustedLiveReader\(|TrustedLiveReader\.open"
    )
    private_storage_only = {
        "src/qplot/_testdata_specifications.py", "src/qplot/datahandling/trusted_plot.py",
        "src/qplot/datahandling/volume.py",
    }
    found = {path for path in plan.INTERMEDIATE_MODULES
             if sensitive.search((SCRIPT.parents[2] / path).read_text(encoding="utf-8"))}
    assert found == private_storage_only


BASE_PROJECT = """[project]
name = "example"
dependencies = ["PyQt6>=6.9"]
[tool.mypy]
files = ["a.py"]
[tool.qplot.typing.deferred]
"b.py" = "Reason"
[tool.example]
enabled = true
"""


@pytest.mark.parametrize("before,after,tier", [
    ('files = ["a.py"]', 'files = ["a.py", "new.py"]', "intermediate"),
    ('"b.py" = "Reason"', "", "intermediate"),
    ("[tool.mypy]", '[tool.mypy]\nplatform = "win32"', "comprehensive"),
    ("[tool.example]", '[[tool.mypy.overrides]]\nmodule = "qplot.*"\n[tool.example]', "comprehensive"),
    ("[tool.example]", "[tool.qplot.typing]\nother = true\n[tool.example]", "comprehensive"),
    ('files = ["a.py"]', 'files = "a.py"', "comprehensive"),
    ('"b.py" = "Reason"', '"b.py" = 1', "comprehensive"),
    ("[tool.mypy]", "[tool.mypy_other]", "comprehensive"),
    ("PyQt6>=6.9", "PyQt6>=6.10", "comprehensive"),
    ("enabled = true", "enabled = 1", "comprehensive"),
    ("[tool.example]", "[tool.pytest.ini_options]\naddopts = '-x'\n[tool.example]", "comprehensive"),
    ("[project]", "[broken", "comprehensive"),
    ("[project]", "[unrelated]", "comprehensive"),
])
def test_only_typing_lists_exempt_pyproject_from_comprehensive_validation(monkeypatch, before, after, tier):
    changed = BASE_PROJECT.replace(before, after)
    assert changed != BASE_PROJECT
    outputs = {
        "diff": b"pyproject.toml\0", f"{'a' * 40}:pyproject.toml": BASE_PROJECT.encode(),
        "HEAD:pyproject.toml": changed.encode(),
    }
    monkeypatch.setattr(plan, "git_output", lambda *args: outputs["diff" if args[0] == "diff" else args[1]])
    assert plan.diff_tier("a" * 40) == tier
    outputs["HEAD:pyproject.toml"] = None  # Deleted or unavailable.
    assert plan.diff_tier("a" * 40) == "comprehensive"


def test_routine_plan_requires_database_and_desktop_compatibility_tests():
    root = SCRIPT.parents[2]
    routine = (root / ".github/pytest-compatibility-routine.txt").read_text().splitlines()
    assert "@.github/pytest-compatibility.txt" in routine
    shared = (root / ".github/pytest-compatibility.txt").read_text().splitlines()
    assert {"tests/datahandling/test_readonly.py", "tests/datahandling/test_trusted_live.py",
            "tests/windows/test_trusted_live_ui.py", "tests/desktop/test_macos_identity.py"} <= set(shared)


def test_cli_uses_whole_pr_and_classifies_moves_and_deletions_by_their_old_path(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=tmp_path, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def selected_tier(event, base_sha, override="false"):
        output = tmp_path / "ci-output"
        output.write_text("")
        summary = tmp_path / "summary"
        summary.write_text("")
        subprocess.run(
            [sys.executable, str(SCRIPT)], cwd=tmp_path, check=True, capture_output=True,
            env={**os.environ, "GITHUB_EVENT_NAME": event, "GITHUB_REF": "refs/pull/1/merge",
                 "QPLOT_FULL_VALIDATION": override, "QPLOT_INTERMEDIATE_VALIDATION": "false",
                 "QPLOT_BASE_SHA": base_sha, "GITHUB_OUTPUT": str(output),
                 "GITHUB_STEP_SUMMARY": str(summary)},
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        tier = outputs["tier"]
        assert json.loads(outputs["platforms"]) == plan.platform_matrices(tier)
        assert f"CI tier: {tier}. {outputs['reason']}" in summary.read_text()
        return tier

    git("init")
    (tmp_path / "pyproject.toml").write_text(BASE_PROJECT)
    (tmp_path / "native").mkdir()
    (tmp_path / "native/reader.c").write_text("int value;\n")
    git("add", "pyproject.toml", "native")
    git("commit", "-m", "Base")
    base = git("rev-parse", "HEAD")
    app = tmp_path / "src/qplot/windows"
    app.mkdir(parents=True)
    (app / "example.py").write_text("value = 1\n")
    (tmp_path / "CHANGELOG.md").write_text("Update\n")
    git("add", "src", "CHANGELOG.md")
    git("commit", "-m", "Application change")

    assert selected_tier("push", base) == "routine"
    assert selected_tier("pull_request", base) == "routine"
    assert selected_tier("pull_request", "0" * 40) == "comprehensive"
    assert selected_tier("push", "a" * 40) == "comprehensive"
    assert selected_tier("pull_request", base, "true") == "comprehensive"
    assert selected_tier("schedule", base) == "comprehensive"

    worker = tmp_path / "src/qplot/tools/worker.py"
    worker.parent.mkdir()
    worker.write_text("value = 1\n")
    git("add", "src")
    git("commit", "-m", "Worker change")
    assert selected_tier("pull_request", base) == "intermediate"
    # A later small edit does not hide the earlier one from the whole-PR comparison.
    (app / "example.py").write_text("value = 2\n")
    git("commit", "-am", "Another application change")
    assert selected_tier("pull_request", base) == "intermediate"
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "routine"

    # A documentation commit skips the application tests only while it is alone.
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/guide.md").write_text("Guide\n")
    git("add", "docs")
    git("commit", "-m", "Documentation change")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "documentation"
    assert selected_tier("push", git("rev-parse", "HEAD^"), "true") == "comprehensive"
    assert selected_tier("pull_request", base) == "intermediate"
    git("mv", "src/qplot/windows/example.py", "docs/example.py")
    git("commit", "-m", "Move code into docs")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "routine"

    # Moving a file out of a higher tier, or deleting it, still counts as that tier.
    git("mv", "src/qplot/tools/worker.py", "src/qplot/windows/moved_worker.py")
    git("commit", "-m", "Move worker")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "intermediate"
    git("mv", "pyproject.toml", "src/qplot/windows/moved.txt")
    git("commit", "-m", "Move packaging input")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "comprehensive"
    assert selected_tier("pull_request", base) == "comprehensive"
    git("rm", "native/reader.c")
    git("commit", "-m", "Delete native source")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "comprehensive"


@pytest.mark.parametrize("event_name,ref,override,intermediate,tier", [
    ("push", "refs/heads/main", "false", "false", "comprehensive"),
    ("schedule", "refs/heads/main", "false", "false", "comprehensive"),
    ("pull_request", "refs/pull/1/merge", "false", "false", "comprehensive"),
    ("workflow_dispatch", "refs/heads/main", "false", "false", "routine"),
    ("workflow_call", "refs/heads/main", "false", "false", "routine"),
    ("workflow_dispatch", "refs/heads/main", "false", "true", "intermediate"),
    ("workflow_call", "refs/heads/main", "false", "true", "intermediate"),
    ("workflow_dispatch", "refs/heads/main", "true", "true", "comprehensive"),
    ("workflow_call", "refs/heads/main", "true", "false", "comprehensive"),
    ("push", "refs/tags/v1.7.0", "false", "true", "comprehensive"),
    ("unexpected", "refs/heads/main", "false", "false", "comprehensive"),
    ("push", "refs/heads/main", "", "false", "comprehensive"),
    ("workflow_dispatch", "refs/heads/main", "false", "", "comprehensive"),
])
def test_cli_emits_complete_matrices_without_git_or_event_payload(
    tmp_path, event_name, ref, override, intermediate, tier,
):
    output = tmp_path / "outputs"
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=tmp_path, check=True, capture_output=True, text=True,
        env={**os.environ, "PATH": "", "GITHUB_EVENT_NAME": event_name,
             "GITHUB_EVENT_PATH": str(tmp_path / "missing-event.json"),
             "GITHUB_REF": ref, "QPLOT_FULL_VALIDATION": override,
             "QPLOT_INTERMEDIATE_VALIDATION": intermediate, "QPLOT_BASE_SHA": "a" * 40,
             "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
             "GITHUB_OUTPUT": str(output)},
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert set(outputs) == {"tier", "platforms", "reason"}
    assert outputs["tier"] == tier
    assert outputs["reason"]
    assert json.loads(outputs["platforms"]) == plan.platform_matrices(tier)
    assert f"CI tier: {tier}." in result.stdout


@pytest.mark.parametrize("tier", TIERS)
def test_platform_matrices_preserve_every_check_once_and_bind_matching_artifacts(tier):
    platforms = plan.platform_matrices(tier)
    assert set(platforms) == {"linux-x86_64", "windows-x64", "macos-arm64", "macos-intel"}
    desktops = {"windows-x64", "macos-arm64", "macos-intel"}
    checked = {"documentation": set(), "routine": desktops}.get(tier, set(platforms))
    # macOS performs its installation checks inside its check rows.
    installed = checked & {"windows-x64", "linux-x86_64"}
    for suite, expected in (("checks", plan.check_matrix(tier)),
                            ("installations", plan.installation_matrix(tier))):
        actual = []
        for platform, matrices in platforms.items():
            rows = matrices[suite]["include"]
            if suite == "checks":
                assert bool(rows) == (platform in checked)
            else:
                assert bool(rows) == (platform in installed)
                assert matrices["has-installations"] is bool(rows)
            assert all(row["native-artifact"] == f"qplotter-native-{platform}" for row in rows)
            actual.extend(rows)
        canonical = lambda row: json.dumps(row, sort_keys=True)
        assert sorted(actual, key=canonical) == sorted(expected["include"], key=canonical)


def test_workflow_offers_explicit_full_validation_and_keeps_release_gates():
    workflows = SCRIPT.parents[1] / "workflows"
    ci = (workflows / "ci.yml").read_text()
    assert '\n  schedule:\n    - cron: "23 4 * * 1"' in ci
    dispatch = ci.split("  workflow_dispatch:\n", 1)[1].split("  workflow_call:\n", 1)[0]
    assert "full-validation:" in dispatch
    call = ci.split("  workflow_call:\n", 1)[1].split("\nconcurrency:", 1)[0]
    # Existing callers omit the new input, and a bare call stays comprehensive.
    for inputs in (dispatch, call):
        full, intermediate = inputs.split("      full-validation:\n", 1)[1].split(
            "      intermediate-validation:\n", 1,
        )
        assert "type: boolean" in full and "default: true" in full
        assert intermediate.split("default: ", 1)[1].startswith("false\n")
        assert "required: true" not in inputs
    assert "reuse-native:" in call
    planning = ci.split("\n  ci-plan:\n", 1)[1].split("\n  lint:\n", 1)[0]
    assert "QPLOT_FULL_VALIDATION: ${{ inputs.full-validation || false }}" in planning
    assert "QPLOT_INTERMEDIATE_VALIDATION: ${{ inputs.intermediate-validation || false }}" in planning
    assert "fetch-depth: 0" not in planning
    assert "fetch-depth: 2" in planning
    assert "QPLOT_BASE_SHA: ${{ github.event.pull_request.base.sha || github.event.before }}" in planning
    release = (workflows / "release.yml").read_text()
    validation = release.split("  validate:\n", 1)[1].split("  prepare:\n", 1)[0]
    assert "uses: ./.github/workflows/ci.yml" in validation
    assert "full-validation: true" in validation


def test_runtime_qt_selection_preserves_wheel_audit_and_separate_analysis_pin():
    workflows = SCRIPT.parents[1] / "workflows"
    platform = (workflows / "ci-platform.yml").read_text()
    selection = platform.split("- name: Select runtime Qt version\n", 1)[1].split("- name:", 1)[0]
    assert 'python -m pip install --upgrade --only-binary=:all:' in selection
    assert '"${{ matrix.qt-requirement }}"' in selection
    installation = platform.split("- name: Install package and test tools\n", 1)[1].split("- name:", 1)[0]
    assert '--extra-requirement "${{ matrix.qt-requirement }}"' in installation
    assert '--audit-path dist/wheel-installation-audit.py dist' in installation
    assert platform.index("Select runtime Qt version") < platform.index("Install package and test tools")
    assert "QPLOT_CI_WHEEL_AUDIT:" in platform
    assert "python -m pip show PyQt6 PyQt6-Qt6 PyQt6-sip" in platform
    ci = (workflows / "ci.yml").read_text()
    analysis = ci.split("\n  static-analysis:\n", 1)[1].split("\n  coverage:\n", 1)[0]
    assert 'python -m pip install -r requirements/analysis.txt' in analysis
    assert 'python scripts/check_typing_inventory.py' in analysis
    assert "qt-requirement" not in analysis


def test_folded_installation_steps_keep_every_standalone_check_and_fresh_environment():
    platform = (SCRIPT.parents[1] / "workflows/ci-platform.yml").read_text()
    checks, wheels = platform.split("\n  platform-wheels:\n", 1)
    # An unexpected value runs the job and fails, rather than skipping it silently.
    assert "if: ${{ inputs.has-installations != 'false' }}" in wheels.split("    runs-on:", 1)[0]
    steps = {name: body for name, body in (
        part.split("\n", 1) for part in checks.split("      - name: ")[1:])}
    installation = [name for name, body in steps.items()
                    if "matrix.installation" in body.split("run:", 1)[0] and "!cancelled()" in body]
    assert installation == [
        "Install packaging tools for the installation checks",
        "Validate and exercise the installed wheel",
        "Accept editable install and live Python edit without a compiler",
        "Check wheel metadata",
    ]
    assert "python scripts/validate_compiler_free_install.py --mode wheel dist" in steps[installation[1]]
    assert "python scripts/validate_compiler_free_install.py --mode editable dist" in steps[installation[2]]
    # They follow every test step, so the shared interpreter is never altered first,
    # and they are POSIX steps: no Windows row may request them.
    names = list(steps)
    tests = [name for name in names if name.startswith(("Run ", "Verify unprivileged"))]
    assert max(names.index(name) for name in tests) < names.index(installation[0])
    assert all("runner.os" not in steps[name].split("run:", 1)[0] for name in installation)
    rows = [row for tier in TIERS for row in plan.check_matrix(tier)["include"]]
    assert all(row["os"] in MACOS_RUNNERS for row in rows if row.get("installation"))
    # The release-grade environment scrubbing remains in the validator itself.
    validator = (SCRIPT.parents[2] / "scripts/validate_compiler_free_install.py").read_text()
    assert "key.startswith('PIP_')" in validator and "venv" in validator
