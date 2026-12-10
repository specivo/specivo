"""The knowledge health rule registry, the settings object and the fingerprint, without a database."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from specivo.core.exceptions import AppError
from specivo.schemas.knowledge_health import KnowledgeHealthConfig
from specivo.services import knowledge_health as kh
from specivo.services.permission_service import Permission

pytestmark = pytest.mark.unit


async def _nothing(_ctx: kh.RuleContext) -> list[kh.Finding]:
    return []


async def _no_id(*_args: object) -> int | None:
    return None


async def _never(*_args: object) -> bool:
    return False


def _finding(**facts: object) -> kh.Finding:
    return kh.Finding(
        rule="stale_page",
        subject_type="wiki_page",
        subject_id=7,
        subject_ref="wiki:ACME/design",
        title="Design",
        reason="Changed",
        facts=dict(facts),
        detected_at=datetime(2026, 11, 20, tzinfo=UTC),
    )


def test_built_in_rules_in_report_order() -> None:
    assert [rule.name for rule in kh.all_rules()] == [
        "stale_page",
        "resolved_without_docs",
        "decision_without_issue",
        "orphan_page",
        "broken_link",
        "action_item_without_issue",
    ]
    assert kh.subject_type("wiki_page").dismiss_permission is Permission.MANAGE_WIKI
    assert kh.subject_type("action_item").dismiss_permission is Permission.MANAGE_MEETINGS
    assert kh.subject_type("action_item").column == "subject_action_item_id"
    assert kh.subject_type("issue").dismiss_permission is Permission.EDIT_ISSUES
    assert kh.subject_type("decision").dismiss_permission is Permission.MANAGE_DECISIONS
    with pytest.raises(AppError) as exc:
        kh.get_rule("nope")
    assert exc.value.code == "unknown_rule" and exc.value.status_code == 422
    assert [r.name for r in kh.select_rules(["broken_link", "stale_page"])] == ["stale_page", "broken_link"]


def test_another_module_registers_a_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    kh.all_rules()  # the built-in ones first
    registry = kh._Registry(dict(kh._registry.rules), dict(kh._registry.subject_types), loaded=True)
    monkeypatch.setattr(kh, "_registry", registry)

    rule = kh.Rule("my_rule", ("issue",), _nothing, applies=lambda access: access.issues)
    kh.register_rule(rule)
    assert kh.all_rules()[-1] is rule
    with pytest.raises(ValueError, match="registered already"):
        kh.register_rule(rule)
    with pytest.raises(ValueError, match="unknown subject types"):
        kh.register_rule(kh.Rule("other", ("spare_item",), _nothing, applies=lambda access: True))
    with pytest.raises(ValueError, match="not a subject column"):
        kh.register_subject_type(
            kh.SubjectType("spare_item", "subject_spare_item_id", Permission.MANAGE_MEETINGS, _no_id, _never)
        )
    with pytest.raises(ValueError, match="registered already"):
        kh.register_subject_type(
            kh.SubjectType("action_item", "subject_action_item_id", Permission.MANAGE_MEETINGS, _no_id, _never)
        )


def test_fingerprint_follows_the_facts_only() -> None:
    first = _finding(page_version_id=3, issues=[{"ref": "ACME-12", "changed_at": "2026-11-20T00:00:00+00:00"}])
    same = _finding(issues=[{"ref": "ACME-12", "changed_at": "2026-11-20T00:00:00+00:00"}], page_version_id=3)
    assert kh.fingerprint(first) == kh.fingerprint(same)
    assert len(kh.fingerprint(first)) == 64
    changed = _finding(page_version_id=4, issues=[{"ref": "ACME-12", "changed_at": "2026-11-20T00:00:00+00:00"}])
    assert kh.fingerprint(changed) != kh.fingerprint(first)


def test_settings_defaults_partial_and_unreadable_parts() -> None:
    assert KnowledgeHealthConfig.from_project_settings(None).model_dump() == {
        "stale_page": {"grace_days": 1},
        "resolved_without_docs": {"trackers": ["Feature"], "closed_within_days": 90},
        "decision_without_issue": {"older_than_days": 14},
        "action_item_without_issue": {"older_than_days": 3},
    }
    stored = {
        "knowledge_health": {
            "stale_page": {"grace_days": 2},
            "resolved_without_docs": {"trackers": "not a list"},
            "decision_without_issue": {"older_than_days": 5, "unknown": True},
        }
    }
    config = KnowledgeHealthConfig.from_project_settings(stored)
    assert config.stale_page.grace_days == 2
    assert config.resolved_without_docs.trackers == ["Feature"]
    assert config.decision_without_issue.older_than_days == 14
    cleaned = KnowledgeHealthConfig.model_validate(
        {"resolved_without_docs": {"trackers": [" Feature ", "feature", "Story"]}}
    )
    assert cleaned.resolved_without_docs.trackers == ["Feature", "Story"]
    with pytest.raises(ValueError, match="greater than or equal"):
        KnowledgeHealthConfig.model_validate({"stale_page": {"grace_days": -1}})


def test_a_rule_name_longer_than_its_column_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    kh.all_rules()
    registry = kh._Registry(dict(kh._registry.rules), dict(kh._registry.subject_types), loaded=True)
    monkeypatch.setattr(kh, "_registry", registry)
    with pytest.raises(ValueError, match="1 to 40 characters"):
        kh.register_rule(kh.Rule("r" * 41, ("issue",), _nothing, applies=lambda access: True))


def test_fingerprint_hashes_the_basis_when_the_facts_depend_on_the_reader() -> None:
    def seen(*refs: str) -> kh.Finding:
        found = _finding(page_version_id=3, issues=[{"ref": ref} for ref in refs])
        return kh.Finding(**{**{f: getattr(found, f) for f in found.__slots__}, "basis": {"page_version_id": 3}})

    assert kh.fingerprint(seen("ACME-12")) == kh.fingerprint(seen("ACME-12", "ACME-13"))
    assert kh.find_rule("nope") is None and kh.find_rule("stale_page") is kh.get_rule("stale_page")
