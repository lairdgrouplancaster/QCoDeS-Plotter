"""Regression checks for the checkout-only Windows CI launcher."""

from __future__ import annotations

import base64
import re
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def github_directory() -> Path:
    directory = Path(__file__).resolve().parents[2] / ".github"
    if not directory.is_dir():
        pytest.skip("CI launchers are not shipped in the source distribution")
    return directory


@pytest.mark.parametrize("suite", ["full", "compatibility"])
def test_windows_source_suite_has_its_own_bounded_time_budget(
    github_directory: Path, suite: str,
) -> None:
    workflow = (github_directory / "workflows/ci-platform.yml").read_text(encoding="utf-8")
    source_suite = workflow.split(
        f"      - name: Run {suite} test suite as a standard Windows user\n", 1
    )[1].split("      - name:", 1)[0]
    budget = re.search(r"-TimeoutSeconds (\d+)", source_suite)
    assert budget is not None, f"The {suite} suite must not use the 420-second default"
    assert 600 <= int(budget[1]) <= 1500
    checks_job = workflow.split("\n  checks:\n", 1)[1]
    job_minutes = re.search(
        r"timeout-minutes: \$\{\{ \(startsWith\(matrix\.os, 'macos'\) \|\| matrix\.installation\)"
        r" && (\d+) \|\| (\d+) \}\}", checks_job)
    assert job_minutes is not None
    # Reserve two minutes for bounded cleanup and three for setup/diagnostics.
    needed = int(budget[1]) + 120 + 180
    assert needed <= int(job_minutes[2]) * 60
    if suite == "compatibility":
        # Installation rows then launch the wheel and editable checks, each of
        # which keeps the launcher's own default deadline.
        launcher = (github_directory / "scripts/run-unprivileged-windows.ps1").read_text(encoding="utf-8")
        launch = re.search(r"\[int\] \$TimeoutSeconds = (\d+)", launcher)
        assert launch is not None
        assert needed + 2 * int(launch[1]) <= int(job_minutes[1]) * 60
    # More time for a source suite must not weaken individual-test bounds
    # or increase disk/thread contention by adding workers.
    assert '"--timeout=90"' in source_suite
    assert '"--timeout-method=thread"' in source_suite
    assert '"-n", "2", "--dist=loadfile"' in source_suite
    assert '"-v"' in source_suite  # Persist the active test if the suite times out.


@pytest.mark.parametrize("tier", ["routine", "intermediate", "comprehensive"])
def test_windows_full_matrix_runs_all_partitions_with_existing_containment(
    github_directory: Path, tier: str,
) -> None:
    workflow = (github_directory / "workflows/ci-platform.yml").read_text(encoding="utf-8")
    checks = workflow.split("\n  checks:\n", 1)[1].split("    env:\n", 1)[0]
    assert 'matrix: ${{ fromJSON(inputs.checks) }}' in checks
    planner = runpy.run_path(str(github_directory / "scripts/ci_plan.py"))
    entries = planner["check_matrix"](tier)["include"]
    full_versions = ("3.12", "3.13", "3.14") if tier == "comprehensive" else ("3.14",)
    windows_full = [(entry["python-version"], entry.get("partition", "")) for entry in entries
                    if entry["os"] == "windows-2025" and entry["suite"] == "full"]
    assert sorted(windows_full) == [(version, f"{index}/4") for version in full_versions
                                    for index in range(1, 5)]
    mac_full = [(entry["python-version"], entry.get("partition", "")) for entry in entries
                if entry["os"] == "macos-latest" and entry["suite"] == "full"]
    assert sorted(mac_full) == [(version, f"{index}/2") for version in (full_versions if tier == "comprehensive" else ())
                               for index in range(1, 3)]
    assert all(not entry.get("partition") for entry in entries if entry["suite"] != "full")
    full_suite = workflow.split(
        "      - name: Run full test suite as a standard Windows user\n", 1,
    )[1].split("      - name:", 1)[0]
    assert '"--qplot-ci-partition=${{ matrix.partition }}"' in full_suite
    mac_partitioned = workflow.split(
        "      - name: Run partitioned full test suite\n", 1,
    )[1].split("      - name:", 1)[0]
    assert "--qplot-ci-partition=${{ matrix.partition }}" in mac_partitioned
    assert "--timeout=90 --timeout-method=thread" in mac_partitioned
    assert "-n 2 --dist=loadfile" in mac_partitioned
    assert "--durations=20 -v" in mac_partitioned
    assert "-TimeoutSeconds 1500" in full_suite
    # Half of the full suite has taken 30 minutes on a hosted Mac. Installation
    # rows add two seven-minute launches to the bounded compatibility suite.
    assert "timeout-minutes: ${{ (startsWith(matrix.os, 'macos') || matrix.installation) && 45 || 30 }}" in checks
    assert "invoke-bounded-unprivileged-windows.ps1" in full_suite
    # Every selected matrix entry remains required. Both higher tiers retain
    # the complete Linux coverage suite with explicit instrumentation.
    parent = (github_directory / "workflows/ci.yml").read_text(encoding="utf-8")
    required = parent.split("  required-checks:\n", 1)[1]
    assert 'needs.platform-windows.result' in required
    coverage = parent.split("  coverage:\n", 1)[1].split("  coverage-report:\n", 1)[0]
    assert (
        "if: needs.ci-plan.outputs.tier == 'intermediate' || needs.ci-plan.outputs.tier == 'comprehensive'"
    ) in coverage
    assert "python -m pytest -o pythonpath= -n 2 --dist=loadfile --no-loadscope-reorder" in coverage
    assert "--cov=qplot" in coverage
    assert "--no-cov" not in coverage
    assert "--qplot-ci-partition=${{ matrix.partition }}/${{ strategy.job-total }}" in coverage
    report = parent.split("  coverage-report:\n", 1)[1].split("  package:\n", 1)[0]
    assert "coverage combine" in report
    assert "coverage report" in report and "coverage xml" in report


@pytest.mark.parametrize("suite", ["full", "compatibility"])
@pytest.mark.parametrize("python_version", ["3.12.10", "3.13.15", "3.14.10"])
def test_windows_source_suite_fits_standard_user_command_line(
    github_directory: Path, suite: str, python_version: str
) -> None:
    workflow = (github_directory / "workflows/ci-platform.yml").read_text(encoding="utf-8")
    step = workflow.split(
        f"      - name: Run {suite} test suite as a standard Windows user\n", 1
    )[1].split("      - name:", 1)[0]
    argument_array = re.search(r"\$arguments = @\((.*?)\n          \)", step, re.S)
    assert argument_array is not None
    arguments = re.findall(r'"([^"\n]*)"', argument_array[1])
    assert arguments
    # Require a literal array so future dynamic arguments cannot silently
    # evade this length check.
    assert not re.sub(r'"[^"\n]*"', "", argument_array[1]).strip(" ,\r\n\t")
    # Measure the expanded environment path, not the short PowerShell token.
    report_path = r"D:\a\_temp\qplot-standard-user\qplot-test-results.xml"
    arguments = [arg.replace("$env:QPLOT_CI_TEST_REPORT", report_path) for arg in arguments]
    arguments = [arg.replace("${{ matrix.test-list }}", ".github/pytest-compatibility-routine.txt")
                 for arg in arguments]
    executable = (
        rf"C:\hostedtoolcache\windows\Python\{python_version}\x64\python.exe"
    )
    # .NET quotes the executable before appending its escaped argument list.
    # Credentialed Process.Start uses CreateProcessWithLogonW, whose command
    # line is limited to 1024 characters. Reserve the terminating NUL too.
    command_line = f'"{executable}" {subprocess.list2cmdline(arguments)}\0'
    assert len(command_line) <= 1024, (
        f"The {suite} suite needs {len(command_line)} command-line characters; "
        "the standard-user Windows launcher permits only 1024."
    )


@pytest.mark.parametrize(
    "message",
    [
        "The unprivileged qPlot CI process exceeded its 420-second direct-process deadline.",
        "The unprivileged qPlot CI process tree did not terminate within its deadline.",
        "Synthetic account setup failure",
    ],
)
def test_wrapper_persists_primary_error_before_cleanup(
    github_directory: Path, tmp_path: Path, message: str
) -> None:
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    if powershell is None:
        pytest.skip("PowerShell is required to exercise redirected CI diagnostics")
    source = (github_directory / "scripts/run-unprivileged-windows.ps1").read_text(
        encoding="utf-8"
    )
    marker = "\n} catch {\n    $primaryError = $_\n"
    catch_body = "    $primaryError = $_\n" + source.split(marker, 1)[1].split(
        "\n} finally {\n", 1
    )[0]
    log_path = tmp_path / "wrapper-phase.txt"
    log_literal = "'" + str(log_path).replace("'", "''") + "'"
    # Exercise the real catch body with the same redirected call and final
    # terminating Write-Error. Never run account creation, ACL edits or jobs.
    code = f"""
$ErrorActionPreference = 'Stop'
function Invoke-TestWrapper {{
    $primaryError = $null
    try {{
        throw '{message}'
    }} catch {{
{catch_body}
    }} finally {{
        Write-Host 'regression-cleanup'
    }}
    Write-Error $primaryError
}}
Invoke-TestWrapper *> {log_literal}
"""
    result = subprocess.run(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(code.encode("utf-16-le")).decode("ascii"),
        ],
        capture_output=True,
        timeout=20,
    )
    assert result.returncode != 0
    raw_log = log_path.read_bytes()
    # Windows PowerShell 5 writes UTF-16; PowerShell 7 writes UTF-8.
    log = raw_log.decode("utf-16" if raw_log.startswith(b"\xff\xfe") else "utf-8-sig")
    assert message in log
    assert log.index(message) < log.index("regression-cleanup")
