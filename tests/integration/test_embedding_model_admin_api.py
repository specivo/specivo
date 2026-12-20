"""The admin API of the embedding model lifecycle: administrators only, every change audited with its principal.

- A project manager (a member with every project permission) and a plain
  member get 403 on every route; so does an administrator agent working for
  a person who is not an administrator (``on_behalf_of_not_permitted``).
- An administrator's personal key, an agent working for an administrator and
  an autonomous administrator agent may activate and drop; the audit rows say
  which key acted and for whom.
- Search visibility does not change while a model is building: a member who
  cannot open a private project finds nothing of it, for either model.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.search import EmbeddingModel, SearchChunk
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.search import vectors
from specivo.services import embedding_fingerprint
from specivo.services.api_key_service import ApiKeyService
from specivo.services.embedding_service import EmbeddingService
from specivo.services.search_service import SearchService
from specivo.services.security_audit_service import AuditEvent
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

BASE = "/api/v1/admin/embedding-models/"
DIMS = 8
FILLER = [0.0] * (DIMS - 1) + [1.0]


@dataclass
class World:
    admin: User
    member: User
    keys: dict[str, str] = field(default_factory=dict)
    users: dict[str, User] = field(default_factory=dict)
    queued: list[int] = field(default_factory=list)


async def _key(db: AsyncSession, user: User, name: str) -> str:
    _row, raw = await ApiKeyService().create_key(db, user.id, name, scopes=None, check_scope_access=False)
    return raw


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    await db_session.execute(update(EmbeddingModel).values(is_default=False))
    admin = AdminUserFactory.build(login="emla_admin", status="active")
    member = UserFactory.build(login="emla_member", status="active")
    manager = UserFactory.build(login="emla_manager", status="active")
    db_session.add_all([admin, member, manager])
    await db_session.flush()
    for_admin = ServiceAccountFactory.build(login="emla_agent_admin", is_admin=True, works_for_id=admin.id)
    for_member = ServiceAccountFactory.build(login="emla_agent_member", is_admin=True, works_for_id=member.id)
    autonomous = ServiceAccountFactory.build(login="emla_agent_free", is_admin=True)
    db_session.add_all([for_admin, for_member, autonomous])
    await db_session.flush()
    w = World(admin=admin, member=member)
    for name, user in {
        "admin": admin,
        "member": member,
        "manager": manager,
        "for_admin": for_admin,
        "for_member": for_member,
        "autonomous": autonomous,
    }.items():
        w.users[name] = user
        w.keys[name] = await _key(db_session, user, f"emla-{name}")
    # The manager holds every permission of a project (``*``), which is not instance administration.
    role = Role(name="Emla Manager", permissions=["*"])
    project = ProjectFactory.build(key="EMLA", identifier="emla", is_public=False)
    db_session.add_all([role, project])
    await db_session.flush()
    membership = Member(user_id=manager.id, project_id=project.id)
    db_session.add(membership)
    await db_session.flush()
    db_session.add(MemberRole(member_id=membership.id, role_id=role.id))
    await db_session.flush()
    # The administrator's own key, limited to one project: no instance administration through it.
    _row, w.keys["limited_admin"] = await ApiKeyService().create_key(
        db_session, admin.id, "emla-limited", scopes={"projects": [project.key]}, check_scope_access=False
    )

    async def fixed(self: Any, text_: str, model_: EmbeddingModel, intent: str = "passage") -> list[float]:
        return FILLER

    monkeypatch.setattr(EmbeddingService, "generate_embedding", fixed)
    monkeypatch.setattr(
        "specivo.tasks.vector_storage.drop_embedding_model.apply_async", lambda args, **_kw: w.queued.append(args[0])
    )
    monkeypatch.setattr("specivo.services.embedding_model_lifecycle.task_state", lambda _task_id: "PENDING")
    monkeypatch.setattr("specivo.services.link_suggestion_service.dispatch_compute", lambda **_kw: True)
    yield w


async def _model(db: AsyncSession, name: str, *, state: str, default: bool = False) -> EmbeddingModel:
    model = EmbeddingModel(
        name=name, provider="mock", model_name=f"{name}-{DIMS}", dimensions=DIMS, is_default=default, state=state
    )
    model.fingerprint = embedding_fingerprint.compute_for(model)
    db.add(model)
    await db.flush()
    await vectors.ensure_model_storage(db, model)
    rows = (await db.execute(select(SearchChunk.id).where(vectors.lacks_embedding(model.id)))).scalars().all()
    await vectors.upsert_many(db, model.id, [(chunk_id, FILLER) for chunk_id in rows], replace=False)
    await db.commit()
    return model


async def _as(client: AsyncClient, world: World, who: str, method: str, path: str, **kwargs: Any) -> Any:
    headers = {"Authorization": f"Bearer {world.keys[who]}"}
    return await client.request(method, path, headers=headers, **kwargs)


async def _details(db: AsyncSession, event: AuditEvent, model_id: int) -> list[dict]:
    rows = await db.execute(
        select(SecurityAuditLog.details)
        .where(SecurityAuditLog.event_type == event.value, SecurityAuditLog.resource_id == model_id)
        .order_by(SecurityAuditLog.id)
    )
    return [d for (d,) in rows]


async def test_people_and_agents_without_instance_admin_rights_get_403_everywhere(
    admin_client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = await _model(db_session, "emla-current", state="active", default=True)
    building = await _model(db_session, "emla-building", state="building")
    routes = [
        ("GET", BASE),
        ("POST", BASE, {"json": {"name": "emla-x", "model_name": "emla-x", "dimensions": DIMS}}),
        ("GET", f"{BASE}{building.id}/check/"),
        ("POST", f"{BASE}{building.id}/activate/"),
        ("POST", f"{BASE}{building.id}/rebuild/"),
        ("POST", f"{BASE}{building.id}/backfill/"),
        ("DELETE", f"{BASE}{building.id}/"),
        ("GET", f"{BASE}{building.id}/drop/status/"),
        ("GET", f"{BASE}{building.id}/backfill/status/"),
    ]
    backfills: list[int] = []
    monkeypatch.setattr(
        "specivo.tasks.embeddings.backfill_model_embeddings.apply_async",
        lambda args, **_kw: backfills.append(args[0]),
    )
    for who in ("member", "manager", "for_member", "limited_admin"):
        for method, path, *extra in routes:
            resp = await _as(admin_client, world, who, method, path, **(extra[0] if extra else {}))
            assert resp.status_code == 403, (who, method, path, resp.text)
    refusal = await _as(admin_client, world, "for_member", "POST", f"{BASE}{building.id}/activate/")
    assert "on_behalf_of_not_permitted" in refusal.text
    await db_session.refresh(current)
    await db_session.refresh(building)
    assert (current.is_default, building.state, world.queued, backfills) == (True, "building", [], [])
    assert await db_session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.name == "emla-x")) is None
    changes = await db_session.scalar(
        select(func.count())
        .select_from(SecurityAuditLog)
        .where(SecurityAuditLog.event_type.like("embedding_%"), SecurityAuditLog.resource_id == building.id)
    )
    assert changes == 0


async def test_admins_activate_and_drop_through_keys_and_agents_and_are_audited(
    admin_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    first = await _model(db_session, "emla-first", state="active", default=True)
    second = await _model(db_session, "emla-second", state="building")

    personal = await _as(admin_client, world, "admin", "POST", f"{BASE}{second.id}/activate/")
    assert personal.status_code == 200, personal.text
    assert (personal.json()["state"], personal.json()["is_default"]) == ("active", True)
    [row] = await _details(db_session, AuditEvent.EMBEDDING_MODEL_ACTIVATED, second.id)
    assert row["api_key_id"] and "on_behalf_of" not in row and "autonomous" not in row

    rebuilt = await _as(admin_client, world, "for_admin", "POST", f"{BASE}{first.id}/rebuild/")
    assert rebuilt.status_code == 200, rebuilt.text
    check = (await _as(admin_client, world, "for_admin", "GET", f"{BASE}{first.id}/check/")).json()
    assert check["problems"] == ["index_missing"], check  # a rebuilt model needs its backfill again
    await vectors.ensure_model_storage(db_session, (await db_session.get(EmbeddingModel, first.id)))  # what it does
    check = (await _as(admin_client, world, "for_admin", "GET", f"{BASE}{first.id}/check/")).json()
    assert check["ready"] is True, check
    back = await _as(admin_client, world, "for_admin", "POST", f"{BASE}{first.id}/activate/")
    assert back.status_code == 200, back.text
    [rollback] = await _details(db_session, AuditEvent.EMBEDDING_MODEL_ACTIVATED, first.id)
    assert rollback["on_behalf_of"] == world.admin.id

    listed = {m["name"]: m for m in (await _as(admin_client, world, "admin", "GET", BASE)).json()}
    assert (listed["emla-first"]["state"], listed["emla-second"]["state"]) == ("active", "retired")

    refused = await _as(admin_client, world, "autonomous", "DELETE", f"{BASE}{first.id}/")
    assert refused.status_code == 409 and "embedding_model_is_default" in refused.text
    dropped = await _as(admin_client, world, "autonomous", "DELETE", f"{BASE}{second.id}/")
    assert dropped.status_code == 202, dropped.text
    assert world.queued == [second.id]
    [request] = await _details(db_session, AuditEvent.EMBEDDING_MODEL_DROP_REQUESTED, second.id)
    assert (request["autonomous"], request["reason"]) == (True, "requested")


async def test_search_visibility_is_the_same_while_a_model_is_building(db_session: AsyncSession, world: World) -> None:
    """A member outside a private project finds none of its issues, whichever model has its vectors."""
    status = StatusFactory.build(name="Emla New")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Emla Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name="Emla Normal")
    project = ProjectFactory.build(key="EMLP", identifier="emlp", is_public=False)
    db_session.add_all([tracker, priority, project])
    await db_session.flush()
    issue = (
        await db_session.execute(
            text(
                "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
                " author_id, subject, lock_version) VALUES (:p, 'EMLP', 1, :t, :s, :pr, :a, 'Private plan', 1)"
                " RETURNING id"
            ),
            {"p": project.id, "t": tracker.id, "s": status.id, "pr": priority.id, "a": world.admin.id},
        )
    ).scalar_one()
    source = (
        await db_session.execute(
            text(
                "INSERT INTO search_sources (source_type, entity_id, project_id) VALUES ('issue', :e, :p) RETURNING id"
            ),
            {"e": issue, "p": project.id},
        )
    ).scalar_one()
    await db_session.execute(
        text("INSERT INTO search_chunks (source_id, chunk_index, content) VALUES (:s, 0, 'Private plan')"),
        {"s": source},
    )
    await _model(db_session, "emla-vis-current", state="active", default=True)
    await _model(db_session, "emla-vis-building", state="building")

    async def ids(user: User) -> list[int]:
        results, _, _ = await SearchService().semantic_search(
            db_session, "plan", user, limit=50, skip_count=True, resolve_identifiers=False
        )
        return [r.id for r in results]

    assert issue in await ids(world.admin)
    assert issue not in await ids(world.member)
