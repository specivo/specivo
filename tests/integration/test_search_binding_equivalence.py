"""The combined search visibility agrees with the separate principal checks."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, text

from specivo.models.project import EnabledModule
from specivo.services import acting_principal, issue_ownership, search_person_binding
from specivo.services.search_service import SearchService
from tests.integration.decision_world import _issue, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


def _legacy_prefix(user, body):
    """The two independent visibility CTEs used in the original search."""
    original = f"WITH user_visibility AS ({body})"
    if search_person_binding.bound_person_id(user) is None:
        return original
    person_body = body.replace(":current_user_id", ":person_user_id").replace(
        ":viewer_is_anonymous", ":person_is_anonymous"
    )
    return f"{original}, person_visibility AS ({person_body})"


def _legacy_clause(*, table, own, project, issue=True):
    allowed = (
        f"((v.visibility_level >= 2 AND (i.is_private = false OR {own})) OR (v.visibility_level = 1 AND {own}))"
        if issue
        else "v.can_view_wiki"
    )
    return f"EXISTS (SELECT 1 FROM {table} v WHERE v.project_id = {project} AND {allowed})"


async def _matched(db, user, monkeypatch, *, wiki):
    service = SearchService()
    params = await service._visibility_params(db, user)
    new_prefix = service._visibility_cte_sql(user)
    gate = service._wiki_visibility_cte_clause(user) if wiki else service._issue_visibility_cte_clause(user)
    columns = "w.project_id" if wiki else "i.id"
    table = "wikis w" if wiki else "issues i"
    new = f"{new_prefix} SELECT {columns} FROM {table} WHERE true {gate}"
    if user.is_admin:
        return set((await db.scalars(text(new), params)).all())

    project = "w.project_id" if wiki else "i.project_id"
    old = _legacy_clause(table="user_visibility", own=issue_ownership.own_sql("i"), project=project, issue=not wiki)
    if search_person_binding.bound_person_id(user) is not None:
        owner = (
            "(i.author_id = :person_user_id OR i.assigned_to_id = :person_user_id"
            " OR i.on_behalf_of_id = :person_user_id)"
        )
        old += " AND " + _legacy_clause(table="person_visibility", own=owner, project=project, issue=not wiki)
        old += " AND EXISTS (SELECT 1 FROM users WHERE id = :person_user_id AND status = 'active')"
    module = ":gate_wiki_project_ids" if wiki else ":gate_issue_tracking_project_ids"
    with monkeypatch.context() as patch:
        patch.setattr(search_person_binding, "visibility_cte", _legacy_prefix)
        old_prefix = service._visibility_cte_sql(user)
    expected = f"{old_prefix} SELECT {columns} FROM {table} WHERE {old} AND {project} = ANY({module})"
    actual_ids = set((await db.scalars(text(new), params)).all())
    assert actual_ids == set((await db.scalars(text(expected), params)).all())
    return actual_ids


@pytest.mark.parametrize("module_off", [False, True])
async def test_search_visibility_matches_separate_clauses(db_session, monkeypatch, module_off):
    w = await build_world(db_session, "SBV")
    person = w.user("reader")
    agent = w.user("agent_for_reader")
    existing = w.issues["open"]
    ids = (existing.tracker_id, existing.status_id, existing.priority_id)
    private = await _issue(
        db_session, w.project, 10, person, ids, is_private=True, assigned_to_id=agent.id, subject="Private shared work"
    )
    if module_off:
        await db_session.execute(delete(EnabledModule).where(EnabledModule.project_id == w.project.id))
    await db_session.commit()

    for user in (person, agent, w.user("admin")):
        person_id = person.id if user == agent else None
        with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=user.id, on_behalf_of_id=person_id)):
            issues = await _matched(db_session, user, monkeypatch, wiki=False)
            wikis = await _matched(db_session, user, monkeypatch, wiki=True)
            assert (private.id in issues) is not module_off
            assert (w.project.id in wikis) is (user.is_admin and not module_off)
