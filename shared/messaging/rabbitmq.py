"""RabbitMQ (aio-pika) connection, idempotent topology, publishers, and consumers."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message
from aio_pika.abc import (
    AbstractChannel,
    AbstractIncomingMessage,
    AbstractRobustConnection,
)

from shared.config import get_settings
from shared.messaging.schemas import DocumentStatusEvent, IngestJobMessage

logger = logging.getLogger(__name__)

# Topology constants
COMMAND_EXCHANGE = "rag.commands"
EVENT_EXCHANGE = "rag.events"
DLX_EXCHANGE = "rag.dlx"

INGEST_QUEUE = "ingest.jobs"
INGEST_RETRY_QUEUE = "ingest.jobs.retry"
INGEST_DLQ = "ingest.jobs.dlq"
INGEST_ROUTING_KEY = "ingest.document"

RETRY_BACKOFF_MS: tuple[int, ...] = (5000, 20000, 60000)


async def get_rabbitmq_connection(
    rabbitmq_url: str | None = None,
) -> AbstractRobustConnection:
    """Create a robust auto-reconnecting aio-pika connection."""
    url = rabbitmq_url or get_settings().rabbitmq_url
    return await aio_pika.connect_robust(url, timeout=10.0)


async def declare_topology(channel: AbstractChannel) -> dict[str, Any]:
    """Idempotently declare Exchanges, Queues, and Bindings for Phase 1 ingestion."""
    command_exchange = await channel.declare_exchange(
        COMMAND_EXCHANGE,
        ExchangeType.DIRECT,
        durable=True,
    )
    event_exchange = await channel.declare_exchange(
        EVENT_EXCHANGE,
        ExchangeType.TOPIC,
        durable=True,
    )
    dlx_exchange = await channel.declare_exchange(
        DLX_EXCHANGE,
        ExchangeType.FANOUT,
        durable=True,
    )

    dlq_queue = await channel.declare_queue(
        INGEST_DLQ,
        durable=True,
    )
    await dlq_queue.bind(dlx_exchange)

    main_queue = await channel.declare_queue(
        INGEST_QUEUE,
        durable=True,
        arguments={
            "x-max-priority": 10,
            "x-dead-letter-exchange": DLX_EXCHANGE,
        },
    )
    await main_queue.bind(command_exchange, routing_key=INGEST_ROUTING_KEY)

    retry_queue = await channel.declare_queue(
        INGEST_RETRY_QUEUE,
        durable=True,
        arguments={
            "x-dead-letter-exchange": COMMAND_EXCHANGE,
            "x-dead-letter-routing-key": INGEST_ROUTING_KEY,
        },
    )

    return {
        "command_exchange": command_exchange,
        "event_exchange": event_exchange,
        "dlx_exchange": dlx_exchange,
        "main_queue": main_queue,
        "retry_queue": retry_queue,
        "dlq_queue": dlq_queue,
    }


async def _run_with_channel(
    fn: Callable[[AbstractChannel], Awaitable[Any]],
    connection: AbstractRobustConnection | None = None,
    rabbitmq_url: str | None = None,
) -> Any:
    """Execute an async channel operation on a given connection or an ephemeral one."""
    if connection is not None and not connection.is_closed:
        async with connection.channel() as channel:
            return await fn(channel)

    temp_conn = await get_rabbitmq_connection(rabbitmq_url)
    try:
        async with temp_conn.channel() as channel:
            return await fn(channel)
    finally:
        await temp_conn.close()


async def publish_ingest_job(
    job: IngestJobMessage,
    connection: AbstractRobustConnection | None = None,
    rabbitmq_url: str | None = None,
) -> None:
    """Publish an IngestJobMessage to rag.commands -> ingest.jobs."""

    async def _do_publish(channel: AbstractChannel) -> None:
        topo = await declare_topology(channel)
        msg = Message(
            body=job.model_dump_json().encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
            priority=job.priority,
            message_id=job.job_id,
            headers={
                "x-source": job.source,
                "x-retry-count": job.retry_count,
                "x-document-id": job.document_id,
            },
        )
        await topo["command_exchange"].publish(msg, routing_key=INGEST_ROUTING_KEY)

    await _run_with_channel(_do_publish, connection=connection, rabbitmq_url=rabbitmq_url)


async def publish_retry_job(
    job: IngestJobMessage,
    delay_ms: int,
    connection: AbstractRobustConnection | None = None,
    rabbitmq_url: str | None = None,
) -> None:
    """Publish an IngestJobMessage to ingest.jobs.retry with per-message TTL."""

    async def _do_publish(channel: AbstractChannel) -> None:
        await declare_topology(channel)
        msg = Message(
            body=job.model_dump_json().encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
            priority=job.priority,
            expiration=timedelta(milliseconds=max(1, int(delay_ms))),
            message_id=job.job_id,
            headers={
                "x-source": job.source,
                "x-retry-count": job.retry_count,
                "x-document-id": job.document_id,
            },
        )
        await channel.default_exchange.publish(msg, routing_key=INGEST_RETRY_QUEUE)

    await _run_with_channel(_do_publish, connection=connection, rabbitmq_url=rabbitmq_url)


async def publish_dlq_job(
    job: IngestJobMessage,
    error: str,
    connection: AbstractRobustConnection | None = None,
    rabbitmq_url: str | None = None,
) -> None:
    """Publish a permanently failed job record into rag.dlx -> ingest.jobs.dlq."""

    async def _do_publish(channel: AbstractChannel) -> None:
        topo = await declare_topology(channel)
        msg = Message(
            body=job.model_dump_json().encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
            message_id=job.job_id,
            headers={
                "x-source": job.source,
                "x-retry-count": job.retry_count,
                "x-document-id": job.document_id,
                "x-error": (error or "")[:500],
                "x-failed-at": datetime.now(timezone.utc).isoformat(),
            },
        )
        await topo["dlx_exchange"].publish(msg, routing_key="")

    await _run_with_channel(_do_publish, connection=connection, rabbitmq_url=rabbitmq_url)


async def publish_status_event(
    event: DocumentStatusEvent,
    connection: AbstractRobustConnection | None = None,
    rabbitmq_url: str | None = None,
) -> None:
    """Publish a DocumentStatusEvent to the rag.events topic exchange."""
    routing_key = f"document.status.{event.status}"

    async def _do_publish(channel: AbstractChannel) -> None:
        event_exchange = await channel.declare_exchange(
            EVENT_EXCHANGE,
            ExchangeType.TOPIC,
            durable=True,
        )
        msg = Message(
            body=event.model_dump_json().encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
            headers={"x-document-id": event.document_id},
        )
        await event_exchange.publish(msg, routing_key=routing_key)

    await _run_with_channel(_do_publish, connection=connection, rabbitmq_url=rabbitmq_url)


async def consume_ingest_jobs(
    handler: Callable[[IngestJobMessage, AbstractIncomingMessage], Awaitable[None]],
    connection: AbstractRobustConnection,
    prefetch_count: int = 1,
) -> tuple[AbstractChannel, str]:
    """Start consuming from `ingest.jobs` with configured QoS prefetch."""
    channel = await connection.channel()
    await channel.set_qos(prefetch_count=prefetch_count)
    topo = await declare_topology(channel)
    queue = topo["main_queue"]

    async def _on_message(raw_msg: AbstractIncomingMessage) -> None:
        try:
            payload = json.loads(raw_msg.body.decode("utf-8"))
            job = IngestJobMessage.model_validate(payload)
        except Exception as exc:
            logger.error("Malformed IngestJobMessage discarded to DLQ: %s", exc)
            await raw_msg.reject(requeue=False)
            return

        await handler(job, raw_msg)

    consumer_tag = await queue.consume(_on_message)
    return channel, consumer_tag


async def subscribe_status_events(
    handler: Callable[[DocumentStatusEvent], Any],
    connection: AbstractRobustConnection,
    routing_pattern: str = "document.status.*",
    queue_name: str = "",
) -> tuple[AbstractChannel, str]:
    """Subscribe to `rag.events` using an exclusive per-instance queue by default."""
    channel = await connection.channel()
    event_exchange = await channel.declare_exchange(
        EVENT_EXCHANGE,
        ExchangeType.TOPIC,
        durable=True,
    )
    exclusive = queue_name == ""
    queue = await channel.declare_queue(
        queue_name,
        exclusive=exclusive,
        auto_delete=exclusive,
    )
    await queue.bind(event_exchange, routing_key=routing_pattern)

    async def _on_event(raw_msg: AbstractIncomingMessage) -> None:
        async with raw_msg.process():
            try:
                payload = json.loads(raw_msg.body.decode("utf-8"))
                event = DocumentStatusEvent.model_validate(payload)
            except Exception as exc:
                logger.warning("Ignoring malformed DocumentStatusEvent: %s", exc)
                return

            res = handler(event)
            if inspect.isawaitable(res):
                await res

    consumer_tag = await queue.consume(_on_event)
    return channel, consumer_tag


async def check_rabbitmq_health(
    connection: AbstractRobustConnection | None = None,
    rabbitmq_url: str | None = None,
) -> bool:
    """Return True if RabbitMQ connection is alive or reachable."""
    if connection is not None and not connection.is_closed:
        return True
    try:
        conn = await asyncio.wait_for(
            aio_pika.connect_robust(
                rabbitmq_url or get_settings().rabbitmq_url,
                timeout=3.0,
            ),
            timeout=4.0,
        )
        await conn.close()
        return True
    except Exception:
        return False
