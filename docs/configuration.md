# Settings

## Change settings in qPlot

Choose **Settings → Preferences** on Windows, or **qPlot → Preferences** on
macOS. You can also press **Ctrl+,** (**Cmd+,** on macOS).

| Page | What you can change |
| --- | --- |
| **Application** | Theme, thumbnail size, refresh interval, confirmations and update checks |
| **Plots** | Text size, axes, cursor precision, complex data, and the appearance of new traces and heatmaps |
| **Files & export** | Default database folder, cloud download timeout, CSV filenames and copied image quality |
| **Performance** | Heatmap resolution, worker threads and how long unused data is kept in memory |

**Apply** saves your changes on all four pages and leaves the window open.
**Reset this page** puts the defaults back, but does not save them until you
select **Apply** or **OK**.

To reset everything, choose **Settings → Advanced → Reset all settings**. This
also closes the database and its plots, and cancels unfinished exports.

## Change settings from a terminal

Close qPlot first, then use `qplot-cfg` with qPlot's environment activated:

| Command | Effect |
| --- | --- |
| `qplot-cfg -dump` | Shows all the settings and where they are saved |
| `qplot-cfg -find user_preference.theme` | Shows one setting |
| `qplot-cfg -set_value user_preference.theme dark` | Changes one setting |
| `qplot-cfg -reset` | Resets all the settings |
| `qplot-cfg -version` | Shows the qPlot version |
| `qplot-cfg -info` | Lists the commands |

Put quotation marks around a value that contains spaces.

## The settings file

Settings are saved in `config.json`, in the `.qplot` folder in your home folder.
A `config.json.lock` file beside it is normal.

If you have several qPlot windows open from separate launches, each keeps the
settings it started with. Restart qPlot to see changes made in another.

### If the settings file cannot be used

A settings file can be damaged, or can come from a version of qPlot with
different settings. qPlot then renames it to `config.invalid.json`, starts again
with the defaults and tells you. It does not convert old settings, but you can
open the old file in a text editor and use it as a reference. If there is already
a file with that name, qPlot adds a number.

If qPlot cannot read the file at all, it leaves it alone and uses the defaults
until you restart. Check that you have permission to open the file and its
folder.

## All settings

Most of these are in **Preferences**. qPlot maintains some of them itself, such
as the recent files and column widths.

### Windows and run table

| Setting | Purpose | Default | Allowed values |
| --- | --- | --- | --- |
| `GUI.plot_frame_fraction` | Size of new plot windows. At `0.5` or more, each fills its space in the window grid. Smaller values leave a gap. | `0.47` | above 0 and below 1 |
| `GUI.main_frame_size` | Width and height of the main window when qPlot starts. | `[900, 700]` | exactly 2 items, each 1 to 16,777,215 |
| `GUI.preview_size` | Thumbnail size, in pixels. | `200` | whole number, 50 to 1000 |
| `GUI.run_table_column_widths` | Column widths in the run table. If empty, qPlot chooses them. | `[]` | empty or exactly 12 items, each 32 to 16,777,215 |
| `GUI.run_table_visible_columns` | Columns shown in the run table. | `["run_id", "measurements", "setpoints", "started", "status", "duration", "size"]` | unique run-table column IDs |

The column widths are in the order ID, Experiment, Sample, Measurements,
Setpoints, Name, Started, Completed, Status, Duration, Size and GUID.

### Files

| Setting | Purpose | Default | Allowed values |
| --- | --- | --- | --- |
| `file.default_load_path` | Folder first shown when you load a database. If blank, the usual one for your computer. | `""` | any string |
| `file.last_testdata_csv_directory` | Folder last used for test-data CSV files. Kept up to date by qPlot. | `""` | any string |
| `file.recent_file_paths` | Recently opened databases, newest first. Kept up to date by qPlot. | `[]` | at most 10 unique strings |

### Appearance and behaviour

| Setting | Purpose | Default | Allowed values |
| --- | --- | --- | --- |
| `user_preference.csv_filename_format` | Suggested CSV filenames. `current` uses the run ID and measurement, and `qcodes` uses the run ID and GUID. | `"current"` | `current` or `qcodes` |
| `user_preference.show_source_annotation` | Show the database and run details above plots and in exported figures. | `true` | `true` or `false` |
| `user_preference.cursor_significant_figures` | Significant figures in the cursor coordinates. | `6` | whole number, 1 to 17 |
| `user_preference.complex_1d` | How complex line plots are first shown. | `"imag_vs_real"` | `magnitude`, `phase`, `real`, `imag`, `imag_vs_real` |
| `user_preference.complex_nd` | How complex heatmaps and 3D measurements are first shown. | `"magnitude"` | `magnitude`, `phase`, `real`, `imag` |
| `user_preference.font_size` | Size of the axis labels, tick numbers and colour scales in plots, in points. | `10` | whole number, 6 to 36 |
| `user_preference.plot_tile_rows` | Rows in the grid used to arrange plot windows. | `2` | whole number, 1 to 10 |
| `user_preference.plot_tile_columns` | Columns in that grid. | `3` | whole number, 1 to 10 |
| `user_preference.colorbar_width` | Width of the colour bar, in pixels. | `15` | whole number, 1 to 500 |
| `user_preference.axis_tick_width` | Line width of the axes and tick marks. | `2` | 0.5 to 10 |
| `user_preference.axis_major_tick_count` | Approximate number of labelled ticks on each axis. | `3` | whole number, 2 to 10 |
| `user_preference.confirm_incompatible_axes` | Warn before adding data whose axes have different names or units. | `true` | `true` or `false` |
| `user_preference.theme` | Appearance of the program. | `"light"` | `light`, `dark`, or `pyqt` |
| `user_preference.bar_colour` | Colour map for new heatmaps. | `"viridis"` | any string |
| `user_preference.trace_colour` | Colour of new traces. | `"#1f77b4"` | `#RRGGBB` hex colour |
| `user_preference.trace_line_width` | Line width of new traces, in pixels. | `2` | 0.5 to 15 |
| `user_preference.trace_line_style` | Line style of new traces. | `"Solid"` | `Solid`, `Dash`, `Dot`, or `Dash Dot` |
| `user_preference.bar_colour_excluded` | Colour maps to leave out of the list, by exact name. | `[]` | any strings |
| `user_preference.bar_colour_excluded_prefixes` | Colour maps to leave out of the list, by the start of the name. | `[]` | any strings |
| `user_preference.confirm_close` | Ask before quitting qPlot. | `false` | `true` or `false` |
| `user_preference.confirm_close_all` | Ask before closing all plots. | `true` | `true` or `false` |
| `user_preference.auto_plot` | Open new runs automatically as they appear. | `false` | `true` or `false` |
| `user_preference.copy_plot_image_resolution` | Quality of plots copied as pictures. | `"screen"` | `screen`, `dpi_300`, or `svg` |
| `user_preference.default_refresh_rate` | Time between automatic refreshes, in seconds. `0` turns them off. | `1` | 0 to 10,000 |

### Performance

| Setting | Purpose | Default | Allowed values |
| --- | --- | --- | --- |
| `runtime_settings.max_threads` | Number of tasks that can load and process data at once. | `4` | whole number, 1 to 999 |
| `runtime_settings.max_full_heatmap_points` | Heatmaps with more points than this are loaded at reduced resolution. | `2000000` | whole number, 1 to 2,000,000,000 |
| `runtime_settings.max_heatmap_grid_cells` | Number of cells in a heatmap loaded at reduced resolution. | `250000` | whole number, 1 to 2,000,000 |
| `runtime_settings.del_grace_period` | Time to keep data in memory after its plot is closed, in seconds. | `10` | 0 to 300 |
| `runtime_settings.cloud_sync_timeout` | Time to wait for a cloud file to download, in seconds. | `120` | 1 to 3600 |

### Updates

| Setting | Purpose | Default | Allowed values |
| --- | --- | --- | --- |
| `updates.check_on_launch` | Check for a new version when qPlot starts, at most once a day. | `true` | `true` or `false` |
| `updates.include_prereleases` | Include pre-release versions in the check. | `false` | `true` or `false` |
| `updates.last_check` | When qPlot last checked, as a Unix timestamp. Kept up to date by qPlot. | `0` | 0 to 253,402,300,799 |

## Use settings from Python

```python
from qplot import config

settings = config()
settings.update("user_preference.theme", "dark")
settings.dump()
```

## Adding config keys

This section is for developers. To add or change a key:

1. Update `src/qplot/configuration/config_schema.json`. It is the only
   definition of the keys, their defaults and their limits.
2. Update the code that reads or writes the key.
3. Update `tests/configuration/test_config.py` and any affected window tests.
4. Update the table on this page.

Keep to the existing two levels, `section.name`. The `config.get()` and
`config.update()` helpers depend on them.
