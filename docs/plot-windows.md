# Working with plots

These controls work in every plot window. The pages on
[line plots](line-plots.md), [heatmaps](heatmaps.md) and
[3D measurements](3d-measurements.md) describe what is particular to each.

A plot window can open before its data has loaded. The status in the menu bar
(or the title bar on macOS) shows the progress.

## Move around

| To… | Do this |
| --- | --- |
| Zoom in or out | Turn the mouse wheel over the plot. |
| Zoom one axis | Turn the mouse wheel over that axis. |
| Pan | Drag with the middle button, or hold **Space** and drag. Add **Shift** to move in one direction only. |
| Show everything again | Press **Ctrl+0**, or right-click and choose **Autoscale axes**. |

On macOS, use **Cmd** wherever these pages say **Ctrl**, unless they say
otherwise.

## Select a region

Drag with the left button to draw a rectangle. Drag inside it to move it, or
drag its handles to resize it. Press **Esc** to clear it.

Right-click inside the rectangle to:

- zoom to it, or zoom only the X or Y axis;
- see **Selection statistics** for the data inside it;
- on a heatmap, **Fit colour range to selection**.

Selection statistics use the points or cells as they are displayed, after any
processing. On a heatmap [shown at reduced resolution](heatmaps.md#large-heatmaps),
they describe the averaged cells. If the plot contains several datasets, check
which one the report names.

For ordinary values the report gives the average, standard deviation, minimum
and maximum. For phase it gives the circular average. For example, +179° and
−179° average to 180°. If the directions cancel, the average is undefined.

## Read coordinates

The toolbar at the bottom shows the coordinates under the pointer. Values in
square brackets are positions in the data, counted from zero. Values in round
brackets are the measured quantities.

On a line plot, the readout snaps to the nearest measured point. Press **S** to
turn this off. Press **Ctrl+Shift+C** to copy the coordinates.

To change the number of digits, use **Preferences → Plots → Cursor precision**.

## Set the axes

Double-click an axis, or choose **View → Axis scales**. Choose the axis with the
**Bottom**, **Left**, **Top** and **Right** tabs.

- **Automatic** fits the axis to the data and follows it as it grows.
- **Manual** keeps the limits you set. Typing in a box selects it for you.
- **Set range from data** fits the data once, then leaves the limits alone.
- **Autoscale from visible data** fits one axis to the points within the limits
  of the other. It is useful after zooming in along X.
- **Log scale** uses a base-10 logarithmic axis. Zero and negative values are
  not shown. It is available on line plots only. If the logarithm would hide
  differences the plot needs to show, qPlot explains why it cannot draw the
  trace. Turn off **Log scale** to return to the linear view.
- **Reverse axis** changes the direction.

Your changes appear on the plot at once. Select **Keep changes** to accept them,
or **Cancel** to go back to how the plot was.

### Centre, span and the padlocks

You can set a range by its **Minimum** and **Maximum**, or by its **Centre** and
**Span** (its full width). The two values you edited last decide the range.

Click a padlock to hold a value while the others change. For example, to keep an
axis symmetric about zero, set **Centre** to `0` and lock it. In **Automatic**,
qPlot then fits the data with equal room on each side.

The button at the right of each box takes just that value from the data.

### Link the axes of two plots

Under **Link range to**, choose an axis of another plot. Zooming or panning
either plot then moves both. The link pauses if one axis becomes logarithmic or
is swapped between horizontal and vertical, and resumes when they match again.
Choose **None** to remove it.

## Change what is shown

Choose **View → Plot settings** to open the **Datasets** page. It lists
everything in the plot.

- **Add** or **Remove** datasets. You can also add one by dragging its thumbnail
  from the main window.
- Select a dataset to change its visibility, opacity, colour, line or markers,
  or the axes it uses.
- Drag the rows to change the drawing order. The top row is drawn in front.
- **Swap X/Y** exchanges the horizontal and vertical axes.

If you add data whose axes do not match, qPlot asks before adding it.

### Set defaults for new plots

**Preferences → Plots** sets the colour, width and style of new traces, the
colour map of new heatmaps, and how axes and text look. **Preferences** is in
the **Settings** menu on Windows and the **qPlot** menu on macOS.

The strip above each plot names the database, runs and quantities. It is
included in exported figures. To hide it everywhere, clear **Show database and
run details above plots**.

## Manage windows

Each plot has a number, shown in its title and in the **Window** menu. Use that
menu to bring a plot to the front.

- **Ctrl+W** closes the current plot. In the main window it quits qPlot.
- **Ctrl+Shift+W** closes all the plots.
- **Ctrl+Shift+M** brings the main window to the front, or sends it back.
- **Window → Resize plot canvas** sets the size of the plot area. It has presets
  for A4 pages and PowerPoint slides.
