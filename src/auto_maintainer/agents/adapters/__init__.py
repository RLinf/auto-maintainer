# Copyright 2026 The RLinf Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""One adapter per agent CLI, each an ``ExecRuntime`` subclass."""

from __future__ import annotations

import json
import re
from typing import Any

from ...domain.agents import AgentEvent, AgentEventType

_MAX_WAIT_TEXT_CHARS = 1200
_HEADING_RE = re.compile(r"(?m)^#{1,6}\s+\S")
_FENCED_JSON_RE = re.compile(r"```json\b", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"(?:(?<=[.!?])\s+|[;\n]+)")

_WAIT_RE = re.compile(
    r"\b("
    r"waiting\s+(?:for|on)\b|"
    r"awaiting\b|"
    r"standing\s+by\b|"
    r"still\s+running\b|"
    r"(?:i'?ll|will)\s+(?:wait|pause|hold|check\s+back|finalize|complete|report|summarize|update|write)\b"
    r".*\b(?:once|when|after|until|before|results?|finish(?:es)?|completes?|returns?|replies?|reports?\s+back)\b|"
    r"(?:once|when)\s+(?:it|they|both|all|the\s+\w+(?:\s+\w+){0,4})\s+"
    r"(?:completes?|finish(?:es)?|returns?|replies?|reports?\s+back)\b|"
    r"before\s+finaliz(?:ing|e)\b|"
    r"wait\s+(?:for|on)\s+(?:its|their|the|both)\s+"
    r"(?:reply|replies|response|responses|result|results|completion|output|outputs|reproduction|subagent|subagents|agent|agents|run|runs)\b"
    r")",
    re.IGNORECASE,
)
_BG_CUE_RE = re.compile(
    r"(?:(?<![\w-])agents?\b|"
    r"\b(?:subagent\w*|sub-agent\w*|background|reproduc\w*|workflow\w*|swarm|"
    r"conversation://|reply|replies|report\s+back|audit|"
    r"timer|scheduled?\s+check)\b)",
    re.IGNORECASE,
)
_CI_STATUS_RE = re.compile(
    r"(?:"
    r"\bgithub\s+actions\b|"
    r"\b(?:(?:simulator\s+)?ci|actions?\s+workflow|ci\s+workflow|"
    r"ci\s+checks?|status\s+checks?|build|pipeline)\s+"
    r"(?:is\s+|are\s+|has\s+|was\s+|were\s+)?"
    r"(?:failed|failing|errored|pending|queued|blocked|waiting|awaiting|still\s+running)\b|"
    r"\b(?:pr|pull\s+request)\s+(?:is\s+)?(?:waiting|awaiting|blocked)\b|"
    r"\b(?:failed|failing|errored|skipped|blocked)\s+(?:while\s+)?(?:waiting|awaiting)\b|"
    r"\b(?:wait(?:ing)?\s+(?:for|on)|awaiting)\s+(?:the\s+|a\s+)?"
    r"(?:`[^`]+`\s+|[\w.-]+\s+){0,2}"
    r"(?:label|labels|ci|ci\s+checks?|status\s+checks?|"
    r"approval|approvals|review|reviews|reviewer|reviewers|"
    r"maintainer|maintainers|author(?:'s)?|merge|runner|runners|build|pipeline)\b"
    r"(?!\s+(?:sub-?agent\w*|agents?|reproduc\w*|swarm|workers?|tasks?)\b)"
    r")",
    re.IGNORECASE,
)
_COMPLETED_CUE_RE = re.compile(
    r"\b(?:completed|finished|passed|succeeded|done|verified|returned|replied|"
    r"reported\s+back|concluded|resolved)\b",
    re.IGNORECASE,
)
_SELF_WAIT_RE = re.compile(
    r"\b("
    r"standing\s+by\b|"
    r"still\s+running\b|"
    r"(?:i'?ll|i\s+will|i\s+am|i'm)\s+(?:wait|waiting|pause|hold|check\s+back|stand\s+by)\b|"
    r"(?:waiting|wait)\s+(?:for|on)\s+(?:it|them|both|all|its|their)\b|"
    r"(?:once|when)\s+(?:it|they|both|all)\s+"
    r"(?:completes?|finish(?:es)?|returns?|replies?|reports?\s+back)\b"
    r")",
    re.IGNORECASE,
)


def waiting_on_background(text: str, *, allow_empty: bool = True) -> bool:
    """Whether ``text`` looks like an agent yielding its turn while a background
    subagent, timer, or workflow finishes."""
    stripped = text.strip()
    if not stripped:
        return allow_empty
    if (
        len(stripped) > _MAX_WAIT_TEXT_CHARS
        or len(_HEADING_RE.findall(stripped)) >= 2
        or loads_object(stripped) is not None
        or _FENCED_JSON_RE.search(stripped) is not None
    ):
        return False
    tail = stripped.rsplit("\n\n", 1)[-1][-600:]
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(tail) if c.strip()]
    active_bg_seen = False
    self_wait_seen = False
    for clause in clauses:
        if _CI_STATUS_RE.search(clause):
            continue
        has_wait = bool(_WAIT_RE.search(clause))
        has_bg = bool(_BG_CUE_RE.search(clause))
        if has_wait and has_bg:
            return True
        if has_bg and not _COMPLETED_CUE_RE.search(clause):
            active_bg_seen = True
        if has_wait and _SELF_WAIT_RE.search(clause):
            self_wait_seen = True
    return active_bg_seen and self_wait_seen


def loads_object(line: str) -> dict[str, Any] | None:
    """Parse one output line as a JSON object, or return ``None``."""
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def partial(**data: Any) -> AgentEvent:
    """A partial update to the run's result (see ``agents.exec``)."""
    return AgentEvent(
        type=AgentEventType.FINAL, data={k: v for k, v in data.items() if v is not None}
    )


def short(value: Any, limit: int = 2000) -> str:
    """A string form of ``value`` cut to ``limit`` characters."""
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, default=str)
    )
    return text if len(text) <= limit else text[:limit] + "…"
