"""How the Mirror issues panel reads a refused save and stored people (``project-issue-mirror.js``).

The server answers a 422 in the usual envelope. For the notify list the field is
``settings.issue_mirror.notify_user_ids.<index>`` and ``details`` carries ``reason`` and
``user_id``; the panel keys on those, never on the translated message. The JS runs under
Node and is skipped when Node is not installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
PANEL_JS = ROOT / "frontend" / "js" / "components" / "project-issue-mirror.js"
PAGES = ROOT / "specivo" / "templates" / "themes" / "default" / "pages"
PANEL_DATA = PAGES / "projects" / "_repository_issue_mirror_data.html"

MSG = {
    "notifyCannotSeePrivate": "{name} may not see private issues",
    "notifyCannotSeeIssues": "{name} cannot see issues",
    "notifyNotAPerson": "{name} is not a person",
    "trackerRequiresMetadata": "This tracker has required fields",
    "notifyUnknownPerson": "{name} is unknown",
    "assigneeUnknownPerson": "Assignee is unknown",
}
PANEL = PAGES / "projects" / "_repository_issue_mirror.html"
#: The panel's form with nothing chosen but the tracker.
FORM: dict[str, Any] = {
    "enabled": True,
    "tracker_id": "3",
    "assignee": None,
    "private": False,
    "notify": [],
    "rules": [],
    "milestones": False,
    "filters": {"with_labels": [], "without_labels": [], "skip_bots": False},
}
NOTIFY = [{"id": 11, "label": "Ada Park"}, {"id": 12, "label": "Niran Chai"}, {"id": 13, "label": "Build bot"}]


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    return node


def _call(name: str, *args: Any) -> Any:
    """Call an export of project-issue-mirror.js under Node."""
    script = (
        "const m = await import(process.argv[1]);"
        "const [name, args] = JSON.parse(process.argv[2]);"
        "process.stdout.write(JSON.stringify(m[name](...args)));"
    )
    result = subprocess.run(  # fixed script, arguments passed as data
        [_node(), "--input-type=module", "-e", script, PANEL_JS.as_uri(), json.dumps([name, list(args)])],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)


def _method(name: str, state: dict[str, Any]) -> Any:
    """Call a method of the panel component on *state* under Node (no DOM: init is not run)."""
    script = (
        "const m = await import(process.argv[1]);"
        "const [name, state] = JSON.parse(process.argv[2]);"
        "const c = Object.assign(m.projectIssueMirror(), state);"
        "process.stdout.write(JSON.stringify(c[name]()));"
    )
    result = subprocess.run(  # fixed script, arguments passed as data
        [_node(), "--input-type=module", "-e", script, PANEL_JS.as_uri(), json.dumps([name, state])],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)


def _errors(body: dict[str, Any], notify: list[dict[str, Any]] = NOTIFY) -> dict[str, Any]:
    return _call("mirrorServerErrors", body, notify, MSG)


def _notify_error(index: int, reason: str, user_id: int, message: str = "Translated by the server") -> dict[str, Any]:
    return {
        "errors": [
            {
                "code": "validation_error",
                "field": f"settings.issue_mirror.notify_user_ids.{index}",
                "message": message,
                "details": {"reason": reason, "user_id": user_id},
            }
        ]
    }


@pytest.mark.parametrize(
    ("index", "reason", "user_id", "expected"),
    [
        (0, "cannot_see_private_issues", 11, "Ada Park may not see private issues"),
        (1, "cannot_see_issues", 12, "Niran Chai cannot see issues"),
        (2, "not_a_person", 13, "Build bot is not a person"),
        (1, "unknown_person", 12, "Niran Chai is unknown"),
    ],
)
def test_each_reason_names_the_refused_person(index: int, reason: str, user_id: int, expected: str) -> None:
    found = _errors(_notify_error(index, reason, user_id))
    assert found == {"errors": {"notify": expected}, "notifyUserIds": [user_id]}


def test_the_person_is_found_by_user_id_before_the_index() -> None:
    """A list edited since the save still marks the person the server named."""
    found = _errors(_notify_error(0, "cannot_see_issues", 12))
    assert found == {"errors": {"notify": "Niran Chai cannot see issues"}, "notifyUserIds": [12]}


def test_the_index_finds_the_person_when_details_name_nobody() -> None:
    body = _notify_error(2, "not_a_person", 0)
    del body["errors"][0]["details"]["user_id"]
    assert _errors(body) == {"errors": {"notify": "Build bot is not a person"}, "notifyUserIds": [13]}


def test_an_unknown_reason_shows_the_server_message() -> None:
    found = _errors(_notify_error(1, "something_new", 12, message="Value error, Not allowed here"))
    assert found == {"errors": {"notify": "Not allowed here"}, "notifyUserIds": [12]}


def test_the_message_text_is_never_what_the_panel_keys_on() -> None:
    """Two answers that differ only in wording give the same panel error."""
    one = _errors(_notify_error(0, "cannot_see_private_issues", 11, message="first wording"))
    two = _errors(_notify_error(0, "cannot_see_private_issues", 11, message="other wording"))
    assert one == two


def test_other_fields_land_on_their_own_fields_and_unknown_ones_are_left_out() -> None:
    body = {
        "errors": [
            {"code": "validation_error", "field": "settings.issue_mirror.tracker_id", "message": "No default status"},
            {"code": "validation_error", "field": "settings.issue_mirror.assignee_id", "message": "Not assignable"},
            {"code": "validation_error", "field": "settings.commands_enabled", "message": "Elsewhere"},
            {"code": "validation_error", "field": "settings.issue_mirror.tracker_id", "message": "Second, ignored"},
        ]
    }
    assert _errors(body) == {
        "errors": {"tracker_id": "No default status", "assignee": "Not assignable"},
        "notifyUserIds": [],
    }


def test_a_body_without_errors_gives_none() -> None:
    assert _errors({"detail": "Server error"}) == {"errors": {}, "notifyUserIds": []}


def test_every_reason_has_a_translated_message_on_the_page() -> None:
    data = PANEL_DATA.read_text()
    for key in MSG:
        assert f'"{key}": _(' in data


def test_a_tracker_with_required_fields_is_named_on_the_tracker_select() -> None:
    body = {
        "errors": [
            {
                "code": "validation_error",
                "field": "settings.issue_mirror.tracker_id",
                "message": "Translated by the server",
                "details": {"reason": "tracker_requires_metadata"},
            }
        ]
    }
    assert _errors(body) == {"errors": {"tracker_id": "This tracker has required fields"}, "notifyUserIds": []}


# ---------------------------------------------------------------------------
# Stored people the viewer may not see
# ---------------------------------------------------------------------------


def test_a_stored_person_missing_from_the_page_data_is_an_unknown_person() -> None:
    """issue_mirror_people leaves out the people the viewer may not see."""
    person = _call("mirrorPerson", 41, {"7": {"display_name": "Ada Park", "login": "ada"}}, "Unknown person")
    assert person == {"id": 41, "label": "Unknown person", "secondary": "", "avatar_url": "", "unknown": True}


def test_a_known_person_keeps_their_name_and_login() -> None:
    person = _call("mirrorPerson", 7, {"7": {"display_name": "Ada Park", "login": "ada"}}, "Unknown person")
    assert person == {"id": 7, "label": "Ada Park", "secondary": "ada", "avatar_url": "", "unknown": False}


def test_an_unknown_person_is_still_saved_and_can_be_removed() -> None:
    """The block keeps the id, so saving without touching the chip does not drop them."""
    unknown = _call("mirrorPerson", 41, {}, "Unknown person")
    block = _call("mirrorBlock", {**FORM, "notify": [unknown]})
    assert block["notify_user_ids"] == [41]
    chip = PANEL.read_text().split('data-testid="issue-mirror-notify-chip"', 1)[1].split("</li>", 1)[0]
    assert '@click="removeNotify(p)"' in chip


def test_the_unknown_label_is_translated_on_the_page() -> None:
    assert '"unknownPerson": _("Unknown person")' in PANEL_DATA.read_text()


@pytest.mark.parametrize(
    ("enabled", "errors", "shown"),
    [
        (True, {}, True),
        (False, {}, False),
        (False, {"notify": "Niran Chai cannot see issues"}, True),
        (False, {"enabled": "Not allowed"}, False),
    ],
)
def test_the_fields_stay_shown_while_one_holds_an_error(enabled: bool, errors: dict[str, str], shown: bool) -> None:
    """The notify list is checked even with mirroring off, so its error must stay visible."""
    state = {"form": {"enabled": enabled, "notify": []}, "errors": errors}
    assert _method("showFields", state) is shown


def test_an_unknown_assignee_is_named_on_the_assignee_field() -> None:
    body = {
        "errors": [
            {
                "code": "validation_error",
                "field": "settings.issue_mirror.assignee_id",
                "message": "Translated by the server",
                "details": {"reason": "unknown_person", "user_id": 41},
            }
        ]
    }
    assert _errors(body) == {"errors": {"assignee": "Assignee is unknown"}, "notifyUserIds": []}


def test_a_private_repository_in_a_public_project_shows_the_box_ticked_and_fixed() -> None:
    private = (PAGES / "projects" / "_repository_issue_mirror_private.html").read_text()
    forced = private.split('<template x-if="privateRepoWarning()">', 1)[1].split("</template>", 1)[0]
    assert "checked disabled" in forced
    assert "x-model" not in forced
    assert '<template x-if="!privateRepoWarning()">' in private


def test_every_refused_person_is_marked_and_the_first_gives_the_message() -> None:
    body = _notify_error(0, "cannot_see_private_issues", 11)
    body["errors"] += _notify_error(2, "not_a_person", 13)["errors"]
    assert _errors(body) == {"errors": {"notify": "Ada Park may not see private issues"}, "notifyUserIds": [11, 13]}


@pytest.mark.parametrize(
    ("private", "public", "warned"), [(True, True, True), (True, False, False), (False, True, False)]
)
def test_only_a_private_repository_in_a_public_project_is_forced_private(
    private: bool, public: bool, warned: bool
) -> None:
    state = {"r": {"repository_private": private}, "cfg": {"projectPublic": public}}
    assert _method("privateRepoWarning", state) is warned


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("attempts_exhausted", "Processing failed on every attempt."),
        ("tracker_requires_metadata", "Required fields"),
        ("something_new", "something_new"),
    ],
)
def test_the_last_failure_is_named_in_words_or_by_its_code(reason: str, expected: str) -> None:
    state = {
        "r": {"issue_mirror_status": {"last_failure": {"at": "2026-12-01T00:00:00Z", "reason": reason}}},
        "msg": {"failExhausted": "Processing failed on every attempt.", "failTrackerMetadata": "Required fields"},
    }
    assert _method("failureText", state) == expected


def test_a_picked_person_is_known_when_the_panel_opens_again() -> None:
    """The page data holds only the people stored when it loaded; a picked person is added to it."""
    script = (
        "const m = await import(process.argv[1]);"
        "const people = {};"
        "m.rememberPerson(people, {id: 21, label: 'Priya Shah', secondary: 'priya'});"
        "process.stdout.write(JSON.stringify(m.mirrorPerson(21, people, 'Unknown person')));"
    )
    result = subprocess.run(  # fixed script
        [_node(), "--input-type=module", "-e", script, PANEL_JS.as_uri()],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    person = json.loads(result.stdout)
    assert person["label"] == "Priya Shah"
    assert person["secondary"] == "priya"
    assert person["unknown"] is False


@pytest.mark.parametrize(("stored", "copied"), [({}, True), ({"comments": True}, True), ({"comments": False}, False)])
def test_the_comments_box_is_ticked_unless_it_was_cleared(stored: dict[str, Any], copied: bool) -> None:
    """The block replaces the stored one as a whole, so a save always sends the choice."""
    assert _call("mirrorBlock", {**FORM, **stored})["comments"] is copied
    assert 'x-model="form.comments"' in PANEL.read_text()
