"""API Gateway Service — Routes, authenticates, and rate-limits requests.

Central entry point for all client requests. Proxies to downstream services.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import json
import logging
import os
import sys
import uuid
import codecs
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Annotated, Literal

from pydantic import BaseModel, Field
import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from shared.config import Settings, get_settings
from shared.file_validation import (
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
    get_rabbitmq_connection,
    publish_ingest_job,
    publish_status_event,
    subscribe_status_events,
)
from shared.models import (
    ChatRequest,
    ChatResponse,
    DeliveryToExportData,
    DocumentListResponse,
    DocumentUploadResponse,
    IngestionStatusEnum,
    Skill,
    SkillCreateRequest,
    SkillUpdateRequest,
    SkillListResponse,
    SkillType,
    HealthResponse,
    LogEntry,
    LogQueryRequest,
    LogQueryResponse,
    ServiceHealth,
)
from shared.security import (
    CurrentUser,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    get_current_user,
    detect_prompt_injection,
)
from shared.state_store import get_state_store
from shared import skills_repo

from fastapi import Query
from shared.admin_permissions import require_admin
from shared.admin_schemas import RestoreConversationRequest

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

setup_logging("gateway", os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

_mq_connection = None
_mq_sub_channel = None
_mq_sub_tag: str | None = None
_mq_sub_task: asyncio.Task | None = None
_mq_stopping = False


async def _on_mq_status_event(event: DocumentStatusEvent) -> None:
    """Forward RabbitMQ `rag.events` status notifications to local SSE subscribers."""
    await document_broadcaster.broadcast(event.model_dump())


async def _start_mq_subscriber() -> None:
    """Connect to RabbitMQ and subscribe to document.status.* events with retry backoff."""
    global _mq_connection, _mq_sub_channel, _mq_sub_tag
    backoff = 2.0
    while not _mq_stopping:
        try:
            _mq_connection = await get_rabbitmq_connection()
            _mq_sub_channel, _mq_sub_tag = await subscribe_status_events(
                _on_mq_status_event,
                connection=_mq_connection,
            )
            logger.info("Gateway subscribed to RabbitMQ rag.events (document.status.*)")
            return
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Gateway RabbitMQ subscriber pending (%s). Retrying in %.1fs...", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.5, 15.0)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _mq_stopping, _mq_sub_task
    settings = get_settings()
    try:
        await asyncio.to_thread(get_state_store().init_db)
    except Exception as exc:
        logger.warning("Gateway StateStore init_db notice: %s", exc)

    _mq_stopping = False
    _mq_sub_task = asyncio.create_task(_start_mq_subscriber())
    logger.info("Gateway started. CORS origins: %s", settings.cors_origins_list)
    yield
    _mq_stopping = True
    if _mq_sub_task and not _mq_sub_task.done():
        _mq_sub_task.cancel()
        try:
            await _mq_sub_task
        except asyncio.CancelledError:
            pass
    try:
        if _mq_sub_channel and not _mq_sub_channel.is_closed:
            if _mq_sub_tag:
                await _mq_sub_channel.basic_cancel(_mq_sub_tag)
            await _mq_sub_channel.close()
    except Exception:
        pass
    try:
        if _mq_connection and not _mq_connection.is_closed:
            await _mq_connection.close()
    except Exception:
        pass


app = FastAPI(
    title="RAG Chatbot API Gateway",
    version="0.1.0",
    description="Central API gateway for the RAG Chatbot application.",
    lifespan=lifespan,
)

# Middleware stack (order matters — outermost first)
settings = get_settings()

app.add_middleware(RequestLoggingMiddleware, service_name="gateway")
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RateLimitMiddleware, max_tokens=60, refill_rate=1.0)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-Chat-Turn-Id", "X-Chat-Message-Id"],
)


# ---------------------------------------------------------------------------
# HTTP Client for proxying
# ---------------------------------------------------------------------------

_http_client = None


async def _get_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=30.0))
    return _http_client


async def _prepare_chat_turn(
    request: ChatRequest,
    current_user: CurrentUser,
    client: httpx.AsyncClient,
) -> tuple[ChatRequest, str | None, str | None]:
    if not request.conversation_id:
        if request.regenerate_turn_id:
            raise HTTPException(status_code=400, detail="Regenerate requires a conversation.")
        return request, None, None

    settings = get_settings()
    headers = {"x-internal-service-key": settings.internal_service_key or ""}

    if request.regenerate_turn_id:
        try:
            response = await client.post(
                f"{settings.conversation_service_url}/internal/turns/"
                f"{request.regenerate_turn_id}/regenerate",
                json={
                    "request_id": str(uuid.uuid4()),
                    "owner_id": current_user.user_id,
                },
                headers=headers,
                timeout=10.0,
            )
            response.raise_for_status()
            regenerated = response.json()
        except httpx.HTTPStatusError as error:
            try:
                detail = error.response.json().get("detail", "Unable to regenerate this response.")
            except ValueError:
                detail = "Unable to regenerate this response."
            raise HTTPException(
                status_code=error.response.status_code,
                detail=detail,
            ) from error
        except httpx.HTTPError as error:
            logger.error("Failed to prepare chat regeneration: %s", str(error))
            raise HTTPException(status_code=503, detail="Conversation service unavailable.") from error

        generation_context = regenerated.get("generation_context")
        if not isinstance(generation_context, dict):
            raise HTTPException(status_code=409, detail="Saved regeneration context is invalid.")
        try:
            rag_request = ChatRequest.model_validate({
                **request.model_dump(),
                **generation_context,
                "query": regenerated["query"],
                "is_regenerate": False,
                "regenerate_turn_id": None,
            })
        except (KeyError, ValueError) as error:
            raise HTTPException(status_code=409, detail="Saved regeneration context is invalid.") from error
        if detect_prompt_injection(rag_request.query):
            raise HTTPException(status_code=400, detail="Query rejected due to security policy.")
        return rag_request, regenerated["turn_id"], regenerated["assistant_message_id"]

    if request.is_regenerate:
        raise HTTPException(status_code=400, detail="Regenerate target is required.")

    generation_context = {
        "skill_id": request.skill_id,
        "modifier_skill_ids": request.modifier_skill_ids,
        "selected_document_ids": request.selected_document_ids,
        "top_k": request.top_k,
        "temperature": request.temperature,
    }
    try:
        response = await client.post(
            f"{settings.conversation_service_url}/internal/turns/start",
            json={
                "conversation_id": request.conversation_id,
                "request_id": str(uuid.uuid4()),
                "owner_id": current_user.user_id,
                "content": request.query,
                "selected_document_ids": request.selected_document_ids,
                "generation_context": generation_context,
            },
            headers=headers,
            timeout=10.0,
        )
        if response.is_success:
            data = response.json()
            return request, data.get("turn_id"), data.get("assistant_message_id")
    except Exception as error:
        logger.warning("Failed to start turn in conversation service: %s", str(error))

    return request, None, None


# ---------------------------------------------------------------------------
# Chat Endpoints
# ---------------------------------------------------------------------------
@dataclass
class SSEEvent:
    event: str
    data: Any
    raw_data: str


class SSEParser:
    """Incremental SSE parser. Kết quả không phụ thuộc vào cách chia chunk."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._event_type = ""
        self._data_lines: list[str] = []

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        text = self._decoder.decode(chunk)
        return self._process_text(text, final=False)

    def flush(self) -> list[SSEEvent]:
        text = self._decoder.decode(b"", final=True)
        events = self._process_text(text, final=True)

        # Xử lý dòng cuối nếu stream không kết thúc bằng newline.
        if self._buffer:
            event = self._process_line(self._buffer)
            self._buffer = ""
            if event is not None:
                events.append(event)

        # Phát event cuối nếu thiếu dòng trống kết thúc.
        event = self._dispatch()
        if event is not None:
            events.append(event)

        return events

    def _process_text(self, text: str, final: bool) -> list[SSEEvent]:
        self._buffer += text

        # Nếu chunk kết thúc bằng "\r", có thể "\n" nằm ở chunk sau.
        held_cr = ""
        if not final and self._buffer.endswith("\r"):
            self._buffer = self._buffer[:-1]
            held_cr = "\r"

        normalized = self._buffer.replace("\r\n", "\n").replace("\r", "\n")

        lines = normalized.split("\n")

        # Phần cuối chưa có newline, giữ lại cho chunk sau.
        self._buffer = lines.pop() + held_cr

        events: list[SSEEvent] = []
        for line in lines:
            event = self._process_line(line)
            if event is not None:
                events.append(event)

        return events

    def _process_line(self, line: str) -> SSEEvent | None:
        # Dòng trống kết thúc một event.
        if line == "":
            return self._dispatch()

        # Dòng comment.
        if line.startswith(":"):
            return None

        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""

        if field == "event":
            self._event_type = value
        elif field == "data":
            self._data_lines.append(value)

        return None

    def _dispatch(self) -> SSEEvent | None:
        if not self._event_type and not self._data_lines:
            return None

        event_type = self._event_type or "message"
        raw_data = "\n".join(self._data_lines)

        self._event_type = ""
        self._data_lines = []

        try:
            data: Any = json.loads(raw_data)
        except json.JSONDecodeError:
            data = raw_data

        return SSEEvent(
            event=event_type,
            data=data,
            raw_data=raw_data,
        )


@app.post("/api/v1/chat")
async def chat_stream(
    request: ChatRequest,
    current_user: CurrentUser = Depends(get_current_user),
):
    """Streaming chat endpoint — proxies to RAG engine via SSE and records conversation turns."""
    if detect_prompt_injection(request.query):
        raise HTTPException(
            status_code=400,
            detail="Query rejected due to security policy (potential prompt injection).",
        )

    settings = get_settings()
    client = await _get_client()
    rag_request, turn_id, assistant_msg_id = await _prepare_chat_turn(
        request, current_user, client,
    )

    # Forward to RAG engine streaming endpoint
    async def proxy_stream():
        parser = SSEParser()

        assistant_parts: list[str] = []
        sources: list[dict] = []
        received_done = False
        turn_finalized = False
        
        async def fail_turn(partial_content: str) -> None:
            nonlocal turn_finalized
            if turn_finalized or not turn_id or not assistant_msg_id:
                return

            turn_finalized = True
            try:
                fail_resp = await client.post(
                    f"{settings.conversation_service_url}/internal/turns/{turn_id}/fail",
                    headers={"x-internal-service-key": settings.internal_service_key or ""},
                    json={
                        "owner_id": current_user.user_id,
                        "assistant_message_id": assistant_msg_id,
                        "partial_content": partial_content,
                    },
                    timeout=5.0,
                )
                fail_resp.raise_for_status()
            except httpx.HTTPError as error:
                logger.warning("Unable to mark chat turn as failed: %s", str(error))
        
        async def handle_event(event: SSEEvent) -> None:
            nonlocal sources, received_done, turn_finalized

            if event.event == "token":
                # Giống client: nếu data không phải JSON string thì dùng raw text.
                token = (
                    event.data if isinstance(event.data, str) else event.raw_data
                )
                assistant_parts.append(token)

            elif event.event == "sources":
                if isinstance(event.data, list):
                    sources = [
                        item for item in event.data if isinstance(item, dict)
                    ]

            elif event.event == "error":
                err_msg = (
                    event.data if isinstance(event.data, str) else event.raw_data
                )
                partial = "".join(assistant_parts) or (err_msg or "")
                await fail_turn(partial)

            elif event.event == "done":
                received_done = True
                assistant_content = "".join(assistant_parts)

                logger.info(
                    "RAG done. turn_id=%s content_length=%d",
                    turn_id,
                    len(assistant_content),
                )

                if not turn_id or not assistant_msg_id:
                    return

                if not assistant_content.strip():
                    logger.warning(
                        "Skip complete because assistant content is empty; marking turn failed. turn_id=%s",
                        turn_id,
                    )
                    await fail_turn("")
                    return

                try:
                    from shared.skills_repo import reconcile_compare_counts
                    assistant_content = reconcile_compare_counts(assistant_content)
                except Exception as rec_err:
                    logger.warning("Error reconciling compare counts: %s", str(rec_err))

                try:
                    complete_response = await client.post(
                        f"{settings.conversation_service_url}/internal/turns/{turn_id}/complete",
                        headers={
                            "X-Internal-Service-Key": settings.internal_service_key or "",
                        },
                        json={
                            "owner_id": current_user.user_id,
                            "assistant_message_id": assistant_msg_id,
                            "content": assistant_content,
                            "sources": sources,
                        },
                        timeout=5.0,
                    )
                    complete_response.raise_for_status()
                    turn_finalized = True
                except httpx.HTTPError as error:
                    logger.warning(
                        "Unable to complete chat history: %s", str(error)
                    )
                    await fail_turn("".join(assistant_parts))
                    raise

        try:
            async with client.stream(
                "POST",
                f"{settings.rag_engine_service_url}/rag/query",
                json=rag_request.model_dump(),
            ) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    for event in parser.feed(chunk):
                        await handle_event(event)
                    yield chunk
                for event in parser.flush():
                    await handle_event(event)
                    
        except Exception as e:
            logger.error("Chat stream error: %s", str(e))
            await fail_turn("".join(assistant_parts))
            raise
        finally:
            if not turn_finalized:
                await fail_turn("".join(assistant_parts))

    return StreamingResponse(
        proxy_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            **({"X-Chat-Turn-Id": turn_id} if turn_id else {}),
            **({"X-Chat-Message-Id": assistant_msg_id} if assistant_msg_id else {}),
        },
    )


@app.post("/api/v1/chat/sync", response_model=ChatResponse)
async def chat_sync(
    request: ChatRequest,
    current_user: CurrentUser = Depends(get_current_user),
):
    """Non-streaming chat endpoint with conversation persistence."""
    if detect_prompt_injection(request.query):
        raise HTTPException(
            status_code=400,
            detail="Query rejected due to security policy (potential prompt injection).",
        )

    settings = get_settings()
    client = await _get_client()
    rag_request, turn_id, assistant_msg_id = await _prepare_chat_turn(
        request, current_user, client,
    )

    try:
        response = await client.post(
            f"{settings.rag_engine_service_url}/rag/query/sync",
            json=rag_request.model_dump(),
        )
        response.raise_for_status()
        data = response.json()
        answer = data.get("answer", "")
        if request.regenerate_turn_id and (
            not isinstance(answer, str) or not answer.strip()
        ):
            raise HTTPException(
                status_code=502,
                detail="RAG engine returned an empty regenerated response.",
            )

        if turn_id and assistant_msg_id:
            try:
                sources_list = [
                    s.model_dump() if hasattr(s, "model_dump") else s
                    for s in data.get("sources", [])
                ]
                await client.post(
                    f"{settings.conversation_service_url}/internal/turns/{turn_id}/complete",
                    json={
                        "owner_id": current_user.user_id,
                        "assistant_message_id": assistant_msg_id,
                        "content": data.get("answer", ""),
                        "sources": sources_list,
                    },
                    headers={
                        "x-internal-service-key": settings.internal_service_key or ""
                    },
                    timeout=10.0,
                ).raise_for_status()
            except Exception as err:
                logger.warning(
                    "Failed to complete turn in conversation service: %s", str(err)
                )
                await client.post(
                    f"{settings.conversation_service_url}/internal/turns/{turn_id}/fail",
                    json={
                        "owner_id": current_user.user_id,
                        "assistant_message_id": assistant_msg_id,
                        "partial_content": "",
                    },
                    headers={"x-internal-service-key": settings.internal_service_key or ""},
                    timeout=10.0,
                )
                raise HTTPException(status_code=503, detail="Unable to save regenerated response.") from err

        return data
    except httpx.ConnectError:
        if turn_id and assistant_msg_id:
            try:
                await client.post(
                    f"{settings.conversation_service_url}/internal/turns/{turn_id}/fail",
                    json={
                        "owner_id": current_user.user_id,
                        "assistant_message_id": assistant_msg_id,
                        "partial_content": "",
                    },
                    headers={
                        "x-internal-service-key": settings.internal_service_key or ""
                    },
                    timeout=10.0,
                )
            except Exception:
                pass
        raise HTTPException(status_code=503, detail="RAG engine service unavailable.")
    except Exception as e:
        if turn_id and assistant_msg_id:
            try:
                await client.post(
                    f"{get_settings().conversation_service_url}/internal/turns/{turn_id}/fail",
                    json={
                        "owner_id": current_user.user_id,
                        "assistant_message_id": assistant_msg_id,
                        "partial_content": "",
                    },
                    headers={"x-internal-service-key": get_settings().internal_service_key or ""},
                    timeout=10.0,
                )
            except Exception as failure_error:
                logger.warning("Unable to mark chat turn as failed: %s", str(failure_error))
        logger.error("Chat sync error: %s", str(e))
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(status_code=500, detail="An error occurred.")


class ExportExcelRequest(BaseModel):
    content: str
    title: str = "Báo cáo đối chiếu"
    document_ids: list[str] = Field(default_factory=list, max_length=2)


@app.post(
    "/api/v1/chat/export-excel",
    dependencies=[Depends(get_current_user)],
)
async def export_compare_excel(
    request: ExportExcelRequest,
):
    """Export comparison result markdown table to a formatted 2-sheet Excel file."""
    if not request.content or not request.content.strip():
        raise HTTPException(status_code=400, detail="Nội dung đối chiếu không được để trống.")

    try:
        from shared.excel_exporter import (
            _restore_delivery_to_rows, generate_compare_excel_bytes, parse_compare_tables,
        )
        import io
        from urllib.parse import quote

        delivery_to = None
        if len(request.document_ids) == 2 and len(set(request.document_ids)) == 2:
            try:
                client = await _get_client()
                response = await client.post(
                    f"{get_settings().rag_engine_service_url}/rag/compare/delivery-to",
                    json={"document_ids": request.document_ids},
                    timeout=30.0,
                )
                response.raise_for_status()
                delivery_to = DeliveryToExportData.model_validate(response.json())
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("Cannot restore Delivery To for Excel: %s", exc)

        t1_rows, _, t2_rows, _ = parse_compare_tables(request.content)
        needs_review, _ = _restore_delivery_to_rows(t1_rows, t2_rows, delivery_to)
        excel_bytes = generate_compare_excel_bytes(
            request.content, title=request.title, delivery_to=delivery_to,
        )

        safe_title = re.sub(r"[^\w\-_]", "_", request.title.strip()) or "Ket_qua_doi_chieu"
        filename = f"{safe_title}.xlsx"
        encoded_filename = quote(filename)

        return StreamingResponse(
            io.BytesIO(excel_bytes),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
                "X-Delivery-To-Review": "1" if needs_review else "0",
                "Access-Control-Expose-Headers": "Content-Disposition, X-Delivery-To-Review",
            },
        )
    except Exception as e:
        logger.error("Failed to generate Excel comparison file: %s", str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="Lỗi khi tạo file Excel đối chiếu.")


# ---------------------------------------------------------------------------
# Conversation Endpoints
# ---------------------------------------------------------------------------


@app.get("/api/v1/conversations")
async def list_conversations(
    limit: int = 50,
    current_user: CurrentUser = Depends(get_current_user),
):
    """List conversation summaries for the current user."""
    settings = get_settings()
    client = await _get_client()
    try:
        response = await client.get(
            f"{settings.conversation_service_url}/conversations",
            params={"limit": limit},
            headers={
                "x-user-id": current_user.user_id,
                "x-internal-service-key": settings.internal_service_key or "",
            },
            timeout=15.0,
        )
        response.raise_for_status()
        return response.json()
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Conversation service unavailable.")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
    except Exception as e:
        logger.error("List conversations error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.get("/api/v1/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    current_user: CurrentUser = Depends(get_current_user),
):
    """Get conversation details with all turn messages."""
    settings = get_settings()
    client = await _get_client()
    try:
        response = await client.get(
            f"{settings.conversation_service_url}/conversations/{conversation_id}",
            headers={
                "x-user-id": current_user.user_id,
                "x-internal-service-key": settings.internal_service_key or "",
            },
            timeout=15.0,
        )
        response.raise_for_status()
        return response.json()
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Conversation service unavailable.")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
    except Exception as e:
        logger.error("Get conversation error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.patch("/api/v1/conversations/{conversation_id}")
async def rename_conversation(
    conversation_id: str,
    body: dict,
    current_user: CurrentUser = Depends(get_current_user),
):
    """Rename a conversation."""
    settings = get_settings()
    client = await _get_client()
    try:
        response = await client.patch(
            f"{settings.conversation_service_url}/conversations/{conversation_id}",
            json=body,
            headers={
                "x-user-id": current_user.user_id,
                "x-internal-service-key": settings.internal_service_key or "",
            },
            timeout=15.0,
        )
        response.raise_for_status()
        return response.json()
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Conversation service unavailable.")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
    except Exception as e:
        logger.error("Rename conversation error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


class MessageFeedbackRequest(BaseModel):
    feedback: Literal["up", "down"] | None


@app.patch("/api/v1/conversations/{conversation_id}/messages/{message_id}/feedback")
async def update_message_feedback(
    conversation_id: str,
    message_id: str,
    body: MessageFeedbackRequest,
    current_user: CurrentUser = Depends(get_current_user),
):
    settings = get_settings()
    client = await _get_client()
    try:
        response = await client.patch(
            f"{settings.conversation_service_url}/conversations/{conversation_id}"
            f"/messages/{message_id}/feedback",
            json=body.model_dump(),
            headers={
                "x-user-id": current_user.user_id,
                "x-internal-service-key": settings.internal_service_key or "",
            },
            timeout=15.0,
        )
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as error:
        raise HTTPException(
            status_code=error.response.status_code,
            detail="Unable to save message feedback.",
        ) from error
    except httpx.RequestError as error:
        logger.warning("Unable to reach conversation service for feedback: %s", error)
        raise HTTPException(status_code=503, detail="Conversation service unavailable.") from error


@app.delete("/api/v1/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    current_user: CurrentUser = Depends(get_current_user),
):
    """Soft-delete a conversation."""
    settings = get_settings()
    client = await _get_client()
    try:
        response = await client.delete(
            f"{settings.conversation_service_url}/conversations/{conversation_id}",
            headers={
                "x-user-id": current_user.user_id,
                "x-internal-service-key": settings.internal_service_key or "",
            },
            timeout=15.0,
        )
        response.raise_for_status()
        return {"message": "Conversation deleted."}
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Conversation service unavailable.")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=e.response.text)
    except Exception as e:
        logger.error("Delete conversation error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


async def _proxy_admin_request(
    method: str,
    path: str,
    current_user: CurrentUser,
    *,
    params: dict | None = None,
    body: dict | None = None,
):
    settings = get_settings()

    if not settings.internal_service_key:
        raise HTTPException(
            status_code=503,
            detail="Internal credential is not configured.",
        )

    client = await _get_client()

    try:
        response = await client.request(
            method,
            f"{settings.conversation_service_url.rstrip('/')}/internal/admin{path}",
            headers={
                "X-Internal-Service-Key": settings.internal_service_key,
                "X-Admin-Actor-Id": current_user.user_id,
            },
            params=params,
            json=body,
            timeout=15.0,
        )
        response.raise_for_status()
        return response.json()

    except httpx.HTTPStatusError as error:
        if error.response.status_code >= 500:
            raise HTTPException(
                status_code=502,
                detail="Conversation service failed.",
            ) from error

        try:
            detail = error.response.json().get("detail", "Request rejected.")
        except ValueError:
            detail = "Request rejected."

        raise HTTPException(
            status_code=error.response.status_code,
            detail=detail,
        ) from error

    except httpx.TimeoutException as error:
        raise HTTPException(
            status_code=504,
            detail="Conversation service timed out.",
        ) from error

    except httpx.RequestError as error:
        raise HTTPException(
            status_code=503,
            detail="Conversation service unavailable.",
        ) from error


@app.get("/api/v1/admin/conversations/deleted")
async def admin_deleted_conversations(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    owner_id: str | None = Query(default=None, max_length=128),
    current_user: CurrentUser = Depends(require_admin),
):
    params = {"limit": limit, "offset": offset}
    if owner_id:
        params["owner_id"] = owner_id

    return await _proxy_admin_request(
        "GET",
        "/conversations/deleted",
        current_user,
        params=params,
    )


@app.get("/api/v1/admin/feedback/stats")
async def admin_feedback_stats(current_user: CurrentUser = Depends(require_admin)):
    return await _proxy_admin_request("GET", "/feedback/stats", current_user)

# ---------------------------------------------------------------------------
# Admin Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/v1/admin/conversations/{conversation_id}/restore")
async def admin_restore(
    conversation_id: str,
    body: RestoreConversationRequest,
    current_user: CurrentUser = Depends(require_admin),
):
    return await _proxy_admin_request(
        "POST",
        f"/conversations/{conversation_id}/restore",
        current_user,
        body=body.model_dump(),
    )


@app.get("/api/v1/admin/audit")
async def admin_audit(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: CurrentUser = Depends(require_admin),
):
    return await _proxy_admin_request(
        "GET",
        "/audit",
        current_user,
        params={"limit": limit, "offset": offset},
    )

# ---------------------------------------------------------------------------
# Skills Endpoints
# ---------------------------------------------------------------------------


@app.get(
    "/api/v1/skills",
    response_model=SkillListResponse,
    dependencies=[Depends(get_current_user)],
)
async def list_skills(type: str = None):
    """List all skills."""
    try:
        skill_type = SkillType(type) if type else None
        skills = skills_repo.list_skills(skill_type)
        return SkillListResponse(skills=skills, total=len(skills))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid skill type.")
    except Exception as e:
        logger.error("List skills error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.get(
    "/api/v1/skills/{skill_id}",
    response_model=Skill,
    dependencies=[Depends(get_current_user)],
)
async def get_skill(skill_id: str):
    """Get a skill by ID."""
    try:
        skill = skills_repo.get_skill(skill_id)
        if not skill:
            raise HTTPException(status_code=404, detail="Skill not found.")
        return skill
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Get skill error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.post(
    "/api/v1/skills", response_model=Skill, dependencies=[Depends(get_current_user)]
)
async def create_skill(request: SkillCreateRequest):
    """Create a new custom skill."""
    try:
        return skills_repo.create_skill(request)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Create skill error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.put(
    "/api/v1/skills/{skill_id}",
    response_model=Skill,
    dependencies=[Depends(get_current_user)],
)
async def update_skill(skill_id: str, request: SkillUpdateRequest):
    """Update a custom skill."""
    try:
        return skills_repo.update_skill(skill_id, request)
    except skills_repo.SkillNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except skills_repo.SkillSystemError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Update skill error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.delete("/api/v1/skills/{skill_id}", dependencies=[Depends(get_current_user)])
async def delete_skill(skill_id: str):
    """Delete a custom skill."""
    try:
        success = skills_repo.delete_skill(skill_id)
        if not success:
            raise HTTPException(status_code=404, detail="Skill not found.")
        return {"message": "Skill deleted successfully."}
    except skills_repo.SkillSystemError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Delete skill error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


# ---------------------------------------------------------------------------
# Document Endpoints & Real-time Events
# ---------------------------------------------------------------------------


class DocumentNotifyPayload(BaseModel):
    document_id: str
    filename: str
    status: str
    chunks_count: int = 0
    error: str | None = None


class DocumentEventBroadcaster:
    def __init__(self):
        self._listeners: set[asyncio.Queue] = set()
        self._lock = asyncio.Lock()

    async def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        async with self._lock:
            self._listeners.add(queue)
        return queue

    async def unsubscribe(self, queue: asyncio.Queue):
        async with self._lock:
            self._listeners.discard(queue)

    async def broadcast(self, data: dict):
        async with self._lock:
            listeners = list(self._listeners)
        for queue in listeners:
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                pass


document_broadcaster = DocumentEventBroadcaster()


@app.post("/internal/documents/{document_id}/notify")
async def notify_document_event(
    document_id: str,
    payload: DocumentNotifyPayload,
    x_internal_service_key: Annotated[str | None, Header()] = None,
):
    settings = get_settings()
    if settings.internal_service_key and x_internal_service_key != settings.internal_service_key:
        raise HTTPException(status_code=403, detail="Invalid internal key.")

    logger.info("Broadcasting document event for %s (%s): %s", document_id, payload.filename, payload.status)
    await document_broadcaster.broadcast(payload.model_dump())
    return {"status": "ok"}


@app.get("/api/v1/documents/events")
async def document_events_stream(request: Request):
    """Server-Sent Events stream for real-time document status updates."""
    queue = await document_broadcaster.subscribe()

    async def event_generator():
        try:
            yield "event: connected\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: document_status\ndata: {json.dumps(data)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            await document_broadcaster.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            **({"X-Chat-Turn-Id": turn_id} if turn_id else {}),
            **({"X-Chat-Message-Id": assistant_msg_id} if assistant_msg_id else {}),
        },
    )


def _find_reusable_document(store, content_hash: str, ext: str):
    """Check if an identical non-failed document already exists and is reusable."""
    existing = store.get_document_by_hash(content_hash)
    if not existing or existing.status == IngestionStatusEnum.FAILED:
        return None
    if existing.status in (IngestionStatusEnum.PENDING, IngestionStatusEnum.PROCESSING):
        return existing
    if not store.has_full_document(existing.document_id):
        return None
    if ext.lower() == ".pdf":
        try:
            docs = store.get_full_documents([existing.document_id])
            if docs:
                txt = docs[0].get("full_text") or ""
                pages = docs[0].get("page_count") or 1
                if pages > 1 and len(txt.strip()) < 500:
                    return None
        except Exception:
            pass
    return existing


@app.post("/api/v1/documents/upload", dependencies=[Depends(get_current_user)])
async def upload_document(file: UploadFile = File(...)):
    """Validate, claim, write to Claim-Check volume, and enqueue document to RabbitMQ."""
    settings = get_settings()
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

    try:
        existing = await asyncio.to_thread(_find_reusable_document, store, content_hash, ext)
        if existing:
            logger.info(
                "Duplicate upload '%s' -> reuse document %s (status=%s)",
                file.filename,
                existing.document_id,
                existing.status.value,
            )
            return DocumentUploadResponse(
                document_id=existing.document_id,
                filename=existing.filename,
                status=existing.status,
                message="Document already exists and was reused.",
            )

        document_id = str(uuid.uuid4())
        safe_filename = f"{document_id}{ext}"
        file_path = get_upload_dir() / safe_filename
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
            await publish_ingest_job(job, connection=_mq_connection)
        except Exception as mq_err:
            logger.error("Failed to publish upload job %s to RabbitMQ: %s", document_id, mq_err)
            await asyncio.to_thread(store.delete_document, document_id)
            await asyncio.to_thread(file_path.unlink, missing_ok=True)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Message broker unavailable. Please retry upload.",
            )

        try:
            await publish_status_event(
                DocumentStatusEvent(
                    document_id=document_id,
                    filename=file.filename,
                    status="pending",
                    stage="queued",
                    timestamp=datetime.now(timezone.utc).isoformat(),
                ),
                connection=_mq_connection,
            )
        except Exception as evt_err:
            logger.debug("Best-effort pending event publish notice: %s", evt_err)

        resp = DocumentUploadResponse(
            document_id=document_id,
            filename=file.filename,
            status=IngestionStatusEnum.PENDING,
            message="Document received and queued for processing.",
        )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content=resp.model_dump(mode="json"),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Document upload error: %s", str(e), exc_info=True)
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.get(
    "/api/v1/documents",
    response_model=DocumentListResponse,
    dependencies=[Depends(get_current_user)],
)
async def list_documents():
    """List all indexed documents directly from persistent StateStore."""
    try:
        docs = await asyncio.to_thread(get_state_store().list_documents)
        return DocumentListResponse(documents=docs, total=len(docs))
    except Exception as e:
        logger.error("List documents error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.delete("/api/v1/documents/{document_id}", dependencies=[Depends(get_current_user)])
async def delete_document(document_id: str):
    """Delete a document and its embeddings."""
    settings = get_settings()
    client = await _get_client()

    try:
        response = await client.delete(
            f"{settings.ingestion_service_url}/ingest/documents/{document_id}"
        )
        response.raise_for_status()
        return response.json()
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="Ingestion service unavailable.")
    except httpx.HTTPStatusError as e:
        try:
            detail = e.response.json().get("detail", "Delete failed.")
        except Exception:
            detail = "Delete failed."
        raise HTTPException(status_code=e.response.status_code, detail=detail)
    except Exception:
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.get(
    "/api/v1/documents/{document_id}/status",
    dependencies=[Depends(get_current_user)],
)
async def get_document_status(document_id: str):
    """Get the ingestion status of a document directly from persistent StateStore."""
    try:
        task = await asyncio.to_thread(get_state_store().get_task_status, document_id)
        if not task:
            raise HTTPException(status_code=404, detail="Document status not found.")
        return task
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Get document status error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


# ---------------------------------------------------------------------------
# OneDrive/SharePoint Endpoints (Phase 2)
# ---------------------------------------------------------------------------


@app.post("/api/v1/onedrive/sync", dependencies=[Depends(get_current_user)])
async def trigger_onedrive_sync():
    """Trigger a manual sync from OneDrive/SharePoint."""
    settings = get_settings()
    client = await _get_client()

    try:
        response = await client.post(f"{settings.onedrive_connector_url}/onedrive/sync")
        response.raise_for_status()
        return response.json()
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503, detail="OneDrive Connector service unavailable."
        )
    except httpx.HTTPStatusError as e:
        try:
            detail = e.response.json().get("detail", "Sync failed.")
        except Exception:
            detail = "Sync failed."
        raise HTTPException(status_code=e.response.status_code, detail=detail)
    except Exception as e:
        logger.error("Sync trigger error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.get("/api/v1/onedrive/status", dependencies=[Depends(get_current_user)])
async def onedrive_sync_status():
    """Get the status of the last sync operation."""
    settings = get_settings()
    client = await _get_client()

    try:
        response = await client.get(
            f"{settings.onedrive_connector_url}/onedrive/status"
        )
        response.raise_for_status()
        return response.json()
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503, detail="OneDrive Connector service unavailable."
        )
    except Exception as e:
        logger.error("Sync status error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


@app.get("/api/v1/onedrive/auth-url", dependencies=[Depends(get_current_user)])
async def onedrive_auth_url():
    """Get the Microsoft login URL."""
    settings = get_settings()
    client = await _get_client()

    try:
        response = await client.get(
            f"{settings.onedrive_connector_url}/onedrive/auth-url"
        )
        response.raise_for_status()
        return response.json()
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503, detail="OneDrive Connector service unavailable."
        )
    except Exception as e:
        logger.error("Auth URL error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


# Note: No API key validation on the callback because Microsoft redirects the user's browser directly here!
@app.get("/api/v1/onedrive/callback")
async def onedrive_callback(request: Request):
    """Handle the OAuth callback from Microsoft."""
    settings = get_settings()
    client = await _get_client()

    try:
        # We must pass the exact query string (which contains the auth code) down to the connector
        query_string = request.url.query
        connector_url = f"{settings.onedrive_connector_url}/onedrive/callback"
        if query_string:
            connector_url = f"{connector_url}?{query_string}"

        # Don't follow redirects, just return the redirect back to the user's browser
        response = await client.get(connector_url, follow_redirects=False)

        from fastapi.responses import Response

        return Response(
            content=response.content,
            status_code=response.status_code,
            headers=dict(response.headers),
        )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503, detail="OneDrive Connector service unavailable."
        )
    except Exception as e:
        logger.error("Auth callback error: %s", str(e))
        raise HTTPException(status_code=500, detail="An error occurred.")


# ---------------------------------------------------------------------------
# Logs Endpoint (proxies to Loki)
# ---------------------------------------------------------------------------


@app.post(
    "/api/v1/logs",
    response_model=LogQueryResponse,
    dependencies=[Depends(get_current_user)],
)
async def query_logs(request: LogQueryRequest):
    """Query application logs via Loki."""
    settings = get_settings()
    client = await _get_client()

    try:
        # Build LogQL query
        label_filters = []
        if request.service:
            service_clean = request.service.replace("_", "-")
            label_filters.append(f'container_name=~".*{service_clean}.*"')

        label_selector = (
            "{" + ",".join(label_filters) + "}" if label_filters else '{container_name=~".+"}'
        )

        line_filters = ""
        if request.level:
            line_filters += f' |= "{request.level}"'
        if request.search:
            line_filters += f' |= "{request.search}"'

        logql = f"{label_selector}{line_filters}"

        params = {"query": logql, "limit": str(request.limit)}
        if request.start_time:
            params["start"] = str(int(request.start_time.timestamp() * 1e9))
        if request.end_time:
            params["end"] = str(int(request.end_time.timestamp() * 1e9))

        response = await client.get(
            f"{settings.loki_url}/loki/api/v1/query_range",
            params=params,
            timeout=30.0,
        )
        response.raise_for_status()
        data = response.json()

        # Parse Loki response into log entries
        logs = []
        results = data.get("data", {}).get("result", [])
        for stream in results:
            for value in stream.get("values", []):
                if len(value) >= 2:
                    from datetime import datetime, timezone

                    timestamp = datetime.fromtimestamp(
                        int(value[0]) / 1e9, tz=timezone.utc
                    )
                    import json as json_mod

                    try:
                        log_data = json_mod.loads(value[1])
                        logs.append(
                            LogEntry(
                                timestamp=timestamp,
                                service=log_data.get("service", "unknown"),
                                level=log_data.get("level", "INFO"),
                                message=log_data.get("message", value[1]),
                                request_id=log_data.get("request_id"),
                            )
                        )
                    except (json_mod.JSONDecodeError, KeyError):
                        logs.append(
                            LogEntry(
                                timestamp=timestamp,
                                service="unknown",
                                level="INFO",
                                message=value[1],
                            )
                        )

        return LogQueryResponse(logs=logs, total=len(logs))

    except httpx.ConnectError:
        logger.warning("Loki unavailable for log query.")
        return LogQueryResponse(logs=[], total=0)
    except Exception as e:
        logger.error("Log query error: %s", str(e))
        return LogQueryResponse(logs=[], total=0)


# ---------------------------------------------------------------------------
# Health Endpoint
# ---------------------------------------------------------------------------


@app.get("/api/v1/health", response_model=HealthResponse)
async def health_check():
    """Aggregated health check from all services."""
    settings = get_settings()
    client = await _get_client()
    services = []

    # Check each downstream service
    for name, url in [
        ("ingestion", f"{settings.ingestion_service_url}/ingest/health"),
        ("rag_engine", f"{settings.rag_engine_service_url}/rag/health"),
    ]:
        try:
            resp = await client.get(url, timeout=5.0)
            resp.raise_for_status()
            data = resp.json()
            services.append(ServiceHealth(**data))
        except Exception:
            services.append(
                ServiceHealth(service=name, status="unhealthy", details="unreachable")
            )

    # Check RabbitMQ connectivity
    mq_ok = await check_rabbitmq_health(_mq_connection)
    services.append(
        ServiceHealth(
            service="rabbitmq",
            status="healthy" if mq_ok else "unhealthy",
            details="connected" if mq_ok else "unreachable",
        )
    )

    # Gateway is healthy if it can respond
    services.insert(
        0, ServiceHealth(service="gateway", status="healthy", version="0.1.0")
    )

    overall = "healthy" if all(s.status == "healthy" for s in services) else "degraded"
    return HealthResponse(
        status=overall,
        services=services,
        model_name=settings.ollama_model,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
