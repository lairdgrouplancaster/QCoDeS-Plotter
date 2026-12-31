# Testing qPlot

Tests protect the current QCoDeS viewing requirements: safe database access,
faithful measurements, responsive live updates and working application controls.
Organise tests by the behaviour they protect. Development stages and the names
of bug-finding exercises do not define test ownership.

Worker lifecycle tests should exercise construction, signal wiring and pool
submission failures as well as exceptions inside a running worker. For example,
`windows/test_generation_startup.py` verifies that failed generation startup
restores the accepted database view and refresh timer without changing the
source. The smaller fault-injection cases in `windows/test_testdata_gui.py`
also cover new destinations and signal-connection failure.

## Finding the relevant tests

| Directory | Behaviour covered |
| --- | --- |
| `tests/datahandling` | Database access, metadata, current QCoDeS layouts, live readers, snapshots, caches and data exports |
| `tests/workers` | Loading measurements, array expansion, heatmap aggregation, resource limits and cancellation |
| `tests/tools` | Numerical helpers, geometry, operations, statistics and plot results |
| `tests/windows` | Main and plot windows, controls, transforms, exports, preferences and GUI lifecycle |
| `tests/widgets` | Run lists, details, previews and operation widgets |
| `tests/configuration` | Settings validation, persistence, recovery, diagnostics and auxiliary-file protection |
| `tests/generation` | Explicit synthetic-data generation, specifications and output protection |
| `tests/lifecycle` | Process supervision, shutdown protocol and startup handshakes |
| `tests/desktop` | Desktop launchers, file associations and native application identity |
| `tests/updates` | Update checks and their presentation |
| `tests/infrastructure` | Packaging, CI, documentation screenshots, release checks and diagnostic scripts |
| `tests/support` | Shared fixtures, data builders, independent oracles and assertions; no collected test modules |

`windows` means application windows, not the Windows operating system.
Tests for operating-system behaviour use explicit platform conditions wherever
they live. A directory describes a feature, not its execution cost or whether
it needs Qt.

Name a test after its condition and observable outcome, for example
`test_failed_recovery_retains_defaults_in_memory_and_original_on_disk`.
Give parametrised cases useful IDs when the input value alone does not explain
the distinction. A module's opening description should state its purpose.

Put a helper in `tests/support` when another test module needs it. Import
fixtures explicitly, preserving their pytest names; do not import a `test_*`
module to obtain its helpers. Keep small helpers used by only one module beside
their tests. Avoid a general fixture framework where a short function suffices.
Existing dedicated harnesses such as `tests/_artifact_audit.py` remain available;
the separate audit process deliberately imports only the standard library.
The root `conftest.py` registers `tests.support` for pytest assertion rewriting
so failures inside shared assertions retain useful value comparisons.

## Running tests

Use the project virtual environment. With it activated, run a feature or a
specific behaviour first:

```console
python -m pytest tests/configuration
python -m pytest tests/windows/test_paused_plot_manual_refresh.py
python -m pytest tests/datahandling -k cancellation
```

Run the full suite for changes to shared test support or cross-feature behaviour:

```console
python -m pytest -n 2 --dist=loadfile --no-loadscope-reorder
```

Whole-file scheduling keeps each file's tests together. The committed timing
profile estimates costs; it is not a performance requirement. Update paths in
`tests/ci_timings.json` and the `.github/pytest-compatibility*.txt` selectors when
moving or renaming selected tests. Do not remove compatibility checks merely to
make a reorganisation pass.

The `-n 2` command above, plain `python -m pytest` and CI all run every test,
including those marked `timing`. On a machine with many cores, a faster local
run uses two passes: the unmarked tests in parallel, then the `timing` tests
serially (about 3–4 minutes).

```console
python -m pytest -n auto -m "not timing"
python -m pytest -m timing
```

Run both passes; together they run every collected test exactly once. Do not
run the `timing` tests with `-n auto`: with one worker per logical core, their
wall-clock bounds measure machine load rather than qPlot.

Mark a test `timing` when its result depends on wall-clock time under load. This
applies when it asserts an upper bound on measured elapsed time, runs a real
process or reader against a short deadline, or has timed out under parallel load
and passed serially. A bounded wait that only guards against a hang does not
need the marker until it fails under load. Keep the test's thresholds and
timeouts unchanged; the marker changes only where the fast recipe runs it. The
`timing` marker is unrelated to the timing profile in `tests/ci_timings.json`
and to the `scripts/extended_checks.py timing` suite.

Coverage is opt-in:

```console
python -m pytest -n 2 --dist=loadfile --no-loadscope-reorder --cov=qplot --cov-report=term-missing:skip-covered --cov-report=xml
```

That command measures pytest and its threads. To measure normally exiting
children as well, run the focused process suite separately:

```console
python -m pytest --cov=qplot --cov-config=.github/coverage-subprocess.toml --cov-report=term-missing:skip-covered "@.github/pytest-subprocess-coverage.txt"
```

Use separate `COVERAGE_FILE` paths if retaining both reports for comparison.
The CI coverage job does this and appends the child measurements to each
parent partition before uploading it. Ordinary platform and deadline tests
continue to run without subprocess instrumentation.

The opt-in profile uses coverage.py's subprocess and multiprocessing support;
pytest-cov 7 delegates subprocess measurement to coverage.py. It does not add
signal handlers or patch `os._exit`, and it does not change application launch
arguments. Processes forcibly killed by deadline tests may therefore have no
saved measurements. Keep their behavioural checks even when coverage cannot
record their final execution. See the [coverage.py process guide](https://coverage.readthedocs.io/en/latest/subprocess.html)
and [pytest-cov subprocess support](https://pytest-cov.readthedocs.io/en/stable/subprocess-support.html).

Without an activated environment on Windows, use `.venv\Scripts\python.exe`,
or `..\.venv\Scripts\python.exe` for a neighbouring environment. On macOS use
`MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache .venv-mac/bin/python` and reuse
that cache directory for each command.

The suite runs PyQt without a display. The shared Qt setup lives in
`tests/conftest.py`. Do not set `QT_QPA_PLATFORM` or create a `QApplication` in a
test unless it has a specific reason to override that setup. For an automated
startup check outside pytest, set `QT_QPA_PLATFORM=offscreen` and request shutdown
after observing startup.

### How GitHub selects the checks

**Choose validation scope** reports the documentation, routine, intermediate or
comprehensive tier in the Actions summary.
Each pull request gets one matrix. CI compares the proposed merge with the tip
of `main` that it was merged with, so a later small edit cannot hide an earlier
sensitive change, and new work on `main` does not affect the choice.
For pushes to `main`, CI compares the pushed tree with the previous branch tip.
If a merge leaves exactly the files that the pull request tested, CI skips the
application tests. A merge that combines the branch with newer work on `main` is
tested again. The nightly run would still catch a change that an administrator
merged before its checks had passed.

**Documentation validation** applies when a change touches only `docs/`,
`README.md`, `CONTRIBUTING.md`, `CHANGELOG.md` or `mkdocs.yml`. No application
test reads these files, so it needs no Windows or Mac runner. CI runs Ruff and
the architecture ratchet, builds the application packages and checks the README
in their metadata. The separate **Documentation** workflow, which runs for every
change, builds the site in strict mode and checks the screenshots.

**Routine validation** covers recognised UI, plot processing, configuration,
asset and ordinary test changes. Each desktop platform builds
its native wheel and tests ordinary and editable installations without a compiler.
Each Mac uses a single runner, because GitHub limits how many Mac jobs run at once
and often has no Apple Silicon runner free. That runner builds the native wheel,
runs the compatibility tests and then runs both installation checks. The
installation checks create their own virtual environment, clear `PIP_*`, `PYTHONPATH` and `PYTHONHOME`, and install
only the audited wheels, so the earlier test installation is not reused.

GitHub also limits how many jobs of every kind run at once. On the free plan the
limit is 20, and long test jobs then wait for short ones to finish. Intermediate
runs therefore put the installation checks into the compatibility jobs for the
same Python version on Windows and Linux too. Windows with Python 3.14 has no
compatibility job, so its installation check keeps its own.

| Platform | Full test suite, latest Qt | Compatibility tests | Installation checks |
| --- | --- | --- | --- |
| Windows x64 | Python 3.14, four partitions | 3.12 minimum Qt, 3.13 latest Qt | 3.14 |
| Apple Silicon | — | 3.14 latest Qt | 3.14 |
| Intel Mac | — | 3.12 latest Qt | 3.12 |

The compatibility tests include the protected reader, concurrent writers,
shutdown, desktop integration and real Qt windows. The Windows suite runs
under a standard user account. Every tier from routine upwards also builds the
application and Linux native wheel, checks Ruff and runs mypy against the
installed artefacts.
The Ubuntu lint job runs the architecture ratchet in every tier. A baseline
change alone selects routine validation. When other files change alongside
the baseline, those files determine the tier.

**Intermediate validation** covers every other change outside `native/`, including
database access, file protection, loading workers, process supervision, packaging
inputs, dependencies, release tools and CI itself. It runs every check in the
routine tier, and adds Linux tests, combined coverage, source distribution
validation and the installation checks on every Python version on Windows and Linux.

| Platform | Full test suite, latest Qt | Compatibility tests | Installation checks |
| --- | --- | --- | --- |
| Windows x64 | Python 3.14, four partitions | 3.12 minimum Qt, 3.13 latest Qt | 3.12, 3.13, 3.14 |
| Apple Silicon | — | 3.14 latest Qt | 3.14 |
| Intel Mac | — | 3.12 latest Qt | 3.12 |
| Linux x86_64 | 3.14 with coverage, 3.12 from the source distributions, three partitions each | 3.12, 3.13 and 3.14, each with minimum and latest Qt | 3.12, 3.13, 3.14 |

In both of these tiers the Apple Silicon job is **advisory**. It appears as
`advisory-macos-arm64` and reports its result, but **Required checks** neither
waits for it nor depends on it. Read the result if it arrives. A job that was
never assigned a runner says nothing about your change. Pushes to `main` omit it.

**Comprehensive validation** (the `full-validation` input) runs the full suite on
every supported Python version on Windows and Apple Silicon, and compatibility
tests with both Qt versions on every platform and Python version. All of its
checks are required, including Apple Silicon. A pull request needs it only for
changes to `native/`, which is compiled for each platform, or when CI cannot
compare the change with its base. It also runs every night and for release tags.

| Example change | Tier |
| --- | --- |
| `docs/`, `README.md`, `CHANGELOG.md`, `mkdocs.yml` | Documentation |
| `windows/plot3d.py`, `configuration/`, `tests/windows/` | Routine |
| `scripts/architecture_baseline.json` | Routine |
| `tools/worker.py`, `datahandling/readonly.py`, `windows/_export_paths.py` | Intermediate |
| `tests/datahandling/`, `tests/conftest.py`, `pyproject.toml` | Intermediate |
| `.github/workflows/ci.yml`, `scripts/release.py`, or any unlisted path | Intermediate |
| `native/` | Comprehensive |

The rules are in `.github/scripts/ci_plan.py`. The highest tier of any changed
path applies to the whole run, and a rename counts both paths. A missing base,
failed comparison, empty diff, unrecognised event or invalid input selects
comprehensive validation.

Comprehensive runs use dedicated native build jobs, whose artefacts release
preparation consumes. Each Mac installation check shares a runner with the
compatibility tests for the same Python version. Windows and Linux installation
checks have their own jobs.

To choose a tier yourself, use **Actions → CI → Run workflow**:

| Tier | `full-validation` | `intermediate-validation` |
| --- | --- | --- |
| Comprehensive (default) | selected | either |
| Intermediate | cleared | selected |
| Routine | cleared | cleared |

The documentation tier is only ever selected from the changed files.
Check the automatic selection first to avoid duplicating a run. A manual run
does not replace the checks selected for a pull request.
The aggregate **Required checks** job requires every selected job to succeed,
except the advisory one. A successful pull request run does not establish release
acceptance, which needs comprehensive validation of the exact tagged revision.
The [distribution guide](distribution.md) describes the release checks.

### Nightly validation

Some regressions, such as one specific to Apple Silicon or to Windows with an
older Python version, can surface only in a comprehensive run. The **Nightly
validation** workflow runs one on `main` at 04:23 UTC. It skips a commit that has
already passed, and repeats one that failed or never got all its Mac runners.

**Check the nightly result.** It is the only full check between merging and
releasing. If a job failed after it started, treat it as a defect on `main`. If
its message says it was not acquired by a runner, wait for the next night. To
check a sensitive change before merging it, run comprehensive validation on its
branch as [described above](#how-github-selects-the-checks). This is worthwhile
for changes to CI itself, because an intermediate run cannot exercise every job.

### Reading a failure

Failed tests appear as error annotations on the pull request's checks and on the
workflow run's summary page, with the start of each error. You can read them
without signing in to GitHub, whereas the job log needs an account. A failure in
the packaging checks also names the command or check that failed.

GitHub shows at most ten errors from one step. When more tests fail, the last
annotation lists the remaining names. Annotations appear when the test run ends,
so a job that reaches its time limit has none. `scripts/github_annotations.py`
defines the format and `tests/_ci_annotations.py` reports the tests.

### How the suite is divided

CI splits the full suite into four partitions on Windows, three in the Linux
coverage and package jobs, and two on Apple Silicon. Each has two xdist workers.
`tests/_ci_scheduling.py` assigns whole files using `tests/ci_timings.json`, then
starts the expensive files first. Tests within a file keep their order. All
partitions read the same committed profile, and CI does not fetch timing data
while collecting tests.

Hosted runners differ in speed. The same Windows partition has taken 8 minutes on
one run and 12 on another, so expect the slowest partition to exceed the average
by about a fifth even with a perfect profile. Compare several runs before
refreshing the profile to correct an imbalance.

File costs scale with the number of collected tests. A new file uses the average
cost per test, so it is included immediately. The costs are scheduling estimates.
The profile's `source` field records where it was measured. The current one comes
from a complete local run on Windows, so it does not show files that are unusually
slow on a Mac. It excludes final worker and session teardown.

To refresh the profile, download the `qplot-test-timings-*` artifacts whose names
end in `-full` or `-coverage` from successful jobs, covering every partition. Every
run that tests the application has them for Windows with Python 3.14. Intermediate
and comprehensive runs add Linux coverage, and comprehensive runs add Apple Silicon
and the other Python versions. You can supply several platforms together, because
the updater keeps the slowest total for each file:

```console
python scripts/update_ci_timings.py /path/to/partition-1.xml /path/to/partition-2.xml
```

Review and commit the result. Do not use compatibility-only or interrupted runs,
which omit tests. For a local measurement, add
`-o junit_family=xunit1 --junitxml=/path/to/results.xml` to the test command. The
updater rejects failed or malformed reports before it writes the profile.

To measure turnaround after ten pull request runs, use
[`scripts/report_ci_runs.py`](../scripts/README.md#report_ci_runspy). Compare the
routine median with the 15–20 minute target when runners are available. Long
queue delays call for a different response from slow test files.

## Extended scientific and interaction checks

The normal suite includes a small scan with an independent reference
calculation in `tests/support/workers/measurement_routes.py`. Real QCoDeS
rows revisit some positions and leave others empty. The reference uses
physical pairs, exact sums and explicit bin boundaries. Check a failure's
route, coordinates, actual and expected values before changing a tolerance.
Raw CSV preserves acquisition order. Plot CSV follows the displayed grid
after processing.
The finite visit count has its own check. Give each coordinate one unit
pulse and zero for every subsequent visit. The mean in each cell must equal
the reciprocal of its finite visit count, even when only the overall count
is available in plot metadata.

The extended workflow runs nightly at 03:23 UTC and supports manual replay
with an integer seed. Each job has its own Ubuntu runner and a 20-minute
limit. With the project environment active, reproduce a job locally using
the command in its `summary.json`. For example, these commands use a fixed
seed and run in separate temporary profiles.

```console
python scripts/extended_checks.py sequences --seed 20261212 --scale 1.5
python scripts/extended_checks.py timing --seed 20261212
python scripts/extended_checks.py mutations --seed 20261212
```

- **Sequences** checks six storage layouts, different read boundaries,
  measured and missing cells, cursor labels, units, CSV exports, cancellation
  and all 24 completion orders of four overlapping refreshes. The seed
  changes scan order, return visits,
  chunk sizes and linked plot edits. A failing edit sequence reports the
  shortest subsequence that fails the same assertion. CI runs at display
  scales 1.5 and 2. The ordinary suite uses fixed examples.
- **Timing** runs without parallel pytest workers. A fresh process measures
  the first two heatmap launches and the largest gap between Qt timer events.
  Compare like platforms. Keep these measurements separate from functional
  tests that prepare Matplotlib before timing a refresh. Shutdown and
  cancellation checks retain their own deadlines. The logs distinguish
  when the child reached the injected fault, when the launcher stopped it
  and when the parent observed termination. A separate QCoDeS writer flushes
  each point in one measurement for longer than the reader's query deadline.
  A concurrent reader must keep polling the run list. The test checks every
  saved point, the reader's audit and a checkpoint by the writer.
- **Mutations** checks the unchanged source first, then changes one expression
  at a time in a disposable source copy. A detection requires the intended
  assertion to fail. A different error, missing source expression, skipped
  control or surviving change fails the job. Review the named test and
  mutation together when refactoring.

Reports are written under `other/extended-checks` by default. Every invocation
creates a new directory with package versions, replay command, logs and
JUnit reports. The workflow retains each attempt for 14 days. Inspect the
first failing log even when a retry passes. Use only synthetic measurements.
The export audit collects native counters from the actual backup process.
During cancellation it captures them after a real backup step and checks
file protection, cleanup and writer checkpoint progress after termination.

## Static analysis

Every application module belongs to exactly one list in `pyproject.toml`.
`tool.mypy.files` names the checked modules. Each entry in
`[tool.qplot.typing.deferred]` gives a reason for deferral. Run the inventory
check below to verify both lists against the source tree. Mypy reports how many
files it checked. With `follow_imports = "silent"`, mypy uses imported types
while suppressing diagnostics from modules outside the explicit targets.

When adding or renaming a module, add its exact `src/qplot/...py` path to
`tool.mypy.files`, or record a specific reason for deferring it. When bringing a
module into the checked set, remove its deferral. The inventory check fails for
unaccounted modules, stale paths, duplicate targets, overlapping entries and
empty reasons. Prefer checking new code; deferrals are visible work remaining.

Use a separate analysis venv so the validated Qt stubs do not replace the Qt
version used for runtime testing. `requirements/analysis.txt` pins mypy and
PyQt6 for both contributors and CI. Application dependencies retain the ranges
in `pyproject.toml`; this is an analysis-tool pin, not a complete dependency lock.
The mypy target is Python 3.12 on Linux, matching CI on every contributor OS.
This does not cover every platform-specific branch. Extending static checking
to Windows and macOS remains separate work; runtime CI still tests both systems.

From the repository root on Windows:

```powershell
.venv\Scripts\python.exe -m venv .venv-analysis
.venv-analysis\Scripts\python.exe -m pip install --only-binary=:all: -e . -r requirements/analysis.txt
.venv-analysis\Scripts\python.exe scripts/check_typing_inventory.py
.venv-analysis\Scripts\python.exe -m mypy
```

Use `..\.venv\Scripts\python.exe` for the first command if the development
environment is beside the repository. On macOS/Linux:

```bash
MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache .venv-mac/bin/python -m venv .venv-analysis
MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache .venv-analysis/bin/python -m pip install --only-binary=:all: -e . -r requirements/analysis.txt
MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache .venv-analysis/bin/python scripts/check_typing_inventory.py
MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache .venv-analysis/bin/python -m mypy
```

For an unpublished native dependency, include the matching locally built native
wheel in the install command, as described in
[Using an unpublished native package](distribution.md#using-an-unpublished-native-package).
CI installs its current-revision application/native wheels before the same
analysis requirements. No extracted stubs or `PYTHONPATH` overrides are needed.
Keep runtime tests in the development venv.

### Architecture ratchet

`scripts/check_architecture_ratchet.py` counts known complexity patterns in
each `src/qplot` module and compares them with
`scripts/architecture_baseline.json`. The counted patterns are
`self.__dict__.get(...)`, defensive `getattr`/`hasattr` on `self`, access to
another object's private members, explicit `Class.method(self, ...)` dispatch,
manual `blockSignals(True)`, hand-built SQLite URIs and private imports across
packages. A count above its baseline fails. So does a count below it, until
`--update` records the improvement. `--update` only lowers counts and removes
cleared files. On pull requests, lint also compares the proposed baseline with
the baseline on `main`. Any increase for a file and metric fails,
even if the code matches the proposed count. Missing entries count as zero,
so clear counted patterns before renaming a file. The check also rejects any import of
`qplot.windows`, including lazy imports, from `qplot.datahandling`,
`qplot.tools` or `qplot.configuration`; no baseline applies to that rule.

Dispatch checks use project class definitions as well as conventional class
names. They cover private and lower-case classes, imported aliases and local
choices between mixins. Use cooperative `super()` for the next implementation
or ask the owner for an operation. Selecting a class and calling its method
with the current receiver bypasses that interface.

The same check reserves the small set of fields in `STATE_OWNERS` for
their defining modules. This catches a mixin using the same `self` to read or
write another owner's plot order, renderer registries, manual colour limits,
colour map, volume cuts, axis ranges and link revisions, refresh state or selected-run
publication records. The check covers attribute names, assignment targets
(including class defaults) and exact string literals, including dictionary
keys. It does not resolve computed names or aliases of the underlying objects.
Read accepted derived metadata through `TrustedDerivedQtBridge.derived_metadata`.

The import rule covers literal `__import__` and `importlib.import_module` calls,
including imported aliases, literal `fromlist` entries and relative imports
with a literal package or `__import__` level. Computed names still require review.
Fresh-process numerical tests block application
dependencies, including `qplot_native`, and exercise the import guard itself.

On pull requests, the lint job also runs `--base-commit <tip of main>`. This
compares changed Python files and new untracked Python files against base
blobs. It counts operations by enclosing class and function, action and target.
Moving a line is harmless. Deleting one private write cannot pay for another
in the same file. The comparison includes direct replacements on imported
modules, including dotted names. For simple local aliases of private
attributes it checks stores, container mutations and patch targets. Stores
and mutations include indexed members and aliases captured by callbacks.
This includes instance dictionaries and values obtained with a private
mapping's `get` method. Direct `vars(self).get` and `self.__dict__.get`
share one allowance. Arguments shadow enclosing aliases. The analysis
is lexical. Review computed keys, method results and names reused in loops
or comprehensions by hand.
Use the same command locally before review.

For application code the same comparison also checks the receiver and member
of each counted private access, private imports across packages, explicit class dispatch and
the key of defensive lookups on `self`. Moving these operations within their
file preserves their count. Replacing a private read with another, including
a call to `getattr`, fails even when the file total falls. Test observations
remain advisory.

The comparison reports new database opens and likely destructive file calls
for human review. Check the purpose, path, access mode, cancellation and
cleanup of each. This syntactic approximation cannot prove path safety or
resolve arbitrary aliases, control flow and dynamic calls. Keep native access
audits and behavioural tests independent of it.

The same check counts, per file under `tests/` and in the same baseline, three
patterns that let tests bypass production owners or pass without checking
anything:

* `test-private-write`: assigning, augmenting, annotating with a value or
  deleting a private attribute of another object; assigning or deleting any
  attribute or item reached through another object's private member, such as
  `window._loader.start = fake` or `window._cache["key"] = 1`;
  `setattr`/`delattr` or `object.__setattr__`/`__delattr__` with a private
  name; `__dict__` or `vars()` item writes, `update`, `setdefault` and `pop`
  with a private key; and private keyword arguments to `types.SimpleNamespace`.
* `test-private-monkeypatch`: `monkeypatch.setattr`/`delattr`/`setitem`/
  `delitem` and `unittest.mock.patch`, `patch.object` and `patch.dict` when
  the patched name is private, when the target is reached through a private
  attribute of an object (`monkeypatch.setattr(window._loader, "start", f)`),
  or when the target is `__dict__` or `vars()` with a private key. A private
  module on its own does not count: patching a public name where a private
  qplot module looks it up, as in
  `monkeypatch.setattr("qplot.windows._plot_state.perf_counter", f)` or
  `patch.object(database_actions, "log_event")`, is the normal seam for fakes.
  The check resolves the leading segments of a dotted qplot target against the
  modules and packages under `src/qplot`; for other string targets every
  segment but the last is taken to be a module. In the object form, a receiver
  rooted at a qplot name is resolved the same way, and one rooted at a name
  bound by `import x` or `import x.y as z` outside qplot is taken to be modules
  throughout. A name bound by `from x import name` outside qplot is an object,
  so `monkeypatch.setattr(dialog_plot._loader, "start", f)` counts whether or
  not the `dialog_plot` fixture is imported from `tests/support`.
* `test-private-default-lookup`: `getattr(obj, "_x", default)`,
  `hasattr(obj, "_x")`, `"_x" in vars(obj)`, `"_x" in obj.__dict__` and
  `obj.__dict__.get("_x")` on any receiver except the `sys` module. Such a
  lookup keeps passing after the field it names is removed.

A private name starts with one underscore. Dunder names and the namedtuple API
(`_replace`, `_asdict` and similar) are excluded. For writes, a name that a
test file imports from a private qplot module, or binds to one (for example
`from qplot.datahandling import _database_probe as probe` or
`from qplot.windows._plot3d import DropAxisPlan`), is itself a private segment,
so `probe.LIMIT = 1` counts. To replace a module-level name in a test, use
monkeypatch; a direct assignment is counted because it is never undone.
The checker cannot infer ownership from arbitrary return values.
For example, `displayed_axis_names` returns a fresh dictionary that callers
can edit. A helper returning someone else's container gives no such permission.

Writes through `self`, `cls` or `super()` are not counted, so a test double
may keep its own fields. That exemption is for a double's own state, not state
inherited from a production class: a test subclass of a production class that
writes `self._x` is not counted, but it bypasses the owner in the same way and
should be avoided.

Private reads of other objects, as attribute loads, two-argument `getattr` or
`__dict__` items, are reported with their total and the five busiest files on
every run but are neither frozen nor failed. Container mutators in the
checker's `MUTATORS` set, including in-place sorting and set updates,
called on a receiver reached through another object's private
attribute, such as `window._cache.update(key=1)` or
`cut._label_updates.append(x)`, count as `test-private-write`; a private module
or `self`/`cls` on the way does not make them count. Other method calls on a
private member, such as `window._loader.start()`, are reported as reads only.
When a test count rises, the check lists every finding of that file and metric
as `path:line: metric name`.

Observe behaviour through the owner's public reads. Arrange state with seeding
helpers in `tests/support` that use the owners' public operations;
`seed_run_selection` seeds the selected run through `RunSelection`'s public
`snapshot` and `restore`, although its file still has one counted defaulted
lookup. Instead of monkeypatching a private name, patch the public name where
the code under test looks it up, or pass the collaborator through a public
constructor or factory parameter. If none of these is feasible, stop and
explain why instead of raising the baseline.

The check uses only the standard library, so run it from the development venv.
CI runs it in the `lint` job after Ruff:

```powershell
.venv\Scripts\python.exe scripts/check_architecture_ratchet.py
.venv\Scripts\python.exe scripts/check_architecture_ratchet.py --update
```

On macOS/Linux:

```bash
.venv-mac/bin/python scripts/check_architecture_ratchet.py
.venv-mac/bin/python scripts/check_architecture_ratchet.py --update
```

## Isolation and measurement safety

`tests/conftest.py` provides the process-wide QApplication, restores QCoDeS's
default database location and audits snapshot-connection cleanup. Integration
isolation is the default. Only audited `pure` tests bypass it; neither those
tests nor their fixtures may need Qt initialisation or database fixtures.
Each pytest process writes qPlot's default log to its own directory under
`qplot-test-logs` in the system temporary directory. Pytest also sets `HOME` and
`USERPROFILE` to that directory, so subprocesses that inherit the environment
write their default qPlot log in its `.qplot` subdirectory. A later pytest
process removes directories whose owner has exited, for example after a timeout
or a killed worker.

Nobody can answer a modal window on the offscreen platform, so an unexpected
one would block its pytest worker indefinitely. Integration tests therefore run
with two guards. `ErrorDialog.exec()` is answered at once and the test fails at
teardown with the dialog's title, message and details. Any other modal dialog
or popup menu still open after 30 s is closed and fails the test in the same
way, before CI's 90 s per-test timeout. A test that answers a real error dialog
itself uses the `modal_dialogs` marker; patching `ErrorDialog.exec` in the test
also takes precedence. Dialogs opened in module- or session-scoped fixtures, or
in fixtures set up before `integration_state`, are outside both guards.

Every test also has a default limit of 300 s (`timeout` in `pyproject.toml`,
using pytest-timeout's thread method). A hang that is not a modal window, such
as a deadlock or a join without a bound, then fails with thread stack dumps
instead of stalling a local run. The thread method ends the stalled process:
under `-n`, its worker is replaced and the run continues; in a serial run, the
run stops. CI's explicit `--timeout=90` and per-module `timeout` marks take
precedence over this default.

Generate test measurements only in owned temporary locations. Preserve the
database-access invariant when exercising qPlot: its source main database and
WAL handles stay physically read-only, and it must not modify the main database,
WAL or rollback journal. The pinned SQLite VFS may perform the permitted shared
memory operations on the exact colocated SHM file. Keep native audit checks and
file-content checks: either alone gives incomplete evidence. Reader deadlines,
cancellation and checkpoint release also need dedicated checks.

Shared fixtures must release their writers, readers, windows and subprocesses,
including when setup or an assertion fails. Retain separate-process file audits
where closing an audit descriptor in the reader process could release POSIX
locks. Use bounded event-driven waits for asynchronous work; an arbitrary sleep
is not evidence that the requested state has arrived.

At an explicit test-writer boundary, establish a stable artefact baseline before
submitting the reader work being checked. Windows can publish pending writer
timestamps when the first audit handle closes. Keep exact post-read comparisons;
do not ignore timestamps or replace a baseline after a reader protection failure.

Desktop tests that require symlinks request the `directory_symlinks` capability
fixture. Native Windows registry tests request `native_registry`, which redirects
the real API to a disposable HKCU test root and removes it afterwards. Capability
probes may skip before application code runs; failures inside the application
must still fail the test. Never use real file-association keys as test storage.

## Deciding whether a failure is a defect

Establish the intended behaviour from the current project requirements and
documentation, then compare both the assertion and the implementation against
it. A passing implementation is not the specification, and an existing test
is not automatically correct.

Classify a failure before changing an expectation:

* **Application defect:** the software violates a current requirement. Preserve
  a regression case while fixing the software.
* **Obsolete expectation:** a documented requirement has changed. Update the
  assertion and explain the current requirement it now protects.
* **Test defect:** a fixture, mock, timing assumption or assertion is incorrect.
  Repair the test without weakening the product requirement.
* **Environment limitation:** a platform, filesystem capability or dependency
  is unavailable. Report the limitation; use a narrow, explained skip only
  when the condition genuinely does not apply.

When intent remains ambiguous, resolve that product decision explicitly. Do not
add settings migrations to satisfy old settings tests: incompatible settings
may reset to validated current defaults. Keep safe persistence and backup
checks. Unsupported or malformed database rejection tests protect the read
boundary and are not a promise to support old QCoDeS schemas.

## Preview and plot lifetimes

`widgets/test_preview_controller.py` covers startup faults, reentrant source
changes, synchronous and duplicate completion, cancelled generations and queued
timers. `test_preview_startup.py` checks the real Qt adapter, widget destruction
and a real worker retry with exact source-file observations. Existing priority,
selection, cache and database-replacement tests remain in use.

`windows/test_plot_lifetime.py` checks native widget retirement after close,
retained source ownership and closure during an active publication. These tests
do not forcibly delete the plot under examination. Test teardown still retires
the whole main window after asserting the behaviour.

The [workflow performance assessment](performance-assessment.md) describes the
opt-in measurements. Profiling CLI tests validate real line/heatmap rendering,
refresh completion, report creation, source preservation and shutdown without
asserting machine-dependent elapsed-time or memory thresholds.

## Simplifying coverage

`test_fenced_work.py` checks the shared generation fence, guarded startup,
deferred completion and quiet cleanup without Qt. Controller tests continue to
check each controller's own policy.

`test_run_selection.py` checks each operation of the main window's selected run
and the invariants it keeps, without Qt. Window tests seed a selection with
`seed_run_selection` from `tests/support/windows/run_selection.py`, which
restores the named fields and advances the fence without closing a dataset, and
read it back through `window.run_selection`.

Database-loading lifecycle tests have two boundaries:

* `test_database_load_controller.py` supplies a small host with no widgets or
  background threads. It checks ownership, startup and completion failures,
  stale callbacks, cancellation, retry supersession and publication cleanup.
* `test_database_worker_errors.py` exercises the real main window, Qt error
  presentation and workers against temporary QCoDeS databases. Its startup
  failure cases preserve the prior view and database artefacts, check reader
  closure, and then perform a successful retry.

Focused window doubles use `seed_load` from `tests/_database_load_fakes.py` to
arrange controller state. Production window observations remain read-only.
Existing publication rollback, source replacement, shutdown, refresh and export
tests continue to exercise their separate boundaries.

`test_database_refresh_controller.py` applies the same small-host approach to
refresh ownership, coalescing, stale callbacks, queued cancellation, startup
failure and nested page/completion events. In `tests/_database_refresh_fakes.py`,
`seed_refresh` installs the controller. `start_refresh` admits a controlled
worker through normal startup. A second request exercises coalescing.
Real-window refresh startup failures verify
that the accepted reader, selection and source artefacts survive and that a
subsequent refresh succeeds. Existing source checks and basic-page rollback
assertions remain in the UI tests, including Qt receiver disconnection on
window destruction.
The coalesced-refresh regression also destroys the QObject before its queued
timer fires and checks that no further worker is submitted.

For snapshot detail tests, use `ControlledDetailUi` from
`tests/support/windows/database_details.py` to admit workers with the real
controller. Deliver batches and completions through those workers, including
stale signals after cancellation. Observe the run list and take a fresh
`channel()` snapshot after each transition. For plot lifetime tests, close
a constructed plot with a real consumer, release the attachment and wait for
Qt destruction. Check that another dataset user alone cannot keep it alive.

Plot refresh follows the same boundary. `test_plot_refresh_controller.py` checks
startup faults, cancellation, reentrant replacement, duplicate completion,
coalescing and publication ownership without worker threads.
`test_plot_refresh_startup.py` injects failures into real line and heatmap windows,
preserves the displayed arrays and source database, then performs a successful
retry. It also verifies GUI-thread publication and pool ownership through concrete
rendering. Focused window doubles use `tests/support/plot_refresh.py` to
admit a controlled worker. Deliver late signals through the original connection
so the test exercises the generation fence. Existing cache
rollback, source-sidecar, overlay, volume, cut and shutdown tests remain in use.

`test_plot_publication.py` exercises exact snapshots, explicit terminal outcomes
and conditional shared-cache rollback without constructing windows.
`test_plot_publication_integration.py` injects failures and cancellation during
real line and heatmap rendering, and starts nested refreshes from preparation
and completion callbacks. `test_volume_publication.py` verifies metadata recovery
and retry after dependent-view failures in volumes and cuts. These tests retain
source-artefact assertions; sidecar-replacement tests also cover final completion
before commit.

`test_heatmap_viewport.py` covers range decisions, debounce ownership and staged
publication outcomes without constructing windows. Real SQL heatmap cases in
`test_heatmap_viewport_integration.py` exercise failed zoom/full-view rendering
and retry, rapid changes during publication, nested newer results, cancellation
on close or source rejection, and retained plots after selecting another
database. They check rendered values and preservation of source artefacts.
`test_heatmap_layer_integration.py` also checks that a hidden SQL source can
reload while retained and cancels pending viewport work on final removal.

`tools/test_heatmap_resolution.py` checks immutable reporting facts, conservative
fallbacks, missing metadata, cropped views and explanatory wording without
constructing windows. `windows/test_heatmap_resolution_state.py` covers report
publication outcomes. The real SQL cases in
`windows/test_heatmap_resolution_integration.py` check open dialogue updates,
failed renders and retries, nested newer publications, full-resolution transitions
and source rejection, retaining protected-source artefact assertions. Hidden-source
cases verify that completed publication snapshots are released even without
warning controls. Their SQL heatmap fixture lives in
`tests/support/windows/sql_heatmap.py`.

Consolidate tests that protect the same behaviour with the same setup into
clearly named parametrised cases. Keep independent expected values and oracles.
In particular, numerical expectations must not be obtained by calling the
implementation under test. Preserve tests for distinct loading routes, dtype
boundaries, missing values, cancellation phases and source-file lifetimes even
when their outputs look similar.

Before removing a test, identify the requirement it protects and its remaining
replacement. Separate moves and renames from expectation changes in the review.
Compare collection before and after structural changes so cases cannot disappear
silently. Coverage percentages help locate unexercised code, but do not establish
assertion quality. Python coverage also does not measure native C branches, and
a Windows run cannot validate macOS or POSIX-only behaviour.
