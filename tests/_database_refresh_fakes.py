"""Arrange refresh ownership on focused window doubles."""


from qplot.windows._database_actions import DatabaseActionsMixin
from tests._database_load_fakes import AvailabilityRecorder


class RefreshObservations(DatabaseActionsMixin, AvailabilityRecorder):
    """Use the real publication methods and observations on focused doubles."""

    _shutdown_started = False
    _shutdown_ready = False


def seed_refresh(owner):
    """Install the normal controller once on a focused database host."""
    if "_database_refresher" not in owner.__dict__:
        DatabaseActionsMixin._init_database_refresher(owner)
    return owner._database_refresher


def start_refresh(owner, worker, *, instance=None, pending=False):
    """Admit a controlled worker without submitting I/O on the focused host."""
    from pytest import MonkeyPatch

    from qplot.datahandling.file_identity import database_instance
    from qplot.windows._database_refresh_ui import DatabaseRefreshUi

    controller = seed_refresh(owner)
    path = owner.fileTextbox.text()
    if instance is None:
        instance = database_instance(path)
    with MonkeyPatch.context() as patch:
        patch.setattr(DatabaseRefreshUi, "show_status", lambda *_: None)
        patch.setattr(DatabaseRefreshUi, "create_worker", lambda _host, _request: worker)
        patch.setattr(DatabaseRefreshUi, "connect_worker", lambda _host, _worker: None)
        patch.setattr(DatabaseRefreshUi, "submit_worker", lambda _host, _worker: None)
        assert controller.start(path, instance)
        assert controller.worker is worker
        if pending:
            assert not controller.start(path, instance)
            assert controller.pending
    return controller
