"""Own plot publication snapshots without widgets, signals or database access."""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, fields
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, Generic, Self, TypeVar

if TYPE_CHECKING:
    import numpy as np

    from qplot.datahandling.complex_data import ComplexSamples
    from qplot.tools.plot_result import PlotLoadResult

    from ._widgets.operations import OperationsState

from qplot.datahandling.qcodes_cache import (
    CacheParameterPublicationState,
    cache_parameter_is_synchronized,
    restore_cache_parameter_publication_state,
    snapshot_cache_parameter_publication_state,
)


class RefreshSkipped(Exception):
    """Decline a candidate before drawing, keeping the last display and polling."""


class PublicationOutcome(Enum):
    PENDING = auto()
    COMMITTED = auto()
    ROLLED_BACK = auto()
    RESTORED = auto()
    RENDER_FAILED = auto()
    DISCARDED = auto()


# A cancelled publication can restore its accepted renderer. A rejected
# source or failed render clears the heatmap. Volume and cut snapshots
# retain their accepted record on rollback, unless their renderer is cleared.
CLEARED_HEATMAP_OUTCOMES = frozenset({PublicationOutcome.RENDER_FAILED, PublicationOutcome.ROLLED_BACK})


class DisplaySync(Enum):
    """How the accepted display can establish terminal source completion."""

    PENDING = auto()
    CACHE = auto()
    DIRECT_SQL = auto()

    def current(self, cache: Any, parameter_name: str) -> bool:
        # A direct SQL heatmap deliberately bypasses the parameter cache.
        return self is DisplaySync.DIRECT_SQL or (
            self is DisplaySync.CACHE and cache_parameter_is_synchronized(cache, parameter_name)
        )


class Absent(Enum):
    FIELD = auto()


@dataclass(frozen=True, eq=False)
class DisplaySamples:
    """Use one schema to install a candidate and restore the last accepted buffers."""

    axis_data: dict[str, np.ndarray] | Absent
    axis_param: dict[str, Any] | Absent
    display_param: Any
    complex_samples: ComplexSamples | None | Absent
    dataGrid: np.ndarray | None | Absent
    colour_projection: tuple[np.ndarray, np.ndarray] | None | Absent

    @classmethod
    def capture(cls, state: Mapping[str, Any]) -> Self:
        return cls(**{field.name: state.get(field.name, Absent.FIELD) for field in fields(cls)})

    @staticmethod
    def from_result(result: PlotLoadResult, parameter: Any) -> DisplaySamples:
        return DisplaySamples(
            axis_data={axis: result.axis_data[axis] for axis in ("x", "y")},
            axis_param={axis: result.axis_param[axis] for axis in ("x", "y")},
            display_param=result.display_param if result.display_param is not None else parameter,
            complex_samples=result.complex_samples,
            dataGrid=result.dataGrid if result.dataGrid is not None else Absent.FIELD,
            colour_projection=(
                (result.dataGrid, result.colour_grid)
                if result.dataGrid is not None and result.colour_grid is not None else None
            ),
        )

    def install(self, state: MutableMapping[str, Any]) -> None:
        # dataclasses.asdict would recursively copy the measurement arrays.
        for field in fields(self):
            value = vars(self)[field.name]
            if value is Absent.FIELD:
                state.pop(field.name, None)
            else:
                state[field.name] = value


@dataclass(frozen=True, eq=False)
class PlotSnapshot(DisplaySamples):
    """The accepted display and the progress observations made at separate fences."""

    last_ds_len: int | Absent
    _live: bool | Absent


@dataclass(eq=False)
class RefreshPublication:
    worker: Any
    generation: int
    cache: Any
    parameter_name: str
    prior_cache: CacheParameterPublicationState | None
    plot: PlotSnapshot
    published_cache: CacheParameterPublicationState | None = None
    outcome: PublicationOutcome = PublicationOutcome.PENDING
    _candidate: DisplaySync = DisplaySync.PENDING
    completing: bool = False
    restore_renderer: Callable[[], None] | None = None

    def prepare_display(self, result: PlotLoadResult) -> None:
        # Observe synchronisation before drawing as well as at commit. A
        # different plot can update this shared cache during either callback.
        if result.dataset_completed is True:
            source = DisplaySync.DIRECT_SQL if result.loaded_from_sql_heatmap else DisplaySync.CACHE
            if source.current(self.cache, self.parameter_name):
                self._candidate = source

    def defer_display(self) -> None:
        """The result was accepted, but unusable geometry still needs a retry."""
        self._candidate = DisplaySync.PENDING

    def display_at_commit(self) -> DisplaySync:
        if self._candidate.current(self.cache, self.parameter_name):
            return self._candidate
        return DisplaySync.PENDING


T = TypeVar("T")


class StagedDisplay(Generic[T]):
    """An immutable candidate becomes exportable only when its publication commits."""

    clear_on = frozenset({PublicationOutcome.RENDER_FAILED})

    def __init__(self) -> None:
        self._accepted: T | None = None
        self._staged: tuple[RefreshPublication, T] | None = None

    @property
    def accepted(self) -> T | None:
        # A preview or nested callback may run immediately after owner.commit().
        self._settle()
        return self._accepted

    def _settle(self) -> None:
        if self._staged is not None:
            publication, candidate = self._staged
            if publication.outcome is not PublicationOutcome.PENDING:
                self._staged = None
                if publication.outcome is PublicationOutcome.COMMITTED:
                    self._accepted = candidate
                elif publication.outcome in self.clear_on:
                    self._accepted = None

    @property
    def rendering(self) -> T | None:
        accepted = self.accepted
        return self._staged[1] if self._staged else accepted

    @property
    def pending(self) -> bool:
        """The renderer can see a candidate whose metadata is not yet accepted."""
        self._settle()
        return self._staged is not None

    def stage(self, publication: RefreshPublication, candidate: T) -> None:
        # Settle any prior commit even if no observer has read it yet.
        self._settle()
        if publication.outcome is PublicationOutcome.PENDING:
            self._staged = publication, candidate

    def clear(self) -> None:
        self._accepted = None
        self._staged = None


class PlotPublicationOwner:
    """Only the current transaction may commit, restore or retire plot state.

    Source rejection restores the cache only if it still contains this
    transaction's writes. Rendering failure retains valid shared cache data,
    restores plot fields and leaves the display retryable instead.
    """

    def __init__(self) -> None:
        self._generation = 0
        self._operations: OperationsState | None = None
        self._current: RefreshPublication | None = None
        self._display = DisplaySync.PENDING
        self._restoration_pending = False

    @property
    def display_stable(self) -> bool:
        return not self._restoration_pending and (self.current is None or self.current.restore_renderer is None)

    def restore_display(self, restore: Callable[[], None]) -> None:
        """Fence exports during rollback, including a failed restoration."""
        self._restoration_pending = True
        restore()
        self._restoration_pending = False

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def current(self) -> RefreshPublication | None:
        return self._current

    @property
    def display(self) -> DisplaySync:
        return self._display

    def await_display(self) -> None:
        self._display = DisplaySync.PENDING

    def committed(self, publication: RefreshPublication | None) -> bool:
        return (publication is not None and publication.generation == self.generation
                and publication.outcome is PublicationOutcome.COMMITTED)

    def supersede(self, state: MutableMapping[str, Any]) -> None:
        """Restore accepted buffers before a replacement can observe the candidate.

        The new job owns this transition. Keep the valid shared cache, just
        as a nested publication would, even if the new worker cannot start.
        """
        publication = self.current
        if publication is not None:
            publication.plot.install(state)
            self.discard(publication.worker)
            # Retire the transaction before a graphics update can emit signals.
            if publication.restore_renderer is not None:
                self.restore_display(publication.restore_renderer)

    def begin(
        self, worker: Any, state: MutableMapping[str, Any], *,
        cache: Any, parameter_name: str, snapshot: type[PlotSnapshot] = PlotSnapshot,
    ) -> RefreshPublication:
        self.supersede(state)
        plot = snapshot.capture(state)
        try:
            prior_cache = (snapshot_cache_parameter_publication_state(cache, parameter_name)
                           if cache is not None else None)
        except AttributeError:
            # Partial test caches cannot receive the shared-cache mutation,
            # but their plot fields still need the same publication lifetime.
            prior_cache = None
        self._generation += 1
        publication = RefreshPublication(worker, self.generation, cache, parameter_name, prior_cache, plot)
        self._current = publication
        return publication

    def for_worker(self, worker: Any) -> RefreshPublication | None:
        publication = self.current
        return publication if publication is not None and publication.worker is worker else None

    def owns(self, publication: RefreshPublication, current_worker: Any) -> bool:
        return (self.current is publication and publication.generation == self.generation
                and publication.worker is current_worker
                and publication.outcome is PublicationOutcome.PENDING)

    def record_cache(self, worker: Any) -> None:
        publication = self.for_worker(worker)
        if (publication is not None and publication.prior_cache is not None
                and publication.published_cache is None):
            # Later presentation callbacks can publish another window's cache
            # data. Do not claim those writes during final bookkeeping.
            publication.published_cache = snapshot_cache_parameter_publication_state(
                publication.cache, publication.parameter_name,
            )

    def discard(self, worker: Any) -> None:
        publication = self.for_worker(worker)
        if publication is not None:
            publication.outcome = PublicationOutcome.DISCARDED
            self._current = None

    @property
    def operations(self) -> OperationsState | None:
        """The state attached to the accepted display even during a plane change."""
        return self._operations

    def commit(
        self, publication: RefreshPublication, current_worker: Any, operations: OperationsState | None = None,
    ) -> bool:
        if not self.owns(publication, current_worker):
            return False
        self._display = publication.display_at_commit()
        self._operations = operations
        self._restoration_pending = False
        publication.outcome = PublicationOutcome.COMMITTED
        self._current = None
        return True

    def rollback(self, worker: Any, current_worker: Any, state: MutableMapping[str, Any], *,
                 restore: bool = False) -> bool:
        publication = self.for_worker(worker)
        if publication is None:
            return False
        if not self.owns(publication, current_worker):
            self.discard(worker)
            return False
        if publication.published_cache is not None:
            restore_cache_parameter_publication_state(
                publication.cache, publication.parameter_name,
                publication.prior_cache, publication.published_cache,
            )
        publication.plot.install(state)
        self._current = None
        if restore and publication.restore_renderer is not None:
            # A renderer callback may already ask which viewport or warning
            # survived. Capture stays blocked until restoration succeeds.
            publication.outcome = PublicationOutcome.RESTORED
            self.restore_display(publication.restore_renderer)
        else:
            publication.outcome = PublicationOutcome.ROLLED_BACK
        return True

    def render_failed(self, worker: Any, current_worker: Any, state: MutableMapping[str, Any]) -> bool:
        publication = self.for_worker(worker)
        if publication is None or not self.owns(publication, current_worker):
            return False
        publication.plot.install(state)
        self.await_display()
        publication.outcome = PublicationOutcome.RENDER_FAILED
        self._current = None
        return True
