"""RabbitMQ-backed Ingestion Worker for parsing, OCR, chunking, embedding, and indexing.

Implements Claim-Check consumption from `ingest.jobs` with:
- Configurable QoS prefetch (default=1 to protect CPU/RAM during RapidOCR & Ollama embed)
- Two-phase readiness: publishes `text_ready=True` immediately after DB persistence so
  full-text compare flows do not wait for vector embedding
- Transient retry with escalating TTL (`ingest.jobs.retry`: 5s -> 20s -> 60s)
- Permanent failure & max-retry routing to Dead-Letter Queue (`rag.dlx` -> `ingest.jobs.dlq`)
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage, AbstractRobustConnection
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    VectorParams,
)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from shared.config import get_settings
from shared.file_validation import compute_file_hash, get_upload_dir
from shared.messaging import (
    RETRY_BACKOFF_MS,
    DocumentStatusEvent,
    IngestJobMessage,
    check_rabbitmq_health,
    consume_ingest_jobs,
    get_rabbitmq_connection,
    publish_dlq_job,
    publish_retry_job,
    publish_status_event,
)
from shared.models import DocumentType, IngestionStatusEnum
from shared.sqlite_db import delete_document_from_sqlite, save_document_full_and_chunks
from shared.state_store import StateStore, get_state_store

from chunker import chunk_document_pages
from document_parser import parse_document
from embeddings import EmbeddingClient

logger = logging.getLogger(__name__)


class DocumentCancelledError(Exception):
    """Raised when a document is deleted/cancelled while ingestion is in flight."""


class PermanentIngestionError(ValueError):
    """Raised for non-retryable document errors (empty, corrupted, unsupported format)."""


def _is_transient_error(exc: Exception) -> bool:
    """Classify exceptions into transient (retryable) vs permanent (DLQ immediately)."""
    if isinstance(exc, (PermanentIngestionError, ValueError, FileNotFoundError)):
        return False
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code if exc.response is not None else 500
        return code >= 500 or code == 429 or code == 408
    if isinstance(exc, (httpx.RequestError, httpx.TimeoutException, TimeoutError, ConnectionError)):
        return True
    # Treat Qdrant / SQLAlchemy / network runtime failures as transient
    exc_name = type(exc).__name__.lower()
    exc_mod = (type(exc).__module__ or "").lower()
    if any(k in exc_mod for k in ("sqlalchemy", "psycopg", "qdrant", "aio_pika", "asyncio")):
        return True
    if any(k in exc_name for k in ("timeout", "connection", "unavailable", "operational", "network")):
        return True
    return False


class IngestionWorker:
    """Async RabbitMQ consumer orchestrating the document ingestion pipeline."""

    def __init__(
        self,
        rabbitmq_url: Optional[str] = None,
        prefetch_count: Optional[int] = None,
        max_retries: Optional[int] = None,
        upload_dir: Optional[Path] = None,
        store: Optional[StateStore] = None,
        embed_client: Optional[EmbeddingClient] = None,
        qdrant_client: Optional[QdrantClient] = None,
    ):
        settings = get_settings()
        self.rabbitmq_url = rabbitmq_url or settings.rabbitmq_url
        self.prefetch_count = (
            prefetch_count if prefetch_count is not None else settings.ingest_worker_prefetch
        )
        self.max_retries = (
            max_retries if max_retries is not None else settings.ingest_max_retries
        )
        self.upload_dir = upload_dir or get_upload_dir()
        self._store = store
        self._embed_client = embed_client
        self._qdrant_client = qdrant_client
        self._qdrant_collection_checked = False

        self._connection: Optional[AbstractRobustConnection] = None
        self._channel: Optional[AbstractChannel] = None
        self._consumer_tag: Optional[str] = None
        self._startup_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._parse_sem = asyncio.Semaphore(2)
        self._embed_sem = asyncio.Semaphore(1)

    def _get_store(self) -> StateStore:
        if self._store is None:
            self._store = get_state_store()
        return self._store

    def _get_embed_client(self) -> EmbeddingClient:
        if self._embed_client is None:
            settings = get_settings()
            self._embed_client = EmbeddingClient(
                ollama_host=settings.ollama_host,
                model=settings.ollama_embed_model,
            )
        return self._embed_client

    def _get_qdrant_client(self) -> QdrantClient:
        if self._qdrant_client is None:
            settings = get_settings()
            self._qdrant_client = QdrantClient(
                url=settings.qdrant_url,
                api_key=settings.qdrant_api_key,
            )
        return self._qdrant_client

    def _ensure_qdrant_collection(self) -> None:
        if self._qdrant_collection_checked:
            return
        client = self._get_qdrant_client()
        settings = get_settings()
        if not client.collection_exists(settings.qdrant_collection):
            client.create_collection(
                collection_name=settings.qdrant_collection,
                vectors_config=VectorParams(size=768, distance=Distance.COSINE),
            )
        for field in ("document_id", "content_hash"):
            try:
                client.create_payload_index(
                    collection_name=settings.qdrant_collection,
                    field_name=field,
                    field_schema=PayloadSchemaType.KEYWORD,
                )
            except Exception:
                pass
        self._qdrant_collection_checked = True

    async def start(self) -> None:
        """Connect to RabbitMQ and start consuming `ingest.jobs` (retries if broker warming up)."""
        self._stopping = False
        self._startup_task = asyncio.create_task(self._connect_and_consume())

    async def _connect_and_consume(self) -> None:
        backoff = 2.0
        while not self._stopping:
            try:
                self._connection = await get_rabbitmq_connection(self.rabbitmq_url)
                effective_prefetch = max(2, self.prefetch_count)
                self._channel, self._consumer_tag = await consume_ingest_jobs(
                    self.handle_job,
                    connection=self._connection,
                    prefetch_count=effective_prefetch,
                )
                logger.info(
                    "IngestionWorker connected to RabbitMQ and consuming ingest.jobs (prefetch=%d, embed_concurrency=1)",
                    effective_prefetch,
                )
                return
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(
                    "IngestionWorker RabbitMQ connection pending (%s). Retrying in %.1fs...",
                    exc,
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.5, 15.0)

    async def stop(self) -> None:
        """Stop consuming and close RabbitMQ resources gracefully."""
        self._stopping = True
        if self._startup_task and not self._startup_task.done():
            self._startup_task.cancel()
            try:
                await self._startup_task
            except asyncio.CancelledError:
                pass
        try:
            if self._channel and not self._channel.is_closed:
                if self._consumer_tag:
                    await self._channel.basic_cancel(self._consumer_tag)
                await self._channel.close()
        except Exception as exc:
            logger.debug("Worker channel close notice: %s", exc)
        try:
            if self._connection and not self._connection.is_closed:
                await self._connection.close()
        except Exception as exc:
            logger.debug("Worker connection close notice: %s", exc)

    async def is_healthy(self) -> bool:
        return await check_rabbitmq_health(self._connection, self.rabbitmq_url)

    async def _emit_event(
        self,
        document_id: str,
        filename: str,
        status: str,
        stage: str,
        text_ready: bool = False,
        chunks_processed: int = 0,
        total_chunks: int = 0,
        chunks_count: int = 0,
        error: Optional[str] = None,
    ) -> None:
        event = DocumentStatusEvent(
            document_id=document_id,
            filename=filename,
            status=status,  # type: ignore[arg-type]
            stage=stage,  # type: ignore[arg-type]
            text_ready=text_ready,
            chunks_processed=chunks_processed,
            total_chunks=total_chunks,
            chunks_count=chunks_count,
            error=error,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        try:
            await publish_status_event(
                event,
                connection=self._connection,
                rabbitmq_url=self.rabbitmq_url,
            )
        except Exception as exc:
            logger.warning(
                "Failed to publish status event for %s (%s): %s",
                document_id,
                status,
                exc,
            )

    async def _ensure_not_cancelled(self, document_id: str) -> None:
        store = self._get_store()
        if await asyncio.to_thread(store.is_cancelled, document_id):
            raise DocumentCancelledError(document_id)

    async def _cleanup_partial_artifacts(self, document_id: str) -> None:
        """Remove partial Qdrant points and SQLite rows on failure or cancellation."""
        try:
            client = self._get_qdrant_client()
            settings = get_settings()
            await asyncio.to_thread(
                client.delete,
                collection_name=settings.qdrant_collection,
                points_selector=Filter(
                    must=[FieldCondition(key="document_id", match=MatchValue(value=document_id))]
                ),
                wait=True,
            )
        except Exception as exc:
            logger.debug("Qdrant partial cleanup notice for %s: %s", document_id, exc)

        try:
            await asyncio.to_thread(delete_document_from_sqlite, document_id)
        except Exception as exc:
            logger.debug("SQLite partial cleanup notice for %s: %s", document_id, exc)

    async def process_job(self, job: IngestJobMessage) -> None:
        """Execute full 4-step ingestion pipeline for a claimed IngestJobMessage."""
        store = self._get_store()
        settings = get_settings()
        file_path = self.upload_dir / job.safe_filename

        # Step 1: Verify document wasn't deleted while waiting in queue
        await self._ensure_not_cancelled(job.document_id)

        if not file_path.exists():
            raise PermanentIngestionError(
                f"Uploaded file missing in Claim-Check storage: {job.safe_filename}"
            )

        await asyncio.to_thread(
            store.update_status,
            job.document_id,
            IngestionStatusEnum.PROCESSING.value,
        )

        # Step 2: Parse + OCR + chunk (or reuse persisted chunks on retry)
        chunks: list[dict] = []
        reused_parsed = False
        if job.retry_count > 0:
            has_full = await asyncio.to_thread(store.has_full_document, job.document_id)
            if has_full:
                chunks = await asyncio.to_thread(store.get_document_chunks, job.document_id)
                if chunks:
                    reused_parsed = True
                    logger.info(
                        "Retry job=%s doc=%s reusing %d persisted chunks (skipping OCR/parse).",
                        job.job_id,
                        job.document_id,
                        len(chunks),
                    )

        if not reused_parsed:
            await self._emit_event(
                document_id=job.document_id,
                filename=job.filename,
                status="processing",
                stage="parsing",
                text_ready=False,
            )

            async with self._parse_sem:
                if job.file_type == DocumentType.XLSX:
                    from excel_parser import parse_and_chunk_excel

                    text_pages, chunks = await asyncio.to_thread(
                        parse_and_chunk_excel,
                        file_path=str(file_path),
                        source_filename=job.filename,
                        chunk_chars=settings.excel_chunk_chars,
                        max_rows_per_sheet=settings.excel_max_rows_per_sheet,
                        max_cols=settings.excel_max_cols,
                        full_index_rows=settings.excel_full_index_rows,
                        max_chunks_per_file=settings.excel_max_chunks_per_file,
                        table_gap_rows=settings.excel_table_gap_rows,
                        sparse_threshold=settings.excel_sparse_threshold,
                    )
                else:
                    def _parse_and_chunk_sync() -> tuple[list[str], list[dict]]:
                        pages = list(parse_document(str(file_path), job.file_type.value))
                        if not pages:
                            raise PermanentIngestionError("No text extracted from document.")
                        parsed_chunks = chunk_document_pages(
                            pages=pages,
                            chunk_size=settings.chunk_size,
                            chunk_overlap=settings.chunk_overlap,
                            source_filename=job.filename,
                        )
                        return pages, parsed_chunks

                    text_pages, chunks = await asyncio.to_thread(_parse_and_chunk_sync)

            full_text = "\n\n".join(p.strip() for p in text_pages if p and p.strip())
            if not full_text:
                raise PermanentIngestionError("Extracted document text is empty.")

            await self._ensure_not_cancelled(job.document_id)

            actual_size = file_path.stat().st_size if file_path.exists() else job.file_size_bytes

            await asyncio.to_thread(
                store.save_full_document,
                document_id=job.document_id,
                filename=job.filename,
                full_text=full_text,
                page_count=len(text_pages),
                file_size_bytes=actual_size,
                file_type=job.file_type.value,
            )
            await asyncio.to_thread(
                store.save_document_chunks,
                document_id=job.document_id,
                filename=job.filename,
                chunks=chunks,
                embedding_model=settings.ollama_embed_model,
            )
            await asyncio.to_thread(
                save_document_full_and_chunks,
                document_id=job.document_id,
                filename=job.filename,
                full_text=full_text,
                page_count=len(text_pages),
                file_size_bytes=actual_size,
                file_type=job.file_type.value,
                chunks=chunks,
            )
            await asyncio.to_thread(
                store.update_progress,
                job.document_id,
                chunks_processed=0,
                total_chunks=len(chunks),
            )

        # Step 3: Emit text_ready=True immediately so full-text compare can proceed without waiting for vectors
        await self._emit_event(
            document_id=job.document_id,
            filename=job.filename,
            status="processing",
            stage="embedding",
            text_ready=True,
            chunks_processed=0,
            total_chunks=len(chunks),
        )

        # Step 4: Embed batches (1 at a time) -> upsert Qdrant -> mark completed -> emit done event
        async with self._embed_sem:
            await self._ensure_not_cancelled(job.document_id)
            client = self._get_qdrant_client()
            # Verify Qdrant reachability BEFORE burning Ollama CPU on embeddings
            await asyncio.to_thread(self._ensure_qdrant_collection)

            embed_client = self._get_embed_client()
            chunk_texts = [c["text"] for c in chunks]

            async def _on_embed_progress(done: int, total: int) -> None:
                await asyncio.to_thread(
                    store.update_progress,
                    job.document_id,
                    chunks_processed=done,
                    total_chunks=total,
                )
                await self._emit_event(
                    document_id=job.document_id,
                    filename=job.filename,
                    status="processing",
                    stage="embedding",
                    text_ready=True,
                    chunks_processed=done,
                    total_chunks=total,
                )

            embeddings = await embed_client.embed_batch(
                chunk_texts,
                batch_size=settings.embed_batch_size,
                on_progress=_on_embed_progress,
            )

            await self._ensure_not_cancelled(job.document_id)

            ingested_at = datetime.now(timezone.utc).isoformat()
            content_hash = job.content_hash or compute_file_hash(file_path.read_bytes())

            points: list[PointStruct] = []
            for i, c in enumerate(chunks):
                payload = {
                    "document_id": job.document_id,
                    "filename": job.filename,
                    "source": job.filename,
                    "chunk_index": c["chunk_index"],
                    "total_chunks": len(chunks),
                    "page": c.get("page", 0),
                    "heading": c.get("heading", ""),
                    "file_type": job.file_type.value,
                    "ingested_at": ingested_at,
                    "text": chunk_texts[i],
                    "content_hash": content_hash,
                }
                if "metadata" in c and isinstance(c["metadata"], dict):
                    for meta_k, meta_v in c["metadata"].items():
                        if meta_k not in payload:
                            payload[meta_k] = meta_v

                points.append(
                    PointStruct(
                        id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{job.document_id}_chunk_{c['chunk_index']}")),
                        vector=embeddings[i],
                        payload=payload,
                    )
                )

            qdrant_batch_size = 100
            for i in range(0, len(points), qdrant_batch_size):
                await self._ensure_not_cancelled(job.document_id)
                b_slice = slice(i, i + qdrant_batch_size)
                await asyncio.to_thread(
                    client.upsert,
                    collection_name=settings.qdrant_collection,
                    points=points[b_slice],
                    wait=True,
                )

        await self._ensure_not_cancelled(job.document_id)

        await asyncio.to_thread(store.mark_completed, job.document_id, len(chunks))
        await self._emit_event(
            document_id=job.document_id,
            filename=job.filename,
            status="completed",
            stage="done",
            text_ready=True,
            chunks_processed=len(chunks),
            total_chunks=len(chunks),
            chunks_count=len(chunks),
        )
        logger.info(
            "Worker completed job=%s document=%s (%s): %d chunks",
            job.job_id,
            job.document_id,
            job.filename,
            len(chunks),
        )

    async def handle_job(
        self,
        job: IngestJobMessage,
        raw_msg: AbstractIncomingMessage,
    ) -> None:
        """Consume wrapper implementing Retry TTL backoff vs DLQ routing and ack."""
        store = self._get_store()
        file_path = self.upload_dir / job.safe_filename

        try:
            await self.process_job(job)
            await raw_msg.ack()
        except DocumentCancelledError:
            logger.info("Job cancelled because document %s was deleted.", job.document_id)
            await self._cleanup_partial_artifacts(job.document_id)
            if file_path.exists():
                await asyncio.to_thread(file_path.unlink, missing_ok=True)
            await self._emit_event(
                document_id=job.document_id,
                filename=job.filename,
                status="cancelled",
                stage="done",
            )
            await raw_msg.ack()
        except Exception as exc:
            err_msg = str(exc) or type(exc).__name__
            transient = _is_transient_error(exc)

            if transient and job.retry_count < self.max_retries:
                delay_ms = RETRY_BACKOFF_MS[min(job.retry_count, len(RETRY_BACKOFF_MS) - 1)]
                next_job = job.model_copy(update={"retry_count": job.retry_count + 1})
                logger.warning(
                    "Transient error on job=%s doc=%s (attempt %d/%d): %s. Retrying in %dms",
                    job.job_id,
                    job.document_id,
                    job.retry_count + 1,
                    self.max_retries,
                    err_msg,
                    delay_ms,
                )
                try:
                    await publish_retry_job(
                        next_job,
                        delay_ms=delay_ms,
                        connection=self._connection,
                        rabbitmq_url=self.rabbitmq_url,
                    )
                    await asyncio.to_thread(
                        store.update_status,
                        job.document_id,
                        IngestionStatusEnum.PENDING.value,
                        f"Retrying ({next_job.retry_count}/{self.max_retries}): {err_msg}",
                    )
                    await raw_msg.ack()
                    return
                except Exception as retry_pub_err:
                    logger.error(
                        "Failed to enqueue retry for doc=%s: %s",
                        job.document_id,
                        retry_pub_err,
                    )

            logger.error(
                "Permanent/exhausted failure on job=%s doc=%s (retry=%d/%d, transient=%s): %s",
                job.job_id,
                job.document_id,
                job.retry_count,
                self.max_retries,
                transient,
                err_msg,
                exc_info=True,
            )
            await self._cleanup_partial_artifacts(job.document_id)
            await asyncio.to_thread(store.mark_failed, job.document_id, err_msg)
            try:
                await publish_dlq_job(
                    job,
                    error=err_msg,
                    connection=self._connection,
                    rabbitmq_url=self.rabbitmq_url,
                )
            except Exception as dlq_err:
                logger.error("Failed to publish DLQ record for doc=%s: %s", job.document_id, dlq_err)

            await self._emit_event(
                document_id=job.document_id,
                filename=job.filename,
                status="failed",
                stage="error",
                error=err_msg,
            )
            await raw_msg.ack()
