import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
from openai import APIConnectionError, RateLimitError

from memhub.agent.extractor import Extractor
from memhub.providers.llm import (
    TRUNC_MARKER,
    LLMClient,
    LLMOutputTruncatedError,
    StaticSystemPrompt,
    chunk_text_for_llm,
    fit_chat_prompt,
    is_chinese,
    merge_extract_results,
    truncate_middle,
)
from memhub.providers.usage import UsageEvent
from memhub.sdk_models import ChatMessage


def _make_client():
    return LLMClient(base_url="https://api.test/v1", api_key="sk-x", model="gpt-test")


def _completion(message: dict) -> dict:
    return {
        "id": "1",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-test",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
    }


@respx.mock
async def test_chat_json_parses_fenced_content():
    route = respx.post("https://api.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json=_completion(
                {"role": "assistant", "content": '```json\n{"facts": ["a"]}\n```'}
            ),
        )
    )
    result = await _make_client().chat_json(system="s", user="u")
    assert result == {"facts": ["a"]}
    assert route.called


@respx.mock
async def test_chat_json_regex_fallback():
    respx.post("https://api.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json=_completion(
                {"role": "assistant", "content": 'noise before {"k": 1} trailing'}
            ),
        )
    )
    result = await _make_client().chat_json(system="s", user="u")
    assert result == {"k": 1}


@respx.mock
async def test_chat_json_sends_json_mode_by_default():
    route = respx.post("https://api.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200, json=_completion({"role": "assistant", "content": "{}"})
        )
    )
    await _make_client().chat_json(system="s", user="u")
    body = json.loads(route.calls.last.request.content)
    assert body["response_format"] == {"type": "json_object"}
    assert "json" in body["messages"][1]["content"].lower()


@respx.mock
async def test_chat_json_passes_extra_body():
    client = LLMClient(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model="gpt-test",
        extra_body={"thinking": {"type": "disabled"}},
    )
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock(message=MagicMock(content="{}"))]
    create = AsyncMock(return_value=mock_resp)
    client.client.chat.completions.create = create  # type: ignore[method-assign]
    await client.chat_json(system="s", user="u")
    assert create.call_args.kwargs["extra_body"] == {"thinking": {"type": "disabled"}}


@respx.mock
async def test_chat_json_usage_callback():
    """The usage callback must report the parsed call's tokens exactly once.

    The reply must be non-empty: `chat_json` retries once on an empty result (`{}` / `[]`),
    which would legitimately produce two usage events and makes the assertion below
    measure the retry policy instead of the callback.
    """
    events: list[UsageEvent] = []

    def _cb(event: UsageEvent) -> None:
        events.append(event)

    route = respx.post("https://api.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                **_completion(
                    {
                        "role": "assistant",
                        "content": '{"facts": []}',
                        "reasoning_content": "",
                    }
                ),
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 7,
                    "total_tokens": 18,
                    "completion_tokens_details": {"reasoning_tokens": 0},
                    "prompt_tokens_details": {"cached_tokens": 5},
                },
            },
        )
    )
    client = LLMClient(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model="gpt-test",
        usage_callback=_cb,
    )
    await client.chat_json(system="s", user="u")
    assert route.called
    assert route.call_count == 1
    assert len(events) == 1
    assert events[0].kind == "chat_json"
    assert events[0].prompt_tokens == 11
    assert events[0].completion_tokens == 7
    assert events[0].latency_ms >= 0
    assert events[0].reasoning_tokens == 0
    assert events[0].reasoning_chars == 0
    assert events[0].cached_tokens == 5
    assert events[0].usage_reported is True


@respx.mock
@pytest.mark.parametrize(
    ("usage", "expected_reported"),
    [
        (None, False),
        ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, True),
    ],
)
async def test_chat_text_distinguishes_missing_usage_from_reported_zero(
    usage: dict | None,
    expected_reported: bool,
) -> None:
    respx.post("https://api.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                **_completion({"role": "assistant", "content": "ok"}),
                "usage": usage,
            },
        )
    )
    client = _make_client()
    events: list[UsageEvent] = []
    client.usage_callback = events.append
    try:
        assert await client.chat_text(system="s", user="u") == "ok"
    finally:
        await client.aclose()
    (event,) = events
    assert event.success is True
    assert event.usage_reported is expected_reported
    assert event.cached_tokens is None
    assert event.prompt_tokens == event.completion_tokens == 0


@respx.mock
@pytest.mark.parametrize("kind", ["chat_json", "chat_text"])
@pytest.mark.parametrize("status", [None, 429])
async def test_chat_transport_failure_records_one_attempt(
    kind: str,
    status: int | None,
) -> None:
    route = respx.post("https://api.test/v1/chat/completions")
    if status is None:
        route.mock(side_effect=httpx.ConnectError("connection failed"))
        error_type = APIConnectionError
    else:
        route.mock(return_value=httpx.Response(status, json={"error": "rate limited"}))
        error_type = RateLimitError
    client = _make_client()
    events: list[UsageEvent] = []
    client.usage_callback = events.append
    try:
        with pytest.raises(error_type):
            await getattr(client, kind)(system="s", user="u")
    finally:
        await client.aclose()
    assert route.call_count == 1
    (event,) = events
    assert event.kind == kind
    assert event.model == client.model
    assert event.success is False
    assert event.attempt == 1
    assert event.status_code == status
    assert event.latency_ms >= 0
    assert event.usage_reported is False
    assert event.cached_tokens is None


async def test_failure_usage_callback_cannot_replace_provider_error() -> None:
    client = _make_client()
    original = APIConnectionError(request=httpx.Request("POST", "https://api.test/v1"))
    create = AsyncMock(side_effect=original)
    client.client.chat.completions.create = create  # type: ignore[method-assign]

    def _broken_callback(_event: UsageEvent) -> None:
        raise RuntimeError("telemetry failed")

    client.usage_callback = _broken_callback
    try:
        with pytest.raises(APIConnectionError) as exc:
            await client.chat_json(system="s", user="u")
    finally:
        await client.aclose()
    assert exc.value is original
    create.assert_awaited_once()


@respx.mock
async def test_chat_json_disabled_json_mode_omits_response_format():
    route = respx.post("https://api.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200, json=_completion({"role": "assistant", "content": "[]"})
        )
    )
    # client-level json_mode off
    await LLMClient(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model="gpt-test",
        json_mode=False,
    ).chat_json(system="s", user="u")
    body = json.loads(route.calls.last.request.content)
    assert "response_format" not in body

    # per-call override off
    await _make_client().chat_json(system="s", user="u", json_object=False)
    body2 = json.loads(route.calls.last.request.content)
    assert "response_format" not in body2


@pytest.mark.parametrize(
    "text,expected",
    [
        ("你好，世界，这是一段中文文本", True),
        ("This is purely English text only", False),
        ("", False),
        ("hello 你好 world test more english here", False),
    ],
)
def test_is_chinese(text, expected):
    assert is_chinese(text) is expected


def test_fit_chat_prompt_keeps_system_truncates_user_middle():
    system = "s" * 3000
    user = "u" * 5000
    out_system, out_user = fit_chat_prompt(system, user, max_chars=6000)
    assert out_system == system
    assert len(out_system) + len(out_user) <= 6000
    assert out_user.startswith("u")
    assert out_user.endswith("u")
    assert TRUNC_MARKER in out_user


def test_truncate_middle_head_tail():
    text = "a" * 100
    out = truncate_middle(text, 40)
    assert len(out) == 40
    assert out.startswith("a")
    assert out.endswith("a")
    assert TRUNC_MARKER in out


@respx.mock
async def test_chat_json_chunks_oversized_content():
    calls: list[dict] = []

    def _record(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        idx = len(calls)
        letter = chr(ord("a") + idx - 1)
        content = f'{{"facts": [{{"content": "fact-{letter}", "tags": []}}]}}'
        return httpx.Response(
            200, json=_completion({"role": "assistant", "content": content})
        )

    respx.post("https://api.test/v1/chat/completions").mock(side_effect=_record)
    client = LLMClient(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model="gpt-test",
        input_max_chars=84,
    )
    tmpl = "SYS:{content}"
    source = "y" * 120
    try:
        result = await client.chat_json_for_content(
            content=source,
            build_system=lambda c: tmpl.format(content=c),
            merge_results=merge_extract_results,
        )
    finally:
        await client.aclose()
    assert len(calls) == len(result["facts"]) == 4
    chunks = []
    for call in calls:
        system, user = (message["content"] for message in call["messages"])
        chunk = user.removesuffix("\nReply with json.")
        assert system == tmpl.format(content=chunk)
        assert len(system) + len(user) <= client.input_max_chars
        chunks.append(chunk)
    assert "".join(chunks) == source


@respx.mock
async def test_system1_chunks_long_conversation_without_header_only_requests() -> None:
    route = respx.post("https://api.test/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(
                200,
                json=_completion(
                    {"role": "assistant", "content": f'{{"facts": ["{fact}"]}}'}
                ),
            )
            for fact in ("first", "second")
        ],
    )
    now = "2026-11-21T00:00:00+00:00"
    content = "x" * 36_000 + "middle evidence" + "y" * 36_000
    source = (
        "Conversation:\n"
        "Recent context (for reference resolution only; never extract new facts from it):\n"
        "(none)\n\n"
        "Current messages (extract durable memories only from these messages):\n"
        f"[user]: {content} (message_id=0)"
    )
    client = LLMClient(
        base_url="https://api.test/v1",
        api_key="sk-x",
        model="gpt-test",
        input_max_chars=71_680,
    )
    try:
        result = await Extractor(llm=client).extract_system1(
            content=content,
            current_time=now,
            current_messages=[ChatMessage(role="user", content=content)],
        )
    finally:
        await client.aclose()
    assert route.call_count == 2
    assert result["facts"] == ["first", "second"]
    chunks = []
    systems = []
    for call in route.calls:
        messages = json.loads(call.request.content)["messages"]
        system, user = (message["content"] for message in messages)
        assert len(system) + len(user) <= client.input_max_chars
        assert system.count(now) == 1 and now not in user
        chunk = user.removesuffix("\nReply with json.")
        assert len(chunk) > 2000 and chunk not in system
        chunks.append(chunk)
        systems.append(system)
    assert systems[0] == systems[1]
    assert "".join(chunks) == source


async def test_static_extraction_splits_once_on_output_truncation(monkeypatch):
    client = _make_client()
    reply = AsyncMock(
        side_effect=[
            ({"facts": ["incomplete"]}, True),
            ({"facts": ["first"]}, False),
            ({"facts": ["second"]}, False),
        ]
    )
    monkeypatch.setattr(client, "_chat_json_once", reply)
    try:
        result = await client.chat_json_for_content(
            content="a" * 200,
            build_system=StaticSystemPrompt("Extract facts"),
            merge_results=merge_extract_results,
        )
    finally:
        await client.aclose()
    assert result["facts"] == ["first", "second"]
    assert [len(call.kwargs["user"]) for call in reply.await_args_list] == [
        200,
        100,
        100,
    ]


def test_chunk_text_for_llm_prefers_newlines():
    text = ("line\n" * 30).strip()
    chunks = chunk_text_for_llm(text, 42)
    assert len(chunks) >= 2
    assert len(chunks[0]) == 40
    assert chunks[0].endswith("\n")
    assert "".join(chunks) == text


@respx.mock
async def test_chat_json_raises_when_reply_is_cut_at_max_tokens():
    """A reply stopped by ``max_tokens`` mid-JSON is not an empty answer: retrying the
    same request is cut again, so it raises instead of returning ``{}``."""
    route = respx.post("https://api.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                **_completion(
                    {"role": "assistant", "content": '{"candidates": [{"task": "a'}
                ),
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": '{"candidates": [{"task": "a',
                        },
                        "finish_reason": "length",
                    }
                ],
            },
        )
    )
    with pytest.raises(LLMOutputTruncatedError):
        await _make_client().chat_json(system="s", user="u", max_tokens=16)
    assert route.call_count == 1
