"""Small widget contracts shared by database lifecycle harnesses."""


class PreviewPublicationGate:
    """Expose the RunList gate, including restoration of an already-held gate."""

    preview_publication_suspended = False

    def table_selection(self):
        from qplot.windows._run_selection import RunTableSelection

        return RunTableSelection(None, ())

    def restore_table_selection(self, selection):
        assert selection == self.table_selection()

    def set_preview_publication_suspended(self, suspended):
        previous = self.preview_publication_suspended
        self.preview_publication_suspended = bool(suspended)
        return previous


class IdleShutdown:
    """A lifecycle host with neither a pending nor a confirmed close."""

    _shutdown_started = False
    _shutdown_ready = False


class AvailabilityRecorder:
    """Record control state for lifecycle doubles with no command widgets."""

    def apply_database_availability(self, *, reads_enabled, generation_enabled):
        self.reads_enabled = reads_enabled
        self.generation_enabled = generation_enabled


class LoadObservations(AvailabilityRecorder):
    """Expose the same read-only load observations on focused window doubles."""

    from qplot.windows._database_actions import DatabaseActionsMixin as _Actions

    database_load_generation = _Actions.database_load_generation
    _database_load_active = _Actions._database_load_active
    _database_load_state = _Actions._database_load_state
    _database_load_worker = _Actions._database_load_worker
    _database_load_publication_active = _Actions._database_load_publication_active
    _pending_trusted_read_services = _Actions._pending_trusted_read_services


def seed_load(owner, *, detail_ui=None, **values):
    """Arrange controller state without making production observations writable."""
    from qplot.datahandling.file_identity import database_instance
    from qplot.windows._database_actions import DatabaseActionsMixin
    from qplot.windows._database_detail_controller import DatabaseDetailController
    from qplot.windows._database_detail_ui import DatabaseDetailUi
    from qplot.windows._database_load_state import DatabaseLoadSession
    from tests._database_refresh_fakes import seed_refresh
    from tests.support.fences import advance_to

    # Load harnesses also exercise close/replacement, which invalidates refresh.
    seed_refresh(owner)
    if "_database_loader" not in owner.__dict__:
        DatabaseActionsMixin._init_database_loader(owner)
        if detail_ui is None:
            detail_ui = DatabaseDetailUi(owner)
        owner.database_details = DatabaseDetailController(detail_ui)
    loader = owner._database_loader
    for name, value in values.items():
        if name == "generation":
            advance_to(loader._fence, value)
        elif name == "active":
            if value and loader.session is None:
                loader._session = DatabaseLoadSession("", database_instance(""))
            elif not value:
                loader._session = None
        elif name == "state":
            if value is not None and value.worker is None:
                value.worker = loader.worker
            loader._session = value
        elif name == "worker":
            if value is not None and loader.session is None:
                loader._session = DatabaseLoadSession("", database_instance(""))
            if loader.session is not None:
                loader.session.worker = value
        elif name == "pending_services":
            loader._pending_services = dict(value)
        else:
            raise AssertionError(f"Unknown load state: {name}")
