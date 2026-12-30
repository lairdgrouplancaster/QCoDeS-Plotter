# Processing data

qPlot can apply simple calculations to a plot. They change only what is plotted,
never the database.

There are two sets of controls:

- the **Data operations** panel, available for every kind of plot;
- **Transforms**, for line plots and cuts only, which include the Fourier
  transform.

If you use both, the panel's operations are applied first.

## The Data operations panel

1. Press **Ctrl+Alt+O** (**Cmd+Option+O** on macOS), or choose **View → Panels
   and toolbars → Data operations**.
2. Tick the operations you want, and enter a value if there is a box for one.
3. If you have chosen more than one, drag them into the order you want. The
   order can change the result.
4. Select **Apply/Refresh**.

Edits stay in the panel until you select **Apply/Refresh**. New data and other
refreshes use the last settings you successfully applied, even if an edit is
incomplete. A failed or cancelled calculation leaves the previous settings in
effect. To retry an edit, select **Apply/Refresh** again. To remove all
operations, select **Clear**, then **Apply/Refresh**.

While a calculation is running, the plot and its CSV still use the previous
result. You can move to another slice in the same plane. qPlot carries the
submitted calculation to the new slice and keeps any later edits in the panel
separate. If a change would apply the calculation to a different quantity,
qPlot explains why it cannot proceed.

If a change of axes or slice would invalidate a physical limit, the figure
and CSV keep the last accepted result. Check the limit and select
**Apply/Refresh** to try the new selection. A cut marker disappears if its
accepted position is outside the displayed plane.

The plot title lists the operations on the primary measurement. The source
annotation identifies the processing of each visible measurement, including
overlays. Descriptive plot CSV headings include the applied operations and,
for combined cuts, each cut's fixed coordinates. When a plot includes runs
from different databases, the headings include their paths. Slice exports
use separate columns for processing and, for complex readings, the component.
A frozen slice records operations before and after freezing in the orientation
of the exported grid.

A limit belongs to the physical quantity you applied it to. If you change a
complex component or change the physical axis of a derivative before a limit,
the plot keeps the previous result. This includes a component used as the
denominator of a derivative on a swapped line or cut. A limit on the setpoint
alone still applies if only the measured signal changes. Review affected
limits in the new units, then select **Apply/Refresh** to calculate the new
result.

### All plots

| Operation | Effect |
| --- | --- |
| **Limit Maximum** | Replaces values above the limit with the limit. |
| **Limit Minimum** | Replaces values below the limit with the limit. |

### Line plots

| Operation | Effect |
| --- | --- |
| **dy/dx** | Differentiates the trace. |

Before swapping axes on a line plot, remove any applied minimum or maximum
limits and select **Apply/Refresh**. Otherwise a limit could clip a different
quantity. Volume cuts and profiles from frozen slices keep the same input
quantity when you swap their display axes.

### Heatmaps

On an ordinary heatmap, **Swap X/Y** recalculates operations in screen
coordinates. For example, **Subtract Row Mean** now acts along the new
horizontal axis. A live 3D slice and its frozen 2D snapshot keep each
operation bound to its original physical axis when you swap the display.

| Operation | Effect |
| --- | --- |
| **Subtract Row Mean** | Subtracts from each row its own mean. This removes an offset that changes from one horizontal line to the next. |
| **Subtract Column Mean** | Does the same for each column. |
| **dz/dx** | Differentiates along the horizontal axis. |
| **dz/dy** | Differentiates along the vertical axis. |
| **Fill Below** | Fills short gaps in each column by repeating the last value before the gap, counting from the lowest vertical coordinate. |
| **Fill Right** | Does the same along each row, counting from the lowest horizontal coordinate. |

On phase, **Subtract Row Mean** and **Subtract Column Mean** subtract the
arithmetic mean of the displayed angles in degrees. They do not unwrap the
phase or use the circular average from **Selection statistics**. For example,
the mean of +179°, +179°, +179° and −179° is 89.5°. The last value after
subtraction is −268.5°.

The number beside a **Fill** operation is the longest gap to fill, in cells. A
longer gap is left completely empty, and so is one at the edge of the data.

!!! warning
    Filled cells are not measurements. They look the same as real data in the
    plot and in anything you export from it.

### Cuts from a heatmap

| Operation | Effect |
| --- | --- |
| **Subtract Cut Mean** | Subtracts the mean of the cut from every point in it. |
| **Subtract Fixed Mean** | Subtracts, at each point, the mean over all parallel cuts. |
| **Differentiate Cut** | Differentiates along the cut. |
| **Differentiate Fixed** | Differentiates across the cut, using the neighbouring rows or columns. |

### How derivatives are calculated

The panel's derivatives have one value for each point. Inside the data, the
slope comes from the points on both sides, allowing for uneven spacing. At each
end, it comes from the last two points. If a reading is missing, the derivative
is missing there and at the points beside it.

The units change to match. For example, current in nA against voltage in V
becomes nA/V.

## Transforms

Right-click a line plot or cut and open **Plot options → Transforms**. These act
on every trace in the window.

| Transform | Effect |
| --- | --- |
| **Power Spectrum (FFT)** | Shows the Fourier transform. Despite the name, this is a magnitude, not a power. [See below](#fourier-transform). |
| **dy/dx** | Plots the slope between each pair of neighbouring points. |
| **Y vs. Y'** | Plots the slope against the value of the trace. |
| **Subtract Mean** | Subtracts the mean of the available readings in each trace. Missing points stay missing. |
| **Log X**, **Log Y** | Uses logarithmic axes. |

Turning on the FFT turns off **dy/dx**, and the other way round.

### The two kinds of dy/dx

The transform and the panel do not give the same numbers. The transform uses
each pair of neighbouring points, so the result has one point fewer, and each
slope is plotted at the *first* point of its pair. This shifts features by half
a step to the left. Use the operation in the **Data operations** panel when
positions matter.

### Fourier transform

The horizontal axis is in cycles per unit of the original axis: Hz for a sweep
in seconds, or 1/V for a sweep in volts. The vertical axis is the size of the
Fourier coefficient divided by the number of points. A cosine of amplitude 1 V
therefore gives a peak of 0.5 V when its frequency falls exactly on a point of
the spectrum. qPlot does not apply a window.

The points should be evenly spaced. If they are slightly uneven, qPlot
interpolates them onto an even grid, and the axis label says that the data was
**resampled**. This can weaken real peaks and create false ones, especially at
high frequencies. If the spacing varies too much, or readings are missing, qPlot
refuses and explains why.

The FFT always uses the whole trace, not just the part you have zoomed in to.
Very small components can disappear through rounding when the same trace
contains much larger values. Subtracting the mean can also lose these
components. The transformed CSV uses the same calculation as the plot.

## Check what you are exporting

A plot export can include this processing. See
[Export the data in a plot](exporting.md#export-the-data-in-a-plot). For
unprocessed values, [export the raw data](exporting.md#export-raw-measurements-as-csv)
from the main window.
