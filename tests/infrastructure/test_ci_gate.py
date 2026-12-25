"""Exercise the real required-check shell gate with completed job results."""

import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.pure

TIERS = ("documentation", "routine", "intermediate", "comprehensive")
# Jobs that must succeed in every tier.
CORE_JOBS = ("ci-plan", "lint", "application-artifacts")
# Jobs that must succeed in every tier except documentation, which skips them.
APPLICATION_JOBS = (
    "native-linux", "native-windows", "static-analysis", "platform-windows", "platform-macos-intel",
)
# Jobs that must succeed in both higher tiers and be skipped in the lower ones.
HIGHER_TIER_JOBS = ("platform-linux", "coverage", "coverage-report", "package")
# Lower tiers use one Mac job per architecture, which builds its own native wheel.
COMPREHENSIVE_JOBS = ("native-macos-arm64", "native-macos-intel", "platform-macos-arm64")
ALL_JOBS = (*CORE_JOBS, *APPLICATION_JOBS, *HIGHER_TIER_JOBS, *COMPREHENSIVE_JOBS)
SKIPPED_JOBS = {
    "documentation": (*APPLICATION_JOBS, *HIGHER_TIER_JOBS, *COMPREHENSIVE_JOBS),
    "routine": (*HIGHER_TIER_JOBS, *COMPREHENSIVE_JOBS),
    "intermediate": COMPREHENSIVE_JOBS,
}
# Depending on these would make every pull request wait for a scarce runner.
ADVISORY_JOBS = ("advisory-macos-arm64",)


def test_gate_depends_on_every_job_that_is_not_advisory():
    path = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
    if not path.is_file():
        pytest.skip("Hosted workflow is not included in sdists")
    body = path.read_text().split("\njobs:\n", 1)[1]
    jobs = set(re.findall(r"^  ([a-z0-9-]+):$", body, re.M))
    gate_job = body.split("  required-checks:\n", 1)[1]
    needs = set(re.search(r"needs: \[([^]]+)\]", gate_job)[1].split(", "))
    assert needs == jobs - {"required-checks", *ADVISORY_JOBS} == set(ALL_JOBS)
    assert jobs.issuperset(ADVISORY_JOBS)
    assert all(f"needs.{name}.result" in gate_job for name in needs)
    assert not any(name in gate_job for name in ADVISORY_JOBS)


@pytest.fixture
def gate():
    path = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
    if not path.is_file():
        pytest.skip("Hosted workflow is not included in sdists")
    bash = shutil.which("bash")
    if sys.platform == "win32" or bash is None:
        pytest.skip("The required-check gate runs in Bash on Ubuntu")
    job = path.read_text().split("  required-checks:\n", 1)[1]
    assert "if: always()" in job
    script = textwrap.dedent(job.split("        run: |\n", 1)[1])

    def run(tier, overrides=None):
        results = {
            f"needs.{name}.result": "skipped" if name in SKIPPED_JOBS.get(tier, ()) else "success"
            for name in ALL_JOBS
        }
        results["needs.ci-plan.outputs.tier"] = tier
        results.update(overrides or {})
        expanded = re.sub(
            r"\$\{\{\s*(.*?)\s*\}\}", lambda match: results[match[1]], script,
        )
        return subprocess.run(
            [bash, "-c", expanded], capture_output=True, text=True, timeout=10,
        )

    return run


@pytest.mark.parametrize("tier", TIERS)
def test_gate_accepts_the_complete_selected_tier(gate, tier):
    result = gate(tier)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("job", CORE_JOBS)
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", ""])
def test_core_checks_cannot_be_skipped_or_fail_in_any_tier(gate, tier, job, result):
    assert gate(tier, {f"needs.{job}.result": result}).returncode != 0


@pytest.mark.parametrize("tier", TIERS)
@pytest.mark.parametrize("job", (*APPLICATION_JOBS, *HIGHER_TIER_JOBS, *COMPREHENSIVE_JOBS))
@pytest.mark.parametrize("result", ["failure", "cancelled", ""])
def test_optional_checks_never_hide_a_failure(gate, tier, job, result):
    assert gate(tier, {f"needs.{job}.result": result}).returncode != 0


@pytest.mark.parametrize("tier,job", [
    *((tier, job) for tier in TIERS[1:] for job in APPLICATION_JOBS),
    *((tier, job) for tier in TIERS[2:] for job in HIGHER_TIER_JOBS),
    *(("comprehensive", job) for job in COMPREHENSIVE_JOBS),
])
def test_tiers_reject_an_unexpectedly_skipped_job(gate, tier, job):
    assert gate(tier, {f"needs.{job}.result": "skipped"}).returncode != 0


@pytest.mark.parametrize("tier", ["", "unknown", "true", "false", "full", "Routine", "Documentation"])
def test_missing_or_invalid_tier_cannot_pass(gate, tier):
    assert gate(tier).returncode != 0


@pytest.mark.parametrize("tier,job", [(tier, job) for tier, jobs in SKIPPED_JOBS.items() for job in jobs])
def test_lower_tiers_reject_jobs_that_should_not_have_run(gate, tier, job):
    assert gate(tier, {f"needs.{job}.result": "success"}).returncode != 0
