# Line plots

A quantity measured against one swept parameter opens as a line plot.

![A line plot in qPlot](assets/qplot-line-plot.png)

qPlot joins neighbouring points with straight lines. A missing reading leaves a
gap. To see where the measured points are, turn on **Markers** in
**View → Plot settings**.

## Put several traces in one plot

Drag a thumbnail from the main window onto an open line plot. To add several at
once, [select them first](browsing-runs.md#work-with-several-runs-or-measurements)
and drag any one of them.

You can also choose **View → Plot settings**, pick a measurement from the list
and select **Add**. This list also offers [cuts](heatmaps.md#take-a-cut) that are
open in other windows.

Each trace keeps its source window's [Data operations](data-operations.md).
Changing the panel in the combined plot affects its original measurement.
To compare like with like, apply the same operations in each source window
before you close it.

### Use a second axis

To compare quantities with different units, put one on the other side of the
plot:

1. Choose **View → Plot settings**.
2. Select the trace.
3. Under **Trace axes**, set **Vertical** to **Right**.

Scrolling over the middle of the plot zooms both axes. Scrolling over an axis at
the side zooms only that one.

!!! warning
    qPlot does not convert units. If traces in different units share an axis,
    the axis label lists all the units, but the numbers are plotted as recorded.

You can also add a heatmap to a line plot, or a trace to a heatmap.

## Average several traces

To draw the mean of the visible traces:

1. Right-click the plot and open **Plot options → Average**.
2. Turn on averaging.

Every visible trace has equal weight. To leave a trace out, hide it in **Plot
settings**. The strip above the plot says how many traces were used.

The traces must have been measured at **exactly the same X values**. qPlot can
line up a sweep with one taken in the opposite direction, but it does not
interpolate. If the values do not match, the control reads **Average
unavailable**.

- Where any trace has no reading, the average has a gap.
- Each trace is averaged after its own processing.
  The average of several FFTs is therefore not the FFT of the average.
- Only average repeats of the same quantity. qPlot checks the units, but cannot
  tell whether two signals mean the same thing.
- The average is not included in CSV exports, which contain the separate traces.

## Reduce the number of points drawn

Under **Plot options** → **Downsample**, **Peak** keeps each group's
minimum and maximum at their recorded positions. **Mean** shows the group
average at its middle sample. On a logarithmic Y axis this gives the geometric
mean. Both include the final group even when it is shorter than the others.
**Subsample** takes the first point in each group and can miss a peak.

Wrapped phase and traces with gaps stay at full resolution. Snapping and
CSV export still use the full samples. **Max Traces** temporarily limits how
many traces marked visible in **Plot settings** are drawn. The last traces
added take priority. If you remove the primary dataset, the plot is rebuilt
and the order can change. Clear the limit to return to your selection.

## Process a trace

You can differentiate a trace, subtract its mean, limit its values or show its
Fourier transform. See [Processing data](data-operations.md).
