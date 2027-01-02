# Contributing

You can help qPlot without writing any code. Clear problem reports and
corrections to these pages are both useful.

## Report a problem

Follow the steps in
[Report a problem](troubleshooting.md#report-a-problem). A good report says:

- what you did, step by step;
- what you expected, and what happened instead;
- your qPlot version and operating system. **Help → About qPlot → Technical
  details** has both.

It helps a great deal if someone else can make the problem happen. Try it with a
[generated test database](test-data.md) first. If it happens there too, say which
template you used and which run.

!!! warning
    Issues on GitHub are public. Do not attach a database, log or screenshot that
    contains unpublished measurements or private file paths.

If you see the problem only in your own data, describe the run instead: which
parameters were swept, how many points there were, and whether the measurement
was still running.

## Suggest a feature

Open an [issue](https://github.com/lairdgrouplancaster/QCoDeS-Plotter/issues) and
describe what you are trying to do with your data, not only the button you would
like.

qPlot is developed at Lancaster University and is changing quickly. If you are
outside Lancaster, please open an issue before you write a large change, so that
it does not clash with work already under way.

qPlot is a viewer for current QCoDeS databases. Changes that write to a
measurement database will not be accepted.

## Correct the documentation

For a small correction, select **Edit on GitHub** at the top of the page. GitHub
guides you through proposing the change, and you do not need to install anything.

For larger changes, get a copy of the code as described below, then preview the
site while you edit:

```console
python -m pip install -r requirements/docs.txt
python -m mkdocs serve
```

Open the address it prints. A few things to know:

- Write in British English, for someone who uses qPlot but does not develop it.
- Check what you write against the program.
- Keep pages directly in `docs/`, not in subfolders, and add new ones to
  `mkdocs.yml`.
- Do not replace the four screenshots by hand. They are
  [generated for each release](demo-data.md#screenshots).

## Change the code

### 1. Get the code

Fork the
[repository](https://github.com/lairdgrouplancaster/QCoDeS-Plotter) on GitHub,
then:

```console
git clone https://github.com/YOUR-USERNAME/QCoDeS-Plotter.git
cd QCoDeS-Plotter
git remote add upstream https://github.com/lairdgrouplancaster/QCoDeS-Plotter.git
git switch -c my-change
```

If you have write access to the repository, you can clone it directly and make a
branch there instead.

### 2. Set up Python

You need Python 3.12, 3.13 or 3.14. The commands below use 3.12, so change the
number if you have another.

On Windows, in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

On macOS:

```bash
python3.12 -m venv .venv-mac
source .venv-mac/bin/activate
export MPLCONFIGDIR=/private/tmp/qplot-matplotlib-cache
python -m pip install --upgrade pip
```

On Linux, use the macOS commands with a folder called `.venv-linux`, and leave out
the `export` line. The tests run there, but the desktop program is not supported.

Then install qPlot and the development tools:

```console
python -m pip install --only-binary=:all: -e ".[dev]"
```

Changes to the Python code take effect the next time you start qPlot, with
`python -m qplot`.

**If pip cannot find `qplotter-native`**, check your
[platform and interpreter](distribution.md#supported-platforms) and access
to PyPI. The reader used by qPlot 1.7.2 is already on PyPI. If you are
working on a branch that requires an unpublished reader and have
[a C compiler](distribution.md#native-development), build it first and then
repeat the installation.

```console
python -m pip install --only-binary apsw ./native
```

For an unpublished reader you can also
[use a package built by GitHub](distribution.md#using-an-unpublished-native-package).

### 3. Make the change

- **Never write to a measurement database.** This includes tests and scripts. Use
  generated data, and see
  [How qPlot protects your data](data-safety.md) for what qPlot promises.
- **Find where a rule already lives** before adding to it. The
  [architecture guide](architecture.md) says which module is responsible for
  what. [Agents.md](../Agents.md) is written for coding assistants, but its rules
  on databases, architecture and testing apply to everyone.
- **Add a test** that fails without your change. The
  [testing guide](testing.md#finding-the-relevant-tests) shows where it belongs.
- **Update the documentation** if you change what users see, and add a line to
  the Unreleased section of `CHANGELOG.md`. New settings have
  [their own checklist](configuration.md#adding-config-keys).
- **Keep to one subject.** Put unrelated tidying in a separate pull request.

### 4. Check it

Run these before you commit:

```console
python -m ruff check .
python scripts/check_architecture_ratchet.py
python -m pytest tests/configuration
```

Replace `tests/configuration` with the tests for the part you changed. To run
everything, use two commands:

```console
python -m pytest -n auto -m "not timing"
python -m pytest -m timing
```

Use an ordinary terminal, not one running as administrator, because the database
reader refuses administrator rights.

If you changed anything visible, start qPlot with `python -m qplot`, try it, and
close it normally.

There is also a type check, which
[needs its own environment](testing.md#static-analysis). GitHub runs it for you,
so you can leave it out unless it reports a problem.

### 5. Open a pull request

Push your branch and open a pull request against `main`. Say what changes for the
user, why, and how you tested it. Include a screenshot if it looks different, but
use generated data.

GitHub then runs the checks on Windows, macOS and Linux. If you only changed
documentation, it skips the application tests. **Required checks** must pass before
the change can be merged. The Apple silicon check is usually advisory, so you need
not wait for it. If this is your first contribution, a maintainer may have
to start them.

## Find out more

| To learn about | Read |
| --- | --- |
| How the code is organised | [Architecture](architecture.md) |
| Tests, type checks and what GitHub runs | [Testing](testing.md) |
| Test databases, screenshots and helper scripts | [Demo data and screenshots](demo-data.md) and [scripts](../scripts/README.md) |
| The database reader | [Trusted live reader](trusted-live-reader.md) |
| The compiled package, packaging and releases | [Distribution and releases](distribution.md) |
