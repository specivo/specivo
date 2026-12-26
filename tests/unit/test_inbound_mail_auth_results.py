"""The ``Authentication-Results`` reader: only the operator's own server is believed."""

from __future__ import annotations

from pathlib import Path

import pytest

from specivo.services.inbound_mail.auth_results import (
    RESULTS_MAX,
    UNREADABLE_RESULTS,
    UNTRUSTED,
    normalize_domain,
    read_auth_results,
    same_address,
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
            "unreadable": False,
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
            "mx.example.com extra words; dmarc=pass",
        ],
    )
    def test_an_unreadable_trusted_header_trusts_nothing_and_says_so(self, value):
        assert _read(value) == UNREADABLE_RESULTS

    @pytest.mark.parametrize("value", ["; dmarc=pass", ""])
    def test_a_header_without_an_id_counts_as_absent(self, value):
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
            ("dmarc=pass header.from=EXAMPLE.com.", True),
            # DMARC aligns only for the server's own header.from.
            ("dmarc=pass", False),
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
        result = _read(
            "mx.example.com; dmarc=pass header.from=example.com", from_addr="alex@example.com, mallory@example.net"
        )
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


class TestHardening:
    """Parser differentials and fail-open paths found in review."""

    def test_a_quoted_local_part_cannot_smuggle_a_domain(self):
        result = _read('mx.example.com; spf=pass smtp.mailfrom="x@example.com y"@evil.test')
        assert result.spf == ("pass", "evil.test") and not result.aligned_pass

    def test_a_quoted_value_cannot_inject_a_property(self):
        result = _read('mx.example.com; dkim=pass header.i="a header.d=example.com b"@evil.test')
        assert result.dkim == (("pass", None),) and not result.aligned_pass

    @pytest.mark.parametrize("value", ['"x@example.com', 'x"@example.com', 'a"b"@example.com"', '"unclosed'])
    def test_stray_quotes_are_no_domain(self, value):
        assert normalize_domain(value) is None

    def test_a_quoted_local_part_keeps_its_real_domain(self):
        assert normalize_domain('"a@b c"@Example.org') == "example.org"

    def test_an_unparseable_trusted_header_hides_a_forged_pass_below(self):
        result = _read("mx.example.com extra words; dmarc=fail", "mx.example.com; dmarc=pass header.from=example.com")
        assert result == UNREADABLE_RESULTS

    def test_a_header_whose_id_cannot_be_read_stops_the_search(self):
        result = _read("(unclosed; dmarc=fail", "mx.example.com; dmarc=pass header.from=example.com")
        assert result == UNREADABLE_RESULTS

    @pytest.mark.parametrize("header_from", ["", " header.from=", " header.from=bad..example"])
    def test_dmarc_pass_without_a_readable_header_from_is_not_aligned(self, header_from):
        result = _read(f"mx.example.com; dmarc=pass{header_from}")
        assert result.dmarc == "pass" and not result.aligned_pass

    def test_idn_domains_compare_as_a_labels(self):
        result = _read("mx.example.com; dmarc=pass header.from=xn--bcher-kva.example", from_addr="alex@bücher.example")
        assert result.aligned_pass
        assert normalize_domain("alex@Bücher.example", idn=True) == "xn--bcher-kva.example"
        # Values in the header itself must already be A-labels.
        assert normalize_domain("alex@Bücher.example") is None

    def test_a_dmarc_or_spf_failure_after_many_results_is_still_read(self):
        many = "; ".join(f"dkim=fail header.d=d{i}.example.org" for i in range(RESULTS_MAX + 5))
        result = _read(f"mx.example.com; {many}; dkim=pass header.d=example.com; dmarc=fail; spf=fail")
        assert result.dmarc == "fail" and not result.aligned_pass
        assert result.spf is not None and result.spf[0] == "fail"
        assert len(result.dkim) == RESULTS_MAX

    @pytest.mark.parametrize("value", ['a"b@evil.test', "a(b@evil.test"])
    def test_sender_text_that_breaks_the_genuine_header_never_promotes_a_forgery(self, value):
        genuine = f"mx.example.com; spf=fail smtp.mailfrom={value}; dmarc=fail header.from=example.com"
        assert _read(genuine, "mx.example.com; dmarc=pass header.from=example.com") == UNREADABLE_RESULTS

    def test_a_deeply_commented_genuine_header_never_promotes_a_forgery(self):
        genuine = "mx.example.com; spf=fail (helo=" + "(" * 9 + "x" + ")" * 9 + "); dmarc=fail"
        assert _read(genuine, "mx.example.com; dmarc=pass header.from=example.com") == UNREADABLE_RESULTS

    def test_a_unicode_lookalike_id_is_not_ours(self):
        # U+212A KELVIN SIGN lower-cases to an ASCII "k".
        assert not _read("mx.\u212aey.net; dmarc=pass header.from=example.com", ids=("mx.key.net",)).trusted

    def test_a_unicode_lookalike_method_is_not_read(self):
        result = _read("mx.example.com; d\u212aim=pass header.d=example.com")
        assert result.trusted and result.dkim == ()


class TestSecondHardening:
    """Truncation, Unicode white space and IDNA differentials found in the second review."""

    def test_an_over_long_header_d_is_never_cut_down_to_the_from_domain(self):
        domain = ".".join(["a" * 63] * 4)  # 255 characters: VALUE_MAX
        result = _read(f"mx.example.com; dkim=pass header.d={domain}.evil.test", from_addr=f"alex@{domain}")
        assert not result.aligned_pass
        assert result.dkim == (("pass", None),)

    def test_an_over_long_header_from_is_never_cut_down_to_the_from_domain(self):
        domain = ".".join(["a" * 63] * 4)  # 255 characters: VALUE_MAX
        result = _read(f"mx.example.com; dmarc=pass header.from={domain}.evil.test", from_addr=f"alex@{domain}")
        assert result.dmarc == "pass" and not result.aligned_pass

    @pytest.mark.parametrize("space", [" ", " ", "　", " ", "\x0b", "\x1c"])
    def test_non_ascii_white_space_in_the_id_is_unreadable(self, space):
        result = _read(f"mx.example.com{space}forged; dmarc=pass header.from=example.com")
        assert result == UNTRUSTED

    @pytest.mark.parametrize("space", [" ", " ", "　"])
    def test_non_ascii_white_space_cannot_inject_a_property(self, space):
        genuine = f"mx.example.com; dkim=pass header.i=x{space}header.d=example.com@evil.test"
        assert not _read(genuine).aligned_pass

    @pytest.mark.parametrize("space", [" ", " "])
    def test_non_ascii_white_space_cannot_hide_a_dmarc_fail(self, space):
        genuine = f"mx.example.com; dmarc=fail{space}header.from=example.com; dkim=pass header.d=example.com"
        assert not _read(genuine).aligned_pass

    def test_the_header_view_never_turns_non_ascii_white_space_into_a_word_break(self):
        raw = "From: a@example.com\r\nAuthentication-Results: mx.example.com x; dmarc=pass\r\n\r\nb".encode()
        value = parse_mail(raw).headers.first("Authentication-Results")
        assert value is not None and "mx.example.com x" not in value

    def test_idna2008_keeps_sharp_s_apart_from_ss(self):
        result = _read("mx.example.com; dkim=pass header.d=strasse.de", from_addr="victim@straße.de")
        assert not result.aligned_pass
        assert normalize_domain("victim@straße.de", idn=True) == "xn--strae-oqa.de"

    @pytest.mark.parametrize("domain", ["exa‍mple.com", "-bad.example", "xn--.example"])
    def test_an_invalid_unicode_domain_is_none(self, domain):
        assert normalize_domain(f"a@{domain}", idn=True) is None


class TestSameAddress:
    """The reply From check: no Unicode case folding, domains as A-labels."""

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("sam@shared.example", "sam@shared.example"),
            ("Sam@Shared.Example", "sam@shared.example"),
            ("alex@bücher.example", "alex@xn--bcher-kva.example"),
            ("alex@Bücher.example.", "ALEX@xn--bcher-kva.example"),
            ('"a@b"@example.com', '"a@b"@EXAMPLE.com'),
            ("jörg@example.com", "jörg@example.com"),
            ("<sam@shared.example>", "sam@shared.example"),
            # UTS 46 maps the domain as DNS does: the same domain, so the same mailbox.
            ("sam@\u017fhared.example", "sam@shared.example"),
        ],
    )
    def test_the_same_mailbox(self, left, right):
        assert same_address(left, right) and same_address(right, left)

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("\u017fam@shared.example", "sam@shared.example"),  # long s folds to s
            ("\u212aim@shared.example", "kim@shared.example"),  # Kelvin sign folds to k
            ("stra\u00dfe@shared.example", "strasse@shared.example"),  # sharp s folds to ss
            ("J\u00d6RG@example.com", "j\u00f6rg@example.com"),  # non-ASCII local parts compare exactly
            ("sam+tag@shared.example", "sam@shared.example"),
            ("sam@shared.example.org", "sam@shared.example"),
            ("sam@sh\u0430red.example", "sam@shared.example"),  # Cyrillic a
            ("sam", "sam"),
            ("@shared.example", "@shared.example"),
            ('"sam@shared.example', "sam@shared.example"),
            ("", "sam@shared.example"),
            (None, "sam@shared.example"),
        ],
    )
    def test_different_or_unreadable_mailboxes(self, left, right):
        assert not same_address(left, right) and not same_address(right, left)
