"""
@author:XuMing(xuming624@qq.com)
@description: Async OpenAI-compatible embedding service with both a direct embed/embed_batch
path (search-side, low-latency) and a write-side embed_queued path that coalesces concurrent
single requests into one batch within a 200ms window or 32-item threshold (whichever first).
"""
import asyncio
import hashlib
import logging
import time
from collections import OrderedDict

import httpx
from openai import AsyncOpenAI

from memhub.config import (
    EMBED_CHARS_PER_TOKEN,
    EMBED_MAX_TOKENS,
)
from memhub.providers.usage import UsageCallback, UsageEvent

logger = logging.getLogger("memhub.embed")


def embedding_api_dimensions(model: str, dim: int) -> int | None:
    """Return ``dimensions`` for OpenAI embeddings API, or None to omit the parameter.

    qwen3-embedding / bge-m3 (vLLM served as ``embed``) reject matryoshka ``dimensions``.
    """
    name = (model or "").lower()
    if "qwen3-embedding" in name or "-for-online" in name:
        return None
    if name in ("embed",) or "bge-m3" in name or "bge_m3" in name:
        return None
    return dim if dim > 0 else None


class EmbedService:
    """Async embedding client with optional write-path batching queue."""

    DEFAULT_BATCH_SIZE = 32
    DEFAULT_BATCH_WINDOW_MS = 200.0
    DEFAULT_CACHE_SIZE = 10000

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        dim: int = 1536,
        timeout: int = 30,
        queue_batch_size: int = DEFAULT_BATCH_SIZE,
        queue_batch_window_ms: float = DEFAULT_BATCH_WINDOW_MS,
        cache_size: int = DEFAULT_CACHE_SIZE,
        input_max_tokens: int = EMBED_MAX_TOKENS,
        chars_per_token: float = EMBED_CHARS_PER_TOKEN,
        usage_callback: UsageCallback | None = None,
    ) -> None:
        self.model = model
        self.dim = dim
        self.input_max_tokens = input_max_tokens
        self.chars_per_token = chars_per_token
        self.input_max_chars = int(input_max_tokens * chars_per_token)
        # cl100k_base can spend four tokens on one Unicode codepoint and each
        # UTF-8 byte can contribute a token. Byte truncation therefore has a
        # tokenizer-independent upper bound on the number of tokens sent.
        self.input_max_bytes = input_max_tokens
        self.usage_callback = usage_callback
        self._api_dimensions = embedding_api_dimensions(model, dim)
        if self._api_dimensions is None:
            logger.info(
                "EmbedService model=%r: omitting API dimensions param (native model dims); "
                "set embed_dim to the model's output size for vector store alignment.",
                model,
            )
        self.client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=0,
            http_client=httpx.AsyncClient(timeout=timeout),
        )

        # LRU: a long-running process keeps embedding new texts, and the recent
        # ones (the query a recall embeds for each of its searches) must stay.
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._cache_size = cache_size

        # All registry changes are synchronous on the service's event loop.
        self._inflight: dict[str, asyncio.Future[list[float]]] = {}
        self._batch_tasks: set[asyncio.Task[None]] = set()
        self._queue_batch_size = queue_batch_size
        self._queue_batch_window_s = queue_batch_window_ms / 1000.0
        self._queue_pending: dict[str, int] = {}
        self._queue_pending_count = 0
        self._queue_flush_handle: asyncio.TimerHandle | None = None

    @staticmethod
    def _cache_key(text: str) -> str:
        # Avoid retaining the prepared text itself after the request completes.
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _cached(self, text: str) -> list[float] | None:
        """The cached vector of a prepared string, marked as most recently used."""
        if not self._cache:
            return None
        key = self._cache_key(text)
        vector = self._cache.get(key)
        if vector is not None:
            self._cache.move_to_end(key)
        return vector

    def _maybe_cache(self, text: str, vector: list[float]) -> None:
        """Insert a vector, evicting the least recently used entry when full."""
        if self._cache_size <= 0:
            return
        key = self._cache_key(text)
        self._cache[key] = vector
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)

    async def aclose(self) -> None:
        self._cancel_queue_timer()
        self._queue_pending.clear()
        self._queue_pending_count = 0
        for future in self._inflight.values():
            future.cancel()
        self._inflight.clear()
        tasks = tuple(self._batch_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.close()

    def _emit_usage(self, event: UsageEvent) -> None:
        if self.usage_callback is not None:
            try:
                self.usage_callback(event)
            except Exception:
                logger.exception("Embedding usage callback failed")

    def _record_reuse(self, count: int) -> None:
        if count and self.usage_callback is not None:
            self._emit_usage(UsageEvent(
                kind="embed_reuse", model=self.model, latency_ms=0, batch_size=count,
            ))

    async def _embed_prepared_batch(self, prepared: list[str]) -> list[list[float]]:
        """Call the embeddings API once, validating its input-to-vector mapping."""
        kwargs: dict = {"model": self.model, "input": prepared}
        if self._api_dimensions is not None:
            kwargs["dimensions"] = self._api_dimensions

        start = time.perf_counter()
        prompt_tokens = None
        success = False
        status_code = None
        try:
            resp = await self.client.embeddings.create(**kwargs)
            reported_tokens = getattr(getattr(resp, "usage", None), "prompt_tokens", None)
            if isinstance(reported_tokens, int):
                prompt_tokens = reported_tokens
            by_index = {item.index: item.embedding for item in resp.data}
            if len(resp.data) != len(prepared) or by_index.keys() != set(range(len(prepared))):
                raise ValueError("Embedding response indices do not match requested inputs")
            vectors = [by_index[index] for index in range(len(prepared))]
            success = True
            return vectors
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            raise
        finally:
            if self.usage_callback is not None:
                self._emit_usage(UsageEvent(
                    kind="embed_batch", model=self.model,
                    latency_ms=(time.perf_counter() - start) * 1000,
                    prompt_tokens=prompt_tokens if prompt_tokens is not None else 0,
                    usage_reported=prompt_tokens is not None,
                    text_chars=sum(len(p) for p in prepared), batch_size=len(prepared),
                    success=success, status_code=status_code,
                ))

    def _new_inflight(self, text: str) -> asyncio.Future[list[float]]:
        future: asyncio.Future[list[float]] = asyncio.get_running_loop().create_future()
        # A failed call can outlive all of its cancelled waiters.
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        self._inflight[text] = future
        return future

    def _dispatch(self, batch: dict[str, asyncio.Future[list[float]]]) -> None:
        task = asyncio.create_task(self._resolve_batch(batch))
        self._batch_tasks.add(task)
        task.add_done_callback(self._batch_tasks.discard)

    async def _resolve_batch(self, batch: dict[str, asyncio.Future[list[float]]]) -> None:
        try:
            vectors = await self._embed_prepared_batch(list(batch))
        except asyncio.CancelledError:
            for future in batch.values():
                future.cancel()
            raise
        except Exception as exc:  # noqa: BLE001 - deliver any request error to all waiters
            for future in batch.values():
                if not future.done():
                    future.set_exception(exc)
        else:
            for (text, future), vector in zip(batch.items(), vectors):
                if not future.done():
                    self._maybe_cache(text, vector)
                    future.set_result(vector)
        finally:
            for text, future in batch.items():
                if self._inflight.get(text) is future:
                    self._inflight.pop(text)

    @staticmethod
    def _truncate_for_embedding(text: str, max_chars: int, max_bytes: int) -> str:
        head = text[:max_chars] if max_chars > 0 else text
        raw = head.encode("utf-8")
        if max_bytes > 0 and len(raw) > max_bytes:
            return raw[:max_bytes].decode("utf-8", errors="ignore")
        return head

    def _prepare_texts(self, texts: list[str]) -> list[str]:
        max_chars = self.input_max_chars
        max_bytes = self.input_max_bytes
        prepared = [self._truncate_for_embedding(t, max_chars, max_bytes) for t in texts]
        n_truncated = sum(len(p) < len(t) for p, t in zip(prepared, texts))
        if n_truncated:
            logger.info(
                "embed_batch: %d of %d inputs over limit, head-truncated to ~%d chars "
                "and %d UTF-8 bytes (≈%d tokens); raw L1 anchors only, full text "
                "kept for extraction",
                n_truncated,
                len(texts),
                max_chars,
                max_bytes,
                self.input_max_tokens,
            )
        return prepared

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Embed each prepared text in input order without waiting for a batch window."""
        prepared = self._prepare_texts(texts)
        resolved: dict[str, list[float]] = {}
        waiting: dict[str, asyncio.Future[list[float]]] = {}
        batch: dict[str, asyncio.Future[list[float]]] = {}
        reused = 0
        for text in prepared:
            if text in waiting:
                reused += 1
                continue
            cached = self._cached(text)
            if cached is not None:
                resolved[text] = cached
                reused += 1
                continue
            future = self._inflight.get(text)
            if future is None:
                future = self._new_inflight(text)
                batch[text] = future
            else:
                reused += 1
                queued_count = self._queue_pending.pop(text, 0)
                if queued_count:
                    # A direct caller needs this queued key now, not at window end.
                    self._queue_pending_count -= queued_count
                    if not self._queue_pending:
                        self._cancel_queue_timer()
                    batch[text] = future
            waiting[text] = future

        if batch:
            self._dispatch(batch)
        self._record_reuse(reused)
        if waiting:
            vectors = await asyncio.gather(*(asyncio.shield(f) for f in waiting.values()))
            resolved.update(zip(waiting, vectors))
        return [resolved[text] for text in prepared]

    async def embed(self, text: str) -> list[float]:
        """Embed a single text directly (no queue), using the cache when possible."""
        return (await self.embed_batch([text]))[0]

    async def embed_queued(self, text: str) -> list[float]:
        """Embed a single text via the write-side queue: batches concurrent calls."""
        text = self._prepare_texts([text])[0]
        cached = self._cached(text)
        if cached is not None:
            self._record_reuse(1)
            return cached

        future = self._inflight.get(text)
        if future is None:
            future = self._new_inflight(text)
            self._queue_pending[text] = 0
        else:
            self._record_reuse(1)
        if text in self._queue_pending:
            self._queue_pending[text] += 1
            self._queue_pending_count += 1
            if self._queue_pending_count >= self._queue_batch_size:
                self._flush_queue()
            elif self._queue_flush_handle is None:
                self._queue_flush_handle = asyncio.get_running_loop().call_later(
                    self._queue_batch_window_s, self._flush_queue,
                )
        return await asyncio.shield(future)

    def _cancel_queue_timer(self) -> None:
        if self._queue_flush_handle is not None:
            self._queue_flush_handle.cancel()
            self._queue_flush_handle = None

    def _flush_queue(self) -> None:
        self._cancel_queue_timer()
        batch = {text: self._inflight[text] for text in self._queue_pending}
        self._queue_pending.clear()
        self._queue_pending_count = 0
        if batch:
            self._dispatch(batch)
