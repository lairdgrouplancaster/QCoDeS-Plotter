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

qPlot opens the first three in a way that makes writing impossible, rather than
simply taking care not to write. It also reads in short steps, so that it does
not hold up QCoDeS.

## Look after the extra files

!!! warning
    Never delete a `-wal`, `-shm` or `-journal` file by hand. The `-wal` file can
    contain measurements that are not yet in the main file.

These files normally disappear when every program using the database closes it
properly. For the same reason, do not copy only the `.db` file while a database
is in use. Use [**Save a copy of the database**](exporting.md#export-a-database)
instead.

## When qPlot refuses to open something

If qPlot cannot be sure that what it reads is complete and up to date, it shows
an error instead. This can happen when a file is replaced while it is open, or
when a database on a network drive is being written to. It does not mean that the
measurements are damaged. See [Troubleshooting](troubleshooting.md).

## Files qPlot creates

- **Your settings and the log** are in the `.qplot` folder in your home folder.
- **Thumbnails and run summaries** are kept in a cache, so that databases open
  faster next time. You can delete it when qPlot is closed. It is in
  `%LOCALAPPDATA%\qplot\trusted-derived` on Windows and
  `~/Library/Caches/qplot/trusted-derived` on macOS.
- **Temporary copies** are sometimes needed to read or export a database. qPlot
  deletes them when it has finished.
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
