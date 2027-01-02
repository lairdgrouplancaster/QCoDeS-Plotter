# Distribution

This repository builds two distributions: the pure-Python application
`qplotter` at the root and `qplotter-native` in `native/`.
Application imports remain `qplot`, and native imports use `qplot_native`.
Both [qplotter](https://pypi.org/project/qplotter/) and
[qplotter-native](https://pypi.org/project/qplotter-native/) have existing
PyPI projects. Check the exact version and platform files before installing
a particular release. A source tag alone does not establish publication.

The authoritative package version is `project.version` in `pyproject.toml`.
At runtime, `qplot.__version__` reads the installed `qplotter` metadata through
`importlib.metadata`.

## Desktop launcher setup

`python -m qplot.desktop setup` is shipped in the ordinary pure-Python
application wheel and sdist. It creates a per-user macOS AppleScript applet or
Windows Script Host launcher plus Start-menu shortcut, pointing to the Python
interpreter used at setup. macOS uses the built-in `osacompile` and `codesign`
tools; Windows uses Windows Script Host and the Unicode IShellLinkW COM
interface. No extra package, compiler, standalone Python bundle, or separate
release artifact is required. File registration is opt-in and never sets a
default handler. Windows uses the documented [OpenWithProgIds registration](https://learn.microsoft.com/en-us/windows/win32/shell/how-to-include-an-application-on-the-open-with-dialog-box).
See [Desktop launcher](desktop-launcher.md) for the user instructions.

Setup adds a desktop shortcut by default: a symbolic link to the macOS app or
a copy of the Windows shell link. Windows resolves the current user's Desktop
through `SHGetKnownFolderPath`, including redirected folders. Setup creates
shortcuts exclusively and records ownership before signing or registering the
launcher; removal preserves changed or replaced shortcuts. Pass
`--no-desktop-shortcut` to omit creation.

The application wheel includes prebuilt ICNS, ICO, and PNG versions of the
program, database, WAL, and SHM icons alongside editable SVG masters in
`qplot/assets`. Each icon has a dedicated small-size SVG. The database uses a
red page and white Coulomb peak; the program uses a white tile and red peak.
White WAL and SHM documents retain grey symbols and small red accents.
The [branding notes](assets/branding/README.md) identify the source artwork,
editable family exports and licence.
Setup copies the platform icon into the launcher before macOS signing or
Windows shortcut creation. On macOS, it explicitly registers the signed bundle
with Launch Services; removal unregisters the bundle before deleting it.
Finder can retain cached icons after an update, so registration alone does not
guarantee that an already-open Finder window refreshes immediately.
Icon Services can also retain older artwork across Finder restarts. Setup does
not clear the shared per-user icon cache, because it also serves other apps.
Qt also sets the rounded-square program
icon for launches from a terminal. With `--file-associations`, the database
registration uses the folded-page icon, while WAL and SHM get icon-only
declarations. macOS declares imported file types and uses document role/rank
`None` for the companions, so Finder can select their icons without offering
qPlot as an opener. Windows
sets only their per-user extension `DefaultIcon` values and records the previous
values in `installation.json` for ownership-checked restoration on removal.
No companion open verb or default application is registered.
On macOS, desktop setup includes an interpreter copy inside the signed launcher.
GUI supervision uses this same bundle for desktop launches, so the launcher and
viewer share a Dock identity. Terminal launches use a cached, ad-hoc-signed
`qPlot.app` host. The host contains a
copy of the running interpreter executable and an applet for reopening the
viewer; CPython's `__PYVENV_LAUNCHER__` preserves the selected virtual environment.
Cache entries are derived from the interpreter, launcher sources and icon;
existing entries are verified read-only and never overwritten. Offscreen runs
use the original interpreter directly.
The [icon rendering helper](../scripts/README.md#render_iconspy) rebuilds the
binary assets during development; normal setup only copies the shipped files.

Launcher payloads import only the standard library before configuring the
per-user Matplotlib cache and logs. They validate the recorded installation
and call `qplot.__main__.run`, retaining the existing shutdown supervisor and
reader protections. Launches use the recorded interpreter with `-I` to exclude
the working directory and `PYTHONPATH` from import discovery. Recreate launchers
after moving an installation. Generated applets are ad-hoc signed locally;
these are user-created launchers, not notarized standalone distributions.

`tests/desktop/test_desktop.py` covers generated artefacts, exact argument forwarding,
isolated startup outside the checkout, setup/removal guards, and native macOS
compilation/signature checks. The existing platform test matrix discovers these
tests from the same application artifacts as the rest of the suite.

## Ordinary installation

Install the latest stable PyPI release in a supported virtual environment.

```console
python -m pip install --only-binary=:all: qplotter
```

The 1.7.2 application uses the published `qplotter-native==1.0.2` wheels
and requires QCoDeS 0.54.0 or later. Check PyPI for the application version
before installing it. A tag alone does not establish publication.

Once published, install that release explicitly with

```console
python -m pip install --only-binary=:all: qplotter==1.7.2
```

To upgrade an existing `qplotter` environment after publication, close qPlot
and use the same command with `--upgrade`. Check `python -m pip check` and
**Help → About qPlot**. When changing Python versions, create a fresh virtual
environment first. Incompatible preferences may reset on first start.
See [configuration](configuration.md) for backup and recovery.

The application installs its native dependency and all runtime dependencies
automatically as wheels. Native PyPI releases contain **only wheels**. Without
a compatible native wheel, even pip's default installation cannot fall back to
compiling native source. `--only-binary=:all:` also prevents source builds of
runtime dependencies. Application sdists remain on PyPI; native source builds
are an explicit developer workflow from this repository or its CI native sdist.

To try a local build of the application before publication, install the
validated application wheel in a fresh environment. Pip obtains the pinned
native wheel from PyPI.

```console
python -m pip install --only-binary=:all: dist/qplotter-1.7.2-py3-none-any.whl
```

When validating a paired release with a new reader, supply both validated
wheels from the same revision.

Application installs expose the `qplot`, `qplot-cfg`, and `qplot-generate-db` entry
points.

## Editable application development

For 1.7.2, install the editable application with the published reader.

```console
python -m pip install --only-binary=:all: -e ".[dev]"
python -m qplot
```

Python edits are picked up when qPlot next starts, without reinstalling the
application or rebuilding native code. All runtime and development dependencies
are wheels. See [Contributing](contributing.md#change-the-code) for the complete
setup.

### Using an unpublished native package

This step applies only to branches that require an unpublished reader.
Either [build it](#native-development) or take the wheel from a CI run of
the same revision. On GitHub, sign in, open **Actions → CI** and download
the artefact for your platform from a successful run that built it.

| Platform | Artifact |
| --- | --- |
| Windows x64 | `qplotter-native-windows-x64` |
| macOS ARM64 | `qplotter-native-macos-arm64` |
| macOS Intel | `qplotter-native-macos-intel` |
| Linux x86_64 | `qplotter-native-linux-x86_64` |

Extract the wheel into `dist` and supply its exact path as an additional pip
argument, replacing the placeholder:

```console
python -m pip install --only-binary=:all: "dist/<matching-native-wheel>.whl" -e ".[dev]"
```

## Replacing the old distribution

Historical tags installed a distribution named `qplot`. That distribution and
`qplotter` own the same Python package and commands, so they must never
coexist. Prefer a fresh venv. Before reusing an environment, confirm that
the desired release is available for your Python and platform. Close qPlot
and uninstall the overlapping packages before installing the replacement.

```console
python -m pip uninstall -y qplot qcodes-plotter qcodes-plotter-native qplotter qplotter-native
python -m pip install --only-binary=:all: qplotter==1.7.2
python -m pip check
python -c "from importlib.metadata import packages_distributions; p = packages_distributions(); assert set(p['qplot']) == {'qplotter'}; assert set(p['qplot_native']) == {'qplotter-native'}"
```

If both names were previously installed, removing the old one can delete shared
files; reinstalling the new packages **after both removals** repairs ownership.
For old editable installs, uninstall first and remove the legacy generated
metadata from the reused checkout before installing the new editable app:

```console
python -c "import shutil; from pathlib import Path; [shutil.rmtree(p) for p in (Path('src/qplot.egg-info'), Path('src/qcodes_plotter.egg-info'), Path('native/src/qcodes_plotter_native.egg-info')) if p.is_dir()]"
```

These ignored directories contain only generated packaging metadata, and a fresh
checkout does not have them. Removing them prevents pip from reporting the old
distribution alongside `qplotter`. Settings and measurement
databases are outside pip's package files. Historical Git tags, such as `v1.5.0`
and `v1.6.0b1`, retain their original packaging.

## Supported platforms

| Platform | Native publication wheel | Application validation |
| --- | --- | --- |
| Windows x64 | `cp311-abi3-win_amd64` | CPython 3.12–3.14; unprivileged reader/GUI checks |
| macOS ARM64 | `cp311-abi3-macosx_*_arm64` | CPython 3.12–3.14 |
| macOS Intel | `cp311-abi3-macosx_*_x86_64` | CPython 3.12–3.14 |
| Linux x86_64 | repaired `cp311-abi3-manylinux_2_28_x86_64` | CPython 3.12–3.14; headless GUI/reader checks |

Windows and macOS are the supported desktop platforms. Linux native wheels
require glibc 2.28 or newer; runtime wheels may impose further OS requirements,
and system Qt libraries such as `libegl1` may be needed. Interactive Linux GUI
support is not claimed. ARM Linux, Windows ARM64/32-bit, musl Linux, PyPy and
free-threaded CPython are outside this matrix. The exact release must pass its
hosted jobs before these configured checks count as acceptance.

### Python 3.15 readiness

Checked against upstream on **29 October 2026**. The application minimum is
3.12, and the supported range remains standard CPython 3.12–3.14.

- [APSW 3.53.4.0](https://pypi.org/pypi/apsw/3.53.4.0/json), the current exact
  pin, has no CPython 3.15 wheels.
- [APSW 3.54.1.0](https://pypi.org/pypi/apsw/3.54.1.0/json) has ordinary
  `cp315-cp315` wheels for Windows x64, both Mac architectures and Linux x86_64.
- [QCoDeS 0.62.0](https://pypi.org/pypi/qcodes/0.62.0/json) requires Python
  3.12 or newer and depends on `h5py>=3.10.0`. Earlier QCoDeS releases allowed
  by qPlot also require h5py. [h5py's published files](https://pypi.org/pypi/h5py/json)
  contain no CPython 3.15 wheels across any release, including prereleases;
  the latest release is 3.16.0.
- [QCoDeS's test workflow](https://github.com/microsoft/Qcodes/blob/a34b9646d8e89d74e47b7495bf34c7c7b43d64fb/.github/workflows/pytest.yaml)
  includes Python 3.15 only on Linux and installs HDF5 development headers to
  build h5py from source. This does not establish compiler-free installation.

Wheel-only pip resolver probes were executed from the project CPython 3.12.2
venv, targeting ordinary CPython 3.15 on Windows x64, macOS 14 ARM64/Intel,
and glibc Linux x86_64. Even with APSW 3.54.1.0 substituted **only in the
dependency probe**, all four failed on h5py. The probe omitted qplotter-native
to isolate upstream readiness; it did not install packages or load the reader
against an unaudited SQLite. Cross-platform resolution is a prerequisite
check, not execution on those platforms, and the failure can mask further
dependency issues.

The candidate retains APSW 3.53.4.0 / SQLite 3.53.4, its source ID, ABI
declarations and runtime guards. The published qplotter-native 1.0.2
wheels include the Windows live reader fix. The
native distribution's `Requires-Python: >=3.11`, build interpreter and
`cp311-abi3` tag describe its retained stable ABI; they do not advertise
application support for Python 3.11.

Before adding 3.15, require wheel-only resolution of the complete dependency
chain on each target, audit the candidate SQLite's upstream changes, internal
layouts and VFS/SHM assumptions, and release a separately versioned native
package with coordinated exact APSW, SQLite/source-ID and ABI checks. Then run
the existing compiler-free wheel/editable installation, installed artifact,
database safety, live-reader, cancellation/shutdown and GUI checks on 3.15,
including Linux headless validation. Free-threaded Python and PyPy remain
outside scope. No source-build fallback is part of ordinary installation.

## Native development

Use the project venv and an explicitly installed platform C toolchain/SDK: MSVC
Build Tools with the C++ workload and Windows SDK on Windows, Xcode Command Line
Tools on macOS, or a C toolchain and Python development headers on Linux.
From the root:

```console
python -m pip install --only-binary apsw ./native
python -m pip install --only-binary=:all: -e ".[dev]"
python -m build native --outdir dist
python -m pytest --no-cov tests/datahandling/test_trusted_live.py tests/datahandling/test_readonly.py
```

Native source archives are built/validated in CI and retained in its
`qplotter-native-linux-x86_64` artifact, but never uploaded to PyPI. Building an
explicit archive path with `python -m pip install --only-binary apsw <native-sdist-path>`
is also a developer-only source build.

An editable install of the application does not rebuild native code. After
changing C sources, run:

```console
python -m pip install --no-deps --force-reinstall ./native
```

Remove stale `native/build/` output before switching compilers or architectures.
The full `python -m pytest` includes all database-safety and concurrent-writer
checks.

Retain the stable ABI, physical read-only main/WAL handles, exact-SHM protections
and coordinated native/APSW/SQLite pins. When those change, release a new native
version and coordinate the application pin and compatibility checks. Python-only
releases can keep the existing pin.

## Package Validation

Build local release artifacts from a clean source tree with:

```console
python scripts/validate_distribution.py --check-clean
python -m build native --outdir dist
python -m build
```

Validate the contents and testability of the built artifacts, then validate
their metadata with:

```console
python scripts/validate_distribution.py dist
python -m twine check dist/*
```

For a platform job that builds both wheels without sdists, use
`python scripts/validate_distribution.py --wheel-only dist`; it performs the
same wheel-content and installed-helper smoke checks without requiring sdists.
Both local wheels remain explicit pip arguments throughout installation, so
neither qPlot distribution is fetched from PyPI.

CI also uses `--install-only --with-dev-tools --audit-path
dist/wheel-installation-audit.py dist` to install the pair into the selected
test interpreter. It first force-installs both explicit wheels with
`--no-index --no-deps`, then resolves dependencies with both wheel paths still
explicit. Missing or duplicate artifacts fail before installation. An isolated
import audit checks module origins before loading the extension and compares
installed package locations, versions, and every runtime file's SHA-256 with
the supplied wheels. The full and compatibility pytest jobs
disable the development `pythonpath=src` setting and run the same audit inside
each pytest process through `QPLOT_CI_WHEEL_AUDIT`. A checkout import, changed
extension, or older installed release fails validation.

Compiler-free acceptance uses separate fresh virtual environments for each
installation path:

```console
python scripts/validate_compiler_free_install.py --mode wheel dist
python scripts/validate_compiler_free_install.py --mode editable dist
```

The ordinary path installs both explicit wheels and the complete runtime
dependency set with `--only-binary=:all: --no-cache-dir`. The editable path
extracts this run's application sdist outside the checkout and installs it with
`--editable <source>[dev]`, the explicit prebuilt native wheel, and the same
binary-only dependency policy. Pip's install reports must show wheels for every
dependency, and `pip check` must succeed. No native sdist is installed. Download
and build caches are disabled; neither environment inherits installed packages.

C and C++ compiler selection and PATH commands deliberately fail. A venv `.pth`
audit hook also rejects absolute compiler paths, including in pip's isolated
build subprocesses. Negative controls prove these guards work. Pip's optional
`rustc --version` user-agent probes are rejected too; those failed probes are
the sole permitted additional compiler attempts. Any build invocation fails
acceptance.

Both paths launch the actual installed `qplot` command offscreen and observe
its visible MainWindow inside the real Qt event loop before requesting normal
shutdown. They then run the retained installed-package, trusted-WAL-reader,
concurrent-writer/checkpoint, database-protection and shutdown smoke checks from
outside the repository. For editable acceptance, an existing application
Python module is changed in the extracted source and a fresh interpreter must
observe the changed function without another install/build command. The native
wheel hashes, file identity and modification time must remain unchanged across
the edit, startup and reader checks. The temporary source is discarded afterward.

The source distribution deliberately contains all source tests and fixtures,
shared `tests/conftest.py`, project metadata, documentation, developer scripts,
application source, schemas, and CSV resources. The separate native sdist
contains its build metadata, package, C source, and SQLite ABI header. Virtual
environments, build output, caches, coverage output, bytecode, `.DS_Store`, and
compiled `.so`, `.pyd`, `.dll`, and `.dylib` files are excluded. The artifact
validator independently rejects those compiled files in an sdist, so native
wheels must build the extension from source.

The native wheel contains the `cp311-abi3` extension
`qplot_native._trusted_vfs_native` and is platform-specific. The application
wheel is `py3-none-any`. The application requires exactly native version 1.0.2;
both distributions pin APSW 3.53.4.0. Keep these dependencies, the validator's
pins, and the Python/native SQLite 3.53.4 and source-ID checks coordinated.
The reader also rejects an incompatible native distribution version, SQLite
version, or VFS name before loading the extension. The Windows optimisation
preserves the [native database protections](trusted-live-reader.md).
The setuptools native build selects
C11 mode for MSVC and preserves `Py_LIMITED_API=0x030B0000`, `py_limited_api=True`,
and the `cp311` wheel setting.

The Stage 3 supervisor, protocol, and helper target are ordinary installed
Python modules under `qplot.datahandling`. Setuptools package discovery includes
them in every wheel, while the source-distribution policy's `graft src` includes
them in every sdist. The artifact validator compares both artifacts with the
source inventory, so omitting any helper module fails validation. The helper is
not a console entry point; the supervisor starts its package-level target with
the multiprocessing `spawn` context.

The Stage 4 fixed-query adapter and application read broker are ordinary
installed Python modules as well. The same exact source-inventory comparison
requires them in every wheel, while `graft src` and `graft tests` require all
Stage 4 modules, tests, and fixtures in the sdist. Mypy lists new application
modules explicitly. The Qt-free `_shutdown_supervisor` module is packaged by
the same inventory and runs behind the existing `qplot` entry point: the
entry-point process establishes complete qPlot-tree containment before the GUI
imports Qt or starts helpers. POSIX uses a dedicated child session/process group
anchored by its retained unreaped leader. The installed
`_windows_shutdown_job` module instead uses retained handles and atomically
assigns the suspended GUI to a kill-on-close Job Object as part of process
creation. Stage 4 changes no console entry-point declaration or version
metadata.
Its trusted-first run list, refresh, progressive metadata, and selected plain
view share one broker-owned supervisor. Snapshot fallback remains a narrow
initial-open outcome; ordinary fallback selection is basic-only and starts no
selected-detail worker or additional selected-detail snapshot. Fallback
metadata and retained preview paths can still create private snapshots.
Trusted plots use broker capture or numeric aggregation. Trusted raw CSV
exports capture the selected run through the same broker. Fallback plots
and CSV exports use protected snapshots, as can fallback previews.
The Stage 5A scheduler and
Stage 5B coordinator, derived-query, rendering, and cache modules are normal
installed Python package files and are covered by the same wheel/sdist inventory
comparison and explicit mypy list. The packaged Stage 5C
`TrustedDerivedQtBridge` connects that backend to installed Qt code. Trusted sessions
use that one owner-thread bridge and one bounded coordinator for progressive
metadata, thumbnails, and previews; the competing legacy producers remain
disabled. The bridge module and Stage 5C source regressions participate in the
same exact wheel/sdist inventory and configured mypy checks.

CI builds the application wheel and sdist once on Python 3.12. Separate native
build jobs produce one `cp311-abi3` wheel each for Windows x64, macOS ARM64,
macOS Intel, and Linux x86_64. Linux uses cibuildwheel's `manylinux_2_28` image
and auditwheel repair rather than publishing an ordinary Ubuntu
`linux_x86_64` wheel. cibuildwheel also audits the stable ABI. The Linux build
produces the native sdist. Each platform has an independent build job and its
test and installation jobs wait only for that platform's native wheel and the
shared application artifacts. Linux analysis and the higher validation tiers can therefore
start even when a macOS runner is queued. The build and platform validation
steps live in reusable workflows called from the same revision as CI.
These jobs upload immutable artifacts; every consumer
downloads the application and matching native artifact from the same workflow
run, without choosing another run, branch, or release. For an application-only
release the native matrix instead downloads the exact pinned PyPI version for
each platform, verifies its JSON listing and downloaded SHA-256, and passes
those files through the same validation/upload/consumer pipeline. No native
wheel is rebuilt or republished on that path. The native sdist is still built
for explicit source-build validation, which may use a compiler in CI.

Pull requests and pushes to `main` follow the
[CI selection rules](testing.md#how-github-selects-the-checks). Routine runs
test the full suite on Windows with Python 3.14 and compatibility on Windows
with 3.12 and 3.13, ARM64 macOS with 3.14 and Intel macOS with 3.12.
Compiler-free ordinary and editable installation checks run on Windows and
ARM64 macOS with 3.14 and Intel macOS with 3.12. Every run includes Ruff and
the application build. Every run except one for documentation alone also
includes the native builds and mypy against the same run's Linux native wheel
and application artefact.

Routine source tests use the latest PyQt6 release except for Windows with
Python 3.12, which tests the minimum declared in `pyproject.toml`
(`PyQt6>=6.9.0`). Comprehensive validation includes the minimum compatibility suite and
the latest release on every supported Python version and platform.
CI selects Qt explicitly before installing the audited application
and native wheels, retains that constraint during dependency resolution, and
reports the installed binding, Qt library and SIP versions. A newer PyQt6
release is permitted without raising the application's runtime minimum.

Static analysis uses its separate validated PyQt6 6.11.0 pin because later
stubs have known typing defects. This analysis pin does not constrain runtime
jobs. Documentation screenshots retain their exact, independent pins in
`requirements/screenshots.txt` for reproducible capture; changing either set
of pins requires validating that environment separately.

Routine compatibility runs use `.github/pytest-compatibility-routine.txt`,
which includes the complete compatibility list and deselects five large-data
stress cases: the ten-run shape specification, two large interleaved-grid
prefix checks, the maximum row/cell reply, and the near-limit snapshot.
All other compatibility checks remain, including database protections,
concurrent writers, shutdown and real GUI integration. The complete Python
3.14 suite still runs these five cases on Windows on every PR that tests the
application, and on ARM64 macOS during comprehensive validation. Intermediate and
comprehensive validation use `.github/pytest-compatibility.txt` without exclusions
on every platform.

Both full and compatibility suites start expensive files first using the
committed timing profile and `--no-loadscope-reorder`, keeping each file on one
of two workers. Source-test jobs cache pip downloads, matching the installer
used by `validate_distribution.py`; the current run's application/native wheels
are still installed and audited explicitly. Compiler-free installation
acceptance continues to use fresh environments without package caches.

Windows source suites have explicit total execution budgets: fifteen minutes
for compatibility checks and twenty-five minutes for each full-suite partition.
Both retain two workers and a ninety-second individual-test timeout, with two
minutes reserved for process cleanup within each thirty-minute job. Mac jobs have
45 minutes, because half of the full suite can take 30 on a hosted runner. So do
compatibility jobs that also check installations, because the ordinary and editable
checks add a seven-minute deadline each on Windows. Verbose test output identifies
the active test if a suite reaches its total deadline.

Intermediate validation keeps the Linux coverage and package jobs. It runs the
complete Windows suite on Python 3.14 only, and one job on each type of Mac. The
ARM64 macOS job is advisory below comprehensive validation. The
[tier tables](testing.md#how-github-selects-the-checks) list each combination.

Comprehensive validation runs the complete Windows and ARM64 macOS suites on every
supported Python version (3.12–3.14), using four partitions on Windows and
two on ARM64 macOS. It runs compatibility checks on Intel macOS and Linux
and compiler-free installation checks on all four platforms for every Python
version (macOS checks run within the minimum-Qt compatibility jobs). It also includes the complete Linux coverage suite and package job.
The package job compares both sdists and wheels with the source inventory,
runs the extracted sdists' complete test suite across three disjoint whole-file
partitions, each in an isolated venv, and exercises the installed wheel pair in
another venv. Every package partition retains the artifact inventory checks and
installed-wheel smoke. Linux coverage also uses three whole-file partitions;
all must pass and publish their data before the combined coverage report can
pass. Installed-wheel coverage paths map back to the matching checkout for
reporting. Every partition retains two pytest workers. The committed timing
profile balances files using measured setup, call and teardown times; refresh
it with `scripts/update_ci_timings.py` and complete successful JUnit reports
from all partitions. Each platform reuses its same
stable-ABI wheel across Python versions. Free-threaded CPython and PyPy are not
part of the advertised support matrix.

Comprehensive validation is available through **Actions → CI → Run workflow** with
`full-validation` selected (the manual-run default). Clear that option for a routine
run, or also select `intermediate-validation` for an intermediate run.
Comprehensive validation of `main` runs [every night](testing.md#nightly-validation)
until the latest commit has passed. The tag release workflow
explicitly passes `full-validation: true`, and release tags always require
comprehensive validation, including ARM64 macOS, retaining every release gate for
that exact tagged revision.
All four tiers publish the same aggregate **Required checks** status,
which checks the jobs required by the selected mode.

The validator writes a real `if __name__ == "__main__"`-guarded smoke script
into a temporary directory outside the repository and runs it with isolated
Python. The retained direct Stage 3 exercise keeps a temporary WAL writer open
and uses `TrustedLiveReaderSupervisor` to read committed WAL-only data, has that
same persistent helper observe a later writer commit, checks that mutating SQL
is rejected, rejects a nine-column oversized live SQLite row with the distinct
result-limit error before it can cross IPC, and proves that the same helper
remains usable after clean rollback and both length-limit restorations. It also
injects uncertain per-statement limit restoration, proves that exact helper is
retired, and requires a later explicit query to use a fresh incarnation. The
smoke confirms writer checkpoint progress and verifies around each reader-only
phase that the main database, WAL, and rollback journal were not changed; SHM
coordination changes are allowed. Running a real guarded script makes the
package-level helper target and Windows `spawn` startup part of the test rather
than relying on source-tree imports or a `python -c` main module.

The same outside-repository script separately exercises the installed Stage 4
application adapter against a writer-held, current-schema QCoDeS-shaped WAL
fixture. It reads a basic run page and cheap metadata, observes a later commit
through the same broker-owned helper, keeps accepted source A alive until source
B has opened and read its basic page, then proves A retires while B remains
usable. It also permits writer checkpoint progress and audits protected
artifacts through the application boundary. The source test suite additionally
proves GUI publication ordering and atomic pending/active database switching.
This extends rather than replaces the direct supervisor smoke.

The installed-wheel Stage 5B smoke additionally uses the application broker and
actual coordinator against a writer-held current-schema QCoDeS WAL database. It
requires self-contained bounded prefix metadata/PNG publication before any
cheap/expensive detail enrichment and after an append, cache files only under a
selected application-cache directory disjoint from the database directory,
writer commit and checkpoint progress between short transactions, protected
main/WAL/journal artifacts unchanged during reader-only intervals, and no
coordinator worker or helper left after shutdown.

The installed-wheel Stage 5C smoke drives the packaged Qt bridge offscreen. It
checks cheap-baseline-first binding, queued GUI-owner polling, equivalent cache
hit/miss publication without duplicate cache writes, suppression of the legacy
detail and preview workers, preview decoding and size invalidation, and bounded
bridge/coordinator shutdown. It also reselects the active binding and verifies
that the same coordinator, two timers, and cached preview remain operational.
Source-tree acceptance additionally proves bounded decoded-preview ownership,
byte-based eviction, absence of hidden thumbnails for large lists, exact
preview-only cache replay, selected/visible/remaining progression, and stale
database/helper-generation rejection. A real writer-held QCoDeS WAL database
exercises append, completion, new-run reconciliation, helper restart, active
database switching and reselection, later writer commits, PASSIVE/TRUNCATE
checkpoints, cache separation, and protected-artifact audits. Release acceptance
requires the hosted Linux, ARM64 macOS, Intel macOS, and unprivileged Windows
checks to pass for the exact final revision under comprehensive validation.

The installed-wheel checks also invoke the installed shutdown launcher rather
than substituting a source-tree module. They exercise both the unchanged CLI
launcher and the actual public `qplot.run()` dedicated-launcher boundary. They
require a normal GUI child status of 17 to pass through unchanged even when a
foreign POSIX `waitpid(-1)` thread collects the API launcher, verify
non-destructive signal and protocol-EOF mappings, force a deadline while the GUI
holds the GIL, and run a real stuck `TrustedLiveReaderSupervisor` helper inside
the API boundary. They also deliver a first caller control-flow exception and a
second exception after the temporary SIGINT guard's real installation side
effect while that helper is stuck. A separate installed concurrency probe races
two requesters through worker lookup, creation, assignment, and start and
requires one worker, one start, one sending thread, and one exact cancellation
frame. The smoke then kills a disposable API caller after launcher `READY`.
Authenticated cancellation and caller-channel EOF must remove the launcher,
GUI, and helper while preserving the exact first caller exception and its
`SystemExit.code`. The acquisition
caller and its active writer must survive,
commit afterward, and retain its unrelated sentinel. Launcher completion
must mean that the GUI and its complete contained helper tree have disappeared;
printing that `app.exec()` returned is not process-termination evidence. The
same smoke keeps an external sentinel and WAL writer outside the group or Job
Object and proves they survive containment cleanup, continue making writer
progress, and leave the protected main database, WAL, and rollback journal
unchanged under the reader policy (with only exact SHM coordination changes
permitted). A separate delegation check calls the actual installed `qplot`
entry point.

The Windows test suites and installed-wheel smoke run under a disposable local
standard account because the trusted reader rejects the hosted runner's
elevated token; CI separately verifies that elevated context is refused.

The 32 MiB pre-yield result-row figure exercised by these checks is a logical
Python-object/payload accounting envelope for standard APSW conversion, not an
allocator-reserved-byte or process-RSS limit; the separate raw text/blob-payload
bound is 8 MiB.

Every artefact receives a `twine check` before upload. CI also checks the
application wheel and source archive with the same metadata validator used
during release staging. It compares parsed dependencies, including platform
markers, without evaluating them on the build host. The release workflow
calls CI before publishing to PyPI. Cross-platform acceptance applies
only after the Linux, ARM64 macOS, Intel macOS, and unprivileged Windows jobs
have all passed for the exact source revision. Workflow configuration alone is
not acceptance; hosted results for a newly changed revision remain pending
until all four exact-revision jobs finish successfully.
Local regression tests and workflow lint checks establish configuration
correctness; they do not establish hosted platform acceptance. Hosted results
for changes to this workflow must be reported separately, with the tested
revision and platform/Python jobs, after the workflow actually runs.

## Release automation

Before creating a tag, complete the separate
[documentation release preparation](documentation-releases.md): generate and
validate a new screenshot set, include all four images and their record in the
release PR, obtain visual review, and verify the final candidate's fingerprint
and approved image hashes. The manually triggered preparation workflow has
read-only repository access and does not change the publishing workflow below.

`.github/workflows/release.yml` runs on two tag forms, each requiring the exact
application version from `pyproject.toml`:

| Tag | Native handling | PyPI uploads |
| --- | --- | --- |
| `native-and-app/v<version>` | Build and validate a new native version at this revision | Native wheels first, then application wheel/sdist |
| `v1.7.2` | Fetch and validate the application's exact published native pin | Application wheel/sdist only |

The workflow calls the entire CI workflow at the tagged revision. Failure of
any build, static check, source-distribution suite, database-protection suite,
concurrent-writer test, installed smoke or compiler-free installation job
prevents staging and publishing. Both ordinary and editable acceptance run on
every platform/Python matrix entry, including standard-user Windows execution.

After success, `scripts/release.py stage` selects only the single application
wheel/sdist and exactly four repaired/stable-ABI native wheels. The validated
native sdist is excluded from the upload directory. A SHA-256 receipt binds
each upload set to the repository, tagged commit and workflow run; publishing
jobs recheck the exact file set and bytes. They download immutable artifacts
from that run and do no builds. OIDC permission exists only in the two separate
publishing jobs in this non-reusable workflow. The PyPA action uploads with
Trusted Publishing and produces attestations, with no stored upload token.

For a paired release, native publication must succeed first. The next job
checks PyPI's complete native file listing, rejects sdists/yanked files, and
redownloads **every platform wheel**, comparing bytes with the validated
hashes. A fresh Linux compiler-blocked environment then installs the application
with the actual published native wheel resolved by pip from PyPI's simple
index (binary-only, uncached, pinned version and hash checked), starts qPlot and exercises trusted
live reading and the retained safety/writer smokes outside the checkout.
Only success unlocks application publication; a final job verifies the
published application files against the validated hashes. Application-only
releases pass the same native verification gate without a native upload.

After application publication and byte verification, `public-installations`
runs on all four platforms and every advertised CPython version (3.12–3.14).
Each entry creates two fresh environments outside the original checkout.
The ordinary path runs `python -m pip install --only-binary=:all:
qplotter==1.7.2` against the public PyPI index with all runtime dependencies.
The editable path fetches the exact tested commit into a fresh checkout and
installs `.[dev]` with `qplotter-native==1.0.2` resolved from public PyPI.
Neither path installs a local release wheel; the validated artifacts are only
comparison receipts for the pip report and installed-file hashes. All runtime
and development dependencies must resolve to public wheels. Both paths disable
caches, reject compiler invocation, check version reporting and console commands,
start the real qPlot GUI, and exercise trusted live reading and database/writer
protections. Editable acceptance additionally observes a Python edit without
reinstalling and checks that the native binary's bytes, identity and timestamp
remain unchanged. Windows uses the standard-user wrapper for both paths.
Publication is irreversible; failures in these post-publication checks must
be reported. Changes to published package contents require a new release.
A defect confined to the validation tools can instead be corrected and the
existing release rechecked as described below; the failed original run remains
part of the release record.

### One-time account configuration

Verify the settings in the release owner's accounts before tagging.
See the [official publishing guide](https://packaging.python.org/en/latest/guides/publishing-package-distribution-releases-using-github-actions-ci-cd-workflows/).

1. Check the active trusted publisher in each PyPI project's **Publishing**
   settings. Sign in with the release owner's verified account and 2FA.
   Both entries must match the repository, workflow and environment below.

   | Field | Native publisher | Application publisher |
   | --- | --- | --- |
   | PyPI project name | `qplotter-native` | `qplotter` |
   | GitHub owner | `lairdgrouplancaster` | `lairdgrouplancaster` |
   | Repository | `QCoDeS-Plotter` | `QCoDeS-Plotter` |
   | Workflow filename | `release.yml` | `release.yml` |
   | Environment | `pypi-native` | `pypi-application` |

   Use the workflow filename alone. Resolve any discrepancy in project
   ownership or publisher configuration before proceeding.

2. In [repository environments](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/settings/environments),
   check `pypi-native` and `pypi-application`. Each needs a release maintainer
   as a **required reviewer**. Restrict deployment using selected **tag**
   rules. Allow `native-and-app/v*` for the native package and both
   `native-and-app/v*` and `v*` for the application. Do not add branch rules.
   Restrict admin bypass; prevent self-review if a second maintainer will
   approve. No environment or repository PyPI token secrets are needed.

3. Protect `main` with the existing `Required checks` CI status. Restrict tag
   creation/update/deletion for `v*` and `native-and-app/v*` to release
   maintainers using repository rulesets. Merge/review this workflow and the
   release version before tagging; never move a published tag. If migrating
   from token publishing, revoke/remove the old upload tokens/secrets.

### Application 1.7.2 release commands

This is an application-only release. The native source is unchanged from
`native-and-app/v1.7.1`. Keep the published `qplotter-native==1.0.2` and
`apsw==3.53.4.0` pins. Check that PyPI has all four compatible native wheels
and that none has been withdrawn. Confirm that the application version and
tag are unused.

Complete the [release checklist](#release-checklist) through the pre-tag
checks, including account setup and the review of this cycle's screenshots.
After merging the preparation PR, require comprehensive CI on the exact
commit to be tagged. Use the configured Git remote and credentials.
On a clean checkout of that commit, compare the output of `git rev-parse HEAD`
with the successful run. Replace `RUN_ID/ATTEMPT` with the reviewed
[generation ID](documentation-releases.md#local-generation-and-pre-tag-verification).

```console
git rev-parse HEAD
python scripts/validate_distribution.py --check-clean
python scripts/screenshot_support.py verify-release --require-clean --generation-id RUN_ID/ATTEMPT
```

Use the activated project environment. On macOS set
`MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache` for commands that may
import Matplotlib. If the source changes, reassess the checks and the
screenshot fingerprint before proceeding.

Only after explicit release approval, replace `APPROVED_SHA` with the full
commit ID above. Pushing the annotated tag starts the publication workflow.

```console
git tag -a v1.7.2 APPROVED_SHA -m "qPlot 1.7.2"
git push origin refs/tags/v1.7.2
```

The workflow validates the application against the published native
wheels. Check the tag's CI and native verification before approving
`pypi-application`. There is no native upload or native approval for 1.7.2.
Wait for public installation checks to pass before preparing the GitHub
Release from the existing tag.

### Future native changes

When native code or SQLite compatibility changes, update the native
version and all corresponding application, validator and reader pins.
Use a new `native-and-app/v<application-version>` tag for a paired release.
After CI passes, approve `pypi-native` first. Verify all four published
wheels before approving `pypi-application`.

Uploads deliberately do not use `skip-existing`. If a job fails after native
publication, rerun the failed jobs in GitHub Actions; successful upload jobs
must not be rerun. Do not delete/reuse a PyPI version or tag. If a native upload
was only partial, stop and resolve that incomplete release before proceeding;
the application remains blocked. Once the complete native release is verified,
an application-only tag for the still-unpublished application version can also
recover a failed paired release after a new validation run.

### Recheck an existing published release

If post-publication acceptance fails because of a validation-tool defect,
fix and review the tools, then merge them to `main`. Do not move the release
tag or rerun a successful publication job. In GitHub Actions, select
**Revalidate published qPlot release**, then **Run workflow**, using branch
`main`. Supply the original release tag and publication workflow run ID.
For the 1.6.0 resource-inventory correction these are `v1.6.0` and
`38429734516`.

This manual workflow uses the corrected tools from `main`, but checks out
the original release source separately. It checks the native package version
pinned by that original source while retaining the tools' supported APSW/SQLite
ABI checks. It downloads the `qplot-release` artifact from the original
publication run, verifies its tag, commit, run ID,
and hashes, and checks the published PyPI bytes against those receipts. The
artifact must still be available; a missing/expired receipt is a failed gate,
not permission to substitute a new build. The receipts are comparison inputs;
ordinary and editable dependencies are still installed from public PyPI.
All four platforms and CPython 3.12–3.14 run both installation paths, including
GUI startup and the trusted live reader/database-protection smokes. Windows
runs unprivileged. The workflow has only read permissions and no publishing
jobs or deployment approvals.

Wait for all 12 matrix jobs (four platforms × three Python versions) to pass
before reporting corrected acceptance. Each job exercises both wheel and editable
installation, for 24 installation exercises in total.
Link both the original publication run and the new validation run in the
release notes. If any failure requires an application or native package change,
use a new package version and the normal release workflow.

### Local and hosted results

A local build checks the platform and Python version used for that build.
The tagged workflow must validate the complete matrix and verify the files
on PyPI. Record the revision and successful jobs for each release. For
example, the [v1.6.3 workflow](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/actions/runs/40855248338)
failed before publication, so its source tag cannot be used as evidence of
a PyPI release.

The [paired 1.7.0 run](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/actions/runs/52168426530)
stopped before publication because the build changed the quotation marks in
a Windows dependency marker. The tag stays in place. The subsequent paired
release used `native-and-app/v1.7.1`. All four native 1.0.2 wheels are
published on PyPI and are reused for the 1.7.2 application.

## Release checklist

Complete these steps for both application-only and paired releases.

1. Update the version in `pyproject.toml`. For prereleases, use the PEP 440
   package form, such as `1.6.0b3`, with a matching Git tag prefixed by `v`,
   such as `v1.6.0b3` for an application-only release or
   `native-and-app/v1.6.0b3` for a paired release.
2. Move relevant entries from `CHANGELOG.md`'s Unreleased section into the new
   release section.
3. Run `python -m ruff check .`.
4. Run the [typing inventory and mypy](testing.md#static-analysis) in the
   analysis environment. Run `python scripts/check_architecture_ratchet.py
   --base-commit BASE_SHA` against the base of the change.
5. Run `python -m pytest` or the [two-pass suite](testing.md) on a quiet
   machine. Run timing tests serially.
6. Run `python scripts/validate_distribution.py --check-clean`.
7. Run `python -m build native --outdir dist` and `python -m build`.
8. Run `python scripts/validate_distribution.py dist`. Install the metadata
   checker dependency with `python -m pip install -r requirements/release.txt`
   and run `python scripts/release.py check-application dist`.
9. Run `python -m twine check dist/*`.
10. Confirm the validator ran the extracted sdist tests, the installed direct
    trusted-WAL-helper smoke, the Stage 4 application-adapter smoke, and the
    installed Stage 5B live-WAL backend and Stage 5C Qt-bridge smokes.
11. Confirm unprivileged Windows x64, ARM64 macOS, Intel macOS, and Linux
    installed-wheel jobs passed on Python 3.12–3.14 for the exact source, and
    use the repaired manylinux artifact for Linux publication.
12. Start `python -m qplot`, inspect it and close it normally.
13. Confirm README install and compatibility notes still match the release.
14. Confirm the trusted publishers, environment settings and tag protection.
    Require comprehensive validation on the exact final commit. With
    approval, push the appropriate tag to start the publication workflow.
15. Wait for the release workflow on that tag to succeed, including final PyPI
    verification and all `public-installations` jobs. Confirm the published
    application version matches the tag.
16. With approval, publish a GitHub Release using the **existing tag**. Check
    that it points to the validated commit. Use the connected GitHub app for
    release and pull request operations. Never use `gh`.
    If it cannot publish releases, ask the maintainer for direction. If a
    release already exists for the tag, verify it before taking further action.
    Use `qPlot <version>` as the title and copy only that version’s approved
    notes from the tagged `CHANGELOG.md`. Select **Latest** for the new stable
    version or **Pre-release** for a prerelease.
17. Check the public [Releases page](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/releases)
    for the correct tag, title, notes and label. For a new stable release,
    verify that [Latest](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/releases/latest)
    opens that version. Record the release URL before declaring the release
    complete. If the GitHub entry is missing or incorrect, report the remaining
    work and resume at step 16. Keep the published packages and tag unchanged.

Before step 14, require a successful **Prepare release documentation** run for
this cycle and **Documentation and image checks** on the release PR. Review
all four screenshots visually, merge all five generated files with the intended
release inputs, and run `scripts/screenshot_support.py verify-release
--require-clean --generation-id RUN_ID/ATTEMPT` on that exact final candidate.
See [documentation releases](documentation-releases.md) for bootstrap and
freshness rules. No tag may precede inclusion of the reviewed files.

## Future Options

Standalone desktop installers may help non-Python users, but they should be
treated as a separate distribution target. The installer needs explicit testing
for QCoDeS database access, Qt platform plugins, themes, configuration files,
and the `qplot-cfg` helper.
