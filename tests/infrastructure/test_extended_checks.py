"""Calibration must distinguish a detected fault from a broken test run."""

from pathlib import Path

import pytest

from scripts.extended_checks import FAULTS, classify_result

pytestmark = pytest.mark.pure


@pytest.mark.parametrize("exit_code, outcome, expected", [
    (1, '<failure message="AssertionError">assert cell == reference</failure>', "detected"),
    (1, '<failure message="assert 2 == 1">assert cell == reference</failure>', "detected"),
    (1, '<failure message="AssertionError">assert something_else</failure>', "unexpected failure"),
    (1, '<failure message="TypeError">assert cell == reference</failure>', "unexpected failure"),
    (1, '<error>assert cell == reference</error>', "incomplete"),
    (0, '<skipped/>', "incomplete"),
    (0, '', "survived"),
    (3, '<failure message="AssertionError">assert cell == reference</failure>', "unexpected failure"),
])
def test_identify_only_the_target_assertion(tmp_path, exit_code, outcome, expected):
    report = tmp_path / "case.xml"
    report.write_text(f'<testsuite><testcase name="test_grid">{outcome}</testcase></testsuite>', encoding="utf-8")
    assert classify_result(report, exit_code, ["test_scan.py::test_grid"], "cell == reference") == expected


def test_missing_truncated_or_unrelated_report_is_inconclusive(tmp_path):
    report = tmp_path / "case.xml"
    args = report, 1, ["test_scan.py::test_grid"], "cell == reference"
    assert classify_result(*args) == "missing report"
    report.write_text("<testsuite>", encoding="utf-8")
    assert classify_result(*args) == "invalid report"
    report.write_text('<testsuite><testcase name="test_other"/></testsuite>', encoding="utf-8")
    assert classify_result(*args) == "wrong test"

@pytest.mark.parametrize("name", FAULTS)
def test_each_mutation_still_has_one_target(name):
    path, old, *_ = FAULTS[name]
    source = (Path(__file__).resolve().parents[2] / "src/qplot" / path).read_text(encoding="utf-8")
    assert source.count(old) == 1, f"Update {name} for the current {path}"
