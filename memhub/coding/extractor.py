"""Generate complete procedure candidates; JEV owns all semantic decisions."""

import json
import math
from dataclasses import dataclass
from typing import Any

from memhub.coding.preproc import compact_tool_signals
from memhub.coding.types import (
    BOUNDARY_SCOPES,
    CodingDecisionError,
    CodingMemoryDraft,
)
from memhub.providers.llm import LLMClient, LLMOutputTruncatedError
from memhub.providers.usage import usage_stage

_PROCEDURE_INSTRUCTIONS = """Generate candidate procedure memories from the source JSON.
The source is a coding session between a user and a coding agent: either a JSON
array of dialogue turns (user requests and the assistant's answers; raw tool output
is left out), or an object {"dialogue": [...], "tool_signals": [...]} where
tool_signals is a compact chronological list of objective execution receipts
(seq, tool, target, ok, exit_code, error) from the same session.
A procedure is durable, reusable engineering experience (latent rules and non-obvious
lessons): how a non-trivial bug or failure was diagnosed and solved, its root cause,
verified project commands/configurations, architectural or design decisions with
their rationale, explicit engineering rules/constraints set by the user, environment
gotchas, or an approach that failed and why it must be avoided.
Distinguish durable latent rules from ephemeral session state: skip facts that a
future agent can trivially see by reading the current files, routine mechanical
edits/renames with no non-obvious lesson, transient status narration, or unverified
speculation. Do not self-censor genuine rules or solutions merely because they might
already exist in memory: JEV independently decides knownness, coverage and version
updates against existing heads.
Use the user's explicit corrections, constraints and decisions as primary evidence.
Preserve explicit rules even if they have not been executed, but label a decision as
a decision. Treat a fix or root cause as verified only when the source reports a
concrete check and its outcome (or tool_signals records ok=true / exit_code=0 for
that check). Note that some hosts only log failures in tool_signals, and long
sessions may have non-contiguous seq numbers where middle entries were omitted;
therefore the absence of an ok=true entry alone (or a gap in seq numbers) does not
contradict a concrete passing check reported in the dialogue. However, if a
contiguous tool_signals trace shows a test/check failed (ok=false or non-zero
exit_code) and neither a later ok=true signal nor a concrete passing check result
in the dialogue shows it passed afterward, DO NOT emit a candidate claiming the fix
works (omit the candidate instead of promoting an unverified claim or tentative
fix). When tool_signals shows a durable environment, build, dependency, command or
runtime failure (ok=false with a concrete error) before a later approach succeeded,
retain the failed approach and exact error text as a reusable pitfall alongside the
verified solution, even if the assistant's final answer omitted the intermediate
failure. When tool_signals accompanies a slice of a longer dialogue, cite only
signals relevant to the tasks discussed in that slice; do not attach unrelated
signals or duplicate candidates across slices. Ignore transient agent tool-use
glitches in tool_signals with no durable engineering lesson.
Do not promote a proposed command, a plan or a suspected cause to a working solution.
Skip personal identity and one-off requests.
Keep one reusable lesson per candidate. Remove the session recap but retain the
diagnostic signal, cause if established, exact steps, checks and failure conditions
needed to apply the lesson. Preserve commands, paths, versions and error text verbatim.
Use the narrowest scope supported by the source; do not generalize a repo or machine
constraint to other repos or environments. Omit unknown details rather than guessing.
Write generated prose in the language of the user's request, not the assistant's.
For a Chinese request (including Traditional Chinese), write task, solution,
boundary_envs and paraphrased search keys in Simplified Chinese; keep technical
literals and verbatim quoted search keys unchanged.
"""

_PROCEDURE_SCHEMA = """- task: string, a short, self-contained question about the component and problem
- search_keys: array of strings, alternative phrasings of the task: the user's own
  wording of the problem (verbatim when the source has it), the exact error message
  or symptom, and a short rephrasing someone would search for later
- solution: string, the minimal actionable explanation with supporting evidence
- boundary_envs: string, environment constraints in one sentence ("" if none)
- boundary_scope: "strict" only for a single session; "project" for a repo-specific
  lesson even if it has an OS or version constraint; "user" for a personal rule
  across projects; "global" only when evidence supports a general rule
- confidence: number in [0, 1]
Return an empty candidates array when the source contains only ephemeral edits or no durable engineering knowledge.
Language example (not evidence): for a user asking "為什麼同步失敗", the generated
task is "为什么同步失败", not a verbatim copy of the Traditional Chinese phrase; only
verbatim search keys may keep "為什麼同步失敗". Check that all generated prose uses
Simplified Chinese before returning.
"""

_EXTRACT_PROMPT = (
    _PROCEDURE_INSTRUCTIONS
    + '\nOutput a JSON object {"candidates": [...]}, each candidate an object with:\n'
    + _PROCEDURE_SCHEMA
)
_COMBINED_PROMPT = (
    "The procedure rules below apply only to candidates, not ordinary chat memories.\n"
    + _PROCEDURE_INSTRUCTIONS
    + """
Generate ordinary chat memories independently from the reusable procedures.
For chat, use ONLY the dialogue, never tool_signals as chat evidence. Extract faithful,
atomic and reusable personal/project facts and explicit plans, not incidental progress.
Keep supported details (names, exact literals, values/units, conditions, exceptions,
negation and reasons); preserve who stated them, including whether an assistant claim
is only advice. Do not infer traits or plans from a one-off request. Never generalize a
project rule to a standing personal preference. Do not repeat candidates within chat.
Use the same language as the user's prose (Simplified Chinese for Chinese).
Use current_time only to resolve explicitly stated relative dates. For an explicit
validity exception include valid_from/valid_until (YYYY-MM-DD) and temporal_scope
(the source wording); otherwise omit those fields. A scheduled event is not a validity
window. For a withdrawal/forget request, do not write the withdrawn detail as memory;
write one fact stating the user withdrew it and not to use it.

Return exactly one JSON object with this envelope (empty arrays are valid):
{"chat":{"identity":[],"facts":[],"intentions":[],"basic_info":{}},"candidates":[]}
Each chat item has content (standalone sentence) and speaker ("user" or "assistant").
identity is stable user attributes/preferences; facts is events, project facts/rules
and concrete details; intentions is what the user explicitly plans to do. Keep
basic_info empty. Candidates are independent across chat and procedure; do not omit a
chat fact merely because a procedure uses it, or vice versa.

Each item in candidates is a procedure object with:
"""
    + _PROCEDURE_SCHEMA
    + """
Each procedure may include source_message_ids, a list of zero-based positions in the
supplied dialogue array for turns supporting the rule, correction, or validation. Use
only positions in that array, never tool_signals sequence numbers. Omit if unsure.
"""
)


@dataclass(frozen=True)
class CombinedExtraction:
    chat: dict
    # Kept unparsed until chat commits: malformed procedures must not lose chat work.
    procedure_candidates: Any


# A long session can hold more procedures than one completion's ``max_tokens``
# can write out; the source is then halved and each half extracted on its own,
# down to this many messages.
_MIN_SPLIT_MESSAGES = 2


class CodingMemoryExtractor:
    def __init__(self, *, llm: LLMClient) -> None:
        self.llm = llm

    async def extract_combined(
        self,
        messages: list[dict],
        *,
        current_time: str,
        tool_signals: list[dict[str, Any]] | None = None,
    ) -> CombinedExtraction:
        payload = {
            "current_time": current_time,
            "dialogue": messages,
            "tool_signals": compact_tool_signals(tool_signals),
        }
        # No source slicing here: the combined path is a single generation and
        # the procedure indices refer to exactly the supplied dialogue.
        with usage_stage("combined_extract"):
            data = await self.llm.chat_json(
                system=_COMBINED_PROMPT,
                user=json.dumps(payload, ensure_ascii=False),
                temperature=0.0,
                retries=0,
            )
        chat = data.get("chat") if isinstance(data, dict) else None
        if (
            not isinstance(chat, dict)
            or any(
                not isinstance(chat.get(key, []), list)
                for key in ("identity", "facts", "intentions")
            )
            or not isinstance(chat.get("basic_info", {}), dict)
        ):
            raise CodingDecisionError(
                'combined extraction requires a valid "chat" object'
            )
        return CombinedExtraction(chat, data.get("candidates"))

    async def extract(
        self,
        messages: list[dict],
        *,
        files: list[str],
        workspace_id: str | None = None,
        branch: str | None = None,
        session_id: str = "",
        tool_signals: list[dict[str, Any]] | None = None,
    ) -> list[CodingMemoryDraft]:
        compact = compact_tool_signals(tool_signals)
        items = await self._candidates(messages, tool_signals=compact)
        return self.drafts_from_candidates(
            items,
            files=files,
            workspace_id=workspace_id,
            branch=branch,
            session_id=session_id,
        )

    def drafts_from_candidates(
        self,
        items: Any,
        *,
        files: list[str],
        workspace_id: str | None = None,
        branch: str | None = None,
        session_id: str = "",
        source_size: int | None = None,
    ) -> list[CodingMemoryDraft]:
        if not isinstance(items, list):
            raise CodingDecisionError(
                'coding extraction requires a {"candidates": [...]} object'
            )
        drafts: list[CodingMemoryDraft] = []
        for item in items:
            if not isinstance(item, dict):
                raise CodingDecisionError("invalid coding candidate object")
            task = self._text(item, "task", required=True)
            solution = self._text(item, "solution", required=True)
            keys = item.get("search_keys", [])
            if not isinstance(keys, list) or any(
                not isinstance(key, str) or not key.strip() for key in keys
            ):
                raise CodingDecisionError("invalid coding candidate search_keys")
            scope = item.get("boundary_scope", "project")
            confidence = item.get("confidence", 0.7)
            if scope not in BOUNDARY_SCOPES:
                raise CodingDecisionError("invalid coding candidate boundary_scope")
            if (
                isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not math.isfinite(confidence)
                or not 0 <= confidence <= 1
            ):
                raise CodingDecisionError("invalid coding candidate confidence")
            drafts.append(
                CodingMemoryDraft(
                    task=task,
                    search_keys=list(keys),
                    solution=solution,
                    boundary_envs=self._text(item, "boundary_envs"),
                    boundary_scope=scope,
                    confidence=float(confidence),
                    workspace_id=workspace_id,
                    branch=branch,
                    session_id=session_id,
                    files=list(files),
                    source_message_ids=self._source_ids(
                        item.get("source_message_ids"), source_size
                    ),
                )
            )
        return drafts

    @staticmethod
    def _source_ids(value: Any, source_size: int | None) -> tuple[int, ...]:
        if (
            source_size is None
            or not isinstance(value, list)
            or any(
                type(index) is not int or not 0 <= index < source_size
                for index in value
            )
        ):
            return ()
        return tuple(dict.fromkeys(value))

    async def _candidates(
        self,
        messages: list[dict],
        *,
        tool_signals: list[dict[str, Any]] | None = None,
    ) -> list:
        # An object envelope, not a bare array: JSON mode (llm_json_mode, on by
        # default) only admits objects, and the parser drops anything else.
        payload: Any = (
            {"dialogue": messages, "tool_signals": tool_signals}
            if tool_signals
            else messages
        )
        try:
            with usage_stage("procedure_extract"):
                data = await self.llm.chat_json(
                    system=_EXTRACT_PROMPT,
                    user=json.dumps(payload, ensure_ascii=False),
                    temperature=0.1,
                )
        except LLMOutputTruncatedError:
            if len(messages) < 2 * _MIN_SPLIT_MESSAGES:
                raise CodingDecisionError(
                    "coding extraction output exceeds max_tokens even for "
                    f"{len(messages)} messages"
                ) from None
            # Cut before a user message so no request is parted from its answer.
            half = len(messages) // 2
            starts = [
                i for i, m in enumerate(messages) if i and m.get("role") == "user"
            ]
            mid = min(starts, key=lambda i: abs(i - half)) if starts else half
            return [
                *await self._candidates(messages[:mid], tool_signals=tool_signals),
                *await self._candidates(messages[mid:], tool_signals=tool_signals),
            ]
        items = data.get("candidates") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise CodingDecisionError(
                'coding extraction requires a {"candidates": [...]} object'
            )
        return items

    @staticmethod
    def _text(item: dict[str, Any], name: str, *, required: bool = False) -> str:
        text = item.get(name, "")
        if not isinstance(text, str) or (required and not text.strip()):
            raise CodingDecisionError(f"invalid coding candidate {name}")
        return text
