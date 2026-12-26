"""Compare GitHub runner waits with test execution on recent qPlot PR runs."""

import argparse
import json
import re
from datetime import datetime
from statistics import median
from urllib.error import URLError
from urllib.request import Request, urlopen

API = "https://api.github.com/repos/lairdgrouplancaster/QCoDeS-Plotter/actions"
TEST_STEPS = ("Run compatibility test suite", "Run partitioned full test suite", "Run full test suite")


def fetch(path):
    request = Request(f"{API}/{path}", headers={"Accept": "application/vnd.github+json"})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def minutes(start, end):
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 60


def timing(run, jobs):
    """Measure the first attempt separately from the elapsed time including retries."""
    waits = []
    tests = []
    unassigned = 0
    ready = None
    for job in jobs:
        if job["conclusion"] == "skipped":
            continue
        # The gate does not wait for advisory jobs, which can outlast it.
        if job["name"] == "Required checks" and job["conclusion"] == "success":
            ready = minutes(run["created_at"], job["completed_at"])
        steps = [s for s in job.get("steps") or () if s.get("started_at") and s["conclusion"] != "skipped"]
        # An unassigned job can have started_at == created_at even though it
        # spent its entire lifetime in the queue. Use the first actual step.
        if steps:
            waits.append(minutes(job["created_at"], steps[0]["started_at"]))
        elif job["conclusion"] == "cancelled" and not job.get("runner_name"):
            unassigned += 1
            waits.append(minutes(job["created_at"], job["completed_at"]))
        for step in steps:
            if step["name"].startswith(TEST_STEPS) and step.get("completed_at"):
                tests.append(minutes(step["started_at"], step["completed_at"]))

    # Only comprehensive runs have full suites on Python 3.13. The coverage jobs
    # use literal partition numbers only in the two higher tiers: a skipped Linux
    # matrix may retain an unexpanded name in the Actions API. Every tier but
    # documentation builds the Linux native wheel.
    names = [job["name"] for job in jobs]
    if any("Python 3.13 PyQt6 latest (full " in name for name in names):
        scope = "comprehensive"
    elif any(re.fullmatch(r"Coverage \(\d+/\d+\)", name) for name in names):
        scope = "intermediate"
    elif any(job["name"].startswith("native-linux") and job["conclusion"] == "skipped" for job in jobs):
        scope = "documentation"
    else:
        scope = "routine"
    return {
        "run": run["run_number"],
        "scope": scope,
        "result": run["conclusion"],
        "attempts": run["run_attempt"],
        "total": minutes(run["created_at"], run["updated_at"]),
        "ready": ready,
        "wait": max(waits, default=None),
        "test": max(tests, default=None),
        "unassigned": unassigned,
    }


def recent_runs(limit):
    page = fetch("workflows/ci.yml/runs?event=pull_request&status=completed&per_page=100")
    runs = [r for r in page["workflow_runs"] if r["conclusion"] != "cancelled"]
    for run in runs[:limit]:
        page = fetch(f"runs/{run['id']}/attempts/1/jobs?per_page=100")
        if len(page["jobs"]) != page["total_count"]:
            raise ValueError(f"Incomplete job list for run {run['run_number']}")
        yield timing(run, page["jobs"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10, help="Number of runs to compare (default 10)")
    args = parser.parse_args()
    if not 1 <= args.limit <= 100:
        parser.error("--limit must be between 1 and 100")
    try:
        rows = list(recent_runs(args.limit))
    except (URLError, TimeoutError, ValueError) as error:
        parser.exit(1, f"Could not read CI timings: {error}\n")
    if not rows:
        parser.exit(1, "No completed PR runs found.\n")
    print("Minutes. Total includes retries. Ready, longest queue and longest test step refer to attempt one.")
    print("   Run  Scope          Result      Attempts   Total   Ready   Queue    Test  Unassigned")
    for row in rows:
        ready, wait, test = (
            "-" if row[key] is None else f"{row[key]:.1f}" for key in ("ready", "wait", "test"))
        print(f"{row['run']:6}  {row['scope']:13}  {row['result']:10}  {row['attempts']:8}  {row['total']:6.1f}  "
              f"{ready:>6}  {wait:>6}  {test:>6}  {row['unassigned']:10}")
    for scope in ("documentation", "routine", "intermediate", "comprehensive"):
        times = [row["ready"] for row in rows if row["scope"] == scope and row["ready"] is not None]
        if times:
            print(f"{scope.title()} median time to pass Required checks (n={len(times)})  {median(times):.1f} min")


if __name__ == "__main__":
    main()
