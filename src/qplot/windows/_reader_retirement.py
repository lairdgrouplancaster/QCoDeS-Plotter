"""Displaced trusted readers remain owned until their actual zero-wait join."""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum, auto
from typing import TYPE_CHECKING

from ._shutdown_resources import shutdown_error

if TYPE_CHECKING:
    from PyQt6.QtCore import QTimer

    from qplot.datahandling.trusted_live_service import TrustedLiveReadService


class _Phase(Enum):
    CHECK_PLOTS = auto()
    REQUEST_CLOSE = auto()
    WAIT_FOR_EXIT = auto()


class ReaderRetirement:
    """Track detached readers on the GUI thread without writing broker state."""

    def __init__(self, retains: Callable[[TrustedLiveReadService], bool], timer: QTimer):
        self._retains = retains
        self._timer = timer
        timer.timeout.connect(self.reap)
        self._readers: dict[TrustedLiveReadService, _Phase] = {}
        self._errors: dict[TrustedLiveReadService, str] = {}

    @property
    def services(self) -> frozenset[TrustedLiveReadService]:
        return frozenset(self._readers)

    @property
    def diagnostics(self) -> tuple[str, ...]:
        return tuple(self._errors.values())

    def retire(self, service: TrustedLiveReadService, *, force: bool = False) -> None:
        # Keep ownership even when the retention probe or close request raises.
        # Forced close is irreversible, including across a failed first attempt.
        phase = self._readers.setdefault(service, _Phase.CHECK_PLOTS)
        if force and phase is _Phase.CHECK_PLOTS:
            self._readers[service] = _Phase.REQUEST_CLOSE
        if not self._timer.isActive():
            self._timer.start()
        self._advance(service, report_failure=True)

    def reap(self) -> None:
        """Retry failures independently, including on a Qt timer tick."""
        for service in tuple(self._readers):
            self._advance(service, report_failure=False)

    def stop_polling(self) -> None:
        """GUI shutdown is complete or has reached its hard deadline."""
        self._timer.stop()

    def _advance(self, service: TrustedLiveReadService, *, report_failure: bool) -> None:
        try:
            if self._readers[service] is _Phase.CHECK_PLOTS:
                if self._retains(service):
                    self._errors.pop(service, None)
                    return
                self._readers[service] = _Phase.REQUEST_CLOSE
            if self._readers[service] is _Phase.REQUEST_CLOSE:
                service.close_async()
                self._readers[service] = _Phase.WAIT_FOR_EXIT
            closed = service.wait_closed(0)
        except BaseException as error:
            self._errors[service] = f"retired service cleanup raised {shutdown_error(error)}"
            if report_failure and self._readers[service] is not _Phase.WAIT_FOR_EXIT:
                raise
            return
        self._errors.pop(service, None)
        if closed:
            del self._readers[service]
            if not self._readers:
                self._timer.stop()
