"""Run requested purges and recover hand-offs lost before a worker saw them."""

from specivo.tasks import celery_app
from specivo.tasks._async import run_async


@celery_app.task(acks_late=True)
def purge_project(project_id: int) -> None:
    from specivo.services.project_purge import purge

    run_async(purge(project_id))


@celery_app.task
def dispatch_project_purges() -> None:
    from specivo.services.project_purge import pending_project_ids, publish

    for project_id in run_async(pending_project_ids()):
        publish(project_id)
