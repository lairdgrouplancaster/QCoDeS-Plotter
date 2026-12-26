"""Describe CI failures in GitHub annotations.

GitHub shows annotations on the pull request and in its public API, whereas a
job log needs a signed-in user. This module must stay self-contained: the
distribution validator copies its source into the installed-wheel smoke script.
"""

import os
import traceback
from contextlib import contextmanager

# The runner keeps ten errors from each step. Leave room for the failed command
# and for the runner's own exit-code message.
MAXIMUM_TEST_ANNOTATIONS = 8
MAXIMUM_MESSAGE_LENGTH = 1500


def annotations_enabled():
    """Return whether a GitHub Actions runner is reading this process's output."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


def shorten(text, limit=MAXIMUM_MESSAGE_LENGTH):
    """Keep both ends of a long message, where errors put the useful parts."""
    text = text.strip()
    if len(text) <= limit:
        return text
    marker = "\n[...]\n"
    head = (limit - len(marker)) // 2
    tail = limit - len(marker) - head
    return text[:head] + marker + text[-tail:]


def error_annotation(title, message, *, file=None, line=None):
    """Return the one-line workflow command for an error annotation."""

    def escape(value):
        return str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")

    properties = {"file": file, "line": line, "title": title}
    encoded = ",".join(
        f"{name}={escape(value).replace(':', '%3A').replace(',', '%2C')}"
        for name, value in properties.items()
        if value is not None
    )
    return f"::error {encoded}::{escape(shorten(message))}"


@contextmanager
def annotate_failure(title):
    """Report an exception to GitHub and re-raise it.

    Do not replace this with ``sys.excepthook``. PyQt aborts on an unhandled
    error in a slot only while the default hook is installed, and the smoke test
    relies on that.
    """
    try:
        yield
    except Exception as error:
        if annotations_enabled():
            details = "".join(traceback.format_exception(error, limit=-3))
            # Workflow commands are recognised only at the start of a line.
            print("\n" + error_annotation(title, details), flush=True)
        raise
