"""Shared fixtures and assertions for tiny heatmap bins."""

from types import SimpleNamespace

__all__ = [
    'RecordingHeatmapExecutor',
    '_SqlExecutor',
]


class _SqlExecutor:
    def __init__(self, connection):
        self.connection = connection

    def check_cancelled(self):
        pass

    def report_progress(self, *_args, **_kwargs):
        pass

    def query(self, sql, bindings=()):
        return SimpleNamespace(rows=tuple(self.connection.execute(sql, bindings).fetchall()))

    def query_batch(self, queries):
        return tuple(self.query(query.sql, query.bindings) for query in queries)


class RecordingHeatmapExecutor(_SqlExecutor):
    """Observe every stage-two reply, even if the reducer discards it."""

    def __init__(self, connection):
        super().__init__(connection)
        self.phase = ""
        self.progress = []
        self.group_sizes = []
        self.replay_sizes = []
        self.probes = 0
        self.cancelled = False

    def report_progress(self, phase, completed=0, total=None, **kwargs):
        self.phase = phase
        if phase == "Building heatmap":
            self.progress.append(completed)

    def check_cancelled(self):
        if self.cancelled:
            raise InterruptedError

    def query(self, sql, bindings=()):
        result = super().query(sql, bindings)
        if self.phase == "Building heatmap":
            if "GROUP BY gx, gy" in sql:
                self.group_sizes.append(len(result.rows))
            else:
                self.probes += 1
        elif self.phase == "Refining numerical precision":
            self.replay_sizes.append(len(result.rows))
        return result
