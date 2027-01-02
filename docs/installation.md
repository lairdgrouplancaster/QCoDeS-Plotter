# Installation

qPlot runs on Windows x64 and macOS (Apple silicon and Intel). Use standard
[CPython](https://www.python.org/downloads/) 3.12, 3.13 or 3.14. Installing
qPlot 1.7.2 also installs QCoDeS 0.54.0 or later and the native reader 1.0.2.
You do not need a compiler or administrator rights.

## Install qPlot

Install qPlot in its own virtual environment, so that it cannot disturb the
packages used by your experiments. Choose a local folder that is not synced by
OneDrive or iCloud, and do not move the environment after creating it.

### Windows

Open PowerShell in the folder you have chosen and run:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install --only-binary=:all: qplotter
```

If PowerShell refuses to run `Activate.ps1`, see
[PowerShell blocks activation](troubleshooting.md#powershell-blocks-activation).

### macOS

Open Terminal in the folder you have chosen and run:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install --only-binary=:all: qplotter
```

If you have a different supported version of Python, change `3.12` to match.

!!! note
    The package is called **qplotter**, but the program and the Python import
    are both called **qplot**.

## Start qPlot

With the environment activated, run:

```console
qplot
```

To open a database straight away, add its path:

```console
qplot path/to/database.db
```

You will probably want an icon to click instead. See
[Desktop launcher](desktop-launcher.md).

You can also start qPlot from Python. The call returns when you quit qPlot:

```python
import qplot

qplot.run()
```

## Upgrade

qPlot checks for a new release at most once a day and tells you when there is
one. To check yourself, choose **Help → Check for updates**. The dialog gives
the exact upgrade command for your installation. Copy it, close qPlot and run
it in a terminal.

You can also activate the environment and run:

```console
python -m pip install --upgrade --only-binary=:all: qplotter
```

A new version occasionally resets your settings to their defaults. When this
happens, qPlot tells you and [keeps a copy of the old file](configuration.md#if-the-settings-file-cannot-be-used).

The [changelog](../CHANGELOG.md) lists what is different in each version. Check
it before you upgrade if you use a script to read CSV files exported from plots,
because the column headings can change.

### Replace a very old installation

Early releases were installed under the name `qplot` instead of `qplotter`. The
simplest way to replace one is to create a new environment. To reuse the
environment, close qPlot and remove the old packages **before** installing the
new one:

```console
python -m pip uninstall -y qplot qcodes-plotter qcodes-plotter-native qplotter qplotter-native
python -m pip install --only-binary=:all: qplotter
```

The order matters: removing the old package afterwards can delete files that
belong to the new one. Your settings and databases are not affected.

## Uninstall

1. If you created a [desktop launcher](desktop-launcher.md), remove it first.
2. Delete the virtual environment's folder.
3. To remove your settings as well, delete the `.qplot` folder in your home
   folder.

## Linux and other platforms

The reader works on 64-bit x86 Linux with glibc 2.28 or later, but the
interactive program is not supported there. There are no packages for ARM Linux,
Alpine Linux, or Windows on ARM. The full list is in the
[platform table](distribution.md#supported-platforms).
