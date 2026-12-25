# Contributing

Thank you for helping with qPlot. The full guide is at
[qplot.readthedocs.io](https://qplot.readthedocs.io/en/latest/contributing/), and
its source is [docs/contributing.md](docs/contributing.md).

- **Reporting a problem:** give the steps, what you expected, what happened and
  your qPlot version. Issues are public, so do not attach unpublished
  measurements. A generated test database is the best way to show a problem.
- **Suggesting a feature:** open an issue. qPlot is changing quickly, so if you are
  outside Lancaster University, please do this before you write a large change.
- **Correcting the documentation:** use **Edit on GitHub** at the top of any page
  of the [documentation](https://qplot.readthedocs.io/).
- **Changing the code:** never write to a measurement database, add a test, and
  run these before you open a pull request against `main`:

  ```console
  python -m ruff check .
  python scripts/check_architecture_ratchet.py
  python -m pytest
  ```

[Setting up](docs/contributing.md#2-set-up-python) explains how to install the
development tools.
