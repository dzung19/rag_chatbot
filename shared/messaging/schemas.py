"""Pydantic message schemas for RabbitMQ event-driven ingestion."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from shared.models import DocumentType


class IngestJobMessage(BaseModel):
    """Command message published to `rag.commands` for asynchronous document ingestion."""

    job_id: str
    document_id: str
    filename: str
    safe_filename: str  # "<document_id>.<ext>" in /app/uploaded_docs
    file_type: DocumentType
    file_size_bytes: int
    content_hash: str
    source: Literal["upload", "onedrive", "local_sync"] = "upload"
    priority: int = Field(default=9, ge=1, le=10)
    retry_count: int = 0
    request_id: str | None = None
    enqueued_at: str


class DocumentStatusEvent(BaseModel):
    """Domain event published to `rag.events` when document ingestion state changes."""

    document_id: str
    filename: str
    status: Literal["pending", "processing", "completed", "failed", "cancelled"]
    stage: Literal["queued", "parsing", "embedding", "done", "error"] = "queued"
    text_ready: bool = False
    chunks_processed: int = 0
    total_chunks: int = 0
    chunks_count: int = 0
    error: str | None = None
    timestamp: str
