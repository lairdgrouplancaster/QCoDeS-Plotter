"""Arrange retained datasets through the same ownership transitions as a window."""

from qplot.windows._dataset_registry import DatasetRegistry
from tests.support.windows.run_selection import run_selection


def registry_for(window, datasets=None, **options):
    registry = DatasetRegistry(run_selection(window), **options)
    for key, dataset in (datasets or {}).items():
        registry.retain(key, dataset)
    return registry
