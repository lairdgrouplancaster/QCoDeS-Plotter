"""Compare immutable source observations independently of SQLite and Qt."""

from dataclasses import replace

import pytest

from qplot.datahandling.file_identity import (
    DatabaseInstance,
    advance_database_observation,
    database_instances_differ,
    database_observation_invalidated,
    sidecar_identities_match,
)

pytestmark = pytest.mark.pure

ACCEPTED = DatabaseInstance("selected", "resolved", (1, 10), frozenset({(1, 20)}))


@pytest.mark.parametrize(("changes", "main_changed", "exact_sidecars", "outcome"), [
    pytest.param({}, False, True, "keep", id="same"),
    pytest.param({"logical_path": "alias"}, True, True, "reject", id="alias"),
    pytest.param({"resolved_path": "other"}, True, True, "reject", id="redirected"),
    pytest.param({"identity": (1, 11)}, True, True, "reject", id="new-main"),
    pytest.param({"identity": None}, True, True, "reject", id="lost-main"),
    pytest.param({"sidecar_identities": frozenset()}, False, False, "reject", id="removed"),
    pytest.param({"sidecar_identities": frozenset({(1, 21)})}, False, False, "reject", id="replaced"),
    pytest.param({"sidecar_identities": frozenset({(1, 20), (1, 21)})}, False, False, "adopt", id="added"),
])
def test_database_observation_contracts(changes, main_changed, exact_sidecars, outcome):
    observed = replace(ACCEPTED, **changes)
    assert database_instances_differ(ACCEPTED, observed) is main_changed
    assert (ACCEPTED != observed) is main_changed
    assert sidecar_identities_match(ACCEPTED.sidecar_identities, observed.sidecar_identities) is exact_sidecars
    expected = {"keep": ACCEPTED, "adopt": observed, "reject": None}[outcome]
    assert advance_database_observation(ACCEPTED, observed) is expected
    assert database_observation_invalidated(ACCEPTED, observed) is (outcome == "reject")


@pytest.mark.parametrize(("first", "second", "different"), [
    (None, ACCEPTED, True), (ACCEPTED, None, True), (None, None, False),
])
def test_optional_load_observations_need_both_samples_to_prove_replacement(first, second, different):
    assert database_instances_differ(first, second) is different
    assert not database_observation_invalidated(first, second)


def test_adopted_identity_must_survive_subsequent_checks():
    empty = replace(ACCEPTED, sidecar_identities=frozenset())
    added = advance_database_observation(empty, ACCEPTED)
    assert added is ACCEPTED
    assert advance_database_observation(added, empty) is None
    replacement = replace(ACCEPTED, sidecar_identities=frozenset({(1, 21)}))
    assert advance_database_observation(added, replacement) is None
