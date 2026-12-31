import asyncio
import json

import httpx
import pytest
import respx
from openai import APIStatusError

from memhub.config import EMBED_CHARS_PER_TOKEN, EMBED_MAX_TOKENS
from memhub.providers.embedding import EmbedService
from memhub.providers.usage import UsageEvent


def _make_service(dim: int = 4, model: str = "embed-test") -> EmbedService:
    return EmbedService(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model=model,
        dim=dim,
    )


def _embed_response(vectors: list[list[float]]) -> dict:
    return {
        "object": "list",
        "model": "embed-test",
        "data": [
            {"object": "embedding", "index": i, "embedding": v}
            for i, v in enumerate(vectors)
        ],
        "usage": {"prompt_tokens": 1, "total_tokens": 1},
    }


@respx.mock
async def test_embed_single():
    respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(200, json=_embed_response([[0.1, 0.2, 0.3, 0.4]]))
    )
    vec = await _make_service().embed("hello")
    assert vec == [0.1, 0.2, 0.3, 0.4]


@respx.mock
async def test_embed_batch():
    respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(
            200, json=_embed_response([[0.1, 0.2, 0.3, 0.4], [0.5, 0.6, 0.7, 0.8]])
        )
    )
    vecs = await _make_service().embed_batch(["a", "b"])
    assert vecs == [[0.1, 0.2, 0.3, 0.4], [0.5, 0.6, 0.7, 0.8]]


async def test_embed_batch_empty_returns_empty():
    assert await _make_service().embed_batch([]) == []


@respx.mock
async def test_embed_batch_never_sends_dimensions_param():
    captured: dict = {}

    def _record_request(request: httpx.Request) -> httpx.Response:
        captured["json"] = json.loads(request.content)
        return httpx.Response(
            200, json=_embed_response([[0.1, 0.2, 0.3, 0.4]])
        )

    respx.post("https://api.test/v1/embeddings").mock(side_effect=_record_request)
    await _make_service(dim=4096, model="qwen3-embedding-8b").embed("hello")
    assert "dimensions" not in captured["json"]
    assert captured["json"]["model"] == "qwen3-embedding-8b"


@respx.mock
async def test_embed_batch_bge_m3_omits_dimensions():
    captured: dict = {}

    def _record_request(request: httpx.Request) -> httpx.Response:
        captured["json"] = json.loads(request.content)
        return httpx.Response(200, json=_embed_response([[0.1] * 4]))

    respx.post("https://api.test/v1/embeddings").mock(side_effect=_record_request)
    await _make_service(dim=1024, model="embed").embed("hello")
    assert "dimensions" not in captured["json"]


@respx.mock
async def test_embed_batch_usage_callback():
    events: list[UsageEvent] = []

    def _cb(event: UsageEvent) -> None:
        events.append(event)

    respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(200, json=_embed_response([[0.1, 0.2, 0.3, 0.4]]))
    )
    svc = _make_service()
    svc.usage_callback = _cb
    await svc.embed_batch(["hello"])
    assert len(events) == 1
    assert events[0].kind == "embed_batch"
    assert events[0].text_chars == 5
    assert events[0].batch_size == 1
    assert events[0].prompt_tokens == 1
    assert events[0].usage_reported is True
    assert events[0].success is True


@respx.mock
@pytest.mark.parametrize("usage", [None, {"total_tokens": 23}, {"prompt_tokens": 0}])
async def test_embed_usage_distinguishes_missing_usage_from_reported_zero(usage):
    response = _embed_response([[1.0] * 4])
    if usage is None:
        response.pop("usage")
    else:
        response["usage"] = usage
    respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(200, json=response)
    )
    events: list[UsageEvent] = []
    svc = _make_service()
    svc.usage_callback = events.append
    await svc.embed("hello")
    assert len(events) == 1
    assert events[0].prompt_tokens == 0
    assert events[0].usage_reported is (usage is not None and "prompt_tokens" in usage)
    await svc.aclose()


@respx.mock
async def test_embed_batch_long_text_head_truncated():
    long_text = "徐" * (EMBED_MAX_TOKENS + 100)
    captured: dict = {}

    def _record_request(request: httpx.Request) -> httpx.Response:
        captured["json"] = json.loads(request.content)
        n = len(captured["json"]["input"])
        return httpx.Response(
            200,
            json=_embed_response([[float(i + 1)] * 4 for i in range(n)]),
        )

    respx.post("https://api.test/v1/embeddings").mock(side_effect=_record_request)
    svc = EmbedService(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model="embed-test",
        dim=4,
        input_max_tokens=EMBED_MAX_TOKENS,
        chars_per_token=EMBED_CHARS_PER_TOKEN,
    )
    max_bytes = svc.input_max_bytes
    vecs = await svc.embed_batch([long_text, "hi"])
    sent = captured["json"]["input"]
    assert len(sent) == 2
    assert len(sent[0].encode("utf-8")) <= max_bytes
    assert len(sent[0].encode("utf-8")) < len(long_text.encode("utf-8"))
    assert sent[0] == long_text[: len(sent[0])]
    assert sent[1] == "hi"
    assert len(vecs) == 2
    assert len(vecs[0]) == 4


def test_embed_max_tokens_derived_char_budget():
    svc = EmbedService(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model="embed-test",
        input_max_tokens=8192,
        chars_per_token=2.5,
    )
    assert svc.input_max_chars == 20480
    assert svc.input_max_bytes == 8192
    assert svc.input_max_bytes <= svc.input_max_tokens
    assert svc.input_max_tokens == 8192


def test_default_embed_budget_fits_dense_text_under_the_token_limit():
    """The byte cap really keeps dense Unicode within cl100k_base's token limit.

    Character-only truncation used to send more tokens than the configured limit.
    """
    import tiktoken

    encoding = tiktoken.get_encoding("cl100k_base")
    svc = EmbedService(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model="embed-test",
        input_max_tokens=8192,
        chars_per_token=2.5,
    )
    for dense_text in ("徐" * 10_000, "\U00010000" * 10_000, "a!?~" * 10_000):
        chopped = svc._truncate_for_embedding(
            dense_text, svc.input_max_chars, svc.input_max_bytes
        )
        assert len(chopped.encode("utf-8")) <= svc.input_max_bytes
        assert len(encoding.encode(chopped)) <= svc.input_max_tokens


@respx.mock
async def test_embedding_transport_failure_is_not_retried():
    route = respx.post("https://api.test/v1/embeddings").mock(return_value=httpx.Response(503))
    svc = _make_service()
    with pytest.raises(APIStatusError):
        await svc.embed("hello")
    assert route.call_count == 1 and svc.client.max_retries == 0
    await svc.aclose()


@respx.mock
async def test_generation_transport_failure_is_not_retried():
    from memhub.providers.llm import LLMClient
    route = respx.post("https://api.test/v1/chat/completions").mock(return_value=httpx.Response(503))
    llm = LLMClient(base_url="https://api.test/v1", api_key="sk-x", model="test")
    with pytest.raises(APIStatusError):
        await llm.chat_json(system="test", user="test")
    assert route.call_count == 1 and llm.client.max_retries == 0
    await llm.aclose()


@respx.mock
async def test_embed_cache_keeps_the_most_recently_used_texts():
    """A full cache evicts the least recently used text, not new ones."""
    route = respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(200, json=_embed_response([[0.1, 0.2, 0.3, 0.4]]))
    )
    svc = EmbedService(
        base_url="https://api.test/v1", api_key="sk-x", model="embed-test", dim=4,
        cache_size=2,
    )
    await svc.embed("a")
    await svc.embed("b")
    await svc.embed_batch(["a", "b", "a"])  # hits: "a" is now most recent
    await svc.embed("c")  # evicts "b"
    assert route.call_count == 3
    await svc.embed("a")
    await svc.embed("c")
    assert route.call_count == 3
    await svc.embed("b")
    assert route.call_count == 4


@respx.mock
async def test_embed_cache_size_zero_caches_nothing():
    route = respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(200, json=_embed_response([[0.1, 0.2, 0.3, 0.4]]))
    )
    svc = EmbedService(
        base_url="https://api.test/v1", api_key="sk-x", model="embed-test", dim=4,
        cache_size=0,
    )
    await svc.embed("a")
    await svc.embed("a")
    assert route.call_count == 2


@respx.mock
async def test_embed_batch_deduplicates_exact_prepared_text_and_preserves_order():
    def reply(request: httpx.Request) -> httpx.Response:
        vectors = {"x": [1.0] * 4, " x": [2.0] * 4, "徐徐": [3.0] * 4}
        response = _embed_response([vectors[t] for t in json.loads(request.content)["input"]])
        response["data"].reverse()  # API indices, not wire order, identify the inputs.
        response["usage"] = {"prompt_tokens": 17, "total_tokens": 17}
        return httpx.Response(200, json=response)

    route = respx.post("https://api.test/v1/embeddings").mock(side_effect=reply)
    events: list[UsageEvent] = []
    svc = EmbedService(
        base_url="https://api.test/v1", api_key="sk-x", model="embed-test", dim=4,
        input_max_tokens=6, chars_per_token=2, usage_callback=events.append,
    )
    assert await svc.embed("x") == [1.0] * 4
    assert await svc.embed_batch(["徐徐甲", "x", " x", "徐徐乙", " x"]) == [
        [3.0] * 4, [1.0] * 4, [2.0] * 4, [3.0] * 4, [2.0] * 4,
    ]
    assert await svc.embed("徐徐丙") == [3.0] * 4
    assert route.call_count == 2
    assert json.loads(route.calls.last.request.content)["input"] == ["徐徐", " x"]
    assert not {"徐徐", "x", " x"}.intersection(svc._cache)
    attempts = [event for event in events if event.kind == "embed_batch"]
    assert [(event.batch_size, event.prompt_tokens) for event in attempts] == [(1, 17), (2, 17)]
    assert [event.batch_size for event in events if event.kind == "embed_reuse"] == [3, 1]
    await svc.aclose()


@respx.mock
async def test_concurrent_direct_batch_and_queue_share_vector_when_leader_cancelled():
    started = asyncio.Event()
    release = asyncio.Event()
    events: list[UsageEvent] = []
    requests: list[list[str]] = []

    async def reply(request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["input"]
        requests.append(inputs)
        if inputs == ["same"]:
            started.set()
            await release.wait()
        vectors = {"same": [1.0] * 4, "new": [2.0] * 4}
        return httpx.Response(200, json=_embed_response([vectors[t] for t in inputs]))

    respx.post("https://api.test/v1/embeddings").mock(side_effect=reply)
    svc = EmbedService(
        base_url="https://api.test/v1", api_key="sk-x", model="embed-test", dim=4,
        cache_size=0, queue_batch_window_ms=60_000, usage_callback=events.append,
    )
    leader = asyncio.create_task(svc.embed("same"))
    await asyncio.wait_for(started.wait(), timeout=1)
    queued = asyncio.create_task(svc.embed_queued("same"))
    batch = asyncio.create_task(svc.embed_batch(["same", "new", "same"]))
    await asyncio.sleep(0)  # Both waiters joined before cancelling the initiating caller.
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    release.set()
    assert await asyncio.wait_for(queued, timeout=1) == [1.0] * 4
    assert await asyncio.wait_for(batch, timeout=1) == [[1.0] * 4, [2.0] * 4, [1.0] * 4]
    assert requests == [["same"], ["new"]]
    assert sum(event.batch_size for event in events if event.kind == "embed_reuse") == 3
    await svc.aclose()


@respx.mock
async def test_direct_lookup_serves_a_pending_queued_text_without_the_window():
    route = respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(200, json=_embed_response([[1.0] * 4]))
    )
    svc = EmbedService(
        base_url="https://api.test/v1", api_key="sk-x", model="embed-test", dim=4,
        cache_size=0, queue_batch_window_ms=60_000,
    )
    queued = asyncio.create_task(svc.embed_queued("x"))
    await asyncio.sleep(0)
    assert route.call_count == 0
    assert await asyncio.wait_for(svc.embed("x"), timeout=1) == [1.0] * 4
    assert await asyncio.wait_for(queued, timeout=1) == [1.0] * 4
    assert route.call_count == 1
    await svc.aclose()


@respx.mock
@pytest.mark.parametrize(("batch_size", "window_ms"), [(3, 60_000), (32, 0)])
async def test_embed_queued_flushes_by_threshold_or_window(batch_size, window_ms):
    route = respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(200, json=_embed_response([[1.0] * 4, [2.0] * 4]))
    )
    svc = EmbedService(
        base_url="https://api.test/v1", api_key="sk-x", model="embed-test", dim=4,
        queue_batch_size=batch_size, queue_batch_window_ms=window_ms,
    )
    vectors = await asyncio.wait_for(
        asyncio.gather(svc.embed_queued("x"), svc.embed_queued("y"), svc.embed_queued("x")),
        timeout=1,
    )
    assert vectors == [[1.0] * 4, [2.0] * 4, [1.0] * 4]
    assert route.call_count == 1
    assert json.loads(route.calls.last.request.content)["input"] == ["x", "y"]
    assert await svc.embed("y") == [2.0] * 4
    assert route.call_count == 1
    await svc.aclose()


@respx.mock
async def test_failed_physical_request_is_counted_once_for_all_waiters_and_can_retry():
    started = asyncio.Event()
    release = asyncio.Event()
    events: list[UsageEvent] = []

    async def fail(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return httpx.Response(503)

    route = respx.post("https://api.test/v1/embeddings").mock(side_effect=fail)
    svc = _make_service()
    svc.usage_callback = events.append
    first = asyncio.create_task(svc.embed("same"))
    await asyncio.wait_for(started.wait(), timeout=1)
    second = asyncio.create_task(svc.embed_batch(["same", "same"]))
    await asyncio.sleep(0)
    release.set()
    failures = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 1)
    assert all(isinstance(error, APIStatusError) for error in failures)
    assert route.call_count == 1
    attempts = [event for event in events if event.kind == "embed_batch"]
    assert len(attempts) == 1
    assert attempts[0].success is False
    assert attempts[0].status_code == 503
    assert attempts[0].usage_reported is False
    assert [event.batch_size for event in events if event.kind == "embed_reuse"] == [2]
    route.mock(return_value=httpx.Response(200, json=_embed_response([[1.0] * 4])))
    assert await svc.embed("same") == [1.0] * 4
    assert route.call_count == 2
    await svc.aclose()


@respx.mock
async def test_invalid_response_indices_fail_the_whole_batch_without_caching():
    invalid = _embed_response([[1.0] * 4, [2.0] * 4])
    invalid["data"][1]["index"] = 0
    route = respx.post("https://api.test/v1/embeddings").mock(
        return_value=httpx.Response(200, json=invalid)
    )
    events: list[UsageEvent] = []
    svc = _make_service()
    svc.usage_callback = events.append
    with pytest.raises(ValueError, match="indices"):
        await svc.embed_batch(["x", "y"])
    assert len(events) == 1
    assert events[0].success is False
    assert events[0].usage_reported is True
    route.mock(return_value=httpx.Response(200, json=_embed_response([[3.0] * 4])))
    assert await svc.embed("x") == [3.0] * 4
    assert route.call_count == 2
    await svc.aclose()


@respx.mock
async def test_close_cancels_active_and_queued_waiters_without_flushing_the_queue():
    started = asyncio.Event()
    events: list[UsageEvent] = []

    async def reply(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["input"] == ["active"]
        started.set()
        await asyncio.Event().wait()
        pytest.fail("The active request should have been cancelled")

    respx.post("https://api.test/v1/embeddings").mock(side_effect=reply)
    svc = EmbedService(
        base_url="https://api.test/v1", api_key="sk-x", model="embed-test", dim=4,
        queue_batch_window_ms=60_000, usage_callback=events.append,
    )
    active = asyncio.create_task(svc.embed("active"))
    await asyncio.wait_for(started.wait(), timeout=1)
    pending = asyncio.create_task(svc.embed_queued("pending"))
    await asyncio.sleep(0)
    await asyncio.wait_for(svc.aclose(), timeout=1)
    failures = await asyncio.wait_for(
        asyncio.gather(active, pending, return_exceptions=True), timeout=1,
    )
    assert all(isinstance(error, asyncio.CancelledError) for error in failures)
    assert len(events) == 1
    assert events[0].kind == "embed_batch" and events[0].success is False
