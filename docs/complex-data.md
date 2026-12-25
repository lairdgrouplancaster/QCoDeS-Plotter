# Complex data

qPlot can plot complex numbers, such as S-parameters from a network analyser. A
ℂ badge marks these measurements in the main window. This needs qPlot 1.7 or
later.

## Choose what to plot

Open **Preferences → Plots**. There are two settings:

| Setting | Choices | Default |
| --- | --- | --- |
| **1D complex plots** | Im vs Re, magnitude, phase, Re, Im | Im vs Re |
| **Higher-dimensional complex plots** | Magnitude, phase, Re, Im | Magnitude |

**Im vs Re** plots the imaginary part against the real part, so a resonance
appears as a circle. To plot against frequency instead, choose one of the others.

These settings apply to every complex measurement, including thumbnails and
plots that are already open. [Frozen slices](3d-measurements.md#compare-a-slice-with-other-data)
do not change.

The coordinate readout always gives the complex value that was recorded, along
with its setpoint.

## Interpret the phase

- Phase is in degrees, between −180° and +180°. It is not unwrapped, so it can
  jump by 360° where nothing sudden has happened.
- Where the magnitude is exactly zero, the phase has no meaning and is shown as
  0°. Check the magnitude before trusting a phase, especially near a deep
  resonance.
- Avoid differentiating the phase across a jump.

## How averages are calculated

When several readings fall in one cell of a heatmap or slice, qPlot averages the
complex numbers first, then finds the magnitude or phase. Readings with different
phases can therefore cancel. Two readings of equal size at +179° and −179° give
a phase near 180°, as you would expect, not 0°.

## Export complex data

A [raw CSV export](exporting.md#export-raw-measurements-as-csv) keeps both the
real and imaginary parts. An export from a plot window contains whichever
quantity is plotted.
