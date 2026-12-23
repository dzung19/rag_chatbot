"""OneDrive/SharePoint Connector Service — Phase 2 (RabbitMQ Producer).

Crawls documents from OneDrive/SharePoint (or configured Local directory),
checks SHA-256 deduplication against StateStore, writes new/changed files
to the Claim-Check volume, and publishes low-priority jobs (priority=2) to RabbitMQ.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from shared.config import get_settings
from shared.file_validation import (
    ALLOWED_EXTENSIONS,
    compute_file_hash,
    get_upload_dir,
    validate_magic_bytes,
)
from shared.logging_config import RequestLoggingMiddleware, setup_logging
from shared.messaging import (
    DocumentStatusEvent,
    IngestJobMessage,
    check_rabbitmq_health,
    get_rabbitmq_connection,
    publish_ingest_job,
    publish_status_event,
)
from shared.models import IngestionStatusEnum, ServiceHealth
from shared.security import SecurityHeadersMiddleware
from shared.state_store import get_state_store

from graph_client import GraphClient

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

setup_logging("onedrive_connector", os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

# State
_sync_status: dict = {
    "status": "idle",
    "last_sync": None,
    "files_synced": 0,
    "files_enqueued": 0,
    "files_skipped_unchanged": 0,
    "errors": 0,
    "is_running": False,
}

SUPPORTED_EXTENSIONS = set(ALLOWED_EXTENSIONS.keys())
UPLOAD_DIR = get_upload_dir()
_mq_connection = None

app = FastAPI(
    title="OneDrive Connector Service",
    version="0.1.0",
    docs_url="/onedrive/docs",
    openapi_url="/onedrive/openapi.json",
)

app.add_middleware(RequestLoggingMiddleware, service_name="onedrive_connector")
app.add_middleware(SecurityHeadersMiddleware)

scheduler = AsyncIOScheduler()


# ---------------------------------------------------------------------------
# Core Logic
# ---------------------------------------------------------------------------


def _dispatch_coroutine_sync(coro, loop: Optional[asyncio.AbstractEventLoop]) -> None:
    """Run an async coroutine safely from a worker thread."""
    if loop is not None and loop.is_running():
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        fut.result(timeout=20.0)
    else:
        asyncio.run(coro)


def _enqueue_sync_file(
    display_name: str,
    content: bytes,
    source_name: str,
    loop: Optional[asyncio.AbstractEventLoop],
) -> None:
    """Validate, deduplicate by SHA-256, claim, save file, and publish priority=2 job."""
    settings = get_settings()
    ext = Path(display_name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        logger.debug("Skipping unsupported extension: %s", display_name)
        return

    if not content:
        logger.warning("Skipping empty file: %s", display_name)
        return

    if len(content) > settings.max_upload_size_bytes:
        raise ValueError(
            f"File exceeds max_upload_size_mb ({settings.max_upload_size_mb}MB): {display_name}"
        )

    if not validate_magic_bytes(content, ext):
        raise ValueError(f"Magic bytes mismatch for extension {ext}: {display_name}")

    doc_type = ALLOWED_EXTENSIONS[ext]
    content_hash = compute_file_hash(content)
    store = get_state_store()

    existing = store.get_document_by_hash(content_hash)
    if existing and existing.status != IngestionStatusEnum.FAILED:
        _sync_status["files_skipped_unchanged"] += 1
        logger.debug(
            "Skipping unchanged sync file '%s' (already %s as %s)",
            display_name,
            existing.status.value,
            existing.document_id,
        )
        return

    document_id = str(uuid.uuid4())
    safe_filename = f"{document_id}{ext}"
    target_path = UPLOAD_DIR / safe_filename
    target_path.write_bytes(content)

    doc_info, is_new = store.claim_document(
        document_id=document_id,
        filename=display_name,
        doc_type=doc_type.value,
        file_size_bytes=len(content),
        content_hash=content_hash,
        status=IngestionStatusEnum.PENDING.value,
    )
    if not is_new:
        target_path.unlink(missing_ok=True)
        _sync_status["files_skipped_unchanged"] += 1
        return

    job = IngestJobMessage(
        job_id=str(uuid.uuid4()),
        document_id=document_id,
        filename=display_name,
        safe_filename=safe_filename,
        file_type=doc_type,
        file_size_bytes=len(content),
        content_hash=content_hash,
        source=source_name,  # type: ignore[arg-type]
        priority=2,  # Low priority so interactive user uploads (priority=9) jump ahead
        retry_count=0,
        enqueued_at=datetime.now(timezone.utc).isoformat(),
    )

    try:
        conn = _mq_connection if (_mq_connection and not _mq_connection.is_closed) else None
        _dispatch_coroutine_sync(publish_ingest_job(job, connection=conn), loop)
        try:
            _dispatch_coroutine_sync(
                publish_status_event(
                    DocumentStatusEvent(
                        document_id=document_id,
                        filename=display_name,
                        status="pending",
                        stage="queued",
                        timestamp=datetime.now(timezone.utc).isoformat(),
                    ),
                    connection=conn,
                ),
                loop,
            )
        except Exception:
            pass
    except Exception:
        store.delete_document(document_id)
        target_path.unlink(missing_ok=True)
        raise

    _sync_status["files_enqueued"] += 1
    _sync_status["files_synced"] += 1
    logger.info(
        "Enqueued sync file '%s' as document_id=%s (priority=2, source=%s)",
        display_name,
        document_id,
        source_name,
    )


def _run_sync_blocking(loop: Optional[asyncio.AbstractEventLoop]) -> None:
    """Synchronous implementation of the sync process using either local path or O365."""
    settings = get_settings()

    if settings.sync_source_type == "local":
        paths_to_sync = settings.local_sync_paths_list
        if not paths_to_sync:
            raise Exception("No local sync paths configured.")

        for base_path in paths_to_sync:
            if not os.path.exists(base_path):
                logger.error("Local sync path is invalid or does not exist, skipping: %s", base_path)
                continue

            logger.info("Starting Local Sync from %s...", base_path)

            for root, _, files in os.walk(base_path):
                for filename in files:
                    ext = Path(filename).suffix.lower()
                    if ext not in SUPPORTED_EXTENSIONS:
                        continue

                    file_path = os.path.join(root, filename)
                    try:
                        rel_path = os.path.relpath(file_path, base_path)
                        display_name = rel_path.replace("\\", "/")
                    except ValueError:
                        display_name = filename

                    try:
                        with open(file_path, "rb") as f:
                            content = f.read()
                        _enqueue_sync_file(display_name, content, "local_sync", loop)
                    except Exception as e:
                        logger.error("Failed to sync file %s: %s", display_name, str(e))
                        _sync_status["errors"] += 1
    else:
        if not settings.azure_tenant_id or not settings.azure_client_id or not settings.azure_client_secret:
            raise Exception("Azure AD credentials not configured.")

        try:
            graph_client = GraphClient(
                tenant_id=settings.azure_tenant_id,
                client_id=settings.azure_client_id,
                client_secret=settings.azure_client_secret,
            )
        except ValueError as e:
            logger.error(str(e))
            raise

        if not graph_client.is_authenticated:
            raise Exception("O365_AUTH_REQUIRED")

        logger.info("Starting SharePoint sync (O365)...")

        site = graph_client.get_site(
            domain=settings.sharepoint_domain,
            site_path=settings.sharepoint_site_path,
        )
        drive = graph_client.get_drive(
            site=site,
            drive_name=settings.sharepoint_drive_name,
        )

        for filename, content in graph_client.walk_drive_files(folder=drive.get_root_folder()):
            ext = Path(filename).suffix.lower()
            if ext not in SUPPORTED_EXTENSIONS:
                logger.debug("Skipping unsupported file: %s", filename)
                continue

            try:
                _enqueue_sync_file(filename, content, "onedrive", loop)
            except Exception as e:
                logger.error("Failed to sync file %s: %s", filename, str(e))
                _sync_status["errors"] += 1

        graph_client.close()


async def _perform_sync() -> None:
    """Background task to perform the actual sync operation."""
    if _sync_status["is_running"]:
        logger.warning("Sync already running. Skipping this trigger.")
        return

    _sync_status["is_running"] = True
    _sync_status["status"] = "syncing"
    _sync_status["files_synced"] = 0
    _sync_status["files_enqueued"] = 0
    _sync_status["files_skipped_unchanged"] = 0
    _sync_status["errors"] = 0

    loop = asyncio.get_running_loop()

    try:
        await asyncio.to_thread(_run_sync_blocking, loop)

        _sync_status["status"] = "success"
        _sync_status["last_sync"] = datetime.now(timezone.utc).isoformat()
        logger.info(
            "Sync completed: enqueued=%d, skipped_unchanged=%d, errors=%d",
            _sync_status["files_enqueued"],
            _sync_status["files_skipped_unchanged"],
            _sync_status["errors"],
        )
    except Exception as e:
        err_msg = str(e)
        logger.exception("Sync failed: %s", err_msg)
        _sync_status["status"] = "failed"
        if "O365_AUTH_REQUIRED" in err_msg:
            _sync_status["error_code"] = "O365_AUTH_REQUIRED"
    finally:
        _sync_status["is_running"] = False


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _mq_connection
    try:
        await asyncio.to_thread(get_state_store().init_db)
    except Exception as exc:
        logger.warning("OneDrive connector StateStore init_db notice: %s", exc)

    try:
        _mq_connection = await get_rabbitmq_connection()
        logger.info("OneDrive connector connected to RabbitMQ.")
    except Exception as exc:
        logger.warning("OneDrive connector RabbitMQ connection notice: %s", exc)

    scheduler.add_job(
        _perform_sync,
        CronTrigger(day_of_week="fri", hour=2, minute=0),
        id="friday_sync",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("Started background scheduler for weekly Friday syncs.")

    yield

    scheduler.shutdown()
    if _mq_connection and not _mq_connection.is_closed:
        try:
            await _mq_connection.close()
        except Exception:
            pass
    logger.info("Stopped background scheduler.")


app.router.lifespan_context = lifespan


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.post("/onedrive/sync")
async def trigger_sync(background_tasks: BackgroundTasks):
    """Trigger a manual sync from OneDrive/SharePoint."""
    if _sync_status["is_running"]:
        raise HTTPException(status_code=409, detail="A sync is already in progress.")

    settings = get_settings()
    if settings.sync_source_type == "azure":
        if settings.azure_tenant_id and settings.azure_client_id and settings.azure_client_secret:
            graph_client = GraphClient(
                tenant_id=settings.azure_tenant_id,
                client_id=settings.azure_client_id,
                client_secret=settings.azure_client_secret,
            )
            if not graph_client.is_authenticated:
                raise HTTPException(status_code=401, detail="O365_AUTH_REQUIRED")

    background_tasks.add_task(_perform_sync)
    return {"message": "Sync started in the background."}


@app.get("/onedrive/status")
async def sync_status():
    """Get the status of the last sync operation."""
    return _sync_status


REDIRECT_URI = "http://localhost:8000/api/v1/onedrive/callback"


@app.get("/onedrive/auth-url")
async def get_auth_url():
    """Get the Microsoft login URL."""
    settings = get_settings()
    graph_client = GraphClient(
        tenant_id=settings.azure_tenant_id,
        client_id=settings.azure_client_id,
        client_secret=settings.azure_client_secret,
    )
    url = graph_client.get_auth_url(redirect_uri=REDIRECT_URI)
    return {"url": url}


@app.get("/onedrive/callback")
async def auth_callback(request: Request):
    """Handle the OAuth callback from Microsoft."""
    settings = get_settings()
    graph_client = GraphClient(
        tenant_id=settings.azure_tenant_id,
        client_id=settings.azure_client_id,
        client_secret=settings.azure_client_secret,
    )
    current_url = str(request.url)
    success = graph_client.process_auth_callback(current_url=current_url, redirect_uri=REDIRECT_URI)

    if success:
        return RedirectResponse(url="http://localhost:3000/")
    raise HTTPException(status_code=400, detail="Failed to authenticate with O365.")


@app.get("/onedrive/health", response_model=ServiceHealth)
async def health_check():
    """Health check endpoint."""
    mq_ok = await check_rabbitmq_health(_mq_connection)
    return ServiceHealth(
        service="onedrive_connector",
        status="healthy" if mq_ok else "degraded",
        version="0.1.0",
        details=f"Scheduler: active | RabbitMQ: {'connected' if mq_ok else 'unavailable'}",
    )
