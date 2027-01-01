# Live measurements

qPlot can follow an experiment while QCoDeS is running it. Open the database in
the usual way, in a separate program from the one running the measurement. New
runs appear in the table, and open plots update as data is saved.

## Set the refresh interval

**Refresh every**, at the top right of the main window, sets how often qPlot
looks for new data. It applies to the run table and to every open plot. Set it to
`0.0 s` to turn off automatic updates.

To update once, press **F5** in the main window. This refreshes the table and all
live plots. Pressing **F5** in a plot refreshes only that plot.

Starting a measurement can create [SQLite sidecar files](data-safety.md).
If the set of sidecars changes, refreshing or using a plot can close all
plots of that database. Reopen the runs and reapply any plot settings
after the database reloads.

qPlot remembers the interval for next time. Automatic updates with the trusted
reader require a local database in write-ahead logging (WAL) mode. For a
rollback-journal database, wait until the writer is idle and press **F5**.
Changing the interval does not change the database's journal mode.

## Open new runs automatically

Turn on **Auto-plot** in the main window. qPlot then plots each new run as it
appears, and opens the newest run that is still in progress.

## If new data does not appear

QCoDeS saves data in batches, normally every few seconds, and qPlot can show only
what has been saved. If updates arrive in bursts, set a shorter write period in
your measurement script, before the measurement starts:

```python
measurement.write_period = 1  # seconds
```

Other causes are covered in
[Live data does not update](troubleshooting.md#live-data-does-not-update).

## While a measurement is running

- **Zooming in** stops a plot from following the data. Press **Ctrl+0** to start
  following again.
- **Empty cells** in a heatmap have not been measured yet.
- **Averaged heatmaps** can change slightly as a scan grows, because the bins are
  recalculated.
- **Cuts** refresh separately from their heatmap, so one can be briefly ahead of
  the other.
- **In a 3D measurement**, select **Follow latest** to stay with the newest slice.

If a warning says that a source has stopped updating, the plot still shows the
last good data. Press **F5** to try again, and check that the warning has gone
before treating the plot as up to date.

## When a measurement finishes

qPlot checks the final size of the run and loads anything it has not yet shown.
Wait for this last update, and for any warning to clear, before you export.

## Leaving qPlot open for a long time

The refresh interval sets how often qPlot looks for new data, not how quickly it
can draw it. Several live maps from one run can lag well behind the writer.
In one test the delay was about 1.7 seconds for one map, 6 seconds for four
maps and over 20 seconds for eight. Close plots you no longer need to help
the others keep up.

In long tests with repeated plotting and exporting, qPlot's memory use sometimes
kept growing. If you leave a measurement running unattended, run it in a separate
program that does not depend on qPlot, and check how much memory qPlot is using
from time to time.

## Will qPlot disturb my experiment?

It is designed not to. qPlot only reads the measurement files, in short steps,
so that QCoDeS can continue writing. See
[How qPlot protects your data](data-safety.md).
