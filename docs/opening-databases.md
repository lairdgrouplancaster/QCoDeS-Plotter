# Opening databases

## Open a database

Use whichever is easiest:

- Select **Load database**, or press **Ctrl+L** (**Cmd+L** on macOS).
- Drag a `.db` file onto the box showing the database path.
- Choose **File → Recent databases**.
- Give the path when you start qPlot: `qplot path/to/database.db`.
- Use **Open with** in your file manager, after setting up the
  [desktop launcher](desktop-launcher.md).

When you start qPlot without a path, it reopens the last database you used. If
that file is missing, it tries the database that QCoDeS is configured to use.

Each qPlot window shows one database at a time. Loading another closes the
plots from the first one.

The three buttons beside the path copy it, show information about the database,
and open its folder. To release the file while keeping qPlot open, choose
**File → Close database**.

## Open a database that is being measured

Open it in the usual way. qPlot can read a database while QCoDeS is writing to
it, and shows new data as it is saved. See
[Live measurements](live-measurements.md).

## Where to keep databases

Live viewing works on an ordinary local drive. On Windows, qPlot cannot
open network paths such as `\\server\share\scan.db`. Ask the person running
the measurement for a [standalone copy](data-safety.md) on a local drive.
Copying the database file alone may leave out recent data.

On other drives that qPlot cannot use for live reading, it tries to read a
temporary private copy. This has some effects:

- Plots and exports can take longer, because the data must be copied first.
- The details tabs may show only basic information about a run.
- If the database is being written to, qPlot may be unable to make a reliable
  copy. It then reports an error instead of showing data that might be wrong.

qPlot also refuses live reading when it is run as Administrator on Windows or
as root on macOS, so start it as an ordinary user.

### OneDrive and other cloud storage

If the file is stored only online, qPlot waits while it downloads and shows the
progress. You can cancel the wait. If your databases are large, mark their
folder to be kept on your computer. You can change how long qPlot waits in
**Preferences → Files & export → Cloud file wait timeout**.

Do not run a measurement into a synced folder if you can avoid it. The sync
program can interfere with a database that is being written.

## Databases that qPlot cannot plot

QCoDeS can store the raw data for each run in a separate file, using a setting
called `sqlite_per_dataset_db`. qPlot lists these runs but cannot plot or export
them. The default setting, `sqlite_main_db`, works normally.

## Will qPlot change my database?

No. qPlot opens your measurement files for reading only.
[How qPlot protects your data](data-safety.md) explains this, and describes the
extra files you may see beside a database.
