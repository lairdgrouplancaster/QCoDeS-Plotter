"""Seed the main window's selected run in tests without assigning its fields."""

from dataclasses import replace

from qplot.windows._run_selection import RunSelection, RunSelectionSnapshot

_UNCHANGED = object()


def _keep_open(_dataset, *, context):
    """A test double without dataset ownership drops a released dataset unclosed."""
    return False


def run_selection(window, *, close_dataset=None):
    """Return the window's selection, installing an empty one on a test double.

    A double that provides the window's closing policy keeps it; otherwise a
    released dataset is dropped without being closed.
    """
    selection = getattr(window, "run_selection", None)
    if selection is None:
        if close_dataset is None:
            close_dataset = getattr(window, "_close_dataset_if_unowned", None) or _keep_open
        selection = RunSelection(close_dataset)
        window.run_selection = selection
    return selection


def seed_run_selection(
    window,
    *,
    run_id=_UNCHANGED,
    guid=_UNCHANGED,
    dataset=_UNCHANGED,
    dataset_key=_UNCHANGED,
    close_dataset=None,
):
    """Set the named selection fields verbatim, keeping the others.

    Seeding restores a snapshot, so it neither closes a dataset nor moves the
    selection's fence.
    """
    selection = run_selection(window, close_dataset=close_dataset)
    fields = {
        name: value
        for name, value in (
            ("run_id", run_id),
            ("guid", guid),
            ("dataset", dataset),
            ("dataset_key", dataset_key),
        )
        if value is not _UNCHANGED
    }
    selection.restore(replace(selection.snapshot(), **fields))
    return selection


__all__ = ["RunSelectionSnapshot", "run_selection", "seed_run_selection"]
