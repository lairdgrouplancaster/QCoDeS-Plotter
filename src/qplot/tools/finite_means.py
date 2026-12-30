"""Bounded finite bin means with a rare exact fallback for risky sums."""

from decimal import Decimal
from fractions import Fraction

import numpy as np

from .plot_tools import _fraction_as_extended_float
from .sample_statistics import exact_cell_value, sample_fraction

COUNTER_FLOAT_LIMIT = 2**53


def counter_quotient_needs_decimal(total, count):
    """Select exact integer totals that need protection through decimal CSV.

    The odd part of the count must divide the total for an exact binary
    result. Even then, a dyadic mean with denominator at most 2**k can
    need k decimal places. When the float spacing reaches that last place,
    shortest round-trip text can name a different count (e.g. .2 for .25).
    """
    power = count & -count
    nonbinary = total % (count // power) != 0
    if np.isscalar(power) and power < 4:
        return nonbinary  # Safe totals give exact whole or half counts here.
    places = np.frexp(power)[1] - 1
    spacing = np.spacing(np.abs(total / count))
    return nonbinary | ((total % count != 0) & (spacing >= np.power(0.1, places)))


def plot_cell_value(mean: Fraction | int | float, *, integer: bool) -> int | float | Decimal:
    """Keep integer contributions exact through division and decimal CSV output.

    A binary64 mean remains suitable for floating measurements. A counter
    outside the consecutive-integer range needs integer CSV text even when
    that particular integer happens to be representable as a float.
    """
    if isinstance(mean, (int, float)):
        return mean if abs(mean) >= COUNTER_FLOAT_LIMIT else float(mean)
    if integer and (
        abs(mean) >= COUNTER_FLOAT_LIMIT or mean != float(mean)
        or (mean.denominator != 1 and mean != Decimal(repr(float(mean))))
    ):
        return exact_cell_value(mean)
    return float(mean)


def finish_cell_means(sums, counts, constants, totals, promoted, integers, check_cancelled):
    """Finalise bounded cells without narrowing exact counters or changing constants."""
    grid = np.full_like(sums, np.nan)
    np.divide(sums, counts, out=grid, where=counts > 0)
    # Replaying risky cells below supersedes this shortcut. Distinct large
    # integers can also have identical floating point extrema.
    np.copyto(grid, constants, where=~np.isnan(constants))
    check_cancelled()
    # The integer total in an ordinary bin is already exact. It need not
    # be replayed, but division can still lose a fractional counter step.
    selected = np.flatnonzero(integers & ~promoted & (counts > 1))
    if selected.size:
        selected = selected[counter_quotient_needs_decimal(sums.ravel()[selected], counts.ravel()[selected])]
    if selected.size:
        grid = grid.astype(object)
        for index, target in enumerate(selected):
            if index % 1024 == 0:
                check_cancelled()
            grid.flat[target] = exact_cell_value(Fraction(int(sums.flat[target]), int(counts.flat[target])))
    for index, (key, total) in enumerate(totals.items()):
        if index % 1024 == 0:
            check_cancelled()
        mean = total / int(counts[key])
        if grid.dtype.kind == "f" and grid.dtype.itemsize > 8:
            grid[key] = _fraction_as_extended_float(mean, grid.dtype)
            continue
        value = plot_cell_value(mean, integer=bool(integers[key]))
        if not isinstance(value, float) and grid.dtype.kind != "O":
            grid = grid.astype(object)
        grid[key] = value
    check_cancelled()
    return grid


def _two_sum(a, b):
    """Return the rounded sum and the exact rounding error for finite sums."""
    total = a + b
    added = total - a
    return total, (a - (total - added)) + (b - added)


class FiniteBinMeans:
    """Keep a count and compensated sum per bin, never the original sample history."""

    def __init__(self, shape, check_cancelled=lambda: None, *, dtype=float, scalar_numeric=False):
        self._scalar_numeric = scalar_numeric
        self.sums = np.zeros(shape, dtype=dtype)
        self._errors = np.zeros_like(self.sums)
        # The rounded sum divided by its count can differ from a constant
        # input. Retain its value until the first differing observation.
        self._constant = np.full(self.sums.size, np.nan, dtype=dtype)
        self.counts = np.zeros(shape, dtype=np.int64)
        self.exact = {}
        # Flat membership makes a record's work independent of the number of
        # other bins already promoted, both on the first pass and on replay.
        self._promoted = np.zeros(self.sums.size, dtype=bool)
        self.check_cancelled = check_cancelled
        self._largest = 0.
        self._samples = 0
        self._positive = np.zeros(shape, dtype=bool)
        self._negative = np.zeros(shape, dtype=bool)
        self._integer = np.zeros(shape, dtype=bool)
        self._fractional = np.zeros(shape, dtype=bool)
        self._absolute_sums = np.zeros_like(self.sums)

    def add(self, indices, values):
        self.check_cancelled()
        original = np.asarray(values).ravel()
        values = original.astype(self.sums.dtype, copy=False)
        if not values.size:
            return
        targets = np.ravel_multi_index(indices, self.sums.shape)
        np.logical_or.at(self._positive.ravel(), targets, values > 0)
        np.logical_or.at(self._negative.ravel(), targets, values < 0)
        # Gather after updating every observation in this chunk. Repeated
        # targets must agree even if the last sample first exposes the risk.
        risky = self._positive.ravel()[targets] & self._negative.ravel()[targets]
        # Original object cells may retain clipped decimal bounds or mixed
        # integer records. Large integer cells also need exact replay even
        # when all samples have the same sign: conversion or summation can
        # round before their mean is formed.
        if original.dtype.kind == "O":
            risky[:] = True
        elif original.dtype.kind in "biu":
            self._integer.ravel()[targets] = True
        elif original.dtype.kind == "f":
            fractional = values != np.trunc(values)
            np.logical_or.at(self._fractional.ravel(), targets, fractional)
            if self._scalar_numeric:
                # QCoDeS NUMERIC records can reach the dense cache as floats.
                # Their whole samples may be counts even below 2**53.
                # Values outside SQLite's signed integer domain can only be
                # REAL, even when their binary spacing exceeds one.
                lowest = np.iinfo(np.int64).min
                possible_counts = ~fractional & (values >= lowest) & (values < -lowest)
                np.logical_or.at(self._integer.ravel(), targets, possible_counts)
        # Several individually exact integers can have an inexact total.
        # Retain the accumulated absolute bound and integer presence across
        # chunks, including a later floating record in the same bin.
        with np.errstate(over="ignore", invalid="ignore"):
            np.add.at(self._absolute_sums.ravel(), targets, np.abs(values))
        # Mixed fractional records can round a partial sum below 2**53 too:
        # integer 2**51 followed by two floats 2**51 + .5 loses their residual.
        # Remember both kinds across chunks, independently for each bin. Pure
        # integers and integral float records retain their vectorized path.
        risky |= self._integer.ravel()[targets] & (
            (self._absolute_sums.ravel()[targets] >= COUNTER_FLOAT_LIMIT)
            | self._fractional.ravel()[targets]
        )
        self._largest = max(self._largest, np.max(np.abs(values)))
        self._samples += values.size
        # Leave headroom for rounded additions at the finite sum boundary.
        # This conservative global bound makes the normal path vectorized.
        # It changes only whether we retain sums for recovery, never scaling
        # the values in other bins (which could erase small measurements).
        safe_sample = (np.finfo(self.sums.dtype).max / 2) / self._samples
        sums = self.sums.ravel()
        if self._largest > safe_sample:
            risky |= (np.abs(sums[targets]) > safe_sample) | (np.abs(values) > safe_sample)
        # Promote each new target once, before adding any of this chunk.
        # A single large sample can promote all its repetitions in the chunk.
        new = np.unique(targets[risky & ~self._promoted[targets]])
        for index, target in enumerate(new):
            if index % 1024 == 0:
                self.check_cancelled()
            self.exact[int(target)] = (
                sample_fraction(sums[target]) if sums.dtype.itemsize > 8 else Fraction(float(sums[target]))
            )
        self._promoted[new] = True
        sums[new] = 0.
        first = self.counts.ravel()[targets] == 0
        self._constant[targets[first]] = values[first]
        # Multiple writes to a fresh target are safe: if the values differ
        # at least one comparison will clear the candidate for the whole bin.
        self._constant[targets[self._constant[targets] != values]] = np.nan
        np.add.at(self.counts.ravel(), targets, 1)
        if self.exact:
            ordinary = ~self._promoted[targets]
            self._add_ordinary(targets[ordinary], values[ordinary])
            self._add_exact(targets, original)
        else:
            self._add_ordinary(targets, values)
        self.check_cancelled()

    def _add_ordinary(self, targets, values):
        """Compensate repeated additions without retaining previous records."""
        if not targets.size:
            return
        sums = self.sums.ravel()
        errors = self._errors.ravel()
        # Merge adjacent pairs within each cell. Each pass halves long runs,
        # so even a chunk concentrated in one cell needs no per-sample loop.
        if np.any(targets[1:] < targets[:-1]):
            order = np.argsort(targets, kind="stable")
            targets, values = targets[order], values[order]
        while np.any(targets[1:] == targets[:-1]):
            self.check_cancelled()
            positions = np.arange(targets.size)
            starts = np.r_[True, targets[1:] != targets[:-1]]
            offsets = positions - np.maximum.accumulate(np.where(starts, positions, 0))
            keep = (offsets & 1) == 0
            right = positions[~keep]
            left = right - 1
            totals, residuals = _two_sum(values[left], values[right])
            np.add.at(errors, targets[left], residuals)
            # Never mutate a caller's samples, even when already ordered.
            reduced = values[keep]
            # One right-hand element has been removed per preceding pair.
            reduced[left - np.arange(left.size)] = totals
            targets, values = targets[keep], reduced
        totals, residuals = _two_sum(sums[targets], values)
        sums[targets] = totals
        errors[targets] += residuals

    def _add_exact(self, targets, values):
        selected = np.flatnonzero(self._promoted[targets])
        for index, position in enumerate(selected):
            if index % 1024 == 0:
                self.check_cancelled()
            value = values[position]
            if isinstance(value, np.generic):
                value = value.item()
            target = int(targets[position])
            if isinstance(value, (int, Decimal)):
                self._integer.ravel()[target] = True
            self.exact[target] += sample_fraction(value)

    def begin_exact_replay(self):
        """Discard rounded history for promoted bins, retaining their counts."""
        self.check_cancelled()
        for index, target in enumerate(self.exact):
            if index % 1024 == 0:
                self.check_cancelled()
            self.exact[target] = Fraction()
        return bool(self.exact)

    def replay(self, indices, values):
        """Revisit original samples once; only promoted totals are changed."""
        self.check_cancelled()
        targets = np.ravel_multi_index(indices, self.sums.shape)
        # Retain original integer/object values instead of converting these
        # selected samples through the ordinary display-sum float dtype.
        self._add_exact(targets, np.asarray(values).ravel())
        self.check_cancelled()

    def means(self):
        self.check_cancelled()
        return finish_cell_means(
            (self.sums + self._errors).ravel(), self.counts.ravel(), self._constant, self.exact,
            self._promoted, self._integer.ravel(), self.check_cancelled,
        ).reshape(self.sums.shape)
