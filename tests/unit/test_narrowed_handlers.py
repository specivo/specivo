"""Exception handlers narrowed from ``except Exception`` still take the errors they expect.

Each narrowed handler gets two checks: the error it was written for is still
handled the same way (a fallback value, a log line), and an error it was not
written for (a ``RuntimeError`` from the dependency) now reaches the caller.
"""

from __future__ import annotations

import logging
import subprocess
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from babel.core import UnknownLocaleError
from pydantic import ValidationError as PydanticValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

pytestmark = pytest.mark.unit

BOOM = RuntimeError("unexpected")
TOKEN_HASH = "f00dfeed-token-hash-7a1c"


def _raise(exc: BaseException) -> Any:
    def _fail(*_args: object, **_kwargs: object) -> Any:
        raise exc

    return _fail


# ---------------------------------------------------------------------------
# Locale fallbacks: an unknown locale falls back to English, nothing else does
# ---------------------------------------------------------------------------


class TestI18nLocaleFallbacks:
    def test_format_date_unknown_locale_uses_english(self) -> None:
        from specivo.core.i18n import format_date

        assert format_date(date(2026, 3, 28), "yMMMd", locale="zz") == format_date(date(2026, 3, 28), "yMMMd", "en")

    def test_format_date_unexpected_error_propagates(self) -> None:
        from specivo.core.i18n import format_date

        with patch("babel.dates.format_skeleton", _raise(BOOM)), pytest.raises(RuntimeError):
            format_date(date(2026, 3, 28), "yMMMd", locale="th")

    def test_format_duration_unknown_locale_uses_plain_number(self) -> None:
        from specivo.core.i18n import format_duration

        assert "12.5" in format_duration(45000, locale="zz")

    def test_format_duration_unexpected_error_propagates(self) -> None:
        from specivo.core.i18n import format_duration

        with patch("babel.numbers.format_decimal", _raise(BOOM)), pytest.raises(RuntimeError):
            format_duration(45000, locale="th")

    def test_format_datetime_unknown_locale_uses_english(self) -> None:
        from specivo.core.i18n import format_datetime

        value = datetime(2026, 3, 28, 9, 5, tzinfo=UTC)
        assert format_datetime(value, locale="zz") == format_datetime(value, locale="en")

    def test_format_datetime_unexpected_error_propagates(self) -> None:
        from specivo.core.i18n import format_datetime

        with patch("babel.dates.get_datetime_format", _raise(BOOM)), pytest.raises(RuntimeError):
            format_datetime(datetime(2026, 3, 28, 9, 5, tzinfo=UTC), locale="th")

    @pytest.mark.parametrize("error", [OSError("no catalog"), UnknownLocaleError("zz")])
    def test_gettext_without_catalog_passes_through(self, error: Exception) -> None:
        from specivo.core import i18n

        with patch.object(i18n, "_load_translations", _raise(error)):
            assert i18n.gettext("Save") == "Save"
            assert i18n.ngettext("issue", "issues", 2) == "issues"

    def test_gettext_unexpected_error_propagates(self) -> None:
        from specivo.core import i18n

        with patch.object(i18n, "_load_translations", _raise(BOOM)):
            with pytest.raises(RuntimeError):
                i18n.gettext("Save")
            with pytest.raises(RuntimeError):
                i18n.ngettext("issue", "issues", 2)


class TestMoneyLocaleFallbacks:
    def test_unknown_locale_falls_back(self) -> None:
        from specivo.core.money import _format_money, currency_display_name, currency_display_symbol

        assert currency_display_name("THB", "zz", fallback="Thai Baht") == "Thai Baht"
        assert currency_display_symbol("THB", "zz") == "THB"
        assert _format_money(Decimal("12.5"), "THB", 2, "zz") == _format_money(Decimal("12.5"), "THB", 2, "en")

    def test_unexpected_errors_propagate(self) -> None:
        from specivo.core import money

        with patch("babel.numbers.get_currency_name", _raise(BOOM)), pytest.raises(RuntimeError):
            money.currency_display_name("THB", "th")
        with patch("babel.numbers.get_currency_symbol", _raise(BOOM)), pytest.raises(RuntimeError):
            money.currency_display_symbol("THB", "th")
        with patch.object(money, "_currency_pattern", _raise(BOOM)), pytest.raises(RuntimeError):
            money._format_money(Decimal("12.5"), "THB", 2, "th")


class TestOtherLocaleFallbacks:
    def test_recurrence_macros(self) -> None:
        from specivo.services.recurrence import macros

        assert macros._values(date(2026, 3, 28), "zz") == macros._values(date(2026, 3, 28), "en")
        with patch.object(macros, "format_date", _raise(BOOM)), pytest.raises(RuntimeError):
            macros._values(date(2026, 3, 28), "th")

    def test_notification_list(self) -> None:
        from specivo.services import notification_render

        with patch.object(notification_render, "get_locale", return_value="zz"):
            assert notification_render._format_list(["Ann", "Bo"]) == "Ann, Bo"
        with patch.object(notification_render, "format_list", _raise(BOOM)), pytest.raises(RuntimeError):
            notification_render._format_list(["Ann", "Bo"])

    def test_meeting_day_name(self) -> None:
        from specivo.web import meeting_series_view

        with patch.object(meeting_series_view, "get_locale", return_value="zz"):
            assert meeting_series_view._day_name("MO") == "Monday"
        with patch.object(meeting_series_view, "get_day_names", _raise(BOOM)), pytest.raises(RuntimeError):
            meeting_series_view._day_name("MO")


# ---------------------------------------------------------------------------
# Time zones and settings
# ---------------------------------------------------------------------------


class TestRecurringTimezone:
    @pytest.mark.parametrize("zone", ["Nowhere/Zone", "", None])
    def test_unknown_zone_reads_as_utc(self, zone: str | None) -> None:
        from specivo.services.recurring_generation import RecurringGenerator

        pattern = SimpleNamespace(timezone=zone)
        when = datetime(2026, 3, 28, 23, 30, tzinfo=UTC)
        assert RecurringGenerator._occurrence_local_date(pattern, when) == date(2026, 3, 28)  # type: ignore[arg-type]

    def test_known_zone_is_used(self) -> None:
        from specivo.services.recurring_generation import RecurringGenerator

        pattern = SimpleNamespace(timezone="Asia/Bangkok")
        when = datetime(2026, 3, 28, 23, 30, tzinfo=UTC)
        assert RecurringGenerator._occurrence_local_date(pattern, when) == date(2026, 3, 29)  # type: ignore[arg-type]

    def test_unexpected_error_propagates(self) -> None:
        from specivo.services import recurring_generation

        with patch.object(recurring_generation, "ZoneInfo", _raise(BOOM)), pytest.raises(RuntimeError):
            recurring_generation.RecurringGenerator._occurrence_local_date(
                SimpleNamespace(timezone="Asia/Bangkok"),  # type: ignore[arg-type]
                datetime(2026, 3, 28, tzinfo=UTC),
            )


class TestInstanceOrigin:
    def test_unconfigured_settings_mean_no_origin(self) -> None:
        from pydantic_settings import SettingsError

        from specivo.services.entity_link_digest import instance_origin

        invalid = PydanticValidationError.from_exception_data("Settings", [])
        for error in (invalid, SettingsError("error parsing value for field APP_URL")):
            with patch("specivo.services.entity_link_digest.get_settings", _raise(error)):
                assert instance_origin() is None

    def test_unexpected_error_propagates(self) -> None:
        from specivo.services.entity_link_digest import instance_origin

        with patch("specivo.services.entity_link_digest.get_settings", _raise(BOOM)), pytest.raises(RuntimeError):
            instance_origin()


# ---------------------------------------------------------------------------
# Worker queue introspection
# ---------------------------------------------------------------------------


class _BrokenConsumer:
    @property
    def task_consumer(self) -> Any:
        raise BOOM


class TestQueueIntrospection:
    def test_unknown_consumer_shape_uses_the_default(self) -> None:
        from specivo.tasks.embeddings import _consumes_embedding_queue
        from specivo.tasks.media import _consumes_media_queue, _other_queues

        assert _consumes_embedding_queue(object()) is True
        assert _consumes_media_queue(object()) is False
        assert _other_queues(object()) == []
        not_iterable = SimpleNamespace(task_consumer=SimpleNamespace(queues=None))
        assert _consumes_media_queue(not_iterable) is False

    def test_unexpected_error_propagates(self) -> None:
        from specivo.tasks.embeddings import _consumes_embedding_queue
        from specivo.tasks.media import _consumes_media_queue, _other_queues

        for probe in (_consumes_embedding_queue, _consumes_media_queue, _other_queues):
            with pytest.raises(RuntimeError):
                probe(_BrokenConsumer())

    def test_media_report_survives_valkey_down(self, caplog: pytest.LogCaptureFixture) -> None:
        from specivo.tasks import media

        client = MagicMock()
        client.set.side_effect = RedisConnectionError("down")
        ctx = MagicMock()
        ctx.__enter__.return_value = client
        with patch.object(media, "valkey", return_value=ctx), caplog.at_level(logging.INFO, logger=media.__name__):
            media.leave_report()
        records = [r for r in caplog.records if "media tools report" in r.getMessage()]
        assert len(records) == 1
        assert "ConnectionError" in records[0].getMessage()

    def test_media_report_unexpected_error_propagates(self) -> None:
        from specivo.tasks import media

        client = MagicMock()
        client.set.side_effect = BOOM
        ctx = MagicMock()
        ctx.__enter__.return_value = client
        with patch.object(media, "valkey", return_value=ctx), pytest.raises(RuntimeError):
            media.leave_report()


# ---------------------------------------------------------------------------
# Redis caches
# ---------------------------------------------------------------------------


class TestRedisPersistenceCheck:
    async def test_redis_error_is_not_off(self) -> None:
        from specivo.mcp.session_store import check_redis_persistence

        redis = MagicMock(config_get=AsyncMock(side_effect=RedisConnectionError("down")))
        assert await check_redis_persistence(redis) is True

    async def test_unexpected_error_propagates(self) -> None:
        from specivo.mcp.session_store import check_redis_persistence

        redis = MagicMock(config_get=AsyncMock(side_effect=BOOM))
        with pytest.raises(RuntimeError):
            await check_redis_persistence(redis)


class TestCalendarFeedCache:
    feed = SimpleNamespace(id=7, token_hash=TOKEN_HASH, name="Work", options={})

    async def test_redis_down_builds_and_logs(self, caplog: pytest.LogCaptureFixture) -> None:
        from specivo.services import calendar_feed_delivery as delivery

        redis = MagicMock(
            get=AsyncMock(side_effect=RedisConnectionError("down")),
            set=AsyncMock(side_effect=RedisConnectionError("down")),
            delete=AsyncMock(side_effect=RedisConnectionError("down")),
        )
        with (
            patch.object(delivery, "_redis", AsyncMock(return_value=redis)),
            caplog.at_level(logging.WARNING, logger=delivery.__name__),
        ):
            assert await delivery._cached(self.feed, "0") is None  # type: ignore[arg-type]
            await delivery._store(self.feed, b"BEGIN:VCALENDAR", "0")  # type: ignore[arg-type]
            await delivery.drop_cache(self.feed)  # type: ignore[arg-type]
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(messages) == 2
        assert all("Calendar feed 7" in m and "ConnectionError" in m for m in messages)
        assert not any(TOKEN_HASH in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("call", ["_cached", "_store", "drop_cache"])
    async def test_unexpected_error_propagates(self, call: str) -> None:
        from specivo.services import calendar_feed_delivery as delivery

        redis = MagicMock(
            get=AsyncMock(side_effect=BOOM), set=AsyncMock(side_effect=BOOM), delete=AsyncMock(side_effect=BOOM)
        )
        extra: dict[str, tuple[Any, ...]] = {"_cached": ("0",), "_store": (b"x", "0")}
        args = (self.feed, *extra.get(call, ()))
        with patch.object(delivery, "_redis", AsyncMock(return_value=redis)), pytest.raises(RuntimeError):
            await getattr(delivery, call)(*args)


class TestConversationBlockedMonths:
    async def test_unreadable_reading_is_none(self, caplog: pytest.LogCaptureFixture) -> None:
        from specivo.services import conversation_partitions as cp

        for raw in ("not json", '{"at": "x"}'):
            redis = MagicMock(get=AsyncMock(return_value=raw))
            with patch.object(cp, "get_redis", AsyncMock(return_value=redis)):
                assert await cp.recorded_blocked() is None
        redis = MagicMock(get=AsyncMock(side_effect=RedisConnectionError("down")))
        with (
            patch.object(cp, "get_redis", AsyncMock(return_value=redis)),
            caplog.at_level(logging.WARNING, logger=cp.__name__),
        ):
            assert await cp.recorded_blocked() is None
        assert any("ConnectionError" in r.getMessage() for r in caplog.records)

    async def test_keep_survives_redis_down(self) -> None:
        from specivo.services import conversation_partitions as cp

        redis = MagicMock(set=AsyncMock(side_effect=RedisConnectionError("down")))
        with (
            patch.object(cp, "get_redis", AsyncMock(return_value=redis)),
            patch.object(cp.conversations, "blocked_partition_months", AsyncMock(return_value={})),
        ):
            assert await cp.record_blocked(MagicMock()) == {}

    async def test_unexpected_error_propagates(self) -> None:
        from specivo.services import conversation_partitions as cp

        redis = MagicMock(get=AsyncMock(side_effect=BOOM), set=AsyncMock(side_effect=BOOM))
        with patch.object(cp, "get_redis", AsyncMock(return_value=redis)):
            with pytest.raises(RuntimeError):
                await cp.recorded_blocked()
            with (
                patch.object(cp.conversations, "blocked_partition_months", AsyncMock(return_value={})),
                pytest.raises(RuntimeError),
            ):
                await cp.record_blocked(MagicMock())


class TestQueryEmbeddingCache:
    def _settings(self) -> SimpleNamespace:
        return SimpleNamespace(search_query_embedding_cache_seconds=60)

    async def test_redis_down_still_embeds(self) -> None:
        from specivo.services import query_embedding_cache as qec

        redis = MagicMock(get=AsyncMock(side_effect=RedisConnectionError("down")), set=AsyncMock())
        model = SimpleNamespace(id=1, name="m", dimensions=3)
        with (
            patch.object(qec, "get_settings", return_value=self._settings()),
            patch.object(qec, "get_redis", AsyncMock(return_value=redis)),
            patch.object(qec, "cache_key", return_value="k"),
            patch.object(qec.query_embedding_relay, "embed_query_text", AsyncMock(return_value=[0.1, 0.2, 0.3])),
        ):
            assert await qec.embed_query(MagicMock(), "hello", model) == [0.1, 0.2, 0.3]  # type: ignore[arg-type]

    async def test_unexpected_error_propagates(self) -> None:
        from specivo.services import query_embedding_cache as qec

        redis = MagicMock(get=AsyncMock(side_effect=BOOM))
        model = SimpleNamespace(id=1, name="m", dimensions=3)
        with (
            patch.object(qec, "get_settings", return_value=self._settings()),
            patch.object(qec, "get_redis", AsyncMock(return_value=redis)),
            patch.object(qec, "cache_key", return_value="k"),
            pytest.raises(RuntimeError),
        ):
            await qec.embed_query(MagicMock(), "hello", model)  # type: ignore[arg-type]


class _Rows:
    def __init__(self, rows: list[tuple[int]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[int]]:
        return self._rows


class TestWorkflowCache:
    async def test_redis_down_reads_the_database(self) -> None:
        from specivo.services import workflow_service as ws

        redis = MagicMock(
            get=AsyncMock(side_effect=RedisConnectionError("down")),
            set=AsyncMock(side_effect=RedisConnectionError("down")),
        )
        session = MagicMock(execute=AsyncMock(return_value=_Rows([(2,), (3,)])))
        with patch.object(ws, "get_redis", AsyncMock(return_value=redis)):
            assert await ws.WorkflowService()._get_allowed_for_role(session, 1, 1, 1) == [2, 3]

    async def test_unreadable_cache_reads_the_database(self) -> None:
        from specivo.services import workflow_service as ws

        redis = MagicMock(get=AsyncMock(return_value="not json"), set=AsyncMock())
        session = MagicMock(execute=AsyncMock(return_value=_Rows([(4,)])))
        with patch.object(ws, "get_redis", AsyncMock(return_value=redis)):
            assert await ws.WorkflowService()._get_allowed_for_role(session, 1, 1, 1) == [4]

    async def test_invalidate_logs_when_redis_down(self, caplog: pytest.LogCaptureFixture) -> None:
        from specivo.services import workflow_service as ws

        with (
            patch.object(ws, "get_redis", AsyncMock(side_effect=RedisConnectionError("down"))),
            caplog.at_level(logging.WARNING, logger=ws.__name__),
        ):
            await ws.WorkflowService().invalidate_cache(5)
        records = [r for r in caplog.records if "not invalidated" in r.getMessage()]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert "ConnectionError" in records[0].getMessage()

    async def test_unexpected_error_propagates(self) -> None:
        from specivo.services import workflow_service as ws

        session = MagicMock(execute=AsyncMock(return_value=_Rows([])))
        with patch.object(ws, "get_redis", AsyncMock(side_effect=BOOM)):
            with pytest.raises(RuntimeError):
                await ws.WorkflowService()._get_allowed_for_role(session, 1, 1, 1)
            with pytest.raises(RuntimeError):
                await ws.WorkflowService().invalidate_cache(5)


class TestAiUsageChartCache:
    def _db(self) -> MagicMock:
        result = MagicMock()
        result.one.return_value = (1, "2026-03-28")
        return MagicMock(execute=AsyncMock(return_value=result))

    async def test_redis_down_builds_the_payload(self) -> None:
        from specivo.web.pages.ai_usage import charts

        redis = MagicMock(get=AsyncMock(side_effect=RedisConnectionError("down")), set=AsyncMock())
        build = AsyncMock(return_value={"series": []})
        with (
            patch.object(charts, "get_settings", return_value=SimpleNamespace(ai_usage_chart_cache_seconds=60)),
            patch.object(charts, "get_redis", AsyncMock(return_value=redis)),
        ):
            view = await charts.cached_chart_payload(self._db(), "p", {}, MagicMock(), build)
        assert view == {"series": []}
        redis.set.assert_not_awaited()

    async def test_store_failure_still_answers(self) -> None:
        from specivo.web.pages.ai_usage import charts

        redis = MagicMock(get=AsyncMock(return_value=None), set=AsyncMock(side_effect=RedisConnectionError("down")))
        with (
            patch.object(charts, "get_settings", return_value=SimpleNamespace(ai_usage_chart_cache_seconds=60)),
            patch.object(charts, "get_redis", AsyncMock(return_value=redis)),
        ):
            view = await charts.cached_chart_payload(self._db(), "p", {}, MagicMock(), AsyncMock(return_value={"a": 1}))
        assert view == {"a": 1}

    async def test_unexpected_error_propagates(self) -> None:
        from specivo.web.pages.ai_usage import charts

        redis = MagicMock(get=AsyncMock(side_effect=BOOM))
        with (
            patch.object(charts, "get_settings", return_value=SimpleNamespace(ai_usage_chart_cache_seconds=60)),
            patch.object(charts, "get_redis", AsyncMock(return_value=redis)),
            pytest.raises(RuntimeError),
        ):
            await charts.cached_chart_payload(self._db(), "p", {}, MagicMock(), AsyncMock(return_value={}))


# ---------------------------------------------------------------------------
# Git commit lookup
# ---------------------------------------------------------------------------


class TestGitCommit:
    @pytest.mark.parametrize("error", [FileNotFoundError("git"), subprocess.TimeoutExpired("git", 2)])
    def test_no_git_falls_back_to_env(self, error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
        from specivo.web import deps

        monkeypatch.setenv("GIT_COMMIT", "abc1234")
        with patch.object(deps.subprocess, "run", _raise(error)):
            assert deps._resolve_git_commit() == "abc1234"

    def test_unexpected_error_propagates(self) -> None:
        from specivo.web import deps

        with patch.object(deps.subprocess, "run", _raise(BOOM)), pytest.raises(RuntimeError):
            deps._resolve_git_commit()


# ---------------------------------------------------------------------------
# Bulk issue updates: a refusal is recorded per issue, anything else fails the request
# ---------------------------------------------------------------------------


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _bulk_session() -> MagicMock:
    result = MagicMock()
    result.all.return_value = []
    return MagicMock(
        execute=AsyncMock(return_value=result), begin_nested=MagicMock(return_value=_Nested()), expire=MagicMock()
    )


class TestBulkService:
    issue = SimpleNamespace(id=1, display_key="ACME-1", project_id=3, lock_version=0)

    async def _run(self, operation: str, error: Exception) -> Any:
        from specivo.services import bulk_service

        service = bulk_service.BulkService()
        target = "update" if operation == "update" else "delete"
        with (
            patch.object(service, "_load_visible", AsyncMock(return_value=self.issue)),
            patch.object(bulk_service, "check_permission", AsyncMock(return_value=True)),
            patch.object(service._issue_service, target, AsyncMock(side_effect=error)),
        ):
            if operation == "update":
                return await service.bulk_update(_bulk_session(), [1], {"subject": "Renamed"}, MagicMock())
            return await service.bulk_delete(_bulk_session(), [1], MagicMock())

    @pytest.mark.parametrize("operation", ["update", "delete"])
    async def test_a_refusal_is_recorded(self, operation: str) -> None:
        from specivo.core.exceptions import ValidationError

        result = await self._run(operation, ValidationError("Not allowed in this workflow"))
        assert result.succeeded == []
        assert [(f.key, f.error["code"]) for f in result.failed] == [("ACME-1", "validation_error")]

    async def test_invalid_fields_are_recorded(self) -> None:
        from specivo.services import bulk_service

        service = bulk_service.BulkService()
        with (
            patch.object(service, "_load_visible", AsyncMock(return_value=self.issue)),
            patch.object(bulk_service, "check_permission", AsyncMock(return_value=True)),
        ):
            result = await service.bulk_update(_bulk_session(), [1], {"done_ratio": "not a number"}, MagicMock())
        assert [f.error["code"] for f in result.failed] == ["validation_error"]

    @pytest.mark.parametrize("operation", ["update", "delete"])
    async def test_an_unexpected_error_fails_the_request(self, operation: str) -> None:
        with pytest.raises(RuntimeError):
            await self._run(operation, BOOM)


# ---------------------------------------------------------------------------
# MCP recurring patterns: a failed next-occurrence hint is logged, the list answers
# ---------------------------------------------------------------------------


class TestRecurringNextHint:
    async def test_a_failed_hint_is_logged_and_the_list_answers(self, caplog: pytest.LogCaptureFixture) -> None:
        from specivo.mcp.tools import recurring

        pattern = SimpleNamespace(
            id=11,
            name="Weekly report",
            enabled=True,
            freq="weekly",
            rrule_interval=1,
            anchor_mode="fixed",
            creation_lead_time_days=7,
        )
        svc = MagicMock(
            list_for_project=AsyncMock(return_value=[pattern]),
            upcoming_occurrences=AsyncMock(side_effect=RuntimeError(f"bad rule {TOKEN_HASH}")),
        )
        with (
            patch.object(recurring, "_get_project", AsyncMock(return_value=SimpleNamespace(id=3, key="ACME"))),
            patch.object(recurring, "_require_permission", AsyncMock()),
            patch.object(recurring, "_log_tool", AsyncMock()),
            patch.object(recurring, "_recurring_pattern_svc", svc),
            caplog.at_level(logging.WARNING, logger=recurring.__name__),
        ):
            text = await recurring._list_recurring_patterns(MagicMock(), MagicMock(), "ACME")
        assert "[11] Weekly report" in text
        records = [r for r in caplog.records if "recurring pattern 11" in r.getMessage()]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert "RuntimeError" in records[0].getMessage()
        assert not any(TOKEN_HASH in r.getMessage() for r in caplog.records)
