# qPlot

qPlot is a desktop viewer for measurements made with
[QCoDeS](https://microsoft.github.io/Qcodes/). Open a QCoDeS database, browse
its runs, and plot them with a double-click. You can watch an experiment while
it is still running, and qPlot never changes your measurements.

![A heatmap in qPlot, with its colour scale on the right](assets/qplot-heatmap.png)

## Start here

1. [Install qPlot](installation.md) on Windows or macOS.
2. [Make your first plot](first-plot.md). This takes about ten minutes, and you
   do not need any data of your own.

## Find what you need

| I want to… | Read |
| --- | --- |
| Open a database, or one stored in OneDrive | [Opening databases](opening-databases.md) |
| Find a run and see how it was measured | [Browsing runs](browsing-runs.md) |
| Zoom, set axis limits or change colours | [Working with plots](plot-windows.md) |
| Compare or average several traces | [Line plots](line-plots.md) |
| Adjust a colour scale or take a line cut | [Heatmaps and cuts](heatmaps.md) |
| Explore a sweep of three parameters | [3D measurements](3d-measurements.md) |
| Plot S-parameters or other complex values | [Complex data](complex-data.md) |
| Differentiate, subtract a background or take an FFT | [Processing data](data-operations.md) |
| Watch a running experiment | [Live measurements](live-measurements.md) |
| Save a figure, a CSV file or part of a database | [Exporting](exporting.md) |
| Look up a shortcut | [Keyboard and mouse controls](controls.md) |
| Fix a problem | [Troubleshooting](troubleshooting.md) |

## What qPlot can open

qPlot reads QCoDeS `.db` files that keep their measurements in the main
database, which is what QCoDeS does by default. How a quantity is displayed
depends on how many parameters were swept to measure it:

| Swept parameters | Display |
| ---: | --- |
| 1 | Line plot |
| 2 | Heatmap |
| 3 | One 2D slice at a time, with a slider for the third parameter |
| 4 or more | No plot, but CSV export and statistics are available |

## Which version does this describe?

The **latest** version of these pages describes the current development version
of qPlot, which can be ahead of the newest release. In particular, 3D
measurements, complex data and plots that mix traces with heatmaps need qPlot
1.7 or later. To see which version you have, choose **Help → About qPlot**.
The [changelog](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/blob/main/CHANGELOG.md)
lists what changed in each release.

## Get help

If [troubleshooting](troubleshooting.md) does not solve your problem, report it
on [GitHub](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/issues).
Include your qPlot version and any error message.

To suggest a feature or help to improve qPlot, see
[Contributing](contributing.md).
