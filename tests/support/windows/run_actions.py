"""Idle database host for focused plot and control tests without a loader."""

from functools import cached_property

from PyQt6 import QtCore

from qplot.windows._database_actions import DatabaseActionsMixin
from qplot.windows._plot_launches import PlotLaunches
from tests._database_load_fakes import AvailabilityRecorder


class RunActionHost(AvailabilityRecorder):
    _database_access_mode = None
    _loaded_database_instance = None
    _shutdown_started = False
    _shutdown_ready = False
    _database_load_active = False
    _automatic_refresh_shutdown = False

    committed_reader = None

    @cached_property
    def plot_launches(self):
        return PlotLaunches(QtCore.QObject(), lambda: None)

    run_action_allowed = DatabaseActionsMixin.run_action_allowed
    database_generation_read_allowed = DatabaseActionsMixin.database_generation_read_allowed

    def _database_generation_transaction_blocks_path(self, database_path=None):
        return False
