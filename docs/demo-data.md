# Demo data and screenshots

This page is for people working on qPlot. To make test databases for your own
use, see [Generating test data](test-data.md).

qPlot does not keep generated databases in the repository. Use the scripts below,
from the repository root and in the project's virtual environment.

## Screenshots

These four images are the approved screenshots used throughout the
documentation. They show a small synthetic database.

![qPlot main window with synthetic runs](assets/qplot-main-window.png)

![qPlot line plot](assets/qplot-line-plot.png)

![qPlot heatmap](assets/qplot-heatmap.png)

![qPlot colour scale dialog](assets/qplot-color-scale-dialog.png)

Keep all four on this page. `scripts/screenshot_support.py` checks that they are
linked here.

### Regenerate the screenshots

On macOS:

```console
MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache .venv-mac/bin/python scripts/capture_demo_screenshots.py
MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache .venv-mac/bin/python scripts/screenshot_support.py validate
```

On Windows, run the same scripts with `.venv\Scripts\python.exe` and without
`MPLCONFIGDIR`.

The script makes a temporary synthetic database, starts qPlot offscreen and
replaces the files in `docs/assets`. The full set is validated before anything is
replaced, so a failed capture leaves the approved files alone. It also writes
`qplot-screenshots.json`, which records the source inputs, environment and image
hashes.

| Variable | Effect |
| --- | --- |
| `QPLOT_DEMO_WORKDIR` | Uses another working folder. |
| `QPLOT_DEMO_ASSET_DIR` | Writes the screenshots somewhere else. |

Every release needs a new set and a visual review. Follow
[the documentation release process](documentation-releases.md).

## Databases for manual testing

```console
python scripts/liveplot.py
```

This creates `tests/data/qplot-demo.db`, which Git ignores. It refuses to run if
that database, or any of its sidecars, already exists. To make another, run the
script by its absolute path from a different folder.

Start qPlot with `python scripts/manual_run.py` and load the database.

## Refresh timing

```console
python scripts/time_stress.py
```

This writes a new timing CSV file for each plot to qPlot's settings folder,
normally `~/.qplot`, and prints its path.

## Synthetic database generation

The menu commands and `qplot-generate-db` share one generator. It writes in
bounded chunks, without building a full grid in memory, and uses a private empty
station so that synthetic runs never read instrument parameters.

Real signals are the sum of two sinusoids, with random amplitudes, phases and
frequencies along each axis. Complex signals use independent sums for their real
and imaginary parts.

The bundled templates are cumulative. Each contains the runs of the one before,
followed by three larger heatmaps. All include five line plots with the same
`V_SD` axis, a run that mixes one to four dimensions, two 3D runs, and complex
line plots and heatmaps.

### Replacing an existing database

Even with `--overwrite`, publication is refused if the destination changed while
data was being generated, or if it has a `-wal`, `-shm` or `-journal` sidecar.
qPlot never removes those sidecars. If one appears just before the files are
swapped, qPlot restores the old database and leaves a `.qplot-publishing` guard
until the program that owns the sidecar has dealt with it.

If the destination is stored only in the cloud, the application downloads it
first, using the same cancellable helper and timeout as database loading.

### Provenance for snapshot readers

The [trusted live reader](trusted-live-reader.md) does not need this. It matters
only when a database is read through a private snapshot.

An SQLite WAL does not identify the database it belongs to. Generated databases
therefore carry a unique token and a chain of linked events, so that a snapshot
reader can prove that a WAL descends from the main file. If it cannot, it
refuses to read. The proof covers the last 65,536 events since a checkpoint.

A script that adds new runs to a generated database must extend the chain. Enable
it on an idle, writable connection before creating the experiment or measurement:

```python
from qcodes.dataset import Measurement, load_or_create_experiment
from qcodes.dataset.sqlite.database import connect
from qplot.testdata import enable_generation_provenance_for_writer

connection = connect(database_path)
enable_generation_provenance_for_writer(connection)
experiment = load_or_create_experiment("later runs", "sample", conn=connection)
measurement = Measurement(exp=experiment)
```

The call refuses a WAL that already contains data. Checkpoint it with `TRUNCATE`
from the program that owns it first. The viewer never makes this call.
[Architecture](architecture.md) describes the snapshot checks in full.
