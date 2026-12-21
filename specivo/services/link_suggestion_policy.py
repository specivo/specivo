"""Project configuration and model availability for suggested links."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, case, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.link_suggestion import ITEM_ISSUE, ITEM_TYPES, METHOD_EMBEDDING, METHOD_KEYWORD, EntitySuggestion
from specivo.models.project import EnabledModule, Project
from specivo.models.search import MODEL_ACTIVE, EmbeddingModel, SearchSource
from specivo.search import vectors

SuggestionMode = Literal["auto", "keyword", "embedding", "off"]
METHOD_SETTING = "similar_links_method"
KEYWORD_THRESHOLD_SETTING = "similar_links_keyword_threshold"
KEYWORD_THRESHOLD_DEFAULT = 0.25
KEYWORD_THRESHOLD_MIN = 0.05
KEYWORD_THRESHOLD_MAX = 0.9


def suggestion_mode(settings: dict[str, Any] | None) -> SuggestionMode:
    mode = (settings or {}).get(METHOD_SETTING)
    return mode if mode in (METHOD_KEYWORD, METHOD_EMBEDDING, "off") else "auto"


def keyword_threshold(settings: dict[str, Any] | None) -> float:
    raw = (settings or {}).get(KEYWORD_THRESHOLD_SETTING)
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return KEYWORD_THRESHOLD_DEFAULT
    return min(max(float(raw), KEYWORD_THRESHOLD_MIN), KEYWORD_THRESHOLD_MAX)


@dataclass(frozen=True, slots=True)
class SuggestionMethod:
    name: str
    model_id: int | None = None


async def active_model_id(session: AsyncSession, model_id: int | None = None) -> int | None:
    model = EmbeddingModel.is_default.is_(True) if model_id is None else EmbeddingModel.id == model_id
    return await session.scalar(select(EmbeddingModel.id).where(model, EmbeddingModel.state == MODEL_ACTIVE))


def enabled_source() -> ColumnElement[bool]:
    """Only indexed issues and pages of an enabled module contribute to suggestions."""
    return or_(
        and_(SearchSource.source_type == ITEM_ISSUE, _enabled_module("issue_tracking")),
        and_(SearchSource.source_type == "wiki_page", _enabled_module("wiki")),
    )


def _enabled_module(name: str) -> ColumnElement[bool]:
    return (
        select(EnabledModule.id)
        .where(EnabledModule.project_id == SearchSource.project_id, EnabledModule.name == name)
        .exists()
    )


async def method_for(
    session: AsyncSession, settings: dict[str, Any] | None, project_id: int, model_id: int | None
) -> SuggestionMethod:
    present = None
    if suggestion_mode(settings) == "auto":
        present = await session.scalar(select(_project_has_embeddings(project_id, model_id)))
    return _effective_method(settings, model_id, present)


def _project_has_embeddings(project_id: Any, model_id: int | None) -> ColumnElement[bool]:
    if model_id is None:
        return false()
    return (
        select(SearchSource.id)
        .where(SearchSource.project_id == project_id, enabled_source(), vectors.source_has_embedding(model_id))
        .correlate(Project)
        .exists()
    )


async def methods_for_projects(
    session: AsyncSession, project_ids: Collection[int], model_id: int | None
) -> dict[int, SuggestionMethod]:
    """Resolve the live method once per project for a batch of suggestion rows."""
    if not project_ids:
        return {}
    rows = await session.execute(select(Project.id, effective_mode(model_id)).where(Project.id.in_(project_ids)))
    return {
        project_id: SuggestionMethod(mode, model_id if mode == METHOD_EMBEDDING else None) for project_id, mode in rows
    }


def effective_mode(model_id: int | None) -> ColumnElement[str]:
    """The live mode of each project in a project query."""
    mode = Project.settings[METHOD_SETTING].as_string()
    return case(
        (mode.in_((METHOD_KEYWORD, METHOD_EMBEDDING, "off")), mode),
        (_project_has_embeddings(Project.id, model_id), METHOD_EMBEDDING),
        else_=METHOD_KEYWORD,
    )


def _effective_method(
    settings: dict[str, Any] | None, model_id: int | None, has_embeddings: bool | None
) -> SuggestionMethod:
    mode = suggestion_mode(settings)
    if mode == "auto":
        mode = METHOD_EMBEDDING if has_embeddings else METHOD_KEYWORD
    return SuggestionMethod(mode, model_id if mode == METHOD_EMBEDDING else None)


def matches(row: EntitySuggestion, method: SuggestionMethod | None) -> bool:
    return method is not None and row.method == method.name and row.model_id == method.model_id


async def projects_to_sweep(session: AsyncSession) -> list[int]:
    """Visit projects with indexed items and also ones whose open rows may need clearing."""
    sources = select(SearchSource.project_id).where(SearchSource.source_type.in_(ITEM_TYPES))
    from specivo.models.link_suggestion import STATUS_SUGGESTED

    outgoing = select(EntitySuggestion.project_id).where(EntitySuggestion.status == STATUS_SUGGESTED)
    incoming = select(EntitySuggestion.target_project_id).where(EntitySuggestion.status == STATUS_SUGGESTED)
    return list(await session.scalars(sources.union(outgoing, incoming).order_by("project_id")))
