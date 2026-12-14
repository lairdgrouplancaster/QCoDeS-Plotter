"""Bounded finite bin means with a rare exact fallback for risky sums."""

from fractions import Fraction

import numpy as np

from .plot_tools import _fraction_as_extended_float
from .sample_statistics import sample_fraction


class FiniteBinMeans:
    """Keep only one count/sum per bin, never the original sample history."""

    def __init__(self, shape, check_cancelled=lambda: None, *, dtype=float):
        self.sums = np.zeros(shape, dtype=dtype)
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
            np.logical_or.at(self._fractional.ravel(), targets, values != np.trunc(values))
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
            (self._absolute_sums.ravel()[targets] >= 2**53)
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
        np.add.at(self.counts.ravel(), targets, 1)
        if self.exact:
            ordinary = ~self._promoted[targets]
            np.add.at(sums, targets[ordinary], values[ordinary])
            self._add_exact(targets, original)
        else:
            np.add.at(sums, targets, values)
        self.check_cancelled()

    def _add_exact(self, targets, values):
        selected = np.flatnonzero(self._promoted[targets])
        for index, position in enumerate(selected):
            if index % 1024 == 0:
                self.check_cancelled()
            value = values[position]
            if isinstance(value, np.generic):
                value = value.item()
            self.exact[int(targets[position])] += sample_fraction(value)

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
        result = np.full_like(self.sums, np.nan)
        np.divide(self.sums, self.counts, out=result, where=self.counts > 0)
        for index, (target, total) in enumerate(self.exact.items()):
            if index % 1024 == 0:
                self.check_cancelled()
            mean = total / int(self.counts.ravel()[target])
            result.ravel()[target] = (
                _fraction_as_extended_float(mean, result.dtype) if result.dtype.itemsize > 8 else float(mean)
            )
        self.check_cancelled()
        return result
