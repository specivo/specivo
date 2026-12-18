"""One own-issue rule for people and their agents (world: ``own_visibility_agent_world``).

An issue an agent creates while working for a person records that person
(``issues.on_behalf_of_id``) and is the person's own everywhere, not only for
seeing it: in their own session they resolve its threads without
``edit_issues`` and add files to it with ``add_issues`` alone.

The agent's authorship counts only for the person it works for now. Moved to
another person, it lends the new person no authorship rights on the previous
person's issues (the guard refuses), and under the ``own`` visibility it no
longer sees them by authorship (list, issue page, search, live updates),
nor an issue assigned to it that the new person cannot see (an agent reads
only what its person may; the administrator's user page lists such issues).
An issue that records nobody
(NULL) counts for no person's agent. People's own issues and autonomous
agents work as before.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.attachment import Attachment
from specivo.models.journal import Journal
from specivo.models.role import Role
from specivo.realtime.topics import Grant, TopicRef, authorise
from specivo.services import attachment_service
from specivo.services.auth_service import _make_access_token
from specivo.services.journal_service import JournalService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.own_visibility_agent_world import REFUSED, World, add_key, build_world, join, stored_issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SUBJECT = "Supplier contract renewal"
PDF = b"%PDF-1.4\n% own rule\n"

#: Extra roles: ``Creator`` sees only its holder's own issues and may only create them;
#: ``Adder`` sees every issue and may only create issues.
_EXTRA_ROLES = {"Creator": "own", "Adder": "default"}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    """The base world plus ``pat`` (``Creator``), ``pia`` (``Adder``), and agents.

    ``for_pat`` (``Writer``) works for ``pat``; ``own_agent`` (``Own``) works
    for ``omar``; ``own_loner`` (``Own``) works for nobody.
    """
    w = await build_world(db_session, "OWR")
    for name, visibility in _EXTRA_ROLES.items():
        role = Role(
            name=f"OWR {name}", permissions=["view_issues", "add_issues"], builtin=0, issues_visibility=visibility
        )
        db_session.add(role)
        w.roles[name] = role
    await db_session.flush()
    for name, role_name in (("pat", "Creator"), ("pia", "Adder")):
        person = UserFactory.build(login=f"owr_{name}", status="active")
        db_session.add(person)
        await db_session.flush()
        await join(db_session, person, w.project, w.roles[role_name])
        w.users[name] = person
    for name, role_name, works_for in (
        ("for_pat", "Writer", "pat"),
        ("own_agent", "Own", "omar"),
        ("own_loner", "Own", None),
    ):
        account = ServiceAccountFactory.build(
            login=f"owr_{name}", status="active", works_for_id=w.user(works_for).id if works_for else None
        )
        db_session.add(account)
        await db_session.flush()
        await join(db_session, account, w.project, w.roles[role_name])
        w.users[name] = account
        await add_key(db_session, w, name)
    await add_key(db_session, w, "pat")
    await db_session.commit()
    clear_role_cache(db_session)
    return w


@pytest.fixture(autouse=True)
def upload_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(attachment_service, "_upload_dir", tmp_path)
    return tmp_path


def _session_headers(w: World, who: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(w.user(who), get_settings())}"}


async def _send(
    client: AsyncClient, w: World, who: str, method: str, url: str, *, session: bool = False, **kwargs: Any
) -> Response:
    """*method* on ``/api/v1{url}`` as *who*: through their API key, or in their own session (a login token)."""
    headers = _session_headers(w, who) if session else {"Authorization": f"Bearer {w.keys[who]}"}
    return await client.request(method, f"/api/v1{url}", headers=headers, **kwargs)


async def _create(client: AsyncClient, w: World, who: str, **fields: Any) -> dict[str, Any]:
    body = {"project_key": w.project.key, "tracker_id": w.tracker.id, "subject": SUBJECT, **fields}
    resp = await _send(client, w, who, "POST", f"/projects/{w.project.key}/issues/", json=body)
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


async def _move(db: AsyncSession, w: World, agent: str, to: str | None) -> None:
    """An administrator makes *agent* work for *to* (None: for nobody)."""
    w.user(agent).works_for_id = w.user(to).id if to else None
    await db.commit()
    clear_role_cache(db)


async def _comment(db: AsyncSession, issue: dict[str, Any], w: World, who: str) -> int:
    """A comment by *who* on *issue*, written directly (no principal): its id."""
    stored = await stored_issue(db, issue["id"])
    journal = await JournalService().add_comment(db, stored, w.user(who), "Is the draft ready?")
    await db.commit()
    return journal.id


async def _resolve(
    client: AsyncClient, w: World, who: str, issue: dict[str, Any], journal_id: int, *, session: bool = False
) -> Response:
    url = f"/issues/{issue['key']}/journals/{journal_id}/resolve/"
    return await _send(client, w, who, "POST", url, session=session, json={"summary": "Answered"})


async def _attach(client: AsyncClient, w: World, who: str, issue: dict[str, Any], *, session: bool = False) -> Response:
    return await _send(
        client,
        w,
        who,
        "POST",
        "/attachments/",
        session=session,
        data={"container_type": "Issue", "container_id": str(issue["id"])},
        files={"file": ("terms.pdf", PDF, "application/pdf")},
    )


async def _is_resolved(db: AsyncSession, journal_id: int) -> bool:
    stmt = select(Journal.is_resolved).where(Journal.id == journal_id).execution_options(populate_existing=True)
    return bool(await db.scalar(stmt))


async def _file_count(db: AsyncSession, issue_id: int) -> int:
    stmt = select(Attachment.id).where(Attachment.container_type == "Issue", Attachment.container_id == issue_id)
    return len(list(await db.scalars(stmt)))


def _refused(resp: Response) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED, resp.text


async def _listed_keys(client: AsyncClient, w: World, who: str) -> set[str]:
    resp = await _send(client, w, who, "GET", f"/projects/{w.project.key}/issues/")
    assert resp.status_code == 200, resp.text
    return {item["key"] for item in resp.json()["items"]}


async def _found_ids(client: AsyncClient, w: World, who: str) -> set[int]:
    resp = await _send(client, w, who, "GET", "/search/", params={"q": "renewal", "scope": "issues"})
    assert resp.status_code == 200, resp.text
    return {item["id"] for item in resp.json()["items"] if item["result_type"] == "issue"}


async def _sees(client: AsyncClient, db: AsyncSession, w: World, who: str, issue: dict[str, Any]) -> list[bool]:
    """Whether *who* sees *issue* in the list, on its page, in search and as a live-update topic."""
    page = await _send(client, w, who, "GET", f"/issues/{issue['key']}/")
    assert page.status_code in (200, 404), page.text
    grant = await authorise(db, w.user(who).id, TopicRef("issue", issue["key"]))
    return [
        issue["key"] in await _listed_keys(client, w, who),
        page.status_code == 200,
        issue["id"] in await _found_ids(client, w, who),
        isinstance(grant, Grant),
    ]


# ---------------------------------------------------------------------------
# The person: an issue their agent created for them is theirs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("session", [True, False], ids=["session", "own-key"])
async def test_the_person_resolves_threads_on_an_issue_their_agent_created_for_them(
    client: AsyncClient, db_session: AsyncSession, world: World, session: bool
) -> None:
    """``pat`` holds no ``edit_issues``: the issue being theirs is enough, as for one they created."""
    w = world
    issue = await _create(client, w, "for_pat")
    journal_id = await _comment(db_session, issue, w, "for_pat")
    resp = await _resolve(client, w, "pat", issue, journal_id, session=session)
    assert resp.status_code == 200, resp.text
    assert await _is_resolved(db_session, journal_id)


@pytest.mark.parametrize("session", [True, False], ids=["session", "own-key"])
async def test_the_person_attaches_files_to_an_issue_their_agent_created_for_them(
    client: AsyncClient, db_session: AsyncSession, world: World, session: bool
) -> None:
    """``pat`` holds only ``add_issues``: it covers files on issues created by them or for them."""
    w = world
    issue = await _create(client, w, "for_pat")
    resp = await _attach(client, w, "pat", issue, session=session)
    assert resp.status_code == 201, resp.text
    assert await _file_count(db_session, issue["id"]) == 1


async def test_the_persons_own_issue_works_as_before(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _create(client, w, "pat")
    journal_id = await _comment(db_session, issue, w, "pat")
    assert (await _resolve(client, w, "pat", issue, journal_id, session=True)).status_code == 200
    assert (await _attach(client, w, "pat", issue, session=True)).status_code == 201


async def test_another_persons_issue_still_needs_the_permissions(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``pia`` sees every issue, but one the agent created for ``pat`` is not hers."""
    w = world
    issue = await _create(client, w, "for_pat")
    journal_id = await _comment(db_session, issue, w, "for_pat")
    assert (await _resolve(client, w, "pia", issue, journal_id, session=True)).status_code == 403
    assert (await _attach(client, w, "pia", issue, session=True)).status_code == 403
    assert not await _is_resolved(db_session, journal_id)
    assert await _file_count(db_session, issue["id"]) == 0


# ---------------------------------------------------------------------------
# The agent: its authorship counts only for the person it works for now
# ---------------------------------------------------------------------------


async def test_the_agent_resolves_and_attaches_on_the_issue_it_created_for_its_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``pat`` may neither edit issues nor comment: the issue is theirs, so the agent may."""
    w = world
    issue = await _create(client, w, "for_pat")
    journal_id = await _comment(db_session, issue, w, "for_pat")
    assert (await _resolve(client, w, "for_pat", issue, journal_id)).status_code == 200
    assert (await _attach(client, w, "for_pat", issue)).status_code == 201


async def test_the_guard_refuses_resolve_and_attach_on_an_issue_created_for_an_earlier_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Moved to ``pia``, who sees the issue but holds only ``add_issues``: pat's issue is not hers."""
    w = world
    issue = await _create(client, w, "for_pat")
    journal_id = await _comment(db_session, issue, w, "for_pat")
    await _move(db_session, w, "for_pat", "pia")

    _refused(await _resolve(client, w, "for_pat", issue, journal_id))
    _refused(await _attach(client, w, "for_pat", issue))
    assert not await _is_resolved(db_session, journal_id)
    assert await _file_count(db_session, issue["id"]) == 0


async def test_an_issue_that_records_nobody_counts_for_no_persons_agent(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``loner`` created the issue autonomously (NULL); working for ``pia`` now, its authorship lends her nothing."""
    w = world
    issue = await _create(client, w, "loner")
    assert (await stored_issue(db_session, issue["id"])).on_behalf_of_id is None
    journal_id = await _comment(db_session, issue, w, "loner")
    await _move(db_session, w, "loner", "pia")

    _refused(await _resolve(client, w, "loner", issue, journal_id))
    _refused(await _attach(client, w, "loner", issue))


async def test_an_autonomous_agent_keeps_its_authorship_rights(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _create(client, w, "loner")
    journal_id = await _comment(db_session, issue, w, "loner")
    assert (await _resolve(client, w, "loner", issue, journal_id)).status_code == 200
    assert (await _attach(client, w, "loner", issue)).status_code == 201


# ---------------------------------------------------------------------------
# Reading: a moved agent no longer sees the previous person's issues by authorship
# ---------------------------------------------------------------------------


async def test_a_moved_agent_stops_seeing_the_previous_persons_issues(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``own_agent`` sees only its own issues; moved from ``omar`` to ``nina``, omar's are no longer its own."""
    w = world
    issue = await _create(client, w, "own_agent", is_private=True)
    assert await _sees(client, db_session, w, "own_agent", issue) == [True] * 4

    await _move(db_session, w, "own_agent", "nina")
    assert await _sees(client, db_session, w, "own_agent", issue) == [False] * 4
    # The person it was created for keeps it.
    assert await _sees(client, db_session, w, "omar", issue) == [True] * 4


async def test_a_moved_agent_no_longer_sees_an_issue_assigned_to_it_that_its_person_cannot(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _create(client, w, "own_agent", assigned_to_id=w.user("own_agent").id)
    await _move(db_session, w, "own_agent", "nina")
    assert await _sees(client, db_session, w, "own_agent", issue) == [False] * 4


async def test_moved_back_the_agent_sees_them_again(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _create(client, w, "own_agent")
    await _move(db_session, w, "own_agent", "nina")
    await _move(db_session, w, "own_agent", "omar")
    assert await _sees(client, db_session, w, "own_agent", issue) == [True] * 4


async def test_an_agent_for_a_person_does_not_see_its_issues_that_record_nobody(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """``own_loner`` created the issue autonomously; once it works for ``omar`` the issue is nobody's own."""
    w = world
    issue = await _create(client, w, "own_loner")
    await _move(db_session, w, "own_loner", "omar")
    assert await _sees(client, db_session, w, "own_loner", issue) == [False] * 4
    assert await _sees(client, db_session, w, "omar", issue) == [False] * 4


async def test_an_autonomous_agent_sees_what_it_created_autonomously(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _create(client, w, "own_loner", is_private=True)
    assert await _sees(client, db_session, w, "own_loner", issue) == [True] * 4


async def test_an_agent_made_autonomous_stops_seeing_its_persons_issues(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _create(client, w, "own_agent")
    await _move(db_session, w, "own_agent", None)
    assert await _sees(client, db_session, w, "own_agent", issue) == [False] * 4


async def test_a_persons_own_issues_are_unchanged(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    issue = await _create(client, w, "omar", is_private=True)
    assert await _sees(client, db_session, w, "omar", issue) == [True] * 4


async def test_moving_an_agent_re_resolves_its_live_update_grants(
    db_session: AsyncSession, world: World, realtime_recorder: Any
) -> None:
    """Its own issues follow its person, so its subscriptions are checked again once the move commits."""
    from specivo.realtime.envelope import MessageType
    from specivo.services.agent_owner_service import AgentOwnerService

    w = world
    realtime_recorder.flush()
    agent = w.user("own_agent")
    assert await AgentOwnerService().set_works_for(db_session, agent, w.user("nina").id, actor=w.user("alex"))
    await db_session.commit()
    control = [e for e in realtime_recorder.flush() if e.type == MessageType.CONTROL_ACCESS_CHANGED]
    assert [e.payload for e in control] == [{"user_id": agent.id}]
