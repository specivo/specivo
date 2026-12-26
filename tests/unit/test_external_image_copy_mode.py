"""The copy mode of the external images policy: the mode itself, keys, and the rendered images."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from specivo.services import external_images as ei
from specivo.services.external_image_keys import copy_key, copy_src, is_key, key_matches
from specivo.services.markdown_external_images import apply_image_policy

pytestmark = pytest.mark.unit

OWN = "https://specivo.example.com"
SITE = ei.parse_site("https://images.example.com")
COPY = ei.ExternalImagesPolicy(ei.ExternalImagesMode.COPY, (SITE,))
COPY_NO_SITES = ei.ExternalImagesPolicy(ei.ExternalImagesMode.COPY, ())
ALLOW = ei.ExternalImagesPolicy(ei.ExternalImagesMode.ALLOWLIST, (SITE,))


def test_copy_mode_still_loads_the_listed_sites_directly() -> None:
    assert COPY.csp_sources() == ("https://images.example.com",)
    assert COPY.allows("https://images.example.com/a.png")
    assert not COPY.allows("https://other.example.net/a.png")


@pytest.mark.parametrize("old", [ei.BLOCKED, ALLOW])
def test_turning_copying_on_widens(old: ei.ExternalImagesPolicy) -> None:
    assert ei.widens(old, COPY if old is ALLOW else COPY_NO_SITES)


def test_leaving_copy_mode_does_not_widen() -> None:
    assert not ei.widens(COPY, ALLOW)
    assert not ei.widens(COPY_NO_SITES, ei.BLOCKED)
    assert not ei.widens(COPY, COPY_NO_SITES)


def test_copy_mode_is_read_from_the_setting_and_from_input() -> None:
    assert ei.policy_from_setting(COPY.to_json()) == COPY
    policy, parsed = ei.policy_from_input("copy", "")
    assert policy == COPY_NO_SITES and not parsed.errors


def test_the_key_is_an_hmac_of_the_url() -> None:
    url = "https://other.example.net/a.png"
    key = copy_key(url)
    assert is_key(key) and key_matches(key, url)
    assert not key_matches(key, url + "?")
    assert key != copy_key("https://other.example.net/b.png")
    assert not is_key("../" + key[3:]) and not is_key(key.upper())


def test_an_image_from_another_site_loads_from_the_copy() -> None:
    url = "https://other.example.net/pic.png?size=2&x=1"
    markup = f'<p><img src="{url.replace("&", "&amp;")}" alt="A chart" title="t" onerror="x"></p>'
    out = apply_image_policy(markup, COPY, OWN)
    assert 'src="https://other.example.net' not in out
    src = out.split('src="')[1].split('"')[0].replace("&amp;", "&")
    parts = urlsplit(src)
    key = parts.path.removeprefix("/external-images/").rstrip("/")
    assert key_matches(key, url)
    assert parse_qs(parts.query)["u"] == [url]
    assert 'alt="A chart"' in out and 'title="t"' in out
    assert "onerror" not in out
    assert 'data-external-copy-note="External image from other.example.net, not copied"' in out


def test_listed_sites_and_own_images_are_left_alone_in_copy_mode() -> None:
    markup = '<img src="https://images.example.com/a.png"><img src="/attachments/1/a.png">'
    assert apply_image_policy(markup, COPY, OWN) == markup


def test_a_non_http_source_is_not_copied() -> None:
    out = apply_image_policy('<img src="ftp://other.example.net/a.png" alt="x">', COPY, OWN)
    assert "external-images/" not in out
    assert 'data-testid="external-image-blocked"' in out


def test_copy_src_carries_the_instance_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.services import external_image_keys

    monkeypatch.setattr(external_image_keys, "prefixed", lambda p: "/hidden" + p)
    assert copy_src("https://other.example.net/a.png").startswith("/hidden/external-images/")


def test_the_copy_task_has_no_rate_limit_that_would_hold_worker_slots() -> None:
    """A task-level rate limit keeps tasks in the shared worker; the beat dispatcher meters copies instead."""
    from specivo.tasks import celery_app
    from specivo.tasks.external_images import copy_external_image

    assert copy_external_image.rate_limit is None
    schedule = celery_app.conf.beat_schedule["dispatch-external-image-copies"]
    assert schedule["task"] == "specivo.tasks.external_images.dispatch_external_image_copies"
    assert schedule["schedule"] == 60


def test_a_retry_after_is_honoured_up_to_an_hour() -> None:
    from specivo.services.external_image_copies import _retry_seconds

    assert _retry_seconds(1, 600) == 600
    assert _retry_seconds(1, 86_400 * 30) == 3600


def test_admission_stays_below_the_drain_rate() -> None:
    from specivo.core.config import get_settings
    from specivo.web.pages import external_image_copies as route

    batch = get_settings().external_image_copy_batch
    assert route.NEW_URLS_PER_MINUTE < batch
    assert route.all_new_urls_per_minute() <= batch
