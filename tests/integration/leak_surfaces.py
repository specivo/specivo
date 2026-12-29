"""Every read surface of the meetings area, as data, and the classification of every route and MCP tool.

Not a test module. ``test_meetings_leak_sweep.py`` runs :data:`SURFACES` for every reader of the canary world;
``test_leak_registry.py`` checks this module against the routers and the MCP tool registry.

Surfaces (the list of the leak test plan, in this order; ``id`` is the key used everywhere):

Meetings REST: ``meetings.list``, ``meetings.list.participant``, ``meetings.detail``, ``meetings.passages``,
``meetings.passages.q``, ``meetings.revisions``, ``meetings.speakers``, ``meetings.links``,
``meetings.passage_links``, ``meetings.excerpts``, ``meetings.excerpt``, ``meetings.action_items``,
``meetings.proposals``, ``meetings.agenda``, ``meetings.redactions``, ``meetings.preview``, ``meetings.speech``,
``meetings.media.stream``,
``meetings.media.download``, ``attachments.detail``, ``attachments.download``, ``attachments.thumbnail``.
Series: ``series.list``, ``series.detail``, ``series.agenda``, ``series.occurrences``, ``series.speakers``.
Meeting pages: ``web.meetings.list``, ``web.meetings.detail``, ``web.meetings.transcript``,
``web.meetings.summary_panel``, ``web.meetings.speakers``, ``web.meetings.speech``, ``web.meetings.speaker_people``,
``web.meetings.edit``,
``web.series.list``, ``web.series.detail``, ``web.series.edit``, ``web.series.topics``.
Quotes on other items: ``quotes.issue``, ``quotes.wiki``, ``web.quotes.issue``, ``web.quotes.wiki``,
``web.issue_page``, ``web.wiki_page``, ``web.issue_page.decisions`` (its "Decisions" block).
Link graph, context pack, people: ``links.issue``, ``links.graph``, ``links.meeting_root``, ``links.project``,
``links.stats``, ``links.wiki``, ``wiki.graph``, ``web.graph``, ``web.context_panel``, ``context_pack``,
``who_knows``.
Glossary: ``glossary.list``, ``glossary.concept``, ``glossary.mentions``, ``glossary.match_count``,
``web.glossary.list``, ``web.glossary.concept``, ``web.glossary.mentions``.
Decisions and the knowledge report: ``decisions.list``, ``decisions.detail``, ``web.decisions.list``,
``web.decisions.detail``, ``knowledge_report``.
Search: ``search.keyword``, ``search.semantic``, ``search.hybrid``, ``search.control``, ``search.expand``,
``web.search``, ``search.conversations``, ``search.meetings``, ``search.kind``, ``search.in_meeting``, ``search.chats``.
Calendar and time: ``agenda``, ``web.calendar.mine``, ``web.calendar.project``, ``ics.feed``,
``timeline``, ``web.timeline``.
Notifications: ``notifications.list``, ``notifications.counts``, ``web.notifications``,
``web.notifications.list``, ``web.notifications.popup``.
People: ``external_participants.list``, ``external_participants.detail``.
MCP tools: see ``leak_mcp.MCP_READS`` (swept by ``test_mcp_meetings_leak_sweep.py``).

Not a surface in this suite, with the reason: live events carry ids only and go to browser sessions of the
meeting's readers (``test_meeting_agent_reads.py``); meetings have no
webhooks (``test_leak_registry.test_no_webhook_event_names_a_meeting`` fails when one is added); the admin
audit log is for administrators and the rows the meetings writes leave carry no content
(``test_no_audit_row_of_any_write_carries_meeting_content``).
"""

from __future__ import annotations

from tests.integration.leak_harness import Surface

M = "/api/v1/projects/{key}/meetings"
MN = M + "/{n}"
S = "/api/v1/projects/{key}/meeting-series"

SURFACES: tuple[Surface, ...] = (
    # --- meetings REST ---
    Surface("meetings.list", "api", M + "/", shows=("title", "location"), count="total_count", delta=2),
    Surface(
        "meetings.list.participant",
        "api",
        M + "/",
        params={"participant": "{participant_id}"},
        shows=("title",),
        count="total_count",
        hidden_count=0,
    ),  # fmt: skip
    Surface(
        "meetings.detail",
        "api",
        MN + "/",
        shows=("title", "location", "agenda", "notes", "guest"),
        missing=True,
    ),  # fmt: skip
    Surface("meetings.passages", "api", MN + "/passages/", shows=("passage", "decision", "action"), missing=True),
    Surface(
        "meetings.passages.q",
        "api",
        MN + "/passages/",
        params={"q": "CANARY"},
        shows=("passage",),
        count="total_count",
        hidden_count=0,
        missing=True,
    ),
    Surface("meetings.revisions", "api", MN + "/revisions/", shows=("revision",), missing=True),
    Surface("meetings.speakers", "api", MN + "/speakers/", shows=("speaker",), missing=True),
    Surface("meetings.links", "api", MN + "/links/", shows=("open",), missing=True),
    Surface("meetings.passage_links", "api", MN + "/passage-links/", shows=("open",), missing=True),
    Surface(
        "meetings.excerpts",
        "api",
        MN + "/excerpts/",
        shows=('lit:"parts"',),
        count="total_count",
        hidden_count=0,
        missing=True,
    ),
    Surface("meetings.excerpt", "api", MN + "/excerpts/{excerpt}/", shows=('lit:"parts"',), missing=True),
    Surface("meetings.action_items", "api", MN + "/action-items/", shows=("action",), missing=True),
    Surface("meetings.proposals", "api", MN + "/proposals/", shows=("proposal",), missing=True),
    Surface("meetings.agenda", "api", MN + "/agenda/", shows=("agenda",), missing=True),
    Surface(
        "meetings.redactions",
        "api",
        MN + "/redactions/",
        count="total_count",
        hidden_count=0,
        missing=True,
        soft_readers=("participant", "agent_T", "autonomous"),
    ),
    Surface(
        "meetings.preview",
        "api",
        MN + "/transcript/preview/",
        method="POST",
        files=True,
        shows=("lit:passage_count",),
        missing=True,
        soft_readers=("participant",),
    ),
    Surface(
        "meetings.legal_hold",
        "api",
        MN + "/legal-hold/",
        shows=("lit:legal_hold",),
        missing=True,
        # Needs manage_project, which nobody but administrators has here.
        soft_readers=("author", "agent_admin", "participant", "agent_T", "autonomous"),
    ),
    Surface("meetings.speech", "api", MN + "/speech/", shows=("lit:availability",)),
    Surface("meetings.media.stream", "api", M + "/{mn}/media/stream/", binary=True, missing=True),
    Surface("meetings.media.download", "api", M + "/{mn}/media/download/", binary=True, missing=True),
    Surface("attachments.detail", "api", "/api/v1/attachments/{attachment}/", refuses_all=True),
    Surface("attachments.download", "api", "/api/v1/attachments/{attachment}/download/", refuses_all=True),
    Surface("attachments.thumbnail", "api", "/api/v1/attachments/{attachment}/thumbnail/", refuses_all=True),
    Surface(
        "action_items.project",
        "api",
        "/api/v1/projects/{key}/action-items/",
        shows=("action",),
        count="total_count",
        hidden_count=0,
    ),
    # --- series ---
    Surface("series.list", "api", S + "/", shows=("lit:Platform sync",), like_without=True),
    Surface("series.detail", "api", S + "/{series}/", shows=("lit:Platform sync",), like_without=True),
    Surface(
        "series.agenda",
        "api",
        S + "/{series}/agenda/",
        params={"occurrence_at": "2026-12-07T03:00:00Z"},
        shows=("action",),
        count="action_items",
        hidden_count=0,
        like_without=True,
    ),
    Surface(
        "series.occurrences",
        "api",
        S + "/{series}/occurrences/",
        params={"from": "2026-11-29T00:00:00Z", "to": "2026-12-02T00:00:00Z"},
        shows=('lit:"materialised":true', "ref"),
        like_without=True,
        flip=True,
        note="a restricted occurrence is listed to a non-reader as one no meeting holds",
    ),
    Surface(
        "series.speakers",
        "api",
        S + "/{series}/speakers/",
        shows=('lit:"items"',),
        like_without=True,
        note="a restricted meeting's speaker mappings leave no memory on its series",
    ),
    # --- meeting pages ---
    Surface("web.meetings.list", "web", "/projects/{key}/meetings/", shows=("title",)),
    Surface("web.meetings.detail", "web", "/projects/{key}/meetings/{n}/", shows=("title", "location"), missing=True),
    Surface(
        "web.meetings.transcript", "web", "/projects/{key}/meetings/{n}/transcript/", shows=("passage",), missing=True
    ),
    Surface(
        "web.meetings.summary_panel",
        "web",
        "/projects/{key}/meetings/{n}/summary-panel/",
        shows=("action",),
        missing=True,
        note="the Summary and outcomes panel the proposals' review redraws; proposals for manage_meetings only",
    ),
    Surface("web.meetings.speakers", "web", "/projects/{key}/meetings/{n}/speakers/", shows=("speaker",), missing=True),
    # The speech panel: job status only (no transcript text); the canary world has no connection or job.
    Surface("web.meetings.speech", "web", "/projects/{key}/meetings/{n}/speech/", shows=("lit:sp-speech-panel",)),
    Surface(
        "web.meetings.speaker_people",
        "web",
        "/projects/{key}/meetings/{n}/speakers/people/",
        missing=True,
        soft_readers=("participant",),
    ),
    Surface(
        "web.meetings.edit",
        "web",
        "/projects/{key}/meetings/{n}/edit/",
        shows=("title",),
        missing=True,
        soft_readers=("participant",),
    ),
    Surface("web.series.list", "web", "/projects/{key}/meeting-series/", shows=("lit:Platform sync",)),
    Surface("web.series.detail", "web", "/projects/{key}/meeting-series/{series}/", shows=("lit:Platform sync",)),
    Surface(
        "web.series.edit",
        "web",
        "/projects/{key}/meeting-series/{series}/edit/",
        shows=("lit:Platform sync",),
        soft_readers=("participant",),
    ),
    Surface("web.series.topics", "web", "/projects/{key}/meeting-series/topics/", soft_readers=("participant",)),
    # --- quotes on other items ---
    Surface(
        "quotes.issue",
        "api",
        "/api/v1/issues/{issue}/meeting-quotes/",
        shows=("passage", "title"),
        count="total_count",
        hidden_count=0,
    ),
    Surface(
        "quotes.wiki",
        "api",
        "/api/v1/projects/{key}/wiki/{wiki}/meeting-quotes/",
        shows=("decision",),
        count="total_count",
        hidden_count=0,
    ),
    Surface(
        "quotes.issue.all_kinds",
        "api",
        "/api/v1/issues/{issue}/conversation-quotes/",
        shows=("passage", "title"),
        count="total_count",
        hidden_count=0,
        note="chats in the same answer: test_conversation_quotes.py",
    ),
    Surface(
        "quotes.wiki.all_kinds",
        "api",
        "/api/v1/projects/{key}/wiki/{wiki}/conversation-quotes/",
        shows=("decision",),
        count="total_count",
        hidden_count=0,
    ),
    Surface("web.quotes.issue", "web", "/partials/issues/{issue}/conversation-quotes/", shows=("passage", "title")),
    Surface("web.quotes.wiki", "web", "/partials/projects/{key}/wiki/{wiki}/conversation-quotes/", shows=("decision",)),
    Surface("web.issue_page", "web", "/issue/{issue}/", shows=("open",)),
    Surface("web.wiki_page", "web", "/projects/{key}/wiki/{wiki}/", shows=("open",)),
    Surface(
        "web.issue_page.decisions",
        "web",
        "/issue/{issue}/",
        shows=('lit:data-testid="item-decision"',),
        note="the control proves the Decisions block renders; its rows carry no canary (decisions are readable by "
        "every member), so the sweep catches the block echoing the source meeting",
    ),
    Surface("web.issue_mentions", "web", "/partials/issues/{issue}/mentions/"),
    Surface("web.wiki_backlinks", "web", "/partials/projects/{key}/wiki/{wiki}/backlinks/"),
    # --- link graph, context pack, people ---
    Surface("links.issue", "api", "/api/v1/issues/{issue}/links/", shows=("title",)),
    Surface(
        "links.graph",
        "api",
        "/api/v1/links/",
        params={"ref": "{issue}", "depth": "2"},
        shows=("title", "passage", "ref"),
    ),
    Surface(
        "links.meeting_root",
        "api",
        "/api/v1/links/",
        params={"ref": "meeting:{key}/{n}"},
        shows=("title",),
        missing=True,
        echoes_ref=True,
    ),
    Surface("links.project", "api", "/api/v1/projects/{key}/links/", shows=("ref",)),
    Surface(
        "links.stats",
        "api",
        "/api/v1/projects/{key}/links/stats/",
        soft_readers=("participant", "author", "agent_T", "autonomous", "agent_admin"),
        like_without=True,
        note="needs manage_project; the hidden manager holds it",
    ),
    Surface("links.wiki", "api", "/api/v1/projects/{key}/wiki/{wiki}/links/", shows=("title",)),
    Surface("wiki.graph", "api", "/api/v1/projects/{key}/wiki/graph/", shows=("open",)),
    Surface("web.graph", "web", "/projects/{key}/graph/"),
    Surface(
        "web.context_panel", "web", "/partials/projects/{key}/context/", params={"ref": "{issue}"}, shows=("passage",)
    ),
    Surface("context_pack", "api", "/api/v1/context-pack/", params={"ref": "{issue}"}, shows=("passage", "title")),
    Surface(
        "who_knows",
        "api",
        "/api/v1/projects/{key}/who-knows/",
        params={"ref": "{issue}", "include_assignee": "false"},
        shows=("ref",),
        count="people",
        hidden_count=0,
    ),
    # --- glossary ---
    Surface("glossary.list", "api", "/api/v1/projects/{key}/glossary/", shows=("lit:Single sign-on",)),
    Surface(
        "glossary.concept",
        "api",
        "/api/v1/projects/{key}/glossary/{concept}/",
        shows=("lit:Single sign-on",),
        count="mention_count",
        hidden_count=0,
    ),
    Surface(
        "glossary.mentions",
        "api",
        "/api/v1/projects/{key}/glossary/{concept}/mentions/",
        shows=("title", "passage"),
        count="total_count",
        hidden_count=0,
    ),
    Surface(
        "glossary.match_count",
        "api",
        "/api/v1/projects/{key}/glossary/match-count/",
        params={"term": "SSO"},
        soft_readers=("participant", "agent_T", "autonomous", "agent_admin"),
        like_without=True,
    ),
    Surface(
        "web.glossary.match_count",
        "web",
        "/projects/{key}/glossary/match-count/",
        params={"term": "SSO"},
        soft_readers=("participant",),
        like_without=True,
    ),
    Surface("web.glossary.list", "web", "/projects/{key}/glossary/", shows=("lit:Single sign-on",)),
    Surface(
        "web.glossary.concept", "web", "/projects/{key}/glossary/{concept}/", shows=("lit:Single sign-on", "title")
    ),
    Surface(
        "web.glossary.mentions",
        "web",
        "/projects/{key}/glossary/{concept}/mentions/",
        params={"source": "passage", "page": "1"},
        shows=("title", "passage"),
    ),
    # --- decisions and the knowledge report ---
    Surface(
        "decisions.list", "api", "/api/v1/projects/{key}/decisions/", shows=("open",), count="total_count", delta=0
    ),
    Surface("decisions.detail", "api", "/api/v1/projects/{key}/decisions/{decision}/", shows=("open", "title")),
    Surface("web.decisions.list", "web", "/projects/{key}/decisions/", shows=("open",)),
    Surface("web.decisions.detail", "web", "/projects/{key}/decisions/{decision}/", shows=("open", "title")),
    Surface(
        "web.decisions.edit",
        "web",
        "/projects/{key}/decisions/{decision}/edit/",
        shows=("open",),
        soft_readers=("participant",),
    ),
    Surface(
        "knowledge_report",
        "api",
        "/api/v1/projects/{key}/knowledge-report/",
        params={"rules": "action_item_without_issue"},
        shows=("action",),
        count="items",
        hidden_count=0,
    ),
    # --- search ---
    Surface(
        "search.keyword",
        "api",
        "/api/v1/search/",
        params={"q": "CANARY", "mode": "keyword", "project_key": "{key}"},
        shows=("title",),
        count="total_count",
        hidden_count=0,
    ),
    Surface(
        "search.semantic",
        "api",
        "/api/v1/search/",
        params={"q": "CANARY", "mode": "semantic", "project_key": "{key}"},
        absent_for_all=True,
        lenient=True,
    ),
    Surface(
        "search.hybrid",
        "api",
        "/api/v1/search/",
        params={"q": "CANARY", "mode": "hybrid", "project_key": "{key}"},
        shows=("title",),
        count="total_count",
        hidden_count=0,
        lenient=True,
    ),
    Surface(
        "search.control",
        "api",
        "/api/v1/search/",
        params={"q": "OPENMARK-91c2", "mode": "keyword", "project_key": "{key}"},
        shows=("open",),
    ),
    Surface(
        "search.expand",
        "api",
        "/api/v1/search/",
        params={"q": "OPENMARK-91c2", "mode": "keyword", "project_key": "{key}", "expand": "1"},
        shows=("open", "title"),
    ),
    Surface("web.search", "web", "/search/", params={"q": "CANARY"}, shows=("title",)),
    # --- the transcript through the routes and filters of conversations ---
    *(
        Surface(
            f"search.{name}",
            "api",
            "/api/v1/search/",
            params={"q": "CANARY", "mode": "keyword", "project_key": "{key}", **only},
            shows=("passage",),
            count="total_count",
            hidden_count=0,
        )
        for name, only in (
            ("conversations", {"scope": "conversations"}),
            ("meetings", {"scope": "meetings"}),
            ("kind", {"kind": "meeting"}),
        )
    ),
    Surface(
        "search.in_meeting",
        "api",
        "/api/v1/search/",
        params={"q": "CANARY", "mode": "keyword", "project_key": "{key}", "conversation": "meeting:{key}/{n}"},
        shows=("passage",),
        count="total_count",
        hidden_count=0,
        missing=True,
        echoes_ref=True,
    ),
    Surface("search.chats", "api", "/api/v1/search/", params={"q": "CANARY", "scope": "chats"}, absent_for_all=True),
    # --- calendar and time ---
    Surface(
        "agenda",
        "api",
        "/api/v1/agenda/",
        params={"since": "2026-11-29", "until": "2026-12-02", "scope": "me", "kinds": "meeting,request"},
        shows=("title",),
        count="items",
        hidden_count=0,
    ),
    Surface("web.calendar.mine", "web", "/calendar/", params={"date": "2026-11-30", "days": "7"}, shows=("title",)),
    Surface(
        "web.calendar.project",
        "web",
        "/projects/{key}/calendar/",
        params={"date": "2026-11-30", "days": "7"},
        shows=("title",),
    ),
    Surface("ics.feed", "ics", "/calendar/feeds/{token}.ics", shows=("title", "location")),
    Surface("timeline", "api", "/api/v1/projects/{key}/timeline/"),
    Surface("web.timeline", "web", "/projects/{key}/timeline/"),
    # --- notifications ---
    Surface(
        "notifications.list",
        "api",
        "/api/v1/notifications/",
        params={"state": "all"},
        shows=("title",),
        count="unread_count",
        hidden_count=0,
        skip_readers=("author",),
        like_without=True,
        flip=True,
    ),
    Surface(
        "notifications.counts",
        "api",
        "/api/v1/notifications/counts/",
        count="by_kind.meeting",
        hidden_count=0,
        like_without=True,
        flip=True,
        skip_readers=("author",),
    ),
    Surface("web.notifications", "web", "/my/notifications/", shows=("title",), skip_readers=("author",)),
    Surface(
        "web.notifications.list", "web", "/partials/notifications/list/", shows=("title",), skip_readers=("author",)
    ),
    Surface(
        "web.notifications.popup", "web", "/partials/notifications/popup/", shows=("title",), skip_readers=("author",)
    ),
    Surface(
        "notifications.detail",
        "api",
        "/api/v1/notifications/{notification}/",
        shows=("title",),
        skip_readers=("author",),
        like_without=True,
        note="a reader asks for the row about the meeting that is its own",
    ),
    # --- people ---
    Surface(
        "external_participants.list",
        "api",
        "/api/v1/projects/{key}/external-participants/",
        params={"q": "canary"},
        shows=("guest",),
        count="total_count",
        hidden_count=0,
    ),
    Surface(
        "external_participants.detail",
        "api",
        "/api/v1/projects/{key}/external-participants/{guest}/",
        shows=("guest",),
        missing=False,
    ),
)

SURFACE_IDS = frozenset(s.id for s in SURFACES)


#: Read routes in or next to the meetings area that serve no meeting content, with the reason.
#: Chats hold no meeting content; their own privacy tests read and write every route as each reader.
PEOPLE_REASON = "the people of chats and their accounts: test_chat_people.py, test_chat_accounts.py"
CHAT_REASON = "a chat, not a meeting: every route is swept in test_conversation_leaks.py"
REQUEST_REASON = "requests and links of chats, not of meetings: every route is swept in test_conversation_leaks.py"
SUGGESTION_REASON = (
    "suggestions about chats, without their words: test_request_suggestions.py, test_request_suggested_issues.py"
)
ADMIN_PAGE_REASON = "administrators only: everybody else gets 403 (test_conversation_source_pages.py, PAGES)"
SOURCE_REASON = (
    "a bot service's own calls about chats, which return no message: test_chat_sources.py, test_chat_ingest.py"
)
REPORT_REASON = "counts of chats, not of meetings: swept in test_conversation_reports.py"
PAGE_REASON = "pages and fragments of chats, not of meetings: every one is swept in test_conversation_leaks.py"
REQUEST_PAGE_REASON = "pages about requests in chats, not in meetings: each is swept in test_conversation_leaks.py"
EXEMPT_READS: dict[tuple[str, str], str] = {
    ("GET", "/my/conversation-requests/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/conversation-requests/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/conversation-requests/chats/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/conversation-requests/{}/assignees/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/conversation-requests/{}/dialog/{}/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/conversations/chat/{}/requests/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/conversations/chat/{}/issue-copying/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/reports/client-activity/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/reports/conversation-requests/"): REQUEST_PAGE_REASON,
    ("GET", "/projects/{}/conversations/"): PAGE_REASON,
    ("GET", "/projects/{}/conversations/clients/"): PAGE_REASON,
    ("GET", "/projects/{}/conversations/connect/{}/"): PAGE_REASON,
    ("GET", "/projects/{}/conversations/chat/{}/"): PAGE_REASON,
    ("GET", "/projects/{}/conversations/chat/{}/messages/"): PAGE_REASON,
    ("GET", "/projects/{}/conversations/chat/{}/people/choices/"): PAGE_REASON,
    ("GET", "/projects/{}/conversations/chat/{}/members/choices/"): PAGE_REASON,
    ("GET", "/api/v1/projects/{}/conversations/"): CHAT_REASON,
    ("GET", "/api/v1/projects/{}/conversations/chat/{}/"): CHAT_REASON,
    ("GET", "/api/v1/projects/{}/conversations/chat/{}/passages/"): CHAT_REASON,
    ("GET", "/api/v1/projects/{}/conversations/chat/{}/revisions/"): CHAT_REASON,
    ("GET", "/api/v1/projects/{}/conversations/chat/{}/redactions/"): CHAT_REASON,
    ("GET", "/api/v1/projects/{}/conversations/chat/{}/people/"): PEOPLE_REASON,
    ("GET", "/api/v1/projects/{}/conversations/chat/{}/links/"): REQUEST_REASON,
    ("GET", "/api/v1/projects/{}/conversations/chat/{}/quote-copies/"): REQUEST_REASON,
    ("GET", "/api/v1/projects/{}/conversation-requests/"): REQUEST_REASON,
    ("GET", "/api/v1/projects/{}/conversation-requests/{}/suggested-issues/"): SUGGESTION_REASON,
    ("GET", "/api/v1/projects/{}/conversations/chat/{}/request-suggestions/"): SUGGESTION_REASON,
    ("GET", "/api/v1/users/me/conversation-requests/"): REQUEST_REASON,
    ("GET", "/api/v1/projects/{}/reports/conversation-requests/"): REPORT_REASON,
    ("GET", "/api/v1/projects/{}/reports/client-activity/"): REPORT_REASON,
    ("GET", "/api/v1/users/me/chat-accounts/"): PEOPLE_REASON,
    ("GET", "/api/v1/conversation-sources/{}/links/"): PEOPLE_REASON,
    ("GET", "/api/v1/conversation-sources/"): SOURCE_REASON,
    ("GET", "/api/v1/conversation-sources/{}/"): SOURCE_REASON,
    ("GET", "/api/v1/conversation-sources/{}/chats/"): SOURCE_REASON,
    ("GET", "/api/v1/conversation-sources/{}/notice/"): "the recording notice: no content of anybody",
    ("GET", "/admin/conversations/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/sources/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/sources/new/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/sources/projects/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/sources/accounts/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/sources/{}/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/notice/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/notice/add/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/notice/{}/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/retention/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/erasure/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/erasure/new/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/erasure/people/"): ADMIN_PAGE_REASON,
    ("GET", "/admin/conversations/erasure/{}/"): ADMIN_PAGE_REASON,
    ("GET", "/api/v1/admin/conversations/notice-texts/"): "administrators only; the texts of the recording notice",
    ("GET", "/api/v1/admin/conversations/notice-settings/"): "administrators only; who the recording notice names",
    ("GET", "/api/v1/conversation-sources/{}/chats/{}/cursor/"): SOURCE_REASON,
    ("GET", "/api/v1/projects/{project_key}/links/rebuild/status/"): "the same counts as links.stats, which is swept",
    ("GET", "/api/v1/admin/links/rebuild/status/"): "administrators only",
    (
        "GET",
        "/api/v1/admin/conversations/erasure-requests/{}/",
    ): "administrators only; refs and counts, no text",
    ("GET", "/api/v1/admin/conversations/retention/"): "administrators only; settings and counts, no titles or text",
    ("GET", "/api/v1/admin/meeting-media/reprobe/"): "administrators only; an instance-wide count, no meeting data",
    (
        "GET",
        "/api/v1/admin/speech/connection/",
    ): "global administrators only; the speech service connection (URL, mode, capabilities), no meeting data",
    (
        "GET",
        "/admin/integrations/speech/",
    ): "global administrators only; the connection and the instance's jobs by ref and status, no transcript text, "
    "and no title of a restricted meeting the administrator is not in (test_speech_pages)",
    (
        "GET",
        "/api/v1/projects/{}/concept-extraction/",
    ): "the project's extraction settings and status, no concept or passage text",
    ("GET", "/projects/{}/decisions/new/"): "an empty form",
    (
        "GET",
        "/api/v1/projects/{}/decisions/link-targets/",
    ): "issues and wiki pages to link a decision to, by ref and title: no meeting, passage or decision text",
    (
        "GET",
        "/partials/projects/{}/knowledge-navigation/",
    ): "three sidebar links behind the decisions read rule: no meeting content",
    ("GET", "/projects/{}/glossary/new/"): "an empty form",
    ("GET", "/projects/{}/meetings/new/"): "an empty form",
    ("GET", "/projects/{}/meeting-series/new/"): "an empty form",
    (
        "GET",
        "/projects/{}/meeting-form/versions/",
    ): "version names and ids for the meeting form, behind manage_meetings; a meeting id is checked like its form",
    (
        "GET",
        "/projects/{}/meeting-form/sprints/",
    ): "sprint names and ids for the meeting form, behind manage_meetings; a meeting id is checked like its form",
    (
        "GET",
        "/projects/{}/glossary/{}/merge/confirm/",
    ): "names the two concepts the reader may open; mentions are not on it",
    ("GET", "/api/v1/calendar-feeds/"): "the reader's own feed settings, no items",
    ("GET", "/my/calendar-feeds/"): "the reader's own feed settings, no items",
    ("GET", "/api/v1/notification-preferences/"): "the reader's own preferences",
    (
        "GET",
        "/api/v1/projects/{}/webhooks/",
    ): "webhook settings; meetings fire no webhook event (guarded by the registry test)",
    ("GET", "/api/v1/projects/{}/webhooks/{}/deliveries/"): "deliveries of webhooks that carry no meeting event",
    (
        "GET",
        "/partials/issues/{}/suggestions/",
    ): "link suggestions need an embedding model; no meeting feature uses one in 0.18",
    (
        "GET",
        "/partials/projects/{}/wiki/{}/suggestions/",
    ): "link suggestions need an embedding model; no meeting feature uses one in 0.18",
    ("GET", "/projects/{}/timeline/dates/{}/"): "the dates of one issue's schedule; no meeting data",
    (
        "GET",
        "/api/v1/projects/{}/meetings/{}/speech/jobs/{}/",
    ): "one job of meetings.speech, found by the same check; no transcript text (visibility matrix in "
    "test_meeting_speech_results)",
    (
        "GET",
        "/api/v1/projects/{}/meetings/{}/speech/jobs/{}/preview/",
    ): "a waiting speech transcript, behind the transcript import's check (visibility matrix in "
    "test_meeting_speech_results); no job waits in the canary world",
}

#: Web POST forms of the area: browser sessions only. Web pages do not accept API keys, so an agent has no way
#: in; each form calls the service its REST route calls (swept in ``leak_writes``).
WEB_FORM_REASON = "a web form: browser sessions only, the same service as its REST route"
