"""Name failed tests in GitHub annotations, which need no access to the job log."""

from __future__ import annotations

import pytest

from scripts.github_annotations import (
    MAXIMUM_TEST_ANNOTATIONS,
    annotations_enabled,
    error_annotation,
)


def _annotation(report) -> str:
    crash = getattr(report.longrepr, "reprcrash", None)
    # Collection errors and crashed workers have no line number.
    path, line = (getattr(report, "location", None) or (None, None))[:2]
    return error_annotation(
        f"Failed: {report.nodeid}",
        crash.message if crash is not None else report.longreprtext,
        file=path.replace("\\", "/") if path else None,
        line=line + 1 if line is not None else None,
    )


def failure_annotations(reports) -> list[str]:
    """Annotate each failure, or name the last ones together if there are too many."""
    if len(reports) <= MAXIMUM_TEST_ANNOTATIONS:
        return [_annotation(report) for report in reports]
    shown = MAXIMUM_TEST_ANNOTATIONS - 1
    others = reports[shown:]
    return [_annotation(report) for report in reports[:shown]] + [
        error_annotation(
            f"{len(others)} more failures",
            "\n".join(report.nodeid for report in others),
        )
    ]


# Only the controlling process has a terminal summary, so xdist workers do not
# repeat it. Finish after the short summary: the Windows jobs publish only the
# end of the test output.
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_terminal_summary(terminalreporter):
    result = yield
    if annotations_enabled():
        reports = [
            report
            for outcome in ("error", "failed")
            for report in terminalreporter.stats.get(outcome, ())
        ]
        for annotation in failure_annotations(reports):
            terminalreporter.write_line(annotation)
    return result
