# Architecture

This document is a working map of the current codebase. It is intentionally
short: update it when module responsibilities move.

## Distributions

The root `pyproject.toml` builds the pure-Python `qplotter` distribution
from `src/qplot`. Its console commands and public `qplot` imports are unchanged.
`native/pyproject.toml` and `native/setup.py` independently build
`qplotter-native` from `native/src/qplot_native`, retaining the CPython
3.11 stable ABI. The C source and SQLite ABI header live in that package.
The application pins a compatible native version; `trusted_live.py` locates
its extension and checks native metadata and the pinned APSW/SQLite runtime.

## Entry Points

`src/qplot/__main__.py` defines the `qplot` command and `qplot.run()`. It creates
the `QApplication`, opens `MainWindow`, and starts the Qt event loop.

`src/qplot/__init__.py` exposes the public package imports used by scripts and
interactive users.

`_shutdown_supervisor.py` owns process containment and the launcher lifecycle.
`_shutdown_protocol.py` owns its authenticated byte layouts, frame validation,
bootstrap schemas/codecs, immutable outcomes and the forced exit code shared by
the GUI fail-safe, supervisor and Windows job. A natural exit can have the same
code, so the supervision outcome records forced termination separately. The
supervisor retains environment-marker consumption and socket/path extraction.

`_process_shutdown.py` owns the GUI process's deadline fail-safe and diagnostic
persistence. The entry point supplies the persistence callback explicitly;
the controller can run and be tested without importing the main window.

`diagnostics.py` recognises its guarded file handler and unavailable-log fallback
by concrete types. Reconfiguration and cleanup share one ownership snapshot,
leaving handlers installed by callers attached and open.

`desktop.py` provisions launchers and delegates Windows Open With ownership,
registry preflight, installation, and rollback to `_desktop_associations.py`.
`_windows_launcher.py` builds a windowed `qPlot.exe` using the pinned distlib
launcher and embeds qPlot's icon before appending the Python payload. This
gives Windows file properties an application icon independent of Script Host.
It starts the existing bootstrap in the selected Python environment with
isolated interpreter mode (`-I`). No compiler is required during setup.
`_desktop_sidecars.py` separately manages optional sidecar icons. It converts
persisted JSON backups into named validated records before registry mutation;
installation rollback and removal share restoration of those records.

`_macos_identity.py` shares one bounded interpreter-identity preflight between
desktop installation and runtime-bundle creation. Each caller keeps its own
signing and publication sequence.

## Main Window

`src/qplot/windows/main.py` owns the top-level application window. It handles
layout, menus, shortcuts, themes, global status messages, and coordination of
the extracted main-window action mixins.

`src/qplot/windows/_database_actions.py` contains the database-facing main
window actions. It handles:

* loading and remembering QCoDeS database paths
* refreshing the run list
* recent database menus
* database-load admission, view restoration and progressive work after publication

`_database_load_controller.py` owns pending load sessions, their workers and
readers, generation changes, cancellation, source validation and queued retries.
`MainWindow` constructs one controller and registers its cancellation callback
with shutdown. The existing `_database_load_*` window observations are read-only
properties; they let refresh, selection and export consumers observe the same
generation without acquiring ownership of it. An active load is derived from
the pending session, and its worker is held by that session.

The controller uses the typed `DatabaseLoadHost` interface.
`_database_load_ui.py` implements that interface with widget updates, worker
construction, GUI-thread Qt signal connections and the view transaction. Both
modules are in the configured mypy check. Startup failures cancel the pending
worker, retire its reader and restore the controls. Callbacks must match the
generation, path and worker; cancellation also invalidates queued retries.

`_reader_retirement.py` owns displaced trusted readers. The window detaches the
committed reader and takes pending readers from the load controller before
requesting closure. Ordinary switches keep readers needed by `DatasetRegistry`,
including plots still under construction. Forced closure overrides retention.
The reaper retries failed close requests independently and holds each reader
until `wait_closed(0)` confirms actual thread exit. Export protection and
shutdown read immutable membership snapshots. A cleanup failure cannot keep
the old view visible or erase another reader from the inventory.

`_database_refresh_controller.py` owns each `RefreshSession`: its worker,
generation, coalesced request and staged basic rows. Its typed
`DatabaseRefreshHost` interface is implemented by `_database_refresh_ui.py`.
The adapter collects selected/visible/watched runs and connects workers on the
GUI thread; the action mixin retains the widget transaction and source checks.
The adapter receives a frozen `RefreshContext` for the current callback.
The controller keeps its own copy of each bounded page, so edits to nested
metadata during publication cannot change its staged rows. Only failure
recovery needs the published GUIDs. The controller hands the staged rows to
the host once, before its final callback. Neighbouring components read the
`_database_refresh_*` properties. Shutdown cancels and invalidates the
controller directly.

Refresh startup failures restore idle ownership and permit retry with the
accepted reader. Publication retains its gate through the bounded basic-row
transaction and always acknowledges or rejects the originating worker's page.
A completion received during page publication waits until that transaction
unwinds. Finalisation only clears the session it started with, and queued
refresh callbacks are fenced by generation and selected path. Cancelling,
closing or replacing a session therefore invalidates its queued refresh too.
Queued callbacks use single-shot timers parented to the window, so deleting its
Qt object also discards callbacks that have not run yet.

A refresh checks the accepted tail GUID with the first page before publishing
higher IDs. A reused number triggers a fresh table load, separate from a
main-file replacement. The controller keeps undo entries only for the current
page. `run_metadata.RUN_SHAPE_FIELDS` supplies both SQL readers with the shape
and source fields. An acquired count alone gives no live progress denominator.

The run controls derive automatic refresh availability from the committed
reader through `_database_refresh_ui.refresh_reader`. Trusted polling requires
a local WAL reader. A retired reader or a rollback-mode database suspends
polling without changing the interval. A coalesced retry checks again
after the first error dialog returns. The broker retains the first terminal
error and logs its operation and exception types without values. Plot timers
check their own retained readers, which can outlive the main view.

The run controls display the committed view's `replacement_warning()`
above the run list independently of transient status messages. The load
session carries the source change notice from admission to publication.
`_dataset_handle.source_change_notice` uses the existing main-file and
sidecar comparisons to explain plot closure. A retained plot carries the
failed observation's path and reason through display rollback. Only a
confirmed change of main file warrants reporting replacement.

Protocol version 3 returns the current journal mode from the pinned handle
on successful database reads. The supervisor clears that observation on retirement.
The GUI reads the broker's observation without waiting for the helper. While
paused on a rollback source, the run controls can queue a single cancellable
header probe at the configured interval. The probe checks the approved main
identity and sidecars on both sides of a physically read-only header read.
A regular rollback journal on its own defers the check, including one that
appears during the read. The reader holds this separate descriptor until
SQLite closes, so closing it cannot release live SQLite locks on POSIX.
A change to WAL can restore automatic polling. All measurement queries still
go through the pinned reader.

`MainWindow` constructs `database_details` once. The controller in
`_database_detail_controller.py` owns the independent basic and expensive
snapshot metadata channels. Ask it to start, prioritise or cancel work. Read
`database_details.active` for either stage or `database_details.channel()`
for an immutable observation of the basic stage. Pass `expensive=True` for
the other stage. A job is active from path admission, including the interval
before the worker exists. Keep workers, fences and deferred deliveries inside
the controller. Its typed `DatabaseDetailHost` interface is
implemented by `_database_detail_ui.py`, which constructs and connects Qt
workers, selects their pools and updates the run-list loading indicators.
The existing protected snapshot readers and source-identity checks remain in
use; trusted live metadata continues through the derived-data bridge.

Construction, prioritisation, signal-connection and submission failures retire
the failed channel, clear its indicators and leave the other stage usable.
Cancellation fences both channels before calling either worker. Publication
checks the generation, selected path and source identity before applying a
batch and checks ownership and identity again afterwards. A completion received
during publication waits for the batch to finish; stale callbacks and cleanup
cannot clear a replacement job's indicators. Export protection and shutdown
observe the same controller-owned channel state. Nested batches wait in
private copies. A publication failure discards pending batches before
cancellation. A late success cannot hide the error. A change of database
instance still invalidates both stages. The controller captures the columns
and GUIDs to clear before the run list can edit the batch. Capture the active
generations before collecting priorities and recheck each one before passing
priorities to its worker.

`windows/_test_database.py` owns explicit synthetic-data commands, CSV
templates, overwrite confirmation and the generation worker. It validates
the signal sender before reporting progress or accepting a result. The
generator implementation stays in `qplot/testdata.py`.

`_database_generation.py` owns the active destination, worker and immutable
snapshot of a released view. It fences startup and terminal feedback with
`WorkFence`. The view can outlive the worker while an unrelated load runs.
A confirmed replacement is quarantined before recovery. An ambiguous guard
prevents recovery, and only an unchanged original may recover its selection.
The load controller retains the recovery session across a retry. During
staging, cancellation stops inserting rows and allows rollback, while closing
the view invalidates the transaction. The snapshot captures table focus and
selected GUIDs separately from the typed run so a rollback restores both.
`RunList` owns the row index, watched items and maximum run ID. Clearing
the list invalidates unfinished insertions, including snapshot refresh pages. Failure or cancellation of recovery clears
only the released view. Plots retained from other databases keep their readers. An
unrelated load failure instead allows deferred recovery to proceed.

`_database_actions.py` combines this owner's path check with publication
gates from the load and refresh controllers. These block every path during
staging. Generation reserves its output, including when another database
remains open. A released source also blocks its original resolved path
even if the link changes. Only terminal recovery of the output can pass its own
gate. The same generation admission decision controls the command and its
checks before and after review. The accepted `DatabaseInstance` is the sole
source of the loaded main file identity.

Refresh and detail adapters call the window's typed publication methods.
They do not select a mixin implementation or reach through a controller to
change its state.

`windows/_file_manager.py` owns file revelation in Finder or the platform file
manager. Both generation and diagnostic-log actions use it, so Help no longer
imports the database controller to reveal a log file.

`_database_load_state.py` defines the pending `DatabaseLoadSession` and immutable
`DatabaseViewSnapshot`. The snapshot describes the committed view, including its
reader and database observation; it is separate from the pending worker's state.
Export protection also includes the pending session's source.

`_database_load_publication.py` owns staging, commit, rollback, and widget signal
gates. It acquires the preview and signal gates before suspending the accepted
view. Partial entry restores the gates already acquired. It enters the
controller's publication scope, which keeps the pending
reader reachable by normal teardown during nested close/shutdown events. A failed stage
restores the previous view only after revalidating its source; failed restoration
closes the view. The action mixin handles restoration feedback and restarting
progressive work after the transaction has released its gates. Completion
exceptions are reported through the normal error UI; a failure after commit does
not retire the newly committed reader or reverse a completed ownership transfer.
Before cancelling consumers, the publication schedules retirement of the
previous reader and any unused trusted reader from a load that fell back to
a snapshot. Both transfers run even if cancellation or cleanup raises. A cleanup
failure is reported separately so the committed view can still select its run
and start progressive reads, provided its generation is current.

`datahandling/sqlite_format.py` defines the SQLite family names, signatures
and journal version bytes. Its `destination_conflict` checks unselected files
and reserved sidecar names for auxiliary writes and exports. Each caller
supplies its own bounded read and retains its path and identity checks. Export
repeats protection at staging and publication. Desktop removal also rejects
orphan sidecar names. Readers and generation use the same format facts but
keep their own checks for journal state, provenance and safe replacement.
Source activity considers the main and WAL only.

`datahandling/file_identity.py` owns source comparisons. Each observation
captures the logical path, resolved path, main identity and a set of sidecar
identities. The comparison depends on what the caller has already accepted.

| Consumer | Continuity required |
| --- | --- |
| Reader selection, service matching, raw CSV prefix acquisition and `DatabaseInstance` equality | `database_instances_differ` compares the two paths and main identity. SQLite may create sidecars after preflight. The native reader independently verifies its actual open handles. |
| Metadata workers, snapshot previews and the loaded view | `advance_database_observation` permits additions and returns the new baseline. Load and refresh publication check the worker's latest observation as well as the GUI baseline. Losing or replacing an accepted identity invalidates the observation. |
| Pending loads and rollback | `database_observation_invalidated` applies that directional rule when both samples exist. Optional samples cannot by themselves prove replacement. |
| Trusted derived publication | The bridge checks the current source against its accepted baseline without changing the coordinator binding. |
| Database copies | The backup process returns its accepted observation after closing the reader. The parent advances it after staging. Before publication the GUI checks that observation and the current view against one filesystem observation. |
| Plot binding | A transient key may adopt additions while opening a dataset. A retained key and its worker require exact sidecar identities. An existing file with unknown main identity cannot back a plot. |

`DatasetKey.database_instance` returns the frozen observation already held by
the key. It never reopens or resolves the path. Equality and hashing of both
keys and instances exclude sidecars. Use the explicit checks above for every
decision that depends on them.

`_fenced_work.py` holds the mechanism shared by the controllers that own
background work: database load, refresh and detail, plot refresh and preview.
`WorkFence` is a forward-only generation and the single currency check:
starting or invalidating work advances it, and `current(token)` rejects every
earlier token. `run_startup` runs a controller's startup steps in order,
checking currency between steps; it abandons superseded or failed work once and
reports a failure only if the work was still current when the step raised.
Work superseded during its last step, normally submission, belongs to its pool.
`DeferredCompletion` holds the first completion that arrives during startup or
publication and delivers it exactly once. Detail channels keep their own
deferred completion, because a later completion or publication failure replaces
an earlier one. `quietly` and `cancel_quietly` log
cleanup and feedback failures instead of raising them. The module has no Qt
dependency. Each controller keeps its own policy: what happens to superseded
work, how failures are reported, retries and coalescing, and source and path
checks. Preview startup remains explicit, because a failed preview start is
always logged and releases its slot only after failure feedback.

`_run_selection.py` owns the main window's selected run: its run ID, GUID,
opened dataset and dataset key, and the `WorkFence` that invalidates
selected-run publication. Only `RunSelection` assigns these fields; the window
and its collaborators read them through `window.run_selection`. Its operations
are named for what callers mean: selecting a run row, entering a run ID,
clearing, attaching or rebinding a dataset, releasing it, and capturing and
restoring a snapshot for database-view rollback. The dataset and its key change
together, attaching a dataset adopts its key's GUID, and a released dataset is
detached before the window's closing policy, supplied once at construction,
decides whether to close it. Losing the dataset does not deselect the run:
when a cached handle is discarded, for example because its SQLite sidecars
changed, the selection detaches its dataset and keeps the run ID and GUID, so
run actions reload the run the window still shows. Two operations deliberately
clear only part of the selection, preserving existing behaviour: a staged
database publication keeps the dataset until it commits or rolls back, and a
replaced database's dataset is released with the run ID while the GUID remains
until the replacement reload clears the selection. The module has no Qt
dependency.

Each target change returns its generation and installs its complete target
before releasing the previous dataset. Callers use `is_current` to guard
callbacks. Staging and shutdown can invalidate work before changing the target.
Rollback restores the selected fields with a fresh generation. The trusted
bridge resumes the restored selection without selecting it again and releasing
its dataset. In `_database_actions.py`, `updateSelected` admits only accepted
reader modes. Both modes install the row through `_prepare_selected_run_state`
and recheck the generation, GUID, run ID, path and source before publication.
Only the snapshot branch presents cached basics itself. The trusted bridge
owns progressive detail. Refresh uses the selection's GUID, so a retained
dataset alone cannot revive an old row during a view transaction.
Deferred plot requests capture `target_generation`, which survives a metadata
update for the same run. Changing rows and returning to the same run or
explicitly invalidating the selection cancels that request. A plot requested
by an explicit GUID remains independent of row selection.

`src/qplot/windows/_plot_actions.py` contains the plot-facing main window
actions. It handles:

* opening line, heatmap and volume windows and their cuts
* exporting measurement data
* preview plot/export actions
* adding compatible preview traces to existing 1D plots
* tracking datasets currently used by plot windows

`_plot_launches.py` owns manual metadata requests, their Qt timers and the
Close All generation. The main window registers cancellation with shutdown.
Every request retains its own target and reader checks through submission,
completion and resumption. Nested launches may temporarily use broker metadata
for the same key. The original source observation remains authoritative even
though key equality excludes sidecars. Closing all plots retires that metadata
and detaches requests before invoking cancellation callbacks. The read-only
`plot_launches.pending` count drives Close All and lets tests wait for completion.
A source lookup can return a cached dataset without creating a request.
Check the Close All generation across that lookup and before submission.
A request leaves the pending count before the final source check. Check the
generation on both sides of that check, including when reporting a failure.
A callback may have cancelled all requests and started a new one.

`_auto_plot.py` owns one automatic queue per trusted session. It retries delayed
descriptors independently of manual launches and row selection. Automatic
launches use the same temporary broker metadata scope. Close All discards
pending work while retaining the history of handled GUIDs. Disabling Auto-plot,
retiring the source or shutting down ends the session.

`openPlot` selects the widget class before checking for duplicates.
`openWin` supplies each plot's collaborators to `initialize_plot_window`.
The worker registry is available before the first read. Editing commands and
the preview callback become available after setup, so a synchronous initial
read cannot publish a provisional window's thumbnail.

* To offer another database measurement in Plot settings, change the shared
  candidate search in `_plot_actions.py`. It uses each measurement's dimension
  and excludes occupied keys. Only one volume can own the slice controls.
  Linked cuts come from compatible open windows and keep their cut identity.
* `PlotSourceActions` binds those choices, additions and primary replacement
  to one mixed plot. Resolve the appearance session when adding the layer.
  A standalone plot can still use local sources. A grouped drop follows the
  mixed plot's weak handoff through `drop_target()`. Cancelling the preview
  restores its owner. Recheck closure, shutdown and the launch generation
  after each metadata lookup and modal axis choice, including the single
  addition inside a group. Keep the initiating session even after the
  dialog clears it. Cancel invalidates pending additions, whereas OK permits
  them to complete. A pending group can follow a volume handover after
  OK. A single deferred drop stays with its original target.
  Use `window_is_retired` before attaching or closing a hidden source after
  an axis dialog. Store the resolved trace key in the picker's Qt item data.
* Only original line and heatmap measurements supply missing run previews.
  Cuts and frozen plots reuse parameter names for subsets. After display
  commit, check the accepted source and preview generation across rendering.
  The trusted bridge only offers a publication source while accepting results.
* `PlotTiling` owns the main window's row-major cursor. It reserves a cell
  before moving a widget because the move can open another plot. Source
  replacement supplies its own placement and leaves this cursor alone.

`src/qplot/windows/_run_controls.py` contains the run-selection and refresh
controls owned by the main window. It handles:

* the run ID and measurement entry widgets
* refresh interval controls and persistence
* run-list and selected-run detail widget creation
* the empty-database prompt
* run-action keyboard shortcuts

`DatabaseActionsMixin.run_action_allowed` combines load and shutdown state with
`database_generation_read_allowed`. The latter also protects internal reader
operations where a pending load alone need not prevent access. Controls,
shortcuts, deferred launches and export submissions use the same admission
decision. Approval dialogs can change the active source, so export repeats
admission after the dialog and retains independent source validation.
Capture `database_load_generation` for current-view actions. Check it after
callbacks, including in snapshot mode where two views can both have no live
reader. Use `active_trusted_service_for_instance` for reader eligibility and
`reload_if_database_instance_changed` for a changed source. Neither replaces
the plot or export checks on the original sidecar observations.
`sync_database_actions` supplies read and generation decisions to
`RunControlsMixin.apply_database_availability`. Only the controls combine
those decisions with the current target to enable buttons and commands.

`RunList.item_for_run_id` and `metadata_for_id` resolve one loaded row for the
typed run, its controls, plots and raw exports. A selected launch keeps the
dataset and its initial key together locally until the target and final sidecar
checks pass. The controls, plotting actions and raw CSV requests use
`_run_selection.measurement_number` for the Measurement field. The shortcut
range does not limit typed numbers. Plots resolve the number against dependent
parameters, while the CSV worker uses the full list of exportable measurements.

When adding a new top-level command, menu action, or workflow that coordinates
multiple windows, start in `main.py`; put database-specific behaviour in
`_database_actions.py`, synthetic-data commands in `_test_database.py`,
plot-opening/export behaviour in `_plot_actions.py`, and run-selection or
refresh-control behaviour in `_run_controls.py`.

Main and plot controls take their interval bounds from the settings schema.
`_refresh_interval.py` configures display precision and converts a positive
interval to timer milliseconds. Each caller decides whether a timer may run.
Zero selects manual refresh.

The same module keeps each control's accepted interval, displayed value,
and pending text edit in one `_RefreshIntervalState` record. The state is
transient and works with ordinary Qt spin boxes as well as the custom control;
rounded display values do not silently replace the accepted timer precision.

`windows/_updates.py` owns asynchronous update requests and dialog lifetimes.
`_update_presentation.py` builds immutable messages without Qt or networking;
the displayed instructions and copy button use the same platform-quoted command.
`updates.py` selects compatible releases from the bounded PyPI response.

`_shutdown_coordinator.py` owns confirmed GUI shutdown: one typed state tracks
the phase, fixed deadlines, cleanup escalation, and diagnostic snapshots.
`MainWindow` retains exit confirmation and Qt entry points, with read-only status
properties for existing publication guards. The process fail-safe and launcher
remain independent owners of termination at the process boundary.

The coordinator enters the waiting phase before calling any owners, so a
nested close or queued publication cannot restart shutdown or reset its deadline.
Each cancellation and invalidation runs independently. The generation action
releases its own worker and replacement gate, and run controls stop and fence
the refresh timer. Cancellation diagnostics survive later liveness polls.
Only the live inventory can establish quiescence. An incomplete inventory or
failed export poll keeps the window pending under the original deadline.
The trusted derived bridge transfers each coordinator to its retirement list
before calling the UI or requesting closure. Failed cleanup therefore remains
visible to the zero-wait reaper and escalation.

`_shutdown_resources.py` is the background-resource inventory. Pools register
when created, and cancellation resolves the current worker for each registered
binding. Liveness and escalation share that inventory. Reader membership is
observed afresh from active, pending, and retired services on each scan; readers
that finish during a liveness probe get a final zero-wait reap. Register new
background resources at creation so shutdown can account for them. Test window
teardown also uses this inventory instead of maintaining another pool list.

`src/qplot/windows/_commands.py` is the shared command and shortcut registry.
Use it when adding menu actions, context-menu actions, keyboard shortcuts, or
shortcut-help rows so labels, status tips, tooltips, and in-app shortcut help
stay in sync. Configured actions carry their command ID in the Qt property
`qplotCommandId`. Plot docks and toolbars bind their existing toggle actions
by ID when created. Building a menu only lists those actions, so renaming a
panel cannot change shortcut assignment. `MEASUREMENT_COMMANDS` supplies the
indexed run actions, context menu shortcuts and help range. The menu also lists
measurements beyond the shortcut range. `CUT_MOVEMENTS` defines the arrow
commands and the axis and step for each one. Heatmap and volume canvases
share these shortcuts, which apply only when the canvas or a child has focus.

## Plot Windows

`tools/trace_average.py` validates coordinate alignment and computes
equal-weight means in physical units. It retains exact binary totals where
possible. `windows/_native_averaging.py` selects drawn traces using the
same visibility predicate as annotation and snapping. It checks their
published units and view boxes, then uses the physical transformations of
`TransformedTrace`. Generated curves register for drawing with their coordinate owner.
When different axes need interleaving, the mixed plot draws averages in
foreground layers above opaque maps. They cannot enter source registration,
CSV selection or the native trace limit.
Drawn sources determine labels independently of axis occupancy and drop
compatibility. Shared CSV columns validate each captured horizontal unit
and each physical coordinate. The figure capture context asks the refresh
owner to reject mid-publication graphics before invoking a renderer.
Clipping and log mapping act on the completed mean. The mean follows the
drawing view's zoom without recalculating the full trace. Source data,
visibility, display availability, mappings or controls can require a rebuild.

The viewport controller compares normalised query bounds exactly. Its timer
coalesces user interaction. `AxisGeometry` requires strictly interior cell
centres with a representable gap to each boundary. Scaling adjacent
floating-point values in Qt can produce identical positions. Hover tests
project cell edges into scene space to avoid losing low bits when inverting
a large translation. Reduced axes carry exterior boundaries from the
source extent as well as the comparison thresholds. The mesh draws
uneven widths even when the rounded centres appear evenly spaced.
Colour labelling and fitting use the drawn layers. The reference for accepting
an overlay remains stable when a layer is hidden. Each overlay retains its
quantity with the CSV metadata captured at publication.

`src/qplot/windows/_plotWin.py` is the shared base for plot windows. It owns
common plotting behaviour such as refresh timers, axis selection controls,
context menus, plot-area resizing, and operation panels. The plot owns its
canvas before frame setup can run callbacks. If a callback closes the plot,
`PlotSetupCancelled` aborts the provisional dataset registration. The
launch path checks again before connecting the window to the main list.

`windows/_colorbar.py` resolves bundled colour maps without discovering the
whole Matplotlib catalogue. Only equivalent local tables can stand in for
preferred Matplotlib maps. Cividis retains its distinct Matplotlib colours.
The plot applies the same exclusions to a single preference and to the full
chooser, which retains the original source labels and catalogue order.

`_axis_ticks.py` owns bounded tick placement, label formatting, and installation
on plot and colour bar axes. Named candidate records make the priority of count,
coverage, centring, and spacing explicit while preserving deterministic ties.

`qplot/_number_formatting.py` owns summary-number formatting and cursor field
widths without importing Qt. Statistics use it directly; plot windows keep
their existing formatting methods as delegates and supply the current cursor
precision preference.

`windows/_plot_refresh_controller.py` owns plot-refresh sessions, worker startup,
cancellation and coalesced refresh requests. Its typed `PlotRefreshHost` interface
is implemented by `_plot_refresh_ui.py`, which constructs workers, binds Qt
signals to GUI-thread receivers and manages status feedback. The controller
admits one session at a time. Consumers read the admitted `PlotRefreshRequest`,
which captures the operation sequence and copies the viewport bounds before
startup callbacks can change them. The session owns the worker, a single phase
(starting, submitted, publishing or retired) and any completion received
before submission returns. The generation fence decides which session may
publish. A cancelled or replaced job still releases its registration when its
callback arrives. Retirement is idempotent, including when cancellation itself
calls back. The controller retains the generation owed an end-of-wait signal
until notification or replacement. This lets a window close and forget its
retired worker during feedback without stranding a nested event loop or
releasing another job's wait. Worker and pending request observations are
read-only. Construction, configuration,
signal connection, loading feedback and submission failures retire the failed
job without replacing the displayed data. This includes a rejected trusted
read request and a pool rejection after the trusted read finishes.

The controller sets `retry_required` before reporting either a startup failure
or an exception while displaying the result. Its `allows_refresh` policy gates
automatic starts before the generation advances, including queued refreshes,
viewport reloads and updates from a volume to its cuts. A queued explicit
refresh survives a failure. The UI stops the timer and shows the error with a
retry hint. Only an explicit start clears the flag. Users can retry
by refreshing the plot or all plots, reapplying settings or operations, or
reopening the plot. Errors reported by a running worker follow the separate
**Plot load failed** path.

The controller distinguishes failed updates that can continue polling from
failures that require a manual retry. A current display commit clears the
failure observation. Neither a new load nor a successful worker callback is
sufficient. Each source-consumer registration uses this observation for a
persistent warning on the consuming window, independent of its own loads.

The primary heatmap publishes the physical axes used by layers, cut
markers, axis assignments and view limits. A draft swap can be retried
without transposing the dependants of the retained result. A volume cut
draws its marker from the accepted cut on the displayed plane and hides it
when that plane does not contain the cut. Worker generation alone cannot
indicate acceptance because a physical limit can prevent submission.

Load status reports aggregated cells only when the reader grouped the
input and the reduction report confirms that readings were combined.
One reading per cell still counts as individual points. Resolution and
coverage describe the grid after processing, which can also aggregate
buffered raw points.

The plot's refresh monitor stops even for a running measurement. A queued
heatmap zoom cannot restart it. Automatic volume publications update a failed
cut's inputs without restarting the cut. A manual refresh of the volume can
retry its cuts, so the database refresh action visits the volume once and
leaves its cuts to that publication.

The controller retains ownership through the entire concrete rendering callback,
including volume and cut publication. Duplicate, cancelled and superseded
callbacks cannot publish or consume newer requests. Queued refresh timers are
parented to the window and fenced by generation; completion schedules retained
requests without repeatedly posting while a worker is busy. Closing a plot keeps
refresh usable while overlays retain it; final consumer release and shutdown
cancel through the controller. Pool-registration cleanup also survives window
destruction.

`tools/worker.py` owns the `running` observation. A standalone cancellation
can end it on the worker thread before the Qt callback. On a successful load
the Qt adapter retires it after publication. Neither case determines when
queued work may start. That decision uses the controller's current session.
The direct `refreshPlot` entry point also retires through the controller,
without waiting for a Qt callback.

`windows/_plot_refresh.py` retains window lifetime and source identity checks
and Qt presentation. A pre-render `RefreshSkipped` restores the previous display
and owned cache entries without pausing updates. A competing cache publication
uses this outcome and queues a fresh read. Unexpected exceptions, including
`AttributeError`, take the controller's display failure path if the worker and
source are still current. Numerical processing remains in
`tools/plot_processing.py` and database acquisition stays in the worker.

`windows/_plot_publication.py` owns the current `RefreshPublication`, its
generation and explicit terminal outcome. Its `DisplaySync` observation
distinguishes a pending display, a completed parameter cache and a completed
direct SQL read. A completed measurement must have a synchronised parameter
cache both before drawing and at commit, unless the read bypasses that cache.
Only a committed display publishes this observation, after the dependent
views have finished. An invalid heatmap geometry remains retryable. Supported
empty results and deliberate range or precision warnings can settle normally.
Rejection follows the generation, cancellation and source checks, so a worker
does not carry GUI acceptance flags. The public read-only properties
`display_synchronized` and `display_uses_direct_sql` expose this decision
to tests and capture tools.

The `DisplaySamples` record installs
the worker's axes, grid, parameters and complex samples. Its `PlotSnapshot`
subclass also captures progress fields whose updates occur at separate points
during publication. The same typed fields drive capture and installation,
retaining exact array references and distinguishing absence from `None`.
An admitted replacement restores the last accepted plot fields before
constructing its worker. During drawing the renderer registers a restoration
callback with the publication. Superseding that publication retires it before
redrawing the accepted line or heatmap and restoring linked controls. Even a
cancelled replacement therefore leaves the visible samples and CSV in agreement.
Linked heatmap cuts also settle their axis change on worker start failure.
The superseded job's valid shared cache entries remain available.
Volume and frozen snapshots extend the record with colour state and frozen
operation metadata respectively. Volume mode controls and the replacement
range scan follow a committed change of units.
Source rejection restores the plot fields and conditionally restores shared
cache slots, preserving any newer cache publication. Once a candidate has
started updating labels, rollback also rebuilds the Qt axis labels, cursor
context and complex-axis controls from the restored samples. This includes
interruption before the concrete renderer starts. Cancellation during a
drawing callback restores the accepted renderer before control returns.
The publication owner fences exports during restoration. A failed restoration
keeps the fence until a successful publication. Rendering failure instead
retains valid shared cache data, restores plot fields and leaves the display
retryable. The Qt adapter clears the incomplete renderer and presents the error.
A nested newer publication replaces the record; older callbacks cannot commit,
restore or discard it. Window observations of this state are read-only.

Loading feedback runs before candidate samples and units replace the previous
display. Concrete renderers share a publication scope with separate successful
and exceptional exits. Lines and heatmaps notify overlay consumers only after
the current publication commits, including empty or unsupported-data results.
Heatmaps rotate cut markers before installing geometry and restoring interactions.
The main window's `PlotWorkerRegistry` retains jobs through completion even
if their windows close. Pass the registry alongside the Qt pool. Standalone
plots can use a pool without a registry. Shutdown and export protection read
`active_plot_workers`, a snapshot that includes queued work. New plot tasks
must release their registration if submission fails. The volume window rolls
back rejected prefetch and colour
scan submissions so that linked cuts still receive the committed plane.
Volume annotations, navigation feedback and cut coverage metadata finish
inside that scope. `StagedDisplay` in `windows/_plot_publication.py` makes
the candidate available to the renderer and promotes it only on commit.
A skipped refresh retains the accepted record. A cleared failed renderer
loses that record. `DisplayedCut` combines the cut selection, operation
metadata, depth navigation and coverage buffers in one record, so the
coverage dialogue and CSV always use the same selection. During drawing,
Qt can signal a change to the samples before the matching metadata commits.
Line and heatmap CSV capture decline that interval and resume on commit.
The same check protects overlay updates, even when swapping axes emits a
signal during drawing. A volume cut must also have an accepted record.
If a retry is cancelled after a failed render, the host keeps its previous
overlay until the cut publishes a replacement. An accepted cut can still
be reoriented after its window releases the worker. Heatmap layers recheck
their units against the host even when a source startup failure has paused
automatic retries.
Secondary traces install their mapped parameters and cut provenance before
signalling a sample change. Cut owners supply the coordinate or operation
metadata for that row. A volume cut binds coverage to its accepted record,
while CSV resolves unit columns after any native transforms.
Each secondary heatmap retains the CSV headers and slice provenance of its
own oriented grid. Export can therefore use a displayed overlay while its
source is loading or drawing a replacement.
`windows/_volume_publication.py` associates the displayed
plane with the refresh generation, worker result, geometry, projection,
operations and depth parameter. A requested depth belongs to navigation
until rendering succeeds. A skipped render keeps the accepted plane, while
clearing the image also invalidates the plane. Dependent cuts follow the
committed result. Capturing a CSV or freezing a slice detaches its buffers.

In `plot3d`, operation drafts follow the selectors. The displayed ranges and
marquee follow the accepted slice. Before rendering, the viewer remembers
each parameter's range mode, limits and selection within the plane identified
by its depth parameter. A direct transpose moves the axis settings through
the shared heatmap renderer. A different plane restores its own limits and
fits automatic axes to the new grid. Cancellation during rendering restores
the outgoing view. The saved views survive a cleared image for explicit retry.
Horizontal and vertical cuts are pinned when a change of plane commits.

For volume cuts and frozen slice profiles, `CutOperations` captures the
operation order, validated calls and physical X input together on Apply.
Both loaders use `_process_cut_line` in `windows/_volume_cut.py` to run that
calculation on the extracted samples before mapping the result and its
units to the requested display axes. The worker carries the applied input
name into the published CSV metadata.
Normal empty or unsupported-data displays can commit without a preview.
Source and worker checks surround callbacks that can replace or cancel a job,
including preparation, labels and final dependent-view updates. Worker result
data and completion signals remain separate from publication ownership.

`PlotHost` supplies one `PlotLifetime` per plot. Before adding a line or
heatmap, reserve the source key with `reserve_overlay` until the receiving
plot adopts the renderer or rolls it back. A nested request for the same
source cannot claim that slot. Recheck `require_open_for_setup` after
callbacks with the initiating session and balance any dataset lease on
failure. Inserting a trace or heatmap transfers its lease to the registry.
Recheck identity after ordering and colour callbacks before continuing or
rolling back. Remove the entry before disconnecting its source, so nested
cleanup cannot release the same lease twice. On a failed trace removal
`NativePlotItem.retire_trace` also removes any remaining curve registration.
Hiding alone would allow Max Traces to restore a retired contributor.
The host stops accepting edits before draining layers or rejecting child
dialogs, while the dataset is still available for cleanup. Native deletion
waits for pending attachments to unwind.

`PlotLifetime` also owns the plot's consumers and native retirement timer.
Use `SourceConsumerRegistration` for an overlay or
cut. Each attachment can release only its own retention. Detach its interval
connection and warning independently, then use the surviving consumer count.
Recheck registration after initial synchronisation because a callback can
remove or replace the attachment. Once native deletion is posted the plot
cannot be retained again.

`is_closed` describes the window. `has_source_owner` also includes retained
consumers. To refresh after close the plot needs both a consumer and a live
dataset lease. Another plot using the same dataset cannot keep this source
alive by itself. The window's
`refresh_blocks_retirement` property combines session and Qt callback lifetimes
through the refresh controller. Disposal waits for startup and publication to
unwind, including nested Qt event loops. The controller tracks active startup
and Qt callback frames independently of the current session, since a callback
can synchronously replace or retire its own job. Final consumer release
resumes retirement. Refresh timers are children of their plot windows. This releases native
widgets and their signal closures during repeated opening and closing, rather
than retaining every closed plot until the application exits.

`windows/_heatmap_image.py` gives primary and overlay images the same raster
policy. Its `ImageItem` subclass uses the inherited device scale, zoom state
and transparency cache. For automatic downsampling it delegates the full
extent to `tools/preview_raster.display_grid` before colour mapping. Only
the paint buffer changes. Cursor values and exports retain the loaded grid.

`windows/_heatmap_viewport.py` owns heatmap viewport state and delayed
detail-reload decisions. `tools/heatmap_resolution.supports_viewport` admits
direct SQL reads and bounded cached grids with reloadable source extents.
Operations that expand a grid cannot be replayed on a cropped input.
Immutable ranges distinguish full source extents,
full-image view bounds, the last accepted image range and the requested range.
For a viewport reload, `plot2d` matches the visible limits, source extent and
cell edges to the requested axes by displayed parameter name. The worker uses
the parameter order captured with that overview, even if the selectors change
again. Only the primary renderer fits its automatic axes to staged extents.
Layers and navigation continue to use the last accepted viewport.
A staged viewport follows its `RefreshPublication` outcome: only a committed
image advances accepted ranges; a failed render remains retryable at the same
range. Nested newer publications retain ownership through outer finalisation.
`_heatmap_viewport_ui.py` supplies Qt range observations, window lifetime checks
and parented debounce timers. Each timer retains its own request token, so
cancelled callbacks cannot load a later source or consume a newer zoom request.
Busy publications retain pending intent, including an explicit return to the
full view. Hidden overlay sources remain usable until their final consumer
releases them. Window observations of viewport state are read-only.
The accepted viewport records whether its full extent came from a completed
scan. A detail read that first sees completion must rediscover that extent
and reapply the current view before publication. This also covers a final
append between a monitor's overview and its detail read.

If colour conversion fails, the committed overview supplies cell edges for
automatic axes even though the image is hidden. A zoomed detail keeps its
selected range. If Qt cannot represent the coordinates, the publication
disables viewport refinement. The default empty range cannot select a subset
of the measurements for the next plot CSV.

`tools/heatmap_resolution.py` converts processing metadata into an immutable
`HeatmapResolutionReport` and formats its summary and details. Source rows,
display cells, estimates, sampling, averaging and interpolation remain distinct.
`PlotProcessor` compares participating readings with occupied cells. A grouped
query or an unfinished plan alone gives no evidence of averaging.
`explicit_resolution` settles a known result before any fallback.
Missing or invalid counts stay unknown. Fallback grid-size comparisons never
infer sampling or interpolation, and a cropped view alone is not evidence of
reduced resolution. Full-resolution volume planes and frozen slices retain their
explicit resolution status.

`windows/_heatmap_resolution_state.py` uses `StagedDisplay` to stage the
report with its `RefreshPublication`. The viewport and report share
`CLEARED_HEATMAP_OUTCOMES` to handle a cleared image. The separate
`RESTORED` outcome retains the prior viewport, resolution and samples on
cancellation. Volume and cut records also retain their accepted samples
when their renderers can restore the previous display. Only a committed result replaces the accepted explanation;
a cleared failed display or retired source has no warning. Nested publications
cannot overwrite a newer report. `_heatmap_resolution_ui.py` owns the warning
button and dialogue. Reports settle for hidden sources too, releasing completed
workers and rollback snapshots without requiring a UI observer. The adapter
updates an open explanation after a commit and dismisses it
when no report applies. The plot window supplies existing in-memory observations
and coordinates publication; reporting does not acquire data or query a database.

`src/qplot/windows/_dataset_handle.py` defines the small `DatasetHandle`
structure used by the main window and plot windows to track an open dataset,
its active plot-window user count, and any delayed-release timer.
The dataset registry owns binding, lookup, retention, release and eviction.
Its mapping exposes read-only observations. A plot receives a view of its own
entry during construction. It gains a user only after initialisation, signal
connections and source checks succeed. A nested selection change or grace
timeout cannot close the borrowed dataset during setup. Failure releases
only newly acquired or otherwise unowned resources. Eviction invalidates the
view even if a later plot reuses the key. Reading a plot's dataset never loads
one or alters a timer. Action methods still decide when to check the source
and when to request recovery. A plot looks up its
dataset by key. `DatasetKey` equality ignores SQLite sidecars, but an open
plot remains bound to the exact sidecars it accepted. Neither a lookup nor
binding a selected run may discard or rebind a handle that a plot still uses.
On a mismatch the action stops and requests source recovery. Recovery detaches
secondary traces and closes the affected database's plots before evicting
their handles.

`src/qplot/windows/_plot_export.py` contains shared plot output behaviour:
native printing, pyqtgraph export-dialog setup, PDF rendering, clipboard image
copies, high-DPI copies, and SVG clipboard output.

`windows/_export_names.py` owns suggested-name sanitization and filename suffix
rules, including selected-filter precedence, without Qt or filesystem access.
`_export_paths.py` resolves the name before approving its destination and retains
all publication protections.

`_plot_source_promotion.py` owns `plan_removal`. The settings dialogue checks
the entire pending selection, including hidden previews, for both its Remove
button and its explanation. The window checks again on removal and promotion
revalidates before constructing a replacement. The bottom surviving full
source takes over. Cuts can stay as overlays, and a transposed line with
active operations blocks promotion rather than changing their input axis.
The replacement restores source controls, retained datasets, then rendering
settings. The axis owner supplies displayed ranges and links. Colour transfer
uses the shared range and filters without copying the old volume scope.
The outer operation retains replacement-window ownership and rollback. Restore
averages after layer mappings and viewport, and trace limits after averages.
Adding a 3D dataset uses the same transaction to rebuild the composition with
a `plot3d` owner and retain ordinary datasets as overlays. The new owner reads
its own volume and owns its slice selection; it does not follow another visible
viewer. Removing the volume promotes an ordinary source. A composition permits
one volume, and volume plane changes leave ordinary overlay mappings fixed.

`src/qplot/windows/_plot_feedback.py` contains shared plot-window status,
state-overlay, error-dialog, and shortcut helpers. Keep common plot-window user
feedback there instead of adding more status or message-box methods to
`_plotWin.py`.

`src/qplot/windows/_plot_axis_scaling.py` contains the shared plot-axis scaling
mixin and the custom axis item used for power-of-ten unit labels. It owns the
axis editor opened by double-clicking a plot axis.
It also owns the coordinate views, their geometry and the propagation of
gestures and range changes. Traces and heatmaps ask `axis_pair_viewbox` for
their coordinate owner independently of their drawing order. Each secondary
view and its signal handlers are installed once. For each drawn axis,
`_share_axis` links the range and direction of every view using that axis.
The combined view follows the top and right axes independently. Links
between windows share ranges and leave each window's direction independent.
Within one scene, `LinkedViewBox` copies the exact limits between views
sharing a data rectangle. A round trip through screen pixels can exclude
an end sample. Including the painting margin in a secondary view can shift
a reversed scale by more than a pixel.
Line plots track geometry changes because an axis label can shift the origin
without resizing the view.
Heatmaps retain their native Auto handling. Manual and automatic range writes
share the same guard against interpreting a preview as independent navigation.
`range_link_views` enumerates each independent range once. An unused side
can still own a link. The editor retains that target for removal and pauses
links between different orientations or scales before copying view coordinates.

`_plot_axes.py` defines the four axis identities, their aliases, dimensions,
sides and tooltips. The drop planner, side selectors, renderers, cursor and
range editor share these definitions. Swapping axes transposes the assignments
of both renderer types and the settings owned by the edit session.

`PlotAxisSelection` reads an `AxisSwap` from the primary renderer. This
describes the physical pair, whether a change is available and how to request
it. A line exchanges its samples immediately. A heatmap keeps its displayed
coordinates until publication, even if its selectors already request a retry.
Volume depth and fixed cut coordinates have separate controls. Each appearance
editor uses one `SwapAxesControl`, including when a mixed plot changes primary
renderer. Side controls store side keys independently of their captions.

`tools/native_transform_math.py` owns sample differences, secants, interpolation
and FFT sampling policy. Preflight, rendering, snapping and transformed CSV
use the same finite, ordered input and interval checks. A supported interval
must be closer to one mean step than to zero or two. This also means every
interior reading has a non-zero interpolation weight at some uniform target.
Local and accumulated timing errors are checked in sample units. The
round-off allowance for constructing the endpoint grid is capped at
`sqrt(eps) / pi` samples, limiting phase error at Nyquist to `sqrt(eps)`
radians for binary64 epsilon `eps`. Larger deviations on supported grids
use linear interpolation. `NativeSpectrum` records that decision alongside
the coefficients. `windows/_native_transforms.py` keeps it with the mapped
trace for axis and CSV labels and owns PyQtGraph display checks. Snapping
and averaging use its physical trace adapter to apply `TransformedTrace`
without constructing a second renderer. A logarithmic axis excludes
nonpositive samples from the display precision check. The logarithmic and
heatmap renderers and projected thumbnails use the scale test in
`tools/display_precision.py`.
For a rounded collision they compare binary64 spacing with one part in
65,536 of the mapped span, including active manual colour limits. The
conservative margin is independent of any measurement units. Lost whole
counter steps remain protected even on wider scales. Linear coordinates use
the stricter distinct-position test. None of these display decisions changes
the calculation or the samples available to CSV.

Subtracting the acquired mean gives exactly zero DC on a finite uniform
grid. On a resampled grid the shift still uses the acquired mean. The DC
magnitude can then reflect the difference between the two means.

`tools/sample_statistics.py` computes finite means for the FFT and other
measurement summaries. Large binary64 traces feed one compensated sum in
cancellable blocks. Where an exact mean is needed, for example to restore
an offset after interpolation, each block groups integer significands by
exponent. A block of 1,024 significands of up to 53 bits fits in signed
64-bit bins. Python integers combine the bins and blocks before division.
Extended precision and mixed recorded types retain their scalar arithmetic.
For mean subtraction, `plot_tools.py` rounds residuals against the exact
mean. Vectorised subtraction tracks its own rounding error and bounds the
remaining correction. Where both bounds round to the same value the result
is determined. Ambiguous residuals use exact arithmetic.

`src/qplot/windows/_range_entry.py` shares the Min / Max and Centre / Span
input selector between axis and colour-scale dialogs. It retains canonical
endpoints when changing the display format; each dialog continues to validate
and apply range edits through its existing plotting methods.

`src/qplot/windows/_plot_marquee.py` contains the shared marquee selection
mixin used by plot windows. It owns marquee drawing, dragging, zooming, stats
dialogs, and base context-menu actions. Plot-type-specific snapping and stats
live in `plot1d.py` and `plot2d.py`.

`src/qplot/windows/_plot_state.py` contains the plot-area state overlay used
for loading, waiting-for-data, and worker-error messages. Keep state-display
styling there rather than embedding overlay widgets in individual plot types.

`src/qplot/windows/plot1d.py` extends the shared plot window for line plots. It
owns main line rendering and line-plot marquee statistics.

`src/qplot/windows/_plot1d_snap.py` contains the line-plot snap-to-trace mixin.
It owns the snap shortcut/menu action, nearest-point lookup, snap status
readout, and snap marker display.

`src/qplot/windows/_plot1d_traces.py` contains the line-plot trace mixin. It
owns secondary trace controls, added-trace refresh handling, trace styles
and cleanup of hidden trace windows.

`_mixed_plots.py` owns primary identification, source lookup and the immutable
front-to-back `plot_item_order`. New datasets appear at the front. Reordering,
restoration and promotion share one update of the drawing layers, axis labels
and colour bar. A deliberate reorder installs both renderer registries in the
new order. New overlays append to the registries, so their label priority
can differ from the drawing order. Cancel restores both priorities and
promotion keeps the order in which the replacement rebuilt the sources.
The first heatmap provides a stable compatibility reference on a line plot.
Drawn layers supply the current colour caption and scale.
The axis owner groups traces and heatmaps together for automatic limits,
using the same side definitions that control which axes can be edited.
`_plot_appearance.py` shares row movement and permutation validation with
standalone editors. The trace and heatmap owners provide detached style
values and apply edits to their own renderers. The dialogue retains an opening
`PlotAppearance` and previews removals by changing visibility. Cancel removes
additions and restores styles and order before linked axis settings. The
original edit session decides whether a deferred addition still belongs to
its target. Trace, heatmap and volume additions recheck that decision after
the axis warning closes. A settings request carries its edit session through
volume construction and refresh independently of the selected table row.
The new volume takes its overlays from the composition after approval, so
another addition completed during the warning is retained.
A preview identifies each source by its full trace key, including the cut
number. Database replacement asks each plot to release matching overlays
and the dialogue drops any pending removals for sources that disappeared.
During a preview the plot binds the dialogue to its editors. The axis owner
attaches its controls and identifies the axes whose settings need saving.

`_plot_drop_axes.py` uses named axis identities and candidate
priorities to select compatible axes before mutating the target plot.

`_axis_edit_session.py` keeps the opening axis settings and the edits owned
by the current dialogue. Temporary replacements and linked windows are held
weakly. Cancel restores only the linked previews whose settings and range
revision still match. Cancelling a nested preview returns control to the
previous editor. A later independent edit survives, even when the user
navigated back to the same limits. Closing the editor's plot also unwinds
outstanding previews in surviving windows.

`src/qplot/windows/plot2d.py` extends the shared plot window for heatmaps. It
owns heatmap rendering, hover pixel display, and marquee colour scaling.
When a toolbar or dock changes size, the heatmap keeps its viewport across
two layout passes. A new range edit, pan, linked navigation or reset to Auto
retires the pending restoration so it cannot undo the change on either plot.
`LinkedViewBox` in `_plot_data_viewbox.py` reports changes received from
either end of a link on primary and secondary axes. Secondary views already
schedule their own heatmap reloads when their ranges change.

`src/qplot/windows/_plot2d_layers.py` owns secondary heatmap layers added by
preview drag-and-drop, including per-layer renderers and opacity controls,
hidden source-window refresh ownership, shared colour bar membership, and layer
cleanup. Both failed attachment and removal call `HeatmapLayer.retire`. A
failure to detach one renderer leaves the other renderer, the source
connection and the host's dataset lease free to retire independently.

`src/qplot/windows/_source_consumer.py` owns each secondary trace or heatmap's
shared source-consumer registration and hidden-source interval connection.
`attached_plot_sources` snapshots immediate sources before callbacks can
change the registry. A title counts entries. A plot action visits each
source once. The main window's `_shared_refresh.py` also follows retained
volume parents and breaks cycles. Frozen plots keep their captured projection.

The volume window in `plot3d.py` owns cut registration, active selection and
release. A dependent cut requests attachment, activation and detachment through
the parent. Only a registered cut can become active. The parent clears
selection and hides the marker before asking the scene to remove it.

A new secondary line owns rollback until it is attached. Its host then owns
rollback of the picker, line and dataset lease until registration completes.
Release is idempotent. The line and heatmap owners decide when their final
consumer should stop refreshing. The registration then asks the source's
`cancel_plot_refresh` to stop its monitor once, reset dependent timers and
fence the worker. Heatmaps also cancel a standalone worker when the source has
no refresh controller.

The layer mixin compares ordered renderer identities with the live PyQtGraph
colour bar bindings. Rebinding disconnects the old level signals, including
when the final heatmap leaves a line plot. PyQtGraph can replace the list
before it finishes connecting the meshes. If binding fails, the layer mixin
discards partial bindings so the next update can restore the surviving
renderers. The mixed plot decides when to hide or show the bar.

`windows/_colour_limits.py` checks for finite, ordered endpoints. Rendering
also requires a representable span. The module owns manual colour limits and the
snapshot field used to restore them on volume rollback. Heatmaps, overlays
and the range editor read the same automatic-mode decision. Retaining or
releasing limits does not redraw the bar. The caller still controls when to
fit, render or retry a rejected display. A frozen slice retains the limits
shown at capture. The volume window separately remembers which automatic
scope to resume after unlocking.

`src/qplot/windows/_plot2d_colorbar.py` contains the heatmap colour bar mixin. It
owns colour autoscaling, colour bar interaction handlers and the selected
colour map. The picker and layer previews use the same public map queries.
`colour_map_name` observes an existing selection without making one during
plot promotion. `current_colour_map_name()` resolves the saved choice on
demand. A bundled map can be checked against exclusions without enumerating
external catalogues. Opening the chooser still requests the full list.

`src/qplot/windows/_plot2d_colorbar_dialog.py` owns the colour scale dialog,
colour-map chooser table, and persistent colour-map filter controls used by the
heatmap colour bar mixin.

`src/qplot/windows/_plot2d_sweeps.py` contains the heatmap sweep/cut mixin. It
owns horizontal and vertical cut creation, cut-line cursor behaviour, keyboard
movement, grouped dragging, and synchronisation with 1D sweep windows.
The menu retains displayed parameter names and cell centres. Ordinary and
frozen heatmaps resolve the requested fixed parameter and exact centre
against the grid at activation. A displaced or missing centre cannot select
another row by index.

`windows/_subplots/subplot2d.py` publishes an ordinary heatmap cut through
the same render scope as its parent. Its `_SweepSnapshot` keeps the exact grid
and row references, fixed coordinate, axis selection and CSV grid description.
The separate axis request saves only the controls and queued intent it changes
before a worker starts. If drawing fails, the cut rebuilds its line, title and
slider from the restored state. Only a committed cut updates its parent's
marker and notifies overlays.
The ordinary cut reads independently of the parent. It checks that the
fixed coordinate still exists before drawing the candidate row.
An explicit axis change selects a new fixed parameter
and index instead. Nearest-coordinate snapping remains available for
interactive probe movement.

`src/qplot/windows/_colorbar.py` contains the heatmap colour-map catalogue,
filtering helpers, preview rendering, and colour bar table items used by
`_plot2d_colorbar.py`.

Its filter specification registry is also the source of broad filter labels,
settings keys, control names, and catalogue groups for the colour scale dialog.
The existing subtype rules and transactional settings persistence stay separate.

Use the shared base only for behaviour that should apply to both line plots and
heatmaps. Keep plot-type-specific interaction details in `plot1d.py` or
`plot2d.py`.

## Main Window Widgets

`src/qplot/windows/_widgets/treeWidgets.py` contains the run table, run details
tabs, copyable metadata tables, and delegates used by the main window.
Use `RunList.metadata_for_guid` to read a copy of the row fields for selection,
preview and CSV suggestions. The row ID comes from `run_id_for_guid`. Neither
operation opens the database or gives callers a tree item.

`src/qplot/windows/_widgets/run_list_items.py` contains run-table support
widgets and items: measurement preview cells, setpoint-count delegates, and the
sortable tree item used by the run list.

`src/qplot/windows/_widgets/details_tables.py` contains copyable table/tree
widgets, wrapped-value delegates, and helpers for rendering and copying nested
metadata values in run details and statistics dialogs.

`src/qplot/windows/_widgets/_item_text_colour.py` finds the colour that the
theme gives an item's text. Use it in any delegate that paints its own text, so
that selected and hovered rows keep the colours defined in the style sheet.

`src/qplot/windows/_widgets/_run_formatting.py` contains pure run-list and
run-detail formatting helpers. Prefer adding display formatting there so it can
be tested without constructing Qt widgets.

`src/qplot/windows/_widgets/preview.py` creates and renders run preview
thumbnails. It also handles preview selection and drag payloads. Trusted
sessions receive decoded Stage 5C images from the bridge; retained compatibility
paths may still use the bounded legacy preview queue. The widget checks its
source binding before and after the read and assembles each QImage.
`PreviewTab.accepts_plot_preview` checks whether a provisional image could
fill a pending or unavailable measurement. The plot asks before rendering
on the GUI thread and the tab checks again before accepting the image.
Neither check changes cache order.
`datahandling/snapshot_preview.py` opens a protected snapshot, resolves each
measurement's axes and column types, and delivers one bounded result at a time.
Its cancellation signal and deadline cover snapshot acquisition and queries.
`datahandling/snapshot_heatmap.py` builds one spatial plan. If SQLite cannot
execute the grouped query within its limits, the streamed reduction uses the
same plan. Interruptions and other failures propagate.
`tools/preview_gridding.py` owns the sampled
grid, row and cell budgets and spatial grid dimensions. `tools/preview_raster.py`
owns precision-preserving conversion and display policy (see
[Heatmap preview semantics](#heatmap-preview-semantics)).

`_widgets/_preview_controller.py` owns that snapshot preview queue, priorities,
worker sessions, generation changes and deferred starts. Widget observations of
jobs are read-only. Construction, signal-connection, loading-feedback and pool
submission failures release the failed slot, report the error and permit an
explicit retry. Synchronous completion waits for successful submission; retired
or duplicate callbacks cannot publish over a newer job. Retired running workers
remain visible to shutdown until their completion callbacks release them.
`_preview_ui.py` supplies source validation, GUI-thread signal connections,
parented timers and widget feedback. Its reference to the owning widget is weak,
so the controller's destruction callback cannot retain that widget in a cycle.
One finaliser closes the controller and cancels retained work on either native
widget destruction or Python collection. It keeps the cleanup callable alive
while cyclic widget/controller ownership is collected, and runs only once.
Numerical preview generation, cache policy
and the trusted derived-data bridge remain separate from this ownership change.

The operation panel in `windows/_widgets/operations.py` owns the editable
draft and the last successfully applied `OperationsState`. The refresh
controller owns the latest submitted Apply, queued or in flight. Compatible
navigation takes that submission into the replacement load. For live and
frozen slices a swap transposes the submission, draft and accepted operations
separately. A different plane or incompatible limit can block navigation
before selectors change. Passive reads use the published calculation.
Failure or withdrawal retires the submission without publishing its values.
Operation identity, input types, help, defaults and transposition pairs live in
`tools/operation_registry.py`. The editor uses the specification even when the
display label or placeholder changes. Its validated value is bound on Apply.
Promotion copies ordered panel state through `capture_state`/`restore_state`,
including exact editor text and Apply generation, without using display labels
as operation identifiers. This state is transient, not a settings format.
Each operation row owns explicit read, reset, and validation methods. The panel
compiles their validated values into ordered calls; it does not parse editors
or resolve placeholder defaults itself.

`src/qplot/windows/_widgets/dropbox.py` and `toolbar.py` contain smaller
reusable UI controls used inside plot windows.

## Data Loading

`tools/__init__.py` exposes `data2matrix`, `unpack_param` and `loader` lazily.
Importing numerical modules such as `heatmap_geometry`, `heatmap_gridding`,
`preview_raster`, `sample_statistics`, `finite_means` or `native_transform_math`
must not import Qt, QCoDeS or the plot worker. `general.py` needs QCoDeS only for a type
annotation and imports pandas only when constructing a dataframe. Internal
worker code imports helpers from their defining modules, avoiding a cycle
through the package exports.
`tests/infrastructure/test_numerical_imports.py` enforces this boundary in fresh
processes with the application dependencies blocked.

`windows/_csv_batch_review.py` defines the actions available for each
destination. The combo box stores the action name separately from its
caption. Approval checks the key against the current destination. An unknown
or inapplicable choice keeps the row under review. The export transaction
still verifies the destination at publication.

`datahandling/export_data.py` selects exportable measurements and expands CSV
columns within each acquisition record. Keep its singleton broadcasting and
nested object-cell handling separate from plot flattening: the two paths have
different input contracts. GUI actions retain destination approval and publication.
The same module assembles dataframes with precision-preserving pandas dtypes.
The controller supplies aligned measurement columns lazily, so each frame is
assembled before the next measurement is read.

`datahandling/csv_export.py` streams raw CSV from a fixed run prefix. Trusted
exports request the descriptor and prefix from the existing broker; fallback
exports acquire and close their own read-only dataset. Physical row-ID paging
and bounded NPY slices avoid materialising every measurement as a dataframe.
Each parameter tree expands acquisition records independently before the trees
are joined side by side. Exact integers, extended floats, complex values,
singleton broadcasting, and missing trailing cells retain their CSV semantics.

`windows/_run_csv_export.py` captures the run identity and measurement selector
without a GUI-thread data read. It prepares single or batch destinations before
queuing work. Batch requests retain the selected GUIDs through modal dialogs;
each run gets its own committed prefix when its worker starts. Switching or
closing the main database cancels its pending raw exports.

The plot retains its source's incomplete-view warning independently of
temporary status messages. It checks again when a load finishes and retains
the warning for the life of that plot, since an earlier calculation may
still be displayed. Raw CSV records the protected reader's status
and plot CSV captures the status of the selected sources with their data.
`CsvExportReceipt` carries the row count and possible incompleteness to the
completion message and export history without retaining a window or changing
the file's columns.

Thumbnail group exports capture `(GUID, parameter name)` targets from the run
table or selected-run Preview pane. They use the same batch destination
approval and source validation as row exports, with one measurement per file.
Filename allocation disambiguates collisions before any writer starts,
including measurements sharing the optional QCoDeS run-based filename format.

`windows/_export_tasks.py` owns one bounded serialisation pool and a nonmodal
progress window. The manager's active tasks protect queued destinations and
sources during registration. Workers become eligible for dispatch only after
signal and row setup succeeds. Cancellation and window-close warnings use
the same per-owner view of active tasks.
Writers receive only frozen inputs, cancellation, progress,
and the owned stage path. `StagedExport` in `_export_paths.py` separates worker
serialisation from GUI-thread publication. It revalidates the source, destination
and active database protections before publishing the file. Cancellation
discards the stage and retains an existing destination. Shutdown counts tasks
until GUI cleanup finishes, including cancelled queued tasks; completed history
releases callbacks and Qt/data owners. A completed error retains a bounded
diagnostic after handing the original exception to the failure callback.
Registration follows construction of all controls. Rollback and completion
use the same summary update. Publication checks cancellation under the task
lock after the final validators and before either atomic name operation.

`windows/_export_sources.py` defines the `DatabaseSourceOwner` contract.
The main window, plots and export manager register weakly with
`_export_paths.py`. Each provides a tuple of frozen `DatabaseInstance` values
on the GUI thread. An explicit export owner can also provide this contract.
Visibility has no bearing on protection. Deleted Qt owners, finished main
windows and closed plots without retained traces contribute no stale identities.

* The main window combines the committed view, selection, generation and
  replacement sources, information worker, load, refresh and detail controllers,
  preview and trusted bridge, retained datasets and outstanding plot workers.
  A completing load keeps its session protected until nested callbacks return.
  Pending and retired services remain protected until ownership transfers or
  the zero-wait reaper confirms shutdown.
* A plot contributes its key, worker and retained handles, including hidden
  sources. The registry preserves a handle's own observations when they differ
  from its key, including during delayed eviction.
* The export manager retains each queued or active request's source observations
  until GUI cleanup. Completed history has no claim on a database identity.

Collection preserves every captured main and sidecar identity before combining
paths. Equality of two main files alone would discard distinct sidecar sets.
Each GUI validation expands both logical and resolved paths to include the
three SQLite sidecar names, even when absent, and unions current evidence with
the original approval. The writer uses only the frozen approval. The independent
header, alias and file identity checks also protect files outside these owners.

Both database-copy commands in `windows/_database_export.py` request a
`standalone_database` destination. The command checks the selected source and
load generation. `ExportDestinationTransaction` requires a new main file and
absent SQLite sidecars at approval, before staging and before publication,
including after the final stage verification consults active owners. Checks
use directory-relative metadata where available and treat inspection errors
as failures. Existing-file format validators still run only for replacements.

The Windows rename or POSIX hard link atomically refuses an occupied main
filename. It cannot reserve the three sibling names in the same operation.
After private stage cleanup, `StagedExport` checks the folder, the main file's
identity against the stage and the absence of sidecars before reporting success.
These observations cannot prevent another process changing the files later.
If verification fails, the export history records a failure and offers no
action to open the file. qPlot leaves all public entries in place. Another
process may already be using the new main, and a pathname unlink could remove
a different file even after an identity check.

For the [database-copy source checks](trusted-live-reader.md#explicit-database-copy-export),
the backup process compares its pre-open baseline with the trusted reader's
observation. This rejects a different set of already accepted sidecars even
when the main file still matches. Native proof of SQLite's open handles and
the separate snapshot reader's consistency and WAL provenance checks remain
mandatory on their respective paths.

For selected runs the table supplies each run ID together with its GUID
before the Save dialogue. The export checks the pairs in the private backup
before filtering it. New runs can be appended without changing those pairs.

The copy watchdog measures page progress within each backup attempt.
A backward jump starts a new attempt. The restart cap, silence deadline,
single-step deadline and total deadline are independent. The GUI checks
source continuity again after destination callbacks.

Plot CSV captures copies of loaded arrays and operation flags on the GUI thread.
`tools/plot_csv.py` transforms and serialises those detached values in the worker.
Line exports explicitly select underlying or native-transformed samples.
Heatmap exports use the selected layer's loaded grid and its matching
metadata. Neither mode triggers a source read.

`_numeric_arrays.py` shares NPY header inspection and bounded numeric BLOB
slices. The worker retains ownership of its read-only SQLite handle; preview
decoding requires real setpoints and permits complex measurements with the
selected projection, subject to the preview sample budget. Header
inspection does not allocate or deserialize payloads.

`datahandling/database.py` owns background database workers and reports.
Its access check launches `_database_probe.py`, which accepts the source path,
quarantined-WAL flag, time budget, and observed identity and delegates to the
read-only reader. The parent retains timeout, cancellation, and process reaping.
`_database_info.py` formats already collected diagnostic summaries; SQL reads,
source checks, and worker publication stay in `database.py`.
`cloud_files.py` owns cloud-placeholder detection and cancellable hydration;
it runs the standard-library-only `_cloud_prefetch.py` helper in a subprocess
so a stalled OS read cannot block the GUI. The helper opens files only as `rb`.

`_sqlite_identifiers.py` shares literal identifier escaping. The trusted
metadata boundary retains its stricter validation, while snapshot callers
retain their existing conversion to text. This helper neither opens databases
nor determines what a reader may query.

`src/qplot/datahandling/readSQL.py` contains the cursor-based snapshot query
path. Snapshot callers still use its dynamic cursor and QCoDeS-compatible
operations; the trusted reader is not presented as a DB-API connection.
`trusted_presentation.py` bounds UTF-8 prefixes and preserves complete characters
for both selected-run fields and snapshot nodes. Each caller supplies its own
byte budget and any additional text for opening a full value. Basic rows and
parameter views use `run_metadata.bounded_dependency_names` for the same
one-entry overflow probe and ordered deduplication after shortening. These
labels have no role in constructing SQL identifiers.

`run_metadata.py` owns shared bounded parameter/shape interpretation and derived
run fields. Both readers use its observed-setpoint publication rules. The run
table and trusted Qt bridge use its progress reconciliation rule to keep
counts, dimensions and size attached to the same observation. A later row
count invalidates earlier observed dimensions while preserving declared plans.
Late details may supply stable properties without restoring obsolete progress.

`src/qplot/datahandling/trusted_live_queries.py` coordinates the trusted
metadata and preview query plans, run cache, and primitive-result publication.
It delegates to four modules with separate responsibilities:

* `trusted_query_types.py` defines the immutable records, source revisions,
  shared result budgets, and executor contract used by the broker, cache,
  rendering, and UI. Those consumers import the types directly instead of
  importing the metadata adapter. The adapter retains its public re-exports.
* `_trusted_query_metadata.py` contains pure parameter normalisation,
  dependency/shape interpretation, and presentation limits. Snapshot readers
  use these functions directly; they do not call private adapter methods.
* `_trusted_grid_sampling.py` chooses bounded grid samples and validates their
  axis orientation. It consumes layout proofs and performs no database I/O.
* `_trusted_result_layout.py` owns the bounded result-table probes and resumable
  verification state. `ResultLayoutQueries` holds both pending evidence and
  completed proofs; `observe_run` advances the same finite queries as before.

The adapter owns one `ResultLayoutQueries` instance. Rebinding the broker's
executor updates both owners without discarding progress. Bootstrap clears all
layout evidence; a changed run GUID or result table discards only that run's
evidence. Queries may yield to higher-priority broker work, so the adapter still
merges results into the newest cached run after the final query boundary.
Layouts are never inferred from a declared shape alone. The query modules do
not own SQLite connections, change VFS policy, or extend transaction deadlines.

Basic runs are paged by
increasing `run_id`; selected-run layouts are paged through a captured
`layout_id` watermark. The basic page defers large description/parameter
scalars; per-run and layout values are byte-preflighted, guarded, cumulatively
budgeted, and explicitly marked unavailable when they cannot safely cross the
fixed public-detail envelope. Database-derived identifiers are quoted, and
related reads use `query_batch()` when they need one repeatable-read
transaction. Plans
validate the current known QCoDeS schema with zero-row `SELECT` statements
against the known tables (and result tables where needed); they do not issue
`PRAGMA table_info`, return cursors or QCoDeS objects, or read result-table rows
when counts, shapes, storage, or bounded setpoint summaries are sufficient.
For current QCoDeS append-only result tables, expensive reads capture the
integer-primary-key `id` watermark. That watermark counts physical result rows;
it is not automatically the number of scientific points because current QCoDeS
may store multiple dependent rows for one logical coordinate. Bounded direct
primary-key probes classify and validate dense/shared, interleaved, or
dependent-blocked regular layouts. If those probes are inconclusive, the
adapter can verify a captured prefix through resumable 4,096-row keyset pages,
retaining only constant-size counters, endpoints, direction/fingerprint state,
and the prior coordinate. There is no database-size or 100,000-row gate and no
whole-prefix `COUNT`/`DISTINCT`/`GROUP BY` or `dbstat` aggregate.

A final capture with a changed row watermark discards the earlier observed
shape, acquired counts and dependent summaries. The declared shape remains
available as a plan. Only a structurally verified layout produces acquired logical
`read_setpoint_count`. A valid shape from the run description can produce a
planned `setpoint_count`, but it is a provisional expected extent whose product
can differ from the acquired logical count of an unfinished run. A full
rectangular captured prefix becomes an observed exact shape and observed
`setpoint_count` only after verification. Irregular or inconclusive acquired
values remain unknown; in particular, an incomplete dependent-blocked layout
without a complete rectangular candidate is not inferred from its plan. Fixed
ID-edge summaries still provide bounded first/last setpoint values, grouped
eight parameters at a time, and result storage remains explicitly estimated.

The Stage 4 application read broker is Qt-independent and belongs to one exact
accepted `DatabaseInstance`. It owns exactly one
`TrustedLiveReaderSupervisor` and persistent helper, serialises all operations,
and carries database/session generation, request identity, priority, deadline,
and cancellation state with each bounded request. Its queue is bounded,
coalesces deadline-compatible duplicates, promotes unfinished requests, applies
backpressure, compacts its scheduling heap to the live queued operations, and
publishes results only through request handles. It exposes no completion
callback facility or callback thread that could hold retirement open. The
deadline-aware control path expires queued requests while query dispatch is
blocked. Blocking open, query, wait, cancel, close, and join work stays on
broker/control threads, not the GUI thread. Initial helper startup is capped by
the active request's remaining deadline.

Broker priority is basic run-list bootstrap, lightweight commit discovery,
selected-run cheap then expensive detail, visible rows in viewport order, and
the remaining rows in stable table order. Promotion does not duplicate work,
and stable-order draining prevents starvation when interaction stops. A bounded
foreground burst advances the oldest background item even under recurring
refresh, while job-free adapter transaction boundaries allow newly selected
work to overtake a multi-transaction background operation without replaying it.
After returning a plot descriptor the broker gives its caller a short
[opportunity to submit the capture](trusted-live-reader.md) before starting
background preview extraction. It holds no source transaction during this
wait. Each active background preview may admit the first step of one
potential plot cache hit. Only the dispatcher changes the cache.
`trusted_plot.plot_cache_key` identifies candidates, and `plot_prefix`
checks the source before returning one. A stale entry yields immediately
after validation. Capture pages never interrupt an active metadata job.
Trusted ordinary selection renders cached basic values and loading placeholders
immediately. The Stage 5 coordinator requests one immutable bounded detail view
with selected metadata and applies it only after database-instance, helper,
coordinator, source, selection-generation, run-ID, and GUID checks. The view is
ephemeral: it is not a fake or eager QCoDeS `DataSet`, private snapshot, or
derived-cache item.
Snapshot-fallback sessions instead stop at cached run-list basics and an
unavailable detail state: ordinary selection starts no selected-detail worker
and prepares no additional selected-detail snapshot. A trusted detail failure
also does not trigger an automatic fallback copy. This is a property of the
selection action, not the whole fallback session: fallback metadata and retained
preview paths can still create private snapshots. Fallback plot actions
(including Auto-plot) and fallback raw CSV actions can materialise a DataSet.

Both selection paths share generation invalidation, metadata capture, selected
ID updates, dataset release, and run-ID control synchronization. Their source
preflight and later mode-specific publication fences remain in each caller.

Trusted selection is owned by the derived-work bridge. Its detail publication
rechecks selection and source identity after each widget update. A per-attempt
token prevents an older reentrant callback from discarding a newer publication
or snapshot session; bounded restoration repairs rows, detail tabs, and preview
selection from the current accepted state. The coordinator retains the identity
of an accepted detail across intermediate verification pages.
`TrustedSourceRevision.same_detail_source` lets the coordinator and Qt bridge
recognise a cursor advance with every other source field unchanged. This keeps
lazy Snapshot requests usable without rereading the detail. Work and cache
keys still include the cursor. Once verification finishes, the
claim for the final revision reads fresh detail if needed. Selection, source
and reader changes still invalidate the earlier identity.

Trusted Auto-plot owns a deduplicated queue independently of selected-detail
and refresh requests. It submits one bounded plot-metadata request at a time,
then uses the same asynchronous plot pipeline as manual plotting. Unavailable
descriptions are operation-local failures that leave the reader session usable.
Retries use bounded backoff; later run-metadata changes wake exhausted requests.
Disabling Auto-plot, committing a database switch, closing the database, and
shutdown cancel the queue. Source identity checks still guard publication.

Stage 5A's `trusted_work_scheduler.py` owns the exact derived priority key
`(run tier, work kind, stable run index)` without materialising one task per
run. The selected run receives metadata, thumbnail, and preview; visible runs
then drain metadata for all stable indices, thumbnails for all, and previews for
all; remaining runs follow the same three lanes. Stage 5B's
`trusted_work_coordinator.py` adds one controlled
worker and a one-result owner-thread marshalling boundary. It permits only one
claim in flight, performs cache and rendering work off the owner thread,
rejects stale exact claim identities before any callback or mutation, supports
append-only reconciliation and database/format/helper boundaries, and coalesces
changes to an active run until all work for its captured prefix can publish.
One absolute deadline covers cache lookup, broker work, rendering, validation,
cache write, and eviction. Recoverable broker pressure is retried with capped
backoff. Exact retry deadlines live in fixed three-slots-per-run arrays, so a
delayed claim neither hides an independent ready claim nor loses its own
deadline; one coalesced timer wakes the earliest retry. Cancelled and stale
outcomes are silent. Append reconciliation and reused-coordinator database
switches install the current selected and visible priority before the first new
claim is allowed to start.

The coordinator keeps continuation readiness/fairness in `_ContinuationState`
and retry attempts/deadlines in `_RetryState`. Reset and append paths share these
records without expanding compact per-run arrays into individual objects.

A progressive full-prefix verifier consumes at most one page per owner turn
and re-evaluates priority at every boundary. Ordinary pages carry up to
4,096 rows. For completed, dense, single-signal 2D sweeps in reversed bands,
the verifier checks up to 262,144 IDs per aggregate query and retains a single
summary. Sampling and rendering reverse the order of the bands while
preserving the acquisition order within each band.
Progressive metadata is a per-run dependency. Strictly higher-tier work and a
ready selected thumbnail or preview always win. Within the same tier, ordinary
work receives at most three claims (one sibling metadata/thumbnail/preview
sequence) before one paced continuation page is aged in. The selected run gets
extra pages while the other runs retain their turns in the rotation.
Newly selected work pre-empts at the next boundary. Without a ready selected
image, bounded aging admits a remaining-run metadata claim within eight
foreground claims. A coalesced wakeup leaves at least 1 ms before automatic
continuations. The broker reports whether a subscribed heatmap reduction is
in progress, including between query pages. Only then does the coordinator
space automatic restarts at least three seconds from the preceding claim.
The wait precedes admission and consumes no request deadline. A new selection
or viewport promotion clears the extra delay even during an active claim.
Ordinary pacing resumes on the next owner turn after the last reduction
finishes or loses its last subscriber. An inconclusive page is parked as
metadata-only work: it produces no derived render, publication, or cache write,
and blocks only that run's image kinds. Once verification is conclusive, the
normal metadata claim renders, publishes, and attempts its cache write once;
the thumbnail and preview claims can then each do the same once. Thus the final
output is published exactly once rather than once per verification page.
Accepted state for a compatible append resumes at the previous physical cursor
instead of retaining or rereading the prefix; incompatible evidence fails
closed.

Stage 5C's `windows/_trusted_derived_qt.py` is the single Qt ownership
boundary. `MainWindow` owns one `TrustedDerivedQtBridge`, which in turn owns at
most one active coordinator. Worker and retry threads can request only one
coalesced queued wakeup. The bridge drains `coordinator.poll()`, validates the
exact database instance, service, generation, stable run identity, source
revision, helper incarnation, and work format, decodes bounded PNG bytes, and
mutates widgets only on the GUI thread. Selection and the actual sorted or
filtered viewport feed stable scheduler indices through one coalescing Qt
timer; neither scrolling nor selection rebuilds the coordinator. A committed
cheap run-list baseline is installed before coordinator binding, cache access,
derived extraction, rendering, or image decoding begins.

The bridge publishes the fields, parameters and setpoint summaries together
as one `DerivedRunMetadata` per GUID. Its read-only `derived_metadata` lookup
also serves the distribution checks. Immediate selection, delayed metadata
and metadata errors share the overview renderer. A nested selection or
publication can supersede a widget setter. On return the bridge replays the
current detail or overview, subject to the same bounded repair as a late
rich-detail setter. Run-table patches and background cache entries do not
themselves select a run.

The bridge does not retain decoded images. `PreviewTab` is the sole retained
owner of full trusted previews and enforces independent 512-entry and 128 MiB
limits; its currently displayed pixmap may outlive an evicted cache entry only
as widget state. Run-list thumbnails are owned only by the fixed set of inline
preview cells, and databases above the inline-preview threshold skip thumbnail
decoding in Qt. Selecting an evicted preview uses the scheduler's exact
database/generation/run/kind replay operation, normally rehydrating from the
Stage 5B disk cache without clearing completed metadata or thumbnail state.
Changing selection can independently request ephemeral detail with selected
metadata.

The current selection's richer Raw key-value, Metadata, and Snapshot tabs use
one bounded ephemeral selected-detail read attached to selected metadata work.
It is fenced by database, helper, coordinator, source, selection generation,
run ID, and GUID, and is neither written to the derived cache nor retained for
another selection. Changing selection cancels or makes the old result stale.
Metadata and Raw presentation normalisation distinguishes structural omission
from local cell compaction. Their node, depth, container, aggregate-text,
upstream, and protocol omissions produce the global `[truncated]` marker. A
scalar that is present but too long for a cell instead receives a bounded path,
an explicit local marker, its exact UTF-8 byte count, and a non-error `[display]`
summary. Exception-like fields use a bounded head-and-tail cell representation.

Snapshot has a separate lazy model. The broker fetches at most the existing
4 MiB source limit through the pinned trusted reader, then a bounded iterative
scanner validates every token without constructing the complete Python object
tree. The Stage 5C bridge extracts the accepted source from the publication,
strips it from retained/Qt-facing detail, and keeps at most that one current
selection's source outside Qt. It is never written to the derived disk cache or
retained per run. Later page and value requests scan that in-memory source; they
do not open SQLite or weaken the invariant that main, WAL, and rollback-journal
handles are physically read-only and only SQLite's exact SHM coordination may
modify source-side state.

The initial Snapshot view and each expanded container contain only one page of
direct children. A continuing page has at most 127 data rows plus one
`Load more…` row, so the Qt parent has at most 128 newly materialised children;
a final page stays within the same 128-child ceiling. Every page independently caps displayed
text, including the control row, at 32 KiB. Containers receive children only
when expanded; the top-level QCoDeS `station` container is expanded by default
and requests only its first page. A shortened Snapshot scalar has its own exact
**View Full** request. A validated complete source is `available — loaded on demand`;
pagination is not truncation. `malformed`, `truncated`, or `unavailable` remains
reserved for genuine malformed input, source/detail size omission, excessive
depth or scalar size, changed-during-read, or comparable
acquisition/validation failure.

`windows/_snapshot_session.py` owns the retained raw Snapshot source, session
cancellation, and the dedicated single-worker executor for lazy pages and values.
It admits at most two submitted or queued requests in total. Its completion
callback only queues a result and requests a wakeup; the Qt bridge drains those
results, validates its current database/selection state, and updates widgets.
The session revalidates each result individually because publishing a previous
result can reenter the UI and change selection. Shutdown cancels the session
and closes the executor without waiting; liveness and diagnostics continue to
account for unfinished futures.

Every request and result is tied to the exact `DatabaseInstance`, bridge binding,
helper incarnation,
source revision, coordinator and selection generations, run ID and GUID,
Snapshot-session token, parent handle and continuation cursor, and deadline.
Those identities are checked before submission and again before owner-thread
publication. Selection changes, database switching or same-path replacement,
helper restart, source revision, timeout, and shutdown cancel or make results
stale. Only the GUI thread mutates widgets or creates images and dialogs.

One identity-deduplicating, 4 MiB registry retains exact strings referenced by
the Metadata and Raw views for the current accepted detail only. Qt tree items
hold bounded identifiers and paths, never the exact strings. One reusable
read-only dialog materialises a selected string on demand; clipboard mutation
occurs only through its Copy action. Selection, database, source revision,
coordinator generation, helper incarnation, same-path replacement, and shutdown
boundaries clear the registry, remove item identifiers, and discard any open
dialog before stale publication can be displayed. Raw expansion is restored by
bounded paths for the same run; Snapshot expansion follows its independently
bounded page protocol.
This path does not construct a QCoDeS `DataSet`, open a private snapshot, or
turn a trusted-session error into an automatic fallback copy.

`trusted_live_queries.py` and `trusted_live_service.py` expose the corresponding
fixed derived-source operation through the existing persistent broker and
helper. One repeatable-read batch captures the run GUID/table identity, current
schema, indexed physical `MAX(id)` watermark, and guarded run-description
facts. A structurally proved 2D layout uses at most 4,095 representative
primary-key rows spread across both complete logical axis extents, preserving
exact endpoints, small axes, mirror symmetry, orientation evidence, and each
dependent's physical row pattern. Sources without such a grid proof use the
bounded generic fallback of 15 primary-key windows of 256 rows plus the newest
256-row edge. The complete observation still has at most 33 columns (the `id`
plus 32 source columns), 4,096 retained rows, and 135,168 cells. There is no
OFFSET, complete result-table materialisation, or large-result
COUNT/DISTINCT/GROUP BY plan.

`trusted_derived_rendering.py` converts that immutable
primitive observation to versioned metadata or deterministic PNG bytes without
Qt, Matplotlib, QCoDeS DataSets, pickle, cursors, or database handles. For 2D
data it renders declared dependency 0 vertically and dependency 1 horizontally,
independent of which axis changed fastest physically; reversed and serpentine
acquisition is restored to scientific orientation. Nearest representative
source-domain bins cover both full extents, missing and not-yet-measured cells
remain neutral, and finite cells use the shared Viridis table in
`tools/preview_raster.py`. A non-uniform axis maps pixels to the nearest
sampled bin by its recorded setpoint, using only coordinates already in the
bounded sample; an axis with unmeasured bins or evenly spaced coordinates keeps
the source-index mapping. Each pixel shows one representative sample rather
than a spatial mean, so a large regular scan with fine periodic structure can
alias; this is the accepted cost of adding no grouped query. Scalar heatmap
previews retain integer samples and exact bin means until colour normalisation.
The renderer version in the cache key prevents reuse of older images. Dependents are
rendered independently, so a missing cell in one does not blank another;
thumbnail and preview sizes share the same scientific mapping. A singleton
finite 1D point is explicitly visible. The renderer caps dependents/images at
8, each dimension at 2,048 pixels, decoded image bytes at 16 MiB, encoded image
bytes at 8 MiB, and the retained payload at 16 MiB. Payload schema, graph, text,
binary, and image fields are validated before retention. Unsupported, empty,
malformed, non-finite/extreme numeric, or higher-dimensional sources become
bounded descriptions.

`_trusted_preview_raster.py` provides pixel/line drawing and 1D rendering for
scalar and array previews, and re-exports the exact numeric normalisation and
Viridis colours of `tools/preview_raster.py`, which the snapshot preview also
uses. Neither renderer imports the other for these primitives. Payload
validation and PNG encoding remain in `trusted_derived_rendering.py`.

`trusted_derived_cache.py` cache format version 3 stores only canonical,
type-tagged keyed entries under the absolute platform application-cache root
returned by `trusted_derived_cache_root()`. SHA-256 filenames and an internal
version, complete key, length, and payload checksum are verified before
decoding. The cache uses same-directory exclusive temporary files and atomic
replacement; faults are misses or uncached results. Defaults cap an entry at
16 MiB, the
cache at 256 MiB and 2,048 entries. An initial inventory above the 4,096-file
recovery window is not accepted as healthy: qPlot-owned remnants are purged
under the job deadline before insertion. Later insertions use the SQLite
inventory to calculate capacity and select the oldest entries for eviction.
qPlot verifies all proposed victims before removing any and rechecks ownership
at removal. Entries kept in the cache retain their normal read-time integrity
checks. POSIX roots and files are normalised to
0700 and 0600. A cache root inside, containing, or equal to the selected
database directory is disabled. Restart-unique service namespaces deliberately
prevent unproved cross-session hits.

`_trusted_cache_codec.py` owns canonical value/key encoding, deterministic
filenames, and bounded JSON preflight/decoding. It performs no file operations;
`trusted_derived_cache.py` retains cache locks, artifact ownership, index
transactions, publication, and cleanup.

`src/qplot/datahandling/readonly.py` centralises the retained snapshot path.
Use these helpers for explicitly deferred QCoDeS/dataset consumers and the
narrow snapshot fallback so qPlot does not initialise, upgrade, or write to a
loaded source. Both full viewer openers copy even a quiescent source before
opening SQLite. The isolated access probe has separate lock-byte checks.
Immutable access is confined to the private copy.

A WAL accepted by that retained snapshot policy, or any observed rollback
`-journal`, routes the snapshot consumer through a private copy. The main file
is copied before the accepted sidecars, and main-file identity, header, sidecar
identity, size, timestamps, and journal header/trailer state must remain stable
across bounded retries. An observed journal is copied even when it is a cold
PERSIST or zero-length TRUNCATE artifact. SQLite opens the private copy
read-write only long enough to perform any permitted WAL inspection or
rollback-journal recovery; the source is never opened in a mode that can
recover or change it. Ambiguous or continuously changing state fails closed,
and each private snapshot is removed after failure or when its owner closes.

An access probe or snapshot keeps a native main-file identity across
attempts. Signature checks and the handle used to copy the main file must
agree with it. A changed identity scheme blocks the attempt without proving
replacement. Each WAL or journal copy checks its own open descriptor
against the observation for that attempt, including before a Linux clone.
A mismatch discards the attempt and withholds WAL clearance. Sidecar
turnover permits bounded reobservation without marking the main replaced.
On macOS, all bound inputs use the cancellable copy path because the
path-based clone cannot verify the opened handle. Native
identities and the GUI's file identities are compared within their own
domains.

Before recovery or WAL clearance, both snapshot openers also compare the
observed WAL and journal with the caller's accepted database instance. A
substitution lasting for the entire open can evade checks on either side.
Metadata, previews, dataset loads and exports retain previously accepted
identities while allowing additions. A retained plot's shared snapshot
requires an exact match, including an initially empty set. The access
probe tests availability only and does not supply recovered readings.

During one plot acquisition the worker owns a `PlotReadSnapshot`. Completion,
point counting and acquisition may share its stable private copy when no
journal exists and the WAL is absent or empty. Each phase closes its own
connection. The count uses SQLite directly on the copy and the decoder
retains QCoDeS conversion rules. Both openers still check the source signature
before and after opening, discard stale copies on retry and reject replacement.
Plot binding also requires the original sidecar identities. A journal or
non-empty WAL retains per-connection preparation and recovery or provenance
checks. The worker releases the shared copy before result publication, even
on cancellation or failure. A refresh begins a new acquisition. Trusted
prefixes and in-memory caches do not borrow these snapshots.

The Stage 2 trusted live reader uses SQLite's real WAL index and native locking
against the selected source without copying the database. Its native VFS keeps
the main database, WAL, and rollback journal physically read-only. SQLite may
mutate only the exact colocated `-shm` file as transient WAL coordination state,
so a live read can change that file's contents or metadata without writing
experimental data or checkpointing the database.

The reader proves source binding from retained proof handles and SQLite's actual
file handles, using device/inode identity on POSIX and volume/file identity on
Windows. It exposes only finite, materialised queries with bounded busy handling,
deadlines, cancellation, and verified transaction cleanup. Columns, rows,
reply-wide cells, scalars, and a batch-shared conservative wire budget are
checked while the live cursor advances and before each row is retained. A
verified operation-wide SQLite `SQLITE_LIMIT_LENGTH` first preserves the 4 MiB
absolute scalar ceiling. After statement metadata reveals `w` result columns,
the reader installs a stricter per-value ceiling before execution: the minimum
of that baseline, `floor(8 MiB / max(1, w))`, and the width-dependent term that
keeps a conservative logical Python-object/payload accounting envelope for the
ordinary APSW tuple/scalar row at or below 32 MiB after worst-case Unicode and
logical object overhead. This is not an allocator-reserved-byte, RSS, arena,
fragmentation, or SQLite VM/intermediate-memory bound. It closes the cursor and
restores and verifies the operation baseline after every statement, then
restores SQLite's original limit during final operation cleanup. A clean
`TrustedLiveResultLimitError` remains reusable only after both restorations,
rollback, and all other cleanup are proved. Limit lifecycle uncertainty retires
the reader and, in Stage 3, the exact helper incarnation; only unproved final
native resource release quarantines the direct-reader process from opening a
new session. These limits bound result materialisation and IPC, not arbitrary
internal SQLite virtual-machine memory use. The full derivation and access
policy are documented in
[Trusted live QCoDeS reader](trusted-live-reader.md).

Stage 3 places that reader behind
`qplot.datahandling.trusted_live_supervisor.TrustedLiveReaderSupervisor`. Each
supervisor owns one persistent helper process for one database and explicitly
uses multiprocessing `spawn` on every platform. The package-level helper target
constructs, queries, rolls back, and closes `TrustedLiveReader` on its main
thread. Its control thread may only signal generation-bound cancellation and
call the reader's cross-thread-safe `interrupt()` method.

`trusted_live.py` owns the SQLite busy timeout default and validation. The
supervisor checks the same rule before spawning. Both ends of the startup
protocol validate all three durations together, keeping the operation deadline
and orphan grace period independent of the busy timeout. The supervisor's
path preflight uses the protocol's UTF-8 byte limit.

Parent and child communicate through a bounded, explicitly versioned protocol
containing only validated primitive values. All application startup
configuration is carried in the same session-bound, generation-zero `startup`
frame. Spawn bootstrap arguments comprise the pipe handles, that bytes frame,
one shared byte for evidence of replacement and fixed private test plumbing.
Every later request and reply
is bound to the helper incarnation and a monotonically increasing job
generation. Conservative aggregate wire budgets reject oversized text, blobs,
base64, and nested values before constructing amplified payloads, followed by
an exact final frame cap. A query-batch success is accepted only when it has one
result for every submitted statement. Strict generic JSON decoding rejects
duplicate keys, more than 4,500,000 aggregate collection items, and untagged
non-finite numbers, including exponent overflow. SQLite reals always have
an explicit type tag. `_trusted_live_protocol.py` owns both tagged JSON
rows and the [packed numeric result format](trusted-live-reader.md).
Packing happens after the read transaction, independently for each result.
The supervisor returns the same validated `TrustedQueryResult` to every
consumer, including plot capture, previews and wide heatmaps. The shared
logical result budget also bounds replies whose packed frames are smaller.

One persistent receiver thread per incarnation exclusively owns the raw reply
connection and publishes only complete bounded frames or terminal failures into
a one-slot inbox. This is necessary because `Connection.poll()` can report
a readable partial length header or body without making `recv_bytes()` safe to
call synchronously. Public startup, job, cancellation, shutdown, close, restart,
destructor, and `atexit` paths obtain reply data only from that inbox and
otherwise retain finite waits. Retirement closes endpoints, escalates through
terminate and kill when necessary, and boundedly joins both the helper process
and receiver. If either cannot be proved stopped, the incarnation is
quarantined and no replacement can start until later zero-time joins prove both
have exited.
Partial-frame timeouts therefore cannot reuse or replay the affected generation.

After polling, decoding, or process inspection outside the supervisor lock,
every reply path uses the same lock-held helper/job ownership check. Completed
or superseded jobs cannot publish into a newer owner; each path retains its
contextual error and existing cleanup behaviour.

Cancellation is cooperative first and uses a monotonic, generation-scoped
control tombstone. An exact cancellation may arrive before its command or once
after that job completed without affecting a newer generation; stale,
duplicate, wrong-session, and out-of-order control frames fail closed. Each
child operation has its own finite reader deadline and each parent wait is
bounded. `close()` enters a closing state before releasing the supervisor lock,
so no new job or replacement spawn can race teardown while the captured active
job is cancelled and finished.

If cancellation grace expires, the supervisor performs that bounded retirement.
Bounded `atexit` cleanup retries retirement before multiprocessing shutdown;
daemonic process status is only a final interpreter-exit fallback. Crashes,
source replacement, protocol violations, and cleanup quarantine discard the
incarnation without silently replaying a query. Every replacement helper must
match the originally accepted main `DatabaseInstance`; after that check, the
public source identity is refreshed with the helper's current journal mode and
WAL/SHM identities.

Stage 4 attempts trusted startup after only path validation, identity capture,
and any necessary cloud-file hydration. A successful helper startup and basic
query are the direct-access proof; the legacy access probe is not run first.
Only a genuinely unavailable native backend or an explicitly unsupported
source or filesystem is eligible for snapshot fallback, and fallback still
requires the legacy probe to establish a safe snapshot view. Cancellation,
deadline or busy expiry, source replacement, SQL/query/result-limit failure,
invalid database or source I/O, helper exit, protocol failure, forced
termination, and cleanup quarantine are terminal for that trusted attempt and
are never silently retried, replayed, or converted to a snapshot.

Basic runs are published before any result table is inspected. Pagination
captures a bootstrap maximum-`run_id` watermark; the first incremental refresh
reconciles commits made while those pages were being read. The same persistent
helper supplies `PRAGMA data_version`. An unchanged value avoids redundant
metadata work; a changed value fetches only later run IDs and refreshes only
the selected run plus watched unfinished runs, with visible watched rows kept
ahead of the remaining watched rows. A new helper
incarnation establishes a new baseline and triggers explicit targeted
reconciliation instead of comparing unrelated `data_version` values. Sampling
the incarnation on both sides of the probe also catches replacement during the
`data_version` submission itself.

Loading a second database uses separate pending and active brokers. The active
database remains committed until the pending database finishes successfully.
Failure, cancellation, or a stale callback retires the pending broker; success
revalidates and promotes it atomically before retiring the old one. Retired
brokers remain owned until asynchronous shutdown proves their query/control
threads, helper process, receiver, pipes, and requests have all finished. A
100 ms zero-wait reaper runs only while retired brokers remain. Application
shutdown repeats cancellation/cleanup once and uses one 15-second monotonic
overall deadline. The final 250 ms diagnostic grace is inside, not after, that
bound. A lightweight launcher starts a bounded absolute startup interval before
setup and installs its termination-signal guards before process creation. The
`qplot` and `python -m qplot` command-line process serves directly as that
launcher. Public `qplot.run()` first starts a dedicated Python launcher, making
that process—not the API caller—the sole GUI parent, reaper, and containment
owner. On POSIX it creates the GUI in a new session and dedicated process group,
retaining the unreaped group leader as its identity anchor. On Windows it creates a retained
kill-on-close Job Object and uses the process-creation attribute list to assign
the suspended GUI to that job atomically, before resuming its initial thread.
It keeps the original process and job handles. Both mechanisms establish
whole-qPlot-tree kill authority before the GUI can import Qt or spawn a reader
helper. A QCoDeS writer or test sentinel started outside that group or job is
outside the boundary and is never a termination target.

Before the public launcher can create the GUI, it authenticates a private
loopback result channel to its API caller within one bounded absolute startup
interval. Only that launcher retains the descendant-side endpoint: the GUI and
reader helpers cannot inherit it. The launcher sends a bounded authenticated
outcome only after its existing supervision has proved the complete GUI tree
gone, then exits without closing the endpoint early. Consequently EOF proves
launcher death even when a caller-owned `waitpid(-1, WNOHANG)` thread collected
its status first; result delivery does not depend on obtaining that wait status.
Normal and forced statuses pass through unchanged. A POSIX signal is returned
to the API caller non-destructively as `-signal_number`; only command-line or
dedicated launcher processes may reproduce a signal or use a hard exit. Channel,
protocol, or launcher failure returns 70 with retained diagnostics and never
signals or hard-exits the API caller.

The private API channel is full-duplex with exactly one reader in each
direction. A caller-side result reader owns all launcher framing, so a main
thread `KeyboardInterrupt`, `SystemExit`, or other control-flow exception
cannot corrupt a partially received outcome. The caller sends one fixed,
authenticated cancellation record through a dedicated sole writer. That writer
has a serialised `NOT_STARTED`/`STARTING`/`RUNNING`/`EOF_FALLBACK`/`COMPLETE`
lifecycle, so concurrent cleanup and result-reader requests can create one
thread object and attempt its start only once. A failed create/start transition
commits one synchronous EOF owner. The owner identity, creation attempt, worker
object, and start attempt are durable before their respective transitions, so
an interruption after a commit is resumed by that same requester while peers
wait. A worker also handshakes through the lifecycle condition before socket
I/O, preventing a late uncertain start from racing the committed EOF fallback.
Neither lifecycle lock is held during bounded socket I/O; the writer records
progress before any interruptible post-send work and resolves to either the
complete frame or irreversible write-side EOF. The
caller retains the exact first exception while later interruptions are absorbed
through cancellation, outcome/EOF processing, launcher exit/reap observation,
channel closure, and diagnostic publication. Its temporary SIGINT guard keeps a
stable absorber reference, captures the caller's original handler exactly once,
and separately verifies installation and restoration around interrupted
`signal.signal` side effects. A launcher-side reader
commits that cancellation, or authenticated-channel EOF when the caller
disappears, into an immutable event. The existing supervision owner then makes
whole-group or whole-Job termination its next external action. It sends the
final outcome only after the tree is gone and keeps the endpoint open until
launcher death; only after authenticated outcome, EOF, and exit/reap ownership
are all observed does the API caller re-raise its original exception.
Malformed, duplicate, unauthenticated, or late records cannot disarm or extend
an existing GUI deadline. Before API-launcher `READY`, the caller closes the
listener and relies on the launcher's bounded bootstrap self-exit; POSIX never
targets a potentially stale numeric PID after a foreign reaper may have
collected it.

Only after containment and the child's authenticated `HELLO` does the launcher
send `READY`. Setup, spawn, containment, authentication, never-`HELLO`, and
other failures before `READY` retain exact diagnostics and terminate and reap
the contained tree within the startup bound. Once `READY` has been committed,
EOF or malformed traffic before `ARM` is observe-only: the launcher keeps
ownership and waits for the GUI's real status instead of killing it. After quit
confirmation the GUI sends one nonce-authenticated `ARM` carrying the already
fixed absolute deadline. The launcher irrevocably stores the first finite
authenticated deadline immediately after decoding it, before allocating or
encoding the acknowledgement. There is no `DISARM` transition. A failed
acknowledgement, EOF, and invalid or duplicate later traffic cannot cancel or
extend the deadline. Exact startup, protocol, termination, and reap diagnostics
remain separate from, and do not replace, the newest resource-liveness scan.

At the hard deadline the launcher first terminates the contained process tree;
it performs no logging, snapshot I/O, cleanup, or resource-liveness work before
that kill attempt. POSIX operations address only the dedicated process group,
retry group signals while the unreaped leader still anchors every positive
signal decision, and then reap its exact status. After that reap the launcher
uses signal-zero observation only until the killed group is absent. Windows operations use
only the retained job and process handles, retry failed termination or
observation, and do not close them until the direct process is signalled and the
job is empty. Ownership is not silently released while the tree may still be
live. Diagnostic publication remains independent of tree termination. If the
launcher receives an ordinary POSIX termination signal, it first cleans and
reaps the group and then terminates itself with that same signal so its real
shell-visible signal status is preserved.

The launcher remains armed after the Qt event loop returns and throughout
potentially blocking destruction of a freshly proven-quiescent main window, its
owned `QThreadPool` objects, and the application. A final non-quiescent scan or
exhausted deadline instead reaches the process-boundary wait before any such Qt
destructor. The GUI also keeps a same-deadline in-process `_exit` backstop, but
the independent launcher remains the guarantee when native Qt code holds the
Python GIL. Exceptional termination lets the OS release read-only
database/WAL/journal handles and permitted SHM coordination state.

`qplot.run(return_objects=True)` deliberately bypasses the dedicated launcher and runs in
the caller's process so it can return the `QApplication` and `MainWindow`. The
caller owns those objects and their cleanup; this mode does not promise the
launcher's whole-tree containment or process hard deadline.

Trusted live load, automatic default selection, scrolling, and metadata
completion do not start snapshot-backed detail, preview, or thumbnail workers.
The Stage 5C bridge makes the Stage 5B coordinator the sole trusted producer of
derived metadata, run-table thumbnails, and selected-run preview cards, and the
selected run's richer tabs arrive through a bounded ephemeral detail read.
Cache hits and freshly rendered payloads use the same transactional publication
path; unsupported runs receive bounded nonfatal unavailable cards. The derived
lanes use `(run tier, work kind, stable index)`: selected metadata (with
detail), thumbnail, and preview; then visible metadata/thumbnail/preview lanes;
then the equivalent remaining lanes. Explicit trusted plots use connection-free `TrustedPlotDataset` metadata and
broker-owned prefix capture or numeric aggregation. Trusted raw CSV uses the
same prefix capture, while fallback CSV and plot actions remain snapshot
consumers. All address the selected GUID and exact
`DatabaseInstance`; snapshot fallback sessions may keep their existing preview
behaviour. Trusted selection never creates an automatic
fallback copy.

For numeric result tables `trusted_plot.plot_prefix` requests the ID and one
SQLite scalar per parameter, retaining the existing page bounds. A BLOB
marker in place of unexpected text or binary storage makes the broker retry
the unstaged page with its normal length and chunk handling for the rest of
the capture. Integers travel intact, including those requiring exact decoding
later. Batched private inserts have the same per-cell charge as mixed records.
The private SQLite progress handler can interrupt insertion without retiring
the source reader. Numeric pages share one transaction in the new private
file through final run validation. The bounded private page cache can spill
to disk. General pages commit individually to bound deferred work for BLOBs.
Cancellation is checked before the final commit and after closing the file,
before cache publication. Every source transaction still ends before a yield.

Database switching disarms publications before the old coordinator is made
obsolete, and old queued Qt events are harmless under the bridge's identity and
generation checks. Appends reconcile stable run slots and source/completion
changes are coalesced. Preview-size changes invalidate previews only. Helper
incarnation changes invalidate the complete old generation. Shutdown first
disarms wakeups and publications, then retires coordinators asynchronously into
the existing bounded Stage 4 shutdown scan; it adds no watchdog or GUI-thread
join.

Reselecting the exact active database is an idempotent refresh of that bridge.
It preserves the coordinator, its two fixed timers, decoded preview cache, and
trusted widget binding while reconciling any newly appended stable runs. The
snapshot fallback fast path remains separate and unchanged.

The WAL-provenance discussion below describes the retained snapshot path used
by fallback and explicitly deferred consumers, not the trusted reader's native
SQLite transaction view.

SQLite's WAL format does not provide main-file provenance. Its header records
the WAL format, page size, checkpoint sequence, salts, and checksums; frame
headers repeat the salts and cumulatively checksum their page data. Those
fields bind frames to that WAL header, not to a unique main database. The main
header has no reciprocal WAL identifier, and the ordinary latest QCoDeS schema
has no database-level lineage token. Consequently, path agreement, directory,
timestamps, inode or platform file identity, compatible pages, and SQLite's
willingness to open a copied pair are continuity or consistency observations,
not proof of lineage. An arbitrary first-observed ordinary WAL containing
frames cannot be paired reliably and raises `UnverifiableDatabaseWalError`. A
stably observed zero-byte WAL has no frames to associate and is omitted from
the private view.

Generated databases provide the missing provenance explicitly. Alongside the
unique generation token they store a bounded ring of 256-bit nonce events;
each event names its parent and the singleton state records the exact chain
head. On private copies qPlot requires the combined main-and-WAL head to be a
strict, contiguous descendant of the main-only head. A divergent clone can
carry the same token and a numerically higher epoch, but it cannot reproduce
the selected branch's random head, so it is rejected. The 65,536-event ring
bounds storage; exceeding the retained proof window fails closed with owner
checkpoint guidance.

qPlot also checksum-scans the valid committed prefix of the private WAL and
requires every committed transaction to contain the lineage-state root page.
This prevents a later instrumented commit from retroactively authenticating an
earlier uninstrumented transaction in the same WAL. Invalid or unsupported WAL
structure and any commit without that page fail closed; parsing and SQLite
recovery still occur only on private copies.

Generation installs deterministic lineage triggers on every initial table.
SQLite has no database-wide DML or DDL trigger, so a future QCoDeS writer must
explicitly call `enable_generation_provenance_for_writer()` on a quiescent
`AtomicConnection` before any new experiment or measurement writes. Its
outer-commit hook discovers new tables, installs their triggers, and records a
lineage event in the same creation transaction. Persisted row triggers cover
foreground and background result connections. The hook refuses a nonempty WAL
so it cannot retroactively authenticate frames written before coverage. It
acquires SQLite's writer lock before checking WAL quiescence, closing the race
with a concurrent writer. None of this migration or trigger work occurs in the
viewer.

An equal-epoch result-page WAL cannot be authenticated after the fact. Its WAL
frame contains neither the generation token nor a reciprocal main-file
identifier; an independent database can produce the same page transition.
Append-only checks, integrity checks, root-page ownership, and successful
SQLite replay are therefore not substituted for provenance. Such a state fails
closed with owner-checkpoint and writer-integration guidance. A main-only older
generated database remains readable, but its epoch-only live WAL cannot prove
branch ancestry and is rejected. On a quiescent rollback-journal owner
connection the writer hook can explicitly migrate that database, rotate its
token, seed a fresh chain root, and install current triggers. The viewer never
performs that migration.

The identity registry in `datahandling/readonly.py` retains the last known
main identity through failed observations. A confirmed change excludes
unverified WAL data even if the original identity returns. A missing path
before opening a file does not establish replacement. Once SQLite has opened
the main file, the native `open_actual` check compares the opened handle,
proof handle and path. A source change at this boundary excludes the WAL
even if a later lookup sees the original file. The native status cannot
distinguish a different opened handle from the path disappearing during
this check. Reader and copy children signal the parent through a shared
byte for that source. The parent checks this evidence before starting
another helper.
The parent retains this evidence even after a failed reply or forced exit.
The byte cannot authorise a read. The separate access probe uses a typed
error on its output pipe. Even when abandoning that request, the parent
checks any returned error for evidence of replacement. Window and plot
checks record the failed observation before initiating a reload.
Ordinary sidecar changes alone do not
establish replacement. Neither reopening nor a checkpoint proves continuity,
and qPlot never performs a source checkpoint.

Deferred direct SQLite reads, QCoDeS `AtomicConnection` reads, and dataset
loading go through the snapshot policy. Trusted run-list, refresh, and metadata
work goes through the Stage 4 broker and fixed-query layer. Never open an input
database with SQLite or QCoDeS directly from viewer or widget code.

`src/qplot/datahandling/LoadFromDB.py` adapts QCoDeS database loading for
threaded refreshes.

`src/qplot/datahandling/qcodes_cache.py` is the compatibility boundary for
QCoDeS cache internals used by per-parameter refreshes. Prefer adding cache
private-attribute access there instead of spreading it through GUI modules.
QCoDeS upgrades should be checked against this module first: the rest of qPlot
should call helpers such as `cache_data`, `cache_rundescriber`, and
`set_parameter_complete` instead of reaching into `_data`, `_dataset`, or
`_complete` directly.

`src/qplot/_testdata_specifications.py` owns the synthetic-data CSV schema,
specification records, and parsing. Named declaration records carry source row
numbers through forward-reference resolution. The parser imports no QCoDeS or
GUI modules and probes SQL identifiers only in an in-memory SQLite database.

`src/qplot/testdata.py` retains the public specification imports,
exports the cumulative instruction collection packaged under
`src/qplot/resources/testdata`, and writes synthetic QCoDeS databases for
testing. It backs the
`qplot-generate-db` command and remains separate from qPlot's enforced
read-only database-loading path.

`_testdata_samples.py` calculates bounded synthetic chunks and seeded sinusoid
components using NumPy and specification records. `testdata.py` retains chunk
iteration, cancellation, QCoDeS measurement writes, and destination publication.

`src/qplot/tools/worker.py` defines the background loader used by plot windows.
It owns source acquisition, read-only connections, source identity checks and
Qt result publication. Its `PlotProcessor` in `tools/plot_processing.py` owns
array normalisation, line/heatmap geometry, complex projection and the ordered
operation pipeline, without importing Qt or database readers. `PlotProcessingSpec`
captures parameter metadata and numerical limits; `PlotProcessingInput` carries
acquired arrays, write counts and planned shape. A cancellation callback keeps
the numerical component independently executable and testable.

`HeatmapRead` distinguishes acquired, matching and averaged counts.
`SpatialHeatmap` carries the axes, occupied cell indices, cardinalities,
their exactness and the observed bounds together. Grouped SQLite reads,
trusted pages and streamed arrays pass these to `PlotProcessor`. It owns
the singleton widths, source extent, gridding and final resolution report.
Buffered overviews take their extent from the sorted source coordinates
before grouping or spatial reduction. Grouped reads supply the same extrema
directly. A cropped read retains the overview extent for future navigation.
The processor also resets complex cursor storage and its byte count together
at each new pass. Workers never need its private containers.

`heatmap_geometry.axis_bounds` orders and validates each constrained axis.
A crop can supply just one axis. Both the viewport and the full extent use
`full_axis_ranges` to require a complete pair. A conversion overflow rejects
a viewport observation and propagates from a requested read, so the reader
cannot silently expand an unrepresentable crop.

The worker feeds streamed heatmap chunks through the same numerical helpers,
retaining ownership of cursor iteration and bounded read transactions. Volume
workers also use the processor for shared coordinate and transform calculations.
Completed `PlotProcessingResult` mappings are snapshots that share the existing
array buffers. The worker combines them with source/cache state into
`PlotLoadResult` only after processing succeeds. Neither processing nor result
capture writes to the measurement source.

Plot workers use cooperative cancellation:
shutdown marks every registered worker as cancelled, interrupts its active
read-only SQLite connection and keeps the Qt event loop alive while workers
unwind. Queued jobs must observe cancellation and deliver completion to release
callbacks and plot references. Clearing the plot pool would skip that step.
Built-in operations receive a
cancellation callback and long Python loops check it periodically. Existing
third-party operation callables remain compatible with the one-argument
``operation(data_dict)`` contract; a callable that does not cooperate cannot be
stopped during that individual Python call, so cancellation takes effect as soon
as it returns. Threads are never terminated forcibly, and cancelled results are
not applied to plot windows.

The worker's internal heatmap spatial summary names its matching-row count and
coordinate bounds/cardinalities, keeping the SQL result contract explicit.
The spatial summary counts every acquired pair of finite coordinates for the
selected output. The signal may be missing. `heatmap_reduction.located_rows`
defines this selection for SQL. Array readers and caches use the same rule
after broadcasting and excluding unwritten padding. These pairs determine
the coordinate extent, bin shape, allocation limit and planned grouping.
Only finite readings enter `heatmap_gridding.mean_grid`,
streamed accumulators and SQL totals. A complex reading needs both components
to be finite. The grouped snapshot query retains groups with zero finite
readings so even an exact companion axis can have a wholly missing band.

`tools/heatmap_geometry.py` defines the common spatial bins for reduced
numeric grids. A viewport filters observations. For *n* positions from
*a* to *b*, extend both ends by half the nominal step `(b - a) / (n - 1)`
and divide the interval into equal bins. `spatial_axis_bins` evaluates the
centres and edges as integer ratios of the recorded binary64 endpoints.
Centres round to nearest. Each interior threshold is the smallest binary64
value greater than or equal to the exact edge. The sample at the threshold
belongs to the upper bin. This is exact for representable coordinates,
including subnormals, and requires no tolerance. The worker passes these
thresholds to the plot geometry and the complex cursor index. Secondary
layers reuse the source geometry, including when the axes are transposed.

`datahandling/heatmap_reduction.py` generates a balanced SQL comparison
tree within the same statement bounds as planned groups. For a longer axis
the private snapshot registers a connection-local scalar lookup. The trusted
reader reuses coordinate summaries within the same append-only prefix.
`trusted_heatmap.numeric_heatmap` counts located rows in each integer primary
key interval. A count equal to the interval length proves both the physical
row count and the non-null signal count. Otherwise it obtains both from SQL.
The two axes' extrema also prove exact binary64 representation for integers
within ±2⁵³. Outside this range a separate bounded query checks every located
coordinate for rounding, including interior values.
`trusted_heatmap.numeric_heatmap` includes each summary in every overlapping
aggregation page up to its retention limit. This can widen a page's bounds.
If those bounds are unavailable or too wide, the reader queries the finite
readings in that interval. Either way it uses only the global thresholds that
can separate those readings, retaining the global bin numbers. If the tree
still exceeds the budget, it bisects the interval until the tree fits or every
ID can fit in one group reply. Only then may it group by raw coordinates on
that axis. The bounded page merge
and exact replay use the same global thresholds for raw keys.
The summary can also prove that a raw axis is constant on a page or that
every physical row passed the location and viewport filters. In those cases
SQL can omit a sort key or repeated filters. It always checks signal finiteness.
Neither approach creates a source table. The reduction module identifies totals that need another
pass over original samples and shares grouped means between snapshot plots
and spatial previews. The trusted reader retains its bounded query pages.
The trusted completed-prefix cache charges exact numeric grids for the arrays
and retained scalar objects. It checks the run and watermark on reuse.
Acquisition marks dense QCoDeS cache input explicitly. Its scalar NUMERIC
columns can contain integer counts stored as floats. Direct floating arrays
and SQL records with their storage types intact keep their own semantics.
An exact fractional count can need decimal text even when it fits in a
binary float. The cell reduction preserves that precision when a shorter
round-trip string could coincide with another count.
Relative preview colours can preserve steps in a large integer counter even
when a physical plot must reject unrepresentable coordinates.

`tools/heatmap_gridding.py` owns heatmap cell assignment and reduction for
samples held in memory. It gives each distinct coordinate its own cell,
assigns samples to spatial bins, keeps an axis exact when its distinct count
fits its bin count, and chooses a bounded bin shape with `bounded_grid_shape`.
For full-resolution plots, `unique_coordinate_grid` reuses the sorted axes
already checked against the cell budget. Real singletons go directly into
their cells. Repeated floating readings use compensated means even for samples
of the same sign. Integer, mixed and extended readings retain exact offsets
and fractional means in object cells. `general.data2matrix` adapts this same
grid to a DataFrame for volume slices and scripts, keeping complex components
unprojected. Ordinary plot preparation does not import pandas.

For complex plots and reduced grids the mean reduction wraps
`FiniteBinMeans`. It accumulates in chunks with
cancellation checks, sums exactly the cells whose rounded total could be
inexact (replaying their original samples when the plot reduces in chunks; the
preview's single pass needs no replay), and averages complex samples before
projecting them. Results are a frozen `HeatmapGrid` of centres, values and
source counts. Membership records occupied cells, repeated visits to one
site and cells combining different sites. A spatial cell includes every
contributing visit in its mean. The three counts precede any user-requested
interpolation. `HeatmapResolutionReport` translates them into the descriptions
used by the display and exports. Empty cells stay NaN. Plot processing adds its cell budget,
memory guard and resolution metadata. The legacy snapshot preview uses the same
assignment and means, including the exact-axis rule for its density bins, but
keeps its own policy: bin counts from sample density in `tools/preview_gridding.py`, and
planned-shape framing and display in `tools/preview_raster.py`. The trusted
thumbnail renderer does not use it. The trusted live heatmap reader in
`datahandling` takes its bin shape and planned-setpoint groups from it, but
keeps its own SQL reductions.

When snapshot array records
exceed the buffered-row limit, the worker streams them twice from its private
snapshot: once to accumulate means, and again only to replay risky cells
exactly. Its accumulation loop re-reads the database and reuses the same
axis assignments for every chunk. `heatmap_gridding.axis_reduction` selects
exact coordinates, planned groups or spatial bins for memory, streamed,
snapshot SQL and trusted plots. A saturated axis has only a cardinality
lower bound, so it always needs spatial bins.

#### Planned-shape binning of read-back coordinates

Read-back (jittered) setpoints make every recorded coordinate distinct, so an
exact pivot of a 100 × 100 scan can become 100 × 10,000 cells, 1 % occupied.
When a run has a planned shape (QCoDeS `shapes`) and an axis has more distinct
coordinates than planned setpoints, `heatmap_gridding.group_planned_axis`
tries to group that axis's sorted distinct coordinates into at most the
planned count. The rule, with `PLANNED_GROUP_SEPARATION` = 2:

- Split at the largest gaps between neighbouring distinct coordinates. A
  candidate split must show a clear break: its smallest split gap is more than
  twice the largest gap it leaves inside a group.
- Every split gap must be more than twice the spread (largest minus smallest
  coordinate) of both groups beside it.
- Compare linear gaps and, on a single-sign axis, logarithmic gaps. Reject
  log candidates with multiple one-reading groups. A crop through zero can
  otherwise magnify individual readings into apparent setpoints.
- Prefer the most groups. A finer clean partition than the plan allows is
  evidence against the plan if every group has at least three distinct
  readings. A single planned point also rejects separate clusters.
- A full grid requires exactly the planned number of groups. A partial or
  cropped grid can have fewer. This test counts pairs of finite setpoints
  regardless of the recorded signal or the run's completion flag. More
  observations than the planned product rule out grouping. An absent or
  invalid setpoint can leave a completed run with only a partial grid.
- Require more than two distinct readings per group on average. Check the
  actual display edges, including both outer edges and the width of a
  singleton. Every reading must lie strictly inside its own cell.

The independent axis proposals are provisional. `PlannedGridCheck` indexes the
original coordinate pairs and marks one byte per proposed cell, up to
2,000,000 cells. If two observations would share a cell, an overflowing axis
cannot be resolved, or the check exceeds its budget, both proposals are
discarded. This prevents a false split on one setpoint masking a merge at
another even when the overall dimensions look right. Shapes give counts, not
the requested coordinates. Distinct targets visited on different rows can be
indistinguishable from read-back scatter.

An accepted centre is the mean of the distinct readings in its group.
`math.fsum` sums offsets, scaling extreme inputs when their sum could overflow.
A coordinate's index is the number of `PlannedAxisGroups.thresholds` strictly
below it. A threshold is the midpoint of a split gap or its lower endpoint
if rounding would put the threshold in the next group. qPlot reads scalar
numeric expressions without the QCoDeS declared-type converter. No reader
rounds coordinates to a fixed number of significant digits for grouping.
Ordinary gridding, including the existing spatial display limit, applies
when the plan is absent or the checks fail.

`choose_bin_shape(..., planned=...)` counts a grouped axis's groups instead of
its distinct coordinates, so the bounded path keeps the planned aspect ratio:
a 260 × 260 read-back scan is no longer reduced to 31 × 8,062 cells. If the
groups exceed the cell budget, that axis uses spatial bins sized by its group
count. Both thresholds stay: readers still choose a bounded path by row count,
and the in-memory processor compares the cells it would allocate (groups,
where grouped) with `max_full_heatmap_points`.

Paths:

- **In-memory plot (`PlotProcessor`)**: the exact and bounded paths group
  from the distinct values already computed. Operated grids are not grouped
  again, because operations can replace coordinates.
- **Snapshot SQL (`worker`)**: up to 250,000 rows go through the in-memory
  path. Larger reads already run `COUNT(DISTINCT)`. When a coordinate
  count exceeds its plan and both axes fit the distinct-value budget,
  one bounded `SELECT DISTINCT ... LIMIT` per axis supplies the cell check.
  Streamed arrays use the retained distinct sets and check pairs in chunks.
- **Trusted live (`trusted_heatmap.numeric_heatmap`)** uses the distinct
  sets retained by the paged scan. Both SQL readers verify a proposed
  grid in read-only pages of at most 32,768 IDs with an explicit result
  limit. Only the two coordinates are requested. The trusted reader yields
  between pages and checks cancellation before each query.
- Across readers, a proposal can have at most 1,024 groups per grouped axis
  and needs at most 262,144 distinct coordinates per axis. Beyond that
  budget, the nominal exterior half-step for spatial reduction uses the
  common lower bound on cardinality. A full count remains available for
  reporting where known. Different resolutions can still be chosen when
  the reader has only partial information about the grid shape.
- SQL readers assign groups with a bound binary `CASE` expression
  (`heatmap_reduction.planned_group`). It has at most 1,023 thresholds and
  96 KiB of SQL per axis, to stay within one trusted query's 4,096 bindings and
  256 KiB of SQL. A larger grouped axis falls back to the previous binning.
- **Snapshot fallback preview (V1)**: the small fixed grid and the large
  SQL path both group read-back axes. The large path shares
  `heatmap_reduction.snapshot_planned_axes` with the snapshot plot, including
  the bounded distinct reads, paged collision check and bound expressions.
  It checks all rows with finite setpoints so a missing reading keeps its
  place. Only finite readings contribute to the means.
  Accepted group counts determine the measured extent of each sweep.
  Setpoints that fit the preview retain their centres for rendering,
  including an exact companion axis. Where a grouped axis exceeds the pixel
  budget, SQL reduces whole group indices to pixels after assignment.
  `datahandling/snapshot_heatmap.py` prepares one plan containing the bound
  query, offsets, shape and available centres. Both SQL and streamed means
  reuse that plan. Streaming runs only when SQLite cannot start the grouped
  query because the result has too many columns or temporary storage is full.
  Planning errors, interruptions and failed exact replay propagate to the
  worker. Without an accepted proposal the original spatial bins and framing
  apply.

Each attempted axis's outcome (planned count, observed count, and groups or
the fallback reason) is kept in `heatmap_planned_binning`. The resolution
report says the coordinates were binned to the planned setpoints, the warning
button's tooltip says the heatmap is binned, and the load status message
names each binned axis or gives the reason grouping was declined.

`tools/plot_result.py` defines the successful `PlotLoadResult`, its source
identity, and optional cache update. The worker snapshots output mappings once
processing succeeds; arrays keep their existing buffers. GUI publication reads
this result while the worker retains cancellation and progress state. Existing
source fences and publication rollback still govern acceptance.

`datahandling/complex_data.py` defines the explicit magnitude, degree-phase,
real and imaginary projections. It computes phase in at least binary64 before
rounding the angle and owns the real-axis and zero-amplitude conventions, even
for wholly real planes of mixed volumes. Line workers can instead place Re on
X and Im on Y. Projection affects private display arrays, leaving QCoDeS cache samples
and raw exports intact. `PlotLoadResult.complex_samples` carries acquired source
values and setpoints through the same fenced publication and rollback as the
display arrays. Heatmap workers build a cancellable cell-to-source index off
the GUI thread; hover reads that index rather than scanning the source arrays.
Repeated coordinates and reduced display cells report a recorded source
sample, choosing the closest to the cell centre and the latest on ties.
Complex cursor retention is bounded by the existing 1 GiB decoding budget.
Complex SQLite BLOBs use numeric array decoding rather than SQLite arithmetic.
The 3D private volume index preserves both components, with the selected
projection applied before plane operations and volume colour calculations.
`windows/_complex_plots.py` applies the two persisted preferences and formats
the original complex cursor value. Completed results from an older preference
are discarded before GUI/cache publication and reloaded with the current mode.
The bounded preview decoder accepts complex NPY measurements while requiring
real setpoints. It applies the same projections, including Im vs Re, before
rasterisation. Complex scalar BLOB capture shares the existing byte budget
between verified grid probes and sampling windows. Both image cache keys carry
the two complex preferences; changing either rejects older image publications.
Preview widgets paint a small ℂ badge and describe the component in tooltips.

`complex_data.Quantity` describes raw complex samples, projected directions,
ordinary scalars, offsets and slopes. Measurement cells combine components
before projection. Reductions of displayed directions combine equal unit
vectors and use `resultant_degrees` to reject unresolved means. Subtracting a
row or column mean instead uses arithmetic on the wrapped degrees and
produces offsets. The operation
registry supplies the same transitions to the physical limit signature and
the displayed parameter. An overlay retains its own quantity with its grid.
Native line rendering consults the effective quantity of each source or
generated trace before PyQtGraph can cache a downsampled curve. Wrapped
directions and gaps bypass reduction. `native_transform_math.reduced_line_samples`
groups the mapped samples for Peak and Mean after viewport clipping.
`NativePlotItem` applies Max Traces to the selection owned by the trace styles.
Generated averages use those visible contributors and never consume a slot.
The image retains one reduced array until the pixels or footprint change.
The image and mesh share render-only scaling. The measurement buffers, level
values and exported grid keep their original units.

For short finite binary64 rows `sample_statistics.exact_short_row_residuals`
checks an exact integer representation and bounds the residual numerator
before a single rounded division. Other inputs use the general exact path.

`datahandling/LoadFromDB.py` prepares shaped and unshaped cache merges through
separate helpers. A `_PreparedMerge` record keeps columns, insertion shape, and
any planned-overflow sample count together. Shaped preparation owns private
C-contiguous arrays; precision promotion and cancellation finish before the
worker publishes its result. Database row counts remain separate from acquired
sample counts.

`src/qplot/tools/general.py` and `plot_tools.py` contain small data helpers and
plot operation functions. `src/qplot/tools/operation_registry.py` maps those
operation functions to the plot-window surfaces and input controls that expose
them. The read-only registry builds reciprocal transposition pairs together
and uses the same derivative axis for execution and metadata. An
`OperationSpec` converts inputs, applies defaults and binds a call independently
of its display label. `windows/_widgets/operations.py` retains Qt syntax checks,
draft text and order, and updates slice labels without exposing rows to the
volume window. Applying captures a request. Only a successfully published
result advances the accepted state. A passive refresh, overlay, promotion or
export takes its operations from that state. Promotion can retain an
independent unfinished draft. Limits remember the parameter, component and
ordered quantity changes, including physical derivative axes. Reapplying is
required when that input changes. A frozen slice retains its accepted
parent processing and orients its description with the displayed grid.

`execute_operations` runs an ordered sequence on private arrays and
checks cancellation before consuming each returned mapping. Lines pass
`z=None`. Heatmaps and projected volume planes pass a grid. After success,
`operated_parameter` derives the label and unit of a copied display parameter.
`PlotProcessor.apply_operations` installs samples and metadata together for
plots, frozen planes and cut lines. The volume worker owns complex projection
and the cut loader owns the mapping from physical inputs to displayed axes.

`datahandling/numeric_samples.py` shares precision-preserving dtype selection,
concatenation, and missing-value classification without importing QCoDeS.
`parameter_data.py` owns acquisition-record decoding for plot caches and raw
export. Its storage scan identifies both exact integer columns and trees
eligible for batched conversion. Only scalar numeric trees containing SQLite
integers below the exactness threshold, floats and missing fields qualify.
Their record count and column dtype supply the projected layout directly to
the same materialisation check used for expanded records. Conversion checks
cancellation between bounded slices of each column. Array broadcasts, mixed
storage classes requiring conversion and exact integers retain the general
decoder. Record selection and incremental cache offsets are unchanged.

### Heatmap preview semantics

Four renderers draw heatmap thumbnails and previews:

* the trusted live renderer (`datahandling/trusted_derived_rendering.py`), the
  normal path;
* the complex and array sample renderer (`datahandling/trusted_array_preview.py`);
* the legacy snapshot preview (`windows/_widgets/preview.py`), used in snapshot
  fallback sessions;
* the provisional thumbnail drawn from an open plot's grid
  (`render_displayed_plot_preview`), shown until a background image arrives or
  when none can be produced.

They share these rules:

* **No invented values.** No preview interpolates. Missing, infinite and
  not-yet-measured cells take the neutral missing colour. Reducing cells to
  pixels averages finite cells only. For dense axes, trusted and array
  rasters use `tools/preview_raster.pixel_spans` to find each shrinking
  footprint. `datahandling/_trusted_preview_raster.py` averages its finite
  measurements before choosing colours. Sparse representative axes retain
  their measured spacing. Snapshot and plot-derived rasters
  assign centres to equal pixel widths, rebase tightly spaced coordinates
  and compute a single finite mean for each rectangular footprint. This
  avoids weighting rows equally when their valid counts differ.
  `preview_raster` packs one strip of finite readings at a time. Cumulative
  counts locate each footprint in the strip without rounding partial sums.
  `sample_statistics.packed_float_mean` sums those binary64 readings with
  `math.fsum` and recovers overflowing totals with `exact_finite_mean`.
  Line previews retain gaps at known invalid samples, including breaks
  skipped by bounded drawing of an acquired array.
* **Planned extent by sweep direction.** An interrupted run is framed in its
  planned shape. The unmeasured cells are reserved at the end that each sweep
  has not reached. The trusted renderer reads this from its proved row layout.
  The complex and array renderer reserves space only when the observed
  rows form a complete sample and the plan belongs to the selected output.
  It and both snapshot routes use `preview_raster.direction_from_ends` to compare
  each axis's first and latest acquired positions before reducing to pixels.
  An accepted group counts as one position, even when its first and last
  read-backs differ. Ungrouped axes use exact coordinates. One noisy early step
  cannot reverse the framing and a sweep that turns back mid-run keeps its overall
  direction. With fewer than three positions, or when the latest position
  equals the first, the direction is unknown and only the acquired extent is
  shown. Only an incomplete SQL axis with at least three positions reads
  its first and latest rows, with `ORDER BY id` and
  `ORDER BY id DESC` reads that each stop at the first eligible row.
  Unmeasured cells have no coordinates, so a reserved axis is drawn in index
  order. Axes, framing and direction come from finite setpoints for the
  selected signal. In shared result tables the snapshot reader excludes
  rows with a NULL for that output. Recorded non-finite signals still
  locate cells but contribute nothing to the mean.
* **Physical axis widths.** Where cell coordinates are known, a non-uniform
  axis is drawn in proportion, as in the plot. Uniform axes, and axes binned
  spatially, look exactly as they would in index order. The snapshot and
  plot-derived previews give each cell the span midway to its neighbours and
  test uniformity with the plot's `AxisGeometry` tolerance. For a non-uniform
  axis, `AxisGeometry.pixel_mapping` uses exact ratios of the axis bounds.
  An interior pixel boundary belongs to the pixel on its right. A pixel
  without a recorded centre inherits the cell containing its midpoint,
  with the same rule for ties at cell boundaries. The trusted
  renderer anchors its outer cell centres at the image edges, as its index
  mapping does.
* **One colour scale.** `tools/preview_raster.py` owns the 256-entry Viridis
  table, min–max normalisation over finite cells, and the missing colour.
  Equal normalised values have identical colours in every renderer.
  For a plot-derived thumbnail the sampled range determines whether the
  projected floating-point buffer has enough precision. Check the range
  again after averaging pixels as widely separated inputs can produce
  almost identical means. Narrow ranges
  and large counters retain the exact path. This display decision is
  independent of the palette check for grouped SQL means.
  Grouped snapshot previews compare the range of the cell means with the
  spacing of representable numbers. If rounding could lose a colour step,
  the reader recomputes the means exactly before normalising. Constant cells
  retain their original value. Plot means keep their physical units.

The aggregation differs by path. The snapshot preview averages every row it
reads into its cells: with grouped SQL spatial means above its row and cell
limits, and otherwise from a bounded stratified selection (at most 50,000
rows, or the planned cell count up to 250,000). Trusted live thumbnails
sample at most 4,095 representative rows and draw the nearest sample. They
make no large-result COUNT/DISTINCT/GROUP BY query, so a large regular scan
can alias; the anti-aliasing spatial means apply to snapshot fallback
previews only.

## Configuration

`src/qplot/configuration/config.py` loads, validates, updates, and resets
`~/.qplot/config.json` using `config_schema.json`.
Validated user edits and resets share `_commit_config`, which restores the
previous in-memory state if persistence fails. Startup recovery deliberately
keeps usable defaults even when they cannot be saved.

`src/qplot/configuration/scripts.py` backs the `qplot-cfg` command-line helper.
Dispatch and help share an explicit command registry. Adding a public method
does not expose a new command, and help/version do not load user settings.

`windows/_signal_blocking.py` provides scoped suppression for synchronous
control updates. It restores every control's previous state in reverse order,
including nested scopes and failed updates. The config setter, preferences
reload, menu synchronization, and picker population share this helper;
database publication and shutdown retain their separate lifecycle gates.

`src/qplot/windows/_preferences.py` exposes the common config keys through the
main-window preferences dialog and emits a signal when applied settings need to
be synced into the open UI. One keyed binding registry drives value conversion,
loading, reading, and edit tracking, including explicit edits to rounded values.

Theme files live in `src/qplot/configuration/themes`. The shared stylesheet
builder and plot-item helpers live in `themes/_base.py`; light, dark, and PyQt
themes should provide palettes or small overrides instead of duplicating full
QSS blocks.

The user-facing key reference and contributor checklist for config changes live
in `docs/configuration.md`.

## Architecture Ratchet

`scripts/check_architecture_ratchet.py` keeps package boundaries and known
complexity patterns from growing. `qplot.datahandling`, `qplot.tools` and
`qplot.configuration` must not import `qplot.windows`, even lazily. Per-module
counts of patterns such as `self.__dict__.get`, private access to other
objects, explicit mixin dispatch, manual signal blocking and hand-built SQLite
URIs are frozen in `scripts/architecture_baseline.json`, so they can only fall.
The `STATE_OWNERS` map also reserves specific colour, rendering and run publication
fields for one module, including accesses through a shared mixin receiver.
When a fix seems to need another counted pattern, move the invariant into the
object that owns it: `blocked_signals` in `windows/_signal_blocking.py` for
signal suppression, and `sqlite_read_only_uri` in `datahandling/readonly.py` for
read-only URIs. Per-file counts of tests that write other objects' private
attributes, monkeypatch private names or use defaulted lookups of private names
are frozen in the same baseline, so tests reach owners through their public
operations. The [testing guide](testing.md#architecture-ratchet) lists the
rules and commands.

## Tests

Tests are grouped by area:

* `tests/datahandling` covers database metadata helpers.
* `tests/widgets` covers main-window widgets and preview behaviour.
* `tests/windows` covers main-window and plot-window behaviour.
* `tests/configuration/test_config.py` and `tests/tools/test_tools.py` cover configuration and
  general helper behaviour.

The [testing guide](testing.md) describes the feature directories and shared
support. Reusable fixtures and assertions live in `tests/support`; tests do not
import other test modules.

Shared pytest and Qt setup lives in `tests/conftest.py`.
Integration isolation is the default: Qt initialisation, QCoDeS location
restoration, and snapshot-connection leak auditing apply to every unmarked test.
Only audited `pure` tests bypass that setup; their fixtures import neither Qt
nor QCoDeS. Subprocess policy tests exercise both sides of this boundary.
