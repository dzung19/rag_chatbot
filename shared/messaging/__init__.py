"""Shared RabbitMQ messaging schemas and helpers."""

from shared.messaging.schemas import DocumentStatusEvent, IngestJobMessage
from shared.messaging.rabbitmq import (
    COMMAND_EXCHANGE,
    DLX_EXCHANGE,
    EVENT_EXCHANGE,
    INGEST_DLQ,
    INGEST_QUEUE,
    INGEST_RETRY_QUEUE,
    INGEST_ROUTING_KEY,
    RETRY_BACKOFF_MS,
    check_rabbitmq_health,
    consume_ingest_jobs,
    declare_topology,
    get_rabbitmq_connection,
    publish_dlq_job,
    publish_ingest_job,
    publish_retry_job,
    publish_status_event,
    subscribe_status_events,
)

__all__ = [
    "COMMAND_EXCHANGE",
    "DLX_EXCHANGE",
    "EVENT_EXCHANGE",
    "INGEST_DLQ",
    "INGEST_QUEUE",
    "INGEST_RETRY_QUEUE",
    "INGEST_ROUTING_KEY",
    "RETRY_BACKOFF_MS",
    "DocumentStatusEvent",
    "IngestJobMessage",
    "check_rabbitmq_health",
    "consume_ingest_jobs",
    "declare_topology",
    "get_rabbitmq_connection",
    "publish_dlq_job",
    "publish_ingest_job",
    "publish_retry_job",
    "publish_status_event",
    "subscribe_status_events",
]
