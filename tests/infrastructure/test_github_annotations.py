"""CI failures must name themselves outside the job log."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.github_annotations import (
    MAXIMUM_MESSAGE_LENGTH,
    MAXIMUM_TEST_ANNOTATIONS,
    annotate_failure,
    error_annotation,
    shorten,
)
from scripts.validate_distribution import wheel_smoke_code

REPOSITORY = Path(__file__).resolve().parents[2]


def _environment(*, github: bool) -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")
    }
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    environment["PYTHONPATH"] = str(REPOSITORY)
    environment["GITHUB_ACTIONS"] = "true" if github else "false"
    return environment


def _run_suite(tmp_path: Path, source: str, *, github: bool = True, workers: int = 2):
    (tmp_path / "test_sample.py").write_text(source, encoding="utf-8")
    command = [
        sys.executable, "-m", "pytest", "-q", "-ra", "-p", "no:cacheprovider",
        "-p", "tests._ci_annotations",
    ]
    if workers:
        command += ["-p", "xdist.plugin", "-n", str(workers), "--max-worker-restart=0"]
    result = subprocess.run(
        command, cwd=tmp_path, env=_environment(github=github),
        capture_output=True, text=True, timeout=60,
    )
    annotations = [
        line for line in result.stdout.splitlines() if line.startswith("::error ")
    ]
    return result, annotations


@pytest.mark.pure
def test_annotation_is_one_line_and_escapes_command_characters() -> None:
    annotation = error_annotation(
        "a::b, 50%", "first\r\nsecond: 100%", file="tests/test_a.py", line=3,
    )
    assert annotation == (
        "::error file=tests/test_a.py,line=3,title=a%3A%3Ab%2C 50%25"
        "::first%0D%0Asecond: 100%25"
    )


@pytest.mark.pure
def test_long_messages_keep_both_ends() -> None:
    shortened = shorten("start" + "x" * 5000 + "end")
    assert len(shortened) == MAXIMUM_MESSAGE_LENGTH
    assert shortened.startswith("start") and shortened.endswith("end")
    assert shorten(" short\n") == "short"


@pytest.mark.parametrize("workers", [0, 2])
def test_each_failed_test_is_named_once(tmp_path: Path, workers: int) -> None:
    result, annotations = _run_suite(tmp_path, """
import pytest

@pytest.fixture
def broken():
    raise RuntimeError("no fixture")

def test_passes(): pass
def test_fails(): assert 1 + 1 == 3
def test_errors(broken): pass
@pytest.mark.skip
def test_skipped(): pass
""", workers=workers)
    assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout + result.stderr
    assert len(annotations) == 2, result.stdout
    error, failure = annotations
    assert "title=Failed%3A test_sample.py%3A%3Atest_errors" in error
    assert "no fixture" in error
    assert "file=test_sample.py,line=9," in failure
    assert "title=Failed%3A test_sample.py%3A%3Atest_fails" in failure
    assert "assert (1 + 1) == 3" in failure
    # The Windows jobs publish only the end of the output.
    assert result.stdout.index("short test summary") < result.stdout.index("::error ")


def test_crashed_worker_and_collection_error_are_named(tmp_path: Path) -> None:
    _result, crash = _run_suite(tmp_path, "import os\ndef test_dies(): os._exit(3)\n")
    assert any("test_dies" in line and "crashed" in line for line in crash)
    result, collection = _run_suite(tmp_path, "import missing_module_for_test\n")
    assert result.returncode != 0
    assert collection and all("missing_module_for_test" in line for line in collection)


def test_many_failures_stay_within_the_limit_and_none_is_lost(tmp_path: Path) -> None:
    count = MAXIMUM_TEST_ANNOTATIONS + 5
    _result, annotations = _run_suite(
        tmp_path,
        "import pytest\n"
        f"@pytest.mark.parametrize('case', range({count}))\n"
        "def test_fails(case): assert False\n",
        workers=0,
    )
    assert len(annotations) == MAXIMUM_TEST_ANNOTATIONS
    assert "title=6 more failures" in annotations[-1]
    named = set(re.findall(r"test_fails\[(\d+)\]", "\n".join(annotations)))
    assert named == {str(case) for case in range(count)}


def test_local_and_passing_runs_print_no_annotations(tmp_path: Path) -> None:
    result, annotations = _run_suite(
        tmp_path, "def test_fails(): assert False\n", github=False, workers=0,
    )
    assert result.returncode == pytest.ExitCode.TESTS_FAILED
    assert not annotations
    result, annotations = _run_suite(tmp_path, "def test_passes(): pass\n", workers=0)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not annotations


@pytest.mark.pure
def test_exception_is_annotated_and_still_raised(monkeypatch, capsys) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(ValueError, match="broken archive"):
        with annotate_failure("Validation"):
            raise ValueError("broken archive")
    annotation = capsys.readouterr().out.splitlines()[-1]
    assert annotation.startswith("::error title=Validation::")
    assert annotation.endswith("ValueError: broken archive")

    monkeypatch.delenv("GITHUB_ACTIONS")
    with pytest.raises(ValueError), annotate_failure("Validation"):
        raise ValueError("local")
    assert capsys.readouterr().out == ""


def test_isolated_smoke_script_reports_the_failed_check(tmp_path: Path) -> None:
    # Replace main() to stand in for any failed check.
    prefix, guard, body = wheel_smoke_code().rpartition('if __name__ == "__main__":')
    assert guard
    script = tmp_path / "smoke.py"
    script.write_text(
        prefix + "def main():\n    assert False, 'deadline missed'\n\n" + guard + body,
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-I", str(script)], cwd=tmp_path,
        env=_environment(github=True), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1
    annotations = [
        line for line in result.stdout.splitlines() if line.startswith("::error ")
    ]
    assert len(annotations) == 1, result.stdout + result.stderr
    assert "title=Installed wheel smoke test failed" in annotations[0]
    assert "AssertionError: deadline missed" in annotations[0]
    assert "AssertionError: deadline missed" in result.stderr


@pytest.mark.pure
def test_suite_loads_the_annotation_plugin(pytestconfig) -> None:
    assert pytestconfig.pluginmanager.has_plugin("tests._ci_annotations")
