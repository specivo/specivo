"""Admin API for embedding models: register a replacement, backfill it, check it, activate it, drop the old one.

The steps and states are in :mod:`specivo.services.embedding_model_lifecycle`;
dropping runs as a task (:mod:`specivo.services.embedding_model_drop`): the
``DELETE`` answers 202 and ``.../drop/status/`` follows it. Every route needs
an instance administrator; every change is audited, with the API key's
principal (``on_behalf_of`` / ``autonomous``) when one is used.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.services import embedding_fingerprint, embedding_model_drop
from specivo.services import embedding_model_lifecycle as lifecycle

router = APIRouter(tags=["admin"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class EmbeddingModelOut(BaseModel):
    id: int
    name: str
    provider: str
    model_name: str
    dimensions: int
    is_default: bool
    #: ``building``, ``active`` or ``retired``.
    state: str
    fingerprint: str | None = None
    activated_at: datetime | None = None
    retired_at: datetime | None = None
    passage_prefix: str | None = None
    query_prefix: str | None = None
    #: How the files stand against the fingerprint in this process: ``ok``, ``missing`` or ``changed``.
    files: str = "ok"
    #: A drop was asked and has not finished (running, or failed: ``DELETE`` again to retry).
    dropping: bool = False

    model_config = {"from_attributes": True}


class EmbeddingModelRegister(BaseModel):
    """A model to register; its files are ``data/models/<model_name>/<model_name>.onnx`` and ``tokenizer.json``."""

    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    model_name: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    dimensions: int = Field(gt=0, le=16000)
    provider: str = Field(default="local", max_length=50)
    passage_prefix: str | None = Field(default=None, max_length=500)
    query_prefix: str | None = Field(default=None, max_length=500)


async def _out(model: EmbeddingModel, dropping: set[int]) -> EmbeddingModelOut:
    files = await embedding_fingerprint.files_state_async(model)
    return EmbeddingModelOut.model_validate(model).model_copy(
        update={"files": files.value, "dropping": model.id in dropping}
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/admin/embedding-models/", response_model=list[EmbeddingModelOut])
async def list_embedding_models(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[EmbeddingModelOut]:
    """List the embedding models with their state, whether their files match, and whether they are being dropped."""
    result = await db.execute(select(EmbeddingModel).order_by(EmbeddingModel.id))
    dropping = await embedding_model_drop.dropping_ids(db)
    return [await _out(model, dropping) for model in result.scalars().all()]


@router.post("/admin/embedding-models/", response_model=EmbeddingModelOut, status_code=201)
async def register_embedding_model(
    body: EmbeddingModelRegister,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> EmbeddingModelOut:
    """Register a model as ``building``: its files are fingerprinted and its vector storage created.

    New content is embedded for it from now on; start its backfill next. 409
    when the files are missing or already registered, the name is taken, or
    another model is being built; 422 for an unsupported provider or a size
    pgvector cannot index. Audited (``embedding_model_registered``).
    """
    reg = lifecycle.Registration(**body.model_dump())
    model = await lifecycle.register_with_storage(db, reg, current_user)
    return await _out(model, set())


@router.get("/admin/embedding-models/{model_id}/check/")
async def check_embedding_model(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Whether the model may be activated (``ready``), and the ``problems`` that stop it."""
    model = await lifecycle.get_model(db, model_id)
    return (await lifecycle.check(db, model)).as_dict()


@router.post("/admin/embedding-models/{model_id}/activate/", response_model=EmbeddingModelOut)
async def activate_embedding_model(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> EmbeddingModelOut:
    """Make the model being built the one search uses, and retire the old one, in one transaction.

    409 ``embedding_model_not_ready`` with the check's result when it is not
    ready. Audited (``embedding_model_activated``, ``embedding_model_retired``).
    """
    model, _previous = await lifecycle.activate(db, model_id, current_user)
    await db.commit()
    await lifecycle.after_activate(db, model.id)
    return await _out(model, set())


@router.post("/admin/embedding-models/{model_id}/rebuild/", response_model=EmbeddingModelOut)
async def rebuild_embedding_model(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> EmbeddingModelOut:
    """Make a retired model ``building`` again, to roll a replacement back (then backfill and activate it)."""
    model = await lifecycle.rebuild(db, model_id, current_user)
    await db.commit()
    return await _out(model, set())


@router.delete("/admin/embedding-models/{model_id}/", status_code=202)
async def delete_embedding_model(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Drop a model being built or a retired one: its vectors and its row, in the background.

    Answers 202 with the drop's status; follow it at ``.../drop/status/``
    (``job.state`` ``done`` once the model is gone). 409 for the active model
    and while a backfill of the model runs. Audited (``embedding_model_drop_requested``).
    """
    model = await lifecycle.get_model(db, model_id)
    return await embedding_model_drop.request_drop(db, model, current_user)


@router.get("/admin/embedding-models/{model_id}/drop/status/")
async def drop_model_status(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """How the drop of a model stands (``job``: steps done, state, error); 404 when neither model nor drop exist."""
    status = await embedding_model_drop.drop_status(db, model_id)
    if status["job"] is None and not status["exists"]:
        raise NotFoundError(f"Embedding model {model_id} not found")
    return status


@router.post("/admin/embedding-models/{model_id}/backfill/", status_code=202)
async def backfill_model(
    model_id: int,
    restart: bool = Query(
        False,
        description="Start from the first chunk. By default a backfill that did not finish resumes after its last "
        "committed batch.",
    ),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Embed the chunks that have no embedding for this model, in the background.

    Runs on the embedding queue in batches committed one by one; for a model
    being built it then builds the vector indexes. Follow it at
    ``.../backfill/status/``. 409 when the model is retired, being dropped,
    cannot run (files missing or changed) or is already being backfilled.
    Audited (``embedding_backfill_started``).
    """
    model = await lifecycle.get_model(db, model_id)
    return await lifecycle.start_backfill(db, model, current_user, restart=restart)


@router.get("/admin/embedding-models/{model_id}/backfill/status/")
async def backfill_model_status(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Whether a backfill of the model runs, and its progress (``job``: rows done of the total, times, state)."""
    await lifecycle.get_model(db, model_id)
    return await lifecycle.backfill_status(db, model_id)
