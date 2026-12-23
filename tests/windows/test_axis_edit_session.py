"""Modeless axis edits survive link changes, navigation and temporary owners."""

import gc
import os
from dataclasses import dataclass
from itertools import combinations
from random import Random
from weakref import ref

import pytest
from PyQt6 import QtCore
from PyQt6.QtTest import QTest

from qplot.windows._axis_edit_session import AxisEditSession
from tests.support.windows.merged_trace_metadata import merged_plots as merged_plots


@dataclass(frozen=True)
class _Link:
    owner: ref
    side: str
    revision: int = 0

    def endpoint(self):
        return None if self.owner() is None else (self.owner(), self.side)


@dataclass(frozen=True)
class _Settings:
    maximum: int
    linked: _Link | None = None


class _Plot:
    appearance_available = True

    def __init__(self, **settings):
        self.axes = settings
        self.restored = []

    def _capture_axis_settings(self, side):
        return self.axes[side]

    def _restore_axis_settings(self, side, settings, *, clear_draft=True):
        self.axes[side] = settings
        self.restored.append((side, clear_draft))


@pytest.mark.pure
def test_cancel_follows_transposed_and_promoted_axes_across_temporary_owners():
    peer = _Plot(x=_Settings(5))
    previous = _Link(ref(peer), "x")
    original = _Plot(x=_Settings(5, previous), y=_Settings(2))
    session = AxisEditSession(original)
    session.remember(original, "y")
    session.remember(original, "x", edited=True)
    session.record_preview(previous, peer.axes["x"], _Settings(7), prior_revision=0)
    original.axes = {"y": _Settings(7), "x": _Settings(11)}
    session.transpose(original, {"x": "y", "y": "x"})
    volume = _Plot(y=_Settings(7))
    session.adopt(volume)
    assert session.retiring(keep=True) == [original]
    assert session.retiring(keep=False) == [volume]
    assert session.tracks_preview(volume, "y")
    assert not session.tracks_preview(original, "y")
    assert not session.accepts_addition(original)
    assert session.accepts_addition(volume)

    replacement = _Plot(x2=_Settings(7))
    promoted = _Link(ref(replacement), "x2")
    session.retarget({previous: promoted})
    session.record_preview(promoted, replacement.axes["x2"], _Settings(9), prior_revision=0)
    replacement.axes["x2"] = _Settings(9)
    session.begin_finish(keep=True)
    assert not session.tracks_preview(volume, "y")
    session.resume()
    assert session.tracks_preview(volume, "y")
    assert not session.cancelled
    session.begin_finish(keep=False)
    assert session.cancelled
    assert not session.accepts_addition(volume)
    session.restore()
    assert replacement.axes == {"x2": _Settings(5)}
    assert replacement.restored == [("x2", False)]
    assert original.axes == {"y": _Settings(5, promoted), "x": _Settings(11)}
    assert original.restored == [("y", True)]
    assert not volume.restored and not peer.restored


@pytest.mark.pure
def test_closed_windows_are_not_retained_or_confused_with_the_root():
    peer = _Plot()
    original = _Plot(x=_Settings(1, _Link(ref(peer), "x")))
    session = AxisEditSession(original)
    session.remember(original, "x", edited=True)
    temporary = _Plot()
    session.adopt(temporary)
    session.adopt(_Plot())
    old = ref(original)
    target = ref(peer)
    del original, peer
    gc.collect()
    assert old() is None and target() is None
    assert session.root is None
    assert session.owners() == session.retiring(keep=False) == [temporary]
    # The saved link's weak reference has never been hashed.
    session.retarget({})
    session.restore()
    assert not temporary.restored


def _set_maximum(plot, value):
    plot.open_axis_scale_dialog("x")
    field = plot._axis_scale_controls["x"].rangeEntry.fields["max"]
    field.setFocus()
    field.selectAll()
    QTest.keyClicks(field, str(value))
    QTest.keyClick(field, QtCore.Qt.Key.Key_Return)


def _link_chain(plots):
    first, second, third = plots
    for plot in plots:
        plot.vb.setXRange(1, 5, padding=0)
    for follower, target in ((second, third), (first, second)):
        follower.open_axis_scale_dialog("x")
        combo = follower._axis_scale_controls["x"].linkCombo
        combo.setCurrentIndex(combo.findData(ref(target.vb)))
        follower._plot_appearance_dialog.accept()
        assert follower.vb.linkedView(0) is target.vb


def test_cancel_after_peer_edit_and_move_to_unused_axis(merged_plots, qapplication):
    _, plots, *_ = merged_plots
    first, second, third = plots
    _link_chain(plots)
    _set_maximum(first, 17)
    assert third.vb.viewRange()[0] == [1, 17]
    _set_maximum(second, 23)
    second._plot_appearance_dialog.accept()
    assert third.vb.viewRange()[0] == [1, 23]
    _set_maximum(first, 29)
    assert third.vb.viewRange()[0] == [1, 29]
    editor = first._plot_appearance_dialog
    editor.show_page("Datasets")
    editor.x_axis.setCurrentText("Top")
    assert first._axis_scale_axis_is_used("x2")
    first.open_axis_scale_dialog("x2")
    first._axis_scale_controls["x2"].invertCheck.click()
    editor.reject()
    qapplication.processEvents()
    assert not first._axis_scale_axis_is_used("x2")
    assert not first._capture_axis_settings("x2").inverted
    for plot in plots:
        assert plot.vb.viewRange()[0] == pytest.approx([1, 23])


@pytest.mark.parametrize("preview_again", [False, True])
def test_cancelled_peer_edit_returns_control_to_original_preview(merged_plots, qapplication, preview_again):
    _, plots, *_ = merged_plots
    first, second, _ = plots
    _link_chain(plots)
    _set_maximum(first, 17)
    _set_maximum(second, 23)
    for plot in plots:
        assert plot.vb.viewRange()[0] == pytest.approx([1, 23])
    second._plot_appearance_dialog.reject()
    qapplication.processEvents()
    for plot in plots:
        assert plot.vb.viewRange()[0] == pytest.approx([1, 17])
    if preview_again:
        _set_maximum(first, 28)
    first._plot_appearance_dialog.reject()
    qapplication.processEvents()
    for plot in plots:
        assert plot.vb.viewRange()[0] == pytest.approx([1, 5])


@pytest.mark.parametrize("preview_again", [False, True])
def test_later_navigation_to_same_limits_is_an_independent_choice(merged_plots, qapplication, preview_again):
    _, plots, *_ = merged_plots
    first, _, third = plots
    _link_chain(plots)
    _set_maximum(first, 17)
    third.vb.setXRange(1, 21, padding=0)
    third.vb.setXRange(1, 17, padding=0)
    if preview_again:
        _set_maximum(first, 28)
        assert third.vb.viewRange()[0] == [1, 28]
    first._plot_appearance_dialog.reject()
    qapplication.processEvents()
    for plot in plots:
        assert plot.vb.viewRange()[0] == pytest.approx([1, 17])


@pytest.mark.parametrize("preview_again", [False, True])
def test_closing_editor_owner_rolls_back_only_its_live_peer_preview(merged_plots, qapplication, preview_again):
    _, plots, *_ = merged_plots
    first, second, third = plots
    _link_chain(plots)
    _set_maximum(first, 17)
    third.vb.setXRange(1, 21, padding=0)
    if preview_again:
        _set_maximum(first, 28)
        assert third.vb.viewRange()[0] == [1, 28]
    first.close()
    qapplication.processEvents()
    for peer in (second, third):
        assert peer.vb.viewRange()[0] == pytest.approx([1, 21])


def _shortest_failure(actions, replay, original):
    # Short traces make exhaustive reduction cheap. Compare assertion sites so
    # a different error encountered while reducing cannot replace the failure.
    def failure_site(error):
        frame = error.__traceback__
        while frame.tb_next is not None:
            frame = frame.tb_next
        return frame.tb_frame.f_code, frame.tb_lineno

    for size in range(len(actions)):
        for candidate in combinations(actions, size):
            try:
                replay(candidate)
            except AssertionError as error:
                if failure_site(error) == failure_site(original):
                    return candidate
    return actions


@pytest.mark.pure
def test_reducer_replays_only_the_shortest_trace_that_fails_the_same_check():
    def replay(actions):
        assert "open" in actions
        assert "edit" not in actions or "cancel" not in actions

    actions = ("open", "refresh", "edit", "navigate", "cancel")
    with pytest.raises(AssertionError) as failure:
        replay(actions)
    assert _shortest_failure(actions, replay, failure.value) == ("open", "edit", "cancel")


_SEED = os.environ.get("QPLOT_STRESS_SEED")


@pytest.mark.parametrize("case", range(2 if _SEED is None else 8))
def test_linked_edit_sequence(merged_plots, qapplication, case):
    """Verify every edit against the last committed maximum, then Keep or Cancel."""
    _, plots, *_ = merged_plots
    _link_chain(plots)
    first, second, third = plots
    keep = bool(case % 2)
    seed = int(_SEED) if _SEED is not None else 122
    rng = Random(seed + case)
    kinds = ["preview", "peer", "navigate", "preview"]
    rng.shuffle(kinds)
    actions = tuple(zip(kinds, rng.sample(range(8, 90), len(kinds)), strict=True))

    def replay(sequence):
        third.vb.setXRange(1, 5, padding=0)
        first.open_axis_scale_dialog("x")
        shown = committed = 5
        try:
            for kind, maximum in sequence:
                if kind == "navigate":
                    third.vb.setXRange(1, maximum, padding=0)
                elif kind == "peer":
                    _set_maximum(second, maximum)
                    second._plot_appearance_dialog.accept()
                else:
                    _set_maximum(first, maximum)
                qapplication.processEvents()
                shown = maximum
                if kind != "preview":
                    committed = maximum
                for plot in plots:
                    assert plot.vb.viewRange()[0] == pytest.approx([1, shown]), (kind, maximum)

            editor = first._plot_appearance_dialog
            if keep:
                editor.accept()
            else:
                editor.reject()
            qapplication.processEvents()
            assert editor.axis_edits is None
            for plot in plots:
                assert plot.vb.viewRange()[0] == pytest.approx([1, shown if keep else committed])
        finally:
            for plot in (second, first):
                if plot._plot_appearance_dialog.isVisible():
                    plot._plot_appearance_dialog.reject()

    try:
        replay(actions)
    except AssertionError as error:
        shortest = _shortest_failure(actions, replay, error)
        raise AssertionError(
            f"QPLOT_STRESS_SEED={seed}, case={case}, keep={keep}, actions={actions}, shortest={shortest}"
        ) from error
