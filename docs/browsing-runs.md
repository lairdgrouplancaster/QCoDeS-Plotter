# Browsing runs

The main window lists the runs in the database. Select a run to see its details
below the table.

![The main window with run 2 selected](assets/qplot-main-window.png)

## The run table

| Column | Meaning |
| --- | --- |
| **Run** | The QCoDeS run ID. |
| **Measurements** | A thumbnail for each measured quantity. Hover over one to see its name and what was swept. |
| **Setpoints** | The number of points, and the shape of the grid if there is one. |
| **Started**, **Status**, **Duration** | When the run started, whether it has finished, and how long it took. |
| **Size** | An estimate of the space the run takes up. |

Click a heading to sort by that column. Right-click a heading and open
**Columns** to show more, including the experiment, sample, run name and GUID.
qPlot remembers your choice of columns and their widths.

### What the entries mean

- **Pending** or **Loading** means qPlot is still checking the run. Large runs
  can take several minutes. Select a run to have it checked sooner.
- **Unknown** means qPlot could not work out a reliable number. You can still
  plot the run.
- **planned** means the number comes from the plan made at the start of the run.
  The run may have stopped before measuring every point.
- If a run has quantities with different grids, the table shows the largest. The
  number of steps along each axis is under **Sweep parameters**.

A running measurement with no reliable total shows **Running (unknown)**.
The number of setpoints seen so far still appears in the table. On refresh
qPlot checks the GUID of the last listed run. If QCoDeS removed it or reused
its number, qPlot reloads the table.

### Thumbnails

Use thumbnails to recognise a run, not to judge its data. They show a sample of
the points, so a narrow peak or gap can be missing and fine stripes can look
wrong.
Grey areas in a heatmap thumbnail have no data. A ℂ badge marks
[complex data](complex-data.md), and a **3D** or **4D** tile stands in for a
measurement that is too large to preview.

## Run details

| Tab | Contents |
| --- | --- |
| **Overview** | Status, number of points, times, experiment, sample and GUID. |
| **Sweep parameters** | The swept parameters, with their ranges and numbers of steps. Unavailable bounds are left blank. See **Snapshot** for instrument settings. |
| **Preview** | Larger previews of the measured quantities. |
| **Metadata** | Metadata saved with the run. |
| **Snapshot** | The instrument settings that QCoDeS recorded. |
| **Raw key-value** | Everything stored about the run in the database. |

In the last three tabs, a long value is shortened to fit. Double-click it to
see, search and copy all of it. Large snapshots are loaded in parts: expand an
entry to see inside it, and choose **Load more** if it is long.

A **[truncated]** row is different. It means that some information could not be
loaded.

## Open plots

- **One quantity:** double-click its thumbnail or preview.
- **Everything in a run:** double-click the row, or select it and press
  **Enter**.
- **From a menu:** right-click the run and choose a quantity, or **Plot all**.
- **By number:** enter a **Run** and a **Measurement**, then select **Plot**.
  Measurements are numbered from 1 in the order they appear. Enter `*` for all
  of them.

If you change the selection while qPlot is still loading the selected
run's details, qPlot cancels that request and shows a message. A request
for a specific thumbnail still opens that measurement.

Quantities swept over four or more parameters cannot be plotted, but you can
export them and see their statistics.

## See statistics for a measurement

Right-click a thumbnail and choose **Measurement statistics**. The report gives
the average, standard deviation, minimum and maximum of the whole recorded
measurement, and the range of each swept parameter. For part of a plot, use
[selection statistics](plot-windows.md#select-a-region) instead.

## Work with several runs or measurements

Hold **Ctrl** (**Cmd** on macOS) and click to pick out individual rows or
thumbnails. Hold **Shift** and click to select a range. You can then:

- right-click the selection to [export it as CSV](exporting.md#export-raw-measurements-as-csv);
- use the **File** menu to [export selected runs as a database](exporting.md#export-a-database);
- drag selected thumbnails onto a plot to
  [compare them](line-plots.md#put-several-traces-in-one-plot).

A selection of thumbnails in the table is separate from one in the **Preview**
tab.
