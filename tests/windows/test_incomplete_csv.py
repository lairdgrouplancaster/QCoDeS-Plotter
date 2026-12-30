"""Replacement snapshots carry their source warning into plots and exports."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QFileDialog, QLabel

from qplot.datahandling.file_identity import database_instance
from qplot.datahandling.readonly import quarantine_wal_for_replaced_database
from qplot.windows._export_tasks import export_task_manager
from tests.support.windows.plot3d import main as main
from tests.support.windows.plot_integration import (
    assert_database_artifacts_unchanged_except_trusted_shm,
    build_line_database,
    csv_rows,
    export_real_plot_csv,
    trusted_database_artifact_state,
    wait_for,
)


@pytest.mark.parametrize("replacement", [True, False])
@pytest.mark.parametrize("route", ["plot", "plot CSV", "raw CSV"])
def test_replacement_snapshot_warning(main, tmp_path, monkeypatch, replacement, route):
    window, errors = main
    source = tmp_path / "writer.db"
    path = tmp_path / "view.db"
    _, guid, table = build_line_database(source, 4, journal_mode="WAL")
    with closing(sqlite3.connect(source)) as writer:
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        writer.execute(f'INSERT INTO "{table}" (gate, signal) VALUES (4, 14)')
        writer.commit()
        path.write_bytes(source.read_bytes())
        Path(f"{path}-wal").write_bytes(Path(f"{source}-wal").read_bytes())
    if replacement:
        assert quarantine_wal_for_replaced_database(path, previous=database_instance(source))
    before = trusted_database_artifact_state(path)
    assert window.load_file(str(path), force=True, replacement=replacement)
    wait_for(lambda: window.run_selection.guid == guid)
    window.spinBox.setValue(0)
    window.show_status("Loading run details...", 0)
    labels = [label.text() for label in window.centralWidget().findChildren(QLabel) if label.isVisibleTo(window)]
    assert any("incomplete" in text and "WAL" in text for text in labels) is replacement
    expected = [10, 11, 12, 13] if replacement else [10, 11, 12, 13, 14]
    target = tmp_path / "readings.csv"
    manager = export_task_manager(window)
    if route == "raw CSV":
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
        window.exportRunCsv()
    else:
        window.openPlot(guid=guid, show=True)
        wait_for(lambda: window.windows and window.windows[0].display_synchronized)
        plot, = window.windows
        assert list(plot.line.getOriginalDataset()[1]) == expected
        if route == "plot":
            plot.show_status("Another action", 0)
            labels = [label.text() for label in plot.findChildren(QLabel) if label.isVisible()]
            assert any("incomplete" in text and "WAL" in text for text in labels) is replacement
        else:
            assert export_real_plot_csv(monkeypatch, plot, target)
    if route != "plot":
        wait_for(lambda: manager.history and manager.history[-1].done)
        task, = manager.history
        assert task.error is None
        column = 0 if route == "raw CSV" else 1
        assert [float(row[column]) for row in csv_rows(target)[1:]] == expected
        assert ("incomplete" in manager.summary.text()) is replacement
        assert ("incomplete" in task.row.text(1)) is replacement
        assert task.result.may_be_incomplete is replacement
    assert not errors
    assert_database_artifacts_unchanged_except_trusted_shm(path, before)
    window.closeAll()
    window.close_database(status=False)
    assert not any("incomplete" in label.text() for label in window.centralWidget().findChildren(QLabel)
                   if label.isVisibleTo(window))


def test_refresh_warns_when_a_previously_complete_plot_excludes_wal(main, tmp_path, monkeypatch):
    window, errors = main
    path = tmp_path / "writer.db"
    other = tmp_path / "other.db"
    _, guid, table = build_line_database(path, 4, journal_mode="WAL")
    build_line_database(other, 6, journal_mode="WAL")
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        # An empty regular journal selects a protected snapshot from the start.
        Path(f"{path}-journal").touch(exist_ok=False)
        assert window.load_file(str(path))
        wait_for(lambda: window.run_selection.guid == guid)
        assert not window.trusted_live
        window.openPlot(guid=guid, show=True)
        wait_for(lambda: window.windows and window.windows[0].display_synchronized)
        plot, = window.windows
        assert not plot.source_may_be_incomplete
        initial = database_instance(path)
        writer.execute(f'INSERT INTO "{table}" (gate, signal) VALUES (4, 14)')
        writer.commit()
        assert writer.execute(f'SELECT count(*) FROM "{table}"').fetchone() == (5,)
        assert initial.sidecar_identities == database_instance(path).sidecar_identities
        before = trusted_database_artifact_state(path)
        assert quarantine_wal_for_replaced_database(path, previous=database_instance(other))
        previous = plot.worker
        plot.refresh_plot_data()
        wait_for(lambda: plot.worker is not previous and plot.display_synchronized and not plot.worker.running)
        assert list(plot.line.getOriginalDataset()[1]) == [10, 11, 12, 13]
        target = tmp_path / "late.csv"
        assert export_real_plot_csv(monkeypatch, plot, target)
        manager = export_task_manager(window)
        wait_for(lambda: manager.history and manager.history[-1].done)
        assert [float(row[1]) for row in csv_rows(target)[1:]] == [10, 11, 12, 13]
        assert manager.history[-1].result.may_be_incomplete
        assert any("incomplete" in label.text() for label in plot.findChildren(QLabel) if label.isVisible())
        assert not errors
        assert_database_artifacts_unchanged_except_trusted_shm(path, before)
