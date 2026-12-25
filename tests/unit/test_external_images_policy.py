"""The external images policy: allowlist entries, matching, the stored value, and the placeholder rendering."""

from __future__ import annotations

import json

import pytest

from specivo.core.csp import content_security_policy
from specivo.services import external_images
from specivo.services.external_images import (
    BLOCKED,
    ExternalImagesMode,
    ExternalImagesPolicy,
    SiteError,
    external_target,
    parse_site,
    parse_sites,
    policy_from_input,
    policy_from_setting,
    reset_policy,
    use_policy,
)
from specivo.services.markdown_external_images import apply_image_policy
from specivo.services.markdown_service import render_wiki_markdown

pytestmark = pytest.mark.unit

OWN = "https://tracker.example.org"


def _allow(*sites: str) -> ExternalImagesPolicy:
    return ExternalImagesPolicy(ExternalImagesMode.ALLOWLIST, tuple(parse_site(site) for site in sites))


# ---------------------------------------------------------------------------
# Allowlist entries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("written", "source"),
    [
        ("https://images.example.com", "https://images.example.com"),
        ("HTTPS://Images.Example.COM/", "https://images.example.com"),
        ("https://images.example.com:443", "https://images.example.com"),
        ("https://images.example.com:8443", "https://images.example.com:8443"),
        ("https://*.example.com", "https://*.example.com"),
        ("http://intranet:8080", "http://intranet:8080"),
        ("https://192.0.2.10", "https://192.0.2.10"),
    ],
)
def test_a_site_is_read_and_normalised(written: str, source: str) -> None:
    assert parse_site(written).source == source


@pytest.mark.parametrize(
    "written",
    [
        "*",
        "https://*",
        "https://*.com",
        "https://img*.example.com",
        "https://*.*.example.com",
        "images.example.com",
        "ftp://images.example.com",
        "javascript:alert(1)",
        "https://images.example.com/path",
        "https://images.example.com/?q=1",
        "https://user@images.example.com",
        "https://images.example.com:0",
        "https://images.example.com:70000",
        "https://-bad.example.com",
        "https://*.192.0.2.10",
        "https://exa mple.com",
        "https://images.example.com:\u00b2",
        "https://images.example.com:\u0661\u0662",
    ],
)
def test_anything_but_a_site_is_refused(written: str) -> None:
    with pytest.raises(SiteError):
        parse_site(written)


def test_the_list_is_split_deduplicated_and_warns_about_plain_http() -> None:
    parsed = parse_sites("https://a.example.com\nhttps://A.example.com/, http://b.example.com  not-a-site")
    assert [site.source for site in parsed.sites] == ["https://a.example.com", "http://b.example.com"]
    assert len(parsed.errors) == 1 and "not-a-site" in parsed.errors[0]
    assert len(parsed.warnings) == 1 and "http://b.example.com" in parsed.warnings[0]


def test_the_list_is_capped() -> None:
    parsed = parse_sites("\n".join(f"https://s{i}.example.com" for i in range(external_images.MAX_SITES + 1)))
    assert parsed.errors


def test_the_input_needs_a_known_mode_and_a_site_for_the_allowlist() -> None:
    assert policy_from_input("proxy", "")[0] is None
    policy, parsed = policy_from_input("allowlist", "")
    assert policy is None and parsed.errors
    policy, parsed = policy_from_input("allowlist", "https://a.example.com\nbad")
    assert policy is None and parsed.errors
    # Blocked keeps the list, and still checks it.
    policy, _parsed = policy_from_input("blocked", "https://a.example.com")
    assert policy == ExternalImagesPolicy(ExternalImagesMode.BLOCKED, (parse_site("https://a.example.com"),))
    assert policy.csp_sources() == ()
    assert policy_from_input("blocked", "bad")[0] is None


# ---------------------------------------------------------------------------
# Matching, as CSP matches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://github.com/a.png", True),
        ("https://GITHUB.com./a.png", True),
        ("https://github.com:443/a.png", True),
        ("https://github.com:8443/a.png", False),
        ("http://github.com/a.png", False),
        ("https://gist.github.com/a.png", False),
        ("https://evilgithub.com/a.png", False),
        ("https://github.com.evil.test/a.png", False),
        ("https://cdn.example.com/b.png", True),
        ("https://a.b.example.com/b.png", True),
        ("https://example.com/b.png", False),
        ("https://badexample.com/b.png", False),
        ("http://intranet:8080/c.png", True),
        ("https://intranet:8080/c.png", True),
        ("http://intranet/c.png", False),
        ("https://github.com:0/a.png", False),
        ("https://xn--bcher-kva.example.com/a.png", True),
        ("https://B\u00fccher.example.com/a.png", True),
    ],
)
def test_an_image_url_matches_like_csp(url: str, allowed: bool) -> None:
    policy = _allow("https://github.com", "https://*.example.com", "http://intranet:8080")
    assert policy.allows(url) is allowed


def test_blocked_mode_allows_nothing_and_adds_nothing_to_the_csp() -> None:
    kept = ExternalImagesPolicy(ExternalImagesMode.BLOCKED, (parse_site("https://github.com"),))
    assert not kept.allows("https://github.com/a.png")
    assert kept.csp_sources() == ()


@pytest.mark.parametrize(
    ("src", "target"),
    [
        ("/attachments/1/download/", None),
        ("chart.png", None),
        ("https://tracker.example.org/a.png", None),
        ("https://images.example.com/a.png", "https://images.example.com/a.png"),
        ("//images.example.com/a.png", "https://images.example.com/a.png"),
        ("/\\images.example.com/a.png", "https://images.example.com/a.png"),
        ("\\\\images.example.com/a.png", "https://images.example.com/a.png"),
        (" /\t/images.example.com/a.png", "https://images.example.com/a.png"),
        ("mailto:someone@example.com", ""),
        ("\x01https://images.example.com/a.png", "https://images.example.com/a.png"),
    ],
)
def test_the_target_of_an_image(src: str, target: str | None) -> None:
    assert external_target(src, OWN) == target


# ---------------------------------------------------------------------------
# The stored value
# ---------------------------------------------------------------------------


def test_the_stored_value_round_trips() -> None:
    policy = _allow("https://github.com", "https://*.example.com")
    assert policy_from_setting(policy.to_json()) == policy


@pytest.mark.parametrize("raw", [None, "", "not json", "[]", '{"mode": "later"}', '{"mode": 3}'])
def test_an_unreadable_or_unknown_value_reads_as_blocked(raw: str | None) -> None:
    assert policy_from_setting(raw).mode is ExternalImagesMode.BLOCKED
    assert policy_from_setting(raw).csp_sources() == ()


def test_a_mode_of_a_later_version_reads_as_blocked_and_keeps_the_list() -> None:
    policy = policy_from_setting('{"mode": "later", "sites": ["https://images.example.com"]}')
    assert policy == ExternalImagesPolicy(ExternalImagesMode.BLOCKED, (parse_site("https://images.example.com"),))


def test_wildcards_get_a_warning_and_long_or_many_bad_entries_are_summed_up() -> None:
    assert any("*.example.com" in warning for warning in parse_sites("https://*.example.com").warnings)
    assert parse_sites("https://" + "a" * 400 + ".example.com").errors
    many = parse_sites(" ".join(f"bad{i}" for i in range(external_images.MAX_ERRORS_SHOWN + 5)))
    assert len(many.errors) == external_images.MAX_ERRORS_SHOWN + 1


def test_widening_is_turning_the_allowlist_on_or_adding_a_site() -> None:
    one, two = _allow("https://a.example.com"), _allow("https://a.example.com", "https://b.example.com")
    kept = ExternalImagesPolicy(ExternalImagesMode.BLOCKED, one.sites)
    assert external_images.widens(BLOCKED, one) and external_images.widens(one, two)
    assert external_images.widens(kept, one)
    assert not external_images.widens(two, one) and not external_images.widens(one, kept)
    # Adding to the list kept while blocked counts too: a later switch would turn it on unseen.
    assert external_images.widens(BLOCKED, kept)
    assert external_images.widens(kept, ExternalImagesPolicy(ExternalImagesMode.BLOCKED, two.sites))
    assert not external_images.widens(ExternalImagesPolicy(ExternalImagesMode.BLOCKED, two.sites), kept)


def test_a_hand_edited_value_cannot_widen_the_csp() -> None:
    raw = json.dumps(
        {"mode": "allowlist", "sites": ["*", "https://*.com", "https://ok.example.com", "x; script-src *"]}
    )
    assert policy_from_setting(raw).csp_sources() == ("https://ok.example.com",)


def test_a_worker_copy_is_read_again_after_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(external_images.time, "monotonic", lambda: clock[0])
    external_images.keep_policy(_allow("https://github.com"))
    assert external_images.fresh_cached_policy() is not None
    clock[0] += external_images.TTL_SECONDS + 1
    assert external_images.fresh_cached_policy() is None
    external_images.keep_policy(BLOCKED, external_images.RETRY_SECONDS)
    clock[0] += external_images.RETRY_SECONDS + 1
    assert external_images.fresh_cached_policy() is None
    external_images.keep_policy(BLOCKED)
    external_images.invalidate_policy()
    assert external_images.fresh_cached_policy() is None


# ---------------------------------------------------------------------------
# The CSP header
# ---------------------------------------------------------------------------


def test_the_csp_lists_exactly_the_allowed_sites() -> None:
    assert b" img-src 'self' data:; " in content_security_policy()
    header = content_security_policy(_allow("https://github.com", "https://*.example.com").csp_sources())
    assert b" img-src 'self' data: https://github.com https://*.example.com; " in header
    assert b"default-src 'self';" in header and b"frame-ancestors 'none'" in header


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_an_external_image_becomes_a_link_with_its_alt_text_and_host() -> None:
    html = str(render_wiki_markdown("![Login screen](https://images.example.com/shot.png)"))
    assert "<img" not in html
    assert 'href="https://images.example.com/shot.png"' in html
    assert 'target="_blank" rel="noopener noreferrer nofollow"' in html
    assert "Login screen" in html
    assert "External image from images.example.com, blocked by your administrator" in html


def test_raw_html_images_and_network_path_tricks_are_blocked_too() -> None:
    html = str(
        render_wiki_markdown('<img src="//images.example.com/a.png" alt="a"> <img src="/\\images.example.com/b.png">')
    )
    assert "<img" not in html
    assert html.count('data-testid="external-image-blocked"') == 2


def test_local_and_own_images_stay() -> None:
    markup = '<p><img alt="l" src="/attachments/1/download/"> <img src="https://tracker.example.org/a.png"></p>'
    assert apply_image_policy(markup, BLOCKED, OWN) == markup


def test_an_image_inside_a_link_becomes_text_without_a_second_link() -> None:
    html = str(render_wiki_markdown("[![badge](https://images.example.com/b.svg)](https://ci.example.com/)"))
    assert html.count("<a ") == 1 and 'href="https://ci.example.com/"' in html
    assert '<span class="sp-external-image" data-testid="external-image-blocked">' in html


def test_the_real_sanitizer_output_is_read_correctly() -> None:
    # nh3 escapes ">" inside attribute values; the pass relies on it, so pin it through the real pipeline.
    html = str(render_wiki_markdown('<img alt="a>b" title="x>y" src="https://images.example.com/a.png">'))
    assert "<img" not in html and 'data-testid="external-image-blocked"' in html


def test_the_placeholder_link_says_it_opens_a_new_tab() -> None:
    html = str(render_wiki_markdown("![a](https://images.example.com/a.png)"))
    assert '<span class="sp-visually-hidden"> (opens in a new tab)</span></a>' in html


def test_alt_text_stays_escaped() -> None:
    markup = '<p><img alt="&lt;script&gt;x&quot;" src="https://images.example.com/a.png"></p>'
    html = apply_image_policy(markup, BLOCKED, OWN)
    assert "<script>" not in html and "&lt;script&gt;x&quot;" in html


def test_a_non_http_image_gets_no_link() -> None:
    html = apply_image_policy('<img src="mailto:someone@example.com">', BLOCKED, OWN)
    assert "href" not in html and "External image, blocked by your administrator" in html


def test_an_allowed_image_renders_inline_and_others_stay_blocked() -> None:
    token = use_policy(_allow("https://images.example.com"))
    try:
        html = str(render_wiki_markdown("![a](https://images.example.com/a.png) ![b](https://other.example.net/b.png)"))
    finally:
        reset_policy(token)
    assert '<img alt="a" src="https://images.example.com/a.png">' in html
    assert 'href="https://other.example.net/b.png"' in html


def test_code_that_mentions_an_image_is_left_alone() -> None:
    html = str(render_wiki_markdown('`<img src="https://images.example.com/a.png">`'))
    assert "&lt;img" in html and "external-image-blocked" not in html
