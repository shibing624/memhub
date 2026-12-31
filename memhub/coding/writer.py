"""Procedure pipeline: JEV scene → candidates → JEV decisions → version plan.

Procedures share the main vector store, the L0_RAW source and the request journal
with chat memories. The chat facts of the same write and its procedures therefore
cite the same raw node (provenance), retire through the same version plan, and
feed the same System 2 digest.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import asdict, dataclass, field, replace

from openai import APIError

from memhub.coding.extractor import CodingMemoryExtractor, CombinedExtraction
from memhub.coding.judge import classify_messages_is_coding
from memhub.coding.preproc import (
    coding_dialogue,
    extract_files,
    extract_tool_signals,
    fit_dialogue,
)
from memhub.coding.reconciler import CodingMemoryReconciler
from memhub.coding.types import (
    PROCEDURE_KIND,
    RETIRING_UPDATES,
    CodingDecisionError,
    CodingMemory,
    CodingMemoryDraft,
    CodingReconcileOp,
    version_boundary,
)
from memhub.errors import StaleDecisionError
from memhub.isolation import build_filter
from memhub.providers.llm import LLMOutputTruncatedError
from memhub.providers.usage import usage_stage
from memhub.registry import ComponentFactory
from memhub.sdk_models import MemoryDecision
from memhub.types import Layer, MemoryNode, MemoryStatus


@dataclass
class ProcedureOutcome:
    """Result of the procedure half of one write."""

    # False when JEV judged the trajectory not to be engineering work.
    coding: bool
    node_ids: list[str] = field(default_factory=list)
    decisions: list[MemoryDecision] = field(default_factory=list)
    committed: bool = False


@dataclass
class CombinedProcedureAttempt:
    """Write-local state shared by the extraction callback and procedure commit."""

    source: list[dict]
    coding: bool | None = None
    scene_error: Exception | None = None
    extracted: CombinedExtraction | None = None


def _settle(ops: list[CodingReconcileOp]) -> list[CodingReconcileOp]:
    """Give each current head at most one retiring claim, without another model call.

    A version plan retires a head once: a replacement and an archive of the same
    head, or two of either, contradict each other. The highest-confidence claim
    wins; a losing replacement is kept as an independent version and a losing
    archive keeps only its raw source.
    """
    out = list(ops)
    claims: dict[str, list[int]] = {}
    for i, op in enumerate(ops):
        retiring = op.action == "DELETE" or (
            op.action == "ADD" and op.update_type in RETIRING_UPDATES
        )
        if retiring and op.target_memory_id:
            claims.setdefault(op.target_memory_id, []).append(i)
    for idxs in claims.values():
        best = max(idxs, key=lambda i: ops[i].confidence)
        for i in idxs:
            if i == best:
                continue
            if ops[i].action == "ADD":
                out[i] = replace(
                    ops[i], update_type="SUPPLEMENT", target_memory_id=None
                )
            else:
                out[i] = replace(
                    ops[i],
                    action="RAW_ONLY",
                    target_memory_id=None,
                    reason=f"{ops[i].reason}: head already claimed in this write",
                )
    return out


class ProcedureWriter:
    def __init__(self, *, factory: ComponentFactory) -> None:
        self.factory = factory
        settings = factory.settings
        self.extractor = CodingMemoryExtractor(llm=factory.llm)
        self.reconciler = CodingMemoryReconciler(
            jev=factory.jev, compact_evidence=settings.procedure_compact_evidence
        )
        self.source_max_chars = settings.procedure_source_max_chars
        self.decision_max_state_chars = min(
            settings.jev_max_question_chars, settings.jev_max_request_chars
        )

    @staticmethod
    def request_key(raw: MemoryNode, request_id: str) -> str:
        return f"procedure:{raw.node_id}:{request_id}"

    def prepare_combined(
        self, messages: list[dict]
    ) -> CombinedProcedureAttempt | None:
        # Use the same dialogue as the independent procedure path so scene
        # decisions, combined citations and adjudication evidence stay aligned.
        if not messages:
            return None
        dialogue = coding_dialogue(messages)
        if (
            self.source_max_chars > 0
            and sum(len(message.get("content") or "") for message in dialogue)
            > self.source_max_chars
        ):
            return None
        return CombinedProcedureAttempt(fit_dialogue(dialogue, self.source_max_chars))

    async def _is_coding(self, source: list[dict]) -> bool:
        with usage_stage("coding_scene_jev"):
            return await classify_messages_is_coding(source, self.factory.jev)

    @staticmethod
    def _signals(
        messages: list[dict], raw: MemoryNode, tool_signals: list[dict] | None
    ) -> list[dict] | None:
        return (
            tool_signals
            or (raw.custom or {}).get("tool_signals")
            or extract_tool_signals(messages)
            or None
        )

    async def extract_chat(
        self,
        raw: MemoryNode,
        current_time: str,
        *,
        attempt: CombinedProcedureAttempt,
        messages: list[dict],
        tool_signals: list[dict] | None,
    ) -> dict | None:
        """Generate both candidate sets after L0 has been persisted."""
        try:
            attempt.coding = await self._is_coding(attempt.source)
        except Exception as exc:  # noqa: BLE001 - re-raised after the chat commit
            # Before combining, a scene failure happened after chat committed.
            # Keep that behavior by letting chat finish and surfacing it there.
            attempt.scene_error = exc
            return None
        if not attempt.coding:
            return None
        signals = self._signals(messages, raw, tool_signals)
        try:
            attempt.extracted = await self.extractor.extract_combined(
                attempt.source, current_time=current_time, tool_signals=signals
            )
        except (
            APIError,
            json.JSONDecodeError,
            CodingDecisionError,
            LLMOutputTruncatedError,
        ):
            # Do not repeat the combined request. Let the independent extractors
            # run in order so chat can commit before the procedure is attempted.
            return None
        return attempt.extracted.chat

    def _shortlists(
        self,
        scope: tuple[str, str, str],
        drafts: list[CodingMemoryDraft],
        embeddings: list[list[float]],
    ) -> tuple[list[list[CodingMemory]], dict[str, list[CodingMemory]]]:
        if not drafts:
            return [], {}
        where = build_filter(
            app_ids=[scope[0]],
            user_id=scope[1],
            agent_ids=[scope[2]],
            layers=[Layer.L1_FACT],
            statuses=[MemoryStatus.ACTIVE],
            kinds=[PROCEDURE_KIND],
        )
        vector = self.factory.vector
        boundaries = {version_boundary(draft) for draft in drafts}
        groups = {boundary: {} for boundary in boundaries}
        for node in vector.get_metadata_nodes(where):
            memory = CodingMemory.from_node(node)
            boundary = version_boundary(memory)
            if boundary in groups:
                groups[boundary][memory.memory_id] = memory

        # Chroma cannot filter nested procedure metadata. Use eligible IDs as
        # a filter before ranking, without changing the on-disk schema.
        target_limit = 8
        shortlists: list[list[CodingMemory]] = []
        histories: dict[str, list[CodingMemory]] = {}
        for draft, embedding in zip(drafts, embeddings, strict=True):
            group = groups[version_boundary(draft)]
            heads = [m.memory_id for m in group.values() if m.is_latest]
            if not heads:
                shortlists.append([])
                continue
            hits = vector.query(
                embedding=embedding,
                where=where | {"node_id": {"$in": heads}},
                top_k=target_limit,
            )
            scores = {hit.node_id: hit.score for hit in hits}
            # An ancestor may match wording that the current head no longer uses.
            # Its score can promote the current descendant, never the ancestor.
            bridges: dict[str, list[str]] = {}
            old_versions: dict[str, list[CodingMemory]] = {}
            for head in heads:
                seen = {head}
                pending = list(group[head].supersedes)
                while pending:
                    old_id = pending.pop()
                    if old_id in seen or old_id not in group or group[old_id].is_latest:
                        continue
                    old = group[old_id]
                    seen.add(old_id)
                    bridges.setdefault(old_id, []).append(head)
                    old_versions.setdefault(head, []).append(old)
                    pending.extend(old.supersedes)
            if bridges:
                old_hits = vector.query(
                    embedding=embedding,
                    where=where | {"node_id": {"$in": list(bridges)}},
                    top_k=target_limit,
                )
                matched = {hit.node_id: hit.score for hit in old_hits}
                for old_id, score in matched.items():
                    for head in bridges[old_id]:
                        scores[head] = max(scores.get(head, score), score)
            else:
                matched = {}
            selected = sorted(scores, key=scores.__getitem__, reverse=True)[
                :target_limit
            ]
            shortlists.append([group[head] for head in selected])
            for head in selected:
                versions = old_versions.get(head, [])
                if versions:
                    remembered = {m.memory_id: m for m in histories.get(head, [])}
                    prioritized = sorted(
                        (m for m in versions if m.memory_id in matched),
                        key=lambda m: matched[m.memory_id],
                        reverse=True,
                    )
                    histories[head] = list(
                        {
                            m.memory_id: m
                            for m in [*prioritized, *remembered.values(), *versions]
                        }.values()
                    )
        return shortlists, histories

    async def write(
        self,
        *,
        messages: list[dict],
        raw: MemoryNode,
        request_id: str,
        workspace_id: str | None = None,
        branch: str | None = None,
        tool_signals: list[dict] | None = None,
        attempt: CombinedProcedureAttempt | None = None,
    ) -> ProcedureOutcome:
        """Decide and commit the procedures of one trajectory.

        A committed request replays from the plan journal. Model failures
        propagate; the trajectory is already retained as ``raw``.
        """
        request_key = self.request_key(raw, request_id)
        done = self.factory.vector.completed_request(request_key)
        if done is not None:
            return ProcedureOutcome(
                coding=True,
                node_ids=list(done["extra_node_ids"]),
                decisions=[MemoryDecision(**d) for d in done["decisions"]],
                committed=done["commit_passed"],
            )
        # Only the dialogue and compact objective tool_signals are judged
        # material: raw tool output is left out so long coding sessions stay
        # inside the extractor and Jev budgets.
        if attempt is not None and attempt.scene_error is not None:
            raise attempt.scene_error
        source = (
            attempt.source
            if attempt is not None
            else fit_dialogue(coding_dialogue(messages), self.source_max_chars)
        )
        coding = attempt.coding if attempt is not None else None
        if coding is None:
            coding = await self._is_coding(source)
        if not coding:
            # Not coding is re-decided on retry; nothing is recorded.
            return ProcedureOutcome(coding=False)
        signals = self._signals(messages, raw, tool_signals)
        draft_context = {
            "files": extract_files(messages),
            "workspace_id": workspace_id,
            "branch": branch,
            "session_id": raw.session_id,
        }
        if attempt is not None and attempt.extracted is not None:
            drafts = self.extractor.drafts_from_candidates(
                attempt.extracted.procedure_candidates,
                source_size=len(source),
                **draft_context,
            )
        else:
            # A retry may already have the completed chat plan. Generate only
            # the unfinished procedure side, with the original procedure path.
            drafts = await self.extractor.extract(
                source, tool_signals=signals, **draft_context
            )
        with usage_stage("candidate_embed"):
            embeddings = (
                await self.factory.embed.embed_batch(
                    [draft.index_text() for draft in drafts]
                )
                if drafts
                else []
            )
        scope = (raw.app_id, raw.user_id, raw.agent_id)
        # Rank and decide against the heads visible under the per-scope decision lock.
        async with self.factory.commit_locks.get("decision::" + "::".join(scope)):
            candidates, histories = await asyncio.to_thread(
                self._shortlists, scope, drafts, embeddings
            )
            with usage_stage("coding_jev"):
                ops = await self.reconciler.reconcile(
                    drafts,
                    candidates,
                    source_messages=source,
                    history_versions=histories,
                    max_state_chars=self.decision_max_state_chars,
                    tool_signals=signals,
                )
            revisions = {m.memory_id: m.revision for heads in candidates for m in heads}
            return await self._commit(
                _settle(ops), drafts, embeddings, revisions, raw, scope, request_key
            )

    async def _commit(
        self,
        ops: list[CodingReconcileOp],
        drafts: list[CodingMemoryDraft],
        embeddings: list[list[float]],
        revisions: dict[str, int],
        raw: MemoryNode,
        scope: tuple[str, str, str],
        request_key: str,
    ) -> ProcedureOutcome:
        nodes: list[MemoryNode] = []
        archives: list[str] = []
        expected: dict[str, int] = {}
        decisions: list[MemoryDecision] = []
        for op in ops:
            draft = drafts[op.draft_idx]
            proposal = f"procedure:{op.draft_idx}"
            target = op.target_memory_id
            node_id = ""
            if op.action == "ADD":
                retires = op.update_type in RETIRING_UPDATES
                if retires:
                    expected[target] = revisions[target]
                node_id = str(
                    uuid.uuid5(uuid.NAMESPACE_URL, f"{request_key}:{op.draft_idx}")
                )
                nodes.append(
                    MemoryNode(
                        node_id=node_id,
                        content=draft.content(),
                        layer=Layer.L1_FACT,
                        kind=PROCEDURE_KIND,
                        app_id=raw.app_id,
                        user_id=raw.user_id,
                        agent_id=raw.agent_id,
                        session_id=raw.session_id,
                        memory_at=raw.memory_at,
                        tags=list(draft.files),
                        supersedes=[target] if retires else [],
                        embedding=embeddings[op.draft_idx],
                        custom={
                            # Stored whole (None kept): the reader requires every field.
                            "procedure": asdict(draft.detail()),
                            "source_ids": [raw.node_id],
                            "source_node_id": raw.node_id,
                            "update_type": op.update_type,
                            "conflicts_with": (
                                [target] if op.update_type == "CONFLICT" else []
                            ),
                            "proposal_ids": [proposal],
                        },
                    )
                )
            elif op.action == "DELETE":
                expected[target] = revisions[target]
                archives.append(target)
            decisions.append(
                MemoryDecision(
                    action=op.action,
                    update_type=op.update_type or None,
                    targets=[target] if target else [],
                    proposal_ids=[node_id or proposal],
                    source_ids=[raw.node_id],
                    reason=op.reason,
                    confidence=op.confidence,
                )
            )
        if not drafts:
            decisions.append(
                MemoryDecision(
                    action="RAW_ONLY",
                    source_ids=[raw.node_id],
                    reason="RAW_ONLY: no explicit candidates",
                )
            )
        ok = await asyncio.to_thread(
            self.factory.vector.apply_version_plan,
            nodes=nodes,
            expected=expected,
            archives=archives,
            scope=scope,
            request_key=request_key,
            decisions=[d.to_dict() for d in decisions],
        )
        if not ok:
            raise StaleDecisionError(
                "procedure targets changed concurrently; retry write"
            )
        return ProcedureOutcome(
            coding=True,
            node_ids=[n.node_id for n in nodes],
            decisions=decisions,
            committed=bool(nodes or archives),
        )
