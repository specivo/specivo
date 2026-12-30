"""The rule that says which integration may change which mirrored issue, as a table."""

from __future__ import annotations

import pytest

from specivo.models.issue_mirror import MirroredIssue
from specivo.models.repository import RepositoryIntegration
from specivo.services.issue_mirror.work import may_change

pytestmark = pytest.mark.unit

ME, OTHER, NOBODY = 1, 2, None
#: The name a manager entered, another one, and one a delivery reported after a rename.
MINE, THEIRS, REPORTED = "acme/widgets", "acme/gadgets", "acme/renamed"


@pytest.mark.parametrize(
    ("follower", "my_id", "link_id", "name", "state", "allowed"),
    [
        # The integration that follows the link, whatever the name, unless its address is another repository now.
        (ME, "10", "10", MINE, "linked", True),
        (ME, "10", "10", THEIRS, "linked", True),
        (ME, None, "10", MINE, "linked", True),
        (ME, "10", None, MINE, "linked", True),
        (ME, "10", "20", MINE, "linked", False),
        (ME, "10", "10", MINE, "deleted_on_forge", True),
        # Another integration follows it: no id and no name helps.
        (OTHER, "10", "10", MINE, "linked", False),
        (OTHER, None, "10", MINE, "linked", False),
        (OTHER, "10", None, MINE, "linked", False),
        (OTHER, None, None, MINE, "linked", False),
        (OTHER, "10", "20", THEIRS, "linked", False),
        (OTHER, "10", "10", MINE, "deleted_on_forge", False),
        # Nobody follows it (disconnected): the repository a manager connected, by its name. An id only rules out.
        (NOBODY, "10", "10", "ACME/Widgets", "linked", True),
        (NOBODY, "10", "10", THEIRS, "linked", False),
        (NOBODY, "10", "10", REPORTED, "linked", False),
        (NOBODY, "10", "20", MINE, "linked", False),
        (NOBODY, "10", None, MINE, "linked", True),
        (NOBODY, None, "10", MINE, "linked", True),
        (NOBODY, "10", None, THEIRS, "linked", False),
        (NOBODY, None, None, THEIRS, "linked", False),
        (NOBODY, None, None, REPORTED, "linked", False),
        # Its integration gave it away to a repository connected later: that repository.
        (OTHER, "10", "10", MINE, "transferred", True),
        (OTHER, "10", "10", THEIRS, "transferred", False),
        (OTHER, "10", "10", REPORTED, "transferred", False),
        (OTHER, "10", "20", MINE, "transferred", False),
        (OTHER, "10", None, MINE, "transferred", True),
        (OTHER, "10", None, THEIRS, "transferred", False),
        # It went somewhere that is not named: the link stays with its integration.
        (OTHER, "10", "10", MINE, "gone", False),
        (ME, "10", "10", MINE, "gone", True),
    ],
)
def test_who_may_change_a_link(follower, my_id, link_id, name, state, allowed):
    integration = RepositoryIntegration(id=ME, repo_full_name=MINE, reported_repo_name=REPORTED, external_repo_id=my_id)
    link = MirroredIssue(
        integration_id=follower,
        repo_full_name=name,
        external_repo_id=link_id,
        link_state="transferred" if state == "gone" else state,
        applied={"gone": True} if state == "gone" else {},
    )
    assert may_change(integration, link) is allowed


@pytest.mark.parametrize(
    ("case", "configured", "reported", "follower", "link_name", "allowed"),
    [
        ("rename unconfirmed, own link", MINE, REPORTED, ME, REPORTED, True),
        ("rename unconfirmed, free link of the new name", MINE, REPORTED, NOBODY, REPORTED, False),
        ("rename unconfirmed, free link of the old name", MINE, REPORTED, NOBODY, MINE, True),
        ("rename confirmed, own link", REPORTED, None, ME, REPORTED, True),
        ("rename confirmed, free link of the new name", REPORTED, None, NOBODY, REPORTED, True),
        ("rename confirmed, free link of the old name", REPORTED, None, NOBODY, MINE, False),
        # Pointing the connection at another repository released its links.
        ("repointed, old link", THEIRS, None, NOBODY, MINE, False),
        ("repointed, free link of the new repository", THEIRS, None, NOBODY, THEIRS, True),
    ],
)
@pytest.mark.parametrize("my_id", ["10", None])
def test_after_a_rename_or_another_address(case, configured, reported, follower, link_name, allowed, my_id):
    integration = RepositoryIntegration(
        id=ME, repo_full_name=configured, reported_repo_name=reported, external_repo_id=my_id
    )
    link = MirroredIssue(
        integration_id=follower, repo_full_name=link_name, external_repo_id="10", link_state="linked", applied={}
    )
    assert may_change(integration, link) is allowed, case


@pytest.mark.parametrize(
    ("marks", "allowed"), [({"1": "deleted_on_forge"}, True), ({"2": "deleted_on_forge"}, False), ({}, False)]
)
def test_a_marker_concerns_only_who_set_it(marks, allowed):
    integration = RepositoryIntegration(id=ME, repo_full_name=MINE, external_repo_id="10")
    marker = MirroredIssue(
        integration_id=None,
        repo_full_name=MINE,
        external_repo_id="10",
        link_state="deleted_on_forge",
        applied={"marks": marks},
    )
    assert may_change(integration, marker) is allowed
