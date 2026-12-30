"""Completed plot data handed from processing workers to GUI publication."""

from dataclasses import dataclass
from typing import Any

import numpy as np

from qplot.datahandling.complex_data import ComplexSamples
from qplot.datahandling.file_identity import DatabaseFileIdentity
from qplot.tools.heatmap_geometry import (
    DEFAULT_SINGLETON_SPANS,
    NO_SPATIAL_EDGES,
    SpatialEdges,
)
from qplot.tools.plot_processing import (
    CANCELLATION_CHUNK_SIZE,
    PlotProcessingResult,
    PlotWorkCancelled,
)


@dataclass(frozen=True, slots=True)
class PlotSourceIdentity:
    database_path: str | None
    resolved_database_path: str | None
    database_identity: DatabaseFileIdentity | None
    sidecar_identities: frozenset[DatabaseFileIdentity] | None


@dataclass(frozen=True, slots=True)
class PlotCacheUpdate:
    read_status: dict[str, int | None]
    write_status: dict[str, int | None]
    data: dict[str, dict[str, np.ndarray]]


@dataclass(frozen=True, slots=True)
class PlotLoadResult:
    """One complete success; arrays retain their existing owned buffers.

    The record and mapping snapshots separate published output from a worker's
    mutable execution attributes. Array storage is shared intentionally: no
    additional sample copy or change to array writeability happens at handoff.
    """

    axis_data: dict[str, np.ndarray]
    axis_param: dict[str, Any]
    source: PlotSourceIdentity
    cache_update: PlotCacheUpdate | None = None
    dataGrid: np.ndarray | None = None
    # A painting buffer only. CSV, readouts and further processing use dataGrid.
    colour_grid: np.ndarray | None = None
    display_param: Any = None
    dataset_completed: bool | None = None
    dataset_length_at_start: int | None = None
    loaded_point_count: int | None = None
    loaded_from_sql_heatmap: bool = False
    aggregated_heatmap_source: bool = False
    sampled_heatmap_source: bool = False
    heatmap_full_resolution: bool = False
    heatmap_downsample_info: dict[str, Any] | None = None
    heatmap_axis_ranges: dict | None = None
    heatmap_source_axis_ranges: dict | None = None
    heatmap_source_grid_shape: tuple[int, int] | None = None
    total_point_count_estimate: int | None = None
    max_full_heatmap_points: int | None = None
    _heatmap_estimated_range_rows: int | None = None
    _heatmap_aggregated_source_rows: int | None = None
    _heatmap_source_sample_stride: int | None = None
    slice_volume: Any = None
    slice_frame: Any = None
    complex_samples: ComplexSamples | None = None
    heatmap_singleton_spans: tuple[float, float] = DEFAULT_SINGLETON_SPANS
    heatmap_planned_binning: dict[str, Any] | None = None
    heatmap_spatial_edges: SpatialEdges = NO_SPATIAL_EDGES
    heatmap_viewport_available: bool = False


def _colour_grid(grid: np.ndarray | None, worker: Any) -> np.ndarray | None:
    """Convert exact object cells once on the worker, before publication."""
    if not isinstance(grid, np.ndarray) or not grid.dtype.hasobject:
        return None
    drawn = np.empty(grid.size, dtype=float)
    source = grid.ravel()
    for start in range(0, source.size, CANCELLATION_CHUNK_SIZE):
        if worker.is_cancelled():
            raise PlotWorkCancelled("Plot load cancelled.")
        block = slice(start, start + CANCELLATION_CHUNK_SIZE)
        drawn[block] = source[block]
    return drawn.reshape(grid.shape)


def capture_plot_result(worker: Any, *, processed: PlotProcessingResult | None = None) -> PlotLoadResult:
    """Snapshot output only after successful loading and final transforms."""
    if processed is None:
        processed = worker.processing.snapshot()
    cache_update = None
    if worker.read_data:
        cache_update = PlotCacheUpdate(
            dict(worker.updated_read_status),
            dict(worker.updated_write_status),
            {name: dict(columns) for name, columns in worker.cache_data.items()},
        )
    source = PlotSourceIdentity(
        getattr(worker, "expected_database_path", None),
        getattr(worker, "expected_resolved_database_path", None),
        getattr(worker, "database_identity", None),
        getattr(worker, "expected_sidecar_identities", None),
    )
    shape = processed.heatmap_source_grid_shape
    if shape is None and hasattr(worker, "planned_grid_shape"):
        try:
            shape = worker.planned_grid_shape()
        except (AttributeError, TypeError, ValueError):
            pass
    info = processed.heatmap_downsample_info
    axis_ranges = getattr(worker, "heatmap_axis_ranges", None)
    source_axis_ranges = processed.heatmap_source_axis_ranges
    return PlotLoadResult(
        axis_data=processed.axis_data,
        axis_param=processed.axis_param,
        source=source,
        cache_update=cache_update,
        dataGrid=processed.dataGrid,
        colour_grid=_colour_grid(processed.dataGrid, worker),
        display_param=processed.display_param,
        dataset_completed=getattr(worker, "dataset_completed", None),
        dataset_length_at_start=getattr(worker, "dataset_length_at_start", None),
        loaded_point_count=processed.loaded_point_count,
        loaded_from_sql_heatmap=getattr(worker, "loaded_from_sql_heatmap", False),
        aggregated_heatmap_source=processed.aggregated_heatmap_source,
        sampled_heatmap_source=processed.sampled_heatmap_source,
        heatmap_full_resolution=processed.heatmap_full_resolution,
        heatmap_viewport_available=processed.heatmap_viewport_available,
        heatmap_downsample_info=dict(info) if info is not None else None,
        heatmap_axis_ranges=dict(axis_ranges) if axis_ranges is not None else None,
        heatmap_source_axis_ranges=dict(source_axis_ranges) if source_axis_ranges is not None else None,
        heatmap_source_grid_shape=shape,
        total_point_count_estimate=getattr(worker, "total_point_count_estimate", None),
        max_full_heatmap_points=getattr(worker, "max_full_heatmap_points", None),
        _heatmap_estimated_range_rows=getattr(worker, "_heatmap_estimated_range_rows", None),
        _heatmap_aggregated_source_rows=processed.aggregated_source_rows,
        _heatmap_source_sample_stride=getattr(worker, "_heatmap_source_sample_stride", None),
        complex_samples=processed.complex_samples,
        heatmap_singleton_spans=processed.heatmap_singleton_spans,
        heatmap_spatial_edges=processed.heatmap_spatial_edges,
        heatmap_planned_binning=processed.heatmap_planned_binning,
    )
