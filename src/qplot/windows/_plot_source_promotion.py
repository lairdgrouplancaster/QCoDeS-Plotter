"""Rebuild a composition when adding a volume or removing its primary source."""

from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal
from weakref import ref

from PyQt6 import QtWidgets as qtw

from ._plot1d_traces import TraceStyle
from ._plot2d_layers import DEFAULT_OVERLAY_OPACITY, HeatmapStyle
from ._plot_appearance import PlotEntry
from ._plot_axes import displayed_axis_names
from ._plot_drop_axes import DropAxisPlan, approved_drop_axes, heatmap_colour_source
from ._plot_title import inherit_plot_title
from ._refresh_interval import refresh_interval_value
from ._signal_blocking import blocked_signals

if TYPE_CHECKING:
    from ._axis_edit_session import AxisEditSession
    from ._mixed_plots import MixedPlotMixin


@dataclass(frozen=True, slots=True)
class _DatasetAppearance:
    kind: Literal["trace", "heatmap"]
    key: Any
    source: Any
    plan: DropAxisPlan
    style: TraceStyle | HeatmapStyle


def _source_order(owner: "MixedPlotMixin", kind: str, key: Any) -> tuple[str, str]:
    if owner.is_primary(kind, key):
        return "x", "y"
    item = (owner.lines if kind == "trace" else owner.heatmaps)[key]
    return item.source_axis_order() or ("x", "y")


def _remaining_datasets(
    owner: "MixedPlotMixin", selected: Collection[PlotEntry],
) -> list[_DatasetAppearance]:
    datasets = []
    for kind, key in owner.plot_item_order:
        if (kind, key) in selected:
            continue
        style = owner.dataset_style(kind, key)
        override = getattr(owner.heatmaps[key], "colour_unit_override", None) if kind == "heatmap" else None
        plan = DropAxisPlan(_source_order(owner, kind, key), style.x_axis, style.y_axis, (), override)
        datasets.append(_DatasetAppearance(kind, key, owner.plot_source(kind, key), plan, style))
    return datasets


def source_promotion_operation_error(
    source: Any, axis_order: tuple[str, ...],
) -> str | None:
    """A line's Y-only operations cannot be preserved on its displayed X axis."""
    if source.operation_kind != "plot1d" or axis_order != ("y", "x"):
        return None
    if source.oper_widget.has_enabled_operations():
        return (
            "Swap this plot's X/Y axes before removing its primary dataset; "
            "the remaining transposed trace has data operations that must keep "
            "their original axis."
        )
    return None


def _copy_window_layout(owner: Any, replacement: Any) -> None:
    for window in (owner, replacement):
        for widget_type in (qtw.QDockWidget, qtw.QToolBar):
            for widget in window.findChildren(widget_type):
                widget.setObjectName(f"{widget_type.__name__}:{widget.windowTitle()}")
    replacement.restoreState(owner.saveState())
    replacement.setGeometry(owner.geometry())
    inherit_plot_title(owner, replacement)


def can_promote_plot_source(source: Any) -> bool:
    """Live cuts require their original controls, even when rendered as lines."""
    return (source.operation_kind in {"plot1d", "plot2d"}
            and not getattr(source, "_requires_volume_source", False))


@dataclass(frozen=True, slots=True)
class RemovalPlan:
    replacement: PlotEntry | None = None
    error: str | None = None


def plan_removal(owner: "MixedPlotMixin", selected: Collection[PlotEntry]) -> RemovalPlan:
    """Use the bottom full source. Never silently bypass incompatible operations."""
    removed = set(selected)
    if not removed or not removed <= set(owner.plot_item_order):
        return RemovalPlan(error="Select a dataset in this plot to remove it.")
    if len(removed) == len(owner.plot_item_order):
        return RemovalPlan(error="Keep at least one dataset in this plot.")
    if not any(owner.is_primary(*entry) for entry in removed):
        return RemovalPlan()
    for entry in reversed(owner.plot_item_order):
        if entry in removed:
            continue
        source = owner.plot_source(*entry)
        if can_promote_plot_source(source):
            error = source_promotion_operation_error(source, _source_order(owner, *entry))
            return RemovalPlan(entry, error)
    return RemovalPlan(error="Keep a full line or heatmap dataset in this plot; cuts cannot be its primary source.")


def _restore_source_controls(replacement: Any, primary: _DatasetAppearance) -> None:
    """Restore operations and axis choices from the selected source."""
    source = primary.source
    replacement.oper_widget.restore_state(source.oper_widget.capture_state(
        transpose=primary.plan.axis_order == ("y", "x"),
    ))
    order = primary.plan.axis_order
    axis_options = displayed_axis_names(source)
    for dimension, source_axis in zip(("x", "y"), order, strict=True):
        combo = replacement.axis_dropdown[dimension]
        with blocked_signals(combo):
            combo.setCurrentText(axis_options[source_axis])
    replacement._axis_selection = replacement.axis_options


def _restore_datasets(
    owner: "MixedPlotMixin",
    replacement: Any,
    datasets: list[_DatasetAppearance],
    primary: _DatasetAppearance,
) -> None:
    """Rebuild in registry order so the colour reference precedes its peers."""
    reference = heatmap_colour_source(owner)
    priority = {key: index for index, key in enumerate(owner.heatmap_keys)}
    remapped: dict[PlotEntry, PlotEntry] = {}
    # Preserve the existing bottom-up trace construction. The heatmap
    # registry also defines which units a dropped layer was approved against.
    traces = [item for item in reversed(datasets) if item.kind == "trace"]
    heatmaps = sorted(
        (item for item in datasets if item.kind == "heatmap"),
        key=lambda item: priority.get(item.key, -1),
    )
    for dataset in (*traces, *heatmaps):
        key = dataset.key
        if dataset is primary:
            key = replacement.label if dataset.kind == "trace" else replacement._primary_heatmap_key
        elif dataset.kind == "trace":
            replacement.add_preview_trace(dataset.source, dataset.plan)
            key = replacement._window_trace_key(dataset.source)
        else:
            plan = dataset.plan
            approval = primary.plan.colour_unit_override
            if dataset.source is reference and approval is not None:
                # The approved pair has exchanged roles. No other mismatch
                # inherits the approval, including subsequent unit changes.
                plan = replace(plan, colour_unit_override=(approval[1], approval[0]))
            replacement.add_heatmap(dataset.source, axis_plan=plan)
        if isinstance(dataset.style, TraceStyle):
            replacement.set_trace_style(key, dataset.style)
        else:
            replacement.set_heatmap_style(key, dataset.style)
        remapped[dataset.kind, dataset.key] = dataset.kind, key
    replacement.restore_drawing_order([remapped[item.kind, item.key] for item in datasets])


def _restore_display(owner: Any, replacement: Any) -> None:
    """Restore rendering and view settings before rebuilding derived curves.

    Averages depend on the final layer mappings and viewport. Trace limits
    follow averaging because they count generated curves as well as sources.
    """
    # Keep the retained curves' rendering choices, including settings the
    # user may have temporarily disabled. Copy individual controls rather
    # than PlotItem state, which would also replace axis ownership/views.
    for name in ("downsampleSpin", "alphaSlider", "gridAlphaSlider", "maxTracesSpin"):
        getattr(replacement.plot.ctrl, name).setValue(getattr(owner.plot.ctrl, name).value())
    for name in (
            "subtractMeanCheck", "phasemapCheck", "fftCheck", "derivativeCheck",
            "downsampleCheck", "autoDownsampleCheck", "subsampleRadio",
            "meanRadio", "peakRadio", "clipToViewCheck", "alphaGroup",
            "autoAlphaCheck", "xGridCheck", "yGridCheck",
            ):
        getattr(replacement.plot.ctrl, name).setChecked(getattr(owner.plot.ctrl, name).isChecked())
    replacement.inherit_plot_display(owner)
    # Rebuild averages only after the surviving curves have their final
    # mapping and viewport; never transfer the old generated average.
    replacement.plot.ctrl.averageGroup.setChecked(owner.plot.ctrl.averageGroup.isChecked())
    # Native trace limits include generated averages. Restore them only
    # after those curves exist, retaining the same visibility semantics.
    for name in ("forgetTracesCheck", "maxTracesCheck"):
        getattr(replacement.plot.ctrl, name).setChecked(getattr(owner.plot.ctrl, name).isChecked())


def promote_plot_source(
    main: Any, owner: Any, selected: list[PlotEntry], *, volume=None,
    preview: "AxisEditSession | None" = None,
) -> Any:
    """Rebuild the source-specific controls and release the old plot owner.

    Construct the replacement before closing the old owner, so every surviving
    dataset stays retained and a construction failure leaves the plot intact.
    A newly added volume owns its controls and keeps all existing datasets as
    overlays. Removing it promotes an ordinary source, removing slice controls.
    """
    primary = None
    if volume is None:
        removal = plan_removal(owner, selected)
        if removal.error:
            raise ValueError(removal.error)
        if removal.replacement is None:
            raise ValueError("Select the primary dataset to replace its source.")
        datasets = _remaining_datasets(owner, selected)
        primary = next(item for item in datasets if (item.kind, item.key) == removal.replacement)
    source = primary.source if primary is not None else None
    accepted = source.displayed_operations if source is not None else None
    restoring = accepted is not None and bool(accepted.entries)
    if source is not None and accepted is not None and source.oper_widget.applied_state != accepted:
        raise ValueError("Wait for the source axes and processing to finish updating before promotion.")
    dialog = owner.__dict__.get("_plot_appearance_dialog")
    show_dialog = dialog is not None and dialog.isVisible()
    dialog_geometry = dialog.saveGeometry() if show_dialog else None
    replacement = None

    def still_open(window: "MixedPlotMixin") -> bool:
        if window not in main.windows:
            return False
        if owner not in main.windows or (preview is not None and not preview.accepts_addition(owner)):
            window.close()
            return False
        return True

    def place_replacement(_main: Any, window: Any) -> None:
        # A nested event loop can open other windows. Keep the exact window
        # being placed and leave the normal tiling cursor alone.
        nonlocal replacement
        replacement = window
        _copy_window_layout(owner, window)

    try:
        if volume is None:
            assert source is not None
            widget, key = type(source), source.dataset_key
            # Detached plots must start with their original snapshot, before
            # any later operations restored by _restore_source_controls.
            frozen_args = getattr(source, "_frozen_plot_args", None)
            args = frozen_args() if frozen_args is not None else (source.param,)
        else:
            from .plot3d import plot3d
            widget, (key, param) = plot3d, volume
            args = (param,)
        main.openWin(widget, key, *args,
                     refrate=refresh_interval_value(owner.spinBox), show=True, place=place_replacement,
                     defer_initial_load=restoring)
        if replacement is None or not still_open(replacement):
            return None
        replacement.snap_to_trace_action.setChecked(owner.snap_to_trace_action.isChecked())
        if volume is not None:
            plan = approved_drop_axes(owner, replacement)
            if not still_open(replacement):
                return None
            if plan is None:
                replacement.close()
                return None
            primary = _DatasetAppearance(
                "heatmap", replacement._primary_heatmap_key, replacement, plan,
                HeatmapStyle(plan.x_side, plan.y_side, DEFAULT_OVERLAY_OPACITY, True),
            )
            # Other pending additions can finish inside the axis warning.
            datasets = [primary, *_remaining_datasets(owner, selected)]
        assert primary is not None
        _restore_source_controls(replacement, primary)
        _restore_datasets(owner, replacement, datasets, primary)
        _restore_display(owner, replacement)
        if volume is not None and not replacement.uses_automatic_colour_limits:
            replacement.lock_displayed_colour_limits()
        if restoring:
            assert source is not None
            # Keep the old composition and all of its leases until the
            # replacement actually publishes the restored calculation.
            expected = replacement.oper_widget.applied_state
            launched = replacement.load_data(wait_on_thread=True)
            if not still_open(replacement):
                return None
            if (not launched or replacement.displayed_operations != expected
                    or source.displayed_operations != accepted):
                raise ValueError(
                    "The processed source could not be restored. The original plot has been kept."
                )
        else:
            replacement.refreshWindow(force=True)
        if not still_open(replacement):
            return None
    except Exception:
        if replacement is not None and replacement in main.windows:
            replacement.close()
        raise
    if preview is not None and not preview.finishing:
        owner._preview_drop_replacement = ref(replacement)
        dialog.adopt_preview(replacement)
        replacement.show()
        return replacement
    with owner.pause_following_range_links(replacement=replacement):
        if not owner.close():
            replacement.close()
            return None
    if replacement not in main.windows:
        return None
    owner._preview_drop_replacement = ref(replacement)
    replacement.show()
    if show_dialog:
        replacement.open_plot_appearance_dialog().restoreGeometry(dialog_geometry)
    return replacement
