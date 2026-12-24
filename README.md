# QCoDeS-Plotter

[![release](https://img.shields.io/github/v/release/lairdgrouplancaster/QCoDeS-Plotter?label=release)](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/releases/latest)
[![CI](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/actions/workflows/ci.yml)
[![License](https://img.shields.io/github/license/lairdgrouplancaster/QCoDeS-Plotter)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12–3.14-blue?logo=python)](#requirements)
[![PyPI](https://img.shields.io/pypi/v/qplotter)](https://pypi.org/project/qplotter/)

[![pre-release](https://img.shields.io/github/v/release/lairdgrouplancaster/QCoDeS-Plotter?include_prereleases&label=pre-release&sort=semver)](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/releases)

QCoDeS-Plotter, or qPlot, is a PyQt-based data viewer for QCoDeS databases. It
is designed for inspecting completed and running experiments, with live refresh,
line plots, heatmaps, 3D slice viewing, 1D cut extraction, CSV export, and simple
data operations.

## Requirements

qPlot supports standard CPython 3.12–3.14. Free-threaded Python and PyPy are
outside the supported matrix.

Python 3.15 is not yet supported: the pinned APSW release and QCoDeS's h5py
dependency lack compatible wheels. See the [compatibility check](docs/distribution.md#python-315-readiness)
for the upstream evidence and remaining validation work.

Runtime dependencies are declared in `pyproject.toml` and are installed
automatically when qPlot is installed.

Application development and Git installs use a separately installed native
platform wheel for trusted live QCoDeS access. A C compiler is required only
when building the native distribution from source.

Native wheels are prepared for Windows x64, macOS ARM64, macOS Intel, and Linux
x86_64 (`manylinux_2_28`, requiring glibc 2.28 or newer). Windows and macOS are
the supported desktop platforms. Linux receives headless application, reader
and installation validation; its interactive desktop GUI is not yet supported.
Linux may need system Qt libraries such as `libegl1`. Other architectures,
32-bit Windows and musl-based Linux have no native wheel. Their ordinary PyPI
installation fails with a missing compatible distribution instead of compiling.

For a supported local database, qPlot now attempts trusted live access first.
One application read broker uses one persistent helper to publish the basic run
list, detect later commits, fill run metadata progressively, and load the
selected run's plain detail view without copying the database. Main-database,
WAL, and rollback-journal handles remain read-only; SQLite may update only the
exact colocated `-shm` file as transient WAL coordination state.

Measurement viewing supports QCoDeS's standard `sqlite_main_db` storage backend.
Runs using the optional `sqlite_per_dataset_db` backend can appear in the run
list, but their measurement actions are refused before opening the separate
raw-data files. Safe multi-file live viewing is not yet implemented.

Normal `qplot`, `python -m qplot`, and `qplot.run()` launches put the complete
qPlot process tree behind a shutdown boundary before Qt or reader helpers can
start. The command-line process is the launcher. A public `qplot.run()` call
first starts a dedicated Python launcher, so the calling process, its threads,
its QCoDeS writer, and unrelated children stay outside that boundary. POSIX
uses a dedicated GUI session/process group whose leader is retained until it is
reaped; Windows assigns the GUI atomically to a retained kill-on-close Job
Object and keeps the original handles. The API launcher reports only after the
GUI tree is gone, through a private authenticated channel whose EOF remains
usable even if a caller thread reaps the launcher first. `qplot.run()` returns
70 for forced shutdown and represents POSIX signal termination without
signalling its caller as `-signal_number`. If the caller receives
`KeyboardInterrupt`, `SystemExit`, or another control-flow exception while
waiting, it sends an irreversible authenticated cancellation and re-raises the
original exception only after the launcher has killed and reaped its GUI/helper
tree and exited. A dedicated cancellation writer retains partial-send progress;
one serialised lifecycle permits exactly one worker creation and start attempt,
or one committed write-side-EOF fallback if startup fails. Later interrupts are
absorbed until authenticated outcome, launcher EOF, and exit/reap observation
are all complete, so they cannot replace the first exception or release a live
tree. During that bounded interval qPlot transactionally installs a temporary
SIGINT absorber and always restores the exact caller handler, including when an
interrupt lands after either signal-handler side effect. Caller-channel EOF
triggers the same fail-closed cleanup. A
confirmed shutdown therefore has
one immutable absolute deadline even if native Qt teardown blocks. The special
`qplot.run(return_objects=True)` form instead runs in the caller's process and
returns caller-owned Qt objects; it intentionally does not acquire the
launcher's process-tree containment or hard-deadline guarantee.

Snapshot fallback is limited to an unavailable native backend or an explicitly
unsupported source or filesystem that the legacy access probe can verify
safely. Ordinary fallback selection is basic-only: it renders cached run-list
fields and an unavailable detail state without starting a selected-detail
reader or preparing an additional selected-detail snapshot. That claim applies
only to row selection: fallback metadata and retained preview paths can still
create private snapshots. Fallback CSV and plot actions retain that read-only
path. Trusted plots and raw CSV exports capture the selected run through
the broker, without copying the whole database. CSV exports run in the
background with progress, cancellation, and one-file-per-run batch export.
Plot CSV offers explicit underlying or transformed values. Trusted live previews and thumbnails load progressively through a bounded
scheduler and application cache. See
[Trusted live QCoDeS reader](docs/trusted-live-reader.md).

## Packages

The application distribution is `qplotter`; its Python imports and
console commands remain `qplot`, `qplot-cfg`, and `qplot-generate-db`.
Use **Help → About qPlot** to see the version in use on every platform.
Source checkouts also show the commit and
whether there are local changes. CI-built packages retain their build commit
and, for pull-request builds, the PR number. Packages installed without build
provenance still show the release number.
The separately built `qplotter-native==1.0.2` supplies the protected
SQLite reader through `qplot_native`. The application's exact dependency pin
installs the compatible native wheel automatically. Both packages pin the same
APSW/SQLite runtime, preserving trusted live reading and database protections.

Once the native wheel is published, contributors can edit the application
without a C compiler using

```console
python -m pip install --only-binary=:all: -e ".[dev]"
```

See [Contributing](CONTRIBUTING.md) and [Distribution](docs/distribution.md)
for prepublication development using a local native wheel, explicit native
source builds, and release validation.

## Install

Install qPlot in a virtual environment with standard CPython 3.12–3.14.
For [qPlot 1.7.0](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/blob/main/CHANGELOG.md#170),
pip installs the matching `qplotter-native==1.0.2` wheel automatically.
The commands below use PyPI. To try a candidate before publication, use the
[local installation instructions](docs/distribution.md) for both wheels
from the same build.

### Prelude
#### Windows

Create a folder for qPlot, open it in Terminal, and execute:
```console
py -3.12 --version
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -U pip
```
#### macOS / Linux

Create a folder for qPlot, open Terminal there, and execute:
```console
python3.12 --version
python3.12 -m venv .venv-mac
source .venv-mac/bin/activate
python -m pip install -U pip
```
### Installing your chosen version

To install the latest stable release on PyPI, run

```console
python -m pip install --only-binary=:all: qplotter
```

After publication, you can install 1.7.0 explicitly.

```console
python -m pip install --only-binary=:all: qplotter==1.7.0
```

Both commands install the full runtime dependency set as wheels, with no C
compiler. To follow subsequent betas, add `--pre`. Check the selected Python
interpreter and platform if pip reports no compatible wheel.

Historical releases retain their old packaging. For example, the earlier full
release remains available from its Git tag:
```console
python -m pip install git+https://github.com/lairdgrouplancaster/QCoDeS-Plotter.git@v1.5.0
```

### Replacing an older installation

If you already use `qplotter`, you can upgrade after 1.7.0 is published
with `python -m pip install --upgrade --only-binary=:all: qplotter==1.7.0`.
Use a new virtual environment if you need a newer Python.

Older distributions such as `qplot` share the same imports and commands.
Prefer a fresh environment. To reuse one, first check that 1.7.0 is available
for your platform. Close qPlot before replacing overlapping installations.

```console
python -m pip uninstall -y qplot qcodes-plotter qcodes-plotter-native qplotter qplotter-native
python -m pip install --only-binary=:all: qplotter==1.7.0
python -m pip check
```

Do this even if the old installation was editable. Installing the new name
over `qplot` leaves two distributions owning the same `qplot` import package
and console commands; uninstalling the old one afterward can remove the new
installation's files. Settings and measurement databases are outside these
packages and are unaffected by pip uninstall.

### Troubleshooting

If the version check above reports Python 3.11 or older, install standard CPython 3.12–3.14
first and use that launcher instead, for example `python3.12` on macOS.

Virtual environments are not portable between operating systems. If the
checkout is synced between systems, make sure VS Code is using the interpreter
created for the current system:

* Windows: `.\.venv\Scripts\python.exe`
* macOS: `./.venv-mac/bin/python`
* Linux development: `./.venv-linux/bin/python`

### Check the install

```console
qplot-cfg -version
python -c "import qplot; print(qplot.__file__)"
```

## Run

**Recommended if you mainly work with QCoDeS databases:** create the desktop
launcher and register the file icons on macOS or Windows by running this once
from the installed virtual environment:

```console
python -m qplot.desktop setup --file-associations
```

Setup also adds a **qPlot** desktop shortcut. Double-click it, **qPlot.app** in
`~/Applications` (macOS), or **qPlot** in the Start menu (Windows).
Use `--no-desktop-shortcut` to omit the desktop shortcut.
The launcher and running application use the rounded-square
Coulomb-peak icon. The `--file-associations` option adds
**Open With → qPlot** for `.db` files and the matching database, WAL, and SHM
document icons. Databases use a red document with a white peak; the WAL and SHM
companions use quieter white documents with grey symbols and small red accents.
This does not change the default app or add an open action for
the WAL and SHM companions.
File registration remains opt-in because these extensions are also used by
other programs; the icons can apply to their files too. Omit the flag
(`python -m qplot.desktop setup`) for just the launcher and desktop shortcut.
If a launcher already exists, run `python -m qplot.desktop remove` before setup.
See [desktop setup and removal](docs/user-guide.md#opening-databases-from-the-file-manager).
Desktop launches require no activated terminal or manual cache configuration.

To start the app from an activated virtual environment instead:

```console
qplot
```

To open a database directly:

```console
qplot path/to/database.db
```

For file-manager `Open With` and double-click setup, see
[Opening Databases from the File Manager](docs/user-guide.md#opening-databases-from-the-file-manager).

You can also run:

```console
python -m qplot
```

or start it from Python:

```python
import qplot

qplot.run()
```

## Basic Use

1. Open qPlot.
2. Drag a QCoDeS `.db` file onto the database path field, or use
   `File -> Load Database...`.
3. Select a run in the run table.
4. Double-click a measurement preview, choose a plot from the run table,
   or enter the run ID and measurement number at the top of the window.

Check the status bar while data loads. For a live scan, wait for the final
refresh and resolve any source warning before exporting. Use **Export CSV…**
in the database window for the recorded samples. A plot export can contain
processed values or the selected heatmap’s currently loaded grid, including
bin centres. This grid can extend beyond the visible axes.

### Upgrading to 1.7.0

Check the [user guide](docs/user-guide.md) for the changes to FFT sampling,
trace averaging, heatmap coordinates and export headings. If you use a
script to process plot CSVs, check its column names before analysing new files.

qPlot backs up incompatible settings in `~/.qplot/config.invalid.json`
(or a numbered copy) before restoring defaults. If recovery fails, qPlot
starts with defaults in memory. See [configuration](docs/configuration.md)
and [troubleshooting](docs/troubleshooting.md).

For release history, see [CHANGELOG.md](CHANGELOG.md).

## Configuration

On first run, qPlot creates:

```text
~/.qplot/config.json
```

Useful commands:

```console
qplot-cfg -info
qplot-cfg -version
qplot-cfg -dump
qplot-cfg -find user_preference.theme
qplot-cfg -set_value user_preference.theme dark
qplot-cfg -reset
```

For all config keys, defaults, validation rules, and contributor notes, see
[docs/configuration.md](docs/configuration.md).

## Development

For development setup, test commands, and contribution workflow, see
[CONTRIBUTING.md](CONTRIBUTING.md).

For a short map of the codebase, see [docs/architecture.md](docs/architecture.md).

For demo data and screenshot workflow notes, see [docs/demo-data.md](docs/demo-data.md).

For release and packaging notes, see [docs/distribution.md](docs/distribution.md).

Local development helper scripts are documented in
[scripts/README.md](scripts/README.md).
