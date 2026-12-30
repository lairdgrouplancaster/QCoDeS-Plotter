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
a phase near 180°.

When qPlot combines **displayed phases**, each direction has equal weight.
This applies to trace averages, selection means, slice regions, thumbnails
and pixels that cover several cells. Opposite directions can cancel exactly.
Without a resolvable direction the average is missing. This differs from
the zero-amplitude convention for the original complex reading.

The **Mean** option under line downsampling would average degrees directly.
For example, it would draw +179° and −179° at 0°. qPlot keeps the full
resolution of wrapped phase traces when you select **Mean**, including
traces produced by **Average**.

Subtracting a mean produces offsets. Differentiating produces slopes.
Their averages use ordinary arithmetic, even when an offset is in degrees.
qPlot does not wrap an offset of 198° back to −162°.

## Export complex data

A [raw CSV export](exporting.md#export-raw-measurements-as-csv) keeps both the
real and imaginary parts. An export from a plot window contains whichever
quantity is plotted.
