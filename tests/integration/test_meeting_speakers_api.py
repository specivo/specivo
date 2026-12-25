"""Speakers of a meeting over REST: automatic matching at import, mapping by hand, who mapped, and who may see it.

Every call goes through a non-admin user's API key. The list shape; the
patch variants (a user by id and by login, an external participant by id, a
new one by name, nobody) and their validation; the permission and visibility
matrix (403 without ``manage_meetings``, 404 for a meeting the caller cannot
open, with no label or name in the body); "on behalf of" (a person's own key
records that person, an agent records its account and its person, an agent
whose person lacks the permission gets 403 ``on_behalf_of_not_permitted``,
one whose person cannot open the meeting gets 404 and a refusal audit row);
and that a mapping gives the mapped user no access.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Speaker
from specivo.mcp.register.meetings import specivo_meeting_speakers, specivo_show_meeting
from specivo.models.meeting import ExternalParticipant
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.permission_service import clear_role_cache
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import UserFactory
from tests.integration import mcp_meeting_world
from tests.integration.browser_session import browser_headers
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET_LABEL = "Chanida Boonmee"
SECRET_TEXT = "The acquisition closes in March"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSK")


def _vtt(*cues: tuple[str, str]) -> bytes:
    body = "WEBVTT\n\n" + "".join(
        f"00:00:{i:02d}.000 --> 00:00:{i:02d}.900\n<v {speaker}>{text}</v>\n\n"
        for i, (speaker, text) in enumerate(cues)
    )
    return body.encode()


async def _import(client: AsyncClient, world: World, number: int, content: bytes, who: str = "author") -> Response:
    files = {"file": ("call.vtt", content, "text/vtt")}
    resp = await call(client, world, who, "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    return resp


async def _speakers(client: AsyncClient, world: World, number: int, who: str = "author") -> dict[str, dict]:
    resp = await call(client, world, who, "GET", f"{world.base}{number}/speakers/")
    assert resp.status_code == 200, resp.text
    return {s["label"]: s for s in resp.json()["items"]}


async def _patch(client: AsyncClient, world: World, number: int, speaker_id: int, who: str, **body: object) -> Response:
    return await call(client, world, who, "PATCH", f"{world.base}{number}/speakers/{speaker_id}/", json=body)


async def _rename(db: AsyncSession, world: World, who: str, display_name: str) -> None:
    world.user(who).display_name = display_name
    await db.commit()


async def _meeting_with(client: AsyncClient, world: World, *cues: tuple[str, str], **fields: object) -> int:
    number = int((await create_meeting(client, world, **fields))["number"])
    await _import(client, world, number, _vtt(*cues))
    return number


# ---------------------------------------------------------------------------
# Automatic matching (criteria 1 to 3)
# ---------------------------------------------------------------------------


async def test_criterion_1_import_maps_a_participant_and_leaves_a_diarisation_label(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _rename(db_session, world, "participant", "Alex Kim")
    number = await _meeting_with(
        client,
        world,
        ("Alex Kim", "We ship on Friday."),
        ("SPEAKER_01", "Agreed."),
        ("Alex Kim", "Then the notes."),
        participants=[{"user_id": world.user("participant").id}],
    )
    resp = await call(client, world, "member", "GET", f"{world.base}{number}/speakers/")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_count"] == 2
    alex, unknown = body["items"]
    participant = world.user("participant")
    assert alex["label"] == "Alex Kim" and alex["name"] == "Alex Kim"
    assert alex["passage_count"] == 2 and alex["sample_passage_number"] == 1
    assert alex["user"] == {"id": participant.id, "login": participant.login, "name": "Alex Kim"}
    assert alex["external"] is None
    assert alex["mapped_by"] == "auto" and alex["mapped_by_user"] is None and alex["on_behalf_of"] is None
    assert alex["via_api_key"] is False
    assert unknown["label"] == "SPEAKER_01" and unknown["name"] == "SPEAKER_01"
    assert unknown["user"] is None and unknown["external"] is None and unknown["mapped_by"] is None
    assert unknown["passage_count"] == 1 and unknown["sample_passage_number"] == 2

    passages = await call(client, world, "member", "GET", f"{world.base}{number}/passages/")
    assert [(p["speaker"], p["speaker_name"]) for p in passages.json()["items"]] == [
        ("Alex Kim", "Alex Kim"),
        ("SPEAKER_01", "SPEAKER_01"),
        ("Alex Kim", "Alex Kim"),
    ]


async def test_criterion_2_two_members_of_one_name_leave_the_label_unmapped(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _rename(db_session, world, "member", "Sam Lee")
    await _rename(db_session, world, "manager", "Sam Lee")
    number = await _meeting_with(client, world, ("Sam Lee", "Hello."))
    speaker = (await _speakers(client, world, number))["Sam Lee"]
    assert speaker["user"] is None and speaker["mapped_by"] is None


async def test_criterion_3_case_and_spaces_are_ignored_but_partial_names_do_not_match(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _rename(db_session, world, "member", "Alex Kim")
    number = await _meeting_with(client, world, ("ALEX KIM", "One."), ("alex kim", "Two."), ("Alex", "Three."))
    speakers = await _speakers(client, world, number)
    assert speakers["ALEX KIM"]["user"]["id"] == world.user("member").id
    assert speakers["alex kim"]["user"]["id"] == world.user("member").id
    assert speakers["Alex"]["user"] is None


# ---------------------------------------------------------------------------
# Mapping by hand
# ---------------------------------------------------------------------------


async def test_patch_variants(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await _meeting_with(client, world, ("SPEAKER_01", "One."), ("SPEAKER_02", "Two."))
    speakers = await _speakers(client, world, number)
    first, second = speakers["SPEAKER_01"]["id"], speakers["SPEAKER_02"]["id"]
    member = world.user("member")

    by_login = await _patch(client, world, number, first, "author", user_login=member.login.upper())
    assert by_login.status_code == 200, by_login.text
    assert by_login.json()["user"]["id"] == member.id and by_login.json()["name"] == member.display_name

    by_id = await _patch(client, world, number, first, "author", user_id=world.user("participant").id)
    assert by_id.json()["user"]["id"] == world.user("participant").id

    guest = ExternalParticipant(project_id=world.project.id, name="Somchai Jaidee", origin="person")
    db_session.add(guest)
    await db_session.commit()
    external = await _patch(client, world, number, second, "author", external_participant_id=guest.id)
    assert external.status_code == 200, external.text
    assert external.json()["external"]["id"] == guest.id and external.json()["name"] == "Somchai Jaidee"
    assert external.json()["user"] is None

    nobody = await _patch(client, world, number, second, "author")
    assert nobody.status_code == 200
    assert nobody.json()["external"] is None and nobody.json()["name"] == "SPEAKER_02"
    assert nobody.json()["mapped_by"] == "person"


async def test_criterion_4_a_new_external_name_is_created_once_and_reused(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting_with(client, world, ("SPEAKER_01", "One."), ("SPEAKER_02", "Two."))
    speakers = await _speakers(client, world, number)
    first = await _patch(client, world, number, speakers["SPEAKER_01"]["id"], "author", external_name="Kanya Srisuk")
    second = await _patch(
        client, world, number, speakers["SPEAKER_02"]["id"], "author", external_name="  kanya   SRISUK "
    )
    assert first.status_code == 200 and second.status_code == 200, (first.text, second.text)
    assert first.json()["external"]["id"] == second.json()["external"]["id"]
    count = await db_session.scalar(
        select(func.count()).where(
            ExternalParticipant.project_id == world.project.id, func.lower(ExternalParticipant.name) == "kanya srisuk"
        )
    )
    assert count == 1


async def test_criterion_5_replace_keeps_hand_made_mappings(client: AsyncClient, world: World) -> None:
    number = await _meeting_with(client, world, ("SPEAKER_01", "One."), ("SPEAKER_02", "Two."))
    speakers = await _speakers(client, world, number)
    await _patch(client, world, number, speakers["SPEAKER_01"]["id"], "author", user_id=world.user("member").id)
    await _import(client, world, number, _vtt(("SPEAKER_01", "New one."), ("SPEAKER_03", "Three.")))
    after = await _speakers(client, world, number)
    assert set(after) == {"SPEAKER_01", "SPEAKER_03"}
    assert after["SPEAKER_01"]["user"]["id"] == world.user("member").id
    assert after["SPEAKER_01"]["mapped_by"] == "person"


async def test_validation(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await _meeting_with(client, world, ("SPEAKER_01", "One."))
    other = await _meeting_with(client, world, ("SPEAKER_09", "Nine."))
    speaker_id = (await _speakers(client, world, number))["SPEAKER_01"]["id"]
    other_id = (await _speakers(client, world, other))["SPEAKER_09"]["id"]

    both = await _patch(client, world, number, speaker_id, "author", user_id=world.user("member").id, external_name="X")
    assert both.status_code == 422
    unknown_login = await _patch(client, world, number, speaker_id, "author", user_login="nobody-by-that-login")
    assert unknown_login.status_code == 422
    unknown_user = await _patch(client, world, number, speaker_id, "author", user_id=987654321)
    assert unknown_user.status_code == 422
    foreign = ExternalParticipant(project_id=world.other.id, name="Elsewhere Person", origin="person")
    db_session.add(foreign)
    await db_session.commit()
    wrong_project = await _patch(client, world, number, speaker_id, "author", external_participant_id=foreign.id)
    assert wrong_project.status_code == 422
    # Service accounts and blank targets are refused.
    agent = await _patch(client, world, number, speaker_id, "author", user_id=world.user("agent").id)
    assert agent.status_code == 422
    blank = await _patch(client, world, number, speaker_id, "author", external_name="   ")
    assert blank.status_code == 422
    # A speaker of another meeting is not found through this one.
    assert (await _patch(client, world, number, other_id, "author")).status_code == 404
    assert (await _speakers(client, world, other))["SPEAKER_09"]["mapped_by"] is None


async def test_a_mapping_is_audited_without_names(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await _meeting_with(client, world, (SECRET_LABEL, "One."))
    speaker_id = (await _speakers(client, world, number))[SECRET_LABEL]["id"]
    resp = await _patch(client, world, number, speaker_id, "author", external_name="Somchai Jaidee")
    assert resp.status_code == 200
    rows = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == "meeting_speaker_mapped",
                        SecurityAuditLog.project_id == world.project.id,
                    )
                )
            )
        ).scalars()
    )
    assert len(rows) == 1
    details = rows[0].details
    assert details["number"] == number and details["speaker_id"] == speaker_id
    assert details["target"] == "external" and details["mapped_by"] == "person"
    assert SECRET_LABEL not in str(details) and "Somchai" not in str(details)


# ---------------------------------------------------------------------------
# Permissions and visibility (criterion 7)
# ---------------------------------------------------------------------------


async def test_criterion_7_without_manage_meetings_is_403_and_a_hidden_meeting_404(
    client: AsyncClient, world: World
) -> None:
    open_number = await _meeting_with(client, world, ("SPEAKER_01", "One."))
    restricted = await _meeting_with(
        client,
        world,
        (SECRET_LABEL, SECRET_TEXT),
        title="Board call",
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}],
    )
    open_id = (await _speakers(client, world, open_number))["SPEAKER_01"]["id"]
    secret_id = (await _speakers(client, world, restricted))[SECRET_LABEL]["id"]

    # Viewers may list, not map.
    for who in ("member", "participant"):
        resp = await _patch(client, world, open_number, open_id, who)
        assert resp.status_code == 403, (who, resp.text)
    resp = await _patch(client, world, restricted, secret_id, "participant")
    assert resp.status_code == 403
    # Those who cannot open the meeting get 404 for the list and the patch, with nothing of it in the body.
    for who in ("member", "manager", "issues_only", "outsider", "scoped"):
        listed = await call(client, world, who, "GET", f"{world.base}{restricted}/speakers/")
        patched = await _patch(client, world, restricted, secret_id, who, external_name="Someone Else")
        for resp in (listed, patched):
            assert resp.status_code == 404, (who, resp.text)
            assert SECRET_LABEL not in resp.text
    for who in ("issues_only", "outsider", "scoped"):
        assert (await call(client, world, who, "GET", f"{world.base}{open_number}/speakers/")).status_code == 404
    # Without credentials nothing is served.
    anonymous = await call(client, world, None, "GET", f"{world.base}{restricted}/speakers/")
    assert anonymous.status_code == 401 and SECRET_LABEL not in anonymous.text
    # The participant and the author see it; nothing was changed by the refusals.
    speaker = (await _speakers(client, world, restricted, "participant"))[SECRET_LABEL]
    assert speaker["mapped_by"] is None and speaker["external"] is None


async def test_criterion_6_a_mapped_user_gains_no_access(client: AsyncClient, world: World) -> None:
    restricted = await _meeting_with(
        client,
        world,
        (SECRET_LABEL, SECRET_TEXT),
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}],
    )
    url = f"{world.base}{restricted}/"
    speaker_id = (await _speakers(client, world, restricted))[SECRET_LABEL]["id"]
    resp = await _patch(client, world, restricted, speaker_id, "author", user_id=world.user("member").id)
    assert resp.status_code == 200
    for path in ("", "speakers/", "passages/"):
        denied = await call(client, world, "member", "GET", f"{url}{path}")
        assert denied.status_code == 404, path
        assert SECRET_TEXT not in denied.text and SECRET_LABEL not in denied.text
    listed = await call(client, world, "member", "GET", world.base)
    assert all(m["number"] != restricted for m in listed.json()["items"])

    # Asked for explicitly, the mapping makes them a participant.
    resp = await _patch(
        client, world, restricted, speaker_id, "author", user_id=world.user("member").id, add_participant=True
    )
    assert resp.status_code == 200
    assert (await call(client, world, "member", "GET", url)).status_code == 200


async def test_a_user_the_reader_may_not_list_is_not_named(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """A user known only in another project is "Someone" to a reader of this one; the label stays the name."""
    stranger = UserFactory.build(login="msk_stranger", display_name="Hidden Person", status="active")
    db_session.add(stranger)
    await db_session.flush()
    role = Role(name="MSK stranger role", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add(role)
    await db_session.flush()
    await join(db_session, stranger, world.other, role)
    # Members of this project list only the members of the projects they reach.
    await db_session.execute(
        update(Role).where(Role.name.like("MSK %")).values(users_visibility=USERS_VISIBILITY_MEMBERS)
    )
    await db_session.commit()
    clear_role_cache(db_session)
    number = await _meeting_with(client, world, ("SPEAKER_03", "Three."))
    speaker_id = (await _speakers(client, world, number))["SPEAKER_03"]["id"]
    # The author may not list the stranger either, so may not name them; an administrator may.
    resp = await _patch(client, world, number, speaker_id, "author", user_id=stranger.id)
    assert resp.status_code == 422
    admin_resp = await _patch(client, world, number, speaker_id, "admin", user_id=stranger.id)
    assert admin_resp.status_code == 200, admin_resp.text

    seen = await call(client, world, "member", "GET", f"{world.base}{number}/speakers/")
    assert "Hidden Person" not in seen.text and "msk_stranger" not in seen.text
    speaker = seen.json()["items"][0]
    assert speaker["user"] == {"id": None, "login": None, "name": "Someone"}
    assert speaker["name"] == "SPEAKER_03"
    passages = await call(client, world, "member", "GET", f"{world.base}{number}/passages/")
    assert "Hidden Person" not in passages.text
    assert passages.json()["items"][0]["speaker_name"] == "SPEAKER_03"


# ---------------------------------------------------------------------------
# On behalf of
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("channel", ["own_key", "agent_key", "session"])
@pytest.mark.usefixtures("tool_engine", "use_test_session")
async def test_mapping_provenance_across_surfaces(
    client: AsyncClient, world: World, db_session: AsyncSession, channel: str
) -> None:
    number = await _meeting_with(client, world, ("SPEAKER_01", "One."))
    speaker_id = (await _speakers(client, world, number))["SPEAKER_01"]["id"]
    agent = channel == "agent_key"
    actor = world.user("agent_for_author" if agent else "author")
    author = world.user("author")
    principal_id = author.id if agent else None
    target = world.user("member")
    web_url = f"/projects/{world.project.key}/meetings/{number}/speakers/"
    how = "agent" if agent else "person"

    if channel == "session":
        saved = await client.post(
            f"{web_url}{speaker_id}/",
            data={"target": f"u:{target.id}"},
            headers={**await browser_headers(client, actor.login), "HX-Request": "true"},
        )
    else:
        saved = await _patch(
            client, world, number, speaker_id, "agent_for_author" if agent else "author", user_id=target.id
        )
    assert saved.status_code == 200, saved.text
    if channel != "session":
        assert (saved.json()["on_behalf_of"] or {}).get("id") == principal_id

    body = (await _speakers(client, world, number, "member"))["SPEAKER_01"]
    assert body["mapped_by"] == how
    assert body["via_api_key"] is (channel != "session")
    assert body["own_key"] is (channel == "own_key")
    assert body["mapped_by_user"]["id"] == actor.id
    assert (body["on_behalf_of"] or {}).get("id") == principal_id
    assert body["user"]["id"] == target.id

    speaker = await db_session.get(Speaker, speaker_id, populate_existing=True)
    assert speaker is not None
    assert (speaker.mapped_by, speaker.mapped_by_id, speaker.mapped_on_behalf_of_id) == (how, actor.id, principal_id)
    assert (speaker.mapped_via_api_key_id is not None) is (channel != "session")

    page = await client.get(web_url, headers=await browser_headers(client, target.login))
    assert page.status_code == 200, page.text
    byline = page.text.split('data-testid="speaker-how">', 1)[1].split("</span>", 1)[0].strip()
    expected = f"Mapped by {actor.display_name}"
    if agent:
        expected += f" on behalf of {author.display_name}"
    assert byline == expected

    ref = f"meeting:{world.project.key}/{number}"
    byline = f"mapped by {actor.display_name} ({actor.login})"
    if agent:
        byline += f" for {author.display_name} ({author.login})"
    for tool, kwargs in [(specivo_meeting_speakers, {}), (specivo_show_meeting, {"include": ["speakers"]})]:
        result = await mcp_meeting_world.call(world, "member", tool, ref=ref, **kwargs)
        assert any(line.endswith(byline) for line in result.splitlines()), result

    audit = await db_session.scalar(
        only_own_audit_rows(
            select(SecurityAuditLog).where(
                SecurityAuditLog.project_id == world.project.id,
                SecurityAuditLog.event_type == "meeting_speaker_mapped",
                SecurityAuditLog.user_id == actor.id,
            )
        )
    )
    assert audit is not None
    assert audit.details["mapped_by"] == how
    assert audit.details.get("on_behalf_of") == principal_id


async def test_an_agent_whose_person_lacks_manage_meetings_is_refused(client: AsyncClient, world: World) -> None:
    """The agent is an editor, the member it works for only views meetings: 403 ``on_behalf_of_not_permitted``."""
    number = await _meeting_with(client, world, ("SPEAKER_01", "One."))
    speaker_id = (await _speakers(client, world, number))["SPEAKER_01"]["id"]
    resp = await _patch(client, world, number, speaker_id, "agent", user_id=world.user("member").id)
    assert resp.status_code == 403
    assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    assert (await _speakers(client, world, number))["SPEAKER_01"]["mapped_by"] is None


async def test_an_agent_for_a_non_participant_cannot_map_in_a_restricted_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The account is a participant and may delete meetings; its person is not: 404, audited, nothing changed."""
    await forget_audit_throttle()
    restricted = await _meeting_with(
        client,
        world,
        (SECRET_LABEL, SECRET_TEXT),
        visibility="participants",
        participants=[{"user_id": world.user("agent_for_deleter").id}],
    )
    speaker_id = (await _speakers(client, world, restricted))[SECRET_LABEL]["id"]
    listed = await call(client, world, "agent_for_deleter", "GET", f"{world.base}{restricted}/speakers/")
    assert listed.status_code == 404 and SECRET_LABEL not in listed.text
    resp = await _patch(client, world, restricted, speaker_id, "agent_for_deleter", external_name="Kanya Srisuk")
    assert resp.status_code == 404 and SECRET_LABEL not in resp.text
    assert (await _speakers(client, world, restricted))[SECRET_LABEL]["mapped_by"] is None
    refusals = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == "on_behalf_of_refused",
                        SecurityAuditLog.user_id == world.user("agent_for_deleter").id,
                    )
                )
            )
        ).scalars()
    )
    assert refusals and refusals[-1].details["reason"] == "on_behalf_of_not_permitted"
    assert SECRET_LABEL not in str(refusals[-1].details)


async def test_anonymous_readers_of_a_public_project_get_no_speakers(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions

    world.project.is_public = True
    await db_session.commit()
    admin = world.user("admin")
    await set_anonymous_permissions(db_session, world.project, ["view_issues", "view_wiki"], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[world.project.key])
    await db_session.commit()
    await _rename(db_session, world, "member", "Alex Kim")
    number = await _meeting_with(client, world, ("Alex Kim", "One."))
    for path in ("speakers/", "passages/"):
        resp = await call(client, world, None, "GET", f"{world.base}{number}/{path}")
        assert resp.status_code in (401, 404), path
        assert "Alex Kim" not in resp.text
