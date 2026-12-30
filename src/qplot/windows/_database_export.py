"""User-requested standalone database copies."""

import os

from PyQt6 import QtWidgets as qtw

from qplot.datahandling.database_export import export_database_copy, require_source
from qplot.datahandling.file_identity import database_instances_differ
from qplot.datahandling.trusted_live_service import TRUSTED_LIVE_MODE

from ._export_paths import (
    UnsafeExportDestinationError,
    normalize_export_path,
    prepare_export_destination,
)
from ._export_tasks import start_export_task
from ._small_dialogs import confirm_action


def _choose_database_destination(window, title, suggested):
    while True:
        filename, _filter = qtw.QFileDialog.getSaveFileName(
            window, f"{title} — choose a new filename", suggested,
            "QCoDeS databases (*.db)", options=qtw.QFileDialog.Option.DontConfirmOverwrite,
        )
        if not filename:
            return None
        suggested = normalize_export_path(filename, ".db")
        try:
            return prepare_export_destination(window, suggested, standalone_database=True)
        except (ValueError, OSError, UnsafeExportDestinationError) as error:
            if not confirm_action(window, "Choose a new database filename",
                                  f"{suggested}\n\n{error}", affirmative="Choose another name…"):
                return None


def export_database(window, *, selected=False):
    if not window.run_action_allowed(operation="exporting a database copy"):
        return
    instance = getattr(window, "_loaded_database_instance", None)
    if instance is None:
        window.show_status("Load a database before exporting.", 5000)
        return
    selected_runs = window.RunList.selected_run_identities() if selected else None
    if selected and not selected_runs:
        window.show_status("Select runs in the table before exporting.", 5000)
        return
    title = f"Export {len(selected_runs)} selected runs as database" if selected else "Save a copy of the database"
    generation = window.database_load_generation
    live = getattr(window, "_database_access_mode", None) == TRUSTED_LIVE_MODE
    try:
        instance = require_source(instance)
        stem = os.path.splitext(instance.logical_path)[0]
        destination = _choose_database_destination(window, title, stem + ("-selected.db" if selected else "-copy.db"))
        if destination is None:
            return

        def validate_source():
            loaded = getattr(window, "_loaded_database_instance", None)
            if (generation != window.database_load_generation
                    or database_instances_differ(instance, loaded)):
                raise InterruptedError("The selected database changed during export.")
            # Compare both baselines against the same observation. The view
            # may have accepted new sidecars since this export was requested.
            observed = require_source(instance)
            return require_source(loaded, observed=observed)

        if not window.run_action_allowed(instance.logical_path, operation="exporting a database copy"):
            return
        instance = validate_source()

        def write(filename, cancelled, progress):
            # The GUI calls validate_source only after this writer returns.
            # Carry its accepted source, including the backup child's additions.
            nonlocal instance
            instance = export_database_copy(
                filename, instance=instance, live=live,
                cancelled=cancelled, progress=progress,
                selected_runs=selected_runs,
            )

        start_export_task(
            window, title=(f"{len(selected_runs)} selected runs" if selected else "Database copy")
            + f" · {os.path.basename(instance.logical_path)}",
            destination=destination, writer=write, before_publish=validate_source,
            source_keys=(instance,),
            on_success=lambda _result: window.show_status(
                f"Exported standalone database copy: {destination.filename}", 8000,
            ),
        )
    except Exception as error:
        window.show_error("Database Export Failed", "Could not export a database copy.", str(error))
