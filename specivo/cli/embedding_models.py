"""Replace the embedding model from the command line: register, backfill, check, activate, rebuild, drop.

The same steps as the admin API (``/api/v1/admin/embedding-models/``), for
whoever runs commands on the server; every change is audited with ``cli``.
Run it where the model files are: the ``celery-embeddings`` container.

- ``list``: the models, their state and whether their files match.
- ``register NAME --model-name M --dimensions N``: a new model, ``building``.
  Its files are ``data/models/<M>/<M>.onnx`` and ``tokenizer.json``.
- ``backfill ID [--restart]``: embed every chunk the model lacks, here, with
  progress; for a model being built, then build its indexes. Resumes an
  interrupted run unless ``--restart``.
- ``check ID``: whether the model may be activated, and why not.
- ``activate ID``: search switches to it; the old model is retired.
- ``rebuild ID``: a retired model becomes ``building`` again (to roll back).
- ``drop ID``: queue the drop of a model being built or a retired one.

Exit status: 0 on success, 1 when the step was refused or failed.

Usage:
    python -m specivo.cli.embedding_models list
    make embedding-models ARGS='register e5-base --model-name multilingual-e5-base --dimensions 768'
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Callable
from typing import Any

from specivo.core.exceptions import AppError

logger = logging.getLogger("specivo.cli.embedding_models")


async def _list(factory: Any, _args: argparse.Namespace, log: Callable[[str], None]) -> int:
    from sqlalchemy import select

    from specivo.models.search import EmbeddingModel
    from specivo.services import embedding_fingerprint

    async with factory() as session:
        models = (await session.execute(select(EmbeddingModel).order_by(EmbeddingModel.id))).scalars().all()
    for model in models:
        default = " default" if model.is_default else ""
        files = embedding_fingerprint.files_state(model).value
        log(f"{model.id:>4}  {model.name:<30} {model.state:<9}{default:<8} {model.dimensions:>5}d  files {files}")
    if not models:
        log("No embedding model is registered.")
    return 0


async def _register(factory: Any, args: argparse.Namespace, log: Callable[[str], None]) -> int:
    from specivo.services import embedding_model_lifecycle as lifecycle

    reg = lifecycle.Registration(
        name=args.name,
        model_name=args.model_name,
        dimensions=args.dimensions,
        passage_prefix=args.passage_prefix,
        query_prefix=args.query_prefix,
    )
    async with factory() as session:
        model = await lifecycle.register(session, reg, None)
        await session.commit()
        await lifecycle.create_storage(session, model)
    log(f"Registered embedding model {model.name} (id {model.id}), building. Next: backfill {model.id}")
    return 0


async def _backfill(factory: Any, args: argparse.Namespace, log: Callable[[str], None], engine: Any) -> int:
    from specivo.core.lock_namespaces import LockNamespace
    from specivo.core.locks import try_advisory_lock
    from specivo.services import embedding_model_lifecycle as lifecycle
    from specivo.services.embedding_service import EmbeddingService

    async with factory() as session:
        model = await lifecycle.get_model(session, args.model_id)
        await lifecycle.refuse_backfill(session, model)

    async def progress(run: Any) -> None:
        total = f"{run.total}" if run.total is not None else "?"
        log(f"  {run.processed} / {total} chunks")

    async with try_advisory_lock(engine, int(LockNamespace.EMBEDDING_BACKFILL), args.model_id) as acquired:
        if not acquired:
            log(f"A backfill of embedding model {args.model_id} is already running.")
            return 1
        async with factory() as session:
            if not await lifecycle.prepare_backfill(session, args.model_id):
                log(f"Embedding model {args.model_id} cannot be backfilled here (see the warning above).")
                return 1
            count = await EmbeddingService().backfill_model(
                session, args.model_id, restart=args.restart, progress=progress
            )
            log(f"Embedded {count} chunks.")
            await lifecycle.finish_backfill(engine, session, args.model_id, count)
            result = await lifecycle.check(session, await lifecycle.get_model(session, args.model_id))
    log(f"Check: {'ready' if result.ready else ', '.join(result.problems)}")
    return 0


async def _check(factory: Any, args: argparse.Namespace, log: Callable[[str], None]) -> int:
    from specivo.services import embedding_model_lifecycle as lifecycle

    async with factory() as session:
        result = await lifecycle.check(session, await lifecycle.get_model(session, args.model_id))
    log(json.dumps(result.as_dict(), indent=2))
    return 0 if result.ready else 1


async def _activate(factory: Any, args: argparse.Namespace, log: Callable[[str], None]) -> int:
    from specivo.services import embedding_model_lifecycle as lifecycle

    async with factory() as session:
        model, previous = await lifecycle.activate(session, args.model_id, None)
        await session.commit()
        await lifecycle.after_activate(session, model.id)
    retired = f"; {previous.name} retired" if previous is not None else ""
    log(f"Search now uses {model.name}{retired}.")
    return 0


async def _rebuild(factory: Any, args: argparse.Namespace, log: Callable[[str], None]) -> int:
    from specivo.services import embedding_model_lifecycle as lifecycle

    async with factory() as session:
        model = await lifecycle.rebuild(session, args.model_id, None)
        await session.commit()
    log(f"Embedding model {model.name} is building again. Next: backfill {model.id}, then activate it.")
    return 0


async def _drop(factory: Any, args: argparse.Namespace, log: Callable[[str], None]) -> int:
    from specivo.services import embedding_model_drop
    from specivo.services import embedding_model_lifecycle as lifecycle

    async with factory() as session:
        model = await lifecycle.get_model(session, args.model_id)
        status = await embedding_model_drop.request_drop(session, model, None)
    log(f"Drop of {model.name} queued (task {status['task_id']}); a worker removes its vectors and row.")
    return 0


_COMMANDS: dict[str, Callable[..., Any]] = {
    "list": _list,
    "register": _register,
    "check": _check,
    "activate": _activate,
    "rebuild": _rebuild,
    "drop": _drop,
}


async def run(args: argparse.Namespace, log: Callable[[str], None] = logger.info) -> int:
    """Run the command *args* names; its exit status. Refusals are logged with their code."""
    from specivo.cli._job_engine import job_engine

    async with job_engine() as (engine, factory):
        try:
            if args.command == "backfill":
                return await _backfill(factory, args, log, engine)
            return int(await _COMMANDS[args.command](factory, args, log))
        except AppError as exc:
            log(f"Refused ({exc.code}): {exc.message}")
            if exc.details:
                log(json.dumps(exc.details, indent=2, default=str))
            return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m specivo.cli.embedding_models", description="Replace the embedding model search uses."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List the models, their state and files")
    register = sub.add_parser("register", help="Register a new model (building)")
    register.add_argument("name")
    register.add_argument("--model-name", required=True, help="Folder and ONNX file name under data/models")
    register.add_argument("--dimensions", type=int, required=True)
    register.add_argument("--passage-prefix", default=None)
    register.add_argument("--query-prefix", default=None)
    backfill = sub.add_parser("backfill", help="Embed the chunks the model lacks, here, with progress")
    backfill.add_argument("model_id", type=int)
    backfill.add_argument("--restart", action="store_true", help="Start from the first chunk")
    for name, text in (
        ("check", "Whether the model may be activated"),
        ("activate", "Make the model being built the one search uses"),
        ("rebuild", "Make a retired model building again"),
        ("drop", "Drop a model being built or a retired one"),
    ):
        sub.add_parser(name, help=text).add_argument("model_id", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
