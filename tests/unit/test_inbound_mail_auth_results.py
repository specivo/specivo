"""The ``Authentication-Results`` reader: only the operator's own server is believed."""

from __future__ import annotations

from pathlib import Path

import pytest

from specivo.services.inbound_mail.auth_results import (
    RESULTS_MAX,
    UNTRUSTED,
    normalize_domain,
    read_auth_results,
)
from specivo.services.inbound_mail.parsing import parse_mail
from specivo.services.inbound_mail.settings import parse_mail_in_settings

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mail"
OURS = ("mx.example.com",)


def _read(*headers: str, from_addr: str = "Alex Doe <alex@example.com>", ids=OURS):
    # Raw bytes, so the email package cannot re-encode a hostile value before the reader sees it.
    lines = [f"Authentication-Results: {h}\r\n" for h in headers]
    raw = (f"From: {from_addr}\r\n" + "".join(lines) + "Subject: x\r\n\r\nBody.\r\n").encode()
    return read_auth_results(parse_mail(raw), ids)


class TestTrust:
    def test_with_no_ids_configured_nothing_is_trusted(self):
        assert _read("mx.example.com; dmarc=pass header.from=example.com", ids=()) == UNTRUSTED

    def test_no_ids_from_the_settings_reads_as_untrusted(self):
        settings = parse_mail_in_settings({})
        assert settings.authserv_ids == ()
        assert _read("mx.example.com; dmarc=pass", ids=settings.authserv_ids).trusted is False

    def test_a_foreign_authserv_id_is_ignored(self):
        mail = parse_mail((FIXTURES / "hostile_auth_results_foreign.eml").read_bytes())
        assert read_auth_results(mail, OURS) == UNTRUSTED

    def test_the_trusted_id_below_the_genuine_top_most_header_is_ignored(self):
        mail = parse_mail((FIXTURES / "hostile_auth_results_below.eml").read_bytes())
        result = read_auth_results(mail, OURS)
        assert result.trusted and result.dmarc == "fail" and not result.aligned_pass
        assert result.dkim == ()

    def test_a_top_most_header_without_results_hides_a_forged_pass_below(self):
        mail = parse_mail((FIXTURES / "hostile_auth_results_untrusted_only_below.eml").read_bytes())
        result = read_auth_results(mail, OURS)
        assert result.trusted and result.dmarc is None and not result.aligned_pass

    def test_a_foreign_header_above_ours_is_skipped_and_ours_is_read(self):
        result = _read("relay.example.net; dmarc=pass", "mx.example.com; dmarc=fail header.from=example.com")
        assert (result.authserv_id, result.dmarc) == ("mx.example.com", "fail")

    def test_the_id_matches_case_insensitively_and_with_a_version(self):
        result = _read("MX.Example.COM 1; dmarc=pass header.from=example.com", ids=("mx.example.com",))
        assert result.trusted and result.aligned_pass

    def test_a_lookalike_id_is_not_ours(self):
        assert not _read("mx.example.com.attacker.example.net; dmarc=pass").trusted
        assert not _read('"mx.example.com"x; dmarc=pass').trusted


class TestParsing:
    def test_results_domains_and_comments(self):
        result = _read(
            "mx.example.com; dkim=pass (2048-bit key) header.d=Example.COM header.s=sel; "
            'spf=pass (sender ok) smtp.mailfrom="alex@example.com"; dmarc=pass (p=quarantine) header.from=example.com'
        )
        assert result.dkim == (("pass", "example.com"),)
        assert result.spf == ("pass", "example.com")
        assert result.dmarc == "pass"
        assert result.to_json() == {
            "trusted": True,
            "authserv_id": "mx.example.com",
            "dmarc": "pass",
            "dkim": [["pass", "example.com"]],
            "spf": ["pass", "example.com"],
            "aligned_pass": True,
        }

    def test_a_semicolon_inside_a_comment_does_not_split(self):
        result = _read("mx.example.com; dkim=fail (reason; dmarc=pass) header.d=example.com")
        assert result.dmarc is None and result.dkim == (("fail", "example.com"),)

    @pytest.mark.parametrize(
        "value",
        [
            "mx.example.com; dmarc=pass (unclosed comment",
            "mx.example.com; dmarc=" + '"pass',
            "mx.example.com; " + "(" * 50 + "x" + ")" * 50 + " dmarc=pass",
            "; dmarc=pass",
            "",
            "mx.example.com extra words; dmarc=pass",
        ],
    )
    def test_an_unreadable_header_counts_as_absent(self, value):
        assert _read(value) == UNTRUSTED

    def test_unknown_result_values_are_dropped(self):
        result = _read("mx.example.com; dmarc=great header.from=example.com; dkim=pass header.d=example.com")
        assert result.dmarc is None and result.dkim == (("pass", "example.com"),)

    def test_any_dmarc_fail_wins_over_a_pass(self):
        result = _read("mx.example.com; dmarc=pass header.from=example.com; dmarc=fail header.from=example.com")
        assert result.dmarc == "fail" and not result.aligned_pass

    def test_the_number_of_results_is_bounded(self):
        many = "; ".join(f"dkim=fail header.d=d{i}.example.org" for i in range(RESULTS_MAX * 3))
        assert len(_read(f"mx.example.com; {many}").dkim) == RESULTS_MAX

    def test_none_results(self):
        result = _read("mx.example.com; none")
        assert result.trusted and (result.dmarc, result.dkim, result.spf, result.aligned_pass) == (
            None,
            (),
            None,
            False,
        )


class TestAlignedPass:
    @pytest.mark.parametrize(
        ("header", "aligned"),
        [
            # The three cases.
            ("dmarc=pass header.from=example.com", True),
            ("dmarc=pass", True),
            ("dkim=pass header.d=example.com", True),
            ("spf=pass smtp.mailfrom=alex@example.com", True),
            ("spf=pass smtp.mailfrom=example.com", True),
            # Unrelated domains never count.
            ("dmarc=pass header.from=example.org", False),
            ("dkim=pass header.d=example.org", False),
            ("dkim=pass header.d=notexample.com", False),
            ("dkim=pass header.d=com", False),
            ("spf=pass smtp.mailfrom=alex@example.org", False),
            # A subdomain of the From domain is not its parent.
            ("dkim=pass header.d=mail.example.com", False),
            ("spf=pass smtp.mailfrom=bounce@mail.example.com", False),
            # Results other than pass.
            ("dkim=fail header.d=example.com", False),
            ("spf=softfail smtp.mailfrom=example.com", False),
            ("dmarc=none", False),
            # DMARC failed: an aligned DKIM pass does not undo it.
            ("dmarc=fail; dkim=pass header.d=example.com", False),
        ],
    )
    def test_cases(self, header, aligned):
        assert _read(f"mx.example.com; {header}", from_addr="Alex <alex@example.com>").aligned_pass is aligned

    def test_dkim_for_a_parent_domain_aligns(self):
        result = _read("mx.example.com; dkim=pass header.d=example.com", from_addr="alex@eng.example.com")
        assert result.aligned_pass

    def test_no_single_from_address_never_aligns(self):
        result = _read("mx.example.com; dmarc=pass", from_addr="alex@example.com, mallory@example.net")
        assert result.trusted and not result.aligned_pass


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("alex@Example.COM", "example.com"),
        ("<alex@example.com>", "example.com"),
        ("example.com.", "example.com"),
        ("", None),
        ("exa mple.com", None),
        ("-bad.example.com", None),
        ("a" * 300 + ".com", None),
    ],
)
def test_normalize_domain(value, expected):
    assert normalize_domain(value) == expected
