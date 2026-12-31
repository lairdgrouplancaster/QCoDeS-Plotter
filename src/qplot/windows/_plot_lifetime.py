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
        consumers = self._source_consumers
        if consumers is None:
            raise RuntimeError("Cannot retain a retired plot.")
        token = object()
        consumers.add(token)

        def release() -> int:
            if token not in consumers:
                return self.consumer_count
            consumers.remove(token)
            if not consumers and self._plot_retirement_timer is not None:
                self._plot_retirement_timer.start()
            return self.consumer_count

        return release

    def retire_after_close(self, window: QtCore.QObject, blocked: Callable[[], bool]) -> None:
        """Defer native deletion until the last consumer and callback have left."""
        if self._plot_retirement_timer is not None:
            return
        timer = QtCore.QTimer(window)
        timer.setInterval(25)
        self._plot_retirement_timer = timer

        def retire() -> None:
            if self._source_consumers:
                timer.stop()
            elif not blocked():
                # No callback can reclaim a receiver once deletion is posted.
                self._source_consumers = None
                timer.stop()
                window.deleteLater()

        timer.timeout.connect(retire)
        if not self._source_consumers:
            timer.start()
