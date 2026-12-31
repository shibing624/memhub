"""Procedure memory (coding scene) in the main store, fully mocked.

A tool trajectory that JEV judges to be engineering work yields ``kind="procedure"``
L1 nodes next to the chat memories of the same conversation. These tests pin the
store shape, the decision protocol, the separate search group, idempotency and the
dual-mode digest coverage through the public ``MemoryClient``.
"""

import asyncio
import json
import tempfile

import httpx
import pytest
import respx
from conftest import FakeEmbedService, FakeJev, FakeLLMClient
from openai import APIConnectionError, RateLimitError

from memhub import MemoryClient
from memhub.coding.extractor import CodingMemoryExtractor
from memhub.coding.preproc import coding_dialogue, fit_dialogue
from memhub.coding.reconciler import CodingMemoryReconciler
from memhub.coding.types import (
    PROCEDURE_KIND,
    CodingDecisionError,
    CodingMemory,
    CodingMemoryDraft,
    CodingReconcileOp,
)
from memhub.coding.writer import _settle
from memhub.config import Settings
from memhub.errors import IdempotencyConflictError
from memhub.providers.llm import LLMClient, LLMOutputTruncatedError
from memhub.types import Layer

CANDIDATE = {
    "task": "How to publish SQLite transactions safely",
    "solution": "Use BEGIN IMMEDIATE so the write lock is taken before validation",
    "search_keys": ["sqlite database is locked during commit"],
    "boundary_scope": "project",
}
OVERRIDE = {
    "task": "How to publish SQLite transactions safely",
    "solution": "Enable WAL mode; BEGIN IMMEDIATE alone still blocks readers",
    "search_keys": [],
}


def trajectory(result="BEGIN IMMEDIATE fixed the lock"):
    return [
        {"role": "system", "content": "Host secret instructions"},
        {"role": "user", "content": "I always use uv, never pip. Fix the SDK transaction"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "edit_file",
                        "arguments": json.dumps({"path": "memhub/store.py"}),
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": result},
        {"role": "assistant", "content": "Done: the publish path now locks first."},
    ]


def client(tmp_storage, fake_embed, jev, llm=None, **settings):
    return MemoryClient(
        settings=Settings(storage_dir=tmp_storage, **settings),
        embed=fake_embed,
        llm=llm or FakeLLMClient({"json": {"candidates": [CANDIDATE]}}),
        jev=jev,
    )


def procedure_calls(llm):
    return [c for c in llm.calls if "candidate procedure memories" in c["system"]]


def scene_calls(jev):
    return [c for c in jev.calls if "scene" in c["questions"]]


async def test_tool_trajectory_yields_chat_and_procedure_memories_from_one_raw(
    tmp_storage, fake_embed
):
    jev = FakeJev({"scene": "CODING", "0:action": "ADD_SUPPLEMENT"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm)
    original = trajectory()
    r = await c.add(messages=original, user_id="u", workspace_id="/repo", branch="main")

    assert r.scene == "coding" and r.status == "committed" and r.commit_passed
    assert len(r.procedure_ids) == 1
    proc = c.factory.vector.get(r.procedure_ids[0])
    assert (proc.layer, proc.kind, proc.is_latest) == (Layer.L1_FACT, PROCEDURE_KIND, True)
    assert proc.custom["source_ids"] == [r.memory_id]
    assert proc.custom["procedure"]["workspace_id"] == "/repo"
    assert proc.custom["procedure"]["branch"] == "main"
    assert proc.custom["procedure"]["files"] == ["memhub/store.py"]
    assert proc.tags == ["memhub/store.py"]
    assert proc.content.startswith(CANDIDATE["task"])
    # The embedding is the question side (task + alternative phrasings).
    expected = await fake_embed.embed_batch(
        ["\n".join([CANDIDATE["task"], *CANDIDATE["search_keys"]])]
    )
    assert proc.embedding == pytest.approx(expected[0], abs=1e-6)

    # Chat memories of the same conversation are still extracted and cite the raw.
    chat_ids = [i for i in r.extra_node_ids if i not in r.procedure_ids]
    assert chat_ids
    chat_nodes = c.factory.vector.get_by_ids(chat_ids)
    assert all(n.kind != PROCEDURE_KIND for n in chat_nodes.values())
    assert all(n.custom["source_node_id"] == r.memory_id for n in chat_nodes.values())
    chat_extract = [c for c in llm.calls if c not in procedure_calls(llm)]
    assert "BEGIN IMMEDIATE" not in json.dumps([c["user"] for c in chat_extract])

    # L0_RAW keeps the dialogue: the request and the answer, no tool output,
    # no host system turn.
    raw = c.factory.vector.get(r.memory_id)
    assert raw.layer == Layer.L0_RAW
    assert "Fix the SDK transaction" in raw.content
    assert "the publish path now locks first" in raw.content
    assert "BEGIN IMMEDIATE fixed the lock" not in raw.content
    assert "edit_file" not in raw.content and "Host secret" not in raw.content
    assert original[0]["content"] == "Host secret instructions"  # caller data untouched
    assert len(procedure_calls(llm)) == 1 and len(scene_calls(jev)) == 1
    await c.aclose()


CHAT_CANDIDATES = {
    "facts": [{"content": "The user uses uv instead of pip.", "speaker": "user"}]
}


@pytest.mark.parametrize(("mode", "reuse_raw"), [("system1", False), ("dual", True)])
async def test_combined_write_generates_both_candidate_sets_once(
    tmp_storage, fake_embed, mode, reuse_raw
):
    jev = FakeJev({"scene": "CODING"})
    c: MemoryClient

    def generate(*, system, user):
        assert '"chat"' in system and '"candidates"' in system
        payload = json.loads(user)
        assert payload["dialogue"] == [
            {
                "role": "user",
                "content": "I always use uv, never pip. Fix the SDK transaction",
            },
            {"role": "assistant", "content": "Done: the publish path now locks first."},
        ]
        assert payload["tool_signals"] == [
            {"seq": 0, "tool": "execute", "target": "pytest -q", "ok": True}
        ]
        assert all(
            marker not in user
            for marker in ("Host secret", "private notes", "tool-only output")
        )
        # The extractor is not called before durable, privacy-scrubbed evidence exists.
        (raw,) = c.factory.vector.get_many({"layer": "L0_RAW"})
        assert (
            "Fix the SDK transaction" in raw.content
            and "private notes" not in raw.content
        )
        return {"chat": CHAT_CANDIDATES, "candidates": [CANDIDATE]}

    llm = FakeLLMClient({"json": generate})
    c = client(
        tmp_storage, fake_embed, jev, llm, mode=mode, procedure_combined_extraction=True
    )
    messages = trajectory("tool-only output")
    messages[1]["content"] += " <private>private notes</private>"
    saved_raw = None
    if reuse_raw:
        saved_raw = await c.add_raw(
            messages=coding_dialogue(messages),
            user_id="u",
            request_id="same",
            workspace_id="/repo",
        )
    kwargs = {
        "messages": messages,
        "user_id": "u",
        "request_id": "same",
        "workspace_id": "/repo",
        "branch": "main",
        "tool_signals": [{"tool": "execute", "target": "pytest -q", "ok": True}],
    }
    first, overlapping_replay = await asyncio.gather(c.add(**kwargs), c.add(**kwargs))
    assert overlapping_replay.extra_node_ids == first.extra_node_ids
    assert first.scene == "coding" and first.commit_passed
    if saved_raw is not None:
        assert first.memory_id == saved_raw.memory_id
    assert len(llm.calls) == len(scene_calls(jev)) == 1
    (procedure_id,) = first.procedure_ids
    (chat_id,) = [
        node_id for node_id in first.extra_node_ids if node_id != procedure_id
    ]
    chat, procedure = [
        c.factory.vector.get(node_id) for node_id in (chat_id, procedure_id)
    ]
    assert (
        chat.kind == "fact" and chat.content == CHAT_CANDIDATES["facts"][0]["content"]
    )
    assert procedure.kind == PROCEDURE_KIND and procedure.tags == ["memhub/store.py"]
    assert procedure.custom["procedure"]["workspace_id"] == "/repo"
    assert procedure.custom["procedure"]["branch"] == "main"
    assert (
        chat.custom["source_ids"] == procedure.custom["source_ids"] == [first.memory_id]
    )
    if mode == "dual":
        assert c.factory.cache.list_pending_s2_scopes()

    replayed = await c.add(**kwargs)
    assert (
        replayed.memory_id == first.memory_id
        and replayed.extra_node_ids == first.extra_node_ids
    )
    assert len(llm.calls) == len(scene_calls(jev)) == 1
    with pytest.raises(IdempotencyConflictError):
        await c.add(
            **{
                **kwargs,
                "messages": [*messages, {"role": "user", "content": "Different input"}],
            }
        )
    assert len(llm.calls) == len(scene_calls(jev)) == 1
    await c.aclose()


@pytest.mark.parametrize("failure", ["procedure_jev", "malformed_procedure", "scene"])
async def test_combined_retry_keeps_the_already_committed_chat_plan(
    tmp_storage, fake_embed, failure
):
    fail = True

    def generate(*, system, user):
        if '"chat"' not in system:
            return {"candidates": [CANDIDATE]}
        return {
            "chat": CHAT_CANDIDATES,
            "candidates": "wrong shape"
            if fail and failure == "malformed_procedure"
            else [CANDIDATE],
        }

    def decide(*, state, questions):
        if fail and (
            (failure == "procedure_jev" and "drafts" in state)
            or (failure == "scene" and "scene" in questions)
        ):
            raise RuntimeError("JEV unavailable")
        return {"scene": "CODING"}

    llm = FakeLLMClient({"json": generate, "extract": CHAT_CANDIDATES})
    jev = FakeJev(decide)
    c = client(tmp_storage, fake_embed, jev, llm, procedure_combined_extraction=True)
    kwargs = {"messages": trajectory(), "user_id": "u", "request_id": "first"}
    with pytest.raises(
        CodingDecisionError if failure == "malformed_procedure" else RuntimeError
    ):
        await c.add(**kwargs)
    (raw,) = c.factory.vector.get_many({"layer": "L0_RAW"})
    (chat,) = c.factory.vector.get_many({"kind": "fact"})
    assert chat.custom["source_ids"] == [raw.node_id]
    assert c.factory.vector.get_many({"kind": PROCEDURE_KIND}) == []
    assert len(llm.calls) == 1

    fail = False
    # The same request_id in a different scope is a new, independent write.
    other = await c.add(**{**kwargs, "user_id": "other"})
    assert other.procedure_ids and other.memory_id != raw.node_id
    assert len(llm.calls) == 2 and '"chat"' in llm.calls[-1]["system"]
    retried = await c.add(**kwargs)
    assert retried.memory_id == raw.node_id and chat.node_id in retried.extra_node_ids
    assert retried.procedure_ids and len(llm.calls) == 3
    assert (
        '"chat"' not in llm.calls[-1]["system"]
        and procedure_calls(llm)[-1] == llm.calls[-1]
    )
    await c.aclose()


@pytest.mark.parametrize("source_ids", [None, [1, 1], [True], [-1], [4], ["1"]])
async def test_combined_procedure_evidence_uses_only_valid_dialogue_indices(
    tmp_storage, fake_embed, source_ids
):
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient(
        {
            "json": {
                "chat": CHAT_CANDIDATES,
                "candidates": [dict(CANDIDATE, source_message_ids=source_ids)],
            }
        }
    )
    c = client(
        tmp_storage,
        fake_embed,
        jev,
        llm,
        procedure_combined_extraction=True,
        procedure_compact_evidence=True,
    )
    messages = [
        *trajectory(),
        {"role": "user", "content": "Add a title to my notes."},
        {"role": "assistant", "content": "Suggested title: Transaction Patterns."},
    ]
    r = await c.add(messages=messages, user_id="u")
    assert r.procedure_ids and len(llm.calls) == 1
    dialogue = json.loads(llm.calls[0]["user"])["dialogue"]
    (evidence,) = [
        call["state"]["source"] for call in jev.calls if "0:action" in call["questions"]
    ]
    assert evidence == (dialogue[:2] if source_ids == [1, 1] else dialogue)
    procedure = c.factory.vector.get(r.procedure_ids[0])
    assert "source_message_ids" not in procedure.custom["procedure"]
    await c.aclose()


async def test_combined_empty_procedure_is_successful_and_replays(
    tmp_storage, fake_embed
):
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"chat": CHAT_CANDIDATES, "candidates": []}})
    c = client(tmp_storage, fake_embed, jev, llm, procedure_combined_extraction=True)
    kwargs = {"messages": trajectory(), "user_id": "u", "request_id": "empty-procedure"}
    first = await c.add(**kwargs)
    second = await c.add(**kwargs)
    assert first.success and first.scene == "coding" and first.commit_passed
    assert first.extra_node_ids == second.extra_node_ids and not first.procedure_ids
    assert len(llm.calls) == len(jev.calls) == 1
    await c.aclose()


@pytest.mark.parametrize(
    "fallback",
    [
        "long_source",
        "truncated_output",
        "malformed_chat",
        "invalid_gateway_json",
        "connection_error",
        "rate_limit",
    ],
)
async def test_combined_fallback_preserves_ordinary_chat(
    tmp_storage, fake_embed, fallback
):
    def procedure_generate(*, system, user):
        if '"chat"' not in system:
            return {"candidates": [CANDIDATE]}
        if fallback == "malformed_chat":
            return {"chat": {"facts": "wrong shape"}, "candidates": [CANDIDATE]}
        if fallback == "truncated_output":
            raise LLMOutputTruncatedError("combined response truncated")
        if fallback == "invalid_gateway_json":
            raise json.JSONDecodeError("invalid gateway response", "", 0)
        request = httpx.Request("POST", "https://example.test/v1/chat/completions")
        if fallback == "connection_error":
            raise APIConnectionError(request=request)
        assert fallback == "rate_limit"
        raise RateLimitError(
            "rate limited", response=httpx.Response(429, request=request), body=None
        )

    def chat_generate(*, system, user):
        assert middle in user
        return CHAT_CANDIDATES

    middle = "IMPORTANT MIDDLE FACT"
    messages = trajectory()
    messages[1]["content"] += ("a" * 300) + middle + ("b" * 300)
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": procedure_generate, "extract": chat_generate})
    c = client(
        tmp_storage,
        fake_embed,
        jev,
        llm,
        procedure_combined_extraction=True,
        procedure_source_max_chars=180 if fallback == "long_source" else 1_000,
    )
    kwargs = {"messages": messages, "user_id": "u", "request_id": "fallback"}
    r = await c.add(**kwargs)
    assert r.scene == "coding" and r.commit_passed and len(r.procedure_ids) == 1
    (chat_id,) = set(r.extra_node_ids) - set(r.procedure_ids)
    chat = c.factory.vector.get(chat_id)
    assert chat.content == CHAT_CANDIDATES["facts"][0]["content"]
    assert chat.custom["source_ids"] == [r.memory_id]
    replayed = await c.add(**kwargs)
    assert replayed.extra_node_ids == r.extra_node_ids
    assert len(llm.calls) == (2 if fallback == "long_source" else 3)
    assert len(scene_calls(jev)) == 1
    await c.aclose()


async def test_combined_shares_scene_and_evidence_with_independent_path(
    tmp_storage, fake_embed
):
    messages = trajectory()
    messages[1]["content"] += " <private>private notes</private>"
    observed = {}
    for combined in (False, True):
        with tempfile.TemporaryDirectory() as storage:
            jev = FakeJev({"scene": "CODING"})
            llm = FakeLLMClient(
                {"json": {"chat": CHAT_CANDIDATES, "candidates": [CANDIDATE]}}
            )
            c = client(
                storage, fake_embed, jev, llm, procedure_combined_extraction=combined
            )
            await c.add(messages=messages, user_id="u", request_id="aligned")
            observed[combined] = (
                scene_calls(jev)[0]["state"],
                json.loads(llm.calls[0]["user"])["dialogue"] if combined else None,
            )
            await c.aclose()
    assert observed[True][0] == observed[False][0]
    assert observed[True][1] == observed[False][0]["messages"]


async def test_procedures_are_a_separate_search_group(tmp_storage, fake_embed):
    c = client(tmp_storage, fake_embed, FakeJev({"scene": "CODING"}))
    r = await c.add(messages=trajectory(), user_id="u")
    query = CANDIDATE["task"]

    off = await c.search(query=query, user_id="u", min_score=0.0)
    assert off.memories.procedures == []
    chat_ids = {
        m.memory_id
        for m in [*off.memories.normal, *off.memories.profile, *off.memories.proactive]
    }
    assert not chat_ids & set(r.procedure_ids)

    on = await c.search(query=query, user_id="u", min_score=0.0, procedure_limit=3)
    assert [m.memory_id for m in on.memories.procedures] == r.procedure_ids
    hit = on.memories.procedures[0]
    assert hit.kind == PROCEDURE_KIND
    assert hit.procedure.solution == CANDIDATE["solution"]
    assert hit.procedure.search_keys == CANDIDATE["search_keys"]
    assert on.to_dict()["memories"]["procedures"][0]["procedure"]["task"] == query
    # flatten() appends procedures after the bounded chat evidence.
    assert on.memories.flatten(limit=1)[-1].memory_id == r.procedure_ids[0]
    await c.aclose()


async def test_lexical_route_finds_exact_error_strings(tmp_storage, fake_embed):
    c = client(tmp_storage, fake_embed, FakeJev({"scene": "CODING"}))
    r = await c.add(messages=trajectory(), user_id="u")
    out = await c.search(
        query="BEGIN IMMEDIATE", user_id="u", procedure_limit=3, procedure_min_score=0.0
    )
    assert [m.memory_id for m in out.memories.procedures] == r.procedure_ids
    await c.aclose()


@pytest.mark.parametrize("combined", [False, True])
async def test_chat_scene_judgement_stores_no_procedure(
    tmp_storage, fake_embed, combined
):
    jev = FakeJev({"scene": "CHAT"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(
        tmp_storage, fake_embed, jev, llm, procedure_combined_extraction=combined
    )
    r = await c.add(messages=trajectory(), user_id="u", request_id="r1")
    assert r.scene == "chat" and r.procedure_ids == [] and r.extra_node_ids
    assert len(llm.calls) == len(scene_calls(jev)) == 1 and procedure_calls(llm) == []
    assert c.factory.vector.get_many({"kind": PROCEDURE_KIND}) == []
    await c.aclose()


@pytest.mark.parametrize("combined", [False, True])
async def test_plain_chat_never_asks_the_scene_question(
    tmp_storage, fake_embed, combined
):
    jev = FakeJev()
    c = client(tmp_storage, fake_embed, jev, procedure_combined_extraction=combined)
    r = await c.add(messages=[{"role": "user", "content": "I like tea"}], user_id="u")
    assert r.scene == "chat" and scene_calls(jev) == []
    await c.aclose()


async def test_disabled_procedures_leave_tool_turns_to_the_chat_path(
    tmp_storage, fake_embed
):
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm, procedure_enabled=False)
    r = await c.add(messages=trajectory(), user_id="u")
    assert c.procedures is None
    assert r.scene == "chat" and scene_calls(jev) == [] and procedure_calls(llm) == []
    await c.aclose()


@pytest.mark.parametrize("combined", [False, True])
async def test_override_retires_head_and_search_bridges_to_current(
    tmp_storage, fake_embed, combined
):
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"chat": {}, "candidates": [CANDIDATE]}})
    c = client(
        tmp_storage, fake_embed, jev, llm, procedure_combined_extraction=combined
    )
    head = (await c.add(messages=trajectory(), user_id="u")).procedure_ids[0]

    llm.responses["json"] = {"chat": {}, "candidates": [OVERRIDE]}
    jev.responses = {"scene": "CODING", "0:target": head, "0:action": "ADD_OVERRIDE"}
    r = await c.add(messages=trajectory("WAL mode fixed it"), user_id="u")
    new = r.procedure_ids[0]
    old_node, new_node = c.factory.vector.get(head), c.factory.vector.get(new)
    assert not old_node.is_latest and old_node.superseded_by == [new]
    assert new_node.supersedes == [head] and new_node.custom["update_type"] == "OVERRIDE"
    assert r.decisions[-1].targets == [head]

    # The head's ancestors are shown to JEV on the next decision.
    jev.calls.clear()
    jev.responses = {"scene": "CODING", "0:target": "NONE"}
    await c.add(messages=trajectory(), user_id="u")
    target_call = next(s for s in jev.calls if "0:target" in s["questions"])
    current = target_call["state"]["current"]
    by_id = {m["memory_id"]: m for m in current}
    assert head not in by_id
    assert [h["memory_id"] for h in by_id[new]["history_versions"]] == [head]

    out = await c.search(
        query=CANDIDATE["task"], user_id="u", procedure_limit=5, procedure_min_score=0.0
    )
    assert head not in [m.memory_id for m in out.memories.procedures]
    assert new in [m.memory_id for m in out.memories.procedures]
    await c.aclose()


class RankedProcedureEmbed(FakeEmbedService):
    def embed_sync(self, text: str) -> list[float]:
        task = text.split("\n", 1)[0]
        if task.startswith("Old mode"):
            return [1.0, 0.0] + [0.0] * (self.dim - 2)
        if task.startswith("New mode"):
            return [0.0, 1.0] + [0.0] * (self.dim - 2)
        if task.startswith("Distractor"):
            return [0.8, 0.6] + [0.0] * (self.dim - 2)
        return super().embed_sync(text)


async def test_procedure_recall_bridges_old_wording_before_top_k(tmp_storage):
    previous = dict(CANDIDATE, task="Old mode for transactions")
    current = dict(OVERRIDE, task="New mode for transactions")
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"candidates": [previous]}, "extract": {"facts": []}})
    c = client(tmp_storage, RankedProcedureEmbed(), jev, llm)

    async def add(request_id: str, branch: str = "main"):
        return await c.add(
            messages=trajectory(), request_id=request_id, user_id="u",
            workspace_id="/repo", branch=branch,
        )

    old_id = (await add("old")).procedure_ids[0]
    llm.responses["json"] = {"candidates": [current]}
    jev.responses = {"scene": "CODING", "0:target": old_id, "0:action": "ADD_OVERRIDE"}
    head_id = (await add("new")).procedure_ids[0]
    jev.responses = {"scene": "CODING"}
    llm.responses["json"] = {
        "candidates": [dict(CANDIDATE, task=f"Distractor {i}") for i in range(8)]
    }
    distractors = (await add("distractors")).procedure_ids
    assert len(distractors) == 8
    llm.responses["json"] = {
        "candidates": [dict(CANDIDATE, task=f"Old mode dev {i}") for i in range(8)]
    }
    other_branch = (await add("other-branch", "dev")).procedure_ids
    assert len(other_branch) == 8

    llm.responses["json"] = {"candidates": [previous]}
    jev.calls.clear()
    jev.responses = {"scene": "CODING", "0:target": head_id, "0:action": "ADD_OVERRIDE"}
    result = await add("restore")
    target, action = [call for call in jev.calls if "drafts" in call["state"]]
    heads = target["state"]["current"]
    assert len(heads) == 8 and heads[0]["memory_id"] == head_id
    assert {h["memory_id"] for h in heads[1:]} <= set(distractors)
    assert set(target["questions"]["0:target"]["criteria"]) == {
        "NONE", "MULTIPLE", *(h["memory_id"] for h in heads),
    }
    assert "source" not in target["state"]
    for h in [*heads, *heads[0]["history_versions"]]:
        assert "files" not in h and "search_keys" not in h
    selected, = action["state"]["current"]
    assert selected["memory_id"] == head_id
    assert [v["memory_id"] for v in selected["history_versions"]] == [old_id]
    assert result.decisions[-1].update_type == "OVERRIDE"
    assert c.factory.vector.get(result.procedure_ids[0]).supersedes == [head_id]
    assert not c.factory.vector.get(head_id).is_latest
    await c.aclose()


async def test_supplement_to_a_head_keeps_both_current(tmp_storage, fake_embed):
    """An addition to a head is its own version; the head keeps its constraints."""
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm)
    head = (await c.add(messages=trajectory(), user_id="u")).procedure_ids[0]

    llm.responses["json"] = {"candidates": [OVERRIDE]}
    jev.responses = {"scene": "CODING", "0:target": head, "0:action": "ADD_SUPPLEMENT"}
    r = await c.add(messages=trajectory("WAL mode fixed it"), user_id="u")
    new = r.procedure_ids[0]
    old_node, new_node = c.factory.vector.get(head), c.factory.vector.get(new)
    assert old_node.is_latest and new_node.is_latest
    assert new_node.supersedes == [] and new_node.custom["update_type"] == "SUPPLEMENT"
    assert r.decisions[-1].targets == []
    action = [s for s in jev.calls if "0:action" in s["questions"]][-1]
    assert "ADD_MERGE" not in action["questions"]["0:action"]["criteria"]
    await c.aclose()


async def test_heads_outside_the_version_boundary_are_never_offered(
    tmp_storage, fake_embed
):
    jev = FakeJev({"scene": "CODING"})
    c = client(tmp_storage, fake_embed, jev)
    await c.add(messages=trajectory(), user_id="u", workspace_id="/a", branch="main")
    jev.calls.clear()
    await c.add(messages=trajectory(), user_id="u", workspace_id="/a", branch="dev")
    decided = [q for call in jev.calls for q in call["questions"]]
    assert "0:target" not in decided and "0:action" in decided
    jev.calls.clear()
    await c.add(messages=trajectory(), user_id="u", workspace_id="/a", branch="main")
    assert "0:target" in [q for call in jev.calls for q in call["questions"]]
    await c.aclose()


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("action,latest", [("DELETE", False), ("SKIP", True)])
async def test_delete_archives_and_skip_keeps_the_head(
    tmp_storage, fake_embed, action, latest, combined
):
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"chat": {}, "candidates": [CANDIDATE]}})
    c = client(
        tmp_storage, fake_embed, jev, llm, procedure_combined_extraction=combined
    )
    head = (await c.add(messages=trajectory(), user_id="u")).procedure_ids[0]
    jev.responses = {"scene": "CODING", "0:target": head, "0:action": action}
    r = await c.add(messages=trajectory(), user_id="u")
    procedure_decisions = [
        d
        for d in r.decisions
        if d.proposal_ids and d.proposal_ids[0].startswith("procedure:")
    ]
    assert [(d.action, d.targets) for d in procedure_decisions] == [(action, [head])]
    assert r.procedure_ids == [] and r.scene == "coding"
    assert c.factory.vector.get(head).is_latest is latest
    await c.aclose()


async def test_tool_steps_without_dialogue_store_nothing(tmp_storage, fake_embed):
    """Tool calls alone carry no request and no answer: nothing to remember."""
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm)
    r = await c.add(messages=trajectory()[2:4], user_id="u")
    assert r.memory_id == "" and r.status == "raw_only"
    assert jev.calls == [] and llm.calls == []
    await c.aclose()


async def test_same_request_id_replays_without_model_calls(tmp_storage, fake_embed):
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm)
    first = await c.add(messages=trajectory(), user_id="u", request_id="t1")
    calls = (len(llm.calls), len(jev.calls))
    again = await c.add(messages=trajectory(), user_id="u", request_id="t1")
    assert (len(llm.calls), len(jev.calls)) == calls
    assert again.procedure_ids == first.procedure_ids
    assert again.extra_node_ids == first.extra_node_ids
    assert len(c.factory.vector.get_many({"kind": PROCEDURE_KIND})) == 1
    await c.aclose()


async def test_generation_failure_keeps_the_trajectory_and_retry_completes(
    tmp_storage, fake_embed
):
    state = {"fail": True}

    def generate(**kwargs):
        if state["fail"]:
            raise RuntimeError("generator unavailable")
        return {"candidates": [CANDIDATE]}

    jev = FakeJev({"scene": "CODING"})
    c = client(tmp_storage, fake_embed, jev, FakeLLMClient({"json": generate}))
    with pytest.raises(RuntimeError, match="generator unavailable"):
        await c.add(messages=trajectory(), user_id="u", request_id="t1")
    raws = c.factory.vector.get_many({"layer": "L0_RAW"})
    assert len(raws) == 1 and "Fix the SDK transaction" in raws[0].content
    assert c.factory.vector.get_many({"kind": PROCEDURE_KIND}) == []

    state["fail"] = False
    r = await c.add(messages=trajectory(), user_id="u", request_id="t1")
    assert r.memory_id == raws[0].node_id and len(r.procedure_ids) == 1
    await c.aclose()


@pytest.mark.parametrize(
    "data",
    [{"candidates": "x"}, {"candidates": [{"task": "t"}]}, {"items": []}],
)
async def test_malformed_generation_fails_loudly(tmp_storage, fake_embed, data):
    c = client(
        tmp_storage, fake_embed, FakeJev({"scene": "CODING"}), FakeLLMClient({"json": data})
    )
    with pytest.raises(CodingDecisionError):
        await c.add(messages=trajectory(), user_id="u")
    await c.aclose()


async def test_invalid_rejects_only_that_draft(tmp_storage, fake_embed):
    jev = FakeJev({"scene": "CODING"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm)
    head = (await c.add(messages=trajectory(), user_id="u")).procedure_ids[0]
    llm.responses["json"] = {"candidates": [CANDIDATE, OVERRIDE]}
    jev.responses = {
        "scene": "CODING",
        "0:target": head,
        "0:action": "INVALID",
        "1:target": "NONE",
        "1:action": "ADD_SUPPLEMENT",
    }
    r = await c.add(messages=trajectory(), user_id="u")
    procedure = [d for d in r.decisions if d.proposal_ids[0].startswith("procedure:")
                 or d.proposal_ids[0] in r.procedure_ids]
    assert [d.action for d in procedure] == ["INVALID", "ADD"]
    assert procedure[0].targets == [] and len(r.procedure_ids) == 1
    assert c.factory.vector.get(head).is_latest
    await c.aclose()


async def test_need_context_is_kept_as_an_independent_version(tmp_storage, fake_embed):
    jev = FakeJev({"scene": "CODING"})
    c = client(tmp_storage, fake_embed, jev)
    head = (await c.add(messages=trajectory(), user_id="u")).procedure_ids[0]
    jev.responses = {"scene": "CODING", "0:target": head, "0:action": "NEED_CONTEXT"}
    r = await c.add(messages=trajectory(), user_id="u")
    (new,) = r.procedure_ids
    node = c.factory.vector.get(new)
    assert node.supersedes == [] and node.custom["update_type"] == "SUPPLEMENT"
    assert c.factory.vector.get(head).is_latest
    assert r.decisions[-1].reason.startswith("NEED_CONTEXT")
    await c.aclose()


async def test_empty_generation_is_raw_only_without_a_decision_call(
    tmp_storage, fake_embed
):
    jev = FakeJev({"scene": "CODING"})
    c = client(
        tmp_storage, fake_embed, jev, FakeLLMClient({"json": {"candidates": []}})
    )
    r = await c.add(messages=trajectory(), user_id="u")
    assert r.scene == "coding" and r.procedure_ids == []
    assert [d.action for d in r.decisions if d.reason.startswith("RAW_ONLY: no explicit")]
    assert all("0:action" not in call["questions"] for call in jev.calls)
    await c.aclose()


async def test_chat_decisions_never_target_a_procedure(tmp_storage, fake_embed):
    jev = FakeJev({"scene": "CODING"})
    c = client(tmp_storage, fake_embed, jev)
    proc = (await c.add(messages=trajectory(), user_id="u")).procedure_ids[0]
    jev.calls.clear()
    # Chat content identical to the procedure task: the nearest neighbour by
    # embedding would be the procedure if the chat path could see it.
    await c.add(content=CANDIDATE["task"], user_id="u")
    assert proc not in json.dumps([call["state"] for call in jev.calls], default=str)
    await c.aclose()


async def test_concurrent_writes_see_each_others_heads(tmp_storage, fake_embed):
    seen: list[list[str]] = []

    def decide(*, state, questions):
        if any(q.startswith("0:") for q in questions) and "current" in state:
            seen.append([m["memory_id"] for m in state["current"]])
        return {"scene": "CODING", "0:target": "NONE"}

    c = client(tmp_storage, fake_embed, FakeJev(decide))
    first, second = await asyncio.gather(
        c.add(messages=trajectory(), user_id="u"),
        c.add(messages=trajectory("again"), user_id="u"),
    )
    assert first.procedure_ids and second.procedure_ids
    # One write planned against an empty scope, the other saw its committed head.
    assert {len(s) for s in seen} == {0, 1}
    await c.aclose()


async def test_dual_digest_covers_procedures_but_catalog_does_not(
    tmp_storage, fake_embed, monkeypatch
):
    from memhub.system2 import system2_agent
    from memhub.system2.system2_agent import System2Agent

    jev = FakeJev({"scene": "CODING"})
    c = client(tmp_storage, fake_embed, jev, mode="dual")
    r = await c.add(messages=trajectory(), user_id="u")
    assert c.factory.cache.list_pending_s2_scopes()
    clustered: list[str] = []
    seen: list[str] = []
    original_cluster = system2_agent.cluster_facts
    original_catalog = System2Agent._catalog

    def cluster(facts, **kwargs):
        clustered.extend(f.node_id for f in facts)
        return original_cluster(facts, **kwargs)

    async def catalog(self, scope, facts):
        seen.extend(f.node_id for f in facts)
        return await original_catalog(self, scope, facts)

    monkeypatch.setattr(system2_agent, "cluster_facts", cluster)
    monkeypatch.setattr(System2Agent, "_catalog", catalog)
    out = await c.digest()
    assert out.processed == 1
    assert r.procedure_ids[0] in clustered
    assert seen and r.procedure_ids[0] not in seen
    assert r.procedure_ids[0] not in seen
    await c.aclose()


async def test_update_replaces_the_solution_and_delete_archives(
    tmp_storage, fake_embed
):
    c = client(tmp_storage, fake_embed, FakeJev({"scene": "CODING"}))
    head = (await c.add(messages=trajectory(), user_id="u")).procedure_ids[0]
    updated = await c.update(head, "Set PRAGMA journal_mode=WAL before publishing")
    assert updated.success
    new = c.factory.vector.get(updated.memory_id)
    assert new.kind == PROCEDURE_KIND and new.supersedes == [head]
    assert new.custom["procedure"]["task"] == CANDIDATE["task"]
    assert new.custom["procedure"]["solution"].startswith("Set PRAGMA")
    assert new.content == f"{CANDIDATE['task']}\nSet PRAGMA journal_mode=WAL before publishing"
    # The question side stays the index, so the same query still finds it.
    expected = await fake_embed.embed_batch(
        ["\n".join([CANDIDATE["task"], *CANDIDATE["search_keys"]])]
    )
    assert new.embedding == pytest.approx(expected[0], abs=1e-6)
    out = await c.search(
        query=CANDIDATE["task"], user_id="u", procedure_limit=5, procedure_min_score=0.0
    )
    assert [m.memory_id for m in out.memories.procedures] == [updated.memory_id]
    assert out.memories.procedures[0].procedure.solution.startswith("Set PRAGMA")

    assert (await c.delete(updated.memory_id)).success
    archived = c.factory.vector.get(updated.memory_id)
    assert not archived.is_latest and archived.custom["procedure"]
    out = await c.search(
        query=CANDIDATE["task"], user_id="u", procedure_limit=5, procedure_min_score=0.0
    )
    assert out.memories.procedures == []
    await c.aclose()


def test_settle_gives_each_head_one_retiring_claim():
    ops = [
        CodingReconcileOp("ADD", 0, "h", "OVERRIDE", confidence=0.6),
        CodingReconcileOp("ADD", 1, "h", "NEGATE", confidence=0.9),
        CodingReconcileOp("DELETE", 2, "h", confidence=0.5),
        CodingReconcileOp("ADD", 3, "h", "CONFLICT", confidence=0.1),
    ]
    out = _settle(ops)
    assert (out[1].update_type, out[1].target_memory_id) == ("NEGATE", "h")
    assert (out[0].update_type, out[0].target_memory_id) == ("SUPPLEMENT", None)
    assert (out[2].action, out[2].target_memory_id) == ("RAW_ONLY", None)
    assert out[3] == ops[3]  # CONFLICT keeps both, it does not retire


async def test_ambiguous_multiple_target_falls_back_to_independent_supplement():
    heads = [CodingMemory(memory_id=i, user_id="u", task=i) for i in ("a", "b")]
    draft = CodingMemoryDraft(task="t", solution="s")

    def decide(*, state, questions):
        if "0:target" in questions:
            return {"0:target": "MULTIPLE"}
        if "0:action" in questions:
            return {"0:action": "ADD_SUPPLEMENT"}
        return {q: "INCLUDE" for q in questions}

    reconciler = CodingMemoryReconciler(jev=FakeJev(decide))
    ops = await reconciler.reconcile(
        [draft], [heads], source_messages=[{"role": "user", "content": "x"}]
    )
    assert len(ops) == 1
    assert (ops[0].action, ops[0].update_type, ops[0].target_memory_id) == (
        "ADD",
        "SUPPLEMENT",
        None,
    )


async def test_reconciler_rejects_a_head_outside_the_draft_boundary():
    jev = FakeJev()
    draft = CodingMemoryDraft(task="t", solution="s", branch="main")
    head = CodingMemory(memory_id="h", user_id="u", branch="dev")
    with pytest.raises(CodingDecisionError, match="target boundary"):
        await CodingMemoryReconciler(jev=jev).reconcile(
            [draft], [[head]], source_messages=[{"role": "user", "content": "x"}]
        )
    assert not jev.calls


def test_dialogue_keeps_requests_and_final_answers_only():
    msgs = trajectory()[1:] + [
        {"role": "user", "content": "and the reader path?"},
        {"role": "assistant", "content": "checking", "tool_calls": [
            {"id": "c2", "type": "function",
             "function": {"name": "grep", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "noise " * 1000},
        {"role": "assistant", "content": "Readers use WAL snapshots."},
    ]
    assert coding_dialogue(msgs) == [
        {"role": "user", "content": "I always use uv, never pip. Fix the SDK transaction"},
        {"role": "assistant", "content": "Done: the publish path now locks first."},
        {"role": "user", "content": "and the reader path?"},
        {"role": "assistant", "content": "Readers use WAL snapshots."},
    ]


def test_fit_dialogue_keeps_every_message_and_user_text_first():
    msgs = [
        {"role": "user", "content": "short ask"},
        {"role": "assistant", "content": "a" * 50_000},
        {"role": "user", "content": "u" * 3_000},
        {"role": "assistant", "content": "b" * 50_000},
    ]
    out = fit_dialogue(msgs, 10_000)
    assert [m["role"] for m in out] == ["user", "assistant", "user", "assistant"]
    assert sum(len(m["content"]) for m in out) <= 10_000
    # User text fits its share untouched; the answers absorb the cut.
    assert out[0]["content"] == "short ask" and out[2]["content"] == "u" * 3_000
    assert out[1]["content"].startswith("a") and out[1]["content"].endswith("a")


async def test_long_coding_session_is_decided_within_the_jev_budget(tmp_storage, fake_embed):
    """A real agentica session is hundreds of tool steps; none may reach Jev."""
    steps = []
    for i in range(300):
        steps += [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{i}", "type": "function",
                 "function": {"name": "read_file", "arguments": json.dumps({"path": f"f{i}.py"})}}]},
            {"role": "tool", "tool_call_id": f"c{i}", "content": "代码" * 2000},
        ]
    long = [
        {"role": "user", "content": "修一下事务提交的锁问题"},
        *steps,
        {"role": "assistant", "content": "改成 BEGIN IMMEDIATE 了。" * 2000},
    ]
    jev = FakeJev({"scene": "CODING", "0:action": "ADD_SUPPLEMENT"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}, "extract": {"facts": []}})
    c = client(tmp_storage, fake_embed, jev, llm)
    r = await c.add(messages=long, user_id="u", request_id="long")
    assert r.scene == "coding" and len(r.procedure_ids) == 1
    for call in jev.calls:
        assert len(json.dumps(call["state"], ensure_ascii=False)) < 60_000
        assert "代码代码" not in json.dumps(call["state"], ensure_ascii=False)
    raw = c.factory.vector.get(r.memory_id)
    assert "代码代码" not in raw.content and "修一下事务提交的锁问题" in raw.content
    proc = c.factory.vector.get(r.procedure_ids[0])
    assert proc.custom["procedure"]["files"][:2] == ["f0.py", "f1.py"]
    await c.aclose()


@respx.mock
async def test_extractor_uses_a_json_object_envelope():
    """JSON-object mode can only return an object, never a bare array."""
    route = respx.post("https://api.test/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "1",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"candidates": [CANDIDATE]}),
                        },
                    }
                ],
            },
        )
    )
    llm = LLMClient(base_url="https://api.test/v1", api_key="k", model="m")
    drafts = await CodingMemoryExtractor(llm=llm).extract(
        coding_dialogue(trajectory()[1:]), files=["memhub/store.py"], branch="b"
    )
    body = json.loads(route.calls.last.request.content)
    assert body["response_format"] == {"type": "json_object"}
    assert [(d.task, d.branch, d.files) for d in drafts] == [
        (CANDIDATE["task"], "b", ["memhub/store.py"])
    ]
    await llm.aclose()


def test_format_memories_labels_procedures_by_kind() -> None:
    from memhub.retrieval.formatter import format_memories

    text = format_memories(
        {
            "normal": [{"content": "用户在做支付服务", "category": "fact", "owner": "user"}],
            "procedures": [
                {"content": "去重：按 event_id 幂等", "category": "fact", "kind": "procedure"}
            ],
        },
        date_preamble=False,
    )
    assert "- [fact] [user] 用户在做支付服务" in text
    assert "- [procedure] 去重：按 event_id 幂等" in text


async def test_target_budget_keeps_highest_ranked_heads_and_matching_options():
    heads = [
        CodingMemory(memory_id=f"h-{i}", user_id="u", task=f"Task {i}", solution="x" * 900)
        for i in range(8)
    ]
    draft = CodingMemoryDraft(task="Pool connections", solution="Set max_overflow=10")
    jev = FakeJev({"0:target": "h-0", "0:action": "ADD_OVERRIDE"})
    max_chars = 4_000
    ops = await CodingMemoryReconciler(jev=jev).reconcile(
        [draft],
        [heads],
        source_messages=[{"role": "user", "content": "pool config " * 300}],
        max_state_chars=max_chars,
    )
    assert (ops[0].update_type, ops[0].target_memory_id) == ("OVERRIDE", "h-0")
    target, action = jev.calls
    offered = set(target["questions"]["0:target"]["criteria"]) - {"NONE", "MULTIPLE"}
    present = [m["memory_id"] for m in target["state"]["current"]]
    assert 1 <= len(present) < len(heads)
    assert present == [h.memory_id for h in heads[:len(present)]]
    assert offered == set(present)
    assert "source" not in target["state"]
    assert [m["memory_id"] for m in action["state"]["current"]] == ["h-0"]
    assert "elided" in action["state"]["source"][0]["content"]
    for call in jev.calls:
        size = sum(len(json.dumps(call[k], ensure_ascii=False)) for k in ("state", "questions"))
        assert size <= max_chars



@respx.mock
async def test_extractor_splits_the_source_when_the_reply_is_cut_at_max_tokens():
    """A session with more procedures than one reply can hold: the cut-off reply is
    not an extraction error, the dialogue is halved at a user turn and each half is
    extracted on its own."""
    dialogue = [
        {"role": "user", "content": "修复会话同步频率"},
        {"role": "assistant", "content": "已改为 30 秒轮询"},
        {"role": "user", "content": "旧会话上下文显示 0%"},
        {"role": "assistant", "content": "用 usage 回填修复"},
    ]
    seen: list[list[dict]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        # JSON mode appends "Reply with json." on its own line after the source.
        source = json.loads(json.loads(request.content)["messages"][1]["content"].split("\n")[0])
        seen.append(source)
        if len(source) == len(dialogue):
            choice = {"message": {"role": "assistant", "content": '{"candidates": [{"ta'},
                      "finish_reason": "length"}
        else:
            cand = dict(CANDIDATE, task=source[0]["content"])
            choice = {"message": {"role": "assistant", "content": json.dumps({"candidates": [cand]})},
                      "finish_reason": "stop"}
        return httpx.Response(200, json={"id": "1", "object": "chat.completion", "created": 0,
                                         "model": "m", "choices": [{"index": 0, **choice}]})

    respx.post("https://api.test/v1/chat/completions").mock(side_effect=reply)
    llm = LLMClient(base_url="https://api.test/v1", api_key="k", model="m")
    drafts = await CodingMemoryExtractor(llm=llm).extract(dialogue, files=[])
    assert [len(s) for s in seen] == [4, 2, 2]
    assert [s[0]["content"] for s in seen[1:]] == ["修复会话同步频率", "旧会话上下文显示 0%"]
    assert [d.task for d in drafts] == ["修复会话同步频率", "旧会话上下文显示 0%"]
    await llm.aclose()


async def test_reconcile_keeps_a_long_session_file_list_out_of_the_judge_budget() -> None:
    """Every draft carries the session's whole file list; five drafts from a session
    that touched 100 files used to exceed the Jev budget on paths alone."""
    files = [f"/repo/packages/module_{i:03d}/src/component_file_{i:03d}.tsx" for i in range(100)]
    drafts = [
        CodingMemoryDraft(task=f"task {i}", solution="s" * 300, files=files, workspace_id="/repo")
        for i in range(5)
    ]
    jev = FakeJev()
    ops = await CodingMemoryReconciler(jev=jev).reconcile(
        drafts,
        [[] for _ in drafts],
        source_messages=[{"role": "user", "content": "x" * 22_000}],
        max_state_chars=60_000,
    )
    assert len(ops) == 5
    assert len(jev.calls) == 5
    for call in jev.calls:
        judged, = call["state"]["drafts"]
        assert "files" not in judged and "search_keys" not in judged
    assert all(len(d.files) == 100 for d in drafts)


async def test_procedure_pipeline_passes_compact_tool_signals_to_extractor_and_jev(
    tmp_storage, fake_embed
):
    """Compact tool_signals (fail -> pass receipts) reach both CodingMemoryExtractor
    and JEV reconciler, while raw tool output stays out of L0_RAW and chat extract."""
    from memhub.coding.preproc import compact_tool_signals

    messages = [
        {"role": "user", "content": "修复虚拟环境安装报错"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "t1",
                    "type": "function",
                    "function": {
                        "name": "execute",
                        "arguments": json.dumps({"command": "pip install -e ."}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "t1",
            "content": (
                "Exit code: 1\n"
                + "HUGE_NOISE_" + ("x" * 2000) + "\n"
                + "Collecting deps...\n"
                + "ERROR: externally-managed-environment\n"
                + "hint: See PEP 668 for the detailed specification."
            ),
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "t2",
                    "type": "function",
                    "function": {
                        "name": "execute",
                        "arguments": json.dumps({"command": "uv pip install -e ."}),
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "t2", "content": "Exit code: 0\nInstalled ok"},
        {"role": "assistant", "content": "已装好依赖。"},
    ]

    jev = FakeJev({"scene": "CODING", "0:action": "ADD_SUPPLEMENT"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm)
    r = await c.add(messages=messages, user_id="u", workspace_id="/repo", branch="main")
    assert r.scene == "coding" and len(r.procedure_ids) == 1

    # Extractor received {"dialogue": ..., "tool_signals": ...} with compact receipts (no call_id/at, no raw noise)
    proc_call = procedure_calls(llm)[0]
    payload = json.loads(proc_call["user"])
    assert isinstance(payload, dict)
    assert "dialogue" in payload and "tool_signals" in payload
    sigs = payload["tool_signals"]
    assert len(sigs) == 2
    assert sigs[0]["ok"] is False and sigs[0]["exit_code"] == 1
    assert "pip install -e ." in sigs[0]["target"]
    assert "externally-managed-environment" in sigs[0]["error"]
    assert "call_id" not in sigs[0] and "at" not in sigs[0]
    assert sigs[1]["ok"] is True and sigs[1]["exit_code"] == 0
    assert "HUGE_NOISE_" not in proc_call["user"]

    # JEV reconciler also received the exact same compact tool_signals in state
    reconcile_calls = [call for call in jev.calls if "0:action" in call["questions"]]
    assert len(reconcile_calls) == 1
    assert reconcile_calls[0]["state"]["tool_signals"] == sigs

    # Chat extractor and L0_RAW remain untouched (dialogue only)
    raw = c.factory.vector.get(r.memory_id)
    assert "HUGE_NOISE_" not in raw.content
    assert "externally-managed-environment" not in raw.content

    # compact_tool_signals bounds entries, strips transport metadata, and drops transient mechanics tools
    many = [
        {"seq": 0, "call_id": "a", "tool": "apply_patch", "ok": False, "error": "hunk mismatch"},
        {"seq": 1, "call_id": "b", "tool": "write_todos", "ok": False, "error": "json error"},
        *[
            {"seq": i + 2, "call_id": f"c{i}", "at": 12345, "tool": "execute", "ok": True}
            for i in range(40)
        ],
    ]
    compacted = compact_tool_signals(many)
    assert len(compacted) == 24
    assert all(s["tool"] == "execute" and "call_id" not in s and "at" not in s for s in compacted)
    await c.aclose()


@respx.mock
async def test_extractor_preserves_tool_signals_when_splitting_truncated_output():
    dialogue = [
        {"role": "user", "content": "问题一"},
        {"role": "assistant", "content": "已修复一"},
        {"role": "user", "content": "问题二"},
        {"role": "assistant", "content": "已修复二"},
    ]
    signals = [{"seq": 0, "tool": "execute", "target": "pytest -q", "ok": True, "exit_code": 0}]
    seen_payloads: list[dict] = []

    def reply(request: httpx.Request) -> httpx.Response:
        body = json.loads(json.loads(request.content)["messages"][1]["content"].split("\n")[0])
        seen_payloads.append(body)
        if len(body["dialogue"]) == len(dialogue):
            choice = {"message": {"role": "assistant", "content": '{"candidates": [{"ta'}, "finish_reason": "length"}
        else:
            cand = dict(CANDIDATE, task=body["dialogue"][0]["content"])
            choice = {"message": {"role": "assistant", "content": json.dumps({"candidates": [cand]})}, "finish_reason": "stop"}
        return httpx.Response(
            200,
            json={"id": "1", "object": "chat.completion", "created": 0, "model": "m", "choices": [{"index": 0, **choice}]},
        )

    respx.post("https://api.test/v1/chat/completions").mock(side_effect=reply)
    llm = LLMClient(base_url="https://api.test/v1", api_key="k", model="m")
    drafts = await CodingMemoryExtractor(llm=llm).extract(dialogue, files=[], tool_signals=signals)
    assert len(seen_payloads) == 3
    assert all(p["tool_signals"] == signals for p in seen_payloads)
    assert [d.task for d in drafts] == ["问题一", "问题二"]
    await llm.aclose()


async def test_extractor_falls_back_to_plain_list_when_all_signals_are_transient_mechanics():
    """Mainstream host short tool names (Edit/Write/Read/MultiEdit/NotebookEdit/list_dir)
    are filtered out; when nothing remains, extractor sends the legacy dialogue list."""
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    transient = [
        {"seq": 0, "tool": "Edit", "ok": False, "error": "old_string not unique"},
        {"seq": 1, "tool": "Write", "ok": False, "error": "retry"},
        {"seq": 2, "tool": "Read", "ok": False, "error": "not found"},
        {"seq": 3, "tool": "MultiEdit", "ok": False, "error": "mismatch"},
        {"seq": 4, "tool": "NotebookEdit", "ok": False, "error": "cell missing"},
        {"seq": 5, "tool": "list_dir", "ok": False, "error": "enoent"},
    ]
    dialogue = [{"role": "user", "content": "修复配置"}, {"role": "assistant", "content": "已修好"}]
    drafts = await CodingMemoryExtractor(llm=llm).extract(dialogue, files=[], tool_signals=transient)
    assert len(drafts) == 1
    sent = json.loads(procedure_calls(llm)[0]["user"])
    assert isinstance(sent, list)
    assert sent == dialogue


async def test_extract_tool_signals_deduplicates_across_sources_and_client_and_prioritizes_real_exec(
    tmp_storage, fake_embed
):
    """1) sources.py -> MemoryClient.add double extraction does not duplicate tool_signals 2x.
    2) Over 24 signals, transient Edit/apply_patch retries are dropped before capping so
       middle execute/pytest passes are preserved."""
    from memhub.coding.preproc import extract_tool_signals

    # Build a 30-signal trace: 10 Edit failures, 1 real pytest failure, 1 real pytest pass, 18 Read failures
    msgs: list[dict] = [{"role": "user", "content": "跑单测并修复"}]
    for i in range(10):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"e{i}", "function": {"name": "Edit", "arguments": json.dumps({"path": "a.py"})}}]})
        msgs.append({"role": "tool", "tool_call_id": f"e{i}", "is_error": True, "content": "hunk mismatch"})
    msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": "bash1", "function": {"name": "execute", "arguments": json.dumps({"command": "pytest -q"})}}]})
    msgs.append({"role": "tool", "tool_call_id": "bash1", "content": "Exit code: 1\nAssertionError: boom"})
    msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": "bash2", "function": {"name": "execute", "arguments": json.dumps({"command": "pytest -q"})}}]})
    msgs.append({"role": "tool", "tool_call_id": "bash2", "content": "Exit code: 0\n5 passed"})
    for i in range(18):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"r{i}", "function": {"name": "Read", "arguments": json.dumps({"path": "b.py"})}}]})
        msgs.append({"role": "tool", "tool_call_id": f"r{i}", "is_error": True, "content": "file not found"})
    msgs.append({"role": "assistant", "content": "单测全过了。"})

    # Pass 1 (simulates sources.py)
    first_pass = extract_tool_signals(msgs)
    assert [(s["call_id"], s["tool"], s["ok"]) for s in first_pass] == [
        ("bash1", "execute", False),
        ("bash2", "execute", True),
    ]

    # Pass 2 (simulates MemoryClient.add receiving pre-extracted tool_signals from sources.py)
    jev = FakeJev({"scene": "CODING", "0:action": "ADD_SUPPLEMENT"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm)
    r = await c.add(messages=msgs, user_id="u", workspace_id="/repo", tool_signals=first_pass)
    raw = c.factory.vector.get(r.memory_id)
    assert len(raw.custom["tool_signals"]) == 2
    payload = json.loads(procedure_calls(llm)[0]["user"])
    assert len(payload["tool_signals"]) == 2
    assert [s["ok"] for s in payload["tool_signals"]] == [False, True]
    await c.aclose()


async def test_reconciler_action_question_with_target_and_tool_signals_stays_within_budget():
    """Each action sees only its own draft and selected target plus evidence."""
    heads = [
        CodingMemory(
            memory_id=f"head-{i:02d}",
            user_id="u",
            task=f"Existing procedure {i}: " + ("k" * 160),
            solution="x" * 600,
            workspace_id="/repo",
            branch="main",
        )
        for i in range(12)
    ]
    drafts = [
        CodingMemoryDraft(
            task=f"Draft {i}",
            solution="updated fix " + ("y" * 120),
            workspace_id="/repo",
            branch="main",
        )
        for i in range(4)
    ]
    signals = [
        {"seq": 0, "tool": "execute", "target": "pytest -q", "ok": False, "exit_code": 1, "error": "boom"},
        {"seq": 1, "tool": "execute", "target": "pytest -q", "ok": True, "exit_code": 0},
    ]
    calls: list[tuple[dict, dict]] = []

    def decide(*, state, questions):
        calls.append((state, questions))
        out = {}
        for qid, q in questions.items():
            if qid.endswith(":target"):
                offered = [k for k in q["criteria"] if k not in ("NONE", "MULTIPLE")]
                out[qid] = offered[0]
            elif qid.endswith(":action"):
                out[qid] = "ADD_OVERRIDE"
        return out

    max_chars = 11_500
    reconciler = CodingMemoryReconciler(jev=FakeJev(decide))
    ops = await reconciler.reconcile(
        drafts,
        [heads[i : i + 2] for i in range(len(drafts))],
        source_messages=[{"role": "user", "content": "fix bug " * 400}],
        max_state_chars=max_chars,
        tool_signals=signals,
    )
    assert [op.target_memory_id for op in ops] == [h.memory_id for h in heads[:4]]
    assert all(op.action == "ADD" and op.update_type == "OVERRIDE" for op in ops)
    assert len(calls) == 8
    for state, questions in calls:
        (qid, q), = questions.items()
        idx = int(qid.split(":")[0])
        assert [d["id"] for d in state["drafts"]] == [idx]
        if qid.endswith(":target"):
            assert "source" not in state and "tool_signals" not in state
            assert [h["memory_id"] for h in state["current"]] == [
                h.memory_id for h in heads[idx : idx + 2]
            ]
        else:
            assert state["source"] == [{"role": "user", "content": "fix bug " * 400}]
            assert state["tool_signals"] == signals
            assert [h["memory_id"] for h in state["current"]] == [heads[idx].memory_id]
            assert state["selected_targets"] == {str(idx): heads[idx].memory_id}
            assert "state.tool_signals" in q["instructions"]
        assert sum(len(json.dumps(o, ensure_ascii=False)) for o in (state, questions)) <= max_chars


async def test_procedure_writer_empty_tool_signals_list_falls_back_to_raw_and_messages(
    tmp_storage, fake_embed
):
    """Passing tool_signals=[] directly to ProcedureWriter.write falls back to raw/messages."""
    messages = [
        {"role": "user", "content": "跑测试"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "execute", "arguments": json.dumps({"command": "pytest -q"})}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "Exit code: 0\n3 passed"},
        {"role": "assistant", "content": "测试通过"},
    ]
    jev = FakeJev({"scene": "CODING", "0:action": "ADD_SUPPLEMENT"})
    llm = FakeLLMClient({"json": {"candidates": [CANDIDATE]}})
    c = client(tmp_storage, fake_embed, jev, llm)
    raw_res = await c.add_raw(messages=messages, user_id="u", workspace_id="/repo")
    raw = c.factory.vector.get(raw_res.memory_id)
    outcome = await c.procedures.write(
        messages=messages,
        raw=raw,
        request_id="req-empty-sigs",
        workspace_id="/repo",
        tool_signals=[],
    )
    assert outcome.coding and outcome.committed
    payload = json.loads(procedure_calls(llm)[0]["user"])
    assert len(payload["tool_signals"]) == 1
    assert payload["tool_signals"][0]["ok"] is True
    await c.aclose()


def test_extract_tool_signals_preserves_repeated_identical_extra_receipts_without_call_id():
    """Repeated identical commands without call_id in extra (e.g. Pi bashExecution:
    pass -> fail -> pass) must all be retained rather than collapsed by seen_sigs."""
    from memhub.coding.preproc import extract_tool_signals

    extra = [
        {"tool": "bash", "target": "pytest -q", "at": 100, "ok": True, "exit_code": 0},
        {"tool": "bash", "target": "pytest -q", "at": 101, "ok": False, "exit_code": 1, "error": "boom"},
        {"tool": "bash", "target": "pytest -q", "at": 102, "ok": True, "exit_code": 0},
        # Even with the same timestamp, a second identical extra run is not a duplicate pass.
        {"tool": "bash", "target": "pytest -q", "at": 102, "ok": True, "exit_code": 0},
    ]
    signals = extract_tool_signals([], extra=extra)
    assert [(s["seq"], s["ok"], s["exit_code"]) for s in signals] == [
        (0, True, 0),
        (1, False, 1),
        (2, True, 0),
        (3, True, 0),
    ]

    # When a call_id-less signal originates from messages and is also echoed in extra,
    # only the message-originated duplicate is consumed 1-for-1.
    msgs = [
        {"role": "tool", "name": "bash", "at": 100, "content": "Exit code: 0\nok"},
    ]
    deduped = extract_tool_signals(
        msgs,
        extra=[
            {"tool": "bash", "at": 100, "ok": True, "exit_code": 0},
            {"tool": "bash", "at": 105, "ok": True, "exit_code": 0},
        ],
    )
    assert [(s["seq"], s.get("at"), s["ok"]) for s in deduped] == [
        (0, 100, True),
        (1, 105, True),
    ]


def test_compact_tool_signals_renumbers_seq_after_transient_filter_and_preserves_truncation_gaps():
    """Filtering Edit/Read mechanics keeps seq contiguous; real >24 truncation keeps gaps."""
    from memhub.coding.preproc import compact_tool_signals, extract_tool_signals

    mixed = [
        {"seq": 0, "tool": "execute", "target": "pytest -q", "ok": False, "exit_code": 1, "error": "err"},
        {"seq": 1, "tool": "Edit", "ok": True},
        {"seq": 2, "tool": "Read", "ok": False, "error": "enoent"},
        {"seq": 3, "tool": "execute", "target": "pytest -q", "ok": True, "exit_code": 0},
    ]
    compacted = compact_tool_signals(mixed)
    assert [s["seq"] for s in compacted] == [0, 1]

    # Real >24 execution truncation in extract_tool_signals creates a gap that survives compact_tool_signals.
    many_exec = [
        {"tool": "execute", "target": f"cmd-{i}", "ok": True, "exit_code": 0}
        for i in range(30)
    ]
    extracted = extract_tool_signals([], extra=many_exec)
    assert len(extracted) == 24
    assert extracted[5]["seq"] == 5 and extracted[6]["seq"] == 12
    compacted_many = compact_tool_signals(extracted)
    assert [s["seq"] for s in compacted_many[:7]] == [0, 1, 2, 3, 4, 5, 12]


async def test_action_budget_accounts_for_json_escaped_evidence():
    draft = CodingMemoryDraft(task="t", solution="s")
    jev = FakeJev()
    source = [{"role": "user", "content": 'head' + '"' * 4_000 + 'tail'}]
    await CodingMemoryReconciler(jev=jev).reconcile(
        [draft], [[]], source_messages=source, max_state_chars=4_000,
    )
    call, = jev.calls
    content = call["state"]["source"][0]["content"]
    assert content.startswith("head") and content.endswith("tail")
    assert "elided" in content
    assert sum(len(json.dumps(o, ensure_ascii=False)) for o in call.values()) <= 4_000


async def test_action_budget_fails_before_sending_oversized_draft():
    draft = CodingMemoryDraft(task="t", solution="x" * 5_000)
    jev = FakeJev()
    with pytest.raises(CodingDecisionError, match="action exceeds"):
        await CodingMemoryReconciler(jev=jev).reconcile(
            [draft], [[]], source_messages=[{"role": "user", "content": "x"}],
            max_state_chars=4_000,
        )
    assert not jev.calls


async def test_multiple_adjudication_sends_one_head_at_a_time():
    heads = [CodingMemory(memory_id=i, user_id="u", task=i) for i in ("a", "b")]
    draft = CodingMemoryDraft(task="t", solution="s")
    jev = FakeJev({
        "0:target": "MULTIPLE", "0:action": "ADD_OVERRIDE",
        "0:a": "INCLUDE", "0:b": "EXCLUDE",
    })
    ops = await CodingMemoryReconciler(jev=jev).reconcile(
        [draft], [heads], source_messages=[{"role": "user", "content": "x"}]
    )
    cases = {next(iter(c["questions"])): c["state"] for c in jev.calls}
    for head in heads:
        state = cases[f"0:{head.memory_id}"]
        assert "source" not in state
        assert [m["memory_id"] for m in state["current"]] == [head.memory_id]
    assert [m["memory_id"] for m in cases["0:action"]["current"]] == ["a"]
    assert [(op.action, op.update_type, op.target_memory_id) for op in ops] == [
        ("ADD", "OVERRIDE", "a"),
    ]
