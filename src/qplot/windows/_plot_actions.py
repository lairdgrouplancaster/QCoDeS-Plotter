import os
from functools import wraps
from inspect import signature

from PyQt6 import QtCore

from qplot.datahandling.dimensions import (
    MAX_VIEWER_DIMENSIONS,
    unsupported_plot_message,
)
from qplot.datahandling.export_data import (
    csv_dataframe,
    csv_scalar_columns,
    dependent_measurement_params,
    exportable_measurement_params,
)
from qplot.datahandling.file_identity import (
    DatabaseInstance,
    database_instances_differ,
    logical_database_path,
    sidecar_identities_match,
)
from qplot.datahandling.parameter_data import (
    parameter_data_for_export,
)
from qplot.datahandling.readonly import (
    DatabaseInstanceChangedError,
    load_by_guid_read_only,
)
from qplot.datahandling.trusted_live_service import (
    SNAPSHOT_FALLBACK_MODE,
    TRUSTED_LIVE_MODE,
)
from qplot.diagnostics import log_exception

from ._csv_filenames import csv_filename
from ._dataset_handle import (
    DatasetHandle,
    DatasetKey,
    TraceKey,
    bind_dataset_key_to_current_source,
    close_dataset_connection,
    dataset_key_matches_current_source,
)
from ._dataset_registry import DEL_GRACE_PERIOD_KEY, dataset_registry
from ._export_names import suggested_export_filename
from ._export_paths import choose_export_path
from ._plot2d_layers import _heatmap_layer_compatibility
from ._plot_drop_axes import plan_drop_axes, window_display_unit
from ._plot_lifetime import close_superseded_plot
from ._plot_source_promotion import promote_plot_source
from ._plot_tiling import place_plot_window
from ._plotWin import plotWidget
from ._refresh_interval import refresh_interval_value
from ._run_selection import RunSelection
from ._signal_blocking import blocked_signals
from ._subplots.subplot1d import (
    _subplot_axis_order,
    _subplot_shared_parameter,
)
from ._subplots.subplot2d import sweeper
from ._widgets.preview import preview_placeholder_dimensions
from ._window_controls import sync_close_all_plots_actions
from .plot1d import plot1d
from .plot2d import plot2d
from .plot3d import plot3d


def _trusted_plot_action(method):
    """Resume a plot action only after broker metadata is available."""
    call_signature = signature(method)

    @wraps(method)
    def invoke(self, *args, **kwargs):
        arguments = call_signature.bind(self, *args, **kwargs).arguments
        target_window = arguments.get("target_win")
        # A deferred drop remains owned by the window that received it.
        if getattr(target_window, "_closed", False):
            return False
        target = arguments.get("source_identity", arguments.get("guid"))
        appearance_token = getattr(target_window, "_appearance_action_token", None)

        def resume():
            if appearance_token is None or not appearance_token["cancelled"]:
                invoke(self, *args, **kwargs)

        if self._defer_trusted_plot_action(
            target, resume,
            target_window=target_window,
        ):
            return None
        return method(self, *args, **kwargs)
    return invoke


def _plot_has_trace_window(target, candidate):
    """Return whether a source window is already represented on a plot."""

    checker = getattr(target, "_has_trace_window", None)
    if callable(checker):
        return checker(candidate)
    return candidate.label in target.lines


def _combo_index_for_data(combo, value):
    """Return the first combo row whose Python user data equals ``value``."""

    count = getattr(combo, "count", None)
    item_data = getattr(combo, "itemData", None)
    if not callable(count) or not callable(item_data):
        return -1

    for index in range(count()):
        if item_data(index) == value:
            return index
    return -1


class PlotActionsMixin:
    """
    Plot launching, preview plotting, CSV export, and plot dataset tracking.

    The mixin expects the owning window to provide MainWindow's widgets and
    state, including windows, dataset_holder, config, threadPool, and status
    helpers.
    """

    run_selection: RunSelection

    def _cancel_pending_plot_launches(self):
        """Retire requests accepted before Close All, retaining future launches."""
        self._plot_launch_generation = getattr(self, "_plot_launch_generation", 0) + 1
        pending = getattr(self, "_trusted_plot_pending", set())
        for request in tuple(pending):
            request.cancel()
        pending.clear()
        queue = getattr(self, "_auto_plot_queue", None)
        if queue is not None:
            queue.discard_pending()
        sync_close_all_plots_actions(self)

    def _defer_trusted_plot_action(self, target, resume, *, target_window=None):
        if getattr(self, "_database_access_mode", None) != TRUSTED_LIVE_MODE:
            return False
        # Qt's str signal converts the run table's None argument to "".
        # Both spellings select the current run, just as openPlot does.
        if target == "":
            target = None
        selected = self.run_selection
        selection = (selected.run_id, selected.guid) if target is None else None
        if target is None:
            metadata = self._run_metadata_for_id(selected.run_id)
            target = metadata.get("guid") or selected.guid
        if not target:
            return False
        key = target if isinstance(target, DatasetKey) else self._current_dataset_key(target)
        if selected.dataset is not None and selected.dataset_key == key:
            return False
        if not self._generation_gate_allows_action(key.database_path, "opening plots"):
            return True
        ready = getattr(self, "_trusted_plot_ready", {})
        try:
            self._ensure_dataset_key_can_be_read(key)
            prepared = key in ready or self._dataset_handle_for_key(key) is not None
        except Exception as error:
            self.show_error("Plot Load Failed", "Could not open the selected source.", str(error))
            return True
        if prepared:
            return False
        service = getattr(self, "_trusted_read_service", None)
        if (service is None or service.closing or service.closed
                or service.database_instance.identity != key.database_identity):
            self.show_error("Plot Load Failed", "The trusted plot session is unavailable.",
                            "Reopen the source to start a new trusted session.")
            return True
        pending = getattr(self, "_trusted_plot_pending", None)
        if pending is None:
            pending = self._trusted_plot_pending = set()
        if len(pending) >= 16:
            self.show_status("Wait for the pending plots to open.", 5000)
            return True
        try:
            request = service.submit_plot_dataset(key.guid)
        except Exception as error:
            self.show_error("Plot Load Failed", "Could not load plot metadata.", str(error))
            return True
        pending.add(request)
        sync_close_all_plots_actions(self)
        launch_generation = getattr(self, "_plot_launch_generation", 0)
        timer = QtCore.QTimer(self)
        timer.setInterval(10)

        def poll():
            stale = (getattr(self, "_shutdown_started", False)
                     or launch_generation != getattr(self, "_plot_launch_generation", 0)
                     or getattr(target_window, "_closed", False)
                     or service is not getattr(self, "_trusted_read_service", None)
                     or (selection is not None
                         and selection != (selected.run_id, selected.guid))
                     or not self._dataset_key_is_current(key))
            if stale:
                request.cancel()
            if not stale and not request.done:
                return
            timer.stop()
            timer.deleteLater()
            pending.discard(request)
            if stale:
                sync_close_all_plots_actions(self)
                return
            try:
                dataset = request.wait(0)
                self._resume_trusted_plot_action(key, dataset, resume)
            except Exception as error:
                log_exception("Trusted plot launch failed", error, __name__)
                self.show_error("Plot Load Failed", "Could not load the selected run.", str(error))
            finally:
                sync_close_all_plots_actions(self)

        timer.timeout.connect(poll)
        timer.start()
        self.show_status("Loading plot metadata...", 0)
        return True

    def _resume_trusted_plot_action(self, key, dataset, resume):
        """Share broker metadata with the existing plot construction path."""
        ready = self.__dict__.setdefault("_trusted_plot_ready", {})
        ready[key] = dataset
        try:
            resume()
        finally:
            ready.pop(key, None)

    def _generation_gate_allows_action(self, database_path=None, operation=None):
        gate = getattr(self, "_database_generation_read_allowed", None)
        if not callable(gate):
            return True
        return gate(
            database_path,
            operation=operation or "using run data",
        )

    @staticmethod
    def _dataset_key_is_current(dataset_key):
        return dataset_key_matches_current_source(
            dataset_key,
            allow_new_sidecars=True,
        )


    @staticmethod
    def _bound_plot_dataset_key_is_current(dataset_key):
        """Require the exact source identities retained by a plot key."""

        return dataset_key_matches_current_source(dataset_key)


    def _request_plot_source_recovery(self, dataset_key):
        """Retire a plot source without trusting the controller baseline."""

        replacement_handler = getattr(
            self,
            "_handle_plot_database_replaced",
            None,
        )
        if callable(replacement_handler):
            replacement_handler(dataset_key.database_path)
            return

        reload_replaced = getattr(self, "_reload_replaced_database", None)
        if callable(reload_replaced):
            reload_replaced(dataset_key.database_path)


    def _ensure_bound_plot_dataset_key_can_be_read(self, dataset_key):
        """Reject a retained plot key unless every accepted identity matches."""

        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                dataset_key.database_path,
                "using run data",
                ):
            raise RuntimeError(
                "Test-database generation owns this database path until its "
                "released view has recovered."
            )
        if PlotActionsMixin._bound_plot_dataset_key_is_current(dataset_key):
            return

        PlotActionsMixin._request_plot_source_recovery(self, dataset_key)
        raise RuntimeError(
            "The database or its SQLite sidecars were replaced before the "
            "plot could use its dataset."
        )


    def _rekey_dataset_handle_for_bound_plot(self, prior_key, bound_key):
        """Replace an equal transient dict key with its exact plot binding."""

        for held_key in list(self.dataset_holder):
            if held_key != prior_key:
                continue
            handle = self.dataset_holder[held_key]
            held_sidecars = handle.sidecar_identities
            # A selected dataset can bypass the usual handle lookup. Only
            # transient keys may adopt a sidecar that appeared during a read.
            if (handle.in_use and held_sidecars is not None
                    and not sidecar_identities_match(held_sidecars, bound_key.sidecar_identities)):
                self._discard_dataset_handle(held_key, handle)
            if (
                    held_sidecars is not None
                    and not sidecar_identities_match(
                        held_sidecars, bound_key.sidecar_identities, allow_new_sidecars=True,
                    )
                    ):
                # This handle came from a different exact sidecar lineage even
                # though DatasetKey deliberately excludes sidecars from hash
                # equality.  Do not let it satisfy the promoted plot key.
                return False
            self.dataset_holder.pop(held_key)
            handle.sidecar_identities = bound_key.sidecar_identities
            self.dataset_holder[bound_key] = handle
            return True
        return False


    def _bind_plot_dataset_key(self, dataset_key):
        """Finish first-sidecar binding before retaining a plot source."""

        bound_key = bind_dataset_key_to_current_source(dataset_key)
        if bound_key is None:
            PlotActionsMixin._request_plot_source_recovery(self, dataset_key)
            return None
        PlotActionsMixin._rekey_dataset_handle_for_bound_plot(
            self,
            dataset_key,
            bound_key,
        )
        try:
            PlotActionsMixin._ensure_bound_plot_dataset_key_can_be_read(
                self,
                bound_key,
            )
        except RuntimeError:
            return None
        return bound_key


    def _dataset_key_targets_loaded_database(self, dataset_key):
        """Return whether a key names the database currently shown in the UI."""

        file_textbox = getattr(self, "fileTextbox", None)
        current_path = file_textbox.text() if file_textbox is not None else ""
        return bool(
            current_path
            and logical_database_path(current_path) == dataset_key.database_path
        )


    def _ensure_dataset_key_can_be_read(self, dataset_key):
        """Reject a plot read until an atomically replaced source is reloaded."""

        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                dataset_key.database_path,
                "using run data",
                ):
            raise RuntimeError(
                "Test-database generation owns this database path until its "
                "released view has recovered."
            )

        if self._dataset_key_targets_loaded_database(dataset_key):
            reload_if_changed = getattr(
                self,
                "_reload_if_database_instance_changed",
                None,
            )
            if callable(reload_if_changed) and reload_if_changed(
                    dataset_key.database_path,
                    ):
                raise RuntimeError(
                    "The database was replaced and is being reloaded before "
                    "its dataset can be opened."
                )

        if not self._dataset_key_is_current(dataset_key):
            raise RuntimeError(
                "The database was replaced before its dataset could be loaded."
            )


    def _discard_dataset_handle(self, dataset_key, handle):
        """Remove and close one handle that cannot represent its key safely.

        Plots that still use the handle retain its exact source identities and
        cannot read that source again either. They are retired as a replaced
        source, which closes them before their handles, and the action that
        found the stale handle stops.
        """
        if handle.in_use:
            self._request_plot_source_recovery(dataset_key)
            raise RuntimeError(
                "The database's SQLite sidecars changed while open plots were "
                "using this run, so qPlot is reloading the database. Try again "
                "when it has loaded."
            )
        self.run_selection.detach_dataset(handle.dataset)
        dataset_registry(self).discard(dataset_key, handle)


    def _dataset_handle_for_key(self, dataset_key):
        """Return only a handle opened for the key's current file instance."""
        key_is_current = self._dataset_key_is_current(dataset_key)
        if not key_is_current:
            stale_handle = self.dataset_holder.get(dataset_key)
            if stale_handle is not None:
                self._discard_dataset_handle(dataset_key, stale_handle)
            return None

        for cached_key in list(self.dataset_holder):
            if (
                    cached_key != dataset_key
                    and cached_key.database_path == dataset_key.database_path
                    and cached_key.guid == dataset_key.guid
                    ):
                superseded = self.dataset_holder.get(cached_key)
                if superseded is not None:
                    self._discard_dataset_handle(cached_key, superseded)

        handle = self.dataset_holder.get(dataset_key)
        if handle is None:
            return None
        if (
                handle.closed
                or (
                    handle.database_identity is not None
                    and handle.database_identity != dataset_key.database_identity
                )
                or (
                    handle.sidecar_identities is not None
                    and not sidecar_identities_match(
                        handle.sidecar_identities, dataset_key.sidecar_identities,
                    )
                )
                ):
            self._discard_dataset_handle(dataset_key, handle)
            return None
        if handle.database_identity is None:
            handle.database_identity = dataset_key.database_identity
        if handle.sidecar_identities is None:
            handle.sidecar_identities = dataset_key.sidecar_identities
        return handle

    def _dataset_is_held(self, dataset):
        return dataset_registry(self).holds(dataset)


    def _close_dataset_if_unowned(self, dataset, context="Dataset cleanup failed"):
        return dataset_registry(self).close_unowned(dataset, context=context)


    def _replace_selected_dataset(self, dataset, dataset_key):
        self.run_selection.attach_dataset(dataset, dataset_key)


    def _release_trusted_action_dataset(self, dataset):
        """End a trusted plot/export dataset's GUI-thread ownership.

        A plot window retains its dataset through ``dataset_holder``. An
        unused or failed action releases its unowned dataset here; ordinary
        row selection never owns plot data.
        """
        if (
                dataset is None
                or getattr(self, "_database_access_mode", None)
                != TRUSTED_LIVE_MODE
                ):
            return False
        self.run_selection.detach_dataset(dataset)
        return self._close_dataset_if_unowned(
            dataset,
            context="Explicit plot dataset cleanup failed",
        )


    def _clear_selected_run_state(self, *, clear_table_selection=True):
        """Clear run actions and UI after a selected dataset cannot be loaded."""
        selection = self.run_selection
        generation = selection.clear()
        if not selection.is_current(generation):
            return

        run_id_box = getattr(self, "run_idBox", None)
        if run_id_box is not None:
            with blocked_signals(run_id_box):
                run_id_box.setText("")
            if not selection.is_current(generation):
                return

        run_list = getattr(self, "RunList", None)
        if run_list is not None and clear_table_selection:
            with blocked_signals(run_list):
                run_list.clearSelection()
                set_current_item = getattr(run_list, "setCurrentItem", None)
                if selection.is_current(generation) and callable(set_current_item):
                    set_current_item(None)
            if not selection.is_current(generation):
                return

        info_box = getattr(self, "infoBox", None)
        if info_box is not None:
            info_box.clear()
            if not selection.is_current(generation):
                return
        derived_bridge = getattr(self, "_trusted_derived_bridge", None)
        if derived_bridge is not None:
            derived_bridge.select_run(None)


    @QtCore.pyqtSlot()
    def clear_non_single_run_selection(self):
        """Drop the single-run action target for an empty or multi-selection."""
        self._clear_selected_run_state(clear_table_selection=False)


    def _evict_dataset_handle(self, dataset_key):
        return dataset_registry(self).evict(dataset_key)


    def _close_all_dataset_handles(self):
        dataset_registry(self).close_all()


    @staticmethod
    def _dataset_key_matches_replaced_instance(dataset_key, database_source):
        """Match a key against saved old-instance information."""

        if dataset_key is None:
            return False
        if isinstance(database_source, DatasetKey):
            logical_path = database_source.database_path
            resolved_path = database_source.resolved_database_path
            identity = database_source.database_identity
        elif isinstance(database_source, DatabaseInstance):
            logical_path = database_source.logical_path
            resolved_path = database_source.resolved_path
            identity = database_source.identity
        else:
            return dataset_key.database_path == logical_database_path(database_source)

        if dataset_key.database_path != logical_path:
            return False
        if identity is not None and dataset_key.database_identity is not None:
            return dataset_key.database_identity == identity
        return dataset_key.resolved_database_path == resolved_path


    def _detach_replaced_secondary_traces(self, database_source):
        """Remove secondary plots whose source belongs to a replaced database.

        A merged source can be closed and therefore absent from ``windows``
        while its layer still owns a dataset handle and keeps its monitor
        alive. Retire those consumers before evicting the source handle so a
        plot backed by another database cannot retain or refresh stale data.
        """
        def source_matches(dataset_key):
            return self._dataset_key_matches_replaced_instance(
                dataset_key,
                database_source,
            )

        for host in list(getattr(self, "windows", [])):
            host_key = getattr(host, "_dataset_key", None)
            # Hosts from the replaced database are closed below, and their
            # close event already detaches every secondary line.
            if (
                    host_key is not None
                    and source_matches(host_key)
                    ):
                continue

            for registry_name, main_item_name, remove_name in (
                    ("lines", "line", "remove_line"),
                    ("heatmaps", None, "remove_heatmap"),
                    ):
                registry = getattr(host, registry_name, None)
                remover = getattr(host, remove_name, None)
                if not isinstance(registry, dict) or not callable(remover):
                    continue

                main_item = host if main_item_name is None else getattr(
                    host,
                    main_item_name,
                    None,
                    )
                stale_layers = [
                    (trace_key, layer)
                    for trace_key, layer in list(registry.items())
                    if (
                        layer is not None
                        and layer is not main_item
                        and getattr(
                            getattr(layer, "from_win", None),
                            "_dataset_key",
                            None,
                            ) is not None
                        and source_matches(layer.from_win._dataset_key)
                        )
                    ]
                for trace_key, layer in stale_layers:
                    source = layer.from_win
                    try:
                        remover(
                            getattr(source, "label", ""),
                            trace_key=trace_key,
                            )
                    except Exception as err:
                        log_exception(
                            "Replaced database secondary-plot cleanup failed",
                            err,
                            __name__,
                        )


    def _invalidate_database_runtime_state(self, database_source):
        """Close datasets and plot windows backed by a replaced database."""
        self._detach_replaced_secondary_traces(database_source)
        selected_key = self.run_selection.dataset_key
        if (
                selected_key is not None
                and self._dataset_key_matches_replaced_instance(
                    selected_key,
                    database_source,
                )
                ):
            self.run_selection.release_replaced_dataset()

        for win in list(getattr(self, "windows", [])):
            dataset_key = getattr(win, "_dataset_key", None)
            if (
                    dataset_key is None
                    or not self._dataset_key_matches_replaced_instance(
                        dataset_key,
                        database_source,
                    )
                    ):
                continue
            try:
                close_superseded_plot(win)
            except Exception as err:
                log_exception("Replaced database plot cleanup failed", err, __name__)

        for dataset_key in list(self.dataset_holder):
            if self._dataset_key_matches_replaced_instance(
                    dataset_key,
                    database_source,
                    ):
                self._evict_dataset_handle(dataset_key)


    def _handle_plot_database_replaced(self, database_path, source_window=None):
        """Reload the current source, or retire a stale plot from another DB."""

        file_textbox = getattr(self, "fileTextbox", None)
        if file_textbox is None:
            # Lightweight PlotActionsMixin hosts do not own MainWindow's path
            # field.  Let their normal instance-change hook perform recovery
            # instead of entering controller-specific invalidation code.
            reload_if_changed = getattr(
                self,
                "_reload_if_database_instance_changed",
                None,
            )
            if callable(reload_if_changed):
                return reload_if_changed(database_path)
            return False

        current_path = file_textbox.text()
        source_key = getattr(source_window, "_dataset_key", None)
        logical_source_path = (
            source_key.database_path
            if source_key is not None
            else logical_database_path(database_path)
        )
        if (
                current_path
                and logical_database_path(current_path) == logical_source_path
                ):
            return self._reload_replaced_database(current_path)

        # qPlot may retain plots from a database that is no longer selected in
        # MainWindow. A replacement there must not switch the main UI back to
        # that path; discard only those stale runtime objects instead.
        self._invalidate_database_runtime_state(source_key or database_path)
        return False

    @QtCore.pyqtSlot(object)
    def onClose(self, win):
        """
        Event handler for closing a Plot window.

        """
        self.windows.remove(win)
        sync_close_all_plots_actions(self)
        self.remove_ds_at(win._dataset_key)
        self.post_admin()
        self.show_status(f"Closed {win.label}", 3000)
        del win


    def _publish_displayed_plot_preview(self, plot, result):
        """Show one displayed measurement while run previews are queued."""

        preview = getattr(getattr(self, "infoBox", None), "preview", None)
        if preview is None or getattr(preview, "_shutting_down", False):
            return
        key = getattr(plot, "_dataset_key", None)
        if not isinstance(key, DatasetKey) or key.guid not in preview.run_metadata:
            return
        if getattr(result, "dataset_completed", None) is not True:
            # For an active run, reuse only the same row prefix currently
            # advertised by the run list. Its next metadata update will
            # discard the provisional image and request fresh derived work.
            try:
                displayed_count = int(result.dataset_length_at_start)
                listed_count = int(
                    preview.run_metadata[key.guid]["result_count"]
                )
            except (AttributeError, KeyError, TypeError, ValueError):
                return
            if displayed_count != listed_count:
                return
        if not dataset_key_matches_current_source(key):
            return
        if getattr(preview, "_trusted_derived_mode", False):
            bridge = getattr(self, "_trusted_derived_bridge", None)
            instance = getattr(bridge, "_database_instance", None)
            if not getattr(bridge, "_accepting_publications", False):
                return
        else:
            instance = getattr(preview, "database_instance", None)
        if database_instances_differ(key.database_instance, instance):
            return
        preview_generation = preview.generation

        from ._widgets.preview import render_displayed_plot_preview

        plot_preview = render_displayed_plot_preview(
            result,
            getattr(plot, "param", None),
            preview.preview_size,
        )
        if plot_preview is not None and plot_preview.get("complex"):
            from qplot.datahandling.complex_data import COMPLEX_1D_KEY, COMPLEX_ND_KEY

            mode_key = COMPLEX_1D_KEY if len(plot_preview["axes"]) == 1 else COMPLEX_ND_KEY
            if plot_preview.get("complex_mode") != self.config.get(mode_key):
                return
        if (
            plot_preview is None
            or preview.generation != preview_generation
            or not dataset_key_matches_current_source(key)
        ):
            return
        if getattr(preview, "_trusted_derived_mode", False):
            bridge = getattr(self, "_trusted_derived_bridge", None)
            if (
                not getattr(bridge, "_accepting_publications", False)
                or getattr(bridge, "_database_instance", None) != instance
            ):
                return
        elif preview.database_instance != instance:
            return
        if getattr(result, "dataset_completed", None) is True:
            # Physical rows identify the displayed prefix, not the setpoint count.
            plot_preview["_completed_result_count"] = getattr(result, "dataset_length_at_start", None)
        preview.publish_plot_preview(key.guid, plot_preview)

    @QtCore.pyqtSlot(object, object, tuple)
    def openWin(
            self,
            widget,
            key_or_ds,
            *args,
            show=True,
            dataset_key: DatasetKey | None = None,
            sweep_source=None,
            **kargs,
            ):
        """
        Handles opening Plot window, widget.

        """
        if len(args) == 1 and isinstance(args[0], (tuple, list)):
            args = tuple(args[0])

        if isinstance(key_or_ds, DatasetKey):
            ds = None
            if dataset_key is not None and dataset_key != key_or_ds:
                raise ValueError("Conflicting dataset keys supplied while opening a plot.")
            dataset_key = key_or_ds
        else:
            ds = key_or_ds
            if dataset_key is None:
                dataset_key = self._current_dataset_key(ds.guid)

        assert dataset_key is not None
        self._ensure_bound_plot_dataset_key_can_be_read(dataset_key)
        shared_handle = self._dataset_handle_for_key(dataset_key)
        loaded_for_construction = shared_handle is None and ds is None
        if shared_handle is not None:
            construction_ds = shared_handle.dataset
        elif loaded_for_construction:
            construction_ds = self._load_dataset(dataset_key)
        else:
            construction_ds = ds

        assert construction_ds.guid == dataset_key.guid
        construction_holder = {
            held_key: DatasetHandle(
                dataset=handle.dataset,
                users=handle.users,
                database_identity=handle.database_identity,
                sidecar_identities=handle.sidecar_identities,
            )
            for held_key, handle in self.dataset_holder.items()
        }
        construction_holder[dataset_key] = DatasetHandle(
            dataset=construction_ds,
            database_identity=dataset_key.database_identity,
            sidecar_identities=dataset_key.sidecar_identities,
        )

        try:
            win = widget(
                dataset_key,
                *args,
                self.config,
                self.threadPool,
                construction_holder,
                show=show,
                **kargs,
            )
            if isinstance(win, plotWidget):
                if isinstance(win, sweeper) and isinstance(sweep_source, plot2d):
                    win.inherit_grid_region(sweep_source)
                win._initial_refresh_rate = refresh_interval_value(self.spinBox)
                win.initialize_plot_window()
            window_type = getattr(win, "operation_kind", None)
            if window_type is None:
                legacy_window_type = win.__class__.__name__
                if legacy_window_type in {"plot1d", "plot2d", "sweeper"}:
                    window_type = legacy_window_type
            if window_type not in {"plot1d", "plot2d", "sweeper"}:
                raise TypeError(f"Unknown window of type: {win.__class__.__name__}")
            self._ensure_bound_plot_dataset_key_can_be_read(dataset_key)
        except Exception:
            if "win" in locals():
                worker = getattr(win, "worker", None)
                cancel = getattr(worker, "cancel", None)
                if callable(cancel):
                    cancel()
                close = getattr(win, "close", None)
                if callable(close):
                    close()
            if loaded_for_construction:
                try:
                    close_dataset_connection(construction_ds)
                except Exception as err:
                    log_exception("Unused plot dataset cleanup failed", err, __name__)
            raise

        win._dataset_holder = self.dataset_holder
        self.add_ds_at(dataset_key, ds=construction_ds)

        self.windows.append(win)
        sync_close_all_plots_actions(self)
        # Only original measurements can supply a missing run preview.
        # Cuts and frozen planes subclass these plots and reuse the source
        # parameter name, but represent only a subset of its coordinates.
        if widget in (plot1d, plot2d):
            win._plot_preview_sink = self._publish_displayed_plot_preview

        win.closed.connect(self.onClose)
        database_replaced = getattr(win, "database_replaced", None)
        connect_replacement = getattr(database_replaced, "connect", None)
        if callable(connect_replacement):
            connect_replacement(
                lambda database_path, source_window=win: (
                    self._handle_plot_database_replaced(
                        database_path,
                        source_window,
                    )
                )
            )
        win.make_ds.connect(self.add_ds_at)
        win.previewTraceDropRequested.connect(self.add_dropped_preview_to_plot)
        win.previewTracesDropRequested.connect(self.add_dropped_previews_to_plot)
        if window_type in {"plot1d", "plot2d"}:
            win._plot_source_replacement_request = lambda selected, target_window=win: promote_plot_source(
                self, target_window, selected,
            )
            win._trace_candidate_provider = lambda target_window=win: self._trace_candidates_for_plot(target_window)
            win._heatmap_candidate_provider = lambda target_window=win: self._heatmap_candidates_for_plot(target_window)
            win._trace_add_request = lambda key, name, target_window=win: self.add_trace_to_plot(
                target_window, key, name, axes_from_drop=True,
            )
            win._heatmap_add_request = lambda key, name, target_window=win: self.add_heatmap_to_plot(
                target_window, key, name, axes_from_drop=True,
            )
        if window_type == "plot1d":
            win.get_mergables.connect(lambda: self.get_1d_wins(win))
            win.remove_dataset.connect(self.remove_ds_at)

        elif window_type == "plot2d":
            win.get_mergables.connect(lambda: self.get_1d_wins(win))
            win.open_subplot.connect(
                lambda widget, key, args, source=win: self.openWin(
                    widget, key, args, sweep_source=source,
                )
            )
            win.close_sweeps_requested.connect(self.close_sweeps_from_plot)
            remove_dataset = getattr(win, "remove_dataset", None)
            if remove_dataset is not None:
                remove_dataset.connect(self.remove_ds_at)

        elif window_type == "sweeper":
            win.merge_compatibility_changed.connect(self.post_admin)
            # Source promotion can leave multiple heatmaps of one dataset.
            # Bind a UI-created cut to its emitting window, not the first
            # matching dataset. Direct openWin callers may omit that source.
            sources = self.windows if sweep_source is None else (sweep_source,)
            for item in sources:
                if item.ds == win.ds and item.param == win.param and isinstance(item, plot2d):
                    win.sweep_moved.connect(item.update_sweep_line)
                    win.remove_sweep.connect(item.remove_sweep)
                    item.sweep_moved.connect(win.update_sweep_line)
                    break
            self.post_admin()

        if show:
            win.update_theme(self.config)

            place_plot_window(self, win)
            win.show()
            from ._desktop_prompt import schedule_first_launch_invitation

            schedule_first_launch_invitation(self)


    @QtCore.pyqtSlot(object, object)
    def close_sweeps_from_plot(self, source_win, sweep_ids):
        """
        Close cut windows associated with a heatmap cut-line action.

        """
        target_ids = set(sweep_ids)
        if not target_ids:
            return

        for item in list(self.windows):
            window_type = getattr(item, "operation_kind", item.__class__.__name__)
            if window_type != "sweeper":
                continue

            try:
                same_source = item.ds == source_win.ds and item.param == source_win.param
                should_close = same_source and item.sweep_id in target_ids
            except (AttributeError, RuntimeError):
                continue

            if should_close:
                item.close()


    @QtCore.pyqtSlot(str)
    def updateSelected(self, guid):
        """
        Dispatch ordinary selection to one accepted, DataSet-free reader.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="selecting a run",
                ):
            return
        if getattr(self, "_database_access_mode", None) == TRUSTED_LIVE_MODE:
            update_trusted = getattr(self, "_update_trusted_selected_run", None)
            if callable(update_trusted):
                update_trusted(guid)
            else:
                self.show_error(
                    "Trusted Selection Unavailable",
                    "The accepted trusted live-reader selection path is unavailable.",
                    "Reload the database to start a new trusted session. qPlot did "
                    "not fall back to loading a snapshot DataSet.",
                )
            return
        if (
                getattr(self, "_database_access_mode", None)
                == SNAPSHOT_FALLBACK_MODE
                ):
            update_snapshot = getattr(self, "_update_snapshot_selected_run", None)
            if callable(update_snapshot):
                update_snapshot(guid)
            else:
                self.show_error(
                    "Snapshot Selection Unavailable",
                    "The accepted snapshot selection path is unavailable.",
                    "Reload the database to start a new snapshot session. qPlot "
                    "did not load a QCoDeS DataSet for ordinary selection.",
                )
            return
        self.show_error(
            "Selection Unavailable",
            "No accepted database reader is bound to the current selection.",
            "Reload the database to establish a trusted live or snapshot "
            "session. qPlot did not load a QCoDeS DataSet.",
        )


    def _run_metadata_for_guid(self, guid):
        run_list = getattr(self, "RunList", None)
        if run_list is None or not hasattr(run_list, "_item_for_guid"):
            return {}

        item = run_list._item_for_guid(guid)
        if item is None:
            return {}
        return dict(getattr(item, "run_metadata", {}) or {})


    def _run_point_count(self, metadata):
        for key in ("result_count", "setpoint_count", "expected_results"):
            value = metadata.get(key)
            if value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
        return None


    @QtCore.pyqtSlot()
    def openRun(self):
        """Capture the submitted measurement before trusted metadata can defer us."""
        field = getattr(self, "measurementBox", None)
        measurement = field.text().strip() if field is not None else "*"
        self._open_entered_measurement(measurement)


    @_trusted_plot_action
    def _open_entered_measurement(self, measurement):
        """Resolve the captured number or wildcard against this run's descriptor."""
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="opening a plot",
                ):
            return
        ds = self._dataset_for_plot_target()
        if ds is None:
            return

        try:
            params = self._selected_measurement_params(ds, measurement)
        except Exception as error:
            log_exception("Run parameter enumeration failed", error, __name__)
            self._close_dataset_if_unowned(ds)
            self.show_error(
                "Run Load Failed",
                "Could not read the selected run's measurements.",
                str(error),
                )
            return
        if params is None:
            self._close_dataset_if_unowned(ds)
            return

        dataset_key = self._accepted_plot_target_key(ds)
        if dataset_key is None:
            self._close_dataset_if_unowned(ds)
            return
        self._replace_selected_dataset(ds, dataset_key)
        try:
            self.openPlot(params=params)
        finally:
            self._release_trusted_action_dataset(ds)


    @QtCore.pyqtSlot()
    @_trusted_plot_action
    def open_selected_run_all(self):
        """
        Opens every plottable measurement in the currently selected table row.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="opening plots",
                ):
            return
        guid = self.run_selection.guid
        if self.run_selection.dataset is None and not guid:
            self.show_status("Select a run before plotting all measurements.", 5000)
            return

        self.openPlot(guid)


    @QtCore.pyqtSlot()
    def exportRunCsv(self):
        """
        Exports the requested run and measurement data to a CSV file.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="exporting run data",
                ):
            return
        request = self._run_csv_export_request()
        if request is None:
            return
        dataset_key, parameter_names, run_id = request
        self._export_measurement_csv(
            dataset_key,
            parameter_names,
            run_id=run_id,
        )


    @QtCore.pyqtSlot()
    def export_selected_runs_csv(self):
        from ._run_csv_export import export_selected_runs

        export_selected_runs(self)


    @QtCore.pyqtSlot(object)
    def export_selected_previews_csv(self, targets):
        from ._run_csv_export import export_selected_previews

        export_selected_previews(self, targets)


    @QtCore.pyqtSlot()
    def show_csv_exports(self):
        from ._run_csv_export import show_exports

        show_exports(self)


    @QtCore.pyqtSlot(str)
    def show_preview_stats(self, parameter_name):
        selection = self.run_selection
        guid = selection.guid
        dataset = selection.dataset
        if not guid and dataset is not None:
            guid = dataset.guid
        if guid:
            key = selection.dataset_key
            self._show_preview_stats(
                key or self._current_dataset_key(guid), parameter_name,
            )

    @QtCore.pyqtSlot(str, str)
    def show_run_preview_stats(self, guid, parameter_name):
        if guid:
            self._show_preview_stats(self._current_dataset_key(guid), parameter_name)

    def _show_preview_stats(self, dataset_key, parameter_name):
        from ._statistics_task import start_statistics

        if not self._generation_gate_allows_action(operation="generating statistics"):
            return
        try:
            key = self._bind_one_shot_dataset_key(dataset_key)
            service = None
            if getattr(self, "_database_access_mode", None) == TRUSTED_LIVE_MODE:
                service = getattr(self, "_trusted_read_service", None)
                if (service is None or service.database_instance.logical_path != key.database_path
                        or service.database_instance.identity != key.database_identity):
                    raise DatabaseInstanceChangedError("The live statistics reader is no longer available.")
            start_statistics(self, key, parameter_name, service)
        except Exception as err:
            self.show_error("Statistics Failed", "Could not read the measurement.", str(err))


    @QtCore.pyqtSlot(str)
    def export_preview_csv(self, parameter_name):
        """
        Exports the measurement represented by a selected-run preview image.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="exporting preview data",
                ):
            return
        selection = self.run_selection
        guid = selection.guid
        if selection.dataset is None and not guid:
            self.show_status("Select a run before exporting a preview.", 5000)
            return

        dataset_key = selection.dataset_key
        if dataset_key is None:
            dataset_key = self._current_dataset_key(guid or selection.dataset.guid)
        self._export_preview_csv(dataset_key, parameter_name)


    @QtCore.pyqtSlot(str, str)
    def export_run_preview_csv(self, guid, parameter_name):
        """
        Exports the measurement represented by a run-table preview image.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="exporting preview data",
                ):
            return
        if not guid:
            self.show_status("Select a run before exporting a preview.", 5000)
            return

        self._export_preview_csv(self._current_dataset_key(guid), parameter_name)


    def _export_preview_csv(self, dataset_key, parameter_name):
        """Export the preview's raw measurements in the background."""
        from ._run_csv_export import queue_raw_export

        return queue_raw_export(self, dataset_key, (parameter_name,))


    def _export_measurement_csv(
            self, dataset_key, parameter_names, *, run_id=None,
            ):
        """Queue an exact run selection for cancellable raw CSV export."""
        from ._run_csv_export import queue_raw_export

        return queue_raw_export(self, dataset_key, parameter_names, run_id=run_id)


    def _load_run_csv_dataset(self, dataset_key):
        """Fresh-load one export view for an exact database instance."""
        self._require_run_csv_source_current(dataset_key)
        load_kwargs = {}
        if dataset_key.database_identity is not None:
            load_kwargs["expected_database_identity"] = (
                dataset_key.database_identity
            )
        dataset = load_by_guid_read_only(
            dataset_key.guid,
            dataset_key.database_path,
            **load_kwargs,
        )
        try:
            self._require_run_csv_source_current(dataset_key)
        except Exception:
            try:
                close_dataset_connection(dataset)
            finally:
                raise
        return dataset


    def _bind_one_shot_dataset_key(self, dataset_key):
        """Bind compatible first sidecars before an action-owned read."""

        bound_key = bind_dataset_key_to_current_source(dataset_key)
        if bound_key is None:
            raise DatabaseInstanceChangedError(
                "The database or its SQLite sidecars were replaced before qPlot "
                "could open the export view."
            )
        return bound_key


    def _require_run_csv_source_current(self, dataset_key):
        """Reject an export when its captured database instance was replaced."""
        if not self._bound_plot_dataset_key_is_current(dataset_key):
            raise DatabaseInstanceChangedError(
                "The database or its SQLite sidecars were replaced while "
                "qPlot was exporting run data."
            )


    def _handle_run_csv_source_replaced(self, dataset_key):
        """Request replacement recovery without reporting a generic CSV error."""
        reload_if_changed = getattr(
            self,
            "_reload_if_database_instance_changed",
            None,
        )
        if callable(reload_if_changed):
            reload_if_changed(dataset_key.database_path)
        self.show_status(
            "CSV export stopped because the database was replaced; "
            "reloading the source. No CSV was written.",
            5000,
        )


    def _choose_csv_export_filename(self, default_name):
        try:
            destination = choose_export_path(
                self,
                caption="Export Raw Measurement Values as CSV",
                suggested_path=default_name,
                name_filter="CSV files (*.csv)",
                required_suffix=".csv",
                replace_title="Replace CSV File?",
                file_description="CSV file",
            )
        except Exception as err:
            log_exception("CSV export destination rejected", err, __name__)
            self.show_error(
                "CSV Export Failed",
                "qPlot could not safely use the selected CSV destination.",
                str(err),
            )
            return None
        if destination is None:
            self.show_status("CSV export cancelled.", 3000)
            return None
        return destination


    @QtCore.pyqtSlot(str)
    @_trusted_plot_action
    def openPlot(self, guid: str | DatasetKey = None, params: list = None, show: bool = True):
        """
        Opens plot windows for the selected or requested run.

        """
        retained_dataset_key = isinstance(guid, DatasetKey)
        target_path = guid.database_path if retained_dataset_key else None
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                target_path,
                "opening plots",
                ):
            return

        # ``DataSet`` implements truthiness through ``__len__``, which queries
        # its SQLite connection.  A Windows replacement test (and a real
        # replacement race) may have deliberately released that old read-only
        # connection before this requested DatasetKey is invalidated.  Presence
        # of a selected dataset is the relevant check here, not its row count.
        selection = self.run_selection
        selected_guid = selection.guid
        if selection.dataset is None and not guid and not selected_guid:
            self.show_status("Select a run before opening plots.", 5000)
            return

        self.show_status("Opening plots...", 0)

        if isinstance(guid, DatasetKey):
            dataset_key = guid
            guid = dataset_key.guid
        else:
            target_guid = guid or selected_guid or getattr(selection.dataset, "guid", "")
            dataset_key = self._current_dataset_key(target_guid)

        loaded_by_open_plot = False
        try:
            if retained_dataset_key:
                self._ensure_bound_plot_dataset_key_can_be_read(dataset_key)
            else:
                self._ensure_dataset_key_can_be_read(dataset_key)
            if (
                selection.dataset is None
                or selection.dataset_key != dataset_key
            ):
                handle = self._dataset_handle_for_key(dataset_key)
                if handle is None:
                    ds = self._load_dataset(dataset_key)
                    loaded_by_open_plot = True
                else:
                    ds = handle.dataset
            else:
                ds = selection.dataset

            prior_key = dataset_key
            if retained_dataset_key:
                self._ensure_bound_plot_dataset_key_can_be_read(dataset_key)
            else:
                dataset_key = self._bind_plot_dataset_key(dataset_key)
                if dataset_key is None:
                    raise RuntimeError(
                        "The database or its SQLite sidecars changed while "
                        "the plot dataset was being acquired."
                    )
                selection.rebind_dataset_key(ds, prior_key, dataset_key)
                self._plot_target_dataset_key = dataset_key
        except Exception as err:
            if loaded_by_open_plot and "ds" in locals():
                self._close_dataset_if_unowned(
                    ds,
                    context="Unused plot dataset cleanup failed",
                )
            log_exception("Plot run load failed", err, __name__)
            self.show_error("Run Load Failed", "Could not load the selected run.", str(err))
            return

        opened = 0
        skipped = 0
        unsupported = []
        try:
            if not params:
                params = ds.get_parameters()

            for param in params:
                if param.depends_on == "":
                    continue

                depends_on = param.depends_on_
                if len(depends_on) > MAX_VIEWER_DIMENSIONS:
                    unsupported.append(
                        unsupported_plot_message(param.name, depends_on)
                        )
                    continue
                widget = {1: plot1d, 2: plot2d, 3: plot3d}[len(depends_on)]
                skip = False
                for win in self.windows:
                    if (
                        win._dataset_key == dataset_key
                        and win.param == param
                        and isinstance(win, widget)
                    ):
                        skipped += 1
                        skip = True
                        break
                if skip:
                    continue

                self.openWin(
                    widget,
                    ds,
                    param,
                    refrate=refresh_interval_value(self.spinBox),
                    show=show,
                    dataset_key=dataset_key,
                )
                opened += 1

            self.post_admin()

            if opened and show:
                preview = getattr(getattr(self, "infoBox", None), "preview", None)
                request_previews = getattr(preview, "request_guids", None)
                if callable(request_previews):
                    request_previews([dataset_key.guid])

            if opened:
                noun = "plot" if opened == 1 else "plots"
                message = f"Opened {opened} {noun}."
                if unsupported:
                    message += f" Skipped {len(unsupported)} unsupported measurement(s)."
                self.show_status(message, 8000 if unsupported else 5000)
            elif skipped:
                self.show_status("Selected plot windows are already open.", 5000)
            elif unsupported:
                self.show_status(unsupported[0], 10_000)
            else:
                self.show_status("No plottable parameters found for this run.", 5000)

        except Exception as err:
            log_exception("Plot open failed", err, __name__)
            self.show_error("Plot Open Failed", "Could not open plot windows.", str(err))
        finally:
            dataset_is_held = dataset_key in self.dataset_holder or any(
                handle.dataset is ds for handle in self.dataset_holder.values()
            )
            if loaded_by_open_plot and selection.dataset is not ds and not dataset_is_held:
                self._close_dataset_if_unowned(
                    ds,
                    context="Unused plot dataset cleanup failed",
                    )


    @_trusted_plot_action
    def open_param_by_index(self, index: int):
        """
        Open the indexed dependent parameter for the selected run.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="opening a plot",
                ):
            return
        if self.run_selection.dataset is None:
            dataset = self._dataset_for_plot_target()
            if dataset is None:
                return
            dataset_key = self._accepted_plot_target_key(dataset)
            if dataset_key is None:
                self._close_dataset_if_unowned(dataset)
                return
            self._replace_selected_dataset(
                dataset,
                dataset_key,
            )
        action_dataset = self.run_selection.dataset
        try:
            params = dependent_measurement_params(action_dataset)
            if index >= len(params):
                self.show_status(f"Run has no parameter {index + 1}.", 5000)
                return

            self.openPlot(params=[params[index]])
        finally:
            self._release_trusted_action_dataset(action_dataset)


    @QtCore.pyqtSlot(str)
    @_trusted_plot_action
    def open_preview_plot(self, parameter_name):
        """
        Open the plot represented by a double-clicked preview image.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="opening a preview plot",
                ):
            return
        if self.run_selection.dataset is None:
            dataset = self._dataset_for_plot_target()
            if dataset is None:
                return
            dataset_key = self._accepted_plot_target_key(dataset)
            if dataset_key is None:
                self._close_dataset_if_unowned(dataset)
                return
            self._replace_selected_dataset(
                dataset,
                dataset_key,
            )
        action_dataset = self.run_selection.dataset
        try:
            for param in action_dataset.get_parameters():
                if param.name == parameter_name and param.depends_on != "":
                    self.openPlot(params=[param])
                    return

            self.show_status(f"No preview plot found for {parameter_name}.", 5000)
        finally:
            self._release_trusted_action_dataset(action_dataset)


    def open_selected_measurement(self, parameter_name):
        """Materialise the selected run only after an explicit menu action."""
        return self.open_preview_plot(str(parameter_name))


    @QtCore.pyqtSlot(str, str)
    @_trusted_plot_action
    def open_run_preview_plot(self, guid, parameter_name):
        """
        Open the plot represented by a double-clicked run-table preview image.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="opening a preview plot",
                ):
            return
        if not guid:
            self.show_status("Select a run before opening a preview plot.", 5000)
            return

        dataset_key = self._current_dataset_key(guid)
        try:
            selection = self.run_selection
            if (selection.dataset is not None
                    and selection.dataset_key == dataset_key):
                dataset = selection.dataset
            else:
                dataset = self._dataset_for_key(dataset_key)
        except Exception as err:
            log_exception("Preview plot run load failed", err, __name__)
            self.show_error("Run Load Failed", f"Could not load run with GUID {guid}.", str(err))
            return

        try:
            # This explicit thumbnail request survives later row selection.
            # Keep its dataset local so publication cannot replace that newer
            # selection or redirect its preview, statistics and CSV actions.
            for param in dataset.get_parameters():
                if param.name == parameter_name and param.depends_on != "":
                    self.openPlot(guid=guid, params=[param])
                    return
            self.show_status(f"No preview plot found for {parameter_name}.", 5000)
        finally:
            self._close_dataset_if_unowned(
                dataset,
                context="Preview plot dataset cleanup failed",
            )


    @QtCore.pyqtSlot(object, object)
    def add_dropped_previews_to_plot(self, target_win, previews):
        """Add a selection in order, awaiting each run's trusted metadata."""
        sources = tuple((
            DatasetKey(preview["database_path"], preview["guid"])
            if preview.get("database_path") else self._current_dataset_key(preview["guid"]),
            preview["parameter"],
        ) for preview in previews)
        launch_generation = getattr(self, "_plot_launch_generation", 0)

        def add_remaining(index=0, target=target_win):
            while index < len(sources):
                # A volume can replace the receiving window while retaining
                # its overlays. The rest of this drop follows that owner.
                while (replacement_ref := getattr(target, "_preview_drop_replacement", None)) is not None:
                    target = replacement_ref()
                    if target is None:
                        return
                if (getattr(target, "_closed", False)
                        or getattr(self, "_shutdown_started", False)
                        or launch_generation != getattr(self, "_plot_launch_generation", 0)):
                    return
                key, parameter = sources[index]
                if self._defer_trusted_plot_action(
                    key, lambda index=index, target=target: add_remaining(index, target),
                    target_window=target,
                ):
                    return
                self.add_dropped_preview_to_plot(target, key, parameter)
                index += 1

        add_remaining()


    @QtCore.pyqtSlot(object, object, str)
    def add_dropped_preview_to_plot(self, target_win, source_identity, parameter_name):
        """
        Add a run-table preview to the plot it was dropped onto.

        """
        # The plot is normally in front of the main window when a drop occurs.
        # Keep its toolbar in sync with the main-window feedback produced by
        # ``add_trace_to_plot`` so a post-drop rejection is visible where the
        # user performed the action.
        previous_target = getattr(self, "_preview_drop_feedback_window", None)
        self._preview_drop_feedback_window = target_win
        try:
            return self.add_trace_to_plot(
                target_win,
                source_identity,
                parameter_name,
                axes_from_drop=True,
            )
        finally:
            self._preview_drop_feedback_window = previous_target


    @_trusted_plot_action
    def add_trace_to_plot(self, target_win, source_identity, parameter_name, param=None,
                          *, axes_from_drop=False):
        """
        Add a compatible parameter to an existing plot.

        The historical method name remains the entry point used by run-table
        menus and preview drops. Heatmap targets dispatch to the corresponding
        layer workflow; line targets retain the existing secondary-trace path.

        """
        source_path = (
            source_identity.database_path
            if isinstance(source_identity, DatasetKey)
            else None
        )
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                source_path,
                "adding a preview trace",
                ):
            return False
        if target_win is None or not (
            hasattr(target_win, "option_boxes") or getattr(target_win, "operation_kind", None) == "plot2d"
        ):
            self.show_status("Drop traces onto a compatible line plot.", 5000)
            return False

        if isinstance(source_identity, DatasetKey):
            source_key = source_identity
        else:
            source_key = self._current_dataset_key(source_identity)
        source_guid = source_key.guid
        if param is None:
            try:
                param = self._parameter_from_key(source_key, parameter_name)
            except Exception as err:
                log_exception("Trace source run load failed", err, __name__)
                self.show_error(
                    "Run Load Failed",
                    f"Could not load run with GUID {source_guid}.",
                    str(err),
                )
                return False

        if param is None or not getattr(param, "depends_on", ""):
            self.show_status(f"No preview plot found for {parameter_name}.", 5000)
            return False

        if len(getattr(param, "depends_on_", ())) in (2, 3):
            return self.add_heatmap_to_plot(
                target_win, source_key, parameter_name, param=param,
                axes_from_drop=axes_from_drop or getattr(target_win, "operation_kind", None) == "plot1d",
            )
        if getattr(target_win, "operation_kind", None) == "plot2d":
            axes_from_drop = True
        if len(getattr(param, "depends_on_", ())) != 1:
            self.show_status("Only 1D measurements can be added as traces.", 5000)
            return False

        if not axes_from_drop and tuple(param.depends_on_) != tuple(target_win.param.depends_on_):
            self.show_status(
                f"Cannot add {parameter_name}; the plot axes do not match.",
                5000,
            )
            return False

        from_win = self._plot_window_for_param(source_key, param)
        if from_win == target_win:
            self.show_status(f"Skipped {target_win.label}; source and target are the same.", 5000)
            return False

        if from_win is None:
            from_win = self._open_hidden_trace_window(source_key, param, target_win)
            if from_win is None:
                return False

        if axes_from_drop:
            try:
                if target_win._has_trace_window(from_win):
                    self.show_status(f"Skipped {parameter_name}; that trace is already shown.", 5000)
                    return False
                plan = plan_drop_axes(target_win, from_win)
                return plan.approve(target_win, from_win) and target_win.add_preview_trace(from_win, plan)
            finally:
                if not getattr(from_win, "visible", False):
                    from_win.close()

        self.get_1d_wins(target_win)
        if target_win.option_boxes[-1].isEnabled():
            box = target_win.option_boxes[-1]
        else:
            target_win.add_option_box()
            box = target_win.option_boxes[-1]

        source_trace_key = getattr(from_win, "_trace_key", from_win.label)
        index = _combo_index_for_data(box.option_box, source_trace_key)
        if index < 0:
            index = box.option_box.findText(from_win.label)
        if index < 0:
            self.show_status(
                f"Cannot add {parameter_name}; it is already shown or incompatible.",
                5000,
            )
            if not from_win.visible:
                from_win.close()
            return False

        box.option_box.setCurrentIndex(index)
        if not getattr(from_win, "visible", False):
            from_win.close()
        return True


    def _trace_candidates_for_plot(self, target_win):
        """Return loaded-database 1D measurements compatible with a plot."""

        target_axes = tuple(
            getattr(getattr(target_win, "param", None), "depends_on_", ())
        )
        if len(target_axes) not in (1, 2, 3):
            return []

        run_list = getattr(self, "RunList", None)
        all_run_metadata = getattr(run_list, "all_run_metadata", None)
        if not callable(all_run_metadata):
            return []

        candidates = []
        primary_trace_key = TraceKey(target_win._dataset_key, target_win.param.name)
        for run_id, metadata in all_run_metadata().items():
            axes = tuple(metadata.get("sweep_parameters") or ())
            dimensions = preview_placeholder_dimensions(metadata)
            guid = metadata.get("guid")
            if not guid:
                continue
            source_key = self._current_dataset_key(guid)
            for index, parameter_name in enumerate(metadata.get("measure_parameters") or ()):
                dimension = dimensions[index] if index < len(dimensions) else None
                if (dimension if dimension is not None else len(axes)) != 1:
                    continue
                trace_key = TraceKey(source_key, parameter_name)
                if (
                    trace_key == primary_trace_key
                    or trace_key in getattr(target_win, "lines", {})
                ):
                    continue
                candidates.append((f"ID:{run_id} {parameter_name}", trace_key))
        return candidates


    def _heatmap_candidates_for_plot(self, target_win):
        """Return eligible 2D and 3D measurements from the loaded database."""

        target_axes = tuple(
            getattr(getattr(target_win, "param", None), "depends_on_", ())
        )
        if len(target_axes) not in (1, 2, 3):
            return []

        run_list = getattr(self, "RunList", None)
        all_run_metadata = getattr(run_list, "all_run_metadata", None)
        if not callable(all_run_metadata):
            return []

        candidates = []
        primary_key = TraceKey(target_win._dataset_key, target_win.param.name)
        plotted = getattr(target_win, "heatmaps", {})
        for run_id, metadata in all_run_metadata().items():
            axes = tuple(metadata.get("sweep_parameters") or ())
            dimensions = preview_placeholder_dimensions(metadata)
            guid = metadata.get("guid")
            if not guid:
                continue
            source_key = self._current_dataset_key(guid)
            for index, parameter_name in enumerate(metadata.get("measure_parameters") or ()):
                dimension = dimensions[index] if index < len(dimensions) else None
                dimension = dimension if dimension is not None else len(axes)
                if dimension not in (2, 3) or (dimension == 3 and isinstance(target_win, plot3d)):
                    continue
                heatmap_key = TraceKey(source_key, parameter_name)
                if heatmap_key == primary_key or heatmap_key in plotted:
                    continue
                candidates.append(
                    (f"ID:{run_id} {parameter_name}", heatmap_key)
                )
        return candidates


    @_trusted_plot_action
    def add_heatmap_to_plot(
            self,
            target_win,
            source_identity,
            parameter_name,
            param=None,
            *,
            axes_from_drop=False,
            ):
        """Add a heatmap layer, or rebuild the composition with its own volume."""

        source_path = (
            source_identity.database_path
            if isinstance(source_identity, DatasetKey)
            else None
        )
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                source_path,
                "adding a preview heatmap",
                ):
            return False

        add_heatmap = getattr(target_win, "add_heatmap", None)
        if (
                target_win is None
                or getattr(target_win, "operation_kind", None) not in (
                    {"plot1d", "plot2d"} if axes_from_drop else {"plot2d"}
                )
                or not callable(add_heatmap)
                ):
            self.show_status("Drop heatmaps onto a compatible heatmap plot.", 5000)
            return False

        if isinstance(source_identity, DatasetKey):
            source_key = source_identity
        else:
            source_key = self._current_dataset_key(source_identity)
        source_guid = source_key.guid

        if param is None:
            try:
                param = self._parameter_from_key(source_key, parameter_name)
            except Exception as err:
                log_exception("Heatmap source run load failed", err, __name__)
                self.show_error(
                    "Run Load Failed",
                    f"Could not load run with GUID {source_guid}.",
                    str(err),
                )
                return False

        if param is None or not getattr(param, "depends_on", ""):
            self.show_status(f"No preview plot found for {parameter_name}.", 5000)
            return False

        source_axes = tuple(getattr(param, "depends_on_", ()))
        target_axes = tuple(getattr(target_win.param, "depends_on_", ()))
        if len(source_axes) == 3:
            if isinstance(target_win, plot3d):
                self.show_status("Each plot window can contain only one 3D measurement.", 5000)
                return False
            return promote_plot_source(self, target_win, [], volume=(source_key, param)) is not None
        if isinstance(target_win, plot3d):
            axes_from_drop = True
        if len(source_axes) != 2:
            self.show_status("Only 2D measurements can be added as heatmaps.", 5000)
            return False
        if not axes_from_drop and (len(target_axes) != 2 or set(source_axes) != set(target_axes)):
            self.show_status(
                f"Cannot add {parameter_name}; the heatmap axes do not match.",
                5000,
            )
            return False

        source_trace_key = TraceKey(source_key, param.name)
        heatmaps = getattr(target_win, "heatmaps", {})
        if source_trace_key in heatmaps:
            self.show_status(
                f"Skipped {parameter_name}; that heatmap is already shown.",
                5000,
            )
            return False
        if source_trace_key == getattr(target_win, "_trace_key", None):
            self.show_status(
                f"Skipped {target_win.label}; source and target are the same.",
                5000,
            )
            return False

        from_win = self._plot_window_for_param(
            source_key,
            param,
            operation_kind="plot2d",
            )
        if from_win == target_win:
            self.show_status(
                f"Skipped {target_win.label}; source and target are the same.",
                5000,
            )
            return False

        if from_win is None:
            from_win = self._open_hidden_trace_window(source_key, param, target_win)
            if from_win is None:
                return False

        _axis_order, compatibility_error = _heatmap_layer_compatibility(
            target_win,
            from_win,
        )
        if not axes_from_drop and compatibility_error is not None:
            if compatibility_error == "the displayed value units do not match":
                compatibility_error += (
                    f" (source: {window_display_unit(from_win) or 'unitless'};"
                    f" target: {window_display_unit(target_win) or 'unitless'})"
                )
            self.show_status(
                f"Cannot add {parameter_name}; {compatibility_error}.",
                5000,
            )
            if not getattr(from_win, "visible", False):
                from_win.close()
            return False

        try:
            if axes_from_drop:
                plan = plan_drop_axes(target_win, from_win)
                if not plan.approve(target_win, from_win):
                    return False
                added = bool(add_heatmap(from_win, axis_plan=plan))
            else:
                added = bool(add_heatmap(from_win))
        except Exception as err:
            log_exception("Heatmap layer construction failed", err, __name__)
            self.show_error(
                "Heatmap Add Failed",
                f"Could not add {parameter_name} to the heatmap.",
                str(err),
            )
            added = False
        finally:
            if not getattr(from_win, "visible", False):
                from_win.close()

        if not added:
            self.show_status(
                f"Cannot add {parameter_name}; it is already shown or incompatible.",
                5000,
            )
            return False

        sync_layer_views = getattr(
            target_win,
            "_sync_secondary_heatmap_view_ranges",
            None,
        )
        if callable(sync_layer_views):
            sync_layer_views()

        self.show_status(f"Added {from_win.label} to {target_win.label}.", 3000)
        return True


    def _parameter_from_guid(self, guid, parameter_name):
        return self._parameter_from_key(self._current_dataset_key(guid), parameter_name)


    def _parameter_from_key(self, dataset_key, parameter_name):
        ds = self._dataset_for_key(dataset_key)
        try:
            return self._measurement_param_by_name(ds, parameter_name)
        finally:
            self._close_dataset_if_unowned(
                ds,
                context="Parameter lookup dataset cleanup failed",
                )


    def _measurement_param_by_name(self, dataset, parameter_name):
        for param in dataset.get_parameters():
            if param.name == parameter_name:
                return param
        return None


    def _dataset_for_guid(self, guid):
        return self._dataset_for_key(self._current_dataset_key(guid))


    def _dataset_for_key(self, dataset_key):
        handle = self._dataset_handle_for_key(dataset_key)
        if handle is not None:
            return handle.dataset
        return self._load_dataset(dataset_key)


    def _plot_window_for_param(self, dataset_key, param, operation_kind=None):
        for win in self.windows:
            try:
                window_kind = getattr(
                    win,
                    "operation_kind",
                    win.__class__.__name__,
                    )
                if (
                        win._dataset_key == dataset_key
                        and win.param.name == param.name
                        and (
                            operation_kind is None
                            or window_kind == operation_kind
                            )
                        ):
                    return win
            except AttributeError:
                continue
        return None


    def _open_hidden_trace_window(self, source_key, param, target_win):
        before = set(id(win) for win in self.windows)
        self.openPlot(guid=source_key, params=[param], show=False)

        for win in reversed(self.windows):
            if id(win) in before:
                continue
            try:
                if win._dataset_key == source_key and win.param.name == param.name:
                    return win
            except AttributeError:
                continue

        self.show_status(f"Could not prepare {param.name} for adding to the plot.", 5000)
        return None


    def _selected_measurement_params(self, dataset, measurement):
        """
        Returns the measurement parameters requested by the Measurement field.

        """
        params = dependent_measurement_params(dataset)
        names = self._selected_measurement_names(
            tuple(param.name for param in params),
            dataset.run_id,
            measurement,
        )
        if names is None:
            return None
        selected_names = set(names)
        return [param for param in params if param.name in selected_names]


    def _selected_measurement_names(self, parameter_names, run_id, measurement):
        """Apply the submitted selector to immutable parameter names."""
        if measurement in ("", "*"):
            return tuple(parameter_names)

        try:
            index = int(measurement)
        except ValueError:
            self.show_status("Measurement must be a number or *.", 5000)
            return None

        if index < 1 or index > len(parameter_names):
            self.show_status(
                f"Run {run_id} has no measurement {index}.",
                5000,
            )
            return None

        return (parameter_names[index - 1],)


    def _run_csv_export_request(self):
        """Capture the raw export selector without synchronous database reads."""
        from ._run_csv_export import run_export_request

        return run_export_request(self)


    def _run_metadata_for_id(self, run_id):
        """Return already-loaded run metadata without opening SQLite."""
        run_list = getattr(self, "RunList", None)
        all_run_metadata = getattr(run_list, "all_run_metadata", None)
        if not callable(all_run_metadata):
            return {}
        runs = all_run_metadata()
        metadata = runs.get(run_id)
        if metadata is None:
            metadata = runs.get(str(run_id))
        return dict(metadata or {})


    def _measurement_params_by_names(self, dataset, parameter_names):
        """Resolve captured measurement names against a freshly loaded run."""
        parameters = {
            param.name: param for param in exportable_measurement_params(dataset)
        }
        resolved = []
        for name in parameter_names:
            param = parameters.get(name)
            if param is None:
                raise ValueError(
                    f"Measurement parameter {name!r} is not exportable in the "
                    "freshly loaded run."
                )
            resolved.append(param)
        return resolved


    def _dataset_for_plot_target(self):
        """
        Loads the dataset requested by the Run field.

        """
        if not PlotActionsMixin._generation_gate_allows_action(
                self,
                operation="loading the selected run",
                ):
            return None
        if not self.fileTextbox.text():
            self.show_status("Load a database before plotting or exporting.", 5000)
            return None

        if self.run_selection.run_id is None:
            self.show_status("Enter a Run ID before plotting or exporting.", 5000)
            return None

        reload_if_changed = getattr(
            self,
            "_reload_if_database_instance_changed",
            None,
        )
        if callable(reload_if_changed) and reload_if_changed(self.fileTextbox.text()):
            self.show_status(
                "Database was replaced; reloading before opening the run.",
                5000,
            )
            return None

        run_id = self.run_selection.run_id
        metadata = self._run_metadata_for_id(run_id)
        guid = metadata.get("guid")
        if not guid:
            self.show_status(
                f"Run ID {run_id} is not available in the loaded database.",
                5000,
            )
            return None
        dataset_key = self._current_dataset_key(str(guid))
        self._plot_target_dataset_key = None
        try:
            dataset = self._load_dataset(dataset_key)
            if getattr(dataset, "guid", None) != dataset_key.guid or int(
                    getattr(dataset, "run_id", -1)
                    ) != int(run_id):
                self._close_dataset_if_unowned(dataset)
                raise RuntimeError(
                    "The selected GUID did not resolve to the requested run ID."
                )
            self._plot_target_dataset_key = dataset_key
            return dataset
        except DatabaseInstanceChangedError:
            if callable(reload_if_changed):
                reload_if_changed(self.fileTextbox.text())
            self.show_status(
                "Database was replaced; reloading before opening the run.",
                5000,
            )
            return None
        except Exception as error:
            if not self._dataset_key_is_current(dataset_key):
                if callable(reload_if_changed):
                    reload_if_changed(self.fileTextbox.text())
                self.show_status(
                    "Database was replaced; reloading before opening the run.",
                    5000,
                )
                return None
            log_exception("Run ID load failed", error, __name__)
            self.show_error(
                "Run Load Failed",
                f"Could not load Run ID {self.run_selection.run_id}.",
                str(error),
            )
            return None


    def _accepted_plot_target_key(self, dataset):
        """Bind first sidecars and recheck before plot UI publication."""

        dataset_key = getattr(self, "_plot_target_dataset_key", None)
        if not isinstance(dataset_key, DatasetKey) or dataset_key.guid != str(
                getattr(dataset, "guid", "")
                ):
            dataset_key = self._current_dataset_key(str(dataset.guid))
        try:
            bound_key = PlotActionsMixin._bind_plot_dataset_key(self, dataset_key)
        except RuntimeError as error:
            self.show_error("Run Load Failed", "Could not load the selected run.", str(error))
            return None
        if bound_key is not None:
            self._plot_target_dataset_key = bound_key
            return bound_key
        self.show_status(
            "Database was replaced; reloading before opening the run.",
            5000,
        )
        return None


    def _measurement_dataframe(self, dataset, params):
        """Read and assemble each selected measurement before reading the next."""
        def measurement_columns():
            for param in params:
                param_data = parameter_data_for_export(dataset, param.name)
                yield param.name, csv_scalar_columns(param_data, param.name)

        return csv_dataframe(measurement_columns(), prefix_columns=len(params) > 1)


    def _default_export_filename(self, dataset, params):
        """
        Returns a default CSV export path.

        """
        database_folder = os.path.dirname(self.fileTextbox.text())
        measurement = "all" if len(params) != 1 else params[0].name
        filename = self._safe_filename(f"run_{dataset.run_id}_{measurement}.csv")
        filename = csv_filename(
            getattr(self, "config", None), filename,
            guid=getattr(dataset, "guid", None),
            captured_run_id=getattr(dataset, "captured_run_id", None),
        )
        return os.path.join(database_folder or os.getcwd(), filename)


    def _default_run_csv_export_filename(
            self,
            dataset_key,
            parameter_names,
            *,
            run_id=None,
            ):
        """Return a CSV suggestion from a captured export request."""
        if run_id is None:
            run_list = getattr(self, "RunList", None)
            run_id_for_guid = getattr(run_list, "run_id_for_guid", None)
            if callable(run_id_for_guid):
                run_id = run_id_for_guid(dataset_key.guid)
        run_identifier = dataset_key.guid if run_id is None else run_id
        measurement = (
            "all" if len(parameter_names) != 1 else parameter_names[0]
        )
        filename = self._safe_filename(
            f"run_{run_identifier}_{measurement}.csv"
        )
        metadata = PlotActionsMixin._run_metadata_for_guid(self, dataset_key.guid)
        filename = csv_filename(
            getattr(self, "config", None), filename,
            guid=dataset_key.guid, captured_run_id=metadata.get("captured_run_id"),
        )
        database_folder = os.path.dirname(dataset_key.database_path)
        return os.path.join(database_folder or os.getcwd(), filename)


    def _default_preview_export_filename(self, dataset_key, parameter_name):
        """Return a preview destination suggestion without opening its dataset."""
        run_id = None
        run_list = getattr(self, "RunList", None)
        run_id_for_guid = getattr(run_list, "run_id_for_guid", None)
        if callable(run_id_for_guid):
            run_id = run_id_for_guid(dataset_key.guid)

        selected_key = self.run_selection.dataset_key
        selected_dataset = self.run_selection.dataset
        if run_id is None and selected_key == dataset_key and selected_dataset is not None:
            run_id = getattr(selected_dataset, "run_id", None)

        run_identifier = dataset_key.guid if run_id is None else run_id
        filename = self._safe_filename(
            f"run_{run_identifier}_{parameter_name}.csv",
        )
        metadata = PlotActionsMixin._run_metadata_for_guid(self, dataset_key.guid)
        filename = csv_filename(
            getattr(self, "config", None), filename,
            guid=dataset_key.guid, captured_run_id=metadata.get("captured_run_id"),
        )
        database_folder = os.path.dirname(dataset_key.database_path)
        return os.path.join(database_folder or os.getcwd(), filename)


    def _safe_filename(self, filename):
        """
        Replaces path-hostile characters in a suggested filename.

        """
        return suggested_export_filename(filename)


    @QtCore.pyqtSlot(object)
    def add_ds_at(self, dataset_key: DatasetKey, ds=None):
        """
        Tracks a dataset used by one or more plot windows.

        """
        self._ensure_bound_plot_dataset_key_can_be_read(dataset_key)
        handle = self._dataset_handle_for_key(dataset_key)
        if handle is None:
            ds = self._load_dataset(dataset_key) if ds is None else ds
            assert ds.guid == dataset_key.guid

            if not self._bound_plot_dataset_key_is_current(dataset_key):
                self._close_dataset_if_unowned(
                    ds,
                    context="Replaced database dataset cleanup failed",
                )
                raise RuntimeError(
                    "The database was replaced while its dataset was being acquired."
                )
            dataset_registry(self).add(dataset_key, ds)
        else:
            handle.retain()


    @QtCore.pyqtSlot(object)
    def remove_ds_at(self, dataset_key: DatasetKey):
        """
        Decreases the user count for a cached plot dataset.

        """
        if not dataset_registry(self).release(
            dataset_key, lambda: self.config.get(DEL_GRACE_PERIOD_KEY),
        ):
            self.show_status("Trying to remove dataset that does not exist.", 5000)


    def _current_dataset_key(self, guid: str) -> DatasetKey:
        database_path = self.fileTextbox.text()
        loaded_instance = getattr(self, "_loaded_database_instance", None)
        if (
                isinstance(loaded_instance, DatabaseInstance)
                and loaded_instance.logical_path
                == logical_database_path(database_path)
                ):
            return DatasetKey(
                loaded_instance.logical_path,
                guid,
                loaded_instance.identity,
                loaded_instance.resolved_path,
                sidecar_identities=loaded_instance.sidecar_identities,
            )
        return DatasetKey(database_path, guid)


    def _load_dataset(self, dataset_key: DatasetKey):
        self._ensure_dataset_key_can_be_read(dataset_key)

        prepared = getattr(self, "_trusted_plot_ready", {}).get(dataset_key)
        if prepared is not None:
            return prepared
        if getattr(self, "_database_access_mode", None) == TRUSTED_LIVE_MODE:
            handle = self._dataset_handle_for_key(dataset_key)
            if handle is not None:
                return handle.dataset
            raise RuntimeError("Trusted plot metadata must be requested asynchronously.")

        try:
            load_kwargs = {}
            if dataset_key.database_identity is not None:
                load_kwargs["expected_database_identity"] = (
                    dataset_key.database_identity
                )
            dataset = load_by_guid_read_only(
                dataset_key.guid,
                dataset_key.database_path,
                **load_kwargs,
            )
        except Exception:
            # A replacement can race the check above. The read layer rejects
            # that identity change without consuming its sidecar; this second
            # check starts MainWindow's replacement reload when applicable.
            self._ensure_dataset_key_can_be_read(dataset_key)
            raise
        try:
            self._ensure_dataset_key_can_be_read(dataset_key)
        except Exception:
            try:
                close_dataset_connection(dataset)
            finally:
                raise
        return dataset


    def post_admin(self):
        """
        Updates the plot windows' internal track of other open windows.

        """
        for item in self.windows:
            if isinstance(item, (plot1d, plot2d)):
                self.get_1d_wins(item)


    def get_1d_wins(self, win):
        """
        Finds compatible 1D plot windows for adding secondary traces to win.

        """
        wins = []

        for item in self.windows:
            try:
                compatible = _subplot_axis_order(
                    win.axis_options,
                    item.axis_options,
                    source_is_cut=(
                        getattr(item, "operation_kind", item.__class__.__name__)
                        == "sweeper"
                        ),
                    shared_parameter=_subplot_shared_parameter(win),
                    )
                if (getattr(item, "operation_kind", item.__class__.__name__) in {"plot1d", "sweeper"}
                        and compatible is not None and not _plot_has_trace_window(win, item)):
                    wins.append(item)
            except (AttributeError, RuntimeError):
                continue

        win.update_line_picker(wins)
