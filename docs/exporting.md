# Exporting

| To get… | Use |
| --- | --- |
| The measurements exactly as recorded | [Raw CSV](#export-raw-measurements-as-csv), from the main window |
| The numbers behind a plot, including any processing | [Plot data](#export-the-data-in-a-plot), from the plot window |
| A picture for a paper, slide or notebook | [A figure](#export-a-figure), from the plot window |
| A smaller or complete copy of the database | [A database](#export-a-database), from the main window |

## Export raw measurements as CSV

Raw CSV files contain the available recorded values with their setpoints.
They ignore zoom and processing.

!!! warning
    If qPlot warns about an [incomplete replacement view](data-safety.md#when-qplot-refuses-to-open-something),
    both raw and plot CSV files can omit readings. Check the export receipt
    before sharing the file. The warning stays in qPlot and is not part of
    the CSV.

**One run:** select it, set **Measurement** to a number or to `*` for all of
them, and select **Export CSV**. The button exports the run and measurement in
the boxes beside it.

**One measurement:** right-click its thumbnail and choose **Export this
measurement as CSV**.

**Several runs:**

1. Hold **Ctrl** (**Cmd** on macOS) and click the runs you want.
2. Right-click them and choose **Export selected runs as CSV**.
3. Choose all the measurements, or one that every run has, then choose a folder.
4. Check the list of filenames. Double-click a name to change it. For a file that
   already exists, choose **Replace** or **Skip**, or select **Use unique names**
   to add numbers.
5. Select **Export**. You get one file for each run.

**Several measurements:** select their thumbnails instead, then right-click and
choose **Export selected measurements as CSV**. You get one file for each.

When a file contains several measurements, they are side by side. Shorter columns
are blank at the end. If the run is still going, the file contains the data saved
when its export began.

## Export the data in a plot

1. In the plot window, press **Ctrl+E**, or choose **File → Export figure or plot
   data**.
2. Open the **Data** tab.
3. If the plot contains more than one dataset, choose what to export.
4. For a line plot, choose which **Values** you want:
    - **After Operations-panel processing** leaves out anything set under
      **Transforms**.
    - **After operations and plot transforms** includes it.
5. Choose **CSV** or **TSV**, then select **Save as**.

Line plots export every loaded point, whatever the zoom. Heatmaps export the grid
that is loaded at the time. For a [large heatmap](heatmaps.md#large-heatmaps),
this can be averaged, and can cover only the region around the part you have
zoomed in to.

**Descriptive headers** puts the run number, quantity and unit in each column
heading. Clear it for short names.

If you export several traces, **Columns** lets you give each its own X column or
share one. Sharing works only if all the X values match.

!!! note
    A plot export contains what is in the plot, not the latest data in the
    database. Wait for the plot to finish loading before you export. If the plot
    has a warning that its source stopped updating, press **F5** and check that the
    warning has gone. The exported file does not include the warning.

## Export a figure

Press **Ctrl+E**, or choose **File → Export figure or plot data**, and stay on
the **Figure** tab.

| Format | Good for |
| --- | --- |
| **PNG image** | Slides, documents and electronic notebooks |
| **SVG** | Editing in a drawing program |
| **Plot-sized PDF** | Papers |

Set the size and background, then select **Save as**. The window stays open so
that you can save other versions.

Figures include the colour scale and the strip naming the database and run. To
leave out the strip, clear **Show database and run details above plots** in
**Preferences → Plots**. To change the shape of the plot, resize the window or
use **Window → Resize plot canvas** first.

### Copy or print

- **Ctrl+C** copies the plot as a picture. Set its quality in **Preferences →
  Files & export → Copied plot image quality**.
- **Ctrl+P** prints the plot, scaled to fit the page.

## Export a database

These commands make a new `.db` file that opens in QCoDeS or qPlot. The original
is not changed. Run IDs and GUIDs stay the same.

- **File → Save a copy of the database** copies everything. This is the safe way
  to copy a database that is in use, because copying the `.db` file alone can
  miss recent data.
- **File → Export selected runs as database** copies only the runs selected in
  the table, with all their measurements and metadata. It needs enough free disk
  space for a temporary copy of the whole database. qPlot checks each
  selected run ID and GUID in that copy. If a run has disappeared or its
  number now belongs to another run, the export stops without saving a file.

Choose a new filename. qPlot does not overwrite an existing database.

You can export while a measurement is running. The copy contains the data saved
at that point, and its last run may be incomplete. If the export cannot finish
because data is arriving too quickly, pause the measurement and try again.

Do not open or share the new file until the **Exports** window says it has
finished.

## Follow and cancel exports

Data and database exports run in the background, and the **Exports** window shows
their progress. To open it again, choose **File → Show exports**.

Closing a plot cancels its unfinished exports. Closing or changing the database
cancels raw CSV and database exports. qPlot warns you first. Files that have
already finished are kept.
