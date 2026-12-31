# -*- coding: utf-8 -*-
"""
@author:XuMing(xuming624@qq.com)
@description: Optional per-call usage telemetry for LLM and embedding providers.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class UsageEvent:
    """One provider API attempt or an embedding reuse observation."""

    kind: str
    model: str
    latency_ms: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    text_chars: int = 0
    batch_size: int = 0
    success: bool = True
    attempt: int = 1
    status_code: int | None = None
    reasoning_tokens: int | None = None
    reasoning_chars: int | None = None
    cached_tokens: int | None = None
    usage_reported: bool = False


UsageCallback = Callable[[UsageEvent], None]
_STAGE: ContextVar[str] = ContextVar("model_usage_stage", default="unclassified")


@contextmanager
def usage_stage(stage: str) -> Iterator[None]:
    token = _STAGE.set(stage)
    try:
        yield
    finally:
        _STAGE.reset(token)


class ModelUsage:
    """Process-local totals. Never retain prompts or request payloads."""

    def __init__(self) -> None:
        self.started_at = int(time.time())
        self._totals: dict[tuple[str, str, str], Counter[str]] = {}

    def record(self, event: UsageEvent) -> None:
        row = self._totals.setdefault(
            (_STAGE.get(), event.kind, event.model), Counter()
        )
        if event.kind == "embed_reuse":
            row["reused_inputs"] += event.batch_size
            return
        row["attempts"] += 1
        row["failed"] += int(not event.success)
        row["missing_usage"] += int(not event.usage_reported)
        row["input_tokens"] += event.prompt_tokens
        row["output_tokens"] += event.completion_tokens
        row["items"] += event.batch_size
        if event.reasoning_tokens is not None:
            row["reasoning_tokens"] += event.reasoning_tokens
        if event.cached_tokens is not None:
            row["cached_tokens"] += event.cached_tokens
        if event.status_code is not None and event.status_code >= 400:
            row[f"http_{event.status_code}"] += 1

    def snapshot(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "stages": [
                {"stage": stage, "kind": kind, "model": model, **counts}
                for (stage, kind, model), counts in sorted(self._totals.items())
            ],
        }


def tokens_from_usage(resp: Any) -> tuple[int, int]:
    """Read prompt/completion token counts from an OpenAI chat completion response.

    Args:
        resp: OpenAI chat completion response

    Returns:
        tuple[int, int]: prompt_tokens, completion_tokens
    """
    usage = resp.usage
    if usage is None:
        return 0, 0
    return int(usage.prompt_tokens or 0), int(usage.completion_tokens or 0)
