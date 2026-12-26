"""Hostile GitHub issues, without a database: what parsing, the safe text and the renderer make of them.

Anyone on the internet can open an issue in a public repository, so every
title, body and login here is written by an attacker. Each test names the
attack it tries; the mirror must keep the text readable and nothing more.
"""

from __future__ import annotations

import re

import pytest

from specivo.hooks.providers import get_provider
from specivo.services.external_images import (
    ExternalImagesMode,
    ExternalImagesPolicy,
    parse_site,
    reset_policy,
    use_policy,
)
from specivo.services.issue_mirror import text as mirror_text
from specivo.services.markdown_service import render_plain_markdown
from specivo.services.mention_service import MentionService
from tests.fixtures.forge_hooks import issues_payload

pytestmark = pytest.mark.unit

HOST = "forge.example.com"
REPO = "example-org/widgets"
URL = f"https://{HOST}/{REPO}/issues/8"
TRACKER = "tracker.example.net"


def _parse(payload):
    return get_provider("github").parse_issue(payload)


def _event(**changes):
    event = _parse(issues_payload(**changes))
    assert event is not None
    return event


def _rendered(body: str) -> str:
    """The body as a reader's browser receives it: the mirror's safe text through the shared renderer."""
    text = mirror_text.description(_event(body=body), URL, "github")
    assert text is not None
    return str(render_plain_markdown(text))


def _mentions(text: str | None) -> list[str]:
    return MentionService().parse_mentions(text or "")


class TestPayloadShape:
    """A signed body with fields of the wrong type or range never becomes an issue, and never raises."""

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda p: p.pop("action"),
            lambda p: p.update(action=["opened"]),
            lambda p: p.update(action=None),
            lambda p: p.update(issue="not an object"),
            lambda p: p.update(issue=[]),
            lambda p: p["issue"].pop("id"),
            lambda p: p["issue"].update(id=True),
            lambda p: p["issue"].update(id="2861440153"),
            lambda p: p["issue"].update(id=0),
            lambda p: p["issue"].update(id=-5),
            lambda p: p["issue"].update(number=True),
            lambda p: p["issue"].update(number="8"),
            lambda p: p["issue"].update(number=-8),
            lambda p: p["issue"].update(number=0),
            lambda p: p["issue"].update(number=2**31),
            lambda p: p["issue"].update(number=8.0),
            lambda p: p["issue"].update(pull_request={"url": "https://forge.example.com/x"}),
        ],
        ids=[
            "no-action",
            "action-list",
            "action-null",
            "issue-string",
            "issue-list",
            "no-id",
            "id-bool",
            "id-string",
            "id-zero",
            "id-negative",
            "number-bool",
            "number-string",
            "number-negative",
            "number-zero",
            "number-overflow",
            "number-float",
            "pull-request-key",
        ],
    )
    def test_a_malformed_issue_is_not_an_issue(self, mutate):
        payload = issues_payload()
        mutate(payload)
        assert _parse(payload) is None

    @pytest.mark.parametrize(
        "value", [None, 42, ["a", "b"], {"text": "x"}, True], ids=["null", "int", "list", "object", "bool"]
    )
    def test_title_and_body_of_another_type_read_as_empty(self, value):
        payload = issues_payload()
        payload["issue"].update(title=value, body=value)
        event = _parse(payload)
        assert event is not None
        assert (event.title, event.body) == ("", "")
        assert mirror_text.subject(event, "github") == "GitHub issue #8"
        assert mirror_text.description(event, URL, "github") is None

    def test_a_user_that_is_not_an_object_reads_as_unknown(self):
        payload = issues_payload()
        payload["issue"]["user"] = "casey-example"
        event = _parse(payload)
        assert event is not None
        assert mirror_text.facts(event, HOST, REPO).reporter_login == mirror_text.UNKNOWN_REPORTER

    def test_a_huge_title_and_body_are_cut_before_anything_else_reads_them(self):
        event = _event(title="T" * 100_000, body="B" * (3 * 1024 * 1024))
        assert len(event.title) <= 1024
        assert len(event.body) <= 1024 * 1024
        assert len(mirror_text.subject(event, "github")) <= 256


class TestUnicodeInTitles:
    """Bidi, zero-width, control and line-break characters in a title."""

    @pytest.mark.parametrize(
        "breaker",
        ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " "],
        ids=["lf", "cr", "crlf", "vt", "ff", "fs", "gs", "rs", "nel", "line-sep", "para-sep"],
    )
    def test_no_line_break_survives_into_the_subject(self, breaker):
        # A line break in a subject would forge headers in mail or lines in agent output.
        subject = mirror_text.subject(_event(title=f"Harmless{breaker}Bcc: victim@example.com"), "github")
        assert not re.search(r"[\r\n\x0b\x0c\x1c-\x1e\x85  ]", subject)
        assert subject.replace("\u200b", "") == "Harmless Bcc: victim@example.com"

    def test_a_title_of_spaces_falls_back(self):
        assert mirror_text.subject(_event(title=" \t\n  "), "github") == "GitHub issue #8"

    def test_a_title_of_only_invisible_characters_falls_back(self):
        assert mirror_text.subject(_event(title="​‍‮⁦"), "github") == "GitHub issue #8"

    @pytest.mark.parametrize(
        "title",
        ["\u3164", "\u115f\u1160", "\uffa0", "\u2800\u2800", "\u034f", "\ufe0f\u200b"],
        ids=["hangul-filler", "hangul-choseong-jungseong", "halfwidth-filler", "braille-blank", "cgj", "vs16"],
    )
    def test_a_title_of_blank_letters_or_marks_falls_back(self, title):
        assert mirror_text.subject(_event(title=title), "github") == "GitHub issue #8"

    def test_a_title_with_one_visible_letter_is_kept(self):
        assert mirror_text.subject(_event(title="\u200bA\u3164"), "github").replace("\u200b", "").startswith("A")

    def test_bidi_and_zero_width_characters_do_not_hide_a_mention(self):
        for title in ("@‮ghm_bob", "@​ghm_bob", "‮@ghm_bob", "@⁦ghm_bob⁩"):
            assert _mentions(mirror_text.subject(_event(title=title), "github")) == [], title

    def test_the_subject_is_cut_after_neutralising(self):
        # A login at the cut must not lose its zero-width space and come back as a mention.
        title = "x" * 254 + " @ghm_bob"
        subject = mirror_text.subject(_event(title=title), "github")
        assert len(subject) <= 256
        assert _mentions(subject) == []


class TestMentions:
    """Every form of ``@login`` in outsider text: none may reach the mention matcher."""

    @pytest.mark.parametrize(
        "body",
        [
            "@ghm_bob please look",
            "Line one\n@ghm_bob at the start of a line",
            "> quoted @ghm_bob",
            "`@ghm_bob` in inline code",
            "```\n@ghm_bob in a fence\n```",
            "    @ghm_bob in an indented block",
            "[@ghm_bob](https://forge.example.com/ghm_bob) in a link",
            "<a href='mailto:@ghm_bob'>@ghm_bob</a> in raw HTML",
            "**@ghm_bob** in bold",
            "(@ghm_bob) in brackets",
            "@@ghm_bob doubled",
            "@ghm_bob.@ghm_alice chained",
            "cc:@ghm_bob,@ghm_alice;@here @channel @everyone @all",
            "@GHM_BOB in capitals",
        ],
    )
    def test_no_mention_survives(self, body):
        text = mirror_text.description(_event(body=body), URL, "github")
        assert _mentions(text) == []

    @pytest.mark.parametrize(
        "body",
        ["＠ghm_bob", "﹫ghm_bob", "@ghm_bоb", "&#64;ghm_bob", "&commat;ghm_bob", "%40ghm_bob"],
        ids=["fullwidth-at", "small-at", "cyrillic-o", "decimal-entity", "named-entity", "percent"],
    )
    def test_look_alikes_and_encodings_are_not_mentions(self, body):
        # Only the ASCII "@" in the Markdown source is read as a mention; the rest stays text.
        text = mirror_text.description(_event(body=body), URL, "github")
        assert _mentions(text) == []

    def test_titles_carry_no_chat_broadcast(self):
        # Titles reach chat channels through outgoing webhooks.
        subject = mirror_text.subject(_event(title="Outage @here @channel @everyone"), "github")
        assert not re.search(r"@(here|channel|everyone)\b", subject)


class TestLogins:
    """The reporter's login is kept only if it reads as a GitHub login; its link is built from the host."""

    @pytest.mark.parametrize(
        ("login", "kept"),
        [
            ("casey-example", "casey-example"),
            ("dependabot[bot]", "dependabot"),
            ("../../admin", "unknown"),
            ("casey/../../evil", "unknown"),
            ("evil.example.net", "unknown"),
            ("casey example", "unknown"),
            ("casey‮elpmaxe", "unknown"),
            ("ca​sey", "unknown"),
            ("cаsey", "unknown"),  # Cyrillic a
            ("casey\x00", "unknown"),
            ("casey\n", "unknown"),
            ("<script>", "unknown"),
            ("javascript:alert(1)", "unknown"),
            ("@casey", "unknown"),
            ("a" * 40, "unknown"),
            ("", "unknown"),
        ],
    )
    def test_logins(self, login, kept):
        facts = mirror_text.facts(_event(login=login), HOST, REPO)
        assert facts.reporter_login == kept
        url = mirror_text.profile_url(HOST, facts.reporter_login)
        if kept == "unknown":
            assert url is None
        else:
            assert url == f"https://{HOST}/{kept}"

    def test_a_forged_profile_link_is_never_read(self):
        payload = issues_payload()
        payload["issue"]["user"]["html_url"] = "https://evil.example.net/casey-example"
        facts = mirror_text.facts(_parse(payload), HOST, REPO)
        assert mirror_text.profile_url(HOST, facts.reporter_login) == f"https://{HOST}/casey-example"

    @pytest.mark.parametrize(
        "html_url",
        [
            "https://evil.example.net/example-org/widgets/issues/8",
            "https://forge.example.com.evil.example.net/example-org/widgets/issues/8",
            "https://forge.example.com@evil.example.net/example-org/widgets/issues/8",
            "https://forge.example.com/example-org/widgets/issues/9",
            "javascript:alert(document.domain)",
            "data:text/html,<script>alert(1)</script>",
            "//evil.example.net/x",
        ],
    )
    def test_the_issue_link_is_built_whatever_the_payload_says(self, html_url):
        facts = mirror_text.facts(_event(html_url=html_url), HOST, REPO)
        assert facts.url == URL


class TestMarkup:
    """Script, event handlers, dangerous URLs and layout hijacks in the body, as the reader receives them."""

    @pytest.mark.parametrize(
        "body",
        [
            "<script>alert(1)</script>",
            "<img src=x onerror=alert(1)>",
            "<svg onload=alert(1)><circle/></svg>",
            "<iframe src='https://evil.example.net'></iframe>",
            "<object data='https://evil.example.net/x.swf'></object>",
            "<embed src='https://evil.example.net/x'>",
            "<style>body{display:none}</style>",
            "<link rel=stylesheet href='https://evil.example.net/x.css'>",
            "<meta http-equiv='refresh' content='0;url=https://evil.example.net'>",
            "<form action='https://evil.example.net'><input name=password><button>Sign in</button></form>",
            "<base href='https://evil.example.net/'>",
            "<details open ontoggle=alert(1)>x</details>",
            "<a href='https://ok.example.net' onclick='alert(1)' onmouseover='alert(2)'>x</a>",
            "<div style='position:fixed;inset:0;z-index:9999'>overlay</div>",
            "<p tabindex=1 autofocus onfocus=alert(1)>x</p>",
            "<math><mtext><table><mglyph><style><img src=x onerror=alert(1)>",
            "<noscript><p title='</noscript><img src=x onerror=alert(1)>'>",
            "<template><script>alert(1)</script></template>",
        ],
    )
    def test_no_script_handler_or_foreign_element(self, body):
        html = _rendered(body).lower()
        assert "<script" not in html
        assert not re.search(r"<[^>]+\son[a-z]+\s*=", html)
        for tag in ("iframe", "object", "embed", "style", "link", "meta", "form", "input", "button", "base", "svg"):
            assert f"<{tag}" not in html, tag
        assert "style=" not in html

    @pytest.mark.parametrize(
        "body",
        [
            "[click](javascript:alert(1))",
            "[click](JaVaScRiPt:alert(1))",
            "[click](java\tscript:alert(1))",
            "[click](&#106;avascript:alert(1))",
            "[click](vbscript:msgbox(1))",
            "[click](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)",
            "[click](file:///etc/passwd)",
            "<a href='javascript:alert(1)'>click</a>",
            "<a href=' javascript:alert(1)'>click</a>",
            "<a href='data:text/html,x'>click</a>",
            "<a href='blob:https://evil.example.net/x'>click</a>",
            "![x](javascript:alert(1))",
            "<img src='data:image/svg+xml,<svg onload=alert(1)>'>",
            "[ref]\n\n[ref]: javascript:alert(1)",
            "<javascript:alert(1)>",
        ],
    )
    def test_no_dangerous_url(self, body):
        html = _rendered(body).lower()
        for scheme in ("javascript:", "vbscript:", "data:", "file:", "blob:"):
            for attribute in ("href", "src"):
                assert not re.search(rf'{attribute}="\s*{scheme}', html), (scheme, html)

    def test_links_open_without_the_opener(self):
        html = _rendered("[site](https://evil.example.net/phish)")
        assert 'rel="noopener noreferrer"' in html

    @pytest.mark.parametrize(
        "body",
        [
            '<div class="position-fixed top-0 start-0 w-100 h-100 z-3 bg-white">Log in again</div>',
            '<span class="modal-backdrop show fade">x</span>',
            '<div class="modal d-block">x</div>',
            '<span class="sp-notif-unread sp-btn-primary visually-hidden">x</span>',
            '<pre class="sp-mermaid">graph TD; A-->B</pre>',
            '<code class="language-python position-absolute">x</code>',
            '<table class="table position-fixed"><tr><td class="linenos d-none">x</td></tr></table>',
        ],
    )
    def test_no_layout_class_from_the_text(self, body):
        html = _rendered(body)
        classes = " ".join(re.findall(r'class="([^"]*)"', html)).split()
        for forbidden in (
            "position-fixed",
            "position-absolute",
            "top-0",
            "w-100",
            "h-100",
            "z-3",
            "modal",
            "modal-backdrop",
            "d-block",
            "d-none",
            "show",
            "sp-mermaid",
            "sp-notif-unread",
            "sp-btn-primary",
            "visually-hidden",
            "table",
            "bg-white",
        ):
            assert forbidden not in classes, (forbidden, html)

    @pytest.mark.parametrize("target", ["main", "main-content", "sp-notification-bell", "csrf-token", "content"])
    def test_ids_from_the_text_are_prefixed(self, target):
        # An id of the page itself must not be taken over by an element of the text (anchor hijack).
        html = _rendered(f'<a id="{target}" href="#{target}">x</a>\n\n<h2 id="{target}">x</h2>')
        assert f'id="{target}"' not in html
        assert f'id="user-content-{target}"' in html
        # A link to an id of the text follows the prefix, so it stays inside the text.
        assert f'href="#user-content-{target}"' in html

    def test_a_link_to_an_id_of_the_page_stays_a_plain_fragment(self):
        html = _rendered('<a href="#comment-form">reply here</a>')
        assert 'href="#comment-form"' in html
        assert "id=" not in html

    def test_a_mermaid_fence_is_text_for_the_strict_renderer(self):
        body = (
            "```mermaid\n"
            "graph TD\n"
            '  A["<img src=x onerror=alert(1)>"] --> B\n'
            "  click A call alert(1)\n"
            '  click B href "javascript:alert(2)"\n'
            "```"
        )
        html = _rendered(body)
        assert '<pre class="sp-mermaid">' in html
        # The diagram source is escaped text; the browser draws it with securityLevel "strict".
        assert "<img" not in html
        assert "&lt;img" in html

    def test_a_mermaid_init_directive_stays_in_the_source(self):
        # The browser-side filter (frontend/js/modules/mermaid.js, SECURE_KEYS) drops securityLevel overrides.
        html = _rendered('```mermaid\n%%{init: {"securityLevel": "loose"}}%%\ngraph TD; A-->B\n```')
        assert '<pre class="sp-mermaid">' in html
        assert "<script" not in html

    def test_broken_markdown_does_not_open_markup(self):
        html = _rendered("<a href='https://ok.example.net'\n\n**unclosed `code\n\n<div><span>")
        assert "<script" not in html.lower()
        assert html.count("<div") == html.count("</div>")


def _tracking_bodies() -> list[str]:
    return [
        f"![pixel](https://{TRACKER}/p.gif?u=1)",
        f'<img src="https://{TRACKER}/p.gif">',
        f'<img src="//{TRACKER}/p.gif">',
        f'<img src="/\\{TRACKER}/p.gif">',
        f'<img src="http://{TRACKER}/p.gif">',
        f'<img src=" https://{TRACKER}/p.gif">',
        f'<img src="https://{TRACKER}/p.gif" srcset="https://{TRACKER}/q.gif 2x">',
        f"[![badge](https://{TRACKER}/b.svg)](https://ok.example.net)",
        f"![x][r]\n\n[r]: https://{TRACKER}/r.gif",
    ]


class TestTrackingPixels:
    """Remote images under each external-image policy: the image's server never learns that a reader opened it."""

    @staticmethod
    def _under(policy: ExternalImagesPolicy, body: str) -> str:
        token = use_policy(policy)
        try:
            return _rendered(body)
        finally:
            reset_policy(token)

    @staticmethod
    def _loaded_hosts(html: str) -> list[str]:
        """Hosts the browser would contact for images: every src and srcset."""
        urls = re.findall(r'\s(?:src|srcset)="([^"]*)"', html)
        hosts = []
        for url in urls:
            match = re.match(r"\s*(?:https?:)?[/\\]{2}([^/\\\s]+)", url)
            if match:
                hosts.append(match.group(1).lower())
        return hosts

    @pytest.mark.parametrize("body", _tracking_bodies())
    def test_blocked_mode_loads_nothing(self, body):
        html = self._under(ExternalImagesPolicy(mode=ExternalImagesMode.BLOCKED), body)
        assert TRACKER not in self._loaded_hosts(html)

    @pytest.mark.parametrize("body", _tracking_bodies())
    def test_copy_mode_loads_only_the_copy(self, body):
        html = self._under(ExternalImagesPolicy(mode=ExternalImagesMode.COPY), body)
        assert TRACKER not in self._loaded_hosts(html)

    @pytest.mark.parametrize("body", _tracking_bodies())
    def test_an_allowlist_of_other_sites_loads_nothing(self, body):
        policy = ExternalImagesPolicy(mode=ExternalImagesMode.ALLOWLIST, sites=(parse_site("https://img.example.org"),))
        html = self._under(policy, body)
        assert TRACKER not in self._loaded_hosts(html)

    def test_a_listed_site_loads_by_the_administrators_choice(self):
        # Not an attack: an administrator who lists a site accepts that its images load inline.
        policy = ExternalImagesPolicy(mode=ExternalImagesMode.ALLOWLIST, sites=(parse_site(f"https://{TRACKER}"),))
        html = self._under(policy, f"![x](https://{TRACKER}/p.gif)")
        assert TRACKER in self._loaded_hosts(html)
