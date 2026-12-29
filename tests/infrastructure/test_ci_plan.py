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
        (WINDOWS, "3.12", "min", "compatibility", 0, True),
        (WINDOWS, "3.13", "latest", "compatibility", 0, True),
        (ARM, "3.14", "latest", "compatibility", 0, True),
        (INTEL, "3.12", "latest", "compatibility", 0, True),
        *((LINUX, version, qt, "compatibility", 0, qt == "min")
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
    assert len(entries) == {"documentation": 0, "routine": 8, "intermediate": 14, "comprehensive": 36}[tier]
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
    folded = [(row["native-artifact"].removeprefix("qplotter-native-"), row["python-version"])
              for row in plan.check_matrix(tier)["include"] if row.get("installation")]
    assert len(set(folded)) == len(folded)
    return separate, set(folded)


@pytest.mark.parametrize("tier", TIERS)
def test_every_desktop_installation_check_still_runs_in_one_place(tier):
    separate, folded = installation_pairs(tier)
    one_mac_each = {("macos-arm64", "3.14"), ("macos-intel", "3.12")}
    expected = {
        "documentation": set(),
        "routine": {*one_mac_each, ("windows-x64", "3.14")},
        "intermediate": one_mac_each | {
            (platform, version) for platform in ("windows-x64", "linux-x86_64") for version in ALL_PYTHONS},
        "comprehensive": {
            (platform, version) for platform in ("macos-arm64", "macos-intel", "windows-x64", "linux-x86_64")
            for version in ALL_PYTHONS},
    }[tier]
    assert not separate & folded
    assert separate | folded == expected
    # No compatibility row uses Windows with Python 3.14 below comprehensive.
    assert separate == {
        "documentation": set(),
        "routine": {("windows-x64", "3.14")},
        "intermediate": {("windows-x64", "3.14")},
        "comprehensive": {(platform, version) for platform in ("windows-x64", "linux-x86_64")
                          for version in ALL_PYTHONS},
    }[tier]
    for row in plan.installation_matrix(tier)["include"]:
        assert set(row) == {"platform", "os-name", "os", "native-artifact", "python-version"}
        assert row["native-artifact"] == f"qplotter-native-{row['platform']}"


@pytest.mark.parametrize("tier", TIERS)
def test_installation_check_that_no_row_performs_gets_its_own_job(monkeypatch, tier):
    separate, folded = installation_pairs(tier)
    entries = [{key: value for key, value in row.items() if key != "installation"}
               for row in plan.check_matrix(tier)["include"]]
    monkeypatch.setattr(plan, "check_matrix", lambda tier: {"include": entries})
    assert installation_pairs(tier) == (separate | folded, set())


@pytest.mark.parametrize("tier", TIERS)
def test_installation_rows_run_in_the_shared_runner_without_dropping_the_check_row(tier):
    entries = plan.check_matrix(tier)["include"]
    folded = [row for row in entries if row.get("installation")]
    assert len(folded) == {"documentation": 0, "routine": 2, "intermediate": 7, "comprehensive": 6}[tier]
    assert all(row["installation"] is True and row["suite"] == "compatibility"
               and "partition" not in row for row in folded)
    if tier == "comprehensive":
        assert {row["os"] for row in folded} == MACOS_RUNNERS
        # Attach to the minimum-Qt compatibility row, which is off the critical path.
        assert {row["qt-version"] for row in folded} == {plan.minimum_pyqt6_version()}


@pytest.mark.parametrize("tier", ["routine", "intermediate"])
def test_inline_native_builds_exist_only_in_single_macos_rows_and_match_the_native_jobs(tier):
    assert not [row for row in plan.check_matrix("comprehensive")["include"] if "native-build" in row]
    rows = [row for row in plan.check_matrix(tier)["include"] if "native-build" in row]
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
        # Documentation needs no wheel. A single macOS row builds its own.
        counts[platform] += not (
            tier == "documentation" or tier != "comprehensive" and platform.startswith("macos"))
    return counts


def test_runner_allocations_stay_within_the_documented_budget():
    assert {tier: runner_allocations(tier) for tier in TIERS} == {
        "documentation": {"windows-x64": 0, "macos-arm64": 0, "macos-intel": 0, "linux-x86_64": 0},
        "routine": {"windows-x64": 8, "macos-arm64": 1, "macos-intel": 1, "linux-x86_64": 1},
        "intermediate": {"windows-x64": 8, "macos-arm64": 1, "macos-intel": 1, "linux-x86_64": 7},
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
    # Sensitive code and tools need more than routine checks before merging. The
    # nightly run adds every Mac and Python combination.
    "scripts/check_architecture_ratchet.py", "scripts/architecture_baseline.json.bak", "pyproject.toml",
    # Database access and source protection.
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
    ".github/workflows/nightly.yml",
    ".github/scripts/ci_plan.py", ".github/scripts/run-unprivileged-windows.ps1",
    # Releases and dependencies.
    ".github/workflows/release.yml", ".github/workflows/release-preparation.yml",
    ".github/workflows/revalidate-published.yml", "scripts/release.py", "scripts/screenshot_support.py",
    "scripts/revalidate_published_release.py", "scripts/validate_compiler_free_install.py",
    # Unknown files, including new modules beside reviewed ones.
    "new-build-config.toml", "src/qplot/new_module.py", "src/qplot/datahandling/new_module.py",
    "src/qplot/windows/_database_new.py", "src/qplot/windows/_trusted_new.py", "tools/README.md",
    "docs", "docs-tools/build.py", "src/docs/page.md", "other/mkdocs.yml", "src/native/module.py",
)
COMPREHENSIVE_PATHS = ("native/src/qplot_native/reader.c", "native/pyproject.toml", "native/README.md")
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


def test_documentation_allowlist_names_existing_files_outside_other_tiers():
    root = SCRIPT.parents[2]
    if (root / ".git").exists():
        # A generated file in a developer checkout can conceal a stale entry.
        # The Windows test account runs with an isolated home in a runner-owned checkout.
        tracked = subprocess.check_output(
            ["git", "-c", f"safe.directory={root.as_posix()}", "ls-files", "-z"], cwd=root,
        )
        untracked = plan.DOCUMENTATION_FILES.difference(os.fsdecode(tracked).split("\0"))
        assert not untracked, f"Untracked paths in the CI classification: {sorted(untracked)}"
    for path in plan.DOCUMENTATION_FILES:
        assert (root / path).is_file(), f"Remove or rename the stale CI classification: {path}"
        assert not plan.routine_path(path)
    assert (root / plan.NATIVE_DIRECTORY).is_dir()


PREVIOUS_TIP, MERGED_TREE, BRANCH_TREE = "a" * 40, "b" * 40, "c" * 40


@pytest.mark.parametrize("event,revisions,skipped", [
    ("push", (PREVIOUS_TIP, MERGED_TREE, MERGED_TREE), True),
    # The merge combined the branch with newer work on main.
    ("push", (PREVIOUS_TIP, MERGED_TREE, BRANCH_TREE), False),
    # The push contained other commits as well as this merge.
    ("push", ("d" * 40, MERGED_TREE, MERGED_TREE), False),
    # A squashed or direct push has no second parent, so Git reports an error.
    ("push", None, False),
    ("push", (), False),
    ("pull_request", (PREVIOUS_TIP, MERGED_TREE, MERGED_TREE), False),
])
def test_only_a_push_identical_to_its_pull_request_skips_the_application_tests(
    monkeypatch, event, revisions, skipped,
):
    def git_output(command, *arguments):
        if command == "diff":
            return b"native/src/qplot_native/reader.c\0"
        return None if revisions is None else "\n".join(revisions).encode()

    monkeypatch.setattr(plan, "git_output", git_output)
    tier, reason = plan.validation_mode(event, "refs/heads/main", "false", PREVIOUS_TIP)
    assert tier == ("documentation" if skipped else "comprehensive")
    assert ("identical" in reason) == skipped
    # Releases and explicit requests never skip, whatever was merged.
    assert plan.validation_mode(event, "refs/tags/v1.7.0", "false", PREVIOUS_TIP)[0] == "comprehensive"
    assert plan.validation_mode(event, "refs/heads/main", "true", PREVIOUS_TIP)[0] == "comprehensive"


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
                 "QPLOT_PUSH_BASE_SHA": base_sha, "GITHUB_OUTPUT": str(output),
                 "GITHUB_STEP_SUMMARY": str(summary)},
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        tier = outputs["tier"]
        assert json.loads(outputs["platforms"]) == plan.platform_matrices(tier)
        assert f"CI tier: {tier}. {outputs['reason']}" in summary.read_text()
        return tier

    def pull_request_tier(base_sha, override="false"):
        """Check out the proposed merge, as GitHub does, then return to the branch."""
        branch = git("rev-parse", "HEAD")
        merge = git("commit-tree", "HEAD^{tree}", "-p", base_sha, "-p", branch, "-m", "Proposed merge")
        git("checkout", "--detach", merge)
        tier = selected_tier("pull_request", "a" * 40, override)
        git("checkout", "--detach", branch)
        return tier

    git("init")
    (tmp_path / "pyproject.toml").write_text("[project]\n")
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
    assert pull_request_tier(base) == "routine"
    # Without a merge commit there is no reliable base.
    assert selected_tier("pull_request", base) == "comprehensive"
    assert selected_tier("push", "a" * 40) == "comprehensive"
    assert pull_request_tier(base, "true") == "comprehensive"
    assert selected_tier("schedule", base) == "comprehensive"

    worker = tmp_path / "src/qplot/tools/worker.py"
    worker.parent.mkdir()
    worker.write_text("value = 1\n")
    git("add", "src")
    git("commit", "-m", "Worker change")
    assert pull_request_tier(base) == "intermediate"
    # A later small edit does not hide the earlier one from the whole-PR comparison.
    (app / "example.py").write_text("value = 2\n")
    git("commit", "-am", "Another application change")
    assert pull_request_tier(base) == "intermediate"
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "routine"

    # A documentation commit skips the application tests only while it is alone.
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/guide.md").write_text("Guide\n")
    git("add", "docs")
    git("commit", "-m", "Documentation change")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "documentation"
    assert selected_tier("push", git("rev-parse", "HEAD^"), "true") == "comprehensive"
    assert pull_request_tier(base) == "intermediate"
    git("mv", "src/qplot/windows/example.py", "docs/example.py")
    git("commit", "-m", "Move code into docs")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "routine"

    # Moving a file out of a higher tier, or deleting it, still counts as that tier.
    git("mv", "src/qplot/tools/worker.py", "src/qplot/windows/moved_worker.py")
    git("commit", "-m", "Move worker")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "intermediate"
    git("mv", "pyproject.toml", "src/qplot/windows/moved.txt")
    git("commit", "-m", "Move packaging input")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "intermediate"
    git("rm", "native/reader.c")
    git("commit", "-m", "Delete native source")
    assert selected_tier("push", git("rev-parse", "HEAD^")) == "comprehensive"
    assert pull_request_tier(base) == "comprehensive"

    # Merging an up-to-date branch repeats its pull request run exactly.
    main = git("rev-parse", "HEAD")
    git("checkout", "-b", "topic")
    (app / "topic.py").write_text("value = 1\n")
    git("add", "src")
    git("commit", "-m", "Topic")
    git("checkout", "--detach", main)
    git("merge", "--no-ff", "-m", "Merge topic", "topic")
    assert selected_tier("push", main) == "documentation"
    assert selected_tier("push", main, "true") == "comprehensive"
    assert selected_tier("pull_request", main) == "routine"
    # Once main has moved on, no earlier run has tested the combination.
    git("checkout", "--detach", main)
    (app / "newer.py").write_text("value = 1\n")
    git("add", "src")
    git("commit", "-m", "Newer work on main")
    newer = git("rev-parse", "HEAD")
    git("merge", "--no-ff", "-m", "Merge topic later", "topic")
    assert selected_tier("push", newer) == "routine"


def test_pull_request_keeps_its_tier_in_a_shallow_checkout_after_main_moves(tmp_path, monkeypatch):
    def git(directory, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=directory, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(name, content):
        path = origin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        git(origin, "add", name)
        git(origin, "commit", "-m", name)
        return git(origin, "rev-parse", "HEAD")

    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    origin.mkdir()
    git(origin, "init", "--initial-branch=main")
    recorded_base = commit("README.md", "Base\n")
    git(origin, "checkout", "-b", "topic")
    commit("src/qplot/windows/example.py", "value = 1\n")
    git(origin, "checkout", "main")
    # Newer work on main must not raise the tier of this pull request either.
    commit("native/reader.c", "int value;\n")
    git(origin, "merge", "--no-ff", "-m", "Proposed merge", "topic")
    # actions/checkout fetches the proposed merge and its two parents only.
    git(tmp_path, "clone", "--depth=2", origin.as_uri(), str(checkout))

    monkeypatch.chdir(checkout)
    assert plan.diff_tier(recorded_base) == "comprehensive"
    base = plan.comparison_base("pull_request", recorded_base)
    assert base == git(origin, "rev-parse", "HEAD^1")
    assert plan.diff_tier(base) == "routine"
    assert plan.comparison_base("push", recorded_base) == recorded_base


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
             "QPLOT_INTERMEDIATE_VALIDATION": intermediate, "QPLOT_PUSH_BASE_SHA": "a" * 40,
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
    # Check rows perform the other installation checks.
    installed = {"documentation": set(), "comprehensive": {"windows-x64", "linux-x86_64"}}.get(tier, {"windows-x64"})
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
    assert "QPLOT_PUSH_BASE_SHA: ${{ github.event.before }}" in planning
    release = (workflows / "release.yml").read_text()
    validation = release.split("  validate:\n", 1)[1].split("  prepare:\n", 1)[0]
    assert "uses: ./.github/workflows/ci.yml" in validation
    assert "full-validation: true" in validation


def test_nightly_run_is_comprehensive_and_repeats_until_the_commit_has_passed():
    workflows = SCRIPT.parents[1] / "workflows"
    # A second schedule in ci.yml would test every commit twice.
    assert "schedule:" not in (workflows / "ci.yml").read_text()
    nightly = (workflows / "nightly.yml").read_text()
    assert re.search(r'^  schedule:\n    - cron: "\d+ \d+ \* \* \*"$', nightly, re.M)
    changes, validate = nightly.split("\n  validate:\n", 1)
    # Failed and cancelled nights do not count, so a missing runner is retried.
    assert "workflows/nightly.yml/runs?head_sha=$GITHUB_SHA&status=success" in changes
    assert "|| passes=0" in changes
    assert "needs: changes\n    if: needs.changes.outputs.needed == 'true'\n" in validate
    assert "uses: ./.github/workflows/ci.yml" in validate
    assert "full-validation: true" in validate
    # The called workflow only reads the repository, as in a release.
    assert "permissions:" not in validate and "\npermissions:\n  contents: read\n" in changes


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
        "Validate the installed wheel as a standard Windows user",
        "Accept editable install and live Python edit without a compiler",
        "Accept editable install as a standard Windows user",
        "Check wheel metadata",
    ]
    # They follow every test step, so the shared interpreter is never altered first.
    names = list(steps)
    tests = [name for name in names if name.startswith(("Run ", "Verify unprivileged"))]
    assert max(names.index(name) for name in tests) < names.index(installation[0])
    # Each mode runs once on every system, and on Windows only as a standard user.
    for mode, posix, windows in (("wheel", *installation[1:3]), ("editable", *installation[3:5])):
        assert "matrix.installation && runner.os != 'Windows'" in steps[posix].split("run:", 1)[0]
        assert f"python scripts/validate_compiler_free_install.py --mode {mode} dist" in steps[posix]
        assert "matrix.installation && runner.os == 'Windows'" in steps[windows].split("run:", 1)[0]
        command = steps[windows].split("        run: |\n", 1)[1]
        assert f'"scripts/validate_compiler_free_install.py", "--mode", "{mode}", "dist"' in command
        assert command.rstrip() in wheels
        # Another launch in pytest's directory would reset permissions across its
        # files and replace the test log that a later step publishes.
        assert "QPLOT_UNPRIVILEGED_TEMP: ${{ runner.temp }}/qplot-installation-" + mode + "\n" in steps[windows]
    assert all("runner.os" not in steps[name].split("run:", 1)[0] for name in (installation[0], installation[-1]))
    diagnostics = steps["Upload Windows installation failure diagnostics"]
    assert "if: failure() && matrix.installation && runner.os == 'Windows'" in diagnostics
    for mode in ("wheel", "editable"):
        for stream in ("stdout", "stderr"):
            assert "${{ runner.temp }}/qplot-installation-" + mode + f"/child-{stream}.txt" in diagnostics
    # The release-grade environment scrubbing remains in the validator itself.
    validator = (SCRIPT.parents[2] / "scripts/validate_compiler_free_install.py").read_text()
    assert "key.startswith('PIP_')" in validator and "venv" in validator
