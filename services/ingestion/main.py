"""Document Ingestion Service — Runs RabbitMQ IngestionWorker and thin HTTP API.

Supports: PDF, DOCX, PPTX, XLSX, TXT, Markdown.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import (
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse
from qdrant_client.models import FieldCondition, Filter, MatchValue

# Add parent directory for shared imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from shared.config import Settings, get_settings
from shared.file_validation import (
    ALLOWED_EXTENSIONS,
    compute_file_hash,
    get_upload_dir,
    validate_file_extension,
    validate_magic_bytes,
)
from shared.logging_config import RequestLoggingMiddleware, setup_logging
from shared.messaging import (
    DocumentStatusEvent,
    IngestJobMessage,
    check_rabbitmq_health,
    publish_ingest_job,
    publish_status_event,
)
from shared.models import (
    DocumentListResponse,
    DocumentType,
    DocumentUploadResponse,
    IngestionStatus,
    IngestionStatusEnum,
    ServiceHealth,
)
from shared.security import SecurityHeadersMiddleware
from shared.sqlite_db import (
    delete_document_from_sqlite,
    get_sqlite_connection,
)
from shared.state_store import get_state_store

from orphan_cleanup import run_orphan_cleanup
from worker import IngestionWorker

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

setup_logging("ingestion", os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

UPLOAD_DIR = get_upload_dir()
_worker: Optional[IngestionWorker] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _worker
    # 1. Initialize PostgreSQL state store tables & partial indices
    store = get_state_store()
    await asyncio.to_thread(store.init_db)

    # 2. Mark any dangling/interrupted tasks from previous crash as failed
    await asyncio.to_thread(store.clean_interrupted_tasks, grace_minutes=10)

    # 3. Backfill document metadata from Qdrant into PostgreSQL if missing
    await asyncio.to_thread(_backfill_from_qdrant)

    # 4. Start RabbitMQ IngestionWorker
    _worker = IngestionWorker()
    await _worker.start()
    yield
    if _worker is not None:
        await _worker.stop()


app = FastAPI(
    title="Document Ingestion Service",
    version="0.1.0",
    docs_url="/ingest/docs",
    openapi_url="/ingest/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(RequestLoggingMiddleware, service_name="ingestion")
app.add_middleware(SecurityHeadersMiddleware)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_qdrant_client():
    """Get Qdrant client."""
    from qdrant_client import QdrantClient

    settings = get_settings()
    return QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key)


_qdrant_collection_checked = False


def _ensure_collection():
    """Ensure Qdrant collection and payload indexes exist."""
    global _qdrant_collection_checked
    if not _qdrant_collection_checked:
        client = _get_qdrant_client()
        settings = get_settings()
        from qdrant_client.models import Distance, PayloadSchemaType, VectorParams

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

        _qdrant_collection_checked = True


async def _publish_status_event_safe(
    document_id: str,
    filename: str,
    status_val: str,
    stage: str = "queued",
    chunks_count: int = 0,
    error: str | None = None,
) -> None:
    """Publish status event via RabbitMQ rag.events (best-effort)."""
    try:
        conn = _worker._connection if _worker is not None else None
        await publish_status_event(
            DocumentStatusEvent(
                document_id=document_id,
                filename=filename,
                status=status_val,  # type: ignore[arg-type]
                stage=stage,  # type: ignore[arg-type]
                chunks_count=chunks_count,
                error=error,
                timestamp=datetime.now(timezone.utc).isoformat(),
            ),
            connection=conn,
        )
    except Exception as err:
        logger.warning("Failed to publish RabbitMQ event for %s: %s", document_id, err)


def _backfill_from_qdrant() -> None:
    """Backfill document metadata from Qdrant into PostgreSQL if missing."""
    try:
        store = get_state_store()
        existing_docs = {d.document_id for d in store.list_documents()}

        client = _get_qdrant_client()
        settings = get_settings()
        _ensure_collection()

        offset = None
        doc_groups: dict[str, str] = {}
        doc_hashes: dict[str, str] = {}

        while True:
            points, offset = client.scroll(
                collection_name=settings.qdrant_collection,
                limit=1000,
                with_payload=True,
                with_vectors=False,
                offset=offset,
            )

            for point in points:
                meta = point.payload
                if not meta or "document_id" not in meta:
                    continue
                doc_id = meta["document_id"]
                filename = meta.get("filename")
                if doc_id and filename:
                    doc_groups[doc_id] = filename
                    if meta.get("content_hash"):
                        doc_hashes[doc_id] = meta["content_hash"]

            if offset is None:
                break

        backfilled_count = 0
        for doc_id, filename in doc_groups.items():
            if doc_id in existing_docs:
                continue

            ext = Path(filename).suffix.lower()
            file_path = UPLOAD_DIR / f"{doc_id}{ext}"
            doc_filter = Filter(
                must=[FieldCondition(key="document_id", match=MatchValue(value=doc_id))]
            )

            content_hash = doc_hashes.get(doc_id)
            if not content_hash and file_path.exists():
                content_hash = compute_file_hash(file_path.read_bytes())
                client.set_payload(
                    collection_name=settings.qdrant_collection,
                    payload={"content_hash": content_hash},
                    points=doc_filter,
                )

            size_bytes = 0
            created_at = datetime.now(timezone.utc)
            if file_path.exists():
                size_bytes = file_path.stat().st_size
                created_at = datetime.fromtimestamp(file_path.stat().st_mtime, tz=timezone.utc)

            count_result = client.count(
                collection_name=settings.qdrant_collection,
                count_filter=Filter(
                    must=[FieldCondition(key="document_id", match=MatchValue(value=doc_id))]
                ),
            )
            chunk_count = count_result.count
            doc_type = ALLOWED_EXTENSIONS.get(ext, DocumentType.TXT)

            store.upsert_reconstructed_document(
                document_id=doc_id,
                filename=filename,
                file_type=doc_type.value,
                file_size_bytes=size_bytes,
                content_hash=content_hash or f"legacy_{doc_id}",
                chunk_count=chunk_count,
                created_at=created_at,
            )
            backfilled_count += 1

        if backfilled_count > 0:
            logger.info(
                "Successfully backfilled metadata for %d documents from Qdrant into PostgreSQL.",
                backfilled_count,
            )
    except Exception as e:
        logger.error("Failed to backfill document metadata from Qdrant: %s", str(e))


def _check_existing_clean_document(store, content_hash: str, ext: str):
    """Verify whether a duplicate content_hash already has valid storage contents."""
    existing = store.get_document_by_hash(content_hash)
    if not existing or existing.status == IngestionStatusEnum.FAILED:
        return None

    # If still pending/processing in queue, reuse existing document_id cleanly
    if existing.status in (IngestionStatusEnum.PENDING, IngestionStatusEnum.PROCESSING):
        return existing

    in_storage = store.has_full_document(existing.document_id)
    if not in_storage:
        conn = get_sqlite_connection()
        try:
            cur = conn.execute(
                "SELECT 1 FROM full_documents WHERE document_id = ?",
                (existing.document_id,),
            )
            in_storage = cur.fetchone() is not None
        finally:
            conn.close()

    if in_storage and ext.lower() == ".pdf":
        try:
            docs = store.get_full_documents([existing.document_id])
            if docs:
                txt = docs[0].get("full_text") or ""
                pages = docs[0].get("page_count") or 1
                if pages > 1 and len(txt.strip()) < 500:
                    logger.warning(
                        "Existing document %s in storage is incomplete/corrupted (pages=%d, chars=%d). Bypassing cache.",
                        existing.document_id,
                        pages,
                        len(txt.strip()),
                    )
                    return None
        except Exception:
            pass

    return existing if in_storage else None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.post("/ingest/upload", response_model=DocumentUploadResponse)
async def upload_document(
    file: UploadFile = File(...),
    settings: Settings = Depends(get_settings),
):
    """Thin backward-compatible endpoint: validate, claim, save file, and enqueue to RabbitMQ."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided.")

    doc_type = validate_file_extension(file.filename)
    content = await file.read()
    if len(content) > settings.max_upload_size_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large. Maximum size: {settings.max_upload_size_mb}MB.",
        )
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Empty file uploaded.")

    ext = Path(file.filename).suffix.lower()
    if not validate_magic_bytes(content, ext):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File content does not match its extension. Possible file type mismatch.",
        )

    content_hash = compute_file_hash(content)
    store = get_state_store()

    existing = await asyncio.to_thread(_check_existing_clean_document, store, content_hash, ext)
    if existing:
        logger.info(
            "Duplicate upload '%s' -> reuse document %s",
            file.filename,
            existing.document_id,
        )
        return DocumentUploadResponse(
            document_id=existing.document_id,
            filename=existing.filename,
            status=existing.status,
            message="Document already exists and was reused.",
        )

    document_id = str(uuid.uuid4())
    safe_filename = f"{document_id}{ext}"
    file_path = UPLOAD_DIR / safe_filename
    await asyncio.to_thread(file_path.write_bytes, content)

    doc_info, is_new = await asyncio.to_thread(
        store.claim_document,
        document_id=document_id,
        filename=file.filename,
        doc_type=doc_type.value,
        file_size_bytes=len(content),
        content_hash=content_hash,
        status=IngestionStatusEnum.PENDING.value,
    )
    if not is_new:
        await asyncio.to_thread(file_path.unlink, missing_ok=True)
        return DocumentUploadResponse(
            document_id=doc_info.document_id,
            filename=doc_info.filename,
            status=doc_info.status,
            message="Concurrent duplicate upload reused.",
        )

    job = IngestJobMessage(
        job_id=str(uuid.uuid4()),
        document_id=document_id,
        filename=file.filename,
        safe_filename=safe_filename,
        file_type=doc_type,
        file_size_bytes=len(content),
        content_hash=content_hash,
        source="upload",
        priority=9,
        retry_count=0,
        enqueued_at=datetime.now(timezone.utc).isoformat(),
    )
    try:
        conn = _worker._connection if _worker is not None else None
        await publish_ingest_job(job, connection=conn)
    except Exception as exc:
        logger.error("Failed to enqueue job for %s: %s", document_id, exc)
        await asyncio.to_thread(store.delete_document, document_id)
        await asyncio.to_thread(file_path.unlink, missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to enqueue ingestion job to RabbitMQ.",
        )

    await _publish_status_event_safe(
        document_id=document_id,
        filename=file.filename,
        status_val="pending",
        stage="queued",
    )

    resp = DocumentUploadResponse(
        document_id=document_id,
        filename=file.filename,
        status=IngestionStatusEnum.PENDING,
        message="Document received and queued for processing.",
    )
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=resp.model_dump(mode="json"))


@app.get("/ingest/documents", response_model=DocumentListResponse)
async def list_documents():
    """List all indexed documents."""
    docs = await asyncio.to_thread(get_state_store().list_documents)
    return DocumentListResponse(documents=docs, total=len(docs))


@app.get("/ingest/documents/{document_id}/status", response_model=IngestionStatus)
async def get_ingestion_status(document_id: str):
    """Get the ingestion status for a document."""
    task = await asyncio.to_thread(get_state_store().get_task_status, document_id)
    if not task:
        raise HTTPException(status_code=404, detail="Document not found.")
    return task


@app.delete("/ingest/documents/{document_id}")
async def delete_document(document_id: str):
    """Delete a document and its embeddings from the vector store."""
    store = get_state_store()
    doc_info = await asyncio.to_thread(store.delete_document, document_id)
    if not doc_info:
        raise HTTPException(status_code=404, detail="Document not found.")

    try:
        client = _get_qdrant_client()
        settings = get_settings()
        await asyncio.to_thread(
            client.delete,
            collection_name=settings.qdrant_collection,
            points_selector=Filter(
                must=[FieldCondition(key="document_id", match=MatchValue(value=document_id))]
            ),
        )
        logger.info("Deleted chunks for document %s from Qdrant", document_id)
    except Exception as e:
        logger.error("Failed to delete from Qdrant: %s", str(e))

    try:
        await asyncio.to_thread(delete_document_from_sqlite, document_id)
    except Exception as e:
        logger.error("Failed to delete from SQLite: %s", str(e))

    ext = f".{doc_info.file_type.value}"
    file_path = UPLOAD_DIR / f"{document_id}{ext}"
    if file_path.exists():
        await asyncio.to_thread(file_path.unlink, missing_ok=True)

    await _publish_status_event_safe(
        document_id=document_id,
        filename=doc_info.filename,
        status_val="cancelled",
        stage="done",
    )
    return JSONResponse(content={"message": "Document deleted successfully."})


_cleanup_lock = asyncio.Lock()


def _is_processing(doc_id: str) -> bool:
    task = get_state_store().get_task_status(doc_id)
    return task is not None and task.status in (
        IngestionStatusEnum.PENDING,
        IngestionStatusEnum.PROCESSING,
    )


@app.post("/ingest/internal/cleanup")
async def cleanup_orphans(
    dry_run: bool = True,
    grace_hours: int = Query(default=24, ge=6, le=720),
    max_delete: int = Query(default=50, ge=1, le=1000),
    x_internal_service_key: str = Header(default=""),
):
    """Dọn dữ liệu mồ côi giữa Qdrant, SQLite và uploaded_docs."""
    settings = get_settings()
    expected_key = settings.internal_service_key or ""

    if not expected_key or not hmac.compare_digest(
        x_internal_service_key, expected_key
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    if _cleanup_lock.locked():
        raise HTTPException(status_code=409, detail="Cleanup is already running.")

    async with _cleanup_lock:
        report = await asyncio.to_thread(
            run_orphan_cleanup,
            qdrant_client=_get_qdrant_client(),
            collection=settings.qdrant_collection,
            upload_dir=UPLOAD_DIR,
            is_processing=_is_processing,
            dry_run=dry_run,
            grace_hours=grace_hours,
            max_delete=max_delete,
        )

    store = get_state_store()
    for doc_id in report.deleted_ids:
        await asyncio.to_thread(store.delete_document, doc_id)

    return asdict(report)


@app.get("/ingest/health", response_model=ServiceHealth)
async def health_check():
    """Health check endpoint checking Qdrant, PostgreSQL, and RabbitMQ."""
    from sqlalchemy import text

    def _check_qdrant() -> bool:
        try:
            client = _get_qdrant_client()
            client.get_collections()
            return True
        except Exception:
            return False

    def _check_db() -> bool:
        try:
            with get_state_store().engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    def _check_ollama_models() -> tuple[bool, str]:
        settings = get_settings()
        required_models = {
            settings.ollama_embed_model,
            *([settings.ollama_vision_model] if settings.ollama_vision_model else []),
        }
        try:
            response = httpx.get(
                f"{settings.ollama_host.rstrip('/')}/api/tags",
                timeout=10.0,
            )
            response.raise_for_status()
            model_names = {
                model.get("name")
                for model in response.json().get("models", [])
                if isinstance(model, dict) and model.get("name")
            }
            missing = [
                model
                for model in sorted(required_models)
                if model not in model_names
                and not (
                    ":" not in model
                    and f"{model}:latest" in model_names
                )
            ]
            return not missing, ", ".join(missing)
        except Exception:
            return False, ", ".join(sorted(required_models))

    async def _check_mq() -> bool:
        if _worker is not None:
            return await _worker.is_healthy()
        return await check_rabbitmq_health()

    qdrant_ok, db_ok, models_ok, mq_ok = await asyncio.gather(
        asyncio.to_thread(_check_qdrant),
        asyncio.to_thread(_check_db),
        asyncio.to_thread(_check_ollama_models),
        _check_mq(),
    )
    ollama_models_ok, missing_models = models_ok

    all_ok = qdrant_ok and db_ok and mq_ok and ollama_models_ok
    details = (
        f"Qdrant: {'connected' if qdrant_ok else 'unavailable'} | "
        f"DB: {'connected' if db_ok else 'unavailable'} | "
        f"RabbitMQ: {'connected' if mq_ok else 'unavailable'} | "
        f"Ollama models: {'ready' if ollama_models_ok else f'missing {missing_models}'}"
    )

    if not all_ok:
        raise HTTPException(status_code=503, detail=details)

    return ServiceHealth(
        service="ingestion",
        status="healthy",
        version="0.1.0",
        details=details,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8001)
