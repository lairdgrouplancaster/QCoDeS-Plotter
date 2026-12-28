"""Arrange refresh ownership on focused window doubles."""


from qplot.windows._database_actions import DatabaseActionsMixin
from tests._database_load_fakes import AvailabilityRecorder


class RefreshObservations(DatabaseActionsMixin, AvailabilityRecorder):
    """Use the real publication methods and observations on focused doubles."""

    _shutdown_started = False
    _shutdown_ready = False


def seed_refresh(owner, **values):
    from qplot.windows._database_refresh_controller import RefreshSession
    from tests.support.fences import advance_to

    if "_database_refresher" not in owner.__dict__:
        DatabaseActionsMixin._init_database_refresher(owner)
    controller = owner._database_refresher
    for name, value in values.items():
        if name == "generation":
            advance_to(controller._fence, value)
            if controller.session:
                controller.session.generation = value
        elif name == "active":
            if not value:
                controller._session = None
            elif controller.session is None:
                field = getattr(owner, "fileTextbox", None)
                path = field.text() if field else ""
                controller._session = RefreshSession(controller.generation, path, None)
        elif name == "publication_active":
            controller._publication_active = value
        else:
            if controller.session is None:
                if value is None or value is False or value == {}:
                    continue
                seed_refresh(owner, active=True)
            session = controller.session
            if name == "instance":
                session.instance = value
                if value is not None:
                    field = getattr(owner, "fileTextbox", None)
                    session.path = field.text() if field else value.logical_path
            elif name == "worker":
                session.worker = value
            elif name == "pending":
                session.pending_automatic = False if value else None
            elif name == "staged_new_runs":
                session.staged_runs = dict(value)
            else:
                raise AssertionError(f"Unknown refresh state: {name}")
