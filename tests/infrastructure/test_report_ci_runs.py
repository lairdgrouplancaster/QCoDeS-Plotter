"""Queue delays, individual test steps and end-to-end times are distinct."""

import sys

import pytest

from scripts import report_ci_runs as report

pytestmark = pytest.mark.pure

RUN = {
    "id": 101, "run_number": 42, "run_attempt": 2, "conclusion": "success",
    "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T11:00:00Z",
}


def test_first_attempt_wait_excludes_dependencies_and_setup():
    job = {
        "name": "platform-windows / Windows", "conclusion": "success",
        "created_at": "2026-12-01T10:05:00Z",
        "steps": [
            {"name": "Set up job", "started_at": "2026-12-01T10:07:00Z", "conclusion": "success"},
            {"name": "Run compatibility test suite", "conclusion": "skipped"},
            {"name": "Run full test suite as a standard Windows user", "conclusion": "success",
             "started_at": "2026-12-01T10:10:00Z", "completed_at": "2026-12-01T10:24:30Z"},
        ],
    }
    skipped = {"name": "Coverage (${{ matrix.partition }}/${{ strategy.job-total }})", "conclusion": "skipped"}
    row = report.timing(RUN, [job, skipped])
    assert row["scope"] == "routine"
    assert row["attempts"] == 2
    assert row["total"] == 60
    assert row["wait"] == 2
    assert row["test"] == 14.5
    assert row["unassigned"] == 0


@pytest.mark.parametrize("coverage", ["Coverage (1/2)", "Coverage (1/3)"])  # Older runs had two.
def test_wait_for_unassigned_job_is_not_test_time(coverage):
    job = {
        "name": coverage, "conclusion": "cancelled", "steps": [], "runner_name": "",
        "created_at": "2026-12-01T10:05:00Z", "started_at": "2026-12-01T10:05:00Z",
        "completed_at": "2026-12-01T10:35:00Z",
    }
    row = report.timing(RUN, [job])
    assert row["scope"] == "intermediate"
    assert row["wait"] == 30
    assert row["test"] is None
    assert row["unassigned"] == 1


def test_ready_time_ignores_advisory_jobs_that_outlast_the_gate():
    gate = {
        "name": "Required checks", "conclusion": "success", "steps": [], "runner_name": "GitHub Actions 1",
        "created_at": "2026-12-01T10:27:00Z", "completed_at": "2026-12-01T10:28:00Z",
    }
    advisory = {
        "name": "advisory-macos-arm64 / macos-latest", "conclusion": "cancelled", "steps": [], "runner_name": "",
        "created_at": "2026-12-01T10:01:00Z", "completed_at": "2026-12-01T10:46:00Z",
    }
    row = report.timing(RUN, [gate, advisory])
    assert row["ready"] == 28
    assert row["total"] == 60 and row["wait"] == 45 and row["unassigned"] == 1
    # A run that did not pass at the first attempt has no comparable time.
    assert report.timing(RUN, [{**gate, "conclusion": "failure"}])["ready"] is None


def test_full_suites_on_an_older_python_identify_comprehensive_runs():
    names = ("Coverage (1/3)", "platform-windows / windows-2025 Python 3.13 PyQt6 latest (full 1/4)")
    jobs = [{"name": name, "conclusion": "skipped"} for name in names]
    assert report.timing(RUN, jobs)["scope"] == "comprehensive"


def test_documentation_runs_do_not_shorten_the_routine_median():
    skipped = [{"name": name, "conclusion": "skipped"} for name in ("native-linux", "platform-windows")]
    assert report.timing(RUN, skipped)["scope"] == "documentation"
    built = {"name": "native-linux / Linux wheel", "conclusion": "success", "created_at": RUN["created_at"]}
    assert report.timing(RUN, [built])["scope"] == "routine"


def test_report_excludes_superseded_runs_and_rejects_incomplete_data(monkeypatch, capsys):
    pages = {
        "workflows/ci.yml/runs?event=pull_request&status=completed&per_page=100": {
            "workflow_runs": [{"conclusion": "cancelled"}, RUN, {**RUN, "id": 102}],
        },
        "runs/101/attempts/1/jobs?per_page=100": {"total_count": 1, "jobs": []},
    }
    monkeypatch.setattr(report, "fetch", pages.__getitem__)
    with pytest.raises(ValueError, match="Incomplete job list"):
        list(report.recent_runs(1))
    pages["runs/101/attempts/1/jobs?per_page=100"]["jobs"].append({
        "name": "Required checks", "conclusion": "success",
        "created_at": "2026-12-01T10:24:00Z", "completed_at": "2026-12-01T10:25:00Z",
    })
    monkeypatch.setattr(sys, "argv", ["report_ci_runs.py", "--limit", "1"])
    report.main()
    assert "Routine median time to pass Required checks (n=1)  25.0 min" in capsys.readouterr().out
