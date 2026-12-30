"""Every write of the meetings area, as data, for the on-behalf-of sweep.

Not a test module. ``test_meetings_on_behalf_sweep.py`` runs :data:`WRITES` as two service accounts of the canary
world:

- ``agent_S`` (``agent``): a participant of the restricted meeting that works for ``member``, who is not one.
  Every write on the meeting is refused as a missing meeting (404, nothing written, no canary in the answer),
  except the creates and updates that would leave its person outside the meeting (403
  ``on_behalf_of_not_permitted``);
- ``agent_T`` (``agent_for_deleter``): a participant working for a participant. Its write succeeds and its record
  names both the account and the person.

``test_leak_registry.py`` checks :data:`WRITES` against the routers: a new write route of the meetings area with
no entry here (or in ``EXEMPT_WRITES`` with a reason) fails the build.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.excerpt import Excerpt, ExcerptPart
from specivo.conversations.models.passage import (
    Passage,
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
    Speaker,
)
from specivo.models.attachment import Attachment
from specivo.models.concept import ConceptMention
from specivo.models.decision import Decision, DecisionDecider, DecisionLink
from specivo.models.knowledge_health import KnowledgeFindingDismissal
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingLink, MeetingParticipant
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.meeting_proposal import MeetingProposal
from specivo.models.meeting_series import (
    MeetingSeries,
    MeetingSeriesParticipant,
    MeetingSeriesSpeaker,
    MeetingSeriesTopic,
)
from specivo.models.notification import Notification
from specivo.models.passage_link import PassageLink
from tests.integration.leak_surfaces import (
    CHAT_REASON,
    PEOPLE_REASON,
    REQUEST_REASON,
    SOURCE_REASON,
    SUGGESTION_REASON,
)
from tests.integration.leak_world import CanaryWorld
from tests.integration.meeting_world import call
from tests.integration.passage_link_helpers import vtt

#: What a refusal for an agent whose person may not open the meeting is.
HIDDEN = 404

Request = Callable[[AsyncClient, CanaryWorld, str], Awaitable[Response]]


@dataclass(frozen=True)
class WriteCase:
    """One write route: how to call it as *who*, what the hidden and the allowed agent get."""

    id: str
    method: str
    route: str
    request: Request
    #: Statuses of the agent whose person may open the meeting.
    ok: tuple[int, ...] = (200, 201, 204)
    #: The status the agent whose person may not open it gets.
    hidden: tuple[int, ...] = (HIDDEN,)
    #: Whether the write changes the fingerprint when it succeeds (a refused redaction attempt changes nothing).
    writes: bool = True
    note: str = ""
    #: A visible object the agent may change but whose answer must not carry the meeting (a decision's source).
    visible: bool = False
    depends: tuple[str, ...] = field(default=())
    #: A refusal must equal the answer for a missing meeting (:class:`MissingTwin`); False for the writes that name
    #: no existing meeting object (creates, a visible decision, an occurrence of the series).
    twin: bool = True


def _base(cw: CanaryWorld) -> str:
    return f"{cw.world.base}{cw.number}"


async def fingerprint(db: AsyncSession, cw: CanaryWorld) -> dict[str, Any]:
    """What the meetings area holds, read from the tables: every row of the tables a meetings write may touch."""
    out: dict[str, Any] = {}
    for model in (
        Meeting,
        MeetingParticipant,
        MeetingLink,
        PassageLink,
        MeetingActionItem,
        MeetingProposal,
        Decision,
        ExternalParticipant,
        Attachment,
        MeetingSeries,
        Excerpt,
        ExcerptPart,
        Speaker,
        KnowledgeFindingDismissal,
        Passage,
        PassageRevision,
        PassageRevisionOriginal,
        PassageRedaction,
        MeetingSeriesParticipant,
        MeetingSeriesSpeaker,
        MeetingSeriesTopic,
        Notification,
        ConceptMention,
        DecisionLink,
        DecisionDecider,
    ):
        table = model.__table__
        order = list(table.primary_key.columns)
        rows = (await db.execute(select(*table.c).order_by(*order))).all()
        out[model.__name__] = tuple(tuple(row) for row in rows)
    return out


async def _json(client: AsyncClient, cw: CanaryWorld, who: str, path: str, **params: Any) -> Any:
    resp = await call(client, cw.world, "author", "GET", path, params=params or None)
    assert resp.status_code == 200, (path, resp.text)
    return resp.json()


async def _lock(client: AsyncClient, cw: CanaryWorld) -> int:
    return int((await _json(client, cw, "author", f"{_base(cw)}/"))["lock_version"])


async def _passage_lock(client: AsyncClient, cw: CanaryWorld, number: int) -> int:
    items = (await _json(client, cw, "author", f"{_base(cw)}/passages/"))["items"]
    return int(next(p for p in items if p["number"] == number)["lock_version"])


async def _link_id(client: AsyncClient, cw: CanaryWorld, target: str, *, pending: bool = False) -> int:
    items = (await _json(client, cw, "author", f"{_base(cw)}/passage-links/"))["items"]
    found = [
        i for i in items
        if i["target_ref"] == target and (not pending or i["provenance"]["confirmation"] == "unconfirmed")
    ]  # fmt: skip
    return int(found[0]["id"])


def _project(cw: CanaryWorld) -> str:
    return f"/api/v1/projects/{cw.key}"


def _req(method: str, path: Callable[[CanaryWorld], str], **kw: Any) -> Request:
    async def run(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
        return await call(client, cw.world, who, method, path(cw), **kw)

    return run


def _req_with(
    method: str, path: Callable[[CanaryWorld], str], body: Callable[[AsyncClient, CanaryWorld], Awaitable[dict]]
) -> Request:
    async def run(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
        return await call(client, cw.world, who, method, path(cw), **(await body(client, cw)))

    return run


async def _patch_meeting_body(client: AsyncClient, cw: CanaryWorld) -> dict:
    return {"json": {"lock_version": await _lock(client, cw), "notes": "Edited by an agent"}}


async def _participants_body(client: AsyncClient, cw: CanaryWorld) -> dict:
    from tests.integration.leak_world import PARTICIPANTS

    people = [{"user_id": cw.world.user(n).id} for n in PARTICIPANTS if n != "autonomous"] + [
        {"external_participant_id": cw.guest_id}
    ]
    return {"json": {"participants": people}}


async def _transcript_body(client: AsyncClient, cw: CanaryWorld) -> dict:
    files = {"file": ("more.vtt", vtt(("Alex Kim", "One more line.")), "text/vtt")}
    return {"files": files, "data": {"mode": "append", "force_redactions": "true"}}


async def _preview_body(client: AsyncClient, cw: CanaryWorld) -> dict:
    return {"files": {"file": ("p.vtt", vtt(("Alex Kim", "Preview line.")), "text/vtt")}}


async def _passage_edit_body(client: AsyncClient, cw: CanaryWorld) -> dict:
    return {"json": {"lock_version": await _passage_lock(client, cw, 2), "text": "Edited by an agent."}}


async def _speaker_body(client: AsyncClient, cw: CanaryWorld) -> dict:
    return {"json": {"user_id": cw.world.user("author").id}}


async def _media_body(client: AsyncClient, cw: CanaryWorld) -> dict:
    from tests.fixtures import meeting_media as samples

    return {"files": {"file": ("agent.mp3", samples.mp3(), "audio/mpeg")}}


def _speaker_path(cw: CanaryWorld) -> str:
    return f"{_base(cw)}/speakers/{{speaker}}/"


async def _speaker_request(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    speakers = (await _json(client, cw, "author", f"{_base(cw)}/speakers/"))["items"]
    return await call(
        client, cw.world, who, "PATCH", f"{_base(cw)}/speakers/{speakers[-1]['id']}/",
        json={"user_id": cw.world.user("author").id},
    )  # fmt: skip


async def _confirm(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    link = await _link_id(client, cw, cw.issue_ref, pending=True)
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/passage-links/{link}/confirm/")


async def _reject(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    link = await _link_id(client, cw, cw.issue2_ref, pending=True)
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/passage-links/{link}/reject/")


async def _link_delete(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    link = await _link_id(client, cw, f"wiki:{cw.key}/{cw.wiki_slug}")
    return await call(client, cw.world, who, "DELETE", f"{_base(cw)}/passage-links/{link}/")


async def _link_create(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "POST", f"{_base(cw)}/passage-links/",
        json={"target": cw.issue2_ref, "parts": [{"from": 3}], "link_type": "action_for"},
    )  # fmt: skip


async def _meeting_link_create(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/links/", json={"target": cw.issue2_ref})


async def _meeting_link_delete(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    links = await _json(client, cw, "author", f"{_base(cw)}/links/")
    return await call(client, cw.world, who, "DELETE", f"{_base(cw)}/links/{links[0]['id']}/")


async def _item_request(
    method: str, suffix: str, client: AsyncClient, cw: CanaryWorld, who: str, **kw: Any
) -> Response:
    return await call(client, cw.world, who, method, f"{_base(cw)}/action-items/{suffix}", **kw)


async def _item_create(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await _item_request("POST", "", client, cw, who, json={"text": "Agent action", "parts": [{"from": 1}]})


async def _item_patch(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await _item_request("PATCH", f"{cw.action_item_id}/", client, cw, who, json={"status": "done"})


async def _item_issue(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await _item_request(
        "POST", f"{cw.action_item_id}/issue/", client, cw, who, json={"tracker_id": cw.world.tracker_id}
    )


async def _item_delete(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    items = await _json(client, cw, "author", f"{_base(cw)}/action-items/")
    last = (items["items"] if isinstance(items, dict) else items)[-1]["id"]
    return await _item_request("DELETE", f"{last}/", client, cw, who)


async def _proposal_request(suffix: str, client: AsyncClient, cw: CanaryWorld, who: str, **kw: Any) -> Response:
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/proposals/{suffix}", **kw)


async def _proposal_create(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    item = {"kind": "action_item", "payload": {"text": "Agent proposal"}, "passage_numbers": [3]}
    return await _proposal_request("", client, cw, who, json={"items": [item]})


async def _proposal_accept(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await _proposal_request(f"{cw.proposal_id}/accept/", client, cw, who)


async def _proposal_reject(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await _proposal_request(f"{cw.proposal_id}/reject/", client, cw, who)


async def _decision_from_meeting(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "POST", f"{_base(cw)}/decisions/",
        json={"title": "Agent decision", "statement": "Decided by an agent.", "parts": [{"from": 4}]},
    )  # fmt: skip


async def _decision_from_ref(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "POST", f"{_project(cw)}/decisions/",
        json={"title": "Agent decision by ref", "statement": "Decided.", "source": f"{cw.meeting_ref}#p3"},
    )  # fmt: skip


async def _decision_patch(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    lock = (await _json(client, cw, "author", f"{_project(cw)}/decisions/{cw.decision_number}/"))["lock_version"]
    return await call(
        client, cw.world, who, "PATCH", f"{_project(cw)}/decisions/{cw.decision_number}/",
        json={"lock_version": lock, "rationale": "Reviewed by an agent."},
    )  # fmt: skip


async def _excerpt_create(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/excerpts/", json={"parts": [{"from": 2}]})


async def _excerpt_patch(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "PATCH", f"{_base(cw)}/excerpts/{cw.excerpt_id}/", json={"title": "Agent title"}
    )


async def _excerpt_delete(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "DELETE", f"{_base(cw)}/excerpts/{cw.excerpt_id}/")


async def _excerpt_issue(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "POST", f"{_base(cw)}/excerpt-issue/",
        json={"subject": "Agent issue", "tracker_id": cw.world.tracker_id, "parts": [{"from": 2}]},
    )  # fmt: skip


async def _guest_patch(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "PATCH", f"{_project(cw)}/external-participants/{cw.guest_id}/",
        json={"organisation": "Agent Ltd"},
    )  # fmt: skip


async def _guest_delete(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "DELETE", f"{_project(cw)}/external-participants/{cw.guest_id}/")


async def _occurrence(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "POST", f"{_project(cw)}/meeting-series/{cw.series_id}/occurrences/",
        json={"occurrence_at": cw.series_occurrence},
    )  # fmt: skip


async def _purge(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    redactions = (await _json(client, cw, "author", f"{_base(cw)}/redactions/"))["items"]
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/redactions/{redactions[0]['id']}/purge/")


async def _undo(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    redactions = (await _json(client, cw, "author", f"{_base(cw)}/redactions/"))["items"]
    return await call(
        client, cw.world, who, "POST", f"{_base(cw)}/redactions/{redactions[0]['id']}/undo/", json={"confirm": True}
    )


async def _split(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/passages/2/split/", json={"at": 5})


async def _merge(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/passages/3/merge/", json={})


async def _passage_delete(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "DELETE", f"{_base(cw)}/passages/5/")


async def _redact(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "POST", f"{_base(cw)}/passages/1/redact/", json={})


async def _media_delete(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "DELETE", f"{cw.world.base}{cw.media_number}/media/")


async def _media_upload(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "POST", f"{cw.world.base}{cw.media_number}/media/", **await _media_body(client, cw)
    )


async def _create_outside(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    """A restricted meeting the agent's own person would be outside of: refused, ``on_behalf_of_not_permitted``."""
    return await call(
        client, cw.world, who, "POST", cw.world.base,
        json={
            "title": "Agent restricted meeting", "starts_at": "2026-12-04T10:00:00", "timezone": "Asia/Bangkok",
            "visibility": "participants", "participants": [{"user_id": cw.world.user("participant").id}],
        },
    )  # fmt: skip


async def _create_inside(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "POST", cw.world.base,
        json={
            "title": "Agent meeting", "starts_at": "2026-12-04T10:00:00", "timezone": "Asia/Bangkok",
            "visibility": "participants",
            "participants": [{"user_id": cw.world.user(n).id} for n in ("participant", "deleter", "member")],
        },
    )  # fmt: skip


async def _dismiss(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(
        client, cw.world, who, "POST", f"{_project(cw)}/knowledge-report/dismissals/",
        json={"rule": "action_item_without_issue", "subject_ref": f"action_item:{cw.key}/{cw.action_item_id}"},
    )  # fmt: skip


async def _delete_meeting(client: AsyncClient, cw: CanaryWorld, who: str) -> Response:
    return await call(client, cw.world, who, "DELETE", f"{_base(cw)}/")


M = "/api/v1/projects/{}/meetings/{}"
WRITES: tuple[WriteCase, ...] = (
    WriteCase(
        "meeting.update",
        "PATCH",
        "/api/v1/projects/{}/meetings/{}/",
        _req_with("PATCH", lambda cw: f"{_base(cw)}/", _patch_meeting_body),
    ),
    WriteCase(
        "meeting.participants",
        "PUT",
        "/api/v1/projects/{}/meetings/{}/participants/",
        _req_with("PUT", lambda cw: f"{_base(cw)}/participants/", _participants_body),
    ),
    WriteCase("meeting.link.create", "POST", "/api/v1/projects/{}/meetings/{}/links/", _meeting_link_create),
    WriteCase(
        "meeting.link.delete",
        "DELETE",
        "/api/v1/projects/{}/meetings/{}/links/{}/",
        _meeting_link_delete,
        depends=("meeting.link.create",),
    ),
    WriteCase(
        "transcript.import",
        "POST",
        "/api/v1/projects/{}/meetings/{}/transcript/",
        _req_with("POST", lambda cw: f"{_base(cw)}/transcript/", _transcript_body),
        ok=(403,),
        writes=False,
        note="the transcript has redactions: only an instance administrator in a browser imports over them",
    ),
    WriteCase(
        "passage.edit",
        "PATCH",
        "/api/v1/projects/{}/meetings/{}/passages/{}/",
        _req_with("PATCH", lambda cw: f"{_base(cw)}/passages/2/", _passage_edit_body),
    ),
    WriteCase("passage.split", "POST", "/api/v1/projects/{}/meetings/{}/passages/{}/split/", _split),
    WriteCase("passage.merge", "POST", "/api/v1/projects/{}/meetings/{}/passages/{}/merge/", _merge),
    WriteCase("passage.delete", "DELETE", "/api/v1/projects/{}/meetings/{}/passages/{}/", _passage_delete),
    WriteCase(
        "passage.redact",
        "POST",
        "/api/v1/projects/{}/meetings/{}/passages/{}/redact/",
        _redact,
        ok=(401, 403),
        writes=False,
        note="a person's act: API keys are refused, for S as 404 first",
    ),
    WriteCase(
        "redaction.purge",
        "POST",
        "/api/v1/projects/{}/meetings/{}/redactions/{}/purge/",
        _purge,
        ok=(401, 403, 404),
        writes=False,
        note="administrators only",
    ),
    WriteCase(
        "redaction.undo",
        "POST",
        "/api/v1/projects/{}/meetings/{}/redactions/{}/undo/",
        _undo,
        ok=(401, 403, 404),
        writes=False,
        note="instance administrators in a browser only: every key is refused",
    ),
    WriteCase(
        "verify.set",
        "POST",
        "/api/v1/projects/{}/meetings/{}/verify/",
        _req("POST", lambda cw: f"{_base(cw)}/verify/", json={}),
        ok=(403,),
        writes=False,
        note="a person's act: API keys are refused",
    ),
    WriteCase(
        "verify.clear",
        "DELETE",
        "/api/v1/projects/{}/meetings/{}/verify/",
        _req("DELETE", lambda cw: f"{_base(cw)}/verify/"),
        writes=False,
        note="nothing is verified yet: succeeds without a change",
    ),
    WriteCase("speaker.map", "PATCH", "/api/v1/projects/{}/meetings/{}/speakers/{}/", _speaker_request),
    WriteCase(
        "legal_hold.set",
        "PUT",
        "/api/v1/projects/{}/meetings/{}/legal-hold/",
        _req("PUT", lambda cw: f"{_base(cw)}/legal-hold/"),
        ok=(403,),
        writes=False,
        note="needs manage_project, which the agents do not have",
    ),
    WriteCase(
        "legal_hold.clear",
        "DELETE",
        "/api/v1/projects/{}/meetings/{}/legal-hold/",
        _req("DELETE", lambda cw: f"{_base(cw)}/legal-hold/"),
        ok=(403,),
        writes=False,
        note="needs manage_project, which the agents do not have",
    ),
    WriteCase("media.upload", "POST", "/api/v1/projects/{}/meetings/{}/media/", _media_upload),
    WriteCase(
        "media.delete", "DELETE", "/api/v1/projects/{}/meetings/{}/media/", _media_delete, depends=("media.upload",)
    ),
    WriteCase(
        "speech.transcribe",
        "POST",
        "/api/v1/projects/{}/meetings/{}/speech/transcribe/",
        _req("POST", lambda cw: f"{_base(cw)}/speech/transcribe/", json={"confirm_restricted": True}),
        ok=(409,),
        writes=False,
        note="the canary world has no speech connection: speech_not_available after every access check",
    ),
    WriteCase(
        "speech.convert",
        "POST",
        "/api/v1/projects/{}/meetings/{}/speech/convert/",
        _req("POST", lambda cw: f"{_base(cw)}/speech/convert/", json={"confirm_restricted": True}),
        ok=(409,),
        writes=False,
        note="the canary world has no speech connection: speech_not_available after every access check",
    ),
    WriteCase(
        "speech.import",
        "POST",
        "/api/v1/projects/{}/meetings/{}/speech/jobs/{}/import/",
        _req("POST", lambda cw: f"{_base(cw)}/speech/jobs/1/import/", json={"mode": "append"}),
        ok=(404,),
        writes=False,
        note="no transcript waits in the canary world; test_meeting_speech_results imports one by visibility",
    ),
    WriteCase("action_item.create", "POST", "/api/v1/projects/{}/meetings/{}/action-items/", _item_create),
    WriteCase("action_item.update", "PATCH", "/api/v1/projects/{}/meetings/{}/action-items/{}/", _item_patch),
    WriteCase("action_item.issue", "POST", "/api/v1/projects/{}/meetings/{}/action-items/{}/issue/", _item_issue),
    WriteCase(
        "action_item.delete",
        "DELETE",
        "/api/v1/projects/{}/meetings/{}/action-items/{}/",
        _item_delete,
        depends=("action_item.create",),
    ),
    WriteCase("proposal.create", "POST", "/api/v1/projects/{}/meetings/{}/proposals/", _proposal_create),
    WriteCase(
        "proposal.accept",
        "POST",
        "/api/v1/projects/{}/meetings/{}/proposals/{}/accept/",
        _proposal_accept,
        ok=(403,),
        writes=False,
        note="agent_accept_not_allowed: the project has ai_agent_confirm off",
    ),
    WriteCase(
        "proposal.reject",
        "POST",
        "/api/v1/projects/{}/meetings/{}/proposals/{}/reject/",
        _proposal_reject,
        ok=(403,),
        writes=False,
        note="agent_accept_not_allowed: the project has ai_agent_confirm off",
    ),
    WriteCase("decision.from_meeting", "POST", "/api/v1/projects/{}/meetings/{}/decisions/", _decision_from_meeting),
    WriteCase(
        "decision.from_ref",
        "POST",
        "/api/v1/projects/{}/decisions/",
        _decision_from_ref,
        hidden=(422,),
        note="source_not_found, as for a source that does not exist",
    ),
    WriteCase(
        "decision.update",
        "PATCH",
        "/api/v1/projects/{}/decisions/{}/",
        _decision_patch,
        hidden=(200,),
        visible=True,
        note="the decision is visible; its source is not",
        twin=False,
    ),
    WriteCase("excerpt.create", "POST", "/api/v1/projects/{}/meetings/{}/excerpts/", _excerpt_create),
    WriteCase("excerpt.update", "PATCH", "/api/v1/projects/{}/meetings/{}/excerpts/{}/", _excerpt_patch),
    WriteCase(
        "excerpt.delete",
        "DELETE",
        "/api/v1/projects/{}/meetings/{}/excerpts/{}/",
        _excerpt_delete,
        depends=("excerpt.update",),
    ),
    WriteCase("excerpt.issue", "POST", "/api/v1/projects/{}/meetings/{}/excerpt-issue/", _excerpt_issue),
    WriteCase("passage_link.create", "POST", "/api/v1/projects/{}/meetings/{}/passage-links/", _link_create),
    WriteCase("passage_link.confirm", "POST", "/api/v1/projects/{}/meetings/{}/passage-links/{}/confirm/", _confirm),
    WriteCase("passage_link.reject", "POST", "/api/v1/projects/{}/meetings/{}/passage-links/{}/reject/", _reject),
    WriteCase("passage_link.delete", "DELETE", "/api/v1/projects/{}/meetings/{}/passage-links/{}/", _link_delete),
    WriteCase("finding.dismiss", "POST", "/api/v1/projects/{}/knowledge-report/dismissals/", _dismiss),
    WriteCase("guest.update", "PATCH", "/api/v1/projects/{}/external-participants/{}/", _guest_patch),
    WriteCase(
        "guest.delete",
        "DELETE",
        "/api/v1/projects/{}/external-participants/{}/",
        _guest_delete,
        ok=(204, 409),
        note="409 external_participant_in_use: a guest in a meeting stays",
    ),
    WriteCase(
        "series.occurrence",
        "POST",
        "/api/v1/projects/{}/meeting-series/{}/occurrences/",
        _occurrence,
        hidden=(200, 201, 404, 409, 422),
        writes=False,
        note="the occurrence is the restricted meeting: its answer must not carry it",
        twin=False,
    ),
    WriteCase(
        "meeting.create.outside",
        "POST",
        "/api/v1/projects/{}/meetings/",
        _create_outside,
        ok=(403,),
        hidden=(403,),
        writes=False,
        note="would leave its person outside: 403 on_behalf_of_not_permitted",
        twin=False,
    ),
    WriteCase(
        "meeting.create.inside",
        "POST",
        "/api/v1/projects/{}/meetings/",
        _create_inside,
        ok=(201,),
        hidden=(201,),
        note="its person stays inside: allowed",
        twin=False,
    ),
    WriteCase(
        "meeting.delete", "DELETE", "/api/v1/projects/{}/meetings/{}/", _delete_meeting, depends=("meeting.update",)
    ),
)


class MissingTwin:
    """A client that sends *who*'s requests to a meeting (and its guest and action item) that does not exist.

    Every request of *who* has the restricted meeting's number (and the media meeting's), the guest's id and the
    action item's id, in the path and in the refs of a JSON body, replaced by :data:`MISSING`; every other request (the
    author's reads that prepare a case) goes out unchanged. :meth:`normalise` makes the two answers comparable.
    """

    def __init__(self, client: AsyncClient, cw: CanaryWorld, who: str) -> None:
        self.client, self.key = client, f"Bearer {cw.world.keys[who]}"
        key = re.escape(cw.key)
        meetings = (cw.number, cw.media_number)
        #: Each real form (a pattern ending on a number) and the missing form it becomes.
        self.pairs = (
            *((rf"/meetings/{n}/", f"/meetings/{MISSING}/") for n in meetings),
            *((rf"meeting:{key}/{n}(?![0-9])", f"meeting:{cw.key}/{MISSING}") for n in meetings),
            (rf"/external-participants/{cw.guest_id}/", f"/external-participants/{MISSING}/"),
            (rf"action_item:{key}/{cw.action_item_id}(?![0-9])", f"action_item:{cw.key}/{MISSING}"),
        )
        #: Ids that an error message may name bare (a guest, an action item); meeting numbers only in the forms
        #: above, since small numbers are everywhere in a body.
        self.ids = (cw.guest_id, cw.action_item_id, MISSING)

    def _swap(self, text: str) -> str:
        for real, missing in self.pairs:
            text = re.sub(real, missing, text)
        return text

    async def request(self, method: str, url: str, **kwargs: Any) -> Response:
        if (kwargs.get("headers") or {}).get("Authorization") == self.key:
            url = self._swap(url)
            if "json" in kwargs:
                kwargs["json"] = json.loads(self._swap(json.dumps(kwargs["json"])))
        return await self.client.request(method, url, **kwargs)

    def normalise(self, resp: Response) -> tuple[int, str]:
        """Status and body in the missing world's terms: the real refs and paths swapped, named ids made neutral."""
        text = self._swap(resp.text)
        for number in self.ids:
            text = re.sub(rf"(?<![0-9]){number}(?![0-9])", "N", text)
        return resp.status_code, text


#: The number, id or ref of a meeting, guest or action item that does not exist.
MISSING = 999_999


#: The order the sweep runs them in: numbered passages shift once one is split, merged or deleted, and the
#: meeting goes last.
_ORDER = (
    "meeting.update", "meeting.participants", "meeting.link.create", "meeting.link.delete", "transcript.import",
    "passage.edit", "speaker.map", "verify.set", "verify.clear", "legal_hold.set",
    "legal_hold.clear", "media.upload", "media.delete",
    "speech.transcribe", "speech.convert", "speech.import",
    "finding.dismiss", "action_item.create", "action_item.update", "action_item.issue", "action_item.delete",
    "proposal.create", "proposal.accept", "proposal.reject", "decision.from_meeting",
    "decision.from_ref", "decision.update", "excerpt.create", "excerpt.update", "excerpt.delete", "excerpt.issue",
    "passage_link.create", "passage_link.confirm", "passage_link.reject", "passage_link.delete", "guest.update",
    "guest.delete", "series.occurrence", "meeting.create.outside", "meeting.create.inside", "passage.redact",
    "redaction.purge", "redaction.undo", "passage.split", "passage.merge", "passage.delete", "meeting.delete",
)  # fmt: skip
WRITES = tuple(sorted(WRITES, key=lambda case: _ORDER.index(case.id)))

HOLD_REASON = "a chat, not a meeting: who may set or clear a hold is in test_conversation_retention_api.py"
HISTORY_REASON = "a chat, not a meeting: who may import, and who reads it, is in test_chat_history_access.py"
ERASURE_REASON = "administrators at a browser only, never a key: test_conversation_erasure.py"

#: Write routes of the area that are not meeting writes, or have no agent path, with the reason.
EXEMPT_WRITES: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/projects/{}/conversations/"): CHAT_REASON,
    ("PATCH", "/api/v1/projects/{}/conversations/chat/{}/"): CHAT_REASON,
    ("DELETE", "/api/v1/projects/{}/conversations/chat/{}/"): CHAT_REASON,
    ("PUT", "/api/v1/projects/{}/conversations/chat/{}/members/"): CHAT_REASON,
    ("PUT", "/api/v1/projects/{}/conversations/chat/{}/legal-hold/"): HOLD_REASON,
    ("DELETE", "/api/v1/projects/{}/conversations/chat/{}/legal-hold/"): HOLD_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/history/"): HISTORY_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/history/preview/"): HISTORY_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/passages/{}/redact/"): CHAT_REASON,
    ("DELETE", "/api/v1/projects/{}/conversations/chat/{}/passages/{}/"): CHAT_REASON,
    ("PATCH", "/api/v1/projects/{}/conversations/chat/{}/people/{}/"): PEOPLE_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/passages/{}/request/"): REQUEST_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/passages/{}/links/"): REQUEST_REASON,
    ("DELETE", "/api/v1/projects/{}/conversations/chat/{}/links/{}/"): REQUEST_REASON,
    ("PATCH", "/api/v1/projects/{}/conversation-requests/{}/"): REQUEST_REASON,
    ("POST", "/api/v1/projects/{}/conversation-requests/{}/dismiss/"): REQUEST_REASON,
    ("POST", "/api/v1/projects/{}/conversation-requests/{}/reopen/"): REQUEST_REASON,
    ("POST", "/api/v1/projects/{}/conversation-requests/{}/issue/"): REQUEST_REASON,
    ("POST", "/api/v1/projects/{}/conversation-requests/{}/link/"): REQUEST_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/request-suggestions/"): SUGGESTION_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/request-suggestions/run/"): SUGGESTION_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/request-suggestions/{}/accept/"): SUGGESTION_REASON,
    ("POST", "/api/v1/projects/{}/conversations/chat/{}/request-suggestions/{}/reject/"): SUGGESTION_REASON,
    ("POST", "/api/v1/users/me/chat-accounts/"): PEOPLE_REASON,
    ("DELETE", "/api/v1/users/me/chat-accounts/{}/"): PEOPLE_REASON,
    ("PUT", "/api/v1/conversation-sources/{}/links/{}/"): PEOPLE_REASON,
    ("DELETE", "/api/v1/conversation-sources/{}/links/{}/"): PEOPLE_REASON,
    ("POST", "/api/v1/conversation-sources/{}/links/"): PEOPLE_REASON,
    ("POST", "/api/v1/conversation-sources/{}/links/check/"): PEOPLE_REASON,
    ("PUT", "/api/v1/conversation-sources/{}/identities/{}/preferences/"): PEOPLE_REASON,
    ("POST", "/api/v1/conversation-sources/{}/identities/{}/preferences/"): PEOPLE_REASON,
    ("POST", "/api/v1/admin/conversations/erasure-requests/"): ERASURE_REASON,
    ("POST", "/api/v1/admin/conversations/erasure-requests/{}/confirm/"): ERASURE_REASON,
    ("POST", "/api/v1/projects/{}/conversations/connect-codes/"): SOURCE_REASON,
    ("POST", "/api/v1/conversation-sources/"): SOURCE_REASON,
    ("PATCH", "/api/v1/conversation-sources/{}/"): SOURCE_REASON,
    ("POST", "/api/v1/admin/conversations/notice-texts/"): "administrators only; the texts of the recording notice",
    ("PUT", "/api/v1/admin/conversations/notice-settings/"): "administrators only; who the recording notice names",
    ("PUT", "/api/v1/conversation-sources/{}/chats/{}/"): SOURCE_REASON,
    ("PUT", "/api/v1/conversation-sources/{}/chats/{}/cursor/"): SOURCE_REASON,
    ("POST", "/api/v1/conversation-sources/{}/chats/{}/events/"): SOURCE_REASON,
    (
        "POST",
        "/api/v1/admin/meeting-media/reprobe/",
    ): "administrators only; resets probe states and queues probes, returns counts only",
    (
        "POST",
        "/api/v1/admin/meeting-media/{}/reprobe/",
    ): "administrators only; resets one recording's probe state, returns counts only",
    ("POST", "/api/v1/admin/links/rebuild/"): "administrators only; queues a rebuild of derived graph rows",
    (
        "PATCH",
        "/api/v1/admin/speech/connection/",
    ): "global administrators only; saves the speech service connection, no meeting data in or out",
    (
        "POST",
        "/api/v1/admin/speech/connection/check/",
    ): "global administrators only; asks the speech service for its capabilities",
    (
        "POST",
        "/api/v1/admin/speech/connection/webhook/",
    ): "global administrators only; registers the speech webhook endpoint again",
    (
        "POST",
        "/api/v1/integrations/speech/webhook/",
    ): "the speech service's signed receiver: no session or key, answers 204 or an error with no content",
    (
        "POST",
        "/api/v1/integrations/speech/webhook",
    ): "the same receiver without the trailing slash (the service follows no redirects)",
    (
        "POST",
        "/api/v1/projects/{project_key}/links/rebuild/",
    ): "needs manage_project; queues a rebuild, returns no content",
    (
        "POST",
        "/api/v1/refs/resolve/",
    ): "a read: the resolver behind the MCP tool resolve_refs, swept there (hidden refs answer not visible)",
    (
        "DELETE",
        "/api/v1/projects/{}/knowledge-report/dismissals/{}/",
    ): "removes the reader's own dismissal; carries no meeting data",
    ("POST", "/api/v1/attachments/"): "generic upload; Meeting containers are refused (test_attachment_visibility)",
    (
        "PATCH",
        "/api/v1/attachments/{}/",
    ): "generic attachment routes refuse every Meeting attachment (attachments.* surfaces)",
    (
        "DELETE",
        "/api/v1/attachments/{}/",
    ): "generic attachment routes refuse every Meeting attachment (attachments.* surfaces)",
    ("POST", "/api/v1/links/"): "links issues and pages; a meeting is no target here (test_meetings_in_link_graph)",
    ("POST", "/api/v1/links/confirm/"): "confirms graph suggestions between issues and pages",
    ("POST", "/api/v1/links/reject/"): "rejects graph suggestions between issues and pages",
    ("DELETE", "/api/v1/links/{}/"): "removes a graph link between issues and pages",
    ("POST", "/api/v1/notifications/bulk/"): "the reader's own rows, bound by the inbox clause (notifications.list)",
    ("PATCH", "/api/v1/notifications/{}/"): "the reader's own row, bound by the inbox clause (notifications.detail)",
    ("PUT", "/api/v1/notification-preferences/"): "the reader's own preferences",
    ("POST", "/api/v1/calendar-feeds/"): "the reader's own feed; its content is swept as ics.feed",
    ("PATCH", "/api/v1/calendar-feeds/{}/"): "the reader's own feed",
    ("DELETE", "/api/v1/calendar-feeds/{}/"): "the reader's own feed",
    ("POST", "/api/v1/calendar-feeds/{}/rotate/"): "the reader's own feed",
    ("POST", "/api/v1/projects/{}/webhooks/"): "webhook settings; meetings fire no webhook event",
    ("PATCH", "/api/v1/projects/{}/webhooks/{}/"): "webhook settings",
    ("DELETE", "/api/v1/projects/{}/webhooks/{}/"): "webhook settings",
    ("POST", "/api/v1/projects/{}/webhooks/{}/test/"): "sends a fixed test payload",
    ("POST", "/api/v1/realtime/ticket/"): "an API key gets 403 realtime_browser_only",
    ("POST", "/partials/link-suggestions/"): "needs an embedding model; no meeting feature uses one",
    ("POST", "/partials/links/review/"): "reviews graph suggestions between issues and pages",
    ("POST", "/my/calendar-feeds/new/"): "web form of the reader's own feed",
    ("POST", "/my/calendar-feeds/{}/revoke/"): "web form of the reader's own feed",
    ("POST", "/my/calendar-feeds/{}/rotate/"): "web form of the reader's own feed",
    ("POST", "/api/v1/projects/{}/meeting-series/"): "creates a project-visible series: nothing restricted to bind",
    ("PATCH", "/api/v1/projects/{}/meeting-series/{}/"): "a project-visible series",
    ("DELETE", "/api/v1/projects/{}/meeting-series/{}/"): "a project-visible series",
    (
        "DELETE",
        "/api/v1/projects/{}/meeting-series/{}/speakers/{}/",
    ): "forgets a label of a project-visible series; a restricted meeting leaves no memory (series.speakers)",
    (
        "POST",
        "/api/v1/projects/{}/decisions/{}/links/",
    ): "a visible decision's links; its source is bound as decision.update",
    ("DELETE", "/api/v1/projects/{}/decisions/{}/links/{}/"): "a visible decision's links",
    ("POST", "/api/v1/projects/{}/decisions/{}/supersede/"): "a visible decision; answered like decision.update",
    ("DELETE", "/api/v1/projects/{}/decisions/{}/"): "a visible decision",
    (
        "POST",
        "/api/v1/projects/{}/external-participants/",
    ): "creates a person; names are matched among visible people only (tested in test_meeting_participants_*)",
    ("POST", "/api/v1/projects/{}/glossary/"): "glossary concept management: mentions are rule output, bound when read",
    ("PATCH", "/api/v1/projects/{}/glossary/{}/"): "glossary concept management",
    ("DELETE", "/api/v1/projects/{}/glossary/{}/"): "glossary concept management",
    ("POST", "/api/v1/projects/{}/glossary/{}/merge/"): "glossary concept management",
    ("POST", "/api/v1/projects/{}/glossary/{}/promote/"): "glossary concept management",
    ("POST", "/api/v1/projects/{}/glossary/{}/restore/"): "glossary concept management",
    ("POST", "/api/v1/projects/{}/concept-extraction/run/"): "starts the extraction task; reads nothing back",
    ("PUT", "/api/v1/projects/{}/ai-provider/"): "project AI provider settings, no meeting data",
    ("DELETE", "/api/v1/projects/{}/ai-provider/"): "project AI provider settings, no meeting data",
}
