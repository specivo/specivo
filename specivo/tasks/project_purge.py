"""Run requested purges and recover hand-offs lost before a worker saw them."""

from specivo.tasks import celery_app
from specivo.tasks._async import raise_named, run_async, task_engine


@celery_app.task(acks_late=True)
def purge_project(project_id: int) -> None:
    try:
        run_async(_purge(project_id))
    except Exception as exc:  # noqa: BLE001 - raised again without the values of the failed statement
        raise_named(exc)


async def _purge(project_id: int) -> None:
    from specivo.services.project_purge import purge

    async with task_engine() as engine:
        await purge(engine, project_id)


@celery_app.task
def dispatch_project_purges() -> None:
    from specivo.services.project_purge import publish

    for project_id in run_async(_pending()):
        publish(project_id)


async def _pending() -> list[int]:
    from specivo.services.project_purge import pending_project_ids
    from specivo.tasks._async import task_session

    async with task_session() as session:
        return await pending_project_ids(session)
