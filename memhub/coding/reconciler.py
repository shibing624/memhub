"""JEV decides each procedure against a bounded, pre-ranked shortlist."""

import asyncio
import json
from typing import Any

from memhub.coding.judge import evaluate_decisions
from memhub.coding.preproc import compact_tool_signals, fit_dialogue
from memhub.coding.types import (
    CodingDecisionError,
    CodingMemory,
    CodingMemoryDraft,
    CodingReconcileOp,
    version_boundary,
)
from memhub.providers.jev import DecisionProvider, JevAnswer
from memhub.providers.usage import usage_stage

_ACTIONS = {
    "ADD_SUPPLEMENT": "Independent learning or a distinct occurrence; append. Initial solution without a baseline belongs here.",
    "ADD_OVERRIDE": "Confirmed replacement of the same task and boundary. Append a complete version. Returning to an ancestor solution overrides the current head, never SKIP.",
    "ADD_TEMPORAL": "Explicit limited exception that coexists with the long-term solution. Do not retire the baseline.",
    "ADD_NEGATE": "Explicit termination of an existing solution.",
    "ADD_CONFLICT": "Competing simultaneous solutions with no explicit change or authority. Keep both; do not retire either.",
    "SKIP": "A CURRENT head already fully covers this claim. The incoming source, the draft itself and history NEVER mean known. NONE is not coverage.",
    "RAW_ONLY": "Supported candidate has no durable persistence value; keep source.",
    "DELETE": "Explicit retraction; archive the current head, do not erase it.",
    "INVALID": "Candidate invents facts or incorrectly attributes source evidence.",
    "NEED_CONTEXT": "Insufficient evidence or a lossless version is unavailable.",
}
_WITH_TARGET = (
    "ADD_OVERRIDE",
    "ADD_NEGATE",
    "ADD_CONFLICT",
    "ADD_SUPPLEMENT",
    "SKIP",
    "DELETE",
    "INVALID",
    "NEED_CONTEXT",
)
_WITHOUT_TARGET = (
    "ADD_SUPPLEMENT",
    "ADD_TEMPORAL",
    "RAW_ONLY",
    "INVALID",
    "NEED_CONTEXT",
)
_NEEDS_TARGET = set(_WITH_TARGET) - {"ADD_SUPPLEMENT", "INVALID", "NEED_CONTEXT"}
_OPTION_CHARS = 240
_HISTORY_LIMIT = 3


def _json_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _size(state: dict, questions: dict) -> int:
    return _json_chars(state) + _json_chars(questions)


def _fit_source(state: dict, questions: dict, max_chars: int) -> None:
    if _size(state, questions) <= max_chars:
        return
    source = state["source"]
    low, high = 1, sum(len(m["content"]) for m in source) - 1
    best = None
    while low <= high:
        budget = (low + high) // 2
        state["source"] = fit_dialogue(source, budget)
        if _size(state, questions) <= max_chars:
            best = state["source"]
            low = budget + 1
        else:
            high = budget - 1
    if best is None:
        raise CodingDecisionError("coding action exceeds the Jev context budget")
    state["source"] = best


def _material(item: CodingMemory | CodingMemoryDraft) -> dict[str, Any]:
    return {
        "task": item.task,
        "solution": item.solution,
        "boundary_envs": item.boundary_envs,
        "boundary_scope": item.boundary_scope,
        "workspace_id": item.workspace_id,
        "branch": item.branch,
        **({"session_id": item.session_id} if item.boundary_scope == "strict" else {}),
    }


def _add_history(
    state: dict,
    questions: dict,
    histories: dict[str, list[CodingMemory]],
    max_chars: int,
) -> None:
    remaining = max_chars - _size(state, questions)
    for head in state["current"]:
        versions = head["history_versions"]
        for old in histories.get(head["memory_id"], []):
            version = {"memory_id": old.memory_id, **_material(old)}
            size = _json_chars(version) + (2 if versions else 0)
            if size > remaining:
                continue
            versions.append(version)
            remaining -= size
            if len(versions) == _HISTORY_LIMIT:
                break


def _target_question(draft_idx: int, heads: list[dict]) -> dict[str, Any]:
    return {
        "type": "choice",
        "instructions": (
            f"Select the one CURRENT head for a relation to draft id={draft_idx}, "
            "or NONE when it is independent, explicitly temporary, lacks durable value, "
            "or has independent environment constraints. Compare complete solutions. "
            "Use history to recognise a return to an older solution, but select the "
            "current head, never an ancestor. Choose MULTIPLE only when candidates "
            "need per-head adjudication; exactly one head must be established."
        ),
        "criteria": {
            **{head["memory_id"]: head["task"][:_OPTION_CHARS] for head in heads},
            "NONE": "No current head",
            "MULTIPLE": "Needs per-head adjudication",
        },
    }


def _action_question(
    draft_idx: int,
    *,
    has_target: bool,
    has_tool_signals: bool,
) -> dict[str, Any]:
    signals_note = (
        " state.tool_signals holds supplementary execution receipts (some hosts log "
        "failures only and omit later passes): facts cited from tool_signals are valid "
        "source evidence, and earlier failures do not invalidate a later passing outcome "
        "or design summary in source."
        if has_tool_signals
        else ""
    )
    if has_target:
        instructions = (
            f"Draft id={draft_idx} already has one selected current head in the same "
            "version boundary. Its environment constraints must describe the same "
            "solution context. Choose only a relation to that head: SKIP if it fully "
            "covers the draft, ADD_OVERRIDE or ADD_NEGATE to replace or end it, "
            "ADD_CONFLICT to keep both, DELETE to archive it. INVALID if the draft "
            "invents facts. NEED_CONTEXT if a lossless version is unavailable. "
            "ADD_SUPPLEMENT when the draft only adds to the head (a complementary "
            "fragment, not a replacement): both stay current, the head is not retired."
        )
        keys = _WITH_TARGET
    else:
        instructions = (
            f"Draft id={draft_idx} has no selected current head. There is nothing to "
            "update, cover, negate, conflict with, or delete. ADD_SUPPLEMENT appends "
            "an independent solution. ADD_TEMPORAL is a limited exception and does "
            "not link a baseline. RAW_ONLY keeps only the source. INVALID if the "
            "draft invents facts. NEED_CONTEXT if the evidence is insufficient."
        )
        keys = _WITHOUT_TARGET
    return {
        "type": "choice",
        "instructions": instructions + signals_note,
        "criteria": {key: _ACTIONS[key] for key in keys},
    }


def _cited_evidence(draft: CodingMemoryDraft, source: list[dict]) -> list[dict]:
    ids = draft.source_message_ids
    if not ids or any(
        type(idx) is not int or not 0 <= idx < len(source) for idx in ids
    ):
        return source
    # Keep the entire user/assistant exchange around each cited message, so the
    # prose and its qualifications are not separated by extraction's citations.
    start = 0
    bounds = []
    for idx, message in enumerate(source):
        if idx and message.get("role") == "user":
            bounds.append((start, idx))
            start = idx
    bounds.append((start, len(source)))
    return [
        message
        for start, end in bounds
        if any(start <= idx < end for idx in ids)
        for message in source[start:end]
    ]


class CodingMemoryReconciler:
    def __init__(
        self, *, jev: DecisionProvider, compact_evidence: bool = False
    ) -> None:
        self.jev = jev
        self.compact_evidence = compact_evidence

    async def reconcile(
        self,
        drafts: list[CodingMemoryDraft],
        candidates: list[list[CodingMemory]],
        *,
        source_messages: list[dict],
        history_versions: dict[str, list[CodingMemory]] | None = None,
        max_state_chars: int = 60_000,
        tool_signals: list[dict[str, Any]] | None = None,
    ) -> list[CodingReconcileOp]:
        if not source_messages:
            raise CodingDecisionError("coding reconciliation requires source evidence")
        signals = compact_tool_signals(tool_signals)
        histories = history_versions or {}

        async def decide(
            idx: int, draft: CodingMemoryDraft, heads: list[CodingMemory]
        ) -> CodingReconcileOp:
            draft_state = {"drafts": [{"id": idx, **_material(draft)}]}
            selected = await self._select_target(
                idx, draft, draft_state, heads, histories, max_state_chars
            )
            target_id = selected["memory_id"] if selected else None
            key = f"{idx}:action"
            questions = {
                key: _action_question(
                    idx, has_target=selected is not None, has_tool_signals=bool(signals)
                )
            }

            async def adjudicate(source: list[dict], stage: str) -> JevAnswer:
                state = {
                    **draft_state,
                    "current": [dict(selected, history_versions=[])]
                    if selected
                    else [],
                    "selected_targets": {str(idx): target_id} if selected else {},
                    "source": source,
                }
                if signals:
                    state["tool_signals"] = signals
                _fit_source(state, questions, max_state_chars)
                _add_history(state, questions, histories, max_state_chars)
                with usage_stage(stage):
                    return (
                        await evaluate_decisions(
                            self.jev, state=state, questions=questions
                        )
                    )[key]

            evidence = (
                _cited_evidence(draft, source_messages)
                if self.compact_evidence and selected is None
                else source_messages
            )
            if len(evidence) < len(source_messages):
                answer = await adjudicate(evidence, "procedure_action_compact")
                if answer.choice not in {"ADD_SUPPLEMENT", "ADD_TEMPORAL"}:
                    answer = await adjudicate(
                        source_messages, "procedure_action_fallback"
                    )
            else:
                answer = await adjudicate(source_messages, "procedure_action")
            action = answer.choice
            reason = action
            if action == "NEED_CONTEXT":
                action = "ADD_SUPPLEMENT"
                reason = "NEED_CONTEXT: kept as an independent version"
            return CodingReconcileOp(
                action="ADD" if action.startswith("ADD_") else action,
                update_type=action.removeprefix("ADD_")
                if action.startswith("ADD_")
                else "",
                draft_idx=idx,
                target_memory_id=target_id if action in _NEEDS_TARGET else None,
                reason=reason,
                confidence=answer.confidence or 0.0,
            )

        pairs = list(zip(drafts, candidates, strict=True))
        return await asyncio.gather(
            *(decide(idx, draft, heads) for idx, (draft, heads) in enumerate(pairs))
        )

    async def _select_target(
        self,
        idx: int,
        draft: CodingMemoryDraft,
        draft_state: dict,
        heads: list[CodingMemory],
        histories: dict[str, list[CodingMemory]],
        max_chars: int,
    ) -> dict | None:
        if not heads:
            return None
        boundary = version_boundary(draft)
        current: list[dict] = []
        seen = {"NONE", "MULTIPLE"}
        for head in heads:
            if not head.is_latest or version_boundary(head) != boundary:
                raise CodingDecisionError(
                    "invalid coding current target boundary or status"
                )
            if head.memory_id in seen:
                raise CodingDecisionError("invalid coding current target ID")
            seen.add(head.memory_id)
            current.append(
                {"memory_id": head.memory_id, **_material(head), "history_versions": []}
            )
        state = {**draft_state, "current": current}
        key = f"{idx}:target"
        while True:
            questions = {key: _target_question(idx, current)}
            if _size(state, questions) <= max_chars:
                break
            if len(current) == 1:
                raise CodingDecisionError(
                    "coding target exceeds the Jev context budget"
                )
            current.pop()
        _add_history(state, questions, histories, max_chars)
        with usage_stage("procedure_target"):
            choice = (
                await evaluate_decisions(self.jev, state=state, questions=questions)
            )[key].choice
        if choice == "NONE":
            return None
        if choice != "MULTIPLE":
            return next(head for head in current if head["memory_id"] == choice)

        async def adjudicate(head: dict) -> str:
            head_id = head["memory_id"]
            name = f"{idx}:{head_id}"
            qs = {
                name: {
                    "type": "choice",
                    "instructions": f"Is current head {head_id} required for draft id={idx}?",
                    "criteria": {
                        "INCLUDE": "Required",
                        "EXCLUDE": "Unrelated",
                        "UNSURE": "Insufficient evidence",
                    },
                }
            }
            single = {**draft_state, "current": [dict(head, history_versions=[])]}
            if _size(single, qs) > max_chars:
                raise CodingDecisionError(
                    "coding target exceeds the Jev context budget"
                )
            _add_history(single, qs, histories, max_chars)
            with usage_stage("procedure_target"):
                return (await evaluate_decisions(self.jev, state=single, questions=qs))[
                    name
                ].choice

        choices = await asyncio.gather(*(adjudicate(head) for head in current))
        matches = [
            head for head, answer in zip(current, choices) if answer == "INCLUDE"
        ]
        return matches[0] if "UNSURE" not in choices and len(matches) == 1 else None
