"""Retire a closed Qt plot after its last consumer and refresh callback."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PyQt6 import QtCore


def close_superseded_plot(window: Any) -> None:
    """Retire a replaced source or temporary preview during internal cleanup."""
    from ._export_tasks import cancel_owner_exports

    cancel_owner_exports(window)
    window.close()


class PlotLifetime:
    """Keep a plot alive through its consumers and any outstanding Qt callbacks."""

    def __init__(self) -> None:
        self._source_consumers: set[object] | None = set()
        self._plot_retirement_timer: QtCore.QTimer | None = None

    @property
    def consumer_count(self) -> int:
        return len(self._source_consumers) if self._source_consumers is not None else 0

    def retain(self) -> Callable[[], int]:
        """Give this attachment the right to release only its own retention."""
        if self._source_consumers is None:
            raise RuntimeError("Cannot retain a retired plot.")
        token = object()
        self._source_consumers.add(token)

        def release() -> int:
            consumers = self._source_consumers
            if consumers is None or token not in consumers:
                return self.consumer_count
            consumers.remove(token)
            if not consumers and self._plot_retirement_timer is not None:
                self._plot_retirement_timer.start()
            return self.consumer_count

        return release

    def retire_after_close(self, window: QtCore.QObject, blocked: Callable[[], bool]) -> None:
        """Defer native deletion until the last consumer and callback have left."""
        if self._source_consumers is None or self._plot_retirement_timer is not None:
            return
        timer = QtCore.QTimer(window)
        timer.setInterval(25)
        self._plot_retirement_timer = timer

        def retire() -> None:
            if not self._source_consumers and blocked():
                return
            # The check can re-enter, destroy the window or add a new consumer.
            if self._source_consumers is None:
                return
            timer.stop()
            if not self._source_consumers:
                self._mark_retired()
                window.deleteLater()

        window.destroyed.connect(self._mark_retired)
        timer.timeout.connect(retire)
        if not self._source_consumers:
            timer.start()

    def _mark_retired(self) -> None:
        # Native ownership may end independently of the timer, e.g. at shutdown.
        self._source_consumers = None
        self._plot_retirement_timer = None
