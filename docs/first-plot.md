# Your first plot

This tutorial creates a small database of made-up measurements, then uses it to
open a line plot and a heatmap, take a cut and save a figure. To use your own
database instead, start at [step 2](#2-look-at-the-runs) after opening it with
**File → Load database**.

## 1. Create an example database

1. [Start qPlot](installation.md#start-qplot).
2. Choose **File → Test data → Generate test database**.
3. Leave **Source** set to **Bundled template** and **Template** set to
   `qplot_test_db_01_10mb.csv`.
4. Beside **Output database**, select **Browse** and choose a name for the new
   file, such as `example.db`.
5. Select **Generate database**. This takes a few seconds.
6. Select **Open database**.

## 2. Look at the runs

![The qPlot main window, with the run table above the details of the selected run](assets/qplot-main-window.png)

*The main window. This picture shows a smaller database than the one you have
just made.*

Each row of the table is one QCoDeS run, with the newest at the top. The small
pictures in the **Measurements** column are thumbnails, one for each measured
quantity. They appear gradually after you open a database.

Click a run. The tabs below the table show how it was measured. **Overview**
summarises the run, **Sweep parameters** lists what was swept, and **Preview**
shows larger pictures of the data.

## 3. Open a line plot

1. Select run 1.
2. Double-click its thumbnail. The plot opens in a new window.
3. Turn the mouse wheel to zoom in.
4. Hold the middle mouse button and drag to pan. If you do not have one, hold
   **Space** and drag with the left button.
5. Press **Ctrl+0** to see the whole trace again. On a Mac, use **Cmd+0**.

As you move the pointer, the toolbar at the bottom shows the coordinates of the
nearest point on the trace.

## 4. Open a heatmap and take a cut

1. In the main window, double-click the thumbnail of run 15, the newest run.
   It is a sweep of two parameters, so it opens as a heatmap.
2. Point at an interesting feature.
3. Press **H**. A new window shows a horizontal cut through that point, and a
   line on the heatmap marks where it was taken.
4. Drag the line up or down. The cut follows it.

## 5. Save a figure

1. Click the heatmap window, then choose **File → Export figure or plot data**.
2. On the **Figure** tab, choose a **Format**. **PNG image** suits slides, and
   **SVG** can be edited in a drawing program.
3. Select **Save as** and choose where to put the file.

To paste a plot into another program instead, choose **Edit → Copy plot image**.

## Next steps

- [Compare several traces in one plot](line-plots.md#put-several-traces-in-one-plot)
- [Set the axis limits and appearance](plot-windows.md)
- [Watch a running experiment](live-measurements.md)
- [Export measurements as CSV](exporting.md#export-raw-measurements-as-csv)
