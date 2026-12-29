# 3D measurements

A quantity measured against three swept parameters opens as a heatmap of one
slice. You choose which two parameters are plotted, and step through the third,
which qPlot calls the **depth**. This needs qPlot 1.7 or later.

To open one, double-click its **3D** tile in the main window. qPlot reads the
whole measurement first, so a large one can take a while.

## Choose a slice

Use the controls above the plot:

- **X** and **Y** choose the plotted parameters. The remaining one is the depth.
- **Slice** is the number of the slice, counted from zero.
- The box below it is the depth in its own units. If you type a value, qPlot
  goes to the nearest one that was measured.
- The slider moves through all the slices in order of depth.
- **Follow latest** always shows the slice measured most recently. Moving to
  another slice turns it off.

You can also use the keyboard: **Page Up** and **Page Down** move by one slice,
and **Home** and **End** go to the first and last.

Your zoom and any selected region stay in place as you change slice. If a slice
is incomplete, qPlot shows how many cells are missing.

## Set the colours

The **Colour** list decides how the limits are chosen:

- **Whole volume** uses the same colours for every slice, so you can compare
  them. The limits are provisional until qPlot has read all the slices.
- **Current slice** adjusts the colours to each slice.
- **Manual** keeps the limits you set.

Otherwise the colour scale works [as it does for heatmaps](heatmaps.md#adjust-the-colours).

## Take cuts

Point at a position and press:

- **H** or **V** for a cut within the slice;
- **D** for a cut along the depth.

Cuts within the slice follow you from slice to slice. To keep one where it is,
select **Pin to this slice** in its window. In a depth cut, drag the marker to
choose the slice shown in the main plot.

Cuts use the slice after any [processing](#process-each-slice). Select **Raw
data** in the cut window to use the measured values.

### Average a region against depth

1. [Draw a rectangle](plot-windows.md#select-a-region) on the slice.
2. Right-click inside it and choose **Mean within selection versus depth**.

qPlot averages the same region of every slice. If data is missing, the averages
can come from different numbers of cells. Select **Coverage** in the new window
to check.

For phase data, each displayed angle has equal weight. A pair at +179° and
−179° averages to 180° (equivalently −180°). Opposite directions with no net
direction leave a gap. A derivative of phase is a slope, so qPlot takes the
ordinary mean of the slopes.

## Process each slice

Press **Ctrl+Alt+O** (**Cmd+Option+O** on macOS) to open **Slice operations**.
These are the same as [the operations for heatmaps](data-operations.md#heatmaps),
and qPlot applies them to each complete slice separately.

## Compare a slice with other data

Right-click and choose **Freeze slice as 2D plot**. This makes an ordinary
heatmap that no longer changes, even if the measurement is still running.

You can add traces and heatmaps to a 3D plot, but only one 3D measurement can be
in each window.

## Limits

- qPlot does not average large slices as it does large heatmaps. A slice with
  more points than the **Full-resolution heatmap limit** in **Preferences →
  Performance** gives an error instead.
- Readings repeated at exactly the same three coordinates are averaged.
- Missing cells stay empty.
