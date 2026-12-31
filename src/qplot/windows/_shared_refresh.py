"""Apply the main window's refresh choices to every retained plot source."""

from collections.abc import Iterator
from typing import Any

from ._source_consumer import attached_plot_sources, is_frozen_plot


def iter_plot_sources(owner: Any) -> Iterator[Any]:
    """Include closed overlay sources once, even when hosts form cycles."""
    pending = list(getattr(owner, "windows", ()))
    seen: set[int] = set()
    while pending:
        plot = pending.pop()
        if id(plot) in seen:
            continue
        seen.add(id(plot))
        state = plot.__dict__
        # Volume profiles retain their parent even after its window is closed.
        source = state.get("source")
        if source is not None:
            pending.append(source)
        pending.extend(attached_plot_sources(plot, per_entry=True))
        yield plot


def apply_shared_refresh_interval(owner: Any, interval: float) -> None:
    """Synchronise interval storage and timers without changing plot data."""
    for plot in iter_plot_sources(owner):
        update = getattr(plot, "set_shared_refresh_interval", None)
        if callable(update):
            update(interval)


def refresh_plot_sources(owner: Any) -> None:
    """Request one manual refresh per live source, preserving frozen data."""
    for plot in iter_plot_sources(owner):
        # Volume cuts follow their retained parent's publication. Starting a
        # cut here too would try a failed start twice for one button click.
        if is_frozen_plot(plot) or "source" in plot.__dict__:
            continue
        refresh = getattr(plot, "refreshWindow", None)
        if callable(refresh):
            refresh(force=True)
