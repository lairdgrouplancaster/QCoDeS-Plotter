"""Ownership of axis settings during one modeless plot settings session."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from weakref import ReferenceType, ref

if TYPE_CHECKING:
    from ._mixed_plots import MixedPlotMixin
    from ._plot_axes import AxisName
    from ._plot_axis_scaling import (
        AxisSettings,
        PlotAxisScalingMixin,
        RangeLink,
    )
    from ._plot_host import PlotHost


@dataclass(frozen=True, slots=True)
class _LinkedPreview:
    opening: AxisSettings
    latest: AxisSettings
    revision: int


class AxisEditSession:
    """Remember only edits that Cancel still owns.

    The plot windows own the actual views. A temporary volume can take over
    the editor, but only the original plot's axes survive cancellation. Edits
    propagated to other windows can originate from either plot.
    """

    def __init__(self, owner: MixedPlotMixin) -> None:
        self._owners: list[ReferenceType[MixedPlotMixin]] = [ref(owner)]
        self._opening: dict[AxisName, AxisSettings] = {}
        self._edited: set[AxisName] = set()
        self._linked: dict[RangeLink, _LinkedPreview] = {}
        self._keep: bool | None = None

    @property
    def finishing(self) -> bool:
        return self._keep is not None

    @property
    def cancelled(self) -> bool:
        return self._keep is False

    def accepts_addition(self, owner: PlotHost) -> bool:
        """A nested dialogue may cancel the edit or move it to a new plot."""
        current = self._owners[-1]()
        if self.cancelled or current is None:
            return False
        # OK can close the editor while the first volume in a group is
        # awaiting metadata. Only its explicit successor inherits the group.
        return current is owner or (self.finishing and current.drop_target() is owner)

    @staticmethod
    def _live_owner(pointer: ReferenceType[MixedPlotMixin]) -> MixedPlotMixin | None:
        owner = pointer()
        if owner is not None and not owner.appearance_available:
            return None
        return owner

    @property
    def root(self) -> MixedPlotMixin | None:
        return self._live_owner(self._owners[0])

    def owners(self) -> list[MixedPlotMixin]:
        return [owner for pointer in self._owners if (owner := self._live_owner(pointer)) is not None]

    def retiring(self, *, keep: bool) -> list[MixedPlotMixin]:
        """Identify superseded plots without assuming the first owner is still alive."""
        retiring = self._owners[:-1] if keep else self._owners[1:]
        return [owner for pointer in retiring if (owner := self._live_owner(pointer)) is not None]

    def begin_finish(self, *, keep: bool) -> None:
        """Ignore changes from teardown and guard any deferred dataset additions."""
        self._keep = keep

    def resume(self) -> None:
        """A failed or declined source promotion leaves the edit history intact."""
        self._keep = None

    def adopt(self, replacement: MixedPlotMixin) -> None:
        self._owners.append(ref(replacement))

    def remember(self, owner: PlotAxisScalingMixin, axis: AxisName, *, edited: bool = False) -> None:
        if self.finishing or owner is not self.root:
            return
        if axis not in self._opening:
            self._opening[axis] = owner.capture_axis_settings(axis)
        if edited:
            self._edited.add(axis)

    def transpose(self, owner: PlotAxisScalingMixin, sides: dict[AxisName, AxisName]) -> None:
        # Also follow the inverse swap performed while reverting appearance.
        if owner is self.root:
            self._opening = {sides[axis]: saved for axis, saved in self._opening.items()}
            self._edited = {sides[axis] for axis in self._edited}

    def tracks_preview(self, owner: PlotAxisScalingMixin, axis: AxisName) -> bool:
        return (not self.finishing and owner is self._owners[-1]()
                and (owner is not self.root or axis in self._edited))

    def record_preview(
        self, link: RangeLink, before: AxisSettings, after: AxisSettings, *, prior_revision: int,
    ) -> None:
        if self.finishing or before == after:
            return
        # A peer may have navigated or accepted a separate edit since our last
        # preview. Only undo back to that newer state, including its settings.
        previous = self._linked.get(link)
        opening = before
        if previous is not None and previous.revision == prior_revision and previous.latest == before:
            opening = previous.opening
        self._linked[link] = _LinkedPreview(opening, after, link.revision)

    def retarget(self, destinations: dict[RangeLink, RangeLink | None]) -> None:
        """Follow promoted plot sources, including temporarily detached links."""
        def updated(settings: AxisSettings) -> AxisSettings:
            # A weak reference cannot be hashed for the first time after collection.
            if settings.linked is None or settings.linked.owner() is None:
                return settings
            target = destinations.get(settings.linked, settings.linked)
            return settings if target is settings.linked else replace(settings, linked=target)

        self._opening = {axis: updated(saved) for axis, saved in self._opening.items()}
        self._linked = {
            target: _LinkedPreview(updated(preview.opening), updated(preview.latest), target.revision)
            for link, preview in self._linked.items()
            if link.revision == preview.revision and (target := destinations.get(link, link)) is not None
        }

    def restore(self, *, include_root: bool = True) -> None:
        """Restore peers before reconnecting the original owner's ranges."""
        for link, preview in self._linked.items():
            endpoint = link.endpoint()
            target = link.owner()
            if endpoint is not None and target is not None and link.revision == preview.revision:
                _, axis = endpoint
                if target.capture_axis_settings(axis) == preview.latest:
                    target.restore_axis_settings(axis, preview.opening, clear_draft=False)
        root = self.root
        if include_root and root is not None:
            for axis, saved in self._opening.items():
                if axis in self._edited:
                    root.restore_axis_settings(axis, saved)
