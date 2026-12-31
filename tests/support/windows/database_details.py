"""Admit snapshot metadata requests without a thread pool or any database I/O."""

from functools import partial

from qplot.datahandling.file_identity import database_instance
from qplot.windows._database_detail_ui import DatabaseDetailUi


class NoPriorityRows:
    """Run-list contract for hosts with no current selection or viewport."""

    def selected_run_ids(self) -> list[int]:
        return []

    def visible_run_ids(self) -> list[int]:
        return []


class ControlledDetailWorker:
    def __init__(self, generation, path, instance):
        self.generation = generation
        self.path = path
        self.database_instance = instance if instance is not None else database_instance(path)
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    def prioritize_run_ids(self, run_ids):
        self.priority = list(run_ids)


class ControlledDetailUi(DatabaseDetailUi):
    """Use the production presentation and source checks. Deliver batches on demand."""

    def __init__(self, window):
        super().__init__(window)
        self.submitted = []

    def create_worker(self, expensive, generation, path, run_ids, instance):
        return ControlledDetailWorker(generation, path, instance)

    def connect_worker(self, worker, expensive):
        if expensive:
            batch = self.window.database_expensive_detail_batch_ready
            finished = self.window.database_expensive_detail_finished
        else:
            batch = self.window.database_detail_batch_ready
            finished = self.window.database_detail_finished
        worker.publish = partial(batch, worker.generation, worker.path)
        worker.finish = partial(finished, worker.generation, worker.path)

    def submit_worker(self, worker, expensive):
        self.submitted.append(worker)
