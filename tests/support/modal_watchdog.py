"""Fail tests on modal windows that a headless test cannot answer.

A modal ``exec()`` runs a nested event loop until someone answers it. On the
offscreen platform nobody can, so an unexpected error dialog would otherwise
block its pytest worker forever with no CPU use.

qPlot reports worker, refresh and load failures through ``ErrorDialog``. The
guard answers those at once and records them, so the test fails promptly with
the dialog's text. Every other modal dialog or popup menu is bounded by the
watchdog: the nested loop still services timers, which lets it record and
close a window that stays open too long.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from PyQt6 import QtCore, QtWidgets, sip


@dataclass(frozen=True)
class ClosedModal:
    kind: str
    window_title: str
    text: str
    type_name: str

    def describe(self) -> str:
        return f"{self.kind} {self.type_name} {self.window_title!r}: {self.text}"


def _visible_text(widget: QtWidgets.QWidget, limit: int = 2000) -> str:
    parts = [widget.text()] if isinstance(widget, QtWidgets.QMessageBox) else []
    parts += [label.text() for label in widget.findChildren(QtWidgets.QLabel)]
    # ErrorDialog keeps its details in a collapsed plain-text view.
    parts += [view.toPlainText() for view in widget.findChildren(QtWidgets.QPlainTextEdit)]
    if isinstance(widget, QtWidgets.QMenu):
        parts += [action.text() for action in widget.actions()]
    text = " | ".join(dict.fromkeys(part for part in parts if part))
    return text if len(text) <= limit else text[:limit] + "…"


class ModalWatchdog:
    """Close any modal or popup that stays open for ``limit_seconds``."""

    def __init__(self, limit_seconds: float, interval_ms: int = 1000) -> None:
        self.limit_seconds = limit_seconds
        self.closed: list[ClosedModal] = []
        self._first_seen: dict[int, float] = {}
        self._timer = QtCore.QTimer()
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._check)

    @property
    def active(self) -> bool:
        return self._timer.isActive()

    def start(self) -> None:
        self._first_seen.clear()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def _check(self) -> None:
        now = time.monotonic()
        current = {}
        for kind, widget in (
            ("modal", QtWidgets.QApplication.activeModalWidget()),
            ("popup", QtWidgets.QApplication.activePopupWidget()),
        ):
            if widget is not None:
                # Wrappers of C++-created dialogs are not stable across calls.
                current[sip.unwrapinstance(widget)] = (kind, widget)
        self._first_seen = {key: self._first_seen.get(key, now) for key in current}
        for key, (kind, widget) in current.items():
            if now - self._first_seen[key] < self.limit_seconds:
                continue
            del self._first_seen[key]
            self.closed.append(ClosedModal(
                kind, widget.windowTitle(), _visible_text(widget), type(widget).__name__,
            ))
            if isinstance(widget, QtWidgets.QDialog):
                widget.done(QtWidgets.QDialog.DialogCode.Rejected)
            else:
                widget.close()


class UnexpectedErrorDialogs:
    """Answer each qPlot error dialog at once and remember what it reported.

    Only the first few texts are kept, so a dialog repeated on every refresh
    tick still gives a short failure message.
    """

    def __init__(self, keep: int = 5) -> None:
        self.keep = keep
        self.recorded: list[str] = []
        self.count = 0

    def summary(self) -> str:
        text = "; ".join(self.recorded)
        omitted = self.count - len(self.recorded)
        return text + (f"; and {omitted} more" if omitted else "")

    def clear(self) -> None:
        self.recorded.clear()
        self.count = 0

    def exec_replacement(self):
        def exec_(dialog: QtWidgets.QDialog) -> int:
            # Raising here would escape a Qt slot; answer and fail at teardown.
            # Like a real exec(), this leaves the dialog's lifetime to its caller.
            self.count += 1
            if len(self.recorded) < self.keep:
                self.recorded.append(_visible_text(dialog))
            return QtWidgets.QDialog.DialogCode.Rejected.value

        return exec_
