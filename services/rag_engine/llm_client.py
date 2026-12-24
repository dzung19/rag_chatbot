"""Ollama LLM client for text generation.

Supports both streaming and non-streaming generation via Ollama's /api/chat endpoint.
Supports structured messages (system/user separation), CPU inference optimizations,
and persistent HTTP connection pooling.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
from typing import AsyncGenerator, Optional

import httpx  # type: ignore[import]

logger = logging.getLogger(__name__)


class LLMQueueTimeoutError(TimeoutError):
    pass


class OllamaLLMClient:
    """Async client for Ollama LLM inference with concurrency control."""

    def __init__(
        self,
        ollama_host: str = "http://ollama:11434",
        model: str = "gemma4:latest",
        timeout: int = 300,
        num_threads: Optional[int] = None,
        max_concurrency: int = 3,
        queue_timeout: int = 120,
        num_ctx: int = 8192,
    ):
        self.ollama_host = ollama_host.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.num_threads = num_threads
        self.max_concurrency = max_concurrency
        self.queue_timeout = queue_timeout
        self.num_ctx = num_ctx
        self._client: Optional[httpx.AsyncClient] = None
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._lock: Optional[asyncio.Lock] = None
        self._active_count = 0
        self._waiting_count = 0

    @property
    def active_requests(self) -> int:
        """Current number of requests actively executing LLM generation."""
        return self._active_count

    @property
    def waiting_requests(self) -> int:
        """Number of requests queued waiting for an available LLM slot."""
        return self._waiting_count

    def _get_semaphore(self) -> asyncio.Semaphore:
        """Lazy-initialize asyncio.Semaphore on the active running event loop."""
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrency)
            self._lock = asyncio.Lock()
        return self._semaphore

    @asynccontextmanager
    async def acquire_slot(self) -> AsyncGenerator[dict, None]:
        """Acquire a concurrency slot before querying Ollama LLM.

        Queues incoming requests when all slots are occupied.
        Times out if waiting exceeds queue_timeout seconds.
        """
        sem = self._get_semaphore()
        self._waiting_count += 1
        try:
            if self._active_count >= self.max_concurrency:
                logger.warning(
                    "LLM busy (%d/%d active, %d waiting). Request queued.",
                    self._active_count,
                    self.max_concurrency,
                    self._waiting_count,
                )
            try:
                async with asyncio.timeout(self.queue_timeout):
                    await sem.acquire()
            except TimeoutError as error:
                logger.error(
                    "LLM queue timeout after %ds (active: %d, waiting: %d)",
                    self.queue_timeout,
                    self._active_count,
                    self._waiting_count,
                )
                raise LLMQueueTimeoutError(
                    f"LLM request timed out waiting in queue ({self.queue_timeout}s)."
                ) from error
        finally:
            # Luôn giảm đúng 1 lần, dù acquire thành công, timeout hay bị hủy.
            self._waiting_count -= 1

        self._active_count += 1
        try:
            yield {
                "active": self._active_count,
                "waiting": self._waiting_count,
            }
        finally:
            # Luôn trả slot đúng 1 lần.
            self._active_count -= 1
            sem.release()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout, connect=30.0),
                limits=httpx.Limits(
                    max_keepalive_connections=10,
                    max_connections=20,
                    keepalive_expiry=60.0,
                ),
            )
        return self._client

    def _build_options(
        self,
        temperature: float = 0.7,
        num_ctx: Optional[int] = None,
        num_predict: int = 1024,
        repeat_penalty: float = 1.1,
        top_p: float = 0.9,
        top_k: int = 40,
    ) -> dict:
        """Construct CPU-optimized inference options for Ollama."""
        opts: dict = {
            "temperature": temperature,
            "num_ctx": num_ctx if num_ctx is not None else self.num_ctx,
            "num_predict": num_predict,
            "repeat_penalty": repeat_penalty,
            "top_p": top_p,
            "top_k": top_k,
        }
        if self.num_threads and self.num_threads > 0:
            opts["num_thread"] = self.num_threads
        return opts

    def _prepare_messages(
        self,
        prompt: Optional[str] = None,
        messages: Optional[list[dict]] = None,
    ) -> list[dict]:
        """Format input into role-based messages for Ollama /api/chat."""
        if messages is not None:
            return messages
        if prompt is not None:
            return [{"role": "user", "content": prompt}]
        raise ValueError("Either 'prompt' or 'messages' must be provided.")

    async def generate(
        self,
        prompt: Optional[str] = None,
        messages: Optional[list[dict]] = None,
        temperature: float = 0.7,
        num_predict: int = 1024,
        num_ctx: Optional[int] = None,
    ) -> str:
        """Generate a complete (non-streaming) response with concurrency limiting.

        Args:
            prompt: Full prompt string (fallback if messages not supplied).
            messages: List of message dicts with role and content keys.
            temperature: Sampling temperature.
            num_predict: Maximum tokens to generate.
            num_ctx: Optional context window size override.

        Returns:
            Generated text response.
        """
        async with self.acquire_slot():
            client = await self._get_client()
            chat_messages = self._prepare_messages(prompt=prompt, messages=messages)
            options = self._build_options(
                temperature=temperature,
                num_predict=num_predict,
                num_ctx=num_ctx,
            )

            response = await client.post(
                f"{self.ollama_host}/api/chat",
                json={
                    "model": self.model,
                    "messages": chat_messages,
                    "stream": False,
                    "options": options,
                },
            )
            if response.status_code != 200:
                try:
                    err_msg = response.json().get("error", response.text)
                except Exception:
                    err_msg = response.text
                raise RuntimeError(
                    f"Ollama trả về lỗi {response.status_code}: {err_msg} (Model: '{self.model}')"
                )
            data = response.json()
            return data.get("message", {}).get("content", "")

    async def generate_stream(
        self,
        prompt: Optional[str] = None,
        messages: Optional[list[dict]] = None,
        temperature: float = 0.7,
        num_predict: int = 1024,
        num_ctx: Optional[int] = None,
    ) -> AsyncGenerator[str, None]:
        async with self.acquire_slot():
            client = await self._get_client()
            chat_messages = self._prepare_messages(
                prompt=prompt,
                messages=messages,
            )
            options = self._build_options(
                temperature=temperature,
                num_predict=num_predict,
                num_ctx=num_ctx,
            )

            content_chars = 0
            thinking_chars = 0
            frame_count = 0
            received_done = False

            logger.info(
                "Ollama stream start: model=%s num_predict=%d",
                self.model,
                num_predict,
            )

            async with client.stream(
                "POST",
                f"{self.ollama_host}/api/chat",
                json={
                    "model": self.model,
                    "messages": chat_messages,
                    "think": False,
                    "stream": True,
                    "options": options,
                },
            ) as response:
                if response.status_code != 200:
                    error_body = await response.aread()
                    try:
                        err_json = json.loads(error_body)
                        err_msg = err_json.get("error", error_body.decode(errors="ignore"))
                    except Exception:
                        err_msg = error_body.decode(errors="ignore")
                    raise RuntimeError(
                        f"Ollama trả về lỗi {response.status_code}: {err_msg} (Model: '{self.model}')"
                    )

                async for line in response.aiter_lines():
                    if not line.strip():
                        continue

                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError as error:
                        raise RuntimeError(
                            "Ollama returned an invalid JSON stream frame."
                        ) from error

                    if not isinstance(data, dict):
                        raise RuntimeError(
                            "Ollama returned an unexpected stream frame."
                        )

                    frame_count += 1

                    if data.get("error"):
                        # Không ghi nguyên error payload vào log.
                        logger.error(
                            "Ollama returned an error frame: model=%s",
                            self.model,
                        )
                        raise RuntimeError(
                            "Ollama reported an error during generation."
                        )

                    message = data.get("message") or {}
                    if not isinstance(message, dict):
                        raise RuntimeError(
                            "Ollama returned an invalid message."
                        )

                    content = message.get("content") or ""
                    thinking = message.get("thinking") or ""

                    if not isinstance(content, str):
                        raise RuntimeError(
                            "Ollama returned non-text content."
                        )

                    if isinstance(thinking, str):
                        thinking_chars += len(thinking)

                    if content:
                        if content_chars == 0:
                            logger.info(
                                "Ollama first content received."
                            )
                        content_chars += len(content)
                        yield content

                    if data.get("done"):
                        received_done = True
                        logger.info(
                            "Ollama stream completed: frames=%d "
                            "content_chars=%d thinking_chars=%d "
                            "done_reason=%s prompt_tokens=%s "
                            "output_tokens=%s",
                            frame_count,
                            content_chars,
                            thinking_chars,
                            data.get("done_reason"),
                            data.get("prompt_eval_count"),
                            data.get("eval_count"),
                        )
                        break

            if not received_done:
                raise RuntimeError(
                    "Ollama stream ended without a completion frame."
                )

            if content_chars == 0:
                raise RuntimeError(
                    "Ollama completed without answer content."
                )

    async def health_check(self) -> bool:
        """Check if Ollama is reachable and model is loaded."""
        try:
            client = await self._get_client()
            response = await client.get(
                f"{self.ollama_host}/api/tags",
                timeout=10.0,
            )
            response.raise_for_status()
            model_names = {
                model.get("name")
                for model in response.json().get("models", [])
                if isinstance(model, dict) and model.get("name")
            }
            expected_names = {self.model}
            if ":" not in self.model:
                expected_names.add(f"{self.model}:latest")
            return not model_names.isdisjoint(expected_names)
        except Exception:
            return False

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
