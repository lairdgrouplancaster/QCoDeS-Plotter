# Heatmaps and cuts

A quantity measured against two swept parameters opens as a heatmap. The
parameter swept fastest (the inner loop) is normally horizontal. To exchange the
axes, choose **View → Plot settings** and select **Swap X/Y**.

![A heatmap with its colour scale](assets/qplot-heatmap.png)

Each cell shows the average of the readings taken at that position. Cells with
no valid reading are left empty: qPlot never fills gaps unless you
[ask it to](data-operations.md#heatmaps).

## Adjust the colours

The quickest way is to drag on the colour bar beside the plot:

- Drag a handle to change one limit.
- Drag between the handles to move both.
- Drag outside them to widen or narrow the range.

Press **C** to return to the full range of the data. To fit the colours to one
part of the plot, [select a region](plot-windows.md#select-a-region), right-click
inside it and choose **Fit colour range to selection**.

For exact limits, double-click the colour bar or choose **View → Colour scale**.

![The colour scale settings](assets/qplot-color-scale-dialog.png)

The range boxes and padlocks work
[in the same way as those for the axes](plot-windows.md#set-the-axes). There are
two more options:

- **Visible area only** uses the part of the heatmap you have zoomed in to.
- **Central percentage** ignores the extremes. For example, 98% leaves out the
  lowest 1% and highest 1% of values, which helps when a few points are much
  larger than the rest.

**Choose colour map** changes the colours. To centre a diverging colour map on
zero, set **Centre** to `0` and lock it.

## Take a cut

A cut shows one row or column of the heatmap as a line plot.

1. Point at the position you want.
2. Press **H** for a horizontal cut or **V** for a vertical one. You can also
   right-click and choose from the menu.

A line on the heatmap marks the cut. Drag it to move the cut, or use the slider
in the cut window. You can open as many cuts as you like.

| To… | Do this |
| --- | --- |
| Move a cut by one cell | Click its line, then press an arrow key. |
| Choose the next cut | Press **Ctrl+Tab**. |
| Move all parallel cuts together | Hold **Shift** and drag one of them. |
| Close a cut | Double-click its line, or close its window. |
| Close every cut | Hold **Shift** and double-click a line. |
| Compare cuts in one plot | [Add them to a line plot](line-plots.md#put-several-traces-in-one-plot). |

A live cut reloads its own data. **Excludes heatmap operations** in the title
means that operations such as subtracting a row mean or filling gaps in the
parent heatmap do not carry over. You can apply [operations](data-operations.md)
to the cut itself. Its CSV records this distinction and the fixed coordinate.

The title also tells you when the loaded grid affects the cut.

- **Zoomed** covers only the region loaded when you opened the cut.
- **Binned** means at least one cell averages readings from different positions.
- **Spatial bins** means the grid uses bin centres. Each occupied cell can still
  have measurements from just one position.
- **Repeated readings averaged** identifies averages of several readings at a
  single position. These preserve the measured position on an exact grid.
- **Inferred groups** identifies setpoints estimated from the recorded
  coordinates and planned shape.
- **Sampled** means some readings have been left out.

To see the individual readings, zoom in on the heatmap, wait for it to reload
and open a new cut.

## Overlay several heatmaps

Drag a heatmap thumbnail onto an open heatmap. The new layer is partly
transparent. Both should show the same kind of quantity, swept over the same two
parameters in the same units. If they do not match, qPlot warns you first and
does not convert any units. They do not need to cover the same range.

All layers share one colour scale. The cursor readout, selection statistics and
cuts always refer to the heatmap that was in the window first, even if you hide
it.

## Large heatmaps

qPlot shows a large heatmap at reduced resolution, so that it stays responsive.
A warning button then appears in the window. Select it to see how the picture
was made. The button also explains repeated readings and inferred groups.
When neighbouring positions share a cell, the average can hide detail.

- Narrow features can be fainter or missing.
- A small gap can be hidden by the readings around it.
- Cuts, statistics and plot exports use the averaged cells.

**Zoom in to see more detail.** qPlot reloads the visible region at a higher
resolution. To work with every reading, [export the raw
data](exporting.md#export-raw-measurements-as-csv).

If the colour scale would hide significant differences, qPlot can retain
the grid without drawing it. For example, consecutive large counts may have
the same colour even over a narrow range. **Ctrl+0** restores the full
extent before you export the plot grid. To apply an operation such as
**Subtract Row Mean**, you may need to increase the **Full-resolution
heatmap limit** first. If the coordinates themselves cannot be displayed,
use the main window to export the raw measurements.

A very large scan can take tens of seconds to appear, even after the measurement
has finished. It takes longest where positive and negative readings nearly
cancel, because qPlot may have to read the data twice to average them accurately.

### Show more detail at once

Two settings in **Preferences → Performance** control this. Raising either makes
qPlot slower and uses more memory.

| Setting | Default | Meaning |
| --- | ---: | --- |
| **Full-resolution heatmap limit** | 2,000,000 | Above this count qPlot can read the data in batches and reduce the grid for display. |
| **Maximum heatmap grid cells** | 250,000 | The maximum size of a reduced grid, such as 500 × 500. |

### How averaged cells are placed

Each reduced axis is divided into equal bins. The bins extend half a step beyond
the first and last positions, and each one is drawn, exported and cut at its
centre. A reading on the boundary between two bins belongs to the higher one.

## Setpoints that vary slightly

Some instruments record the value they read back, which differs a little each
time they return to a setpoint. A 100 × 100 scan can then have thousands of
distinct coordinates and look like thin stripes.

If the run was registered in QCoDeS with a planned shape, qPlot tries to group
these values into rows and columns. The status and resolution report say
when qPlot has inferred groups. Each group is placed at the average of its
distinct coordinates. If two readings would land in the same cell, qPlot
keeps the recorded coordinates.

The planned shape limits the number of groups. It cannot identify the
intended setpoint values. On short or interrupted scans, scattered readings
at one setpoint can look like separate groups. A deliberate change of setpoint
between sweeps can also look like scatter. If you are unsure, compare with
the raw data.

### Outward and return sweeps

Generating the two sweeps separately with `linspace` can change the last
digit of a coordinate. When qPlot cannot draw a cell boundary between two
distinct values, it cannot tell whether you meant to revisit a point. It
refuses that grid. The raw readings are still available. For a future sweep
that is meant to revisit exactly the same positions, use the original
setpoints in reverse order, for example `outward[::-1]`.
