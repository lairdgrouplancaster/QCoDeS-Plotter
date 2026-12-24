"""Independent rational oracles for finite selection summaries."""

from decimal import Decimal
from fractions import Fraction

import numpy as np
import pytest

from qplot.tools.sample_statistics import (
    exact_finite_mean,
    finite_mean,
    finite_standard_deviation,
    finite_sum_is_zero,
)
from tests.support.tools.sample_statistics_accuracy import (
    summary_oracle as summary_oracle,
)


@pytest.mark.parametrize("values", [
    pytest.param(np.arange(2**60, 2**60 + 4, dtype=np.int64), id="large-signed-integers"),
    pytest.param(np.arange(2**64 - 4, 2**64, dtype=np.uint64), id="large-unsigned-integers"),
    pytest.param(np.array([1e200, -1e200]), id="large-opposite-floats"),
    pytest.param(np.array([1e-200, -1e-200]), id="tiny-opposite-floats"),
    pytest.param(np.array([1e16, 1., -1e16]), id="cancellation-residual"),
    pytest.param(np.full(3, np.finfo(float).max), id="maximum-finite-floats"),
    pytest.param(np.array([1e308, -1e308, -1e308]), id="overflowing-differences"),
    pytest.param(np.array([1, 1.25], dtype=np.longdouble), id="numpy-longdouble"),
    pytest.param(np.array([Decimal('1e308'), Decimal('-1e308'), Decimal('-1e308')], dtype=object),
                 id="decimal-extremes"),
    pytest.param(np.array([Decimal(2**60), Decimal(2**60) + Decimal('.25')], dtype=object),
                 id="decimal-small-variation"),
])
def test_finite_summaries_match_exact_sample_oracle(values):
    original = values.copy()
    mean, deviation = summary_oracle(values)
    assert finite_mean(values) == mean
    assert finite_standard_deviation(values) == pytest.approx(deviation, rel=2e-15, abs=0)
    np.testing.assert_array_equal(values, original)


@pytest.mark.parametrize("dtype", [np.float16, np.float32, np.float64, np.longdouble])
def test_full_blocks_at_both_finite_limits_retain_one_subnormal(dtype):
    # Maximal significands all share an exponent. The opposing block has
    # to cancel the entire sum, including any bits beyond binary64's range.
    info = np.finfo(dtype)
    values = np.repeat(np.array([info.max, -info.max, info.smallest_subnormal], dtype=dtype),
                       [1024, 1024, 1])
    expected = Fraction(*info.smallest_subnormal.as_integer_ratio()) / len(values)
    for ordered in (values, values[::-1]):
        assert exact_finite_mean(ordered) == expected
        assert finite_mean(ordered) == float(expected)
        assert not finite_sum_is_zero(ordered)
    assert finite_sum_is_zero(values[:-1])


def test_strided_trace_across_binary64_exponents_matches_rational_sum():
    powers = np.arange(-1074, 1024)
    values = np.ldexp(np.where(powers % 2, -.75, 1.), powers)
    source = np.column_stack((values, -values)).astype(">f8")
    source.flags.writeable = False
    expected = sum(Fraction(float(x)) for x in values) / len(values)
    assert exact_finite_mean(source[:, 0]) == expected
    assert exact_finite_mean(source[::-1, 1]) == -expected


@pytest.mark.parametrize("mean", [finite_mean, exact_finite_mean])
def test_group_mean_cancels_during_large_group(mean):
    checks = 0

    def cancel():
        nonlocal checks
        checks += 1
        if checks == 2:
            raise InterruptedError('cancelled')

    with pytest.raises(InterruptedError):
        mean(np.ones(8192), check_cancelled=cancel)
