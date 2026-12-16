"""Routine CI needs a verified low-risk diff or an explicit manual selection."""

import importlib.util
import json
import os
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


@pytest.mark.parametrize("event_name,ref", [
    ("workflow_dispatch", "refs/heads/topic"),
    ("workflow_call", "refs/heads/main"),
])
def test_explicit_routine_runs_are_available(event_name, ref):
    full, reason = plan.validation_mode(event_name, ref, "false")
    assert not full and reason


@pytest.mark.parametrize("event_name", [
    "push", "pull_request", "workflow_dispatch", "workflow_call", "unexpected",
])
def test_explicit_full_validation_is_honoured_for_every_event(event_name):
    full, reason = plan.validation_mode(event_name, "refs/heads/main", "true")
    assert full and reason


@pytest.mark.parametrize("event_name", ["push", "workflow_dispatch", "workflow_call"])
@pytest.mark.parametrize("ref", ["refs/tags/v1.7.0", "refs/tags/native-and-app/v1.7.0"])
def test_release_tags_cannot_disable_full_validation(event_name, ref):
    assert plan.validation_mode(event_name, ref, "false")[0]


@pytest.mark.parametrize("override", ["", "TRUE", "False", "unexpected"])
@pytest.mark.parametrize("event_name", ["push", "workflow_dispatch", "workflow_call"])
def test_missing_or_invalid_override_selects_full_validation(event_name, override):
    assert plan.validation_mode(event_name, "refs/heads/main", override)[0]


@pytest.mark.parametrize("event_name", ["", "schedule", "unexpected", "push", "pull_request"])
def test_schedule_unknown_events_and_missing_comparisons_require_full_validation(event_name):
    assert plan.validation_mode(event_name, "refs/heads/main", "false")[0]


@pytest.mark.parametrize("full", [False, True])
def test_check_matrix_selects_full_versions_and_keeps_complete_partitions(full):
    entries = [row for row in plan.check_matrix(full)["include"]
               if row["qt-version"] == "latest"]
    actual = {(row["os"], row["python-version"], row["suite"], row.get("partition")) for row in entries}
    expected = {
        (runner, version, "full", partition)
        for runner in (("windows-2025", "macos-latest") if full else ("windows-2025",))
        for version in (("3.12", "3.13", "3.14") if full else ("3.14",))
        for partition in (("1/4", "2/4", "3/4", "4/4") if runner == "windows-2025" else ("1/2", "2/2"))
    }
    if full:
        expected |= {(runner, version, "compatibility", None)
                     for runner in ("macos-15-intel", "ubuntu-latest")
                     for version in ("3.12", "3.13", "3.14")}
    else:
        expected |= {
            ("windows-2025", "3.13", "compatibility", None),
            ("macos-latest", "3.14", "compatibility", None),
            ("macos-15-intel", "3.12", "compatibility", None),
        }
    assert actual == expected
    assert len(entries) == len(expected) == (24 if full else 7)
    artifacts = {
        "windows-2025": "qplotter-native-windows-x64",
        "macos-latest": "qplotter-native-macos-arm64",
        "macos-15-intel": "qplotter-native-macos-intel",
        "ubuntu-latest": "qplotter-native-linux-x86_64",
    }
    assert all(row["native-artifact"] == artifacts[row["os"]] for row in entries)
    assert all(row["qt-requirement"] == "PyQt6" for row in entries)
    for row in entries:
        if row["suite"] == "compatibility":
            expected_list = (
                ".github/pytest-compatibility.txt" if full
                else ".github/pytest-compatibility-routine.txt"
            )
            assert row["test-list"] == expected_list
            assert (SCRIPT.parents[2] / row["test-list"]).is_file()
        else:
            assert "test-list" not in row


@pytest.mark.parametrize("full", [False, True])
def test_minimum_qt_covers_windows_floor_or_every_full_validation_pair(full):
    entries = plan.check_matrix(full)["include"]
    minimum = plan.minimum_pyqt6_version()
    minimum_entries = [row for row in entries if row["qt-version"] == minimum]
    latest_pairs = {(row["os"], row["python-version"]) for row in entries
                    if row["qt-version"] == "latest"}
    expected = latest_pairs if full else {("windows-2025", "3.12")}
    assert {(row["os"], row["python-version"]) for row in minimum_entries} == expected
    assert len(minimum_entries) == (12 if full else 1)
    assert all(row["qt-requirement"] == f"PyQt6=={minimum}" for row in minimum_entries)
    assert all(row["suite"] == "compatibility" and "partition" not in row
               for row in minimum_entries)
    expected_list = (".github/pytest-compatibility.txt" if full
                     else ".github/pytest-compatibility-routine.txt")
    assert all(row["test-list"] == expected_list for row in minimum_entries)
    identities = {(row["os"], row["python-version"], row["qt-version"],
                   row["suite"], row.get("partition")) for row in entries}
    assert len(identities) == len(entries) == (36 if full else 8)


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


ALL_PYTHONS = ("3.12", "3.13", "3.14")
MACOS_RUNNERS = {"macos-latest", "macos-15-intel"}


def installation_pairs(full):
    """Every (platform, Python) pair that gets a compiler-free installation check."""
    separate = {(row["platform"], row["python-version"])
                for row in plan.installation_matrix(full)["include"]}
    runners = {runner: f"{'macos-arm64' if runner == 'macos-latest' else 'macos-intel'}"
               for runner in MACOS_RUNNERS}
    folded = [(runners[row["os"]], row["python-version"], row)
              for row in plan.check_matrix(full)["include"] if row.get("installation")]
    assert len({(platform, version) for platform, version, _ in folded}) == len(folded)
    return separate, {(platform, version) for platform, version, _ in folded}


@pytest.mark.parametrize("full", [False, True])
def test_every_desktop_installation_check_still_runs_in_one_place(full):
    separate, folded = installation_pairs(full)
    platforms = {"macos-arm64", "macos-intel", "windows-x64"} | ({"linux-x86_64"} if full else set())
    expected = {(platform, version) for platform in platforms for version in ALL_PYTHONS} if full else {
        ("macos-arm64", "3.14"), ("macos-intel", "3.12"), ("windows-x64", "3.14"),
    }
    assert not separate & folded
    assert separate | folded == expected
    # macOS never uses a separate installation runner; other platforms always do.
    assert {platform for platform, _ in separate}.isdisjoint({"macos-arm64", "macos-intel"})
    assert {platform for platform, _ in folded} <= {"macos-arm64", "macos-intel"}
    for row in plan.installation_matrix(full)["include"]:
        assert set(row) == {"platform", "os-name", "os", "native-artifact", "python-version"}
        assert row["native-artifact"] == f"qplotter-native-{row['platform']}"


@pytest.mark.parametrize("full", [False, True])
def test_installation_rows_run_in_the_shared_runner_without_dropping_the_check_row(full):
    entries = plan.check_matrix(full)["include"]
    folded = [row for row in entries if row.get("installation")]
    assert len(folded) == (6 if full else 2)
    assert all(row["installation"] is True and row["suite"] == "compatibility"
               and "partition" not in row and row["os"] in MACOS_RUNNERS for row in folded)
    if full:
        # Attach to the minimum-Qt compatibility row, which is off the critical path.
        assert {row["qt-version"] for row in folded} == {plan.minimum_pyqt6_version()}
    # Checks that do not install separately keep their original row identity.
    assert len(entries) == (36 if full else 8)


def test_inline_native_builds_exist_only_in_routine_macos_rows_and_match_the_native_jobs():
    assert not [row for row in plan.check_matrix(True)["include"] if "native-build" in row]
    rows = [row for row in plan.check_matrix(False)["include"] if "native-build" in row]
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


def runner_allocations(full):
    """Hosted-runner jobs by operating system for one CI run, excluding fixed Linux jobs."""
    counts = {"macOS": 0, "Windows": 0}
    kind = lambda runner: "macOS" if runner.startswith("macos") else "Windows" if runner.startswith("windows") else None
    platforms = plan.platform_matrices(full)
    for matrices in platforms.values():
        for suite in ("checks", "installations"):
            for row in matrices[suite]["include"]:
                if kind(row["os"]):
                    counts[kind(row["os"])] += 1
    # Native builds: dedicated jobs on every desktop platform in full runs, only
    # Windows in routine runs (macOS builds inline).
    counts["Windows"] += 1
    counts["macOS"] += 2 if full else 0
    return counts


def test_runner_allocations_are_reduced_without_changing_full_validation_rows():
    # Before this change: routine macOS 6 (2 native builds, 2 compatibility,
    # 2 installation) and full macOS 23 (2 + 12 + 9). Windows is unchanged.
    assert runner_allocations(False) == {"macOS": 2, "Windows": 8}
    assert runner_allocations(True) == {"macOS": 17, "Windows": 19}


@pytest.mark.parametrize("path", [
    "pyproject.toml", "MANIFEST.in", "requirements/analysis.txt", "native/src/qplot_native/reader.c",
    "src/qplot/datahandling/trusted_live.py", "src/qplot/datahandling/_trusted_live_helper.py",
    "src/qplot/datahandling/file_identity.py", "src/qplot/datahandling/readonly.py",
    "src/qplot/datahandling/readSQL.py", "src/qplot/_auxiliary_paths.py",
    "src/qplot/windows/_database_export.py", "src/qplot/windows/_trusted_derived_qt.py",
    "src/qplot/tools/worker.py", "src/qplot/tools/volume_worker.py",
    "tests/datahandling/test_readonly.py", "tests/conftest.py", "tests/_ci_scheduling.py",
    ".github/workflows/ci.yml", ".github/scripts/ci_plan.py", "scripts/validate_compiler_free_install.py",
    "tests/infrastructure/test_ci_plan.py", "tests/ci_timings.json", "src/qplot/_metadata.py", "new-build-config.toml",
    ".github/workflows/ci-platform.yml", ".github/workflows/ci-native.yml", ".github/workflows/release.yml",
    ".github/pytest-compatibility.txt", ".github/pytest-compatibility-routine.txt",
    "scripts/validate_distribution.py", "scripts/update_ci_timings.py",
])
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_one_sensitive_or_unknown_path_promotes_the_whole_run(monkeypatch, path, event):
    diff = b"src/qplot/windows/plot3d.py\0" + path.encode() + b"\0"
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, diff))
    assert plan.validation_mode(event, "refs/heads/main", "false", "a" * 40)[0]


@pytest.mark.parametrize("diff", [b"", b"docs/file.md", b"\0", b"docs/file.md\0\0"])
def test_malformed_or_empty_diff_never_reduces_coverage(monkeypatch, diff):
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, diff))
    assert not plan.routine_diff("a" * 40)


def test_routine_plan_requires_database_and_desktop_compatibility_tests():
    root = SCRIPT.parents[2]
    routine = (root / ".github/pytest-compatibility-routine.txt").read_text().splitlines()
    assert "@.github/pytest-compatibility.txt" in routine
    shared = (root / ".github/pytest-compatibility.txt").read_text().splitlines()
    assert {"tests/datahandling/test_readonly.py", "tests/datahandling/test_trusted_live.py",
            "tests/windows/test_trusted_live_ui.py", "tests/desktop/test_macos_identity.py"} <= set(shared)


def test_cli_uses_whole_pr_and_keeps_full_coverage_for_moved_packaging_inputs(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=tmp_path, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def matrices(event, base_sha, override="false"):
        output = tmp_path / "ci-output"
        output.write_text("")
        summary = tmp_path / "summary"
        summary.write_text("")
        subprocess.run(
            [sys.executable, str(SCRIPT)], cwd=tmp_path, check=True, capture_output=True,
            env={**os.environ, "GITHUB_EVENT_NAME": event, "GITHUB_REF": "refs/pull/1/merge",
                 "QPLOT_FULL_VALIDATION": override, "QPLOT_BASE_SHA": base_sha, "GITHUB_OUTPUT": str(output),
                 "GITHUB_STEP_SUMMARY": str(summary)},
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        full = outputs["full-validation"] == "true"
        assert json.loads(outputs["platforms"]) == plan.platform_matrices(full)
        assert outputs["reason"] in summary.read_text()
        return full

    git("init")
    manifest = tmp_path / "MANIFEST.in"
    manifest.write_text("include README.md\n")
    git("add", "MANIFEST.in")
    git("commit", "-m", "Base")
    base = git("rev-parse", "HEAD")
    app = tmp_path / "src/qplot/windows"
    app.mkdir(parents=True)
    (app / "example.py").write_text("value = 1\n")
    (tmp_path / "CHANGELOG.md").write_text("Update\n")
    git("add", "src", "CHANGELOG.md")
    git("commit", "-m", "Application change")

    assert not matrices("push", base)
    assert not matrices("pull_request", base)
    assert matrices("pull_request", "0" * 40)
    assert matrices("push", "a" * 40)
    assert matrices("pull_request", base, "true")
    assert matrices("schedule", base)

    git("mv", "MANIFEST.in", "src/qplot/windows/moved.txt")
    git("commit", "-m", "Move packaging input")
    (app / "example.py").write_text("value = 2\n")
    git("commit", "-am", "Another application change")
    assert matrices("pull_request", base)
    assert matrices("push", base)
    assert not matrices("push", git("rev-parse", "HEAD^"))


@pytest.mark.parametrize("event_name,ref,override,full", [
    ("push", "refs/heads/main", "false", True),
    ("schedule", "refs/heads/main", "false", True),
    ("pull_request", "refs/pull/1/merge", "false", True),
    ("workflow_dispatch", "refs/heads/main", "false", False),
    ("workflow_call", "refs/heads/main", "false", False),
    ("workflow_dispatch", "refs/heads/main", "true", True),
    ("workflow_call", "refs/heads/main", "true", True),
    ("push", "refs/tags/v1.7.0", "false", True),
    ("unexpected", "refs/heads/main", "false", True),
    ("push", "refs/heads/main", "", True),
])
def test_cli_emits_complete_matrices_without_git_or_event_payload(
    tmp_path, event_name, ref, override, full,
):
    output = tmp_path / "outputs"
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=tmp_path, check=True, capture_output=True, text=True,
        env={**os.environ, "PATH": "", "GITHUB_EVENT_NAME": event_name,
             "GITHUB_EVENT_PATH": str(tmp_path / "missing-event.json"),
             "GITHUB_REF": ref, "QPLOT_FULL_VALIDATION": override, "QPLOT_BASE_SHA": "a" * 40,
             "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
             "GITHUB_OUTPUT": str(output)},
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert set(outputs) == {"full-validation", "platforms", "reason"}
    assert outputs["full-validation"] == str(full).lower()
    assert outputs["reason"]
    platforms = json.loads(outputs["platforms"])
    assert platforms == plan.platform_matrices(full)
    assert sum(len(row["checks"]["include"]) for row in platforms.values()) == (36 if full else 8)
    assert sum(len(row["installations"]["include"]) for row in platforms.values()) == (6 if full else 1)
    assert f"CI mode: {'full' if full else 'routine'}." in result.stdout


@pytest.mark.parametrize("full", [False, True])
def test_platform_matrices_preserve_every_check_once_and_bind_matching_artifacts(full):
    platforms = plan.platform_matrices(full)
    assert set(platforms) == {"linux-x86_64", "windows-x64", "macos-arm64", "macos-intel"}
    for suite, expected in (("checks", plan.check_matrix(full)),
                            ("installations", plan.installation_matrix(full))):
        actual = []
        for platform, matrices in platforms.items():
            rows = matrices[suite]["include"]
            if suite == "checks":
                assert bool(rows) == (full or platform != "linux-x86_64")
            else:
                assert bool(rows) == (platform == "windows-x64" or (full and platform == "linux-x86_64"))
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
    assert "type: boolean" in dispatch and "default: true" in dispatch
    planning = ci.split("\n  ci-plan:\n", 1)[1].split("\n  lint:\n", 1)[0]
    assert "QPLOT_FULL_VALIDATION: ${{ inputs.full-validation || false }}" in planning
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
    assert "if: ${{ inputs.has-installations == 'true' }}" in wheels.split("    runs-on:", 1)[0]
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
    rows = [row for full in (False, True) for row in plan.check_matrix(full)["include"]]
    assert all(row["os"] in MACOS_RUNNERS for row in rows if row.get("installation"))
    # The release-grade environment scrubbing remains in the validator itself.
    validator = (SCRIPT.parents[2] / "scripts/validate_compiler_free_install.py").read_text()
    assert "key.startswith('PIP_')" in validator and "venv" in validator
