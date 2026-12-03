"""Shared file validation, hashing, and Claim-Check storage helpers."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from fastapi import HTTPException, status

from shared.models import DocumentType

ALLOWED_EXTENSIONS: dict[str, DocumentType] = {
    ".pdf": DocumentType.PDF,
    ".docx": DocumentType.DOCX,
    ".pptx": DocumentType.PPTX,
    ".xlsx": DocumentType.XLSX,
    ".txt": DocumentType.TXT,
    ".md": DocumentType.MD,
}

MAGIC_BYTES: dict[str, list[bytes]] = {
    ".pdf": [b"%PDF"],
    ".docx": [b"PK\x03\x04"],
    ".pptx": [b"PK\x03\x04"],
    ".xlsx": [b"PK\x03\x04"],
}


def get_upload_dir() -> Path:
    """Resolve and ensure the shared Claim-Check directory for uploaded files."""
    env_dir = os.environ.get("UPLOAD_DIR")
    if env_dir:
        p = Path(env_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    try:
        if os.name != "nt":
            p = Path("/app/uploaded_docs")
            p.mkdir(parents=True, exist_ok=True)
            return p
    except Exception:
        pass

    p = Path(__file__).resolve().parent.parent / "uploaded_docs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def validate_file_extension(filename: str) -> DocumentType:
    """Validate file extension against allow-list."""
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type: {ext}. Allowed: {list(ALLOWED_EXTENSIONS.keys())}",
        )
    return ALLOWED_EXTENSIONS[ext]


def validate_magic_bytes(content: bytes, extension: str) -> bool:
    """Validate file content matches expected magic bytes."""
    ext = extension.lower()
    if ext not in MAGIC_BYTES:
        return True
    return any(content.startswith(magic) for magic in MAGIC_BYTES[ext])


def compute_file_hash(content: bytes) -> str:
    """Compute SHA-256 hex digest for document content deduplication."""
    return hashlib.sha256(content).hexdigest()
