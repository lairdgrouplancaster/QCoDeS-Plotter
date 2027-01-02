# Changelog

All notable user-facing changes are recorded here.

## Unreleased

## 1.7.2

If you used qPlot 1.7.1 for analysis or to prepare figures, some results
may need checking. **The original measurements in your QCoDeS database
are unchanged.** The errors affected what qPlot displayed or calculated,
including some figures and processed data exported from plots.

### Results from 1.7.1 that may need checking

Reopen the original runs in 1.7.2. Check the axes, units and processing,
then repeat the affected calculations and compare them with your previous
results. Replace any figures or exported columns that have changed. For a
live run, compare the same part of the sweep.

#### Figures, cursor readings and cuts

- **Reverse axis with a second axis.** Check figures where two datasets
  shared one axis but used different scales for the other. A trace or
  heatmap could be drawn backwards against the shared scale. A peak at
  0.5 V could appear at 3.5 V on a reversed 0–4 V axis even though the
  cursor still said 0.5 V. This also affected exported figures and datasets
  moved to a second axis after reversal. All datasets now follow the
  direction of the axis they share.
- **Numbers copied by eye.** The cursor readout could lose digits or an
  exponent without warning. For example, `5.20000e-01` could look like
  `5.20000`. Check values transcribed from heatmaps, slices and line plots,
  especially in small windows or with long labels. This also affected
  1.7.0. Hover over the readout to see the complete number.
- **Hidden heatmaps.** The first heatmap remains the reference for the
  cursor and cuts even when hidden. If its grid changed while hidden,
  for example as a sweep grew or after **Swap X/Y**, the cursor could
  report a different cell from the one under the pointer. Show the
  reference map, check the coordinates and repeat any **H** or **V** cuts
  and exports made from them.
- **Downsample** was off by default. With **Peak** or **Mean**, an
  incomplete group at the end of a trace could disappear, taking the
  newest reading, a switching event or the last FFT bin with it. **Peak**
  could also place an extremum at the middle of its group, a large shift
  on some uneven sweeps. Check the figure with **Downsample** off. These
  drawing errors did not remove samples from line CSV files.
- **Zoom and axis limits.** After an interrupted axis swap, zooming could
  load the wrong region of a large map. Check the extent of the loaded grid
  and the fixed coordinate of each cut before exporting again. Cut markers
  now follow the accepted cut. Very close values could also look identical
  on logarithmic axes or colour scales. qPlot now preserves the distinction
  where possible and explains when it cannot draw the data reliably.

#### Calculations and exported values

- **Phase averages.** A trace average, selection mean, mean over a region
  of a slice or thumbnail could give 0° for +179° and −179°. The mean
  direction is 180°. If the directions cancel, the mean is undefined.
  Recheck averages near the wrap and regions containing opposing phases.
  **Mean** downsampling could make the same error and now leaves wrapped
  phase traces at full resolution. Averaging complex readings before
  taking their phase is a separate calculation. Subtracting row or column
  means still uses arithmetic means.
- **Large counts and small differences.** Check averages of repeated
  readings, reduced maps, mean cuts and their CSV files when the variation
  is small compared with the offset. Single counts or fractional differences
  could be lost. Equal readings averaged in different group sizes could
  acquire a small false gradient. Grouping measured setpoints by the planned
  sweep shape could also lose individual steps. Check the coordinates as
  well as any derivative calculated from them.
- **Subtract Mean** could lose small steps on a large background. One
  missing reading could blank the whole trace. The mean now uses the
  available readings and leaves a gap at a missing point.
- **Limits after processing.** If you applied **Limit Minimum** or
  **Limit Maximum** after a derivative, then swapped axes, the old limit
  could clip a slope in different units. Changing the component of a
  complex measurement could have the same effect. Check the quantity, units
  and order of operations. qPlot now blocks changes that would apply a
  limit to a different quantity. To swap axes on an ordinary line plot,
  remove the limits, select **Apply/Refresh** and swap. Set the limits
  in the new units and apply them again.
- **Line transforms.** With an infinite setpoint, **dy/dx** and **Y vs. Y'**
  could show a zero slope where none could be calculated. They now leave
  a gap. Check transformed CSV files as well as plots.
- **Power Spectrum (FFT).** Recheck the zero-frequency term and weak
  components, especially for unevenly spaced data or a large background.
  Rounding and the treatment of the mean during interpolation could change
  the spectrum and its CSV export. **Subtract Mean** removes the mean of
  the acquired readings. Interpolating onto an even grid can still leave
  a non-zero mean on that grid.
- **Max Traces** could bring a hidden trace back into view and into
  **Average**. **Forget hidden traces** could leave a trace available to
  the cursor and CSV export even though later transforms no longer reached
  it. Check which runs contributed and whether each column had the intended
  processing. **Max Traces** now respects your selection in **Plot settings**.
  **Forget hidden traces** has been removed from the menu.

### Plot CSV headings have changed

With **Descriptive headers** selected (the default), plot CSV and TSV
headings now identify the applied operations. They can also include fixed
cut coordinates, details of the grid and, for runs from different databases,
database paths. Slice exports have separate columns for processing and,
where applicable, the complex component.

**If a script looks up columns by name**, test it on a new export and
update the names it expects. Clear **Descriptive headers** for shorter
names. Check for local paths before sharing a file. These heading changes
apply to plot exports. You can still export the raw measurements from the
run list.

### Working with plots

- Edits in **Data operations** take effect when you select **Apply/Refresh**.
  A refresh uses the last settings applied successfully. During a calculation,
  or if it fails or is cancelled, the plot and its export retain the previous
  result. Titles and annotations identify the processing applied to each
  source. A live cut has its own operations and excludes those of the
  parent heatmap.
- Map and cut descriptions distinguish averaging at a single position
  from combining different positions in a bin or inferring groups of
  setpoints. A plot export uses the loaded grid, which may cover only
  part of a large map.
- 3D and array measurements with a missing scalar can now open with an
  empty cell. Newly added maps show the name and unit on their axes.
  Removing the last map from a line plot disconnects its colour scale.
  A detached volume cut can no longer take over the selection.
- **Peak** now draws each extremum at its recorded position and includes
  the final group. Traces with gaps stay at full resolution.

Mean downsampling now includes the end of every line and keeps close levels apart. Panning and zooming with Mean is slower on lines of about a million points or more. Peak is not noticeably affected.

### Databases and live measurements

- qPlot checks for replacement or overwriting of an open database. If it
  cannot verify that the write-ahead log belongs to a replacement, it warns
  that recent readings may be missing. Check warnings on the plot and the
  export receipt. Ask the measurement owner for a verified standalone copy.
  Keep the original database and its companion files together. qPlot refuses
  databases with multiple hard links.
- **Export selected runs as database** checks both the run number and
  unique identifier of each selected run, so a reused number cannot
  silently select a different measurement. Skipped files stay excluded
  when you review a batch CSV export.
- Automatic live refresh requires a local database in write-ahead logging
  (WAL) mode. For a rollback-journal database, press **F5** when the writer
  is idle. With automatic refresh enabled, monitoring resumes when QCoDeS
  switches to WAL. Several large maps can take longer to update than the
  refresh interval.
- **Running (unknown)** means qPlot has no reliable total for the run.
  If a plot warns that a source has stopped updating, it still shows the
  last data received. Press **F5** and check that the warning clears before
  using the result.

### Installation

qPlot supports standard CPython 3.12–3.14 on Windows x64 and macOS
(Apple silicon and Intel). It requires QCoDeS 0.54.0 or later and works
with NumPy 2.6. The native reader remains at 1.0.2.

## 1.7.1

### Highlights

- qPlot now has an optional desktop launcher, with icons for `.db`,
  `.db-wal` and `.db-shm` files. You can set qPlot as the default
  application for opening `.db` files.
- Support for complex-valued measurements and for exploring 3D
  measurements as a sequence of heatmaps.
- Improved documentation, now at [qplot.readthedocs.io](https://qplot.readthedocs.io/).
  This is still AI-written, but coverage is much better and more
  selective than previously.
- Numerous improvements to the user interface, especially to setting
  axis limits by minimum/maximum or centre/span.
- Faster plot loading and run table population.
- A thorough (though not exhaustive) AI-assisted review of qPlot's
  architecture, resulting in numerous improvements and bug fixes.
- qPlot now requires Python 3.12 or later.
- By default, qPlot now tells you when an update is available.

---

*The detailed release notes for 1.7.1 below were generated by AI.*

You can now explore a 3D measurement one slice at a time, compare a frozen
slice with a live scan and plot the signal along the depth axis. For complex
measurements, switch between magnitude, phase, real and imaginary components
without losing the original samples. You can also plot the imaginary part
against the real part for 1D sweeps.

**Upgrading from 1.6** requires standard CPython 3.12–3.14. If you use
Python 3.11, create a new environment with a supported Python version.
Installing `qplotter==1.7.1` also installs the matching `qplotter-native==1.0.2`
wheel on supported platforms.

**If you process plot CSVs in a script**, check the column headings. They
now include run numbers, quantities and units by default. Clear
**Descriptive headers** in the export dialog to keep the previous headings.

**Check your preferences after upgrading.** qPlot keeps compatible settings.
If a file contains removed settings or fails validation, qPlot backs it up
as `~/.qplot/config.invalid.json` or a numbered copy and restores the current
defaults. If the backup fails, qPlot starts with defaults in memory and shows
a warning. See [settings recovery](docs/configuration.md). This affects
preferences only.

### Measurement corrections

- FFT now checks individual sample intervals and accumulated timing drift.
  It labels linearly resampled spectra in the plot and transformed CSV, and
  rejects intervals that suggest missing or clustered samples. Check suspect
  peaks against the recorded timestamps, especially near the Nyquist frequency.
- **Average** matches visible traces at the same physical coordinates. It
  also aligns an exactly reversed sweep if its coordinates are strictly
  monotonic. Hidden or transparent traces no longer affect the curve.
  The source strip identifies contributors. Plot CSV keeps the selected traces
  in their original sweep orders.
- Lines and cuts preserve recorded gaps. Reduced heatmaps respect the
  measured extent and physical cell boundaries. Each finite grid cell
  contributes equally to a reduced preview pixel, even when different
  rows have missing values.
- Cursor readings, units and cut markers stay with their source data.
  Incompatible axis links pause. New navigation takes precedence over a pending
  layout change, including on secondary axes.
- A zoomed heatmap checks the final extent when a live scan ends.
  Wait for updates to finish and clear any source warning before exporting.
  A plot can still show the last successful reading while an update has failed.

### Performance

- qPlot reduces the work needed to draw large previews, align repeated
  traces and resample long sweeps for FFT.
- On Windows x64 with CPython 3.14, the median time to first display fell
  from 76 to 23 seconds in two fresh launches per build. We compared a
  completed synthetic 1,500 × 1,500 scan before and after the two reader
  optimisations. Of 500 × 500 display cells, only 2,951 needed exact sums.
  qPlot can now request just those readings in a second pass and check
  common message sizes faster.
  Results depend on the data and machine. A grid with many mixed-sign cells
  can still require every reading again.

### Added

- Plot complex QCoDeS measurements using persistent magnitude, phase, Re or Im
  preferences, with Im vs Re also available for 1D traces. Cursor readouts retain
  the original complex samples. Matching thumbnails and previews carry a ℂ badge.
- Drag all highlighted measurement thumbnails into a plot together, in display
  order, including selections spanning multiple runs.
- Combine 1D traces, 2D heatmaps and one 3D measurement in a plot window, in
  any insertion order. Slice controls appear with the volume and affect only
  that dataset. Removing it preserves the remaining plots.
- Add symmetric colour limits around zero to the shared 2D/3D colour-scale dialog,
  including mirrored manual endpoint edits. Keep 3D colour scope controls in sync
  between the toolbar and dialog.
- Plot real-valued 3D QCoDeS measurements as selectable 2D slices. Choose X/Y
  parameters, step by index or coordinate, retain zoom and selections, and use
  shared whole-volume, per-slice or locked colour limits.
- Extract horizontal, vertical and depth cuts from processed slices or raw
  data, pin H/V cuts, and plot a marquee region's mean versus depth with coverage
  counts. Freeze a processed slice into an independent 2D comparison plot.
- Keep the selected coordinate during live acquisition, optionally follow the
  latest acquired plane, and include slice/cut provenance in plot CSV exports.
  Volumes use a cancellable private index and bounded plane cache; source
  database protections are unchanged.

### Changed

- Rewrite the user documentation, now published at
  [qplot.readthedocs.io](https://qplot.readthedocs.io/). The single-page user
  guide is split into a tutorial, task pages and a reference.
- Remove the separate limit on the length of each side of an aggregated
  heatmap grid. The total cell budget, **Maximum heatmap grid cells**,
  now determines the limit, allowing long, narrow scans to retain
  more detail.
- Limit `runtime_settings.max_heatmap_grid_cells` to 2,000,000 in the settings
  file, matching the limit already enforced by Preferences and when plotting.
- Heatmap thumbnails and previews no longer interpolate across gaps.
  Pixels with no finite contribution appear grey, including the unmeasured
  end of an interrupted sweep when its extent and direction are known.
  Sampling and reduction can still hide narrow peaks or gaps.
- Draw non-uniform heatmap axes, such as log-spaced sweeps, at their physical
  widths, as in the plot. This applies to snapshot fallback and plot-derived
  thumbnails and previews once an axis has reached its planned extent, and to
  live-session thumbnails when every sampled row or column has a coordinate.
  An axis that is still being swept is drawn in index order.
- Snapshot fallback thumbnails of larger runs keep each setpoint in its own
  cell, rather than binning nearby setpoints together, when an axis's distinct
  values fit in the preview grid.
- Use the same viridis colours in every heatmap thumbnail and preview. Snapshot
  fallback and plot-derived thumbnails change colour slightly.
- Bin clearly separated read-back coordinates using the run's planned heatmap
  shape, including for log-spaced and incomplete sweeps. qPlot checks for
  collisions before applying the usual display limits. The resolution report
  identifies binning, and plot CSV export explains when it uses bin centres.
  Small snapshot fallback previews use the same checks.
- Use the planned heatmap shape for large snapshot thumbnails and previews
  when read-back values jitter around distinct setpoints. This removes false
  gaps while keeping missing measurements visible.
- Keep cuts from zoomed heatmaps within the loaded region. Identify zoomed,
  binned and sampled cuts in the title and individual cut exports.
- Open complex measurements faster by reading small complex values together
  in bounded groups.
- Give plots stable numbered titles and compact status feedback in the macOS
  title area or Windows menu bar. Use the main window's **Refresh every**
  control for the run table and all live plots; its refresh button updates both.
- Include at least two 3D datasets and small 1D/2D complex S11, S21 and S12
  datasets in every packaged synthetic database template. CSV instructions now
  declare parameter types; generated sizes remain close to the filename target.
- Remove the redundant heatmap resolution text from the coordinate toolbar;
  downsampled plots retain their warning button and details dialog.
- Make plot source annotations selectable and copyable. Add compact 3D cursor
  readouts with depth, coordinate tooltips and stable, dataset-sized index fields.
- Raise the application minimum to Python 3.12. Standard CPython 3.12–3.14
  remains supported; Python 3.15 awaits dependency wheels and native-reader
  validation. The new native wheels retain the `cp311-abi3` ABI and SQLite pin.
- Make preview tooltips easier to scan with bold parameter names and each
  setpoint on its own line below "A vs".
- Enable snap-to-trace by default and make it available for traces over heatmaps.
- Compact cursor coordinates into `[nx, ny] (vx, vy, vz)` with monospaced,
  fixed-width numeric fields.

### Fixed

- Require PyQt6-sip 13.13.2 or later to fix a small memory leak when
  drawing heatmaps on Windows.
- Keep **Setpoints**, metadata values and their expansion arrows legible in the
  selected row. They now use the same text colour as the rest of the row,
  including under the pointer.
- Draw an interrupted heatmap whose slow (or fast) sweep runs downwards at the
  correct end of its planned extent in snapshot fallback thumbnails and
  previews. When a sweep's direction cannot yet be determined, the preview
  shows only the acquired extent on that axis.
- Keep the selected run selected when qPlot discards a cached copy of its data
  because the database's SQLite sidecar files changed, for example when a
  writer starts a transaction. **Plot** and **Export CSV…** no longer ask for a
  Run ID while the run is still shown in the Run field and the run table.
- Stop repeated **Database Load Failed** dialogs when you plot an open run
  again or add it to another plot after the database's SQLite sidecar files
  change. This can happen when a writer starts a transaction. As with
  **Refresh**, qPlot closes all plots from that database and reloads it.
  You can plot the run again once the reload finishes.
- If a plot cannot start, qPlot shows **Plot could not start** once and waits
  for you to retry. Use **Refresh plot** or **Refresh runs and live plots**.
  A plot also warns you if a hidden source stops updating.
- If qPlot cannot draw a plot, it shows **Plot display failed** once and
  stops reloading, even while the measurement is running. Use **Refresh plot**
  to retry.
- Prioritise the selected run when checking large scans. Keep pending counts
  and sizes legible when hovering over a selected row.
- Verify completed 2D spectra acquired in equal, non-overlapping bands and
  show their previews in frequency order. When a long axis exceeds the
  coordinate memory limit, preserve the individual settings on a short axis
  where the display budget allows.
- Keep the run thumbnail and preview labelled **3D** when taking a cut
  or freezing a slice.
- Restore missing previews from opened plots and recognise wide 2D sweeps
  that reverse direction on alternate rows. The Setpoints column shows
  **Pending** while qPlot checks a count and **Unknown** if it cannot verify it.
- Average complex heatmap readings before computing phase or magnitude.
  Keep the full measured extent when an axis reduces to one bin and reload
  the grid after navigation in a linked plot.
- Keep a zoomed live heatmap at the selected resolution during refresh. Plot
  CSV exports no longer switch briefly to the averaged grid for the whole scan.
- Keep the selected row or column when opening a cut from a frozen slice menu.
- Align a lone right-axis trace with the plot, allow earlier added traces to
  be removed and restore the right-axis range after cancelling an axis swap.
- Make the Windows upgrade command work in PowerShell with spaces in the
  Python installation path.
- Keep the Windows run list responsive while QCoDeS rapidly flushes points
  during a measurement. The reader still checks both read-only handles and
  validates the database and its sidecars before returning results.
- Leave space above and below the plot progress bar while keeping its
  percentage legible.
- Keep live and frozen cut calculations unchanged when swapping the displayed
  axes until you select **Apply**.
- Keep complex thumbnail plot actions available, report proven setpoint counts
  for independently stored measurement grids, and name both the incoming
  dataset and target plot in incompatible-axis warnings.
- Describe full-resolution database reads as points rather than sampled points,
  and retain the selected 3D depth coordinate when the pointer leaves the plot.
- Use declared setpoints for full-dataset statistics of inferred QCoDeS
  measurements. Numeric inference inputs no longer replace or swap the reported
  axes, and text or complex inference inputs no longer prevent statistics.
- Refuse full-dataset statistics for complex measurements or setpoints and for
  finite values or summaries outside the display range, instead of silently
  discarding imaginary components or displaying misleading infinities or zeros.
- Distinguish an exactly cancelling mean from a nonzero mean that underflows to
  zero, reporting unsupported statistics explicitly while retaining valid zero
  means and recorded sample precision.
- Keep heatmap-cut colour changes safe before data arrives or after a failed or
  empty load. During an axis change, recolour the existing cut and marker using
  their committed axes until the new data is ready.
- Keep source heatmap markers at the committed cut position while cut axes are
  changing, preserving merged traces and correct rollback after cancellation.
- Explain when marquee-selection means or standard deviations are outside the
  display range, including in copied statistics, instead of reporting false zeros.
- Preserve configured clipping-limit precision for extended floating-point
  measurements, keeping subsequent derivatives and CSV exports correct.
- Close plots published by Auto-plot or pending loads while a close confirmation
  is open, before Close Database releases their readers and dataset handles.
- Cancel plot requests already queued when Close All is accepted, including
  Auto-plot requests, while preserving later explicit plots and new acquisitions.
- Keep plot-launch profiling responsive when a small or cached preceding run
  completes without capture steps; report unavailable requested stages promptly.
- Protect existing databases and sidecars from documentation screenshot outputs,
  including output paths that link to measurement files.
- Close a cut's Custom Color dialog when its plot closes or a replaced database
  invalidates the source, without applying a new colour to the retired cut.
- Keep valid visible samples in descending, reversing and phase-map traces when
  Clip to View is enabled, preserving acquisition order and full CSV data.
- Plot the selected measurement when Return, keypad Enter or Ctrl+Return is
  pressed after typing a run ID, while still cancelling genuinely stale requests.
- Preserve averaging, downsampling, clipping, opacity, grids and trace limits
  when removing the primary dataset from a merged plot, recomputing its average
  from the remaining traces.
- Keep the current run selection and its preview, CSV and plot actions correct
  when an earlier thumbnail launch finishes after a different run is selected.
- Keep overview, metadata, raw-details and station-snapshot copy menus working
  when live refresh replaces their rows while the menu is open, including
  keyboard shortcuts.
- Preserve selected Overview cells when opening their context menu, so Copy
  Selection includes the complete selection.
- Close marquee menus when their plot or source is retired, preventing stale
  actions from reopening statistics for a closed plot.
- Preserve FFT amplitudes for uneven, closely spaced timestamps and other
  floating-point coordinates with a large common offset.
- Preserve small FFT signals when coordinate rebasing or uniform-grid rounding
  moves a target within a narrow recorded interval, including cancellation and
  targets that cannot be represented exactly as floating-point numbers.
- Dismiss run-list menus when their selection or database is replaced, so an
  old menu cannot silently launch a different measurement.
- Prevent stale Window-menu actions from showing retired plots, including
  Minimize, Maximize and Full Screen after automatic source replacement.
- Keep ready heatmap layers renderable while a promoted primary plot loads or
  retries, using shared colour limits that preserve manual ranges and include
  the first primary data even when automatic colour refresh is disabled.
- Close native plot-control menus with retired plots and ignore delayed copy,
  PDF and export actions, avoiding stale clipboard images and callback errors
  after database replacement.
- Preserve finite FFT amplitudes when resampling uneven coordinates would
  overflow or underflow an intermediate interpolation slope, without slowing
  large sweeps with a per-sample exact-arithmetic fallback.
- Preserve fractional values typed into Appearance line-width, dot-size and
  marker-size controls, including commits by Return, Tab or changing selection.
- Preserve unrelated styles and axis assignments when changing one Appearance
  property across selected traces or heatmaps, including independent opacity
  and visibility and the intended dots/markers toggle behaviour.

This release introduces no settings migrations.

## 1.7.0 — Unpublished

Package validation stopped the release before either package reached PyPI.
Version 1.7.1 contains the same application and native reader.

## 1.6.2 — 2026-10-22

This bugfix release improves measurement correctness, live viewing and plot
lifecycle reliability. The native dependency remains `qplotter-native==1.0.1`.

### Fixed

- Load inferred QCoDeS parameters and missing ancillary array cells, preserving
  recorded samples across previews, plotting, incremental refresh and raw CSV.
- Handle singleton and empty array acquisitions consistently, including planned
  scan shapes, and check expanded memory requirements before allocating them.
- Preserve extended floating-point and integer precision in derivatives, FFTs,
  clipping, centering, statistics, heatmaps, previews and CSV exports.
  Honor finite clipping bounds on float16/float32 measurement arrays.
- Preserve axis meaning and source ownership during mixed-plot promotion,
  cut refresh and drag-and-drop; refresh retained sources while paused and
  cancel pending work when its target window closes.
- Avoid Qt callback errors when reassigning axes on a clipped trace, and clear
  obsolete omission warnings when live metadata becomes available again.
- Honor accepted reader cancellation and delayed helper cancellation without
  publishing stale results or unnecessarily retiring healthy readers.
- Refresh live-reader schema descriptions when QCoDeS adds metadata, so newly
  acquired runs expose their current columns without missing data or query errors.
- Protect measurement files from diagnostic-log reuse and synthetic generation
  side effects; report malformed generator inputs and profiling failures cleanly.
  Retire benchmark plot windows before Qt application teardown.
- Allow qPlot to start when the diagnostic log path contains a symlink loop.

### Compatibility and validation

- Standard QCoDeS main-database storage remains supported. Runs using the
  optional separate-per-dataset storage backend are refused before opening
  their measurement files, since safe multi-file live viewing is not implemented.
- Main databases, WAL files and rollback journals remain physically read-only.
  Only the pinned native reader may modify the exact colocated SHM file.
- Add regression coverage and independently reviewed fixes documented in
  `BUG_HUNT.md`. No legacy settings migrations are introduced.

## 1.6.1

This patch release improves live acquisition viewing and release validation.

### Fixed

- Restore Auto-plot in trusted live mode. Newly detected runs open automatically,
  and enabling Auto-plot opens the newest incomplete run. Requests survive
  selection changes and refreshes, retry while run metadata becomes available,
  and cancel when Auto-plot is disabled, the database changes, or qPlot closes.
- Reduce unnecessary WAL coordination overhead that could cause deferred QCoDeS
  writes to fail with `SQLITE_BUSY` during live viewing. Existing database
  protections remain enforced.
- Display the main window title as `qPlot - <version>` without a duplicated
  application-name suffix.
- Correct editable-install validation for source checkouts without generated
  build metadata.

### Maintenance

- Release the native-reader fix as `qplotter-native==1.0.1`, installed
  automatically by the application's updated dependency pin.
- Add a workflow to revalidate published releases against their original
  artifacts, retaining each release's original native dependency pin.
- Update live-reader, Auto-plot, and release-validation documentation and add
  README badges.

## 1.6.0

### Highlights ###

- More improvements in handling large databases and datasets.
- Multiple heatmaps and traces can share the same plot window.
- Program now installs as a PyPi distribution for the first time, instead of via GitHub source tags.
- Numerous small improvements to the UI.
- Numerous bugs found by Codex Astra have been fixed. In particular, Codex now claims to rigorously enforce the rule that the database will never be modified by `qplot`. After about 30 rounds of automated bug searches, the last two rounds uncovered no bugs.
- To implement this database safety, the installation contains a small C extension 'qplotter-native' for reading live databases through SQLite.

### Main changes since 1.5.0

(Everything in this section is AI-generated)

- Read supported local QCoDeS databases live without copying the whole
  database. Main database, WAL, and rollback-journal handles remain physically
  read-only; SQLite may update only the exact colocated SHM coordination file.
  Reader work is bounded and cancellable.
- Load run metadata, thumbnails, previews, and explicit plots progressively,
  prioritising selected and visible runs. Show clearer plot-loading progress
  and keep cancellation, database switching, and shutdown responsive.
- Combine line traces and heatmaps in one plot, with axis-aware drag-and-drop,
  shared appearance controls, and source annotations included in exports.
- Add system printing, configurable heatmap display grid limits, optional saved
  run-table columns, plot tiling, cursor precision, and version/build information
  in Help -> About qPlot and the main window title.
- Improve QCoDeS variable-shaped array support, missing-data handling, numerical
  precision, native transforms, averaging, autoscaling, and live run refresh.
  Reject drawing ranges that cannot faithfully represent recorded values.
- Fix CSV alignment and precision, standalone-measurement exports, SVG output,
  and PDF publication. Strengthen protection against auxiliary outputs
  overwriting database files and against blocking special-file inputs.
- Split the application into `qplotter` and the separately versioned
  `qplotter-native==1.0.0`. Supported installations use prebuilt native wheels
  without a compiler; imports and commands remain `qplot`. Release validation
  covers CPython 3.11-3.14, Windows x64, macOS ARM64/Intel, and headless Linux
  x86_64. Windows and macOS remain the supported desktop platforms.
- Strengthen application/helper shutdown and settings recovery, and save
  configuration changes transactionally.

### Upgrading

- Older or incompatible settings are reset to current defaults. Settings
  migration is not supported.
- The old `qplot` distribution and `qplotter` share imports and commands and
  must not coexist. Prefer a fresh virtual environment, or follow the removal
  and reinstall instructions in `docs/distribution.md`.
- This entry is draft release text. Publication still requires the tagged
  release workflow and all validation gates; this PR does not publish packages.

## 1.6.0b3 - Unreleased

### Added

- Combine line traces and heatmaps in one plot, with axis-aware preview drops
  and a shared Appearance dialog. Removing the original dataset promotes a
  remaining source while retaining the plot's appearance and state.
- Identify plotted databases, run IDs, and parameters in a shaded annotation
  strip included in exports. A saved Show source annotation preference controls
  visibility and is enabled by default.
- Add saved plot-tiling and cursor-precision preferences, and limit the graph
  font-size preference to graph text.
- Add Help -> About qPlot with the running version, source commit and local
  changes, plus commit and PR provenance in CI-built application packages.
- Split pure-Python application distribution `qplotter` from native reader
  distribution `qplotter-native`, retaining the qPlot name, `qplot` imports and
  commands. Ordinary and editable application installation use prebuilt native
  wheels without a compiler. Preserve the pinned APSW/SQLite ABI and database
  protections; native source builds remain an explicit developer workflow.
- Add validated native-first PyPI Trusted Publishing and compiler-free
  installation/startup/live-reader acceptance across supported platforms.

### Changed

- Consolidate plot feedback and loading progress in the refresh toolbar, with
  accurate initial point counts and stable cursor readouts.
- Clarify refresh controls and incompatible-axis confirmations.
- Load and refresh explicit plots through the trusted, physically read-only
  reader without copying the whole database. Small runs can open while a large
  run is loading, including with a single processing thread.
- Speed up large heatmap loading with bounded reader validation and larger
  bounded summary and aggregation batches. Preserve measurement precision,
  cancellation, live acquisition, and existing downsampling.
- Show two-stage plot-loading progress and elapsed time through rendering.
- Clarify full-resolution and downsampled heatmap dimensions, explaining when
  exact source dimensions are not retained during downsampling. Right-align
  resolution information while keeping cursor coordinates left-aligned.

### Fixed

- Preserve coordinate ownership, drawing order, native transforms, and specific
  FFT validation messages when combining or replacing plot sources.
- Stabilize GUI test waits and release plot windows and background workers
  during teardown.

## 1.6.0b1 - 2026-09-28

### Added

- Add a complete trusted live-reader boundary that uses SQLite's
  real WAL index and native locking without copying the selected QCoDeS
  database. Main, WAL, and rollback-journal handles remain physically read-only;
  only SQLite's exact colocated SHM coordination file may be updated. Operations
  are bounded, cancellable, and identity-bound. The existing snapshot reader is
  retained for the narrow Stage 4 fallback and explicitly deferred consumers.
- Isolate the trusted live reader in a persistent, explicitly spawned helper
  process. Startup and job IPC is bounded and versioned, with conservative
  allocation preflight and exact query-batch result cardinality. Monotonic
  generation-bound cancellation, a closing gate, bounded exit cleanup with a
  daemon fallback, unreaped-process quarantine, and source-bound fresh-process
  recovery prevent stale or failed work from leaking into a later job. Stage 4
  consumes this non-Qt infrastructure without weakening its failure taxonomy.
- Add a Qt-independent application read broker that owns one persistent trusted
  helper for an accepted database, serialises bounded fixed-query work, and
  publishes the basic run list before progressively filling metadata. Selected
  runs are promoted ahead of visible rows and the remaining table, later commits
  are detected through the same helper, and cancellation, database switching,
  and shutdown stay off the GUI thread.
- Make database loading, run-list refresh, progressive run metadata, and the
  selected run's bounded Raw key-value, Metadata, and Snapshot views use
  trusted live access first. Selected detail is ephemeral and fenced by the
  exact selection, helper, source, and database generations; it is neither a
  QCoDeS `DataSet` nor a retained derived-cache entry. The legacy
  access probe and snapshot fallback are used only when the native backend is
  genuinely unavailable or the source or filesystem is explicitly unsupported;
  trusted-session failures are never converted into fallback or silently
  replayed.
- Remove eager QCoDeS DataSet loading from ordinary selection in every access
  mode. Snapshot-fallback ordinary selection is basic-only and starts no
  selected-detail worker or additional selected-detail snapshot; rich fallback
  detail remains deferred. Fallback metadata and retained preview paths can
  still create private snapshots. DataSets remain exclusive to explicit plot
  and CSV actions.
- Add the Stage 5B trusted derived-work backend. A Qt-independent single-claim
  coordinator executes the Stage 5A `(run tier, work kind, stable index)`
  schedule: metadata (and ephemeral detail), thumbnail, and preview for the
  selected run; then metadata for all visible runs, their thumbnails, and their
  previews; then the same three lanes for remaining runs. It
  captures immutable result prefixes through the persistent trusted helper,
  renders bounded deterministic metadata and PNG payloads, and uses a verified,
  atomic, size-bounded application cache. Active appends are coalesced so a
  captured prefix can publish before its newer revision is scheduled.
- Connect Stage 5B to the trusted Qt presentation path through one owner-thread
  Stage 5C bridge. The cheap run list remains first, then derived metadata,
  selected detail, dimensions, run-table thumbnails, and selected-run previews
  populate in tier-first order: selected metadata/thumbnail/preview, visible
  metadata/thumbnail/preview lanes, then the equivalent remaining lanes. Queued
  wakeups and viewport changes are coalesced, PNG decoding and widget mutation
  stay on the GUI thread, and stale database, run, format, helper, and lifecycle
  generations are discarded.
- Make the Stage 5B coordinator the sole trusted producer for derived detail,
  thumbnails, and previews. Legacy snapshot-backed producers remain available
  only for their documented non-trusted compatibility paths; explicit plot and
  CSV actions remain separately action-owned. Live appends, completion,
  preview-size changes, helper restart, switching, and bounded shutdown now
  propagate through the coordinator without per-run Qt work objects.
- Keep decoded trusted images bounded independently of database size. The
  preview tab is the sole retained full-preview cache (512 entries and 128 MiB),
  run-list thumbnails exist only in enabled inline cells, and selecting an
  evicted preview replays that exact work kind through the Stage 5B cache.
  Run-list thumbnails use a square render format matching their square
  placeholders.
  Reselecting the active database refreshes the existing bridge instead of
  disabling trusted previews or creating another coordinator or timer pair.
- Build the native boundary in explicit C11 mode with MSVC and exercise installed
  reader wheels separately on ARM64 macOS, Intel macOS, Linux, and unprivileged
  Windows CI hosts before cross-platform acceptance.
- Add configurable heatmap display grid limits to keep large Cartesian grids
  within a bounded allocation budget.
- Print the visible plot area through the system print dialog, including
  page-formatted PDFs when it exposes a concrete PDF destination. PDF file
  output is staged and atomically published; Save Plot as PDF remains the
  plot-sized output path.
- Make every run-table column optional and persistent from the header menu,
  including Experiment, Sample, Name, Completed, and GUID, with horizontal
  scrolling for wider layouts.

### Changed

- Replace legacy settings upgrades with one strict configuration format for
  the new major version. Older or incomplete settings files are backed up and
  reset to current defaults, and the recent-database list is now the single
  source for restoring the last opened database.

### Fixed

- Distinguish selected-detail cell compaction from genuine metadata omission.
  Long `run_description`, traceback, custom-key, and custom-value cells now have
  exact byte counts and local markers without making an otherwise complete Raw
  or Metadata view look truncated. A bounded current-selection viewer exposes
  the complete value on demand with explicit Copy, traceback cells preserve the
  terminal exception, Raw categories are discoverable without recursively
  expanding Snapshot, and all backing is invalidated at selection, source,
  database, helper, generation, replacement, and shutdown boundaries.
- Repair valid selected-run snapshots disappearing after the old 1,024-node
  presentation boundary. A bounded iterative scanner now validates the complete
  source without constructing complete Python or Qt object trees, while the UI
  materialises only direct-child pages. Each page contains at most 127 data rows
  plus `Load more…` (128 children total) and 32 KiB of displayed text; expanding
  a container or activating `Load more…` requests the next bounded page. Long
  Snapshot scalars retain a compact preview with a local **View Full** action.
  The top-level QCoDeS `station` container now opens by default while fetching
  only its first bounded page; deeper containers remain lazy.
  A complete snapshot is reported as `available — loaded on demand`, rather than
  source-truncated.
- Retain only the current selection's at-most-4-MiB Snapshot source outside Qt,
  never in the derived disk cache or for every run. One lazy worker keeps at
  most two page/value requests outstanding. Requests and results carry the
  exact database, helper/source, coordinator/selection, run/GUID,
  snapshot-session, parent/cursor, and deadline identities; stale work is
  rejected across selection, replacement, helper restart, timeout, and
  shutdown. Widget changes and full-value dialog creation remain on the GUI
  thread.
- Replace dynamic selected/visible run priorities instead of accumulating stale
  scores, restore omitted rows to stable table order, and linearise trusted
  request installation with concurrent promotion.
- Remove the broker callback facility and callback thread, terminally complete
  active as well as queued requests after fatal loop failure, reap retired
  services periodically with zero-wait polls, and cap application shutdown with
  one 15-second monotonic deadline. Before Qt can import or create descendants,
  a Qt-free launcher contains the complete qPlot tree in a dedicated POSIX
  session/process group led by its retained unreaped child, or in a retained
  Windows kill-on-close Job Object assigned atomically at process creation.
  Signal guards and the bounded startup interval begin before spawn; failures
  before authenticated `READY`, including a child that never sends `HELLO`,
  tear down the contained tree. After `READY`, malformed traffic or EOF before
  `ARM` is observe-only. The launcher commits the first authenticated finite
  deadline before constructing its acknowledgement, has no `DISARM` transition,
  and remains armed across Qt event-loop return and quiescent owned-thread-pool
  destruction. Deadline or non-quiescent shutdown bypasses blocking Qt
  destruction; diagnostic persistence is independent, while last-resort
  termination retries whole-tree kill and retained-leader reap without releasing
  live containment. POSIX launcher signals retain their real signal status, and
  QCoDeS writers or sentinels started outside qPlot's group or job remain
  untouched. Public `qplot.run()` now starts a dedicated Python launcher so an
  acquisition caller and its `waitpid(-1)` threads cannot reap the GUI or be
  killed by forced qPlot shutdown. A private authenticated, bounded result
  channel reports only after the GUI tree is gone and remains independent of
  obtaining the launcher's wait status; forced shutdown returns 70 and POSIX
  signals return non-destructively as negative signal numbers. Protocol or
  launcher failure returns 70 without hard-exiting the caller.
  Caller-side `KeyboardInterrupt`, `SystemExit`, and other control-flow
  exceptions now commit an authenticated cancellation, wait through repeated
  interruption until the GUI/helper tree and dedicated launcher are gone, and
  then re-raise the exact first exception. Cancellation has one dedicated
  writer with a serialized one-time create/start lifecycle. Its owner, creation
  attempt, worker assignment, and start attempt remain durable across an
  interruption immediately after any commit; an uncertain committed start is
  never retried and resolves through proven worker entry or the unique EOF
  fallback. The writer persists partial-send progress and resolves to either the
  complete authenticated record or one committed irreversible write-side EOF.
  Concurrent cleanup and result-reader requests therefore share the same worker
  or fallback. The temporary repeated-
  SIGINT guard captures the caller's original handler once and transactionally
  verifies installation and restoration even when interruption follows the real
  `signal.signal` side effect. No later exception may escape during cancellation
  setup, result/EOF processing, launcher waiting, channel closure, or diagnostic
  publication. Caller-channel EOF also terminates the contained tree. Pre-`READY`
  POSIX cleanup no longer signals an
  unverified PID after a foreign reaper may have collected the launcher.
  `run(return_objects=True)` remains deliberately in-process and
  caller-owned, without the launcher's containment or hard-deadline guarantee.
- Replace 32 GiB filesystem test extensions with logical payload/stat proxies
  and small physical fixtures, retaining a bounded 64 MiB native no-copy
  integration case on every platform.
- Remove the obsolete database-size and 100,000-row gates from Stage 5C shape
  discovery. Current QCoDeS regular 1D/2D layouts are proved from their
  append-only primary-key structure with bounded direct probes and, when those
  are inconclusive, resumable 4,096-row metadata-only keyset pages. Progressive
  verification retains constant-size state and consumes only one page per owner
  turn. Repair the Stage 5C priority regression by re-evaluating the exact
  `(run tier, work kind, stable index)` order at every page boundary. A run's
  progressive metadata is its own dependency. Strictly higher-tier work and
  ready selected images always win; within the same tier, ordinary work receives
  at most three claims (one sibling metadata/thumbnail/preview sequence) before
  one paced continuation page is aged in. Pages rotate between eligible runs,
  and a newly selected run pre-empts at the next boundary. In the absence of
  ready selected images, at least one remaining-run metadata claim is admitted
  within eight foreground claims. A dedicated 10 ms coalesced continuation
  wakeup prevents zero-delay polling while preserving full drain. Exact retry
  deadlines are retained independently per run and work kind behind one
  earliest-deadline timer. Compatible appends resume at an accepted physical
  cursor, while append reconciliation and database switches install current
  selection and viewport priority before their first new claim.
  Inconclusive pages do not render, publish, or write cache entries. Once
  conclusive, the metadata, thumbnail, and preview claims are each scheduled
  only once for the captured prefix, preventing per-page render, publication,
  and cache-write amplification.
- Distinguish the physical result-row watermark from scientific logical points.
  Dense/shared, interleaved, and dependent-blocked current-QCoDeS layouts report
  acquired logical `read_setpoint_count` only after structural verification. A
  valid declared shape may supply a planned `setpoint_count`, but it remains a
  provisional expected extent; an observed exact shape and observed
  `setpoint_count` are published only after the captured prefix is proved.
  Irregular or insufficient evidence, including an incomplete blocked layout
  without a complete rectangular candidate, stays unknown rather than being
  guessed.
- Render structurally proved 2D grids from representative, mirror-symmetric
  samples covering both complete axis extents, including fast-first, descending,
  reversed, serpentine, incomplete, and multi-dependent layouts. Dependency 0
  is vertical and dependency 1 horizontal, missing or unmeasured cells stay
  neutral without affecting another dependent, and thumbnail and preview
  mappings agree. Viridis colours are deterministic, and a finite singleton 1D
  sample remains visible. These scientific corrections advance the
  Qt/Matplotlib-independent renderer and derived disk-cache formats to version
  3.
- Keep Stage 4 metadata plans intrinsically inside the helper's wire and public
  result budgets: defer large run descriptions from 1,000-row basic pages,
  preflight and guard per-run scalars, cap selected layouts and grouped edge
  summaries, and report oversized omitted fields explicitly. Refresh now
  samples helper incarnation on both sides of `data_version`, so an idle-helper
  replacement with the same numeric version still forces schema and watermark
  reconciliation.
- Keep every spawned-helper reply path deadline-bounded when a peer sends only
  part of a multiprocessing frame. One persistent receiver per incarnation now
  owns raw reply reads and feeds a one-slot inbox; timed-out startup, job, and
  shutdown frames retire the exact process and receiver without replay, while
  unreaped resources remain quarantined.
- Enforce trusted-query column, row, reply-wide cell, scalar, and shared batch
  wire limits while consuming the live SQLite cursor. A temporary verified
  SQLite length baseline preserves the 4 MiB absolute scalar ceiling, while a
  width-derived per-statement limit caps aggregate raw row payload at 8 MiB and
  a conservative logical Python-object/payload accounting envelope for the
  ordinary APSW tuple/scalar row at 32 MiB before it is yielded. Allocator
  rounding and reservation, RSS, fragmentation, arenas, and SQLite VM memory
  are explicitly outside that logical bound. Clean result-limit failures remain
  reusable only after rollback and both limit restorations are proved;
  installation, verification, or restoration uncertainty aborts the batch and
  retires the helper incarnation.
- Reject exponent-overflow and other untagged non-finite JSON numbers at the
  generic IPC boundary, with regressions for duplicate keys and aggregate
  collection limits while preserving tagged SQLite-real round trips.
- Preserve matching setpoint and value arrays when plotting one-dimensional
  QCoDeS array measurements.
- Export standalone QCoDeS measurements to CSV without requiring dependent
  parameters, and retain correct ownership of action snapshots.
- Handle non-finite values in QCoDeS snapshots without losing selected-run
  details.
- Bind generated-database WAL provenance to the exact checkpointed branch with
  a bounded parent-linked nonce chain. Provenance-aware QCoDeS writers cover
  later result tables, background writes, repeated checkpoints, and fresh qPlot
  processes, while equal-lineage WALs and higher-counter divergent clone WALs
  remain fail-closed. Every committed private-WAL transaction must carry its
  lineage-state page, so a later valid commit cannot bless earlier unknown
  frames, and writer enablement checks WAL quiescence while holding the SQLite
  writer lock.
- Refuse a first-observed nonempty ordinary SQLite WAL when its association
  with the selected QCoDeS main database cannot be proved. qPlot-generated
  databases remain readable with a live WAL only when its retained chain
  descends from the selected main; all inspection and recovery stays on private
  copies without checkpointing or changing input files.

## 1.5.1-b2 - 2026-08-13

### Changed

- Show percentage progress and clearer per-run status while generating test
  databases, including interrupted and failed runs.
- Preserve the selected run and its details while database refreshes are
  staged, updating the view only after the refreshed state is ready.
- Validate source distributions by running their full test suite in an
  isolated environment, and smoke-test installed wheels during package CI.

### Fixed

- Keep every input QCoDeS database strictly read-only, including when reading
  live WAL-backed data, so viewing cannot create, modify, publish, or remove
  SQLite `-wal`, `-shm`, or `-journal` sidecar files.
- Publish generated test databases atomically without exposing stale SQLite
  sidecars, and restore the original database and sidecars if replacement
  fails.
- Safely replace a generated database that is already loaded, including
  through a symlink, while preserving unrelated open datasets and refreshing
  plots against the replacement.
- Prevent preview CSV exports and overwrite confirmations from acting on a
  database that was replaced while the export was being prepared.
- Prevent database reads from racing with same-path test-database generation.
- Synchronize completion across plots sharing a live run, including runs that
  finish without appending another data row.
- Treat zero-row datasets as valid selections and avoid showing stale selected
  run details after refreshes.
- Resolve generated-database URI paths consistently and close temporary QCoDeS
  loader connections without taking ownership of shared connections.
- Save GUI configuration changes transactionally so a failed write does not
  leave partial settings behind.

## 1.5.1-b1 - 2026-08-04

### Fixed

- Restore live plot updates for unshaped runs. Valid database reads were
  incorrectly discarded when QCoDeS reset its in-memory write offset after
  appending data, leaving plot windows frozen while previews continued to
  update.

## 1.5.0 - 2026-08-03

### Fixed

- Cancel active plot loads and discard queued plot work during shutdown so
  cooperative database and processing work no longer keeps the command line
  occupied after qPlot closes.
- Interrupt active read-only SQLite plot queries where safe, add cancellation
  checkpoints throughout plot preparation and heatmap processing, and prevent
  cancelled or partial results from reaching closed plot windows.

### Changed

- Allow qPlot's built-in data operations to cooperate with cancellation while
  preserving the existing one-argument contract for third-party operations.

## 1.5.0-b5 - 2026-08-02

### Added

- Include ten cumulative CSV instruction files targeting databases from about
  10 MB to 30 GB, with CLI and File-menu actions for exporting the collection.
- Add **File > Close Database** and **Quit qPlot** commands. Quit uses the
  platform-standard shortcut, including Command-Q on macOS and Ctrl-Q on
  Windows and Linux.

### Changed

- Timestamp test-database generation output and report start, stop, elapsed
  time, and completion state for the database and each run.
- Write generated QCoDeS results in bounded array chunks instead of one point
  at a time, substantially reducing large test-database generation time while
  retaining cancellation between chunks.
- Cancel database work, close plot and preview connections, and wait for
  background workers before qPlot exits.

### Fixed

- Prevent shutdown tracebacks when an interrupted SQLite worker completes
  after its Qt signal object has already been deleted.
- Detect a database file replaced at the same path and discard cached metadata,
  plots, previews, and connections belonging to the old file.
- Clear stale run selection and details when loading a selected run fails.
- Validate generated result columns and stored row counts, and publish generated
  databases atomically without overwriting a concurrently created file.
- Reject merging 2D cuts whose fixed-axis values are incompatible.
- Keep preview scheduling bounded and prevent stale workers from overwriting
  newer preview state.

## 1.5.0-b4 - 2026-08-01

### Added

- Add `qplot-generate-db` for creating 1D and 2D QCoDeS test runs with randomly
  phased and scaled sinusoidal data from spreadsheet-friendly CSV
  specifications, including CLI and File-menu actions for writing a ready-to-use
  example CSV, revealing its folder, and generating the database in the
  background.

## 1.5.0-b3 - 2026-08-01

### Fixed

- Restore horizontal and vertical heatmap cut windows after axis-state
  initialization prevented their fixed-axis controls from being constructed.
- Reject measurements with more than two independent axes instead of silently
  averaging omitted dimensions, and show unsupported-dimensionality
  placeholders in run previews.
- Invalidate previews when dependency or grid-shape metadata changes, without
  regenerating them for storage-size-only updates.
- Coalesce repeated plot refresh requests and run main-window database polling
  outside the GUI thread.
- Close selected, exported, and cached dataset connections deterministically
  when their last owner releases them.
- Reject non-finite or reversed manual axis limits without raising from a Qt
  callback.
- Save configuration updates atomically so interrupted writes preserve the
  previous valid file.
- Keep 1D traces from different databases distinct when their run IDs and
  parameter names match.
- Keep multiple cuts from the same heatmap distinct and visibly numbered when
  they are added to a 1D plot.
- Refresh merged heatmap cuts as they move, clear them when their sweep axis is
  incompatible, update Add to Plot choices when that axis changes, and handle
  empty cut data without wedging its refresh worker.
- Keep ordinary merged live traces updating after their source window closes,
  while sharing and releasing hidden-source polling safely across target plots.
- Release line and cut workers after rendering failures, and roll back failed
  secondary-trace construction without leaking dataset ownership.
- Keep reordered and removed secondary traces safe during refresh, cleanup,
  legacy picker selection, and Trace Appearance updates.
- Preserve explicit database provenance while opening plots, and select the
  exact same-label trace during cross-database drops without closing a visible
  source window.
- Ignore empty or entirely non-finite heatmap data when autoscaling the
  colorbar.
- Give constant-valued heatmaps an accurate finite color scale, including at
  floating-point extremes.
- Keep colorbar interaction rounding finite, positive, and synchronized with
  changing levels, including constant and extreme-valued heatmaps.
- Stop polling completed runs whose database row has no completion timestamp.
- Detect live-plot completion even when no final data row is added, and ignore
  late worker callbacks after their last dataset owner closes.
- Restart live polling after transient result-count failures, and prevent stale
  closed-window callbacks from releasing the current worker's waiter.
- Keep right-axis values synchronized with the traces that actually use them,
  and make the mutually exclusive dot and marker controls behave consistently.
- Prevent stale preview workers from clearing current-database worker state.
- Return a scalar completion timestamp, or `None`, from `has_finished`.
- Preserve the inherited Qt `layout()`, `width()`, `height()`, `x()`, and `y()`
  methods on qPlot windows.

## 1.5.0-b2 - 2026-08-01

### Highlights

- Database changes, plot opening, and background plot refreshes now preserve
  the last successfully committed state when newer work fails or becomes stale.
- The run table now distinguishes successful, interrupted, failed, and still
  unfinished measurements.
- Existing QCoDeS and last-used databases now populate their run data correctly
  when qPlot starts.

### Changed

- Database switching now keeps the committed database visible and active until
  the requested database has loaded successfully.
- Dataset identity now includes database provenance as well as GUID, allowing
  copied databases that contain matching GUIDs to coexist safely.

### Fixed

- Prevent cancellation, failure, and stale database-load callbacks from
  replacing the committed database.
- Retry transient cloud-provider timeout and cancellation errors while a
  database placeholder is being downloaded, within the existing overall load
  timeout.
- Prevent plot-opening failures from closing selected, cached, or
  already-published dataset connections; transient connections are still
  cleaned up when construction fails.
- Prevent superseded plot workers from replacing newer plot data or showing
  stale successes, failures, status messages, or error dialogs.
- Show completed keyboard interruptions as interrupted and completed
  measurement exceptions as failed, while retaining distinct successful and
  unfinished run states.
- Load run data for an explicit startup database, a valid last-used database,
  or an existing QCoDeS database through the normal startup loading path.

### Known Limitations

- Derivative operations currently retain the original displayed labels and
  units.
- Operation validation and failure handling can skip invalid operations or
  leave a partially applied operation pipeline.
- Large-dataset performance has not yet been comprehensively benchmarked.
- Restore Defaults in Preferences applies immediately, so Cancel does not
  restore the previous preferences.
- `qplot-cfg` does not correctly support every empty-string or empty-list
  update.
- Closed plots may occasionally remain in Add to Plot choices until the list is
  refreshed.

## 1.5.0-b1 - 2026-07-31


### Highlights

- This beta introduced spatial heatmap aggregation and geometry improvements,
  together with targeted database, plot-opening, operation, and trace fixes.
- As a result, thumbnails and previews now work properly.
- Handling large datasets remains slow and I have not benchmarked this against Ben Wordsworth's original version.
- I have also not tested this version thoroughly, which is why it's still a beta.

### Added

- Add a shared heatmap geometry model for uniform, nonuniform, descending, and
  singleton setpoint axes, with exact cell bounds used consistently by
  rendering, hovering, marquee selection, and sweep controls.
- Add a benchmark helper for spatial heatmap aggregation.

### Changed

- Large heatmaps now use bounded spatial mean aggregation in SQL instead of
  periodic database-row sampling. Every matching source row contributes, so
  the plotted heatmap no longer depends on row insertion order, while axis
  centres retain the corrected source heatmap extent.
- Large preview images and run-list thumbnails now originate from spatial bin
  means instead of periodic row-ID samples, preventing scan-pattern aliasing.
- Use run IDs instead of timestamps as the new-run refresh cursor, so runs with
  equal or missing timestamps cannot hide later runs.
- Require pyqtgraph 0.14 or newer for the heatmap rendering model.
- Let mypy use the active Python version during developer validation.

### Fixed

- Zoom to All, the on-plot auto-range button, and manual zooming out now
  restore and reload the complete source extent after a large heatmap has
  loaded a zoomed visible range.
- Render nonuniform heatmaps against their exact cell edges, keep descending
  axes aligned with their data, and give singleton axes a visible extent.
- Keep heatmap hover values, marquee selection, axis swapping, and extracted
  sweeps aligned with the recorded setpoints as geometry changes.
- Preserve the active database when another database load fails, is cancelled,
  or finishes after a newer load has started.
- Roll back dataset ownership cleanly when plot construction fails, including
  closing transient read-only connections without disturbing shared datasets.
- Fill Below and Fill Right now handle bounded, leading, trailing, and
  over-limit gaps consistently.
- Reject invalid integer operation input without raising from the UI callback,
  while preserving valid floating-point scientific notation.
- Keep 1D trace colors, axes, and appearance settings synchronized across the
  trace controls, appearance dialog, and theme changes.

## 1.5.0-a1 - 2026-05-21

### Highlights

- Large heatmaps now make downsampling visible in the plot window.
- The default README install path remains on the latest full release, 1.4.0.

### Added

- Add a heatmap resolution indicator showing the plotted grid size and source
  grid size when they differ.
- Add a single icon-only warning button at the bottom right of downsampled
  heatmaps. Clicking it opens a dialog explaining what downsampling was applied.

### Changed

- Use the selected heatmap setpoint grid, rather than the total run point count,
  when deciding whether a heatmap exceeds the full-resolution limit.
- Remove the onscreen heatmap color-rescale button while keeping the keyboard
  shortcut for color autoscaling.

## 1.4.0 - 2026-05-19

### Highlights

- Autoplot works more reliably.
- Copy function has been added from plot windows.
- Main GUI reports run status properly.

### Changed

- Promote the 1.4.0 beta line to the stable 1.4.0 release.

## 1.4.0b3 - 2026-05-18

### Highlights

- Autoplot works more reliably.
- Copy function has been added from plot windows.
- Main GUI reports run status properly.

### Added

- Add configurable plot image clipboard output with screen-resolution,
  300 dpi, and vector SVG options.
- Add a Preferences option for the default plot image copy format/resolution.
- Document the plot image copy setting in the user guide and configuration
  reference.
- Add tests for plot image copy resolution, SVG clipboard data, and preference
  persistence.

### Changed

- Update plot-window copy shortcut help text to reflect the selected copy
  format/resolution.

## 1.3.2 - 2026-05-16

### Added

- Add in-app help, keyboard shortcut reference, and diagnostic log path copying.
- Add application diagnostics, startup version logging, and `qplot-cfg -version`.
- Add Preferences, including restore defaults and auto-plot controls.
- Add live database load progress feedback and improved cloud-sync status
  reporting.
- Add demo-data notes, screenshot capture tooling, and expanded user
  documentation.
- Add local package build validation in CI and release documentation.
- Add macOS CI coverage alongside Windows.

### Changed

- Move database and cloud-load logic out of the main window into dedicated
  datahandling modules.
- Split plotting, colorbar, run-control, preference, and window-control code
  into smaller modules.
- Improve autoplot behavior and empty-database handling.
- Improve horizontal and vertical cut controls for heatmaps.
- Make `import qplot` lazy for GUI modules so lightweight commands do not import
  the full GUI stack.
- Improve README installation and usage guidance.

### Fixed

- Fix completion status handling for interrupted runs.
- Fix several CI, lint, and packaging issues found during release preparation.
- Fix the "Limit Maximum" operation label typo.

## 1.3.1 - 2026-05-14

### Added

- Add package metadata, project URLs, and release badge updates for the GitHub
  repository.
- Add contributor setup guidance, architecture notes, configuration reference,
  and release hygiene documentation.
- Add development checks for Ruff, mypy, pytest, build, and twine metadata
  validation.
- Add Edward Laird as a package author.

### Changed

- Consolidate and clarify README setup, installation, and usage instructions.
- Tighten generated-file ignores and repository hygiene around local build/test
  artifacts.
- Improve test coverage around configuration, reset behavior, and GUI display.

### Fixed

- Fix package license metadata problems that blocked CI.
- Fix duplicate and inconsistent README notes around plot-window loading.

## Earlier Snapshots

- `Laird-version` - 2026-05-14: interface, plotting, colorbar, marquee, status
  bar, shortcut, and README improvements.
- `Wordsworth-version` - 2025-09-23: earlier project snapshot before the current
  beta release process.
