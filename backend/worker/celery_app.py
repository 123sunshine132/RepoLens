from celery import Celery

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery(
    "repolens_worker",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=["worker.tasks"],
)

celery_app.conf.update(
    task_acks_late=False,
    broker_transport_options={"socket_connect_timeout": 3, "socket_timeout": 3},
    broker_connection_timeout=3,
    task_publish_retry=False,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
)
