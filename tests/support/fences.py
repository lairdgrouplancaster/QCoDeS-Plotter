"""Seed forward-only work fences in tests."""


def advance_to(fence, generation):
    """Advance ``fence`` to ``generation``; a fence can never move backwards."""
    if generation < fence.generation:
        raise AssertionError(f"Cannot move a fence back from {fence.generation} to {generation}")
    while fence.generation < generation:
        fence.advance()
