"""Admit a controlled worker through normal controller startup without Qt I/O."""

from types import SimpleNamespace

from pytest import MonkeyPatch

from qplot.datahandling.qcodes_cache import set_cache_parameter_synchronized
from qplot.windows._plot_refresh import PlotRefreshMixin
from qplot.windows._plot_refresh_controller import PlotRefreshRequest


def set_plot_worker(window, worker):
    if not isinstance(window, PlotRefreshMixin):
        # Lightweight source doubles expose the same observation directly.
        window.worker = worker
        return

    controller = window._refresh_controller()
    if worker is None:
        controller.forget_worker()
        return

    # These rendering doubles have no pool, signal emitter or dataset reader.
    # Keep generation, cancellation, retry and pending work in the controller.
    with MonkeyPatch.context() as patch:
        patch.setattr(controller.host, "create_worker", lambda request: worker)
        for operation in ("prepare_worker", "connect_worker", "show_loading", "submit_worker"):
            patch.setattr(controller.host, operation, lambda *args: None)
        admitted = controller.start(PlotRefreshRequest(operations=()))
        assert admitted
        if not getattr(worker, "running", True):
            controller.finish_direct(worker)


def seed_cache_display(window, *, cache=None):
    """Commit a completed parameter display before exercising a subsequent read."""
    owner = window._publication_owner()
    worker = object()
    if cache is None:
        cache = SimpleNamespace()
    set_cache_parameter_synchronized(cache, "signal")
    publication = owner.begin(worker, {}, cache=cache, parameter_name="signal")
    publication.prepare_display(SimpleNamespace(dataset_completed=True, loaded_from_sql_heatmap=False))
    assert owner.commit(publication, worker)
