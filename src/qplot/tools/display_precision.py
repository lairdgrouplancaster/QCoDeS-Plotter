"""Numerical display limits shared by plotted data and thumbnails."""

import math


def coarse_display_scale(low: float, high: float) -> bool:
    """One rounded step must be smaller than a 16-bit display interval.

    This leaves a margin over typical pixel and colour counts. It governs
    display only, independently of the units, sample count or data storage.
    """
    return high - low <= (1 << 16) * math.ulp(max(abs(low), abs(high)))
