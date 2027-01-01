# How qPlot protects your data

qPlot is a viewer. It never writes to a QCoDeS database, even while the database
is being measured.

## What qPlot does with your files

A QCoDeS database can have other files beside it while it is in use:

| File | What it is | What qPlot does |
| --- | --- | --- |
| `name.db` | The database | Only reads it |
| `name.db-wal` | Recent data that has not yet been moved into the main file | Only reads it |
| `name.db-journal` | Used instead of `-wal` by some databases | Only reads it |
| `name.db-shm` | Lets programs using the database coordinate with each other. It contains no measurements | May create or update it |

Updating the `-shm` file is a normal part of reading a database that another
program has open.

qPlot opens the first three files read-only. It reads in short steps to limit
how long QCoDeS may have to wait for a lock.

## Look after the extra files

!!! warning
    Never delete a `-wal`, `-shm` or `-journal` file by hand. The `-wal` file can
    contain measurements that are not yet in the main file.

If QCoDeS closes first and qPlot closes last, the `-wal` file can remain
even after both programs have closed normally. Copying only the `.db` file
can leave out entire runs, even if the copy opens without an error.

Keep the database and its extra files together. Use
[**Save a copy of the database**](exporting.md#export-a-database) to make a
standalone copy under a new name. If you need to copy the file yourself,
close all viewers, open and close the database in QCoDeS and check that
the extra files have gone before copying the `.db` file alone.

Never copy a database over one that is open or has extra files beside it.
An old `-wal` file may belong to a different measurement. An
in-place overwrite can retain the original file identity and leave a reader
showing stale or mixed measurements. When an idle file changes while SQLite
still reports the same data version, the trusted reader may stop and ask you
to reopen it. An explicit reopen of the same trusted database starts a fresh
reader and closes its old plots. Use **F5** for an ordinary refresh.
A cancelled write can also change the file even after SQLite has restored
the original data. In this case qPlot cannot tell why the file changed.

If an SQLite sidecar appears, disappears or changes identity, qPlot closes
the affected plots when it next checks their source. This can happen when a
writer starts a measurement in an idle database. A sidecar change alone
does not establish that the main file was replaced.

Automatic refresh with the trusted reader requires WAL mode. For a database
in rollback mode, use **F5** when the writer is idle. With automatic refresh
enabled, qPlot checks the file header at the selected interval and resumes
monitoring if QCoDeS switches to WAL mode.

## When qPlot refuses to open something

A replacement database may have the same name as an earlier database while
the earlier writer still owns the WAL. Once qPlot detects a replacement, it
blocks live reading and **Save a copy** unless it can verify the WAL belongs
to the replacement. A protected view can still show the main file alone.
The warning above the run list, **Database information**, plots and CSV export receipts
warn that this view may be incomplete. Recent readings could be missing.
A missing WAL does not remove the risk because the earlier writer can
recreate it. Ask the measurement owner for a verified standalone copy under
a new name.

qPlot remembers replacements during the session, including those detected by
its reader and copy processes. A temporary loss of access alone does not
prove replacement. If the files already belonged to different databases when
qPlot first saw them, it may have no way to detect that. Restarting qPlot
loses the session history and cannot establish that the files belong together.

qPlot also refuses databases with multiple hard links. Different names for
the same main file can lead to different sets of SQLite sidecars. Ask the
measurement owner for a verified standalone copy with a new name. Never
remove or move a sidecar to make the warning disappear.

A refusal does not mean that the measurements are damaged.
See [Troubleshooting](troubleshooting.md).

## Files qPlot creates

- **Your settings and the log** are in the `.qplot` folder in your home folder.
- **Thumbnails and run summaries** are cached for reuse during a reading
  session. Files can remain on disk afterwards. You can clear the cache when
  qPlot is closed. It is in
  `%LOCALAPPDATA%\qplot\trusted-derived` on Windows and
  `~/Library/Caches/qplot/trusted-derived` on macOS.
- **Temporary copies** are sometimes needed to read or export a database. qPlot
  normally removes them on completion or cancellation. A crash or forced exit
  can leave copies in the temporary folder or beside the chosen export.
- **Exports and test databases** are saved only where you choose.

The cache and temporary copies contain some of your measurements. Bear this in
mind on a shared computer.

## Network use

qPlot contacts the internet only to check for updates, either when you ask it to
or when it starts, at most once a day. It asks PyPI, the Python package index,
for the latest version. The request includes your qPlot version number, but
nothing about your data. To turn off the automatic check, clear **Check for updates on launch** in
**Preferences → Application**.

## Technical details

[Trusted live reader](trusted-live-reader.md) describes the method and its
limits.
