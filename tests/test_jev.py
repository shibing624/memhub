import asyncio

import httpx
import pytest
from conftest import FakeJev

from memhub.coding.reconciler import CodingMemoryReconciler
from memhub.coding.types import CodingMemory, CodingMemoryDraft
from memhub.providers.jev import JevClient
from memhub.providers.usage import ModelUsage, UsageEvent, usage_stage


def reply(request):
    import json

    body = json.loads(request.content)
    assert body["model"] == "jev-1.13.0"
    assert request.headers["Authorization"] == "Bearer test"
    return httpx.Response(
        200,
        json={
            "answers": {
                key: {
                    "type": "choice",
                    "choice": "YES",
                    "confidence": 0.9,
                    "probabilities": {"YES": 0.9, "NO": 0.1},
                }
                for key in body["questions"]
            },
            "usage": {"input_tokens": 12},
        },
    )


def questions(n):
    return {
        str(i): {
            "type": "choice",
            "instructions": "Decide",
            "criteria": {"YES": "yes", "NO": "no"},
        }
        for i in range(n)
    }


async def test_split_batches_and_injected_transport_authentication():
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as transport:
        jev = JevClient(
            endpoint="https://test/systemone",
            api_key="test",
            max_questions=2,
            http_client=transport,
        )
        answers = await jev.evaluate(state={"content": "中文"}, questions=questions(5))
        assert len(answers) == 5
        assert jev.request_count == 3 and jev.input_tokens == 36
        await jev.aclose()
        assert not transport.is_closed


async def test_client_concurrency_is_global_across_multiple_evaluations():
    active = peak = 0

    async def handler(req):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return reply(req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        jev = JevClient(
            endpoint="https://test",
            api_key="test",
            concurrency=3,
            max_questions=1,
            http_client=transport,
        )
        await asyncio.gather(
            *(jev.evaluate(state={}, questions=questions(4)) for _ in range(3))
        )
        assert peak == 3
        assert jev.request_count == 12


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"answers": {}},
        {
            "answers": {
                "0": {
                    "type": "choice",
                    "choice": "UNKNOWN",
                    "confidence": 1,
                    "probabilities": {"UNKNOWN": 1},
                }
            }
        },
        {"answers": {"0": {"type": "noul", "noul": 0.5}}},
    ],
)
async def test_invalid_response_never_becomes_a_write_decision(payload):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))
    ) as transport:
        jev = JevClient(endpoint="https://test", api_key="test", http_client=transport)
        with pytest.raises(ValueError):
            await jev.evaluate(state={}, questions=questions(1))
        assert jev.request_count == 1


async def test_transport_failure_is_not_retried_and_context_rejection():
    calls = 0
    events = []

    def handler(req):
        nonlocal calls
        calls += 1
        return httpx.Response(503) if calls == 1 else reply(req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        jev = JevClient(
            endpoint="https://test",
            api_key="test",
            http_client=transport,
            usage_callback=events.append,
        )
        with pytest.raises(httpx.HTTPStatusError):
            await jev.evaluate(state={}, questions=questions(1))
        assert calls == 1
        assert len(events) == 1
        assert [e.success for e in events] == [False]
        assert [e.status_code for e in events] == [503]
        assert [e.attempt for e in events] == [1]
        assert all(e.batch_size == 1 and e.latency_ms >= 0 for e in events)
        jev.max_question_chars = 100
        with pytest.raises(ValueError, match="context budget"):
            await jev.evaluate(state={"long": "x" * 200}, questions=questions(1))
        assert calls == 1


@pytest.mark.parametrize(
    "option",
    ["concurrency", "max_questions", "max_request_chars", "timeout"],
)
def test_invalid_limits(option):
    with pytest.raises(ValueError, match="positive"):
        JevClient(endpoint="https://test", api_key="test", **{option: 0})


async def test_null_fields_are_dropped_from_the_request_body():
    import json

    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return reply(request)

    state = {
        "drafts": [{"task": "t", "branch": None}],
        "current": [
            {
                "memory_id": "m",
                "branch": None,
                "history_versions": [{"branch": None, "text": "old"}],
            }
        ],
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
        jev = JevClient(endpoint="https://test", api_key="test", http_client=transport)
        await jev.evaluate(state=state, questions=questions(1))
        await jev.aclose()

    assert seen["state"] == {
        "drafts": [{"task": "t"}],
        "current": [{"memory_id": "m", "history_versions": [{"text": "old"}]}],
    }


def test_default_state_budget_stays_under_the_measured_server_cap():
    from memhub.config import Settings

    # System One rejects a state above ~52k characters with 422; the reconcilers
    # trim their state to this budget, so it has to stay clearly below.
    assert Settings().jev_max_question_chars <= 45_000


@pytest.mark.parametrize("reply", ["ADD_SUPPLEMENT", "NEED_CONTEXT"])
async def test_cited_evidence_keeps_exchanges_and_falls_back(reply):
    source = [
        {"role": "user", "content": "A different task"},
        {"role": "assistant", "content": "Other evidence"},
        {"role": "user", "content": "Document the timeout"},
        {"role": "assistant", "content": "Use a 10 second timeout"},
    ]
    draft = CodingMemoryDraft(
        task="Which timeout?", solution="10 seconds", source_message_ids=(3,)
    )
    signals = [{"seq": 0, "tool": "test", "ok": True}]
    jev = FakeJev(
        lambda *, state, questions: {
            next(iter(questions)): reply if len(state["source"]) == 2 else "RAW_ONLY"
        }
    )
    [op] = await CodingMemoryReconciler(jev=jev, compact_evidence=True).reconcile(
        [draft], [[]], source_messages=source, tool_signals=signals
    )
    assert jev.calls[0]["state"]["source"] == source[2:]
    assert jev.calls[0]["state"]["tool_signals"] == signals
    if reply == "NEED_CONTEXT":
        assert jev.calls[1]["state"]["source"] == source
        assert op.action == "RAW_ONLY"
    else:
        assert len(jev.calls) == 1
        assert op.action == "ADD"


async def test_selected_procedure_head_always_gets_full_evidence():
    source = [{"role": "user", "content": str(i)} for i in range(4)]
    draft = CodingMemoryDraft(task="t", solution="s", source_message_ids=(2,))
    head = CodingMemory(memory_id="head", user_id="u", task="t")
    jev = FakeJev({"0:target": "head", "0:action": "DELETE"})
    [op] = await CodingMemoryReconciler(jev=jev, compact_evidence=True).reconcile(
        [draft], [[head]], source_messages=source
    )
    assert op.action == "DELETE"
    assert jev.calls[-1]["state"]["source"] == source


def test_model_usage_distinguishes_reuse_failure_and_missing_usage():
    usage = ModelUsage()
    with usage_stage("recall"):
        usage.record(
            UsageEvent(kind="embed_reuse", model="emb", latency_ms=0, batch_size=2)
        )
        usage.record(
            UsageEvent(
                kind="embed_batch",
                model="emb",
                latency_ms=0,
                prompt_tokens=4,
                usage_reported=True,
            )
        )
    usage.record(
        UsageEvent(
            kind="jev", model="decision", latency_ms=0, success=False, status_code=429
        )
    )
    rows = {row["kind"]: row for row in usage.snapshot()["stages"]}
    assert rows["embed_reuse"]["stage"] == "recall"
    assert rows["embed_reuse"]["reused_inputs"] == 2
    assert "attempts" not in rows["embed_reuse"]
    assert rows["embed_batch"]["attempts"] == 1
    assert rows["embed_batch"]["missing_usage"] == 0
    assert rows["embed_batch"]["input_tokens"] == 4
    assert rows["jev"]["stage"] == "unclassified"
    assert rows["jev"]["missing_usage"] == rows["jev"]["http_429"] == 1
