"""Automated verification tests for Phase 1 RabbitMQ Event-Driven Ingestion."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "services" / "ingestion"))


def _install_missing_third_party_stubs() -> None:
    """Provide minimal stubs ONLY if optional third-party packages are absent on host."""
    if importlib.util.find_spec("pydantic") is None and "pydantic" not in sys.modules:
        pyd = types.ModuleType("pydantic")

        class BaseModel:
            def __init__(self, **kwargs):
                for k, v in kwargs.items():
                    setattr(self, k, v)
                # Apply defaults declared as class annotations/attributes if missing
                for attr_name in getattr(self, "__annotations__", {}):
                    if not hasattr(self, attr_name):
                        default = getattr(type(self), attr_name, None)
                        if isinstance(default, _FieldInfo):
                            val = default.default_factory() if default.default_factory else default.default
                            setattr(self, attr_name, val)
                        elif attr_name in type(self).__dict__:
                            setattr(self, attr_name, type(self).__dict__[attr_name])
                        else:
                            setattr(self, attr_name, None)

            def model_dump(self, mode=None):
                res = {}
                for k, v in self.__dict__.items():
                    if hasattr(v, "value"):
                        res[k] = v.value
                    else:
                        res[k] = v
                return res

            def model_dump_json(self):
                return json.dumps(self.model_dump())

            @classmethod
            def model_validate(cls, data):
                return cls(**data)

            def model_copy(self, update=None):
                d = self.model_dump()
                if update:
                    d.update(update)
                return type(self)(**d)

        class _FieldInfo:
            def __init__(self, default=None, default_factory=None, **kwargs):
                self.default = default
                self.default_factory = default_factory

        def Field(default=None, default_factory=None, **kwargs):
            if default is ...:
                default = None
            return _FieldInfo(default=default, default_factory=default_factory)

        pyd.BaseModel = BaseModel
        pyd.Field = Field
        sys.modules["pydantic"] = pyd

    if importlib.util.find_spec("pydantic_settings") is None and "pydantic_settings" not in sys.modules:
        ps = types.ModuleType("pydantic_settings")
        from pydantic import BaseModel

        class BaseSettings(BaseModel):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                # Populate defaults from class attributes not overridden
                for k, v in type(self).__dict__.items():
                    if not k.startswith("_") and not callable(v) and not isinstance(v, property):
                        if not hasattr(self, k):
                            setattr(self, k, v)

        ps.BaseSettings = BaseSettings
        sys.modules["pydantic_settings"] = ps

    if importlib.util.find_spec("fastapi") is None and "fastapi" not in sys.modules:
        fa = types.ModuleType("fastapi")

        class HTTPException(Exception):
            def __init__(self, status_code=400, detail=""):
                self.status_code = status_code
                self.detail = detail
                super().__init__(detail)

        class status:
            HTTP_400_BAD_REQUEST = 400
            HTTP_413_REQUEST_ENTITY_TOO_LARGE = 413
            HTTP_202_ACCEPTED = 202
            HTTP_503_SERVICE_UNAVAILABLE = 503

        fa.HTTPException = HTTPException
        fa.status = status
        sys.modules["fastapi"] = fa

    if importlib.util.find_spec("aio_pika") is None and "aio_pika" not in sys.modules:
        ap = types.ModuleType("aio_pika")
        ap_abc = types.ModuleType("aio_pika.abc")

        class DeliveryMode:
            PERSISTENT = 2

        class ExchangeType:
            DIRECT = "direct"
            TOPIC = "topic"
            FANOUT = "fanout"

        class Message:
            def __init__(self, body=b"", **kwargs):
                self.body = body
                for k, v in kwargs.items():
                    setattr(self, k, v)

        async def connect_robust(*args, **kwargs):
            return MagicMock()

        ap.DeliveryMode = DeliveryMode
        ap.ExchangeType = ExchangeType
        ap.Message = Message
        ap.connect_robust = connect_robust
        for attr in ("AbstractChannel", "AbstractIncomingMessage", "AbstractRobustConnection"):
            setattr(ap_abc, attr, object)
        ap.abc = ap_abc
        sys.modules["aio_pika"] = ap
        sys.modules["aio_pika.abc"] = ap_abc

    if importlib.util.find_spec("httpx") is None and "httpx" not in sys.modules:
        hx = types.ModuleType("httpx")

        class RequestError(Exception):
            pass

        class TimeoutException(RequestError):
            pass

        class HTTPStatusError(Exception):
            def __init__(self, message="", request=None, response=None):
                self.response = response
                super().__init__(message)

        hx.RequestError = RequestError
        hx.TimeoutException = TimeoutException
        hx.HTTPStatusError = HTTPStatusError
        sys.modules["httpx"] = hx

    qdrant_missing = "qdrant_client" not in sys.modules and importlib.util.find_spec("qdrant_client") is None
    if qdrant_missing:
        for mod_name in ("qdrant_client", "qdrant_client.models"):
            qm = types.ModuleType(mod_name)
            if mod_name == "qdrant_client":
                qm.QdrantClient = MagicMock
            else:
                class _PointStruct:
                    def __init__(self, **kwargs):
                        for k, v in kwargs.items():
                            setattr(self, k, v)

                qm.PointStruct = _PointStruct
                qm.__getattr__ = lambda name: MagicMock
            sys.modules[mod_name] = qm

    if "sqlalchemy" not in sys.modules and importlib.util.find_spec("sqlalchemy") is None:
        sa = types.ModuleType("sqlalchemy")
        sa_orm = types.ModuleType("sqlalchemy.orm")

        class _DummyCol:
            def __init__(self, *args, **kwargs):
                pass
            def __getattr__(self, name):
                return _DummyCol()
            def __call__(self, *args, **kwargs):
                return _DummyCol()
            def __ne__(self, other):
                return True
            def in_(self, *args):
                return True
            def desc(self):
                return self

        sa.__getattr__ = lambda name: _DummyCol
        class _DeclarativeBase:
            pass
        sa_orm.DeclarativeBase = _DeclarativeBase
        sa_orm.Session = MagicMock
        sa_orm.sessionmaker = MagicMock
        sa.orm = sa_orm
        sys.modules["sqlalchemy"] = sa
        sys.modules["sqlalchemy.orm"] = sa_orm

    # Ensure ingestion local module names (document_parser, chunker, embeddings) resolve cleanly if needed
    for stub_mod in ("langchain_text_splitters", "fitz"):
        if importlib.util.find_spec(stub_mod) is None and stub_mod not in sys.modules:
            m = types.ModuleType(stub_mod)
            m.__getattr__ = lambda name: MagicMock
            sys.modules[stub_mod] = m


_install_missing_third_party_stubs()

from shared.file_validation import compute_file_hash, validate_magic_bytes  # noqa: E402
from shared.messaging import rabbitmq as rmq  # noqa: E402
from shared.messaging.schemas import DocumentStatusEvent, IngestJobMessage  # noqa: E402
from shared.models import DocumentType, IngestionStatus, IngestionStatusEnum  # noqa: E402
import worker as worker_mod  # noqa: E402


class InMemoryStateStore:
    """In-memory fake of StateStore for isolated worker & readiness tests."""

    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.full_docs: dict[str, dict] = {}
        self.chunks: dict[str, list[dict]] = {}

    def claim_document(
        self,
        document_id: str,
        filename: str,
        doc_type: str,
        file_size_bytes: int,
        content_hash: str,
        status: str = "pending",
    ):
        for doc in self.docs.values():
            if doc["content_hash"] == content_hash and doc["status"] != "failed":
                return types.SimpleNamespace(
                    document_id=doc["document_id"],
                    filename=doc["filename"],
                    status=IngestionStatusEnum(doc["status"]),
                ), False

        rec = {
            "document_id": document_id,
            "filename": filename,
            "file_type": doc_type,
            "file_size_bytes": file_size_bytes,
            "content_hash": content_hash,
            "status": status,
            "chunks_processed": 0,
            "total_chunks": 0,
            "chunk_count": 0,
            "error_message": None,
        }
        self.docs[document_id] = rec
        return types.SimpleNamespace(
            document_id=document_id,
            filename=filename,
            status=IngestionStatusEnum(status),
        ), True

    def get_document_by_hash(self, content_hash: str):
        for doc in self.docs.values():
            if doc["content_hash"] == content_hash and doc["status"] != "failed":
                return types.SimpleNamespace(
                    document_id=doc["document_id"],
                    filename=doc["filename"],
                    status=IngestionStatusEnum(doc["status"]),
                )
        return None

    def get_document(self, document_id: str):
        rec = self.docs.get(document_id)
        if not rec:
            return None
        return types.SimpleNamespace(**rec)

    def get_task_status(self, document_id: str):
        rec = self.docs.get(document_id)
        if not rec:
            return None
        return IngestionStatus(
            document_id=document_id,
            status=IngestionStatusEnum(rec["status"]),
            chunks_processed=rec["chunks_processed"],
            total_chunks=rec["total_chunks"],
            error_message=rec["error_message"],
        )

    def is_cancelled(self, document_id: str) -> bool:
        return document_id not in self.docs

    def update_status(self, document_id: str, status: str, error_message: str | None = None):
        if document_id in self.docs:
            self.docs[document_id]["status"] = status
            if error_message is not None:
                self.docs[document_id]["error_message"] = error_message

    def save_full_document(self, document_id: str, **kwargs):
        self.full_docs[document_id] = kwargs

    def has_full_document(self, document_id: str) -> bool:
        return document_id in self.full_docs

    def save_document_chunks(self, document_id: str, filename: str, chunks: list[dict], **kwargs):
        self.chunks[document_id] = chunks

    def update_progress(self, document_id: str, chunks_processed: int, total_chunks: int | None = None):
        if document_id in self.docs:
            self.docs[document_id]["chunks_processed"] = chunks_processed
            if total_chunks is not None:
                self.docs[document_id]["total_chunks"] = total_chunks

    def mark_completed(self, document_id: str, chunk_count: int):
        if document_id in self.docs:
            self.docs[document_id]["status"] = "completed"
            self.docs[document_id]["chunk_count"] = chunk_count
            self.docs[document_id]["chunks_processed"] = chunk_count
            self.docs[document_id]["total_chunks"] = chunk_count
            self.docs[document_id]["error_message"] = None

    def mark_failed(self, document_id: str, error_message: str):
        if document_id in self.docs:
            self.docs[document_id]["status"] = "failed"
            self.docs[document_id]["error_message"] = error_message


class Phase1RabbitMQTests(unittest.IsolatedAsyncioTestCase):
    async def test_1_topology_declaration_is_idempotent(self):
        channel = MagicMock()
        exchanges = {}
        queues = {}

        async def _declare_exchange(name, ex_type, durable=True):
            ex = MagicMock()
            ex.name = name
            ex.type = ex_type
            ex.durable = durable
            exchanges[name] = ex
            return ex

        async def _declare_queue(name, durable=True, arguments=None, **kwargs):
            q = MagicMock()
            q.name = name
            q.arguments = arguments or {}
            q.bind = AsyncMock()
            queues[name] = q
            return q

        channel.declare_exchange = AsyncMock(side_effect=_declare_exchange)
        channel.declare_queue = AsyncMock(side_effect=_declare_queue)

        # Call twice to assert idempotency
        topo1 = await rmq.declare_topology(channel)
        topo2 = await rmq.declare_topology(channel)

        self.assertIn("rag.commands", exchanges)
        self.assertIn("rag.events", exchanges)
        self.assertIn("rag.dlx", exchanges)
        self.assertEqual(queues["ingest.jobs"].arguments["x-max-priority"], 10)
        self.assertEqual(queues["ingest.jobs"].arguments["x-dead-letter-exchange"], "rag.dlx")
        self.assertEqual(queues["ingest.jobs.retry"].arguments["x-dead-letter-exchange"], "rag.commands")
        self.assertEqual(
            queues["ingest.jobs.retry"].arguments["x-dead-letter-routing-key"],
            "ingest.document",
        )
        self.assertEqual(topo1["main_queue"].name, topo2["main_queue"].name)

    async def test_2_priority_order_simulation(self):
        """5 priority=2 jobs followed by 1 priority=9 job -> priority=9 dequeued next."""
        published_priorities: list[tuple[int, str]] = []
        channel = MagicMock()
        cmd_ex = MagicMock()

        async def _publish(msg, routing_key=""):
            published_priorities.append((msg.priority, msg.message_id))

        cmd_ex.publish = AsyncMock(side_effect=_publish)

        async def _declare_topo(ch):
            return {"command_exchange": cmd_ex}

        conn = MagicMock()
        conn.is_closed = False
        conn.channel.return_value.__aenter__ = AsyncMock(return_value=channel)
        conn.channel.return_value.__aexit__ = AsyncMock(return_value=False)

        with patch.object(rmq, "declare_topology", side_effect=_declare_topo):
            for idx in range(5):
                await rmq.publish_ingest_job(
                    IngestJobMessage(
                        job_id=f"onedrive_{idx}",
                        document_id=f"doc_od_{idx}",
                        filename=f"policy_{idx}.pdf",
                        safe_filename=f"doc_od_{idx}.pdf",
                        file_type=DocumentType.PDF,
                        file_size_bytes=1024,
                        content_hash=f"hash_od_{idx}",
                        source="onedrive",
                        priority=2,
                        retry_count=0,
                        enqueued_at=datetime.now(timezone.utc).isoformat(),
                    ),
                    connection=conn,
                )

            await rmq.publish_ingest_job(
                IngestJobMessage(
                    job_id="chat_urgent",
                    document_id="doc_chat_9",
                    filename="824761.pdf",
                    safe_filename="doc_chat_9.pdf",
                    file_type=DocumentType.PDF,
                    file_size_bytes=2048,
                    content_hash="hash_chat_9",
                    source="upload",
                    priority=9,
                    retry_count=0,
                    enqueued_at=datetime.now(timezone.utc).isoformat(),
                ),
                connection=conn,
            )

        # Simulate RabbitMQ x-max-priority queue ordering (highest priority first, FIFO within equal priority)
        ordered = sorted(
            enumerate(published_priorities),
            key=lambda item: (-item[1][0], item[0]),
        )
        self.assertEqual(ordered[0][1][1], "chat_urgent")
        self.assertEqual(ordered[0][1][0], 9)

    async def test_3_retry_backoff_recovery_and_dlq(self):
        """Transient error twice -> retry with escalating TTL -> recover on 3rd try; permanent error -> DLQ."""
        with tempfile.TemporaryDirectory() as tmpdir:
            upload_dir = Path(tmpdir)
            store = InMemoryStateStore()

            # Create valid PDF bytes (magic bytes + content)
            doc_id = "doc-retry-1"
            pdf_bytes = b"%PDF-1.4\nSample legal agreement clause 1."
            content_hash = compute_file_hash(pdf_bytes)
            (upload_dir / f"{doc_id}.txt").write_text("Dieu 1. Quy dinh chung.", encoding="utf-8")

            store.claim_document(
                document_id=doc_id,
                filename="policy.txt",
                doc_type="txt",
                file_size_bytes=len(pdf_bytes),
                content_hash=content_hash,
                status="pending",
            )

            import httpx
            attempts = {"count": 0}

            class FlakyEmbedClient:
                async def embed_batch(self, texts, batch_size=64, on_progress=None):
                    attempts["count"] += 1
                    if attempts["count"] <= 2:
                        raise httpx.RequestError("Ollama 503 / connection reset")
                    if on_progress:
                        await on_progress(len(texts), len(texts))
                    return [[0.1] * 768 for _ in texts]

            qdrant_mock = MagicMock()
            qdrant_mock.collection_exists.return_value = True

            worker = worker_mod.IngestionWorker(
                rabbitmq_url="amqp://guest:guest@localhost:5672/",
                prefetch_count=1,
                max_retries=3,
                upload_dir=upload_dir,
                store=store,
                embed_client=FlakyEmbedClient(),
                qdrant_client=qdrant_mock,
            )

            events: list[DocumentStatusEvent] = []
            retries: list[tuple[IngestJobMessage, int]] = []
            dlqs: list[tuple[IngestJobMessage, str]] = []

            async def _fake_event(evt, **kwargs):
                events.append(evt)

            async def _fake_retry(job, delay_ms, **kwargs):
                retries.append((job, delay_ms))

            async def _fake_dlq(job, error, **kwargs):
                dlqs.append((job, error))

            async def _noop_sqlite(**kwargs):
                return None

            raw_msg = MagicMock()
            raw_msg.ack = AsyncMock()

            job0 = IngestJobMessage(
                job_id="job-retry-test",
                document_id=doc_id,
                filename="policy.txt",
                safe_filename=f"{doc_id}.txt",
                file_type=DocumentType.TXT,
                file_size_bytes=25,
                content_hash=content_hash,
                source="upload",
                priority=9,
                retry_count=0,
                enqueued_at=datetime.now(timezone.utc).isoformat(),
            )

            with (
                patch.object(worker_mod, "publish_status_event", side_effect=_fake_event),
                patch.object(worker_mod, "publish_retry_job", side_effect=_fake_retry),
                patch.object(worker_mod, "publish_dlq_job", side_effect=_fake_dlq),
                patch.object(worker_mod, "save_document_full_and_chunks", side_effect=_noop_sqlite),
                patch.object(worker_mod, "delete_document_from_sqlite", return_value=None),
                patch.object(worker_mod, "parse_document", return_value=["Dieu 1. Quy dinh chung."]),
                patch.object(
                    worker_mod,
                    "chunk_document_pages",
                    return_value=[{"chunk_index": 0, "page": 1, "heading": "Dieu 1", "text": "Dieu 1. Quy dinh chung."}],
                ),
            ):
                # Attempt 1 -> fail transient -> retry_count=1, delay=5000ms
                await worker.handle_job(job0, raw_msg)
                self.assertEqual(len(retries), 1)
                self.assertEqual(retries[0][1], 5000)
                self.assertEqual(retries[0][0].retry_count, 1)

                # Attempt 2 -> fail transient -> retry_count=2, delay=20000ms
                await worker.handle_job(retries[0][0], raw_msg)
                self.assertEqual(len(retries), 2)
                self.assertEqual(retries[1][1], 20000)
                self.assertEqual(retries[1][0].retry_count, 2)

                # Attempt 3 -> recovers & completes!
                await worker.handle_job(retries[1][0], raw_msg)
                self.assertEqual(store.docs[doc_id]["status"], "completed")
                self.assertEqual(len(dlqs), 0)
                # Verify text_ready=True was emitted at stage=embedding BEFORE completion
                self.assertTrue(
                    any(e.stage == "embedding" and e.text_ready for e in events),
                    "Expected early text_ready=True event at stage=embedding",
                )
                self.assertEqual(events[-1].status, "completed")
                self.assertEqual(raw_msg.ack.await_count, 3)

                # Exhausted retries / permanent error -> DLQ
                bad_id = "doc-dlq-1"
                store.claim_document(
                    document_id=bad_id,
                    filename="corrupt.txt",
                    doc_type="txt",
                    file_size_bytes=10,
                    content_hash="badhash",
                    status="pending",
                )
                (upload_dir / f"{bad_id}.txt").write_text("", encoding="utf-8")
                bad_job = IngestJobMessage(
                    job_id="job-bad",
                    document_id=bad_id,
                    filename="corrupt.txt",
                    safe_filename=f"{bad_id}.txt",
                    file_type=DocumentType.TXT,
                    file_size_bytes=0,
                    content_hash="badhash",
                    source="upload",
                    priority=9,
                    retry_count=0,
                    enqueued_at=datetime.now(timezone.utc).isoformat(),
                )
                with patch.object(worker_mod, "parse_document", return_value=[]):
                    await worker.handle_job(bad_job, raw_msg)
                self.assertEqual(len(dlqs), 1)
                self.assertEqual(dlqs[0][0].document_id, bad_id)
                self.assertEqual(store.docs[bad_id]["status"], "failed")

    async def test_4_deduplication_prevents_duplicate_jobs(self):
        store = InMemoryStateStore()
        payload = b"%PDF-1.4 same document content"
        h = compute_file_hash(payload)
        self.assertTrue(validate_magic_bytes(payload, ".pdf"))

        doc1, is_new1 = store.claim_document(
            document_id="doc-1",
            filename="824761.pdf",
            doc_type="pdf",
            file_size_bytes=len(payload),
            content_hash=h,
            status="pending",
        )
        doc2, is_new2 = store.claim_document(
            document_id="doc-2",
            filename="824761_copy.pdf",
            doc_type="pdf",
            file_size_bytes=len(payload),
            content_hash=h,
            status="pending",
        )
        self.assertTrue(is_new1)
        self.assertFalse(is_new2)
        self.assertEqual(doc2.document_id, "doc-1")

    async def test_5_rag_engine_wait_gate(self):
        """business-compare unblocks as soon as full_documents is ready even before completed."""
        # Stub services.rag_engine heavy imports cleanly
        for m in ("retriever", "prompt_builder", "llm_client", "sse_starlette.sse"):
            if m not in sys.modules:
                mod = types.ModuleType(m)
                mod.__getattr__ = lambda name: MagicMock
                sys.modules[m] = mod
        shared_skills = types.ModuleType("shared.skills_repo")
        shared_skills.__getattr__ = lambda name: MagicMock
        sys.modules.setdefault("shared.skills_repo", shared_skills)
        sys.path.insert(0, str(PROJECT_ROOT / "services" / "rag_engine"))

        import importlib
        rag_main = importlib.import_module("services.rag_engine.main")

        store = InMemoryStateStore()
        store.claim_document("d1", "bl1.pdf", "pdf", 100, "h1", status="processing")
        store.claim_document("d2", "bl2.pdf", "pdf", 100, "h2", status="processing")
        # Only full_documents is written (Worker finished Step 3, still embedding!)
        store.save_full_document("d1", filename="bl1.pdf", full_text="Checklist content")
        store.save_full_document("d2", filename="bl2.pdf", full_text="BL content")

        with patch.object(rag_main, "get_state_store", return_value=store):
            ready_cmp, err_cmp = await rag_main._wait_for_selected_documents(
                ["d1", "d2"], mode="business-compare", timeout_seconds=2.0, poll_interval=0.05
            )
            self.assertTrue(ready_cmp)
            self.assertIsNone(err_cmp)

            # Standard RAG must time out if documents remain 'processing'
            ready_rag, err_rag = await rag_main._wait_for_selected_documents(
                ["d1", "d2"], mode="rag", timeout_seconds=0.15, poll_interval=0.05
            )
            self.assertFalse(ready_rag)
            self.assertIn("Hết thời gian chờ", err_rag or "")

            # Once marked completed, standard RAG unblocks
            store.mark_completed("d1", 5)
            store.mark_completed("d2", 5)
            ready_rag2, _ = await rag_main._wait_for_selected_documents(
                ["d1", "d2"], mode="rag", timeout_seconds=1.0, poll_interval=0.05
            )
            self.assertTrue(ready_rag2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
