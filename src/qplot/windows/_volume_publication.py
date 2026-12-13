"""A rendered volume plane and its provenance share one publication lifetime."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from qplot.datahandling.volume import SliceFrame, VolumeStore
from qplot.tools.heatmap_geometry import HeatmapGeometry
from qplot.tools.plot_csv import HeatmapCsv, frozen_array
from qplot.tools.plot_result import PlotLoadResult

from ._plot_publication import PublicationOutcome, RefreshPublication

if TYPE_CHECKING:
    from ._widgets.operations import OperationsState


@dataclass(frozen=True, slots=True, eq=False)
class DisplayedPlane:
    """Keep the accepted worker buffers. Only an export or a freeze copies samples."""

    generation: int
    result: PlotLoadResult
    geometry: HeatmapGeometry | None
    operations: tuple[Any, ...]
    operation_state: OperationsState
    complex_mode: str
    depth_parameter: Any
    run_guid: str

    @property
    def frame(self) -> SliceFrame:
        return self.result.slice_frame

    @property
    def volume(self) -> VolumeStore:
        return self.result.slice_volume

    @property
    def axes(self) -> dict[str, str]:
        return {role: param.name for role, param in self.result.axis_param.items()}

    def metadata(self, *, include_units: bool = False) -> tuple[tuple[str, object], ...]:
        frame = self.frame
        depth = self.depth_parameter
        units = (("x_unit", self.result.axis_param["x"].unit),
                 ("y_unit", self.result.axis_param["y"].unit),
                 ("value_unit", self.result.display_param.unit)) if include_units else ()
        return ((f"{depth.name} ({depth.unit})", frame.depth),
                ("slice_index", frame.index), ("database", self.result.source.database_path),
                ("run_guid", self.run_guid), ("source_revision", self.result.dataset_length_at_start),
                ("slice_operations", str(self.operation_state.entries)),
                *units, ("repeated_coordinate_policy", "finite mean"))

    def csv(self) -> HeatmapCsv:
        frame = self.frame
        if not frame.values.size:
            raise ValueError("The currently plotted heatmap is empty.")
        axes = self.axes
        return HeatmapCsv(
            (axes["x"], axes["y"], self.result.display_param.name),
            frozen_array(frame.x), frozen_array(frame.y), frozen_array(frame.values),
            self.metadata(include_units=True),
        )

    def detached_result(self) -> PlotLoadResult:
        """Freeze a plane without retaining the volume or its recorded samples."""
        samples = self.result.complex_samples
        if samples is not None:
            samples = replace(
                samples, coordinates=tuple(axis.copy() for axis in samples.coordinates),
                values=samples.values.copy(),
                grid_indices=None if samples.grid_indices is None else samples.grid_indices.copy(),
            )
        return replace(
            self.result, dataset_completed=True, slice_volume=None, slice_frame=None,
            axis_data={"x": self.frame.x.copy(), "y": self.frame.y.copy()},
            dataGrid=self.frame.values.copy(), complex_samples=samples,
        )


class VolumePublication:
    """Dependent views can render a candidate before it becomes exportable."""

    def __init__(self) -> None:
        self._accepted: DisplayedPlane | None = None
        self._staged: tuple[RefreshPublication, DisplayedPlane] | None = None

    @property
    def accepted(self) -> DisplayedPlane | None:
        # A preview or nested callback may run immediately after owner.commit().
        self._settle()
        return self._accepted

    def _settle(self) -> None:
        if self._staged is not None:
            publication, plane = self._staged
            if publication.outcome is not PublicationOutcome.PENDING:
                self._staged = None
                if publication.outcome is PublicationOutcome.COMMITTED:
                    self._accepted = plane
                elif publication.outcome is PublicationOutcome.RENDER_FAILED:
                    self._accepted = None

    @property
    def rendering(self) -> DisplayedPlane | None:
        accepted = self.accepted
        return self._staged[1] if self._staged else accepted

    def stage(self, publication: RefreshPublication, plane: DisplayedPlane) -> None:
        self._settle()
        assert publication.generation == plane.generation
        self._staged = publication, plane

    def clear(self) -> None:
        self._accepted = None
        self._staged = None
