"""Direct physical references for timing-sensitive Fourier spectra."""

import math
from fractions import Fraction

import numpy as np
import pytest

from qplot.tools.native_transform_math import native_fourier_transform, native_spectrum
from qplot.tools.plot_csv import TransformedTrace


def _direct(samples, bins):
    # Reduce the phase as integer cycles before evaluating either function.
    indices = np.arange(len(samples))
    result = []
    for k in bins:
        angles = math.tau * ((k * indices) % len(indices)) / len(indices)
        result.append(math.hypot(np.sum(samples * np.cos(angles)),
                                 np.sum(samples * np.sin(angles))) / len(indices))
    return result


@pytest.mark.parametrize("ppm", [0, 999, 1000, 1001])
def test_correlated_clock_drift_recovers_physical_tone(ppm):
    n, k = 65536, 4002
    i = np.arange(n, dtype=np.int64)
    ticks = 1_000_000 * i + ppm * np.maximum(i - n // 2, 0)
    period = Fraction(int(ticks[-1]) * n, n - 1)
    samples = np.cos(math.tau * float(k / period) * ticks)
    # Independent integer bracketing and weights, including non-integral
    # uniform targets. All scaled ticks fit in int64.
    scaled = ticks * (n - 1)
    targets = i * ticks[-1]
    right = np.searchsorted(scaled, targets).clip(1)
    weight = (targets - scaled[right-1]) / (scaled[right] - scaled[right-1])
    reference = (1 - weight) * samples[right-1] + weight * samples[right]
    bins = [k - 2, k, k + 2]
    frequency, magnitude = native_fourier_transform(ticks, samples)
    np.testing.assert_allclose(frequency[bins], [float(b / period) for b in bins], rtol=4e-16)
    # Phase construction spans 4002 cycles, up to 3.64e-12 radians per ulp.
    np.testing.assert_allclose(magnitude[bins], _direct(reference, bins), rtol=0, atol=1e-11)
    assert np.argmax(magnitude) == k
    assert 0.49 < magnitude[k] < 0.501
    reverse = native_fourier_transform(ticks[::-1], samples[::-1])
    np.testing.assert_array_equal(reverse, (frequency, magnitude))


def test_individually_tiny_steps_still_accumulate_measurable_phase_error():
    # Every interval differs from the mean by less than the round-off
    # allowance for the entire sweep. The midpoint moves by nearly 1e-6
    # samples and a Nyquist component is highly sensitive to that shift.
    n = 65536
    index = np.arange(n)
    offsets = np.minimum(index, n - 1 - index) * 2.**-35
    t = index + offsets
    y = (-1.) ** index
    weights = offsets[1:] / np.diff(t)
    # Alternating signs give a projection of 1 - 2w per target on the
    # Nyquist basis vector. DC and Nyquist are not doubled.
    expected = 1. - 2. * math.fsum(weights) / n
    spectrum = native_spectrum(t, y)
    assert spectrum.resampled
    assert spectrum.magnitudes[-1] == pytest.approx(expected, abs=2e-15)


@pytest.mark.parametrize("subtract_mean", [False, True])
@pytest.mark.parametrize("origin", [0., 2.**48])
def test_resampled_impulse_on_large_offset_preserves_ac_and_residual_dc(origin, subtract_mean):
    n = 2048
    t = origin + np.arange(n)
    offset = 2.**48
    unit = math.ulp(offset)
    samples = np.full(n, offset)
    # The late reading brackets a uniform target with its predecessor.
    # Interpolation weights the five-unit impulse by 4/5. Its transform
    # therefore has magnitude four units / n at every non-DC bin.
    t[n // 2] += .25
    samples[n // 2] += 5 * unit
    expected = np.full(n // 2 + 1, 4 * unit / n)
    expected[0] = unit / n if subtract_mean else offset + 4 * unit / n
    t.flags.writeable = samples.flags.writeable = False
    for order in (1, -1):
        clock, signal = t[::order], samples[::order]
        spectrum = native_spectrum(clock, signal, subtract_mean=subtract_mean)
        assert spectrum.resampled
        np.testing.assert_array_equal(spectrum.magnitudes, expected)
        trace = TransformedTrace(clock, signal, ("Hz", "V"), fft=True, subtract_mean=subtract_mean)
        np.testing.assert_array_equal(trace.values(), (np.arange(len(expected)) / n, expected))


@pytest.mark.parametrize("x", [np.linspace(-1., 1., 10001), 1e16 + 2*np.arange(16)])
def test_uniform_grid_with_representational_noise_needs_no_interpolation(x):
    spectrum = native_spectrum(x, np.ones(len(x)))
    assert not spectrum.resampled
    assert spectrum.magnitudes[0] == 1.


@pytest.mark.parametrize("limit", [.5, 1.5])
def test_support_boundary_against_exact_sample_count(limit):
    for first in (np.nextafter(limit, 0.), limit, np.nextafter(limit, 2.)):
        x = np.array([0., first, 2., 3., 4.])
        # Move the following point too, to keep the second step well
        # supported as the first crosses the boundary.
        x[2] = (3 + first) / 2
        is_supported = Fraction(1, 2) < Fraction(first) < Fraction(3, 2)
        if is_supported:
            assert native_spectrum(x, np.ones(5)).resampled
        else:
            with pytest.raises(ValueError, match="gaps or clusters"):
                native_spectrum(x, np.ones(5))


@pytest.mark.parametrize("offset", [0, 2**63])
def test_small_timing_variations_in_multitone_chirp_use_physical_intervals(offset):
    n = 512
    i = np.arange(n)
    # Every other interior point arrives one tick late. A uniform target
    # lies one tick before it on a 4097-tick interval.
    late = (i % 2 == 1) & (i < n - 1)
    ticks = i * 4096 + late
    t = ticks / (n * 4096)
    signal = np.cos(math.tau * 19 * t) + .25 * np.sin(math.tau * (59 * t + 16 * t*t))
    expected = signal.copy()
    expected[late] = (4096 * signal[late] + signal[i[late] - 1]) / 4097
    bins = np.arange(n // 2 + 1)
    recorded = ticks.astype(np.uint64) + offset
    axis, result = native_fourier_transform(recorded, signal)
    np.testing.assert_array_equal(axis, bins / (4096 * n))
    np.testing.assert_allclose(result, _direct(expected, bins), rtol=0, atol=2e-15)


@pytest.mark.parametrize("x", [
    np.delete(np.arange(64.), 32),  # dropped sample
    [0., 1., 1.01, 2., 3.],  # clustered visits
    [0., 1., np.nan, 3.],
    [0., 1., 1., 3.],
])
def test_unsupported_fft_timestamps_refuse_transformed_csv(x):
    data = np.asarray(x)
    trace = TransformedTrace(data, np.ones_like(data), ("x", "y"), fft=True)
    with pytest.raises(ValueError, match="FFT requires"):
        trace.values()


@pytest.mark.parametrize("missing", [np.nan, np.inf, -np.inf])
def test_nonfinite_fft_signal_is_rejected(missing):
    with pytest.raises(ValueError, match="FFT requires finite"):
        native_fourier_transform(np.arange(4.), np.array([1., 2., missing, 4.]))


def test_large_drifting_sweep_checks_cancellation_before_the_fft(monkeypatch):
    ticks = np.arange(2**19, dtype=float)
    ticks[1::2] += 2.**-13
    values = np.cos(ticks)
    checks = 0

    def cancelled():
        nonlocal checks
        checks += 1
        return checks == 5

    def unexpected_transform(*args):
        pytest.fail("Cancellation during grid validation must stop the transform")

    monkeypatch.setattr(np.fft, "rfft", unexpected_transform)
    with pytest.raises(InterruptedError):
        native_fourier_transform(ticks, values, cancelled_callback=cancelled)
