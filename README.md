# QCoDeS-Plotter

[![release](https://img.shields.io/github/v/release/lairdgrouplancaster/QCoDeS-Plotter?label=release)](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/releases/latest)
[![pre-release](https://img.shields.io/github/v/release/lairdgrouplancaster/QCoDeS-Plotter?include_prereleases&label=pre-release&sort=semver)](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/releases)
[![PyPI](https://img.shields.io/pypi/v/qplotter)](https://pypi.org/project/qplotter/)
[![Python](https://img.shields.io/badge/Python-3.12–3.14-blue?logo=python)](https://qplot.readthedocs.io/en/latest/installation/)
[![CI](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/actions/workflows/ci.yml)
[![Documentation](https://readthedocs.org/projects/qplot/badge/?version=latest)](https://qplot.readthedocs.io/)
[![License](https://img.shields.io/github/license/lairdgrouplancaster/QCoDeS-Plotter)](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/blob/main/LICENSE)

QCoDeS-Plotter, or **qPlot**, is a desktop viewer for
[QCoDeS](https://microsoft.github.io/Qcodes/) databases. Use it to browse your
runs, plot them, and watch a measurement while it is still running.

- Line plots, heatmaps and 3D measurements, including complex data
- Horizontal, vertical and slanted cuts that follow the cursor
- Derivatives, averages, Fourier transforms and other operations
- Export to CSV, or as a QCoDeS database containing only the runs you choose
- Your measurement data is only read, never changed

![A qPlot heatmap](https://raw.githubusercontent.com/lairdgrouplancaster/QCoDeS-Plotter/main/docs/assets/qplot-heatmap.png)

## Documentation

**[qplot.readthedocs.io](https://qplot.readthedocs.io/)** has the full
documentation. Good places to start are:

- [Installation](https://qplot.readthedocs.io/en/latest/installation/)
- [Your first plot](https://qplot.readthedocs.io/en/latest/first-plot/)
- [Keyboard and mouse controls](https://qplot.readthedocs.io/en/latest/controls/)
- [Troubleshooting](https://qplot.readthedocs.io/en/latest/troubleshooting/)

It describes the development version, which can be newer than the latest release.

## Install

qPlot runs on Windows x64 and macOS (Apple silicon and Intel) with standard
CPython 3.12, 3.13 or 3.14. Installing qPlot 1.7.2 brings in QCoDeS 0.54.0
or later and the matching native reader. To install the latest stable release,
run this command in a new virtual environment.

```console
python -m pip install --only-binary=:all: qplotter
```

The package is called `qplotter`, and the program is called `qplot`. The
[installation guide](https://qplot.readthedocs.io/en/latest/installation/) gives
every step, including how to make the environment, install a pre-release and
upgrade.

## Run

```console
qplot
```

Then drag a QCoDeS `.db` file onto the window and double-click a run. To open a
database straight away, use `qplot path/to/database.db`.

To start qPlot from an icon instead of a terminal, see
[Desktop launcher](https://qplot.readthedocs.io/en/latest/desktop-launcher/).

## Help and contributing

Report problems on
[GitHub](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/issues). Changes
in each version are listed in the
[changelog](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/blob/main/CHANGELOG.md).

To suggest a feature, correct the documentation or work on the code, see
[Contributing](https://qplot.readthedocs.io/en/latest/contributing/).
