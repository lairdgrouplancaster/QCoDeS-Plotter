# Troubleshooting

Find the heading closest to your problem. If nothing here helps, see
[Report a problem](#report-a-problem).

## Installing and starting

### PowerShell blocks activation

If PowerShell says that running scripts is disabled, allow them in the current
window and try again:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

This lasts only until you close the window.

### pip cannot find a matching version

Check that you have a supported Python, by running `python --version` in the
activated environment. It should be 3.12, 3.13 or 3.14, and 64-bit. qPlot does
not have packages for [some platforms](installation.md#linux-and-other-platforms),
or for the free-threaded version of Python.

### The `qplot` command is not found

The environment is probably not activated. The prompt should begin with its name,
such as `(.venv)`. If it does, try `python -m qplot`. If that fails too, install
qPlot again in this environment.

### The wrong version of qPlot starts

Another installation may be found first. To see which one Python uses, run:

```console
python -c "import qplot; print(qplot.__file__)"
```

If the path is outside your environment, activate the right one. When qPlot is
open, **Help → About qPlot → Technical details** shows the same information.

### qPlot.app does not start on macOS

If qPlot works in Terminal but the app says **qPlot could not start**, macOS is
probably stopping the app from reading the folder where qPlot is installed. This
is common when that folder is in OneDrive, Documents or on the Desktop.

1. Open **System Settings → Privacy & Security → Files and Folders**.
2. Expand **qPlot** and turn on the folder.
3. Open the app again.

If qPlot is not listed, make a new environment in a local folder outside those
places, [install qPlot](installation.md) there and
[create the launcher again](desktop-launcher.md#keep-the-launcher-working).
Moving the old environment does not work.

The error message gives the location of a file with more details.

## Opening databases

### A database does not open

Check that the file:

- still exists, and has a name ending in `.db`;
- was made by QCoDeS;
- is in a folder that you have permission to use.

If the database is on a network drive, follow the
[guidance on the extra files](data-safety.md#look-after-the-extra-files)
to make a local copy, then open the copy. See also
[Where to keep databases](opening-databases.md#where-to-keep-databases).

### A message says the WAL cannot be verified

The database has recent data in its `-wal` file, and qPlot could not confirm that
this file belongs to the database. It normally happens only on drives where
[live reading is not possible](opening-databases.md#where-to-keep-databases).

If this happens during automatic table refresh, qPlot pauses polling.
Close every program and notebook that uses the database, so that QCoDeS can
finish writing, and open it again. **Do not delete the `-wal` file.** It can
contain measurements that are nowhere else.

### The SQLite coordination file cannot be opened

This is the `-shm` file beside the database. qPlot needs permission to read and
write it, although it only reads your measurements. The message does not mean
that the data is damaged.

On macOS, open **System Settings → Privacy & Security → Files and Folders** and
allow access to the folder. Do this for **qPlot** if you use the app, or for
**Terminal** if you start qPlot there.

### A message says the database is busy or was replaced

- **Busy:** another program was writing at that moment. Wait for a pause in the
  measurement and try again.
- **Replaced:** stop using the old view and check with the measurement owner
  which database is current. If only the files beside it changed during
  normal acquisition, reopening the same database starts a fresh reader.
- **Replacement view may be incomplete:** qPlot cannot verify that the
  write-ahead log (WAL) belongs to the replacement database. Recent readings
  may be missing from plots and CSV files. Ask the measurement owner for a
  verified standalone copy under a new name and open that copy. **F5** and
  reopening the same path cannot establish which WAL belongs to it.
  Restarting qPlot discards the history that triggered the warning. It cannot
  verify the files. Leave the database and its sidecars together.

### qPlot keeps waiting for OneDrive

Check that OneDrive is running, signed in and able to download the file. For a
large file, right-click it in your file manager and keep it on your computer. You
can also increase **Preferences → Files & export → Cloud file wait timeout**.

### Runs are listed but cannot be plotted

They may keep their data in separate files, which
[qPlot cannot plot](opening-databases.md#databases-that-qplot-cannot-plot).
Quantities swept over four or more parameters cannot be plotted either.

## Runs and thumbnails

### Runs stay on Pending or Loading

qPlot checks runs in the background, starting with the one you have selected.
Large runs can take several minutes. You can plot a run without waiting.

### There is no thumbnail

Some measurements cannot be previewed. Double-click the **1D**, **2D** or **3D**
tile to open the plot instead.

### Part of the metadata is missing

A **[truncated]** row means that some information was too large or could not be
read. If it says that the data changed while it was being read, select the run
again once the measurement has paused. A **[display]** row is only a reminder
that long values have been shortened: double-click one to see it in full.

## Plots

### A plot is empty

- Look at the status in the menu bar, or the title bar on macOS. The data may
  still be loading.
- Press **Ctrl+0** in case the data is outside the visible range.
- On a logarithmic axis, zero and negative values are not shown.
- Open **View → Plot settings** and check that the dataset is visible.
- The run may not have saved any data yet, or may contain only missing values.

### "Plot could not start" or "Plot display failed"

qPlot stops updating the plot after this error, even if the measurement is still
running. Press **F5** in the plot to try again.

### A heatmap looks blocky, or features are missing

It is probably [shown at reduced resolution](heatmaps.md#large-heatmaps). Zoom
in to load more detail.

### A heatmap looks like thin stripes

The recorded setpoints probably differ slightly on each sweep. See
[Setpoints that vary slightly](heatmaps.md#setpoints-that-vary-slightly).

### Live data does not update

If **Auto-refresh** says **paused**, hover over it for the reason. If the
trusted reader failed, use **Load database** to reopen the same file, then
reopen affected plots. qPlot keeps your refresh interval. The diagnostic log
records which reader operation failed and the exception types.

1. Check that **Refresh every** is not `0.0 s`.
2. Look for a warning in the main window or the plot.
3. Press **F5** in the main window.
4. Check that your script has [saved the data](live-measurements.md#if-new-data-does-not-appear).

If you have zoomed in, new points may be outside the visible range. Press
**Ctrl+0**.

### An FFT or average is unavailable

Both have strict requirements. See
[Fourier transform](data-operations.md#fourier-transform) and
[Average several traces](line-plots.md#average-several-traces).

## Settings

### qPlot reset my settings

Your old file could not be used, often because of an upgrade. It has been kept.
See [If the settings file cannot be used](configuration.md#if-the-settings-file-cannot-be-used).

### qPlot does not start after changing a setting

Close qPlot, then reset the settings from a terminal:

```console
qplot-cfg -reset
```

## Report a problem

1. Choose **Help → About qPlot**, open **Technical details** and select **Copy
   details**.
2. Choose **Help → Show diagnostic log in File Explorer**, or **in Finder** on
   macOS. The log is `qplot.log`, in the `.qplot` folder in your home folder.
3. Open an issue on
   [GitHub](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/issues). Say
   what you did, what you expected and what happened.

Issues are public. The log and the technical details can contain folder names and
your username, so read them before posting.
