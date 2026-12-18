"""Invalid settings recover to current defaults while preserving the original."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import ANY, patch

import pytest

from qplot.configuration.config import config


@pytest.mark.parametrize("occupied_names", [
    ["config.invalid.json"],
    ["config.invalid.json", "config.invalid.1.json"],
])
def test_invalid_config_recovery_skips_dangling_backup_links(tmp_path, occupied_names):
    settings = tmp_path / "config.json"
    original = b"invalid JSON settings"
    settings.write_bytes(original)
    for name in occupied_names:
        try:
            (tmp_path / name).symlink_to(tmp_path / "absent-target")
        except OSError:
            pytest.skip("Symbolic links unavailable")

    # A subprocess deadline turns the original infinite retry into a bounded
    # failure without leaving a busy recovery thread in the test process.
    result = subprocess.run(
        [sys.executable, "-c", """
import sys
from qplot.configuration.config import config
from qplot.diagnostics import configure_logging
config.default_path = sys.argv[1]
config.default_file = sys.argv[2]
configure_logging(sys.argv[3], force=True)
recovered = config()
recovered.validate(recovered.config)
print(recovered.invalid_config_backup_file)
""", str(tmp_path), str(settings), str(tmp_path / "diagnostics.log")],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    backup = Path(result.stdout.strip())
    assert backup.name == f"config.invalid.{len(occupied_names)}.json"
    assert backup.read_bytes() == original
    assert settings.read_bytes() != original
    for name in occupied_names:
        assert (tmp_path / name).is_symlink()
    assert not (tmp_path / "absent-target").exists()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO required")
@pytest.mark.parametrize("symlink", [False, True])
def test_config_fifo_uses_defaults_without_blocking_or_modifying_source(tmp_path, symlink):
    settings_directory = tmp_path / "settings"
    settings_directory.mkdir()
    settings = settings_directory / "config.json"
    fifo = settings_directory / "pipe" if symlink else settings
    os.mkfifo(fifo)
    if symlink:
        settings.symlink_to(fifo)
    def artifact_state():
        # Resolving a symlink may update its access time on Linux. Identity,
        # permissions, contents and modification/change times must stay intact.
        fields = ("st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid",
                  "st_size", "st_mtime_ns", "st_ctime_ns")
        return {entry.name: tuple(getattr(entry.lstat(), field) for field in fields)
                for entry in settings_directory.iterdir()}

    before = artifact_state()

    result = subprocess.run(
        [sys.executable, "-c", """
import sys
from qplot.configuration.config import config
from qplot.diagnostics import configure_logging
config.default_path = sys.argv[1]
config.default_file = sys.argv[2]
configure_logging(sys.argv[3], force=True)
recovered = config()
recovered.validate(recovered.config)
assert recovered.config == recovered.build_default_config()
assert "Could not read configuration" in recovered.startup_warning
""", str(settings_directory), str(settings), str(tmp_path / "diagnostics.log")],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert artifact_state() == before
    assert fifo.is_fifo()
    assert settings.is_symlink() == symlink
    if symlink:
        assert os.readlink(settings) == str(fifo)


@pytest.fixture(params=[
    "missing-section", "missing-plot-settings", "missing-heatmap-limits",
    "missing-preview-size", "missing-csv-format", "unknown-setting", "retired-heatmap-side",
])
def incompatible_settings(tmp_path, monkeypatch, request):
    """Exercise current-schema rejection without maintaining old settings schemas."""
    monkeypatch.setattr(config, "default_path", str(tmp_path))
    monkeypatch.setattr(config, "default_file", str(tmp_path / "config.json"))
    cfg = config()
    defaults = cfg.build_default_config()
    stored = cfg.config
    stored["user_preference"].update({
        "theme": "dark", "bar_colour": "CET-L1", "default_refresh_rate": 4.0,
    })
    stored["file"]["default_load_path"] = "/custom/qcodes/path"
    match request.param:
        case "missing-section":
            del stored["updates"]
        case "missing-plot-settings":
            for key in ("colorbar_width", "axis_tick_width", "axis_major_tick_count"):
                del stored["user_preference"][key]
            stored["user_preference"]["axis_tick_density"] = 0.1
        case "missing-heatmap-limits":
            del stored["runtime_settings"]["max_heatmap_grid_cells"]
        case "missing-preview-size":
            del stored["GUI"]["preview_size"]
        case "missing-csv-format":
            del stored["user_preference"]["csv_filename_format"]
        case "unknown-setting":
            stored["file"]["last_file_path"] = "/old/database.db"
        case "retired-heatmap-side":
            # Settings saved before the per-axis limit was removed are reset once.
            stored["runtime_settings"]["max_heatmap_grid_side"] = 800
        case _:
            raise AssertionError(request.param)
    path = Path(cfg.default_file)
    original = json.dumps(stored).encode("utf-8")
    path.write_bytes(original)
    return path, original, defaults


def test_incompatible_settings_are_backed_up_and_reset_to_current_defaults(incompatible_settings):
    path, original, defaults = incompatible_settings

    recovered = config()

    assert recovered.config == defaults
    recovered.validate(recovered.config)
    assert recovered.startup_warning == (
        "Invalid configuration was reset to defaults; the original settings were backed up."
    )
    assert Path(recovered.invalid_config_backup_file) == path.with_name("config.invalid.json")
    assert Path(recovered.invalid_config_backup_file).read_bytes() == original
    assert json.loads(path.read_text(encoding="utf-8")) == defaults
    assert config().config == defaults
    assert not list(path.parent.glob(".config.json.*.tmp"))


def test_failed_recovery_retains_defaults_in_memory_and_original_on_disk(incompatible_settings):
    path, original, defaults = incompatible_settings
    with (
        patch.object(config, "save_config", side_effect=PermissionError("simulated recovery failure")) as save,
        patch("qplot.configuration.config.log_exception") as logged,
    ):
        recovered = config()

    assert recovered.config == defaults
    recovered.validate(recovered.config)
    assert recovered.startup_warning
    assert Path(recovered.invalid_config_backup_file).read_bytes() == original
    assert path.read_bytes() == original
    save.assert_called_once()
    logged.assert_any_call(
        f"Could not replace invalid configuration at {path}", ANY, "qplot.configuration.config",
    )
    assert not list(path.parent.glob(".config.json.*.tmp"))


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    settings = tmp_path / "config.json"
    monkeypatch.setattr(config, "default_path", str(tmp_path))
    monkeypatch.setattr(config, "default_file", str(settings))
    return settings


def test_unreadable_settings_survive_later_saves_until_restart(settings_path):
    config().update_many({"user_preference.theme": "dark", "updates.check_on_launch": False})
    original = settings_path.read_bytes()
    real_open = open

    def fail_settings_read(filename, *args, **kwargs):
        if filename == str(settings_path):
            raise PermissionError("Temporary read failure")
        return real_open(filename, *args, **kwargs)

    with patch("builtins.open", fail_settings_read):
        session = config()
    assert "restart qPlot" in session.startup_warning
    for save in (
        lambda: session.save_config(settings_path),
        lambda: session.update("file.recent_file_paths", ["new.db"]),
        session.reset_to_defaults,
    ):
        with pytest.raises(PermissionError, match="restart qPlot"):
            save()
        assert session.config == session.build_default_config()
        assert settings_path.read_bytes() == original
    assert not list(settings_path.parent.glob("config.invalid*"))

    restarted = config()
    restarted.update("user_preference.font_size", 13)
    saved = config()
    assert saved.get("user_preference.font_size") == 13
    assert saved.get("user_preference.theme") == "dark"
    assert not saved.get("updates.check_on_launch")


def test_failed_backup_must_succeed_before_another_save(settings_path):
    original = b'{"user_preference": '
    settings_path.write_bytes(original)
    with patch("qplot.configuration.config.copyfileobj", side_effect=OSError("Disk full")):
        session = config()
        for save in (lambda: session.save_config(settings_path), session.reset_to_defaults):
            with pytest.raises(OSError, match="Disk full"):
                save()
            assert settings_path.read_bytes() == original
            assert not list(settings_path.parent.glob("config.invalid*"))

    session.update("user_preference.theme", "dark")
    session.update("user_preference.font_size", 13)
    backup = settings_path.with_name("config.invalid.json")
    assert list(settings_path.parent.glob("config.invalid*")) == [backup]
    assert backup.read_bytes() == original
    assert config().get("user_preference.theme") == "dark"
    assert config().get("user_preference.font_size") == 13


def test_failed_backup_retry_preserves_newer_settings(settings_path):
    config().update("user_preference.theme", "dark")
    newer = settings_path.read_bytes()
    settings_path.write_bytes(b'invalid')
    with patch.object(config, "backup_invalid_config", side_effect=OSError("Disk full")):
        session = config()
    settings_path.write_bytes(newer)

    with pytest.raises(OSError, match="changed"):
        session.update("GUI.preview_size", 350)
    assert settings_path.read_bytes() == newer
    assert session.get("GUI.preview_size") == 200
    assert not list(settings_path.parent.glob("config.invalid*"))


@pytest.mark.parametrize("original", [b"[", b"{}"], ids=["invalid-json", "invalid-schema"])
def test_recovery_preserves_settings_saved_after_the_invalid_read(settings_path, original):
    settings_path.write_bytes(original)

    class PausedStartup(config):
        def load_config(self, path):
            try:
                return super().load_config(path)
            finally:
                # Another session finishes recovery and saves preferences
                # after our file closes, before our startup handles the error.
                if path == self.default_file:
                    config().update("user_preference.theme", "dark")

    session = PausedStartup()
    assert session.startup_warning
    assert config().get("user_preference.theme") == "dark"
    with pytest.raises(OSError, match="changed"):
        session.update("file.recent_file_paths", ["new.db"])
    assert config().get("user_preference.theme") == "dark"
    backups = list(settings_path.parent.glob("config.invalid*"))
    assert [backup.read_bytes() for backup in backups] == [original]


def test_backup_source_open_failure_closes_and_removes_empty_backup(settings_path):
    original = b'invalid'
    settings_path.write_bytes(original)
    real_open = open
    real_os_open = os.open
    backup = settings_path.with_name("config.invalid.json")
    descriptors = []

    def capture_descriptor(filename, *args, **kwargs):
        descriptor = real_os_open(filename, *args, **kwargs)
        if filename == str(backup):
            descriptors.append(descriptor)
        return descriptor

    def fail_source_read(filename, *args, **kwargs):
        if filename == str(settings_path) and descriptors:
            raise PermissionError("Failed to reopen settings for backup")
        return real_open(filename, *args, **kwargs)

    with patch("os.open", capture_descriptor), patch("builtins.open", fail_source_read):
        session = config()
    assert session.startup_warning
    assert settings_path.read_bytes() == original
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        os.fstat(descriptors[0])
    assert not backup.exists()
    session.reset_to_defaults()
    assert backup.read_bytes() == original
