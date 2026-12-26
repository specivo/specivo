"""Inbound mail core, the parts without a database.

Enums against the migration, the ``mail_in.*`` settings accessor, the
``Message-ID`` dedupe key, the header reader, the handler value types and
registry, raw file storage, the retry back-off and the plugin hook in both
bootstraps (web app and worker).
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import stat
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from specivo.core.config import Settings, get_settings
from specivo.models.inbound_mail import (
    CODE_RE,
    InboundReason,
    InboundStatus,
    MailClassification,
    MailSourceKind,
)
from specivo.services.inbound_mail import registry, storage
from specivo.services.inbound_mail.attachments import select_attachments
from specivo.services.inbound_mail.bounded_parser import (
    HEADER_BYTES_MAX,
    HEADER_VALUE_MAX,
    LINES_MAX,
    PARTS_DEPTH_MAX,
    PARTS_MAX,
)
from specivo.services.inbound_mail.charsets import mail_codec, strip_surrogates
from specivo.services.inbound_mail.parsing import (
    HEADER_BLOCK_MAX,
    RECIPIENTS_MAX,
    UnparseableMailError,
    clean_text,
    header_block,
    header_prefix,
    message_id_hash,
    normalize_message_id,
    parse_mail,
    read_headers,
)
from specivo.services.inbound_mail.pipeline import BACKOFF_SECONDS, backoff
from specivo.services.inbound_mail.registry import Claim, HandlerError, Notice, Outcome
from specivo.services.inbound_mail.reply_text import extract_reply
from specivo.services.inbound_mail.settings import (
    MAIL_IN_SETTING_KEYS,
    MailInSettings,
    parse_mail_in_settings,
)
from specivo.testing.inbound_mail import build_message, registered_handlers

pytestmark = pytest.mark.unit

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0206_inbound_mail.py"


def _migration():
    spec = importlib.util.spec_from_file_location("migration_0206", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def clean_registry():
    saved = registry.snapshot()
    registry.restore(({}, {}))
    try:
        yield
    finally:
        registry.restore(saved)


class _Handler:
    def __init__(self, key: str, priority: int = 10) -> None:
        self.key = key
        self.priority = priority

    def claim(self, mail, message):
        return None

    async def process(self, session, mail, message, claim):
        return Outcome(status="processed")


class _OtherHandler(_Handler):
    pass


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class TestEnums:
    def test_the_migration_writes_out_every_value(self):
        migration = _migration()
        assert set(migration._KINDS) == {k.value for k in MailSourceKind}
        assert set(migration._STATUSES) == {s.value for s in InboundStatus}
        assert set(migration._CLASSES) == {c.value for c in MailClassification}
        assert migration._CODE == CODE_RE.pattern

    def test_every_core_reason_is_a_valid_code(self):
        assert all(CODE_RE.match(r.value) for r in InboundReason)

    def test_every_non_normal_class_has_a_reason_of_its_name(self):
        for cls in MailClassification:
            if cls is not MailClassification.NORMAL:
                assert InboundReason(cls.value).value == cls.value


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class TestSettingsAccessor:
    def test_everything_is_off_by_default(self):
        parsed = parse_mail_in_settings({})
        assert parsed == MailInSettings()
        assert parsed.enabled is False and parsed.reply_enabled is False
        assert parsed.from_match == "required" and parsed.auth_results == "when_present"
        assert parsed.reply_token_ttl_days == 90 and parsed.authserv_ids == ()

    def test_values_are_parsed(self):
        parsed = parse_mail_in_settings(
            {
                "mail_in.enabled": "true",
                "mail_in.reply_enabled": "On",
                "mail_in.reply_address_template": "tracker+{token}@example.com",
                "mail_in.reply_project_default": "on",
                "mail_in.reply_token_ttl_days": "0",
                "mail_in.from_match": "warn",
                "mail_in.auth_results": "required",
                "mail_in.authserv_ids": " mx1.example.com, MX2.example.com ,mx1.example.com",
                "mail_in.rejection_notices": "off",
                "mail_in.reply_key_generation": "3",
                "mail_in.reply_key_previous_until": "2026-12-31T00:00:00+07:00",
            }
        )
        assert parsed.enabled and parsed.reply_enabled
        assert parsed.reply_address_template == "tracker+{token}@example.com"
        assert parsed.reply_project_default == "on"
        assert parsed.reply_token_ttl_days == 0
        assert parsed.from_match == "warn" and parsed.auth_results == "required"
        assert parsed.authserv_ids == ("mx1.example.com", "mx2.example.com")
        assert parsed.rejection_notices == "off"
        assert parsed.reply_key_generation == 3
        assert parsed.reply_key_previous_until == datetime(2026, 12, 30, 17, tzinfo=UTC)

    @pytest.mark.parametrize(
        ("key", "value", "field"),
        [
            ("mail_in.enabled", "maybe", "enabled"),
            ("mail_in.from_match", "sometimes", "from_match"),
            ("mail_in.auth_results", "", "auth_results"),
            ("mail_in.reply_token_ttl_days", "-1", "reply_token_ttl_days"),
            ("mail_in.reply_token_ttl_days", "ninety", "reply_token_ttl_days"),
            ("mail_in.reply_key_generation", "0", "reply_key_generation"),
            ("mail_in.reply_address_template", "a b@example.com", "reply_address_template"),
            ("mail_in.reply_key_previous_until", "2026-12-31T00:00:00", "reply_key_previous_until"),
            ("mail_in.reply_key_previous_until", "soon", "reply_key_previous_until"),
        ],
    )
    def test_an_invalid_value_falls_back_to_its_default(self, key, value, field, caplog):
        parsed = parse_mail_in_settings({key: value})
        assert getattr(parsed, field) == getattr(MailInSettings(), field)
        if value:
            assert key in caplog.text

    def test_the_invalid_value_itself_is_not_logged(self, caplog):
        parse_mail_in_settings({"mail_in.reply_address_template": "private inbox@example.com"})
        assert "mail_in.reply_address_template" in caplog.text
        assert "private inbox" not in caplog.text

    def test_an_invalid_authserv_list_trusts_nothing(self):
        assert parse_mail_in_settings({"mail_in.authserv_ids": "mx1.example.com, bad id"}).authserv_ids == ()

    def test_unknown_keys_are_ignored(self):
        assert parse_mail_in_settings({"brand_name": "ACME", "mail_in.other": "x"}) == MailInSettings()

    def test_every_key_has_the_prefix(self):
        assert all(key.startswith("mail_in.") for key in MAIL_IN_SETTING_KEYS)


class TestEnvironmentSettings:
    def test_defaults(self):
        settings = get_settings()
        assert settings.mail_in_storage_dir == "data/mail_in"
        assert settings.mail_in_max_message_mb == 25
        assert settings.mail_in_raw_retention_days == 30
        assert settings.mail_in_log_retention_days == 400

    def test_the_log_must_outlive_the_raw_files(self):
        with pytest.raises(ValidationError, match="MAIL_IN_LOG_RETENTION_DAYS"):
            Settings(
                **{**get_settings().model_dump(), "mail_in_raw_retention_days": 60, "mail_in_log_retention_days": 45}
            )

    def test_the_storage_quota_must_hold_the_largest_message(self):
        with pytest.raises(ValidationError, match="MAIL_IN_STORAGE_QUOTA_MB"):
            Settings(**{**get_settings().model_dump(), "mail_in_max_message_mb": 50, "mail_in_storage_quota_mb": 40})
        equal = Settings(**{**get_settings().model_dump(), "mail_in_storage_quota_mb": 25})
        assert equal.mail_in_storage_quota_mb == 25


# ---------------------------------------------------------------------------
# Message-ID and headers
# ---------------------------------------------------------------------------


class TestMessageId:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("<abc@Mail.Example.COM>", "abc@mail.example.com"),
            ("  <abc@\r\n mail.example.com>  ", "abc@mail.example.com"),
            ("abc@mail.example.com", "abc@mail.example.com"),
            ("<ABC@mail.example.com>", "ABC@mail.example.com"),
            ("<first@example.com> <second@example.com>", "first@example.com"),
            ("<no-domain>", "no-domain"),
            ("<>", None),
            ("   ", None),
            (None, None),
        ],
    )
    def test_normalization(self, value, expected):
        assert normalize_message_id(value) == expected

    def test_two_copies_of_one_message_share_the_key(self):
        a = message_id_hash("<abc@Mail.Example.com>", b"copy one")
        b = message_id_hash("abc@mail.example.com", b"copy two, other headers")
        assert a == b and len(a) == 64

    def test_the_local_part_is_case_sensitive(self):
        assert message_id_hash("<abc@example.com>", b"") != message_id_hash("<ABC@example.com>", b"")

    def test_without_message_id_the_bytes_are_the_key(self):
        assert message_id_hash(None, b"one") == message_id_hash("<>", b"one")
        assert message_id_hash(None, b"one") != message_id_hash(None, b"two")

    def test_a_raw_body_cannot_collide_with_a_message_id(self):
        assert message_id_hash(None, b"x@example.com") != message_id_hash("x@example.com", b"")


class TestHeaders:
    def test_the_header_block_ends_at_the_first_blank_line(self):
        raw = b"Subject: hi\r\nFrom: a@example.com\r\n\r\nBody\r\n\r\nMore"
        assert header_block(raw) == b"Subject: hi\r\nFrom: a@example.com"

    def test_the_header_block_is_bounded(self):
        raw = b"X-Long: " + b"a" * (HEADER_BLOCK_MAX * 2)
        assert len(header_block(raw)) == HEADER_BLOCK_MAX

    @pytest.mark.parametrize(
        ("raw", "kept"),
        [
            (b"Subject: hi\r\n\r\nBody", b"Subject: hi\r\n\r\n"),
            (b"Subject: hi\n\nBody", b"Subject: hi\n\n"),
            # Cut off inside the blank line, or never reaching one: no terminator, so no notice.
            (b"Subject: hi\r\n\r", b"Subject: hi\r\n\r"),
            (b"Subject: hi\r\nFrom: a@example.com", b"Subject: hi\r\nFrom: a@example.com"),
        ],
    )
    def test_the_header_prefix_keeps_the_blank_line_only_of_a_complete_block(self, raw, kept):
        assert header_prefix(raw) == kept

    def test_the_header_prefix_is_bounded(self):
        raw = b"X-Long: " + b"a" * (HEADER_BLOCK_MAX * 2) + b"\r\n\r\nBody"
        assert header_prefix(raw) == header_block(raw)

    def test_log_fields_are_read_and_cleaned(self):
        raw = build_message(
            message_id="<m1@Mail.Example.com>",
            from_addr="Alex Doe <alex@example.com>",
            subject="Re: [ACME-1] Login\tpage",
        )
        headers = read_headers(raw)
        assert headers.message_id == "m1@mail.example.com"
        assert headers.from_address == "alex@example.com"
        assert headers.from_name == "Alex Doe"
        assert headers.subject == "Re: [ACME-1] Login page"

    def test_garbage_reads_as_empty_without_raising(self):
        for raw in (b"", b"\x00\xff\xfe", b"\r\n\r\nbody only", b"From: <<<@@@>>>\r\nSubject: =?bogus?Q?x?=\r\n\r\n"):
            headers = read_headers(raw)
            assert headers.message_id is None or isinstance(headers.message_id, str)

    def test_parse_mail_reads_the_threading_headers(self):
        raw = build_message(
            headers=[("In-Reply-To", "<n1@Example.com>"), ("References", "<a@example.com> <n1@Example.com>")],
            to="One <one@example.com>, two@example.com",
        )
        mail = parse_mail(raw)
        assert mail.in_reply_to == "n1@example.com"
        assert mail.references == ("a@example.com", "n1@example.com")
        assert mail.to == ("one@example.com", "two@example.com")
        assert mail.message is not None

    def test_parse_mail_refuses_what_is_not_a_message(self):
        with pytest.raises(UnparseableMailError):
            parse_mail(b"")


# ---------------------------------------------------------------------------
# Handler values and the registry
# ---------------------------------------------------------------------------


class TestValues:
    def test_a_rejection_needs_a_reason(self):
        with pytest.raises(HandlerError):
            Outcome(status="rejected")
        assert Outcome(status="rejected", reason="token_invalid").reason == "token_invalid"

    @pytest.mark.parametrize("reason", ["Token", "has-dash", "x" * 41, "", "1abc"])
    def test_codes_are_checked(self, reason):
        with pytest.raises(HandlerError):
            Outcome(status="processed", reason=reason)
        with pytest.raises(HandlerError):
            Outcome(status="processed", trust_level=reason)

    def test_an_unknown_status_is_refused(self):
        with pytest.raises(HandlerError):
            Outcome(status="ignored")  # type: ignore[arg-type]

    def test_a_notice_names_a_template_code(self):
        assert Notice(to_user_id=1, template="reply_refused").to_user_id == 1
        with pytest.raises(HandlerError):
            Notice(to_user_id=1, template="Reply refused")

    def test_a_claim_carries_the_handlers_data(self):
        assert Claim({"token": "t"}).data == {"token": "t"}


@pytest.mark.usefixtures("clean_registry")
class TestRegistry:
    def test_handlers_are_asked_by_priority_then_key(self):
        registry.register_handler(_Handler("zeta", 10))
        registry.register_handler(_Handler("alpha", 20))
        registry.register_handler(_Handler("beta", 10))
        assert [h.key for h in registry.handlers()] == ["beta", "zeta", "alpha"]

    def test_registering_the_same_class_again_is_a_no_op(self):
        registry.register_handler(_Handler("reply"))
        registry.register_handler(_Handler("reply"))
        assert [h.key for h in registry.handlers()] == ["reply"]

    def test_a_taken_key_is_an_error(self):
        registry.register_handler(_Handler("reply"))
        with pytest.raises(HandlerError, match="Duplicate"):
            registry.register_handler(_OtherHandler("reply"))

    @pytest.mark.parametrize("bad", [object(), _Handler("Bad Key"), _Handler("ok", priority="1")])  # type: ignore[arg-type]
    def test_something_that_is_not_a_handler_is_refused(self, bad):
        with pytest.raises(HandlerError):
            registry.register_handler(bad)

    def test_plugin_handlers_are_replaced_not_added(self):
        registry.install_plugin_handlers([("one", [_Handler("first")])])
        registry.install_plugin_handlers([("two", [_Handler("second")])])
        assert [h.key for h in registry.handlers()] == ["second"]
        registry.install_plugin_handlers([])
        assert registry.handlers() == []

    def test_a_plugin_cannot_take_a_core_key(self):
        registry.register_handler(_Handler("reply"))
        with pytest.raises(HandlerError, match="duplicate"):
            registry.install_plugin_handlers([("rogue", [_Handler("reply")])])
        assert [h.key for h in registry.handlers()] == ["reply"]

    def test_two_plugins_cannot_share_a_key(self):
        with pytest.raises(HandlerError):
            registry.install_plugin_handlers([("one", [_Handler("dup")]), ("two", [_Handler("dup")])])
        assert registry.handlers() == []

    def test_registered_handlers_restores_the_registry(self):
        with registered_handlers(_Handler("temp")):
            assert registry.get_handler("temp") is not None
        assert registry.get_handler("temp") is None


@pytest.mark.usefixtures("clean_registry")
class TestPluginHook:
    def test_the_base_plugin_supplies_no_handlers(self):
        from specivo.core.plugin import BasePluginConfig

        class Bare(BasePluginConfig):
            name = "bare"

        assert Bare().get_inbound_mail_handlers() == []

    def test_the_bootstrap_installs_a_plugin_handler_and_drops_it_again(self):
        from specivo.core.plugin_manager import bootstrap

        bootstrap(
            get_settings().model_copy(update={"installed_plugins": ["tests.fixtures.inbound_mail_plugin.Plugin"]})
        )
        handler = registry.get_handler("plugin_echo")
        assert handler is not None and handler.priority == 90
        bootstrap(get_settings().model_copy(update={"installed_plugins": []}))
        assert registry.get_handler("plugin_echo") is None

    def test_the_celery_worker_bootstraps_plugin_handlers(self, monkeypatch):
        from specivo.tasks import _bootstrap_worker

        monkeypatch.setattr(get_settings(), "installed_plugins", ["tests.fixtures.inbound_mail_plugin.Plugin"])
        _bootstrap_worker()
        assert registry.get_handler("plugin_echo") is not None

    def test_the_web_app_bootstraps_plugin_handlers(self, monkeypatch):
        from specivo.main import create_app

        monkeypatch.setattr(get_settings(), "installed_plugins", ["tests.fixtures.inbound_mail_plugin.Plugin"])
        create_app()
        assert registry.get_handler("plugin_echo") is not None


# ---------------------------------------------------------------------------
# Storage and back-off
# ---------------------------------------------------------------------------


class TestStorage:
    def test_a_file_is_written_private_and_read_back(self, mail_in_storage):
        digest = "a" * 64
        name, created = storage.write_raw(b"raw bytes", digest)
        assert (name, created) == (f"{digest}.eml", True)
        assert stat.S_IMODE(os.stat(mail_in_storage / name).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(mail_in_storage).st_mode) == 0o700
        assert storage.read_raw(name, limit=100) == b"raw bytes"
        assert storage.write_raw(b"raw bytes", digest) == (name, False)
        assert not [p for p in mail_in_storage.iterdir() if p.name.endswith(".part")]
        assert storage.delete_raw(name) is True
        assert storage.delete_raw(name) is False

    def test_a_read_over_the_limit_is_refused(self, mail_in_storage):
        name, _ = storage.write_raw(b"x" * 20, "b" * 64)
        with pytest.raises(storage.RawFileError):
            storage.read_raw(name, limit=10)

    @pytest.mark.parametrize("name", ["../etc/passwd", "a" * 64, "A" * 64 + ".eml", "x.eml", f"{'a' * 64}.eml/.."])
    def test_only_names_it_writes_are_touched(self, mail_in_storage, name):
        with pytest.raises(storage.RawFileError):
            storage.read_raw(name, limit=10)
        with pytest.raises(storage.RawFileError):
            storage.delete_raw(name)

    def test_a_symlink_is_not_followed(self, mail_in_storage, tmp_path):
        mail_in_storage.mkdir(parents=True)
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"secret")
        name = f"{'c' * 64}.eml"
        (mail_in_storage / name).symlink_to(outside)
        with pytest.raises(OSError):
            storage.read_raw(name, limit=100)
        assert storage.delete_raw(name) is False
        assert outside.read_bytes() == b"secret"


def test_backoff_grows_and_stops_growing():
    assert backoff(1) == timedelta(seconds=BACKOFF_SECONDS[0])
    assert backoff(2) == timedelta(seconds=BACKOFF_SECONDS[1])
    assert backoff(99) == timedelta(seconds=BACKOFF_SECONDS[-1])


class TestHostileHeaders:
    """Header values come from anyone who can send mail: control characters and sheer size are cut early."""

    @pytest.mark.parametrize("value", ["<a\x00b@example.com>", "<ab@exa\x01mple.com>", "<ab\x7f@example.com>"])
    def test_control_characters_do_not_survive_into_the_message_id(self, value):
        normalized = normalize_message_id(value)
        assert normalized is not None and not any(ord(c) < 32 or ord(c) == 127 for c in normalized)

    @pytest.mark.parametrize("value", ["<\x00>", "\x00\x01", "<\x00 \x1f>"])
    def test_a_message_id_of_control_characters_only_is_none(self, value):
        assert normalize_message_id(value) is None

    def test_in_reply_to_and_references_lose_control_characters(self):
        raw = build_message(
            headers=[
                ("In-Reply-To", "<p\x00arent@example.com>"),
                ("References", "<o\x00ne@example.com> <two@example.com>"),
            ]
        )
        mail = parse_mail(raw)
        assert mail.in_reply_to == "parent@example.com"
        assert mail.references == ("one@example.com", "two@example.com")

    def test_too_much_header_text_is_unparseable(self):
        raw = build_message(headers=[(f"X-Filler-{i}", "y" * 900) for i in range(HEADER_BYTES_MAX // 900 + 2)])
        with pytest.raises(UnparseableMailError, match="header text too large"):
            parse_mail(raw)
        # Intake still gets the log fields from the part it reads.
        assert read_headers(raw).subject == "Re: [ACME-1] Login page"

    def test_an_overlong_header_is_skipped_by_intake_and_refused_by_the_parser(self):
        long_to = ", ".join(f"user{i}@example.com" for i in range(HEADER_VALUE_MAX // 10))
        raw = build_message(to=long_to)
        assert read_headers(raw).from_address == "alex@example.com"
        with pytest.raises(UnparseableMailError, match="header too long"):
            parse_mail(raw)

    def test_only_the_first_addresses_are_parsed(self):
        many = ", ".join(f"user{i}@example.com" for i in range(RECIPIENTS_MAX * 3))
        mail = parse_mail(build_message(to=many))
        assert mail.to == tuple(f"user{i}@example.com" for i in range(RECIPIENTS_MAX))

    def test_display_names_and_subjects_are_decoded(self):
        mail = parse_mail(build_message(from_addr="Somchai Wongsakul <somchai@example.com>", subject="สวัสดี ครับ"))
        assert (mail.from_name, mail.from_address, mail.subject) == (
            "Somchai Wongsakul",
            "somchai@example.com",
            "สวัสดี ครับ",
        )


def _no_surrogates(*values):
    for value in values:
        assert value is None or not any(0xD800 <= ord(c) <= 0xDFFF for c in value), ascii(value)
        if value is not None:
            value.encode("utf-8")


_RAW_8BIT = (
    b"From: J\xe9r\xf4me \xff <jerome@example.com>\r\n"
    b"To: tracker@example.com\r\n"
    b"Subject: caf\xe9 \xff report\r\n"
    b"Message-ID: <x\xe9y@example.com>\r\n"
    b"In-Reply-To: <p\xe9@example.com>\r\n"
    b"\r\n"
    b"Body.\r\n"
)


class TestEightBitAndCharsets:
    """Raw 8-bit header bytes and hostile charsets never produce text PostgreSQL cannot store."""

    def test_raw_8bit_headers_give_storable_text(self):
        headers = read_headers(_RAW_8BIT)
        _no_surrogates(headers.subject, headers.from_address, headers.from_name, headers.message_id)
        mail = parse_mail(_RAW_8BIT)
        _no_surrogates(mail.subject, mail.from_name, mail.message_id, mail.in_reply_to)

    def test_raw_utf8_headers_are_read_as_utf8(self):
        raw = "Subject: Café à Lumen Bay\r\nFrom: Zoë Park <zoe@example.com>\r\n\r\nBody.\r\n".encode()
        headers = read_headers(raw)
        assert (headers.subject, headers.from_name) == ("Café à Lumen Bay", "Zoë Park")

    @pytest.mark.parametrize("charset", ["unicode_escape", "raw_unicode_escape", "idna", "punycode", "rot13"])
    def test_a_non_mail_charset_is_not_decoded(self, charset):
        word = f"=?{charset}?q?\\ud800?="
        raw = f"Subject: {word}\r\nFrom: {word} <a@example.com>\r\n\r\nBody.\r\n".encode()
        headers = read_headers(raw)
        _no_surrogates(headers.subject, headers.from_name)
        assert headers.subject == word and headers.from_name == word

    def test_real_mail_charsets_still_decode(self):
        raw = b"Subject: =?iso-8859-1?q?caf=E9?= =?utf-8?b?4Liq4Lin4Lix4Liq4LiU4Li1?=\r\n\r\nBody.\r\n"
        assert read_headers(raw).subject == "caféสวัสดี"

    def test_the_charset_helper(self):
        assert mail_codec("UTF8") == "utf-8" and mail_codec("tis-620") is not None
        assert mail_codec("unicode_escape") is None and mail_codec("no-such-charset") is None
        assert strip_surrogates("a\ud800b\udcffc") == "a�b�c"


def _nested(depth: int) -> bytes:
    head = b"From: a@example.com\r\nSubject: nested\r\n"
    body = b"leaf\r\n"
    for level in range(depth):
        boundary = f"b{level}".encode()
        body = (
            b"Content-Type: multipart/mixed; boundary="
            + boundary
            + b"\r\n\r\n--"
            + boundary
            + b"\r\n"
            + (b"Content-Type: text/plain\r\n\r\n" + body if level == 0 else body)
            + b"\r\n--"
            + boundary
            + b"--\r\n"
        )
    return head + body


class TestStructureLimits:
    """The work of one parse is bounded before the parser runs."""

    def test_a_modest_multipart_parses(self):
        assert parse_mail(_nested(3)).subject == "nested"

    def test_too_deep_nesting_is_unparseable(self):
        assert parse_mail(_nested(PARTS_DEPTH_MAX - 2)).subject == "nested"
        with pytest.raises(UnparseableMailError, match="nested too deep"):
            parse_mail(_nested(PARTS_DEPTH_MAX + 2))

    def test_a_message_just_under_the_part_limit_parses(self):
        parts = b"".join(b"--b\r\nContent-Type: text/plain\r\n\r\nx\r\n" for _ in range(PARTS_MAX - 1))
        raw = b"From: a@example.com\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n" + parts + b"--b--\r\n"
        assert len(list(parse_mail(raw).message.walk())) == PARTS_MAX

    def test_the_part_limit_stops_the_parser_while_it_runs(self):
        raw = b"From: a@example.com\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
        raw += b"--b\r\n\r\n" * (PARTS_MAX * 20) + b"--b--\r\n"
        with pytest.raises(UnparseableMailError, match="too many parts"):
            parse_mail(raw)

    @pytest.mark.parametrize(
        "declaration",
        [b'boundary="b"', b"boundary*=''b", b"boundary*0=b", b"boundary*0*=''b"],
        ids=["plain", "rfc2231", "rfc2231_section", "rfc2231_section_encoded"],
    )
    def test_any_boundary_form_is_held_to_the_part_limit(self, declaration):
        raw = b"From: a@example.com\r\nContent-Type: multipart/mixed; " + declaration + b"\r\n\r\n"
        raw += b"--b\r\nContent-Type: text/plain\r\n\r\nx\r\n" * (PARTS_MAX + 1) + b"--b--\r\n"
        with pytest.raises(UnparseableMailError, match="too many parts"):
            parse_mail(raw)

    def test_an_oversized_header_in_a_nested_part_is_unparseable(self):
        raw = (
            b"From: a@example.com\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n--b\r\n"
            b"Content-Type: text/plain\r\nX-Long: " + b"y" * (HEADER_VALUE_MAX + 1) + b"\r\n\r\nx\r\n--b--\r\n"
        )
        with pytest.raises(UnparseableMailError, match="header too long"):
            parse_mail(raw)

    def test_bare_cr_line_ends_count_as_lines(self):
        raw = b"From: a@example.com\r\n\r\n" + b"x\r" * (LINES_MAX + 1)
        with pytest.raises(UnparseableMailError, match="too many lines"):
            parse_mail(raw)

    def test_the_private_parser_hooks_still_exist(self):
        """``bounded_parser`` relies on these; a Python upgrade that drops them must fail here."""
        from email.feedparser import FeedParser

        assert callable(FeedParser._new_message)
        assert hasattr(FeedParser(), "_msgstack")

    def test_too_many_lines_are_unparseable(self):
        raw = b"From: a@example.com\r\n\r\n" + b"\n" * (LINES_MAX + 1)
        with pytest.raises(UnparseableMailError, match="too many lines"):
            parse_mail(raw)


class TestReviewHardening:
    """Fixes from the branch reviews: stored text, outcome details, column widths, storage and the parse guard."""

    @pytest.mark.parametrize("char", ["‮", " ", " ", "\x85", "⁦", "‏"])
    def test_bidi_and_separator_characters_do_not_reach_stored_text(self, char):
        assert clean_text(f"Invoice{char}gpj.exe", 100) == "Invoice gpj.exe"

    def test_thai_and_joiners_survive(self):
        assert clean_text("สวัสดี‍ครับ", 100) == "สวัสดี‍ครับ"

    @pytest.mark.parametrize(
        "details",
        [{"notice": {"to_user_id": 1}}, {"when": datetime(2026, 1, 1, tzinfo=UTC)}, {"text": "x" * (9 * 1024)}],
        ids=["reserved_key", "not_json", "too_large"],
    )
    def test_bad_outcome_details_are_refused(self, details):
        with pytest.raises(HandlerError):
            Outcome(status="processed", details=details)

    def test_code_columns_hold_the_longest_valid_code(self):
        from specivo.models.inbound_mail import InboundMessage

        longest = "a" * 40
        assert CODE_RE.match(longest)
        for column in ("reason", "handler", "trust_level"):
            assert InboundMessage.__table__.c[column].type.length >= len(longest), column

    def test_an_existing_loose_directory_is_tightened(self, mail_in_storage):
        mail_in_storage.mkdir(mode=0o755)
        os.chmod(mail_in_storage, 0o755)
        storage.write_raw(b"raw bytes", "c" * 64)
        assert stat.S_IMODE(os.stat(mail_in_storage).st_mode) == 0o700

    def test_an_oversized_file_and_a_foreign_name_are_told_apart(self, mail_in_storage):
        name, _created = storage.write_raw(b"0123456789", "d" * 64)
        with pytest.raises(storage.RawFileTooLargeError):
            storage.read_raw(name, limit=5)
        with pytest.raises(storage.RawFileError) as foreign:
            storage.read_raw("../etc/passwd", limit=5)
        assert not isinstance(foreign.value, storage.RawFileTooLargeError)


class TestParseGuard:
    """The trial parse runs in a child process that a deadline or a cancellation really ends."""

    async def test_a_parse_past_the_deadline_is_unparseable_and_its_child_is_killed(self, monkeypatch, tmp_path):
        from specivo.services.inbound_mail import parse_guard

        pid_file = tmp_path / "pid"
        script = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
        monkeypatch.setattr(parse_guard, "CHILD_COMMAND", (sys.executable, "-c", script))
        with pytest.raises(UnparseableMailError, match="deadline"):
            await parse_guard.parse_with_deadline(build_message(), seconds=1.0)
        _assert_gone(int(pid_file.read_text()))

    async def test_cancelling_the_attempt_kills_the_child(self, monkeypatch, tmp_path):
        from specivo.services.inbound_mail import parse_guard

        pid_file = tmp_path / "pid"
        script = f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
        monkeypatch.setattr(parse_guard, "CHILD_COMMAND", (sys.executable, "-c", script))
        task = asyncio.create_task(parse_guard.parse_with_deadline(build_message(), seconds=20.0))
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        _assert_gone(int(pid_file.read_text()))

    async def test_the_child_verdict_names_the_limit(self):
        from specivo.services.inbound_mail import parse_guard

        raw = b"From: a@example.com\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
        raw += b"--b\r\n\r\n" * (PARTS_MAX * 2) + b"--b--\r\n"
        with pytest.raises(UnparseableMailError, match="too many parts"):
            await parse_guard.parse_with_deadline(raw)
        assert (await parse_guard.parse_with_deadline(build_message())).subject == "Re: [ACME-1] Login page"


def _slow_disposition_mail(parts: int) -> bytes:
    """Parts whose Content-Disposition is near the header cap and full of parameters: slow to read lazily."""
    value = ";\r\n ".join(["attachment", *(f"p{i}*={i % 3}" for i in range((HEADER_VALUE_MAX - 200) // 13))])
    body = "".join(
        f"--b\r\nContent-Type: text/plain\r\nContent-Disposition: {value}\r\n\r\nx\r\n" for _ in range(parts)
    )
    head = "From: a@example.com\r\nTo: b@example.com\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n"
    return (head + body + "--b--\r\n").encode()


def _mixed_mail() -> bytes:
    """A related body with an inline image, a plain body, a base64 file and an attached message."""
    return (
        b"From: a@example.com\r\nTo: b@example.com\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="m"\r\n\r\n'
        b'--m\r\nContent-Type: multipart/related; boundary="r"; start="<body@example.com>"\r\n\r\n'
        b"--r\r\nContent-Type: text/html; charset=utf-8\r\nContent-ID: <body@example.com>\r\n\r\n<p>Done.</p>\r\n"
        b"--r\r\nContent-Type: image/png\r\nContent-ID: <logo@example.com>\r\nContent-Disposition: inline\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\niVBORw0KGgo=\r\n--r--\r\n"
        b"--m\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nThe checklist is done.\r\n"
        b"--m\r\nContent-Type: text/plain; name=notes.txt\r\nContent-Disposition: attachment; filename=notes.txt\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\nTm90ZXMu\r\n"
        b"--m\r\nContent-Type: message/rfc822\r\n\r\nFrom: c@example.com\r\nSubject: old\r\n\r\nOld.\r\n"
        b"--m--\r\n"
    )


class TestChildReadsPartHeaders:
    """The lazy header reads of the reply walkers happen in the child first, under its deadline."""

    def test_the_child_reads_every_header_the_walkers_read(self, monkeypatch):
        """Record which (part, header) pairs each side reads: the walkers' must be a subset of the child's."""
        from email.message import Message

        from specivo.services.inbound_mail import bounded_parser

        reads: set[tuple[int, str]] = set()
        original = Message.get

        def recording_get(self, name, failobj=None):
            reads.add((id(self), name.lower()))
            return original(self, name, failobj)

        monkeypatch.setattr(Message, "get", recording_get)
        mail = parse_mail(_mixed_mail()).message
        assert mail is not None
        reads.clear()
        bounded_parser.read_part_headers(mail)
        in_child = set(reads)
        reads.clear()
        extract_reply(mail)
        kept, _skipped = select_attachments(mail, max_file_size=1024 * 1024)
        assert kept
        for file in kept:
            with file.open() as handle:
                handle.read()
        assert reads and reads <= in_child, sorted(name for _part, name in reads - in_child)

    @pytest.mark.parametrize(
        "disposition",
        [b"attachment; filename*=utf-16''%00", b"attachment; filename=x " + b"(" * 1200 + b")" * 1200],
        ids=["bad_charset", "deep_comments"],
    )
    def test_an_unreadable_disposition_fails_neither_the_child_nor_the_walkers(self, disposition):
        """The child skips what the walkers skip, so both agree the message is readable."""
        from specivo.services.inbound_mail import bounded_parser
        from specivo.services.inbound_mail.mime_parts import disposition as part_disposition
        from specivo.services.inbound_mail.mime_parts import filename as part_filename

        raw = b"From: a@example.com\r\nContent-Disposition: " + disposition + b"\r\n\r\nx\r\n"
        bounded_parser.read_part_headers(bounded_parser.parse_bounded(raw))
        mail = parse_mail(raw).message
        assert mail is not None
        assert part_disposition(mail) == "attachment" and part_filename(mail)
        extract_reply(mail)
        select_attachments(mail, max_file_size=1024)

    def test_the_walkers_cost_about_what_the_child_measured(self):
        """A ratio, not a wall-clock bound: what passes the child's deadline cannot cost the worker much more."""
        from specivo.services.inbound_mail import bounded_parser

        raw = _slow_disposition_mail(6)
        child = bounded_parser.parse_bounded(raw)
        start = time.monotonic()
        bounded_parser.read_part_headers(child)
        in_child = time.monotonic() - start
        mail = parse_mail(raw).message
        assert mail is not None
        start = time.monotonic()
        extract_reply(mail)
        select_attachments(mail, max_file_size=1024)
        in_worker = time.monotonic() - start
        assert in_worker < 4 * max(in_child, 0.01), f"child {in_child:.3f}s, worker {in_worker:.3f}s"


def _assert_gone(pid: int) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
