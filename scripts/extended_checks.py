"""Replayable measurement, interaction, timing and test-sensitivity checks."""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]

SEQUENCES = (
    "tests/workers/test_heatmap_routes.py",
    "tests/windows/test_measurement_routes.py",
    "tests/widgets/test_preview_precision_routes.py",
    "tests/windows/test_axis_edit_session.py",
    "tests/windows/test_volume_publication.py",
    "tests/windows/test_plot_refresh_controller.py",
    "tests/windows/test_plot2d.py::test_colour_scale_fits_precise_ticks_and_large_title_on_open_plot",
    "tests/windows/test_font_preferences.py",
    "tests/workers/test_worker_array_heatmaps.py::test_array_heatmap_cancellation_closes_blob_readers_without_publication",
    "tests/workers/test_worker_array_heatmaps.py::test_large_array_blob_reads_are_bounded_and_physically_read_only",
)
TIMING = (
    "tests/windows/test_bounded_shutdown.py::test_blocked_diagnostic_io_cannot_delay_external_launcher_kill",
    "tests/lifecycle/test_shutdown_supervisor.py::test_slow_hello_authentication_cannot_commit_ready_after_startup_deadline",
    "tests/datahandling/test_trusted_live_partial_frames.py::test_explicit_cancel_of_partial_job_reply_is_bounded",
    "tests/datahandling/test_export_reader_audit.py",
    "tests/datahandling/test_trusted_wal_contention.py::test_polling_during_rapid_single_run_flushes",
)
# Each change must break one specific assertion in a single named test.
# A missing target, collection failure, skip, crash or timeout is inconclusive.
FAULTS = {
    "sweep-direction": (
        "tools/trace_average.py", "y = y[::-1]", "y = y.copy()",
        "tests/tools/test_trace_average.py::test_opposite_hall_sweeps_preserve_the_slope",
        "assert_array_equal(y, 4 * field)",
    ),
    "edge-owner": (
        "tools/heatmap_geometry.py", 'np.searchsorted(self.thresholds, np.asarray(values, dtype=float), side="right")',
        'np.searchsorted(self.thresholds, np.asarray(values, dtype=float), side="left")',
        "tests/workers/test_heatmap_routes.py::test_interior_edges_and_adjacent_floats_against_rational_intervals[0.0-10.0]",
        "assert_array_equal(bins.indices(probes), expected)",
    ),
    "shift-bin": (
        "tools/heatmap_gridding.py", "columns = exact_axis_indices(x, unique_x)",
        "columns = (exact_axis_indices(x, unique_x) + 1) % unique_x.size",
        "tests/workers/test_heatmap_routes.py::test_equivalent_exact_cells[buffered-scalar]",
        "at x=",
    ),
    "population": (
        "tools/sample_statistics.py", "_checked_samples(centered, check_cancelled)) / values.size",
        "_checked_samples(centered, check_cancelled)) / (values.size - 1)",
        "tests/tools/test_sample_statistics_accuracy.py::test_finite_summaries_match_exact_sample_oracle[large-signed-integers]",
        "finite_standard_deviation(values)",
    ),
    "count": (
        "windows/_dataset_statistics.py", "{values.size} points", "{values.size + 1} points",
        "tests/windows/test_dataset_statistics.py::test_statistics_include_all_samples_and_ignore_nonfinite",
        "text.startswith(",
    ),
    "derivative": (
        "tools/plot_csv.py", "if self.phase else x[:-1]", "if self.phase else x[1:]",
        "tests/windows/test_plot_csv_modes.py::test_processed_values_follow_native_controls_but_underlying_stays_exact[derivative]",
        "assert_array_equal(result, expected)",
    ),
    "depth": (
        "windows/_volume_publication.py", "({depth.unit})\", frame.depth),", "({depth.unit})\", frame.depth + 1),",
        "tests/windows/test_volume_publication.py::test_export_stays_with_accepted_plane_until_commit",
        'assert dict(volume._capture_heatmap_csv().constants)["field (V)"]',
    ),
    "grid": (
        "tools/plot_csv.py", "self.grid[j, i]", "self.grid[j, i-1]",
        "tests/windows/test_plot_csv_modes.py::test_heatmap_export_freezes_current_grid_without_a_database_read",
        "assert_array_equal(result,",
    ),
    "linked-edit": (
        "windows/_axis_edit_session.py", " and link.revision == preview.revision:", ":",
        "tests/windows/test_axis_edit_session.py::test_later_navigation_to_same_limits_is_an_independent_choice[False]",
        "pytest.approx([1, 17])",
    ),
}


def run_tests(folder, name, selectors, *, seed, scale, source, assertion=None):
    """Keep logs even when pytest aborts or an expected fault survives."""
    xml = folder / f"{name}.xml"
    args = [sys.executable, "-m", "pytest", "-o", "pythonpath=", "-p", "no:cacheprovider",
            "-v", "-rP", "--tb=short", "--timeout=120", "--durations=12",
            f"--junitxml={xml}", *selectors]
    with tempfile.TemporaryDirectory(prefix="qplot-check-") as profile:
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR=str(scale),
                   QPLOT_STRESS_SEED=str(seed), PYTHONPATH=os.pathsep.join((str(source), str(ROOT))),
                   PYTHONIOENCODING="utf-8", HOME=profile, USERPROFILE=profile,
                   APPDATA=profile, LOCALAPPDATA=profile, XDG_CONFIG_HOME=profile,
                   MPLCONFIGDIR=str(Path(profile) / "mpl"))
        with (folder / f"{name}.log").open("wb") as log:
            print(f"Running {name}", flush=True)
            result = subprocess.run(args, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    return classify_result(xml, result.returncode, selectors, assertion)


def classify_result(xml, returncode, selectors, assertion):
    """A killed process or unrelated assertion cannot count as a detection."""
    if not xml.is_file():
        return "missing report"
    try:
        cases = ElementTree.parse(xml).findall(".//testcase")
    except ElementTree.ParseError:
        return "invalid report"
    if not cases or any(case.find("error") is not None or case.find("skipped") is not None for case in cases):
        return "incomplete"
    failures = [item for case in cases if (item := case.find("failure")) is not None]
    if assertion is None:
        return "passed" if returncode == 0 and not failures else "failed"
    if len(cases) != 1 or cases[0].get("name") != selectors[0].split("::")[-1]:
        return "wrong test"
    if not failures and returncode == 0:
        return "survived"
    if (returncode == 1 and len(failures) == 1
            and assertion in (failures[0].text or "")
            and failures[0].get("message", "").startswith(("AssertionError", "assert "))):
        return "detected"
    return "unexpected failure"


def campaign(options, folder):
    def run(name, cases, *, source=ROOT / "src", assertion=None):
        status = run_tests(folder, name, cases, source=source, assertion=assertion,
                           seed=options.seed, scale=options.scale)
        print(name, status, flush=True)
        return status

    if options.suite == "sequences":
        yield "sequences", run("sequences", SEQUENCES)
    elif options.suite == "timing":
        yield "first-use", run("first-use", ["tests/windows/measure_first_heatmap.py"])
        yield "timing", run("timing", TIMING)
    else:
        status = run("control", [case[3] for case in FAULTS.values()])
        yield "control", status
        if status != "passed":
            return
        for name, (path, old, new, selector, assertion) in FAULTS.items():
            with tempfile.TemporaryDirectory(prefix="qplot-fault-") as temp:
                source = Path(temp) / "src"
                shutil.copytree(ROOT / "src/qplot", source / "qplot",
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                module = source / "qplot" / path
                text = module.read_text(encoding="utf-8")
                if text.count(old) != 1:
                    yield name, "target changed"
                    continue
                module.write_text(text.replace(old, new), encoding="utf-8")
                yield name, run(name, [selector], source=source, assertion=assertion)


def source_revision():
    if sha := os.getenv("GITHUB_SHA"):
        return sha
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL, text=True,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["sequences", "timing", "mutations"])
    parser.add_argument("--seed", type=int, default=int(datetime.now(UTC).strftime("%Y%m%d")))
    parser.add_argument("--scale", type=float, choices=(1., 1.5, 2.), default=1.)
    parser.add_argument("--output", type=Path, default=ROOT / "other" / "extended-checks")
    options = parser.parse_args()
    options.output.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=f"{options.suite}-{options.seed}-", dir=options.output.resolve()))
    replay = f"python scripts/extended_checks.py {options.suite} --seed {options.seed} --scale {options.scale}"
    print(f"Reports in {folder}\nReplay with {replay}", flush=True)
    report = dict(seed=options.seed, scale=options.scale, platform=platform.platform(), python=sys.version,
                  packages={p: version(p) for p in ("qcodes", "numpy", "PyQt6", "PyQt6-Qt6", "pyqtgraph",
                                                     "matplotlib", "apsw", "qplotter-native", "pytest")},
                  revision=source_revision(), replay=replay, results={})
    summary = folder / "summary.json"
    summary.write_text(json.dumps(report, indent=2), encoding="utf-8")
    for name, status in campaign(options, folder):
        report["results"][name] = status
        summary.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return int(any(value not in {"passed", "detected"} for value in report["results"].values()))


if __name__ == "__main__":
    sys.exit(main())
