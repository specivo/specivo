"""Every surface a restricted chat could leak on, as data, and why each other read route needs no entry.

Not a test module. ``test_conversation_leaks.py`` runs :data:`SURFACES` for every reader of ``chat_leak_world``
and walks every other read route of the app (``test_no_other_route_shows_a_marker``), so that a route added later
is checked from its first day: one that shows a marker to a member must be declared here, with its counts.
A route the walk cannot fill in is in :data:`EXEMPT` or in ``chat_leak_elsewhere``, with the reason;
``test_chat_leak_registry`` fails for any other.
"""

from __future__ import annotations

from tests.integration.chat_leak_world import RESTRICTED_OPEN
from tests.integration.leak_harness import Surface

P = "/api/v1/projects/{key}"
C = P + "/conversations/chat/{n}"
W = "/projects/{key}/conversations"
WC = W + "/chat/{n}"
SEARCH = "/api/v1/search/"
#: No reader inside holds ``manage_project``.
MEMBERS = ("author", "member", "agent_for_member", "autonomous")
#: The number on a tab of the inbox, and in the row of all clients of the report.
TAB = r're:data-sp-inbox-count="{}">(\d+)<'
ALL_CLIENTS = r're:sp-report-total">.*?<td class="sp-aiu-num">(?:<span[^>]*>)?(\d+)'
INBOX = "/projects/{key}/conversation-requests/"
CALENDAR = {"date": "{day}", "days": "7"}


def _inbox(name: str, shows: tuple[str, ...], tab: str = "open", delta: int | None = None, **ask: str) -> Surface:
    """The inbox of the project as the address *ask* narrows it, by the number on *tab*."""
    params = {**({"tab": tab} if tab != "open" else {}), **ask}
    count = TAB.format(tab)
    return Surface(
        f"web.requests.{name}", "web", INBOX, params=params, shows=shows, count=count, delta=delta, like_without=True
    )


def _dialog(kind: str, shows: tuple[str, ...] = ("participant", "lit:Can you look at it today?")) -> Surface:
    path = f"{INBOX}{{request}}/dialog/{{to_{kind}}}/"
    return Surface(
        f"web.requests.dialog.{kind}",
        "web",
        path,
        shows=shows,
        missing=True,
        soft_readers=("member",),
        like_without=True,
    )


def _search(scope: str, shows: tuple[str, ...], **more: str) -> Surface:
    params = {"q": "CHATMARK", "mode": "keyword", "project_key": "{key}", "scope": scope, **more}
    name = ".".join((scope, *(k for k in more if k != "q")))
    return Surface(f"search.{name}", "api", SEARCH, params=params, shows=shows, count="total_count")


SURFACES: tuple[Surface, ...] = (
    # --- the chat over REST ---
    Surface(
        "chats.list",
        "api",
        P + "/conversations/",
        shows=("title", "second", "client", "client_key", "open"),
        count="total_count",
        delta=2,
    ),
    Surface("chats.detail", "api", C + "/", shows=("title", "ref", "lit:ACME Retail"), missing=True),
    Surface(
        "chats.passages", "api", C + "/passages/", shows=("message", "transcript", "filename", "topic"), missing=True
    ),
    Surface(
        "chats.passages.q",
        "api",
        C + "/passages/",
        params={"q": "CHATMARK"},
        shows=("message",),
        count="total_count",
        missing=True,
    ),
    Surface(
        "chats.revisions",
        "api",
        C + "/revisions/",
        shows=("revision",),
        count="total_count",
        missing=True,
    ),
    Surface(
        "chats.redactions",
        "api",
        C + "/redactions/",
        count="total_count",
        missing=True,
        soft_readers=MEMBERS,
    ),
    Surface(
        "chats.people",
        "api",
        C + "/people/",
        shows=("speaker", "username", "participant"),
        count="total_count",
        missing=True,
    ),
    Surface("chats.links", "api", C + "/links/", shows=("open",), count="$", missing=True),
    Surface("chats.quote_copies", "api", C + "/quote-copies/", missing=True, soft_readers=MEMBERS),
    Surface(
        "chats.suggestions",
        "api",
        C + "/request-suggestions/",
        shows=("lit:no_reply_needed",),
        count="items",
        missing=True,
    ),
    # --- requests, reports ---
    Surface(
        "requests.project",
        "api",
        P + "/conversation-requests/",
        params={"limit": "100", "status": "open"},
        shows=("title", "second", "participant"),
        count="total_count",
        delta=RESTRICTED_OPEN,
    ),
    Surface(
        "requests.project.dismissed",
        "api",
        P + "/conversation-requests/",
        params={"limit": "100", "status": "dismissed"},
        shows=("reason",),
        count="total_count",
    ),
    Surface(
        "requests.mine",
        "api",
        "/api/v1/users/me/conversation-requests/",
        shows=("title",),
        count="total_count",
    ),
    Surface(
        "requests.suggested_issues",
        "api",
        P + "/conversation-requests/{request}/suggested-issues/",
        missing=True,
    ),
    Surface(
        "reports.requests",
        "api",
        P + "/reports/conversation-requests/",
        params={"from": "{since}", "to": "{until}"},
        shows=("lit:ACME Retail",),
        count="total.open",
        delta=RESTRICTED_OPEN,
    ),
    Surface(
        "reports.client_activity",
        "api",
        P + "/reports/client-activity/",
        params={"days": "30"},
        # The clients are listed whatever the chats are: that one has a chat is what only the rule can show.
        shows=("lit:ACME Retail", "client", 'lit:"no_visible_chat":false'),
        count="items",
        delta=0,
        like_without=True,
    ),
    # --- clients and people ---
    Surface("clients.list", "api", "/api/v1/clients/", shows=("lit:ACME Retail",), like_without=True),
    Surface("clients.detail", "api", "/api/v1/clients/{client_key}/", shows=("lit:ACME Retail",), like_without=True),
    Surface("clients.project", "api", P + "/clients/", shows=("lit:ACME Retail",), like_without=True),
    Surface("web.clients.list", "web", "/clients/", shows=("lit:ACME Retail",), soft_readers=("member",)),
    Surface(
        "web.clients.detail",
        "web",
        "/clients/{client_key}/",
        shows=("title", "open"),
        soft_readers=("member",),
        like_without=True,
    ),
    Surface(
        "web.clients.edit", "web", "/clients/{client_key}/edit/", shows=("lit:ACME Retail",), soft_readers=("member",)
    ),
    Surface(
        "web.clients.projects",
        "web",
        "/clients/{client_key}/projects/",
        shows=("lit:ACME Retail",),
        soft_readers=("member",),
    ),
    Surface(
        "external_participants.list",
        "api",
        P + "/external-participants/",
        params={"q": "CHATMARK"},
        shows=("participant",),
        count="total_count",
    ),
    Surface(
        "external_participants.detail",
        "api",
        P + "/external-participants/{participant}/",
        shows=("participant",),
    ),
    # --- pages ---
    Surface("web.chats.list", "web", W + "/", shows=("title", "second", "client", "open"), like_without=True),
    Surface("web.chats.list.q", "web", W + "/", params={"q": "CHATMARK"}, shows=("title", "second"), like_without=True),
    Surface("web.chats.clients", "web", W + "/clients/", shows=("lit:ACME Retail",), like_without=True),
    Surface("web.chats.clients.q", "web", W + "/clients/", params={"q": "CHATMARK"}, shows=("client",)),
    Surface("web.chats.detail", "web", WC + "/", shows=("title", "message", "speaker"), missing=True),
    Surface("web.chats.people", "web", WC + "/", params={"tab": "people"}, shows=("participant",), missing=True),
    Surface("web.chats.members", "web", WC + "/", params={"tab": "members"}, shows=("title",), missing=True),
    Surface(
        "web.chats.history",
        "web",
        WC + "/",
        params={"tab": "history"},
        shows=("revision",),
        missing=True,
        skip_readers=("admin",),
        note="an administrator signed in reads there what was hidden",
    ),
    Surface("web.chats.settings", "web", WC + "/", params={"tab": "settings"}, shows=("title",), missing=True),
    Surface("web.chats.find", "web", WC + "/", params={"q": "CHATMARK"}, shows=("message",), missing=True),
    Surface("web.chats.at", "web", WC + "/", params={"at": "1"}, shows=("message",), missing=True),
    Surface("web.chats.messages", "web", WC + "/messages/", shows=("message", "transcript"), missing=True),
    Surface(
        "web.chats.people.choices",
        "web",
        WC + "/people/choices/",
        params={"q": "CHATMARK"},
        shows=("participant",),
        missing=True,
        soft_readers=("member",),
    ),
    Surface("web.chats.members.choices", "web", WC + "/members/choices/", missing=True, soft_readers=("member",)),
    # --- pages of requests ---
    _inbox("inbox", ("title", "second", "client", "participant", "open"), delta=RESTRICTED_OPEN),
    _inbox("inbox.resolved", ("title", "reason"), tab="resolved"),
    _inbox("inbox.chat", ("title", "participant"), chat="{n}"),
    _inbox("inbox.client", ("second", "client"), client="{second_client}"),
    _inbox("inbox.assignee", ("title", "participant"), assignee="{assignee}"),
    Surface("web.requests.chats", "web", INBOX + "chats/", shows=("title", "second", "client"), like_without=True),
    Surface(
        "web.requests.chats.q",
        "web",
        INBOX + "chats/",
        params={"q": "CHATMARK"},
        shows=("title", "second"),
        count="$",
        like_without=True,
    ),
    Surface(
        "web.requests.mine",
        "web",
        "/my/conversation-requests/",
        shows=("title", "participant"),
        count=TAB.format("open"),
        like_without=True,
    ),
    _dialog("issue"),
    _dialog("link"),
    _dialog("assign"),
    _dialog("dismiss"),
    Surface(
        "web.requests.assignees",
        "web",
        INBOX + "{request}/assignees/",
        shows=("lit:participant",),
        missing=True,
        soft_readers=("member",),
        like_without=True,
    ),
    Surface(
        "web.chats.requests",
        "web",
        WC + "/requests/",
        params={"numbers": "5,6"},
        shows=("lit:Client request at message 5",),
        missing=True,
    ),
    Surface(
        "web.chats.issue_copying",
        "web",
        WC + "/issue-copying/",
        shows=("lit:Text in this chat was hidden",),
        missing=True,
        soft_readers=("member",),
    ),
    Surface(
        "web.reports.requests",
        "web",
        "/projects/{key}/reports/conversation-requests/",
        params={"from": "{since}", "to": "{until}"},
        shows=("lit:ACME Retail", "client"),
        count=ALL_CLIENTS,
        delta=RESTRICTED_OPEN,
        like_without=True,
    ),
    Surface(
        "web.reports.client_activity",
        "web",
        "/projects/{key}/reports/client-activity/",
        params={"days": "30"},
        shows=("lit:ACME Retail", "client"),
        # The rows are the same for everybody; those with a last message are the clients of chats the reader may open.
        count='times:data-testid="activity-last"',
        delta=1,
        like_without=True,
    ),
    # --- quotes on other items ---
    Surface(
        "web.quotes.issue",
        "web",
        "/partials/issues/{issue}/conversation-quotes/",
        shows=("message", "title", "participant"),
        count='times:data-testid="conversation-quote"',
        like_without=True,
    ),
    Surface(
        "web.quotes.wiki",
        "web",
        "/partials/projects/{key}/wiki/{wiki}/conversation-quotes/",
        shows=("message", "title", "participant"),
        count='times:data-testid="conversation-quote"',
        like_without=True,
    ),
    Surface(
        "quotes.issue",
        "api",
        "/api/v1/issues/{issue}/conversation-quotes/",
        shows=("message", "title", "participant"),
        count="total_count",
    ),
    Surface(
        "quotes.wiki",
        "api",
        P + "/wiki/{wiki}/conversation-quotes/",
        shows=("message", "title"),
        count="total_count",
    ),
    Surface(
        "quotes.issue.meetings_only",
        "api",
        "/api/v1/issues/{issue}/meeting-quotes/",
        absent_for_all=True,
        note="the older route tells of meetings only",
    ),
    Surface("web.issue_page", "web", "/issue/{issue}/", shows=("open",), like_without=True),
    Surface("web.wiki_page", "web", "/projects/{key}/wiki/{wiki}/", shows=("open",), like_without=True),
    # --- link graph, context pack, people ---
    Surface("links.issue", "api", "/api/v1/issues/{issue}/links/", shows=("title", "ref"), like_without=True),
    Surface(
        "links.graph",
        "api",
        "/api/v1/links/",
        params={"ref": "{issue}", "depth": "2", "expand_chats": "true"},
        shows=("title", "ref"),
        like_without=True,
    ),
    Surface(
        "links.graph.people",
        "api",
        "/api/v1/links/",
        params={"ref": "{issue}", "depth": "2", "expand_chats": "true", "kinds": "discussed_in,wrote_in,with_client"},
        shows=("title",),
        like_without=True,
        flip=True,
    ),
    Surface(
        "links.chat_root",
        "api",
        "/api/v1/links/",
        params={"ref": "chat:{key}/{n}"},
        shows=("title",),
        missing=True,
        echoes_ref=True,
    ),
    Surface("links.project", "api", P + "/links/", shows=("ref",), like_without=True, flip=True),
    Surface(
        "links.stats",
        "api",
        P + "/links/stats/",
        soft_readers=MEMBERS,
        like_without=True,
        note="needs manage_project; the hidden manager holds it",
    ),
    Surface("links.wiki", "api", P + "/wiki/{wiki}/links/", shows=("title",), like_without=True),
    Surface("wiki.graph", "api", P + "/wiki/graph/", shows=("open",)),
    Surface(
        "web.context_panel",
        "web",
        "/partials/projects/{key}/context/",
        params={"ref": "{issue}"},
        shows=("message",),
        like_without=True,
    ),
    Surface(
        "context_pack",
        "api",
        "/api/v1/context-pack/",
        params={"ref": "{issue}"},
        shows=("message", "title"),
        like_without=True,
    ),
    Surface(
        "context_pack.chat",
        "api",
        "/api/v1/context-pack/",
        params={"ref": "chat:{key}/{n}"},
        missing=True,
        echoes_ref=True,
        lenient=True,
    ),
    Surface(
        "who_knows",
        "api",
        P + "/who-knows/",
        params={"ref": "{issue}", "include_assignee": "false"},
        shows=("ref",),
        count="people",
    ),
    # --- search: every scope ---
    _search("all", ("title", "message")),
    _search("conversations", ("title", "message", "participant")),
    _search("chats", ("title", "message")),
    _search("chats", ("title",), q="Can you look", thread="{thread}"),
    _search("chats", ("title",), client="{client_key}"),
    _search("chats", ("title",), date_from="{since}", date_to="{until}"),
    Surface(
        "search.meetings",
        "api",
        SEARCH,
        params={"q": "CHATMARK", "mode": "keyword", "project_key": "{key}", "scope": "meetings"},
        absent_for_all=True,
    ),
    Surface(
        "search.others",
        "api",
        SEARCH,
        params={"q": "CHATMARK", "mode": "keyword", "project_key": "{key}", "scope": "issues"},
        absent_for_all=True,
    ),
    Surface(
        "search.in_chat",
        "api",
        SEARCH,
        params={"q": "CHATMARK", "mode": "keyword", "project_key": "{key}", "conversation": "chat:{key}/{n}"},
        shows=("message",),
        count="total_count",
        missing=True,
        echoes_ref=True,
    ),
    Surface(
        "search.speaker",
        "api",
        SEARCH,
        params={"q": "Can you look", "mode": "keyword", "project_key": "{key}", "speaker": "CHATMARK-PARTICIPANT-5d1e"},
        shows=("title",),
        count="total_count",
    ),
    Surface(
        "search.control",
        "api",
        SEARCH,
        params={"q": "OPENMARK-91c2", "mode": "keyword", "project_key": "{key}"},
        shows=("open",),
        like_without=True,
    ),
    Surface(
        "search.expand",
        "api",
        SEARCH,
        params={"q": "OPENMARK-91c2", "mode": "keyword", "project_key": "{key}", "expand": "1"},
        shows=("open", "title"),
        like_without=True,
        flip=True,
    ),
    Surface("search.everywhere", "api", SEARCH, params={"q": "CHATMARK", "mode": "keyword"}, shows=("title",)),
    Surface("web.search", "web", "/search/", params={"q": "CHATMARK"}, shows=("title",), like_without=True),
    Surface(
        "web.search.chats",
        "web",
        "/search/",
        params={"q": "CHATMARK", "scope": "chats"},
        shows=("message",),
        like_without=True,
    ),
    # --- calendar ---
    Surface(
        "agenda",
        "api",
        "/api/v1/agenda/",
        params={"since": "{since}", "until": "{until}", "scope": "me", "kinds": "request"},
        shows=("ref",),
        like_without=True,
        flip=True,
        note="somebody responsible for the open chat has its request here",
    ),
    Surface("web.calendar.mine", "web", "/calendar/", params=CALENDAR, shows=("lit:/conversations/chat/1/",)),
    Surface(
        "web.calendar.project",
        "web",
        "/projects/{key}/calendar/",
        params=CALENDAR,
        shows=("lit:/conversations/chat/1/",),
    ),
    Surface(
        "ics.feed",
        "ics",
        "/calendar/feeds/{token}.ics",
        shows=("lit:/conversations/chat/1/",),
        skip_readers=("scoped_key",),
        note="made by the account itself, whose key is limited and not its feed",
    ),
    # --- notifications ---
    Surface(
        "notifications.list",
        "api",
        "/api/v1/notifications/",
        params={"state": "all"},
        shows=("title",),
        count="unread_count",
        like_without=True,
        flip=True,
    ),
    Surface(
        "notifications.counts",
        "api",
        "/api/v1/notifications/counts/",
        count="by_kind.conversation",
        like_without=True,
        flip=True,
    ),
    Surface(
        "notifications.detail",
        "api",
        "/api/v1/notifications/{notification}/",
        shows=("title",),
        like_without=True,
        note="a reader asks for the row that is its own",
    ),
    Surface("web.notifications", "web", "/my/notifications/", shows=("title",), like_without=True),
    Surface("web.notifications.list", "web", "/partials/notifications/list/", shows=("title",), like_without=True),
    Surface("web.notifications.popup", "web", "/partials/notifications/popup/", shows=("title",), like_without=True),
)

#: Surfaces that show a member nothing of the chat, with the reason; the absence is checked all the same.
NO_CONTROL: dict[str, str] = {
    "chats.quote_copies": "manage_conversations is not enough here for a member; counts of copies only",
    "requests.suggested_issues": "needs an embedding model; with one: test_request_suggested_issues.py",
    "links.stats": "counts only; the manager who may call it is outside (its answer equals that without the chats)",
    "context_pack.chat": "a chat is no root of a context pack: refused like a missing one",
    "web.chats.members.choices": "people of the project to add; no text of the chat",
}

#: Single routes the walk leaves out although it could fill them in.
EXEMPT: dict[tuple[str, str], str] = {
    ("GET", "/api/v1/admin/conversations/erasure-requests/{}/"): "administrators only; refs and counts, no text",
    ("GET", "/admin/conversations/erasure/{}/"): "administrators only; refs and counts, no text",
    ("GET", "/projects/{}/conversations/connect/{}/"): "a used code tells its maker of the chat: "
    "test_a_used_connect_code_tells_only_who_may_open_the_chat",
}
