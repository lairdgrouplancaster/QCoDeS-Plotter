"""Qt-free display policy for heatmap thumbnails.

The legacy snapshot preview and the provisional thumbnail drawn from an open
plot use these steps after their cells are formed. Cell assignment and means
belong to :mod:`qplot.tools.heatmap_gridding`; Qt image assembly stays with
the caller.

Previews never invent values. Missing, non-finite and not-yet-measured cells
keep the neutral missing colour.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

ASCENDING = 1
DESCENDING = -1
UNKNOWN_DIRECTION = 0


def sweep_direction(values) -> int:
    """Return the direction of the first change in acquisition order.

    ``values`` are one axis's finite coordinates in acquisition order. The
    first two distinct values decide; with fewer, the direction is unknown.
    """
    values = np.asarray(values)
    if not values.size:
        return UNKNOWN_DIRECTION
    changed = np.flatnonzero(values != values[0])
    if not changed.size:
        return UNKNOWN_DIRECTION
    return ASCENDING if values[changed[0]] > values[0] else DESCENDING


@dataclass(frozen=True, slots=True)
class AxisFrame:
    """Where the observed cells of one axis sit in the displayed axis."""

    length: int
    offset: int


def planned_axis_frame(observed: int, planned: int, direction: int) -> AxisFrame:
    """Frame ``observed`` cells (sorted by coordinate) in a planned extent.

    A complete axis fills its planned extent. An incomplete axis reserves
    the unmeasured cells at the end its sweep has not reached yet: after the
    data for an ascending sweep and before it for a descending one. When the
    direction is unknown, no future space is reserved and only the acquired
    extent is shown.
    """
    observed = max(1, int(observed))
    planned = max(observed, int(planned))
    if observed == planned:
        return AxisFrame(planned, 0)
    if direction == ASCENDING:
        return AxisFrame(planned, 0)
    if direction == DESCENDING:
        return AxisFrame(planned, planned - observed)
    return AxisFrame(observed, 0)
