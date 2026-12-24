"""RAG Query Engine Service — Retrieves context and generates answers.

Pipeline: Query → Preprocess → Parallel Hybrid Search (Vector + BM25) → RRF →
          Prompt Building (with Context Budgeting) → LLM (Gemma 4 CPU) →
          LaTeX Cleaning → Stream Response (SSE).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
import httpx
from typing import AsyncGenerator

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from shared.config import Settings, get_settings
from shared.logging_config import RequestLoggingMiddleware, setup_logging
from shared.models import (
    ChatRequest, ChatResponse, DeliveryToExportData, DeliveryToExportRequest,
    IngestionStatusEnum, ServiceHealth, SourceDocument,
)
from shared.security import SecurityHeadersMiddleware
from shared.sqlite_db import get_sqlite_connection
from shared.state_store import get_state_store

from retriever import Retriever
from prompt_builder import build_rag_messages, build_rag_prompt
from llm_client import OllamaLLMClient
from shared import skills_repo
from contextlib import aclosing

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

setup_logging("rag_engine", os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

app = FastAPI(
    title="RAG Query Engine Service",
    version="0.1.0",
    docs_url="/rag/docs",
    openapi_url="/rag/openapi.json",
)

app.add_middleware(RequestLoggingMiddleware, service_name="rag_engine")
app.add_middleware(SecurityHeadersMiddleware)

# ---------------------------------------------------------------------------
# Service clients (initialized lazily)
# ---------------------------------------------------------------------------

_retriever = None
_llm_client = None


def _get_retriever() -> Retriever:
    global _retriever
    if _retriever is None:
        settings = get_settings()
        _retriever = Retriever(
            qdrant_url=settings.qdrant_url,
            qdrant_api_key=settings.qdrant_api_key,
            collection_name=settings.qdrant_collection,
            ollama_host=settings.ollama_host,
            embed_model=settings.ollama_embed_model,
        )
    return _retriever


def _get_llm_client() -> OllamaLLMClient:
    global _llm_client
    if _llm_client is None:
        settings = get_settings()
        _llm_client = OllamaLLMClient(
            ollama_host=settings.ollama_host,
            model=settings.ollama_model,
            timeout=max(settings.ollama_timeout, 900),
            num_threads=settings.ollama_num_threads,
            max_concurrency=settings.llm_max_concurrency,
            queue_timeout=settings.llm_queue_timeout,
            num_ctx=settings.ollama_num_ctx,
        )
    return _llm_client


# ---------------------------------------------------------------------------
# LaTeX Arrow Post-Processing Helpers
# ---------------------------------------------------------------------------

def _clean_latex_arrows(text: str) -> str:
    """Clean LaTeX math arrow blocks and ASCII arrows to standard Unicode arrows."""
    if not text:
        return ""
    # 1. LaTeX math blocks: $\rightarrow$, $\leftarrow$, etc.
    text = re.sub(
        r"\$\s*\\(?:right|left|up|down)arrow\s*\$",
        lambda m: (
            "→"
            if "right" in m.group(0).lower()
            else "←"
            if "left" in m.group(0).lower()
            else "↑"
            if "up" in m.group(0).lower()
            else "↓"
        ),
        text,
        flags=re.IGNORECASE,
    )
    # 2. Bare LaTeX arrow commands
    text = re.sub(
        r"\\(?:right|left|up|down)arrow\b",
        lambda m: (
            "→"
            if "right" in m.group(0).lower()
            else "←"
            if "left" in m.group(0).lower()
            else "↑"
            if "up" in m.group(0).lower()
            else "↓"
        ),
        text,
        flags=re.IGNORECASE,
    )
    # 3. Double arrows and to
    text = re.sub(
        r"\$\s*\\(?:Right|Left)arrow\s*\$",
        lambda m: "⇒" if "Right" in m.group(0) else "⇐",
        text,
    )
    text = re.sub(
        r"\\(?:Right|Left)arrow\b",
        lambda m: "⇒" if "Right" in m.group(0) else "⇐",
        text,
    )
    text = re.sub(r"\$\s*\\to\s*\$", "→", text)
    text = re.sub(r"\\to\b", "→", text)
    # 4. Clean residual math-wrapped arrows: $→$
    text = re.sub(r"\$\s*([→←↑↓⇒⇐])\s*\$", r"\1", text)
    # 5. ASCII arrows
    text = (
        text.replace("-->", "→")
        .replace("->", "→")
        .replace("==>", "⇒")
        .replace("=>", "⇒")
    )
    return text


async def _clean_stream_tokens(
    token_gen: AsyncGenerator[str, None],
) -> AsyncGenerator[str, None]:
    """Buffer stream tokens to detect and convert LaTeX arrows before SSE emit."""
    buffer = ""
    async for token in token_gen:
        buffer += token
        cleaned = _clean_latex_arrows(buffer)

        # Check for incomplete LaTeX patterns in the tail
        tail = cleaned[-25:]
        indices = [tail.find(ch) for ch in ["$", "\\", "-", "="] if tail.find(ch) != -1]

        if indices:
            first_trigger = min(indices)
            split_point = len(cleaned) - len(tail) + first_trigger
            to_yield = cleaned[:split_point]
            buffer = cleaned[split_point:]
            if to_yield:
                yield to_yield
        else:
            yield cleaned
            buffer = ""

    if buffer:
        yield _clean_latex_arrows(buffer)


# ---------------------------------------------------------------------------
# Document Readiness Gate (Anti-Race-Condition for Async RabbitMQ Ingestion)
# ---------------------------------------------------------------------------


def _check_documents_readiness_sync(document_ids: list[str], mode: str) -> tuple[str, str | None]:
    """Check whether selected documents are ready for the requested execution mode."""
    store = get_state_store()
    all_ready = True

    for doc_id in document_ids:
        doc = store.get_document(doc_id)
        task = store.get_task_status(doc_id)

        if mode == "business-compare":
            has_full = store.has_full_document(doc_id)
            if not has_full:
                try:
                    conn = get_sqlite_connection()
                    try:
                        cur = conn.execute(
                            "SELECT 1 FROM full_documents WHERE document_id = ?",
                            (doc_id,),
                        )
                        has_full = cur.fetchone() is not None
                    finally:
                        conn.close()
                except Exception:
                    has_full = False
            if has_full:
                continue
            if task and task.status == IngestionStatusEnum.FAILED:
                fname = doc.filename if doc else doc_id
                err = task.error_message or "Lỗi không xác định"
                return "failed", f"Xử lý tài liệu '{fname}' thất bại: {err}"
            all_ready = False
        else:
            if task and task.status == IngestionStatusEnum.FAILED:
                fname = doc.filename if doc else doc_id
                err = task.error_message or "Lỗi không xác định"
                return "failed", f"Xử lý tài liệu '{fname}' thất bại: {err}"
            if not task or task.status != IngestionStatusEnum.COMPLETED:
                all_ready = False

    return ("ready", None) if all_ready else ("waiting", None)


async def _wait_for_selected_documents(
    selected_document_ids: list[str],
    mode: str = "rag",
    timeout_seconds: float | None = None,
    poll_interval: float = 0.5,
) -> tuple[bool, str | None]:
    """Wait until selected documents become ready for querying or comparing.

    - In `business-compare` mode: unblocks as soon as `full_documents` exists for all IDs
      (i.e. worker finished OCR/parse, `text_ready=True`) without waiting for embeddings.
    - In standard `rag` mode: waits until all IDs reach `completed` status.
    """
    if not selected_document_ids:
        return True, None

    settings = get_settings()
    max_wait = float(
        timeout_seconds if timeout_seconds is not None else settings.doc_ready_wait_timeout
    )
    deadline = time.monotonic() + max_wait

    while True:
        try:
            state, err_msg = await asyncio.to_thread(
                _check_documents_readiness_sync,
                selected_document_ids,
                mode,
            )
        except Exception as exc:
            logger.debug("Document readiness poll notice: %s", exc)
            state, err_msg = "waiting", None

        if state == "ready":
            return True, None
        if state == "failed":
            return False, err_msg

        if time.monotonic() >= deadline:
            return (
                False,
                f"Hết thời gian chờ ({int(max_wait)}s) xử lý tài liệu đính kèm. Vui lòng thử lại sau.",
            )
        await asyncio.sleep(poll_interval)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.post("/rag/query/sync", response_model=ChatResponse)
async def query_sync(
    request: ChatRequest,
    settings: Settings = Depends(get_settings),
):
    """Non-streaming RAG query — returns complete response."""
    start_time = time.perf_counter()

    try:
        # 0. Resolve skills
        main_skill = None
        if request.skill_id:
            main_skill = skills_repo.get_skill(request.skill_id)
            
        modifier_skills = []
        for mod_id in request.modifier_skill_ids:
            mod = skills_repo.get_skill(mod_id)
            if mod:
                modifier_skills.append(mod)
                
        # Apply overrides
        top_k = request.top_k
        temperature = request.temperature
        if main_skill:
            if main_skill.top_k_override is not None:
                top_k = main_skill.top_k_override
            if main_skill.temperature_override is not None:
                temperature = main_skill.temperature_override

        # 0.5 Wait for asynchronously queued documents if selected
        if request.selected_document_ids:
            wait_mode = "business-compare" if request.skill_id == "business-compare" else "rag"
            ready, wait_err = await _wait_for_selected_documents(
                request.selected_document_ids,
                mode=wait_mode,
            )
            if not ready:
                return ChatResponse(
                    answer=wait_err or "Tài liệu đính kèm chưa sẵn sàng.",
                    sources=[],
                    query=request.query,
                    model=settings.ollama_model,
                    processing_time_ms=round((time.perf_counter() - start_time) * 1000, 1),
                )

        # 1. Retrieve relevant context (bypassing vector search if business-compare)
        retriever = _get_retriever()
        if request.skill_id == "business-compare":
            if not request.selected_document_ids or len(request.selected_document_ids) != 2:
                logger.warning(
                    "Skill 'business-compare' requires exactly 2 documents, but got %d: %s",
                    len(request.selected_document_ids) if request.selected_document_ids else 0,
                    request.selected_document_ids,
                )
                return ChatResponse(
                    answer="Chế độ So sánh Nghiệp vụ yêu cầu chính xác 2 tài liệu để đối chiếu. Vui lòng đính kèm đủ 2 file.",
                    sources=[],
                    query=request.query,
                    model=settings.ollama_model,
                    processing_time_ms=round((time.perf_counter() - start_time) * 1000, 1),
                )

            logger.info(
                "Skill 'business-compare' active with 2 documents: %s. Fetching full documents (bypassing RAG).",
                request.selected_document_ids,
            )
            results = retriever.get_full_documents(request.selected_document_ids)
            if len(results) < 2:
                for _ in range(3):
                    await asyncio.sleep(0.5)
                    results = retriever.get_full_documents(request.selected_document_ids)
                    if len(results) == 2:
                        break

            if len(results) < 2:
                logger.warning(
                    "Could not load full documents for IDs %s (found %d/2).",
                    request.selected_document_ids,
                    len(results),
                )
                return ChatResponse(
                    answer=f"Không thể tải đủ nội dung 2 tài liệu để đối chiếu (tìm thấy {len(results)}/2 tài liệu). Vui lòng kiểm tra lại tài liệu và thử lại.",
                    sources=[],
                    query=request.query,
                    model=settings.ollama_model,
                    processing_time_ms=round((time.perf_counter() - start_time) * 1000, 1),
                )

            # Auto-identify which is Checklist and which is BL, reordering if necessary
            if len(results) == 2:
                from compare_engine import resolve_compare_roles
                doc_checklist, doc_bl, role_meta = resolve_compare_roles(results[0], results[1])
                results = [doc_checklist, doc_bl]
                logger.info(
                    "COMPARE roles identified: checklist='%s', bl='%s', swapped=%s",
                    role_meta.get("checklist_filename"),
                    role_meta.get("bl_filename"),
                    role_meta.get("swapped"),
                )
        else:
            where_filter = (
                {"document_ids": request.selected_document_ids}
                if request.selected_document_ids
                else None
            )
            results = await retriever.search(
                request.query,
                top_k=top_k,
                where_filter=where_filter,
            )

        if not results:
            logger.info("No relevant context found for query: %s", request.query[:100])

        # 2. Build structured chat messages with token/character budgeting
        messages = build_rag_messages(
            query=request.query,
            context_chunks=results,
            main_skill=main_skill,
            modifier_skills=modifier_skills,
        )

        # 3. Generate answer via LLM
        llm = _get_llm_client()
        raw_answer = await llm.generate(
            messages=messages,
            temperature=temperature,
            num_predict=(
                4096
                if request.skill_id == "business-compare"
                else (2048 if request.skill_id == "policy-compliance" else 1024)
            ),
            num_ctx=24576 if request.skill_id == "business-compare" else None,
        )

        # Post-process to clean LaTeX math arrows to simple Unicode arrows
        answer = _clean_latex_arrows(raw_answer)
        if request.skill_id == "business-compare":
            try:
                from compare_engine import reconcile_compare_counts
            except ImportError:
                from services.rag_engine.compare_engine import reconcile_compare_counts
            answer = reconcile_compare_counts(answer)

        # 4. Build source documents with enriched metadata
        sources = [
            SourceDocument(
                document_id=r["metadata"].get("document_id", ""),
                filename=r["metadata"].get("filename", "unknown"),
                chunk_index=r["metadata"].get("chunk_index", 0),
                content=r["text"][:300],  # Truncate for response payload
                score=r["score"],
                page=r["metadata"].get("page"),
            )
            for r in results
        ]

        duration_ms = (time.perf_counter() - start_time) * 1000
        logger.info(
            "Query processed in %.1fms: '%s' → %d sources",
            duration_ms,
            request.query[:80],
            len(sources),
        )

        return ChatResponse(
            answer=answer,
            sources=sources,
            query=request.query,
            model=settings.ollama_model,
            processing_time_ms=round(duration_ms, 1),
        )

    except TimeoutError as te:
        logger.error("Sync query timed out in LLM queue: %s", str(te))
        raise HTTPException(
            status_code=503,
            detail="Hệ thống đang quá tải (hàng đợi xử lý LLM đã hết thời gian chờ). Vui lòng thử lại sau.",
        )
    except Exception as e:
        logger.error("RAG query failed: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=500, detail="An error occurred processing your query."
        )


@app.post("/rag/compare/delivery-to", response_model=DeliveryToExportData)
async def delivery_to_for_export(request: DeliveryToExportRequest):
    """Re-extract Delivery To values from the two source documents."""
    from compare_engine import (
        DELIVERY_TO_EQUIVALENT_BL_FIELDS, extract_delivery_to_comparison, resolve_compare_roles,
        extract_shipping_data_block, strip_shipping_data_block,
    )

    if len(set(request.document_ids)) != 2:
        raise HTTPException(status_code=400, detail="Cần hai chứng từ khác nhau.")
    documents = await asyncio.to_thread(_get_retriever().get_full_documents, request.document_ids)
    if len(documents) != 2:
        raise HTTPException(status_code=404, detail="Không tìm thấy đủ hai chứng từ nguồn.")
    checklist, bill, meta = resolve_compare_roles(documents[0], documents[1])
    roles = [meta["doc1_classification"], meta["doc2_classification"]]
    if {role["role"] for role in roles} != {"checklist", "bl"} or any(
        role["confidence"] <= 0.5 for role in roles
    ):
        raise HTTPException(status_code=422, detail="Không xác định chắc chắn vai trò hai chứng từ.")

    cl_text, bl_text = checklist["text"], bill["text"]
    result = extract_delivery_to_comparison(
        strip_shipping_data_block(cl_text),
        strip_shipping_data_block(bl_text),
        equivalent_bl_fields=DELIVERY_TO_EQUIVALENT_BL_FIELDS,
        cl_data=extract_shipping_data_block(cl_text),
        bl_data=extract_shipping_data_block(bl_text),
    )

    def reliable_value(candidates: list[str]) -> str | None:
        if len(candidates) != 1 or re.search(r"\.{3,}|…", candidates[0]):
            return None
        return candidates[0]

    bl_partial = result["bl_layout_ambiguous"]
    bl_value = (
        reliable_value([result["bl_layout_prefix"]])
        if bl_partial else reliable_value(result["bl_candidates"])
    )
    detail = result["detail"]
    if bl_partial and bl_value:
        detail += " Dữ liệu BL hiển thị là phần khớp bố cục, có thể chưa đầy đủ."

    return DeliveryToExportData(
        checklist_value=reliable_value(result["cl_candidates"]),
        bl_value=bl_value,
        bl_partial=bool(bl_partial and bl_value),
        detail=detail,
        needs_review=result["status"] == "KHÔNG HIỂU",
        status=result["status"],
        bl_absent=result["status"] == "KHÔNG TÌM THẤY",
    )


@app.post("/rag/query")
async def query_stream(request: ChatRequest):
    """Streaming RAG query — returns SSE stream with LaTeX arrow post-processing."""
    from sse_starlette.sse import EventSourceResponse

    async def event_generator():
        try:
            # 0. Resolve skills
            main_skill = None
            if request.skill_id:
                main_skill = skills_repo.get_skill(request.skill_id)

            modifier_skills = []
            for mod_id in request.modifier_skill_ids:
                mod = skills_repo.get_skill(mod_id)
                if mod:
                    modifier_skills.append(mod)

            # Apply overrides
            top_k = request.top_k
            temperature = request.temperature
            if main_skill:
                if main_skill.top_k_override is not None:
                    top_k = main_skill.top_k_override
                if main_skill.temperature_override is not None:
                    temperature = main_skill.temperature_override

            # 0.5 Wait for asynchronously queued documents if selected
            if request.selected_document_ids:
                wait_mode = "business-compare" if request.skill_id == "business-compare" else "rag"
                ready, wait_err = await _wait_for_selected_documents(
                    request.selected_document_ids,
                    mode=wait_mode,
                )
                if not ready:
                    err_text = wait_err or "Tài liệu đính kèm chưa sẵn sàng."
                    yield {"event": "sources", "data": json.dumps([])}
                    yield {"event": "token", "data": json.dumps(err_text, ensure_ascii=False)}
                    yield {"event": "done", "data": ""}
                    return

            # 1. Retrieve context (bypassing vector search if business-compare)
            retriever = _get_retriever()
            if request.skill_id == "business-compare":
                if not request.selected_document_ids or len(request.selected_document_ids) != 2:
                    logger.warning(
                        "Skill 'business-compare' requires exactly 2 documents, but got %d: %s",
                        len(request.selected_document_ids) if request.selected_document_ids else 0,
                        request.selected_document_ids,
                    )
                    warning_msg = "Chế độ So sánh Nghiệp vụ yêu cầu chính xác 2 tài liệu để đối chiếu. Vui lòng đính kèm đủ 2 file."
                    yield {"event": "sources", "data": json.dumps([])}
                    yield {"event": "token", "data": warning_msg}
                    yield {"event": "done", "data": json.dumps({"query": request.query, "total_chunks": 0})}
                    return

                logger.info(
                    "Skill 'business-compare' active with 2 documents: %s. Fetching full documents (bypassing RAG).",
                    request.selected_document_ids,
                )
                results = retriever.get_full_documents(request.selected_document_ids)
                if len(results) < 2:
                    for _ in range(3):
                        await asyncio.sleep(0.5)
                        results = retriever.get_full_documents(request.selected_document_ids)
                        if len(results) == 2:
                            break

                if len(results) < 2:
                    logger.warning(
                        "Could not load full documents for IDs %s (found %d/2).",
                        request.selected_document_ids,
                        len(results),
                    )
                    error_msg = f"Không thể tải đủ nội dung 2 tài liệu để đối chiếu (tìm thấy {len(results)}/2 tài liệu). Vui lòng kiểm tra lại tài liệu và thử lại."
                    yield {"event": "sources", "data": json.dumps([])}
                    yield {"event": "token", "data": error_msg}
                    yield {"event": "done", "data": json.dumps({"query": request.query, "total_chunks": 0})}
                    return

                # Auto-identify which is Checklist and which is BL, reordering if necessary
                if len(results) == 2:
                    from compare_engine import resolve_compare_roles
                    doc_checklist, doc_bl, role_meta = resolve_compare_roles(results[0], results[1])
                    results = [doc_checklist, doc_bl]
                    logger.info(
                        "COMPARE roles identified: checklist='%s', bl='%s', swapped=%s",
                        role_meta.get("checklist_filename"),
                        role_meta.get("bl_filename"),
                        role_meta.get("swapped"),
                    )
            else:
                where_filter = (
                    {"document_ids": request.selected_document_ids}
                    if request.selected_document_ids
                    else None
                )
                results = await retriever.search(
                    request.query,
                    top_k=top_k,
                    where_filter=where_filter,
                )

            # Send enriched sources first
            sources = [
                {
                    "document_id": r["metadata"].get("document_id", ""),
                    "filename": r["metadata"].get("filename", "unknown"),
                    "chunk_index": r["metadata"].get("chunk_index", 0),
                    "content": r["text"][:300],
                    "score": r["score"],
                    "page": r["metadata"].get("page"),
                    "heading": r["metadata"].get("heading"),
                }
                for r in results
            ]
            yield {"event": "sources", "data": json.dumps(sources)}

            logger.info(
                "COMPARE step=load_documents_done docs=%d chars=%s",
                len(results),
                [len(item.get("text") or "") for item in results],
            )
            # 2. Build structured messages with budgeting
            messages = build_rag_messages(
                query=request.query,
                context_chunks=results,
                main_skill=main_skill,
                modifier_skills=modifier_skills,
            )
            
            final_prompt = "\n".join(
                str(m.get("content") or "") for m in messages
            ).upper()

            compact = re.sub(r"\s+", "", final_prompt)

            logger.info(
                "Notify evidence: notify_label=%d audenshaw=%d calka=%d",
                compact.count("NOTIFYPARTY"),
                final_prompt.count("AUDENSHAW"),
                final_prompt.count("CALKA"),
            )
            # 3. Stream LLM response through the arrow cleaner
            llm = _get_llm_client()
            output_chars = 0
            output_events = 0

            async with aclosing(
                llm.generate_stream(
                    messages=messages,
                    temperature=temperature,
                    num_predict=(
                        4096
                        if request.skill_id == "business-compare"
                        else (2048 if request.skill_id == "policy-compliance" else 1024)
                    ),
                    num_ctx=(
                        24576
                        if request.skill_id == "business-compare"
                        else None
                    ),
                )
            ) as token_gen:
                async with aclosing(
                    _clean_stream_tokens(token_gen)
                ) as cleaned:
                    if request.skill_id == "business-compare":
                        buffered_tokens: list[str] = []
                        async for token in cleaned:
                            if token:
                                buffered_tokens.append(token)
                        full_answer = "".join(buffered_tokens)
                        if full_answer:
                            try:
                                from compare_engine import reconcile_compare_counts
                            except ImportError:
                                from services.rag_engine.compare_engine import reconcile_compare_counts
                            full_answer = reconcile_compare_counts(full_answer)
                            output_events = 1
                            output_chars = len(full_answer)
                            yield {
                                "event": "token",
                                "data": json.dumps(
                                    full_answer,
                                    ensure_ascii=False,
                                ),
                            }
                    else:
                        async for token in cleaned:
                            if not token:
                                continue

                            if output_events == 0:
                                logger.info(
                                    "RAG first token event emitted."
                                )

                            output_events += 1
                            output_chars += len(token)

                            yield {
                                "event": "token",
                                "data": json.dumps(
                                    token,
                                    ensure_ascii=False,
                                ),
                            }

            if output_chars == 0:
                raise RuntimeError(
                    "No answer content remained after stream cleaning."
                )

            yield {"event": "done", "data": ""}

        except (TimeoutError, httpx.TimeoutException) as te:
            logger.error("Streaming query timed out in LLM queue: %s", str(te))
            yield {
                "event": "error",
                "data": "Hệ thống đang quá tải (hàng đợi xử lý LLM đã hết thời gian chờ). Vui lòng thử lại sau giây lát.",
            }

        except Exception as e:
            logger.error("Streaming query failed: %s", str(e), exc_info=True)
            yield {"event": "error", "data": f"Lỗi xử lý phản hồi: {str(e)}"}

    return EventSourceResponse(event_generator())


@app.get("/rag/health", response_model=ServiceHealth)
async def health_check():
    """Health check endpoint."""
    settings = get_settings()
    ollama_ok = False
    concurrency_info = ""
    try:
        llm = _get_llm_client()
        ollama_ok = await llm.health_check()
        concurrency_info = f" | LLM Concurrency: {llm.active_requests}/{llm.max_concurrency} (queued: {llm.waiting_requests})"
    except Exception:
        pass

    if not ollama_ok:
        raise HTTPException(
            status_code=503,
            detail=f"Required Ollama model is unavailable: {settings.ollama_model}",
        )

    return ServiceHealth(
        service="rag_engine",
        status="healthy",
        version="0.1.0",
        details=f"Ollama: connected | Model: {settings.ollama_model}{concurrency_info}",
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8002)
