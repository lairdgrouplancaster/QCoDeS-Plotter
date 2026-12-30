"""A failed GUI identity check must retain what it actually observed."""

from dataclasses import replace
from pathlib import Path

import pytest

from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.readonly import replacement_wal_is_quarantined
from qplot.windows import _database_actions, _dataset_handle
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import build_line_database, wait_for


@pytest.mark.parametrize("route", ["main", "plot"])
@pytest.mark.parametrize("replacement", [True, False])
def test_one_failed_identity_check_survives_a_retry(main, tmp_path, monkeypatch, route, replacement):
    window, errors = main
    path = tmp_path / "selected.db"
    other = tmp_path / "other.db"
    _, guid, _ = build_line_database(path, 4)
    build_line_database(other, 5)
    assert window.load_file(str(path))
    wait_for(lambda: window.run_selection.guid == guid)
    if route == "plot":
        window.openPlot(guid=guid, show=True)
        wait_for(lambda: window.windows and window.windows[0].display_synchronized)
        plot, = window.windows

    selected = database_instance(path)
    different = database_instance(other).identity
    assert selected.identity and different and selected.identity != different
    assert not replacement_wal_is_quarantined(path)
    seen = []

    def observe(source):
        # Model one completed stat. The live reader may hold the selected
        # file open on Windows, so use the other fixture's measured identity.
        if Path(source) == path and not seen:
            seen.append(source)
            return replace(selected, identity=different if replacement else None)
        return database_instance(source)

    with monkeypatch.context() as race:
        if route == "main":
            race.setattr(_database_actions, "database_instance", observe)
            assert window.reload_if_database_instance_changed(str(path))
        else:
            race.setattr(_dataset_handle, "database_instance", observe)
            assert not plot.can_refresh_source()
    assert seen and database_instance(path) == selected
    assert replacement_wal_is_quarantined(path) is replacement
    assert not errors
