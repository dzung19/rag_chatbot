"""Backward-compatible re-export of shared.state_store."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from shared.state_store import (  # noqa: F401,E402
    Base,
    DocumentChunk,
    FullDocument,
    IngestionDocument,
    StateStore,
    get_state_store,
)

__all__ = [
    "Base",
    "DocumentChunk",
    "FullDocument",
    "IngestionDocument",
    "StateStore",
    "get_state_store",
]
