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

"""What an agent did while it worked on a job, as steps the dashboard shows live.

Steps are internal: they carry the agent's own words and the commands it ran, so only
people who may view the job's repository see them. Text is cut short and anything that
looks like a credential is removed before a step is kept.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from .agents import AgentEvent, AgentEventType
from .clock import utc_now
from .ids import new_id
from .secrets import redact_secrets

StepKind = Literal[
    "start",
    "message",
    "thinking",
    "tool",
    "result",
    "question",
    "error",
    "done",
    "output",
]
"""``output`` is the live output of a run on a test machine: ``text`` names it,
``detail`` holds its newest lines."""

FINAL_OUTPUT_LIMIT = 40_000
"""Characters kept of an agent's final message: a review's whole answer (every
finding, its summary and scores) runs to some 25,000; bounded so a job's saved steps
stay small. Only one job's own view carries it (``web/jobs.py:final_output``)."""

_INPUT_KEYS = (
    "command",
    "file_path",
    "path",
    "pattern",
    "query",
    "url",
    "description",
    "prompt",
)


class JobStep(BaseModel):
    """One thing an agent did. The dashboard words ``start`` and ``done`` itself."""

    kind: StepKind
    text: str = ""
    detail: str = ""
    output: str = ""
    """For ``done``: what the agent said when it finished, in its own words: what it
    concluded and why. Kept apart from ``text``, which holds the error."""
    runtime: str = ""
    task_kind: str = ""
    ok: bool | None = None
    """For ``done`` and ``result``: whether the run or the tool call succeeded."""
    at: datetime = Field(default_factory=utc_now)


def _clean(text: str, limit: int) -> str:
    text, _ = redact_secrets(text)
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _input_summary(data: dict[str, Any]) -> str:
    value = data.get("input")
    if isinstance(value, dict):
        for key in _INPUT_KEYS:
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key]
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        return value
    return ""


def steps_key(job_id: str) -> str:
    """Where the store keeps a job's steps once an attempt of it ended."""
    return f"job-steps:{job_id}"


JOB_WORKDIR_PREFIX = "job-workdir:"
"""Prefix for active jobs' kept checkout worktree records in the store."""

AGENT_SESSION_PREFIX = "agent-session:"
"""Prefix for unfinished runs' kept agent session records in the store."""

JOB_INSTRUCTIONS_PREFIX = "job-instructions:"
"""Prefix for steering instructions reviewers appended to active or paused jobs."""

RESUMABLE_PLAYBOOKS = frozenset({"review", "followup"})
"""Playbooks whose failed jobs keep their worktree, session, and steering state so a
reviewer can resume them (optionally switching agent or account) without starting over."""


class JobInstruction(BaseModel):
    """A steering instruction a reviewer appended to a running, queued, or paused job."""

    by: str
    text: str
    at: datetime = Field(default_factory=utc_now)
    delivered: bool = False
    """Whether this instruction was already delivered to a live or resumed session."""
    id: str = Field(default_factory=lambda: new_id("ins"))


def agent_session_key(job_id: str, kind: str) -> str:
    """Where the agent session of a job's unfinished run of ``kind`` is kept: its
    runtime, the CLI's session id, and the checkout it worked in, from the moment it
    has one until the run ends. One that is still there when the job runs again was
    cut off (a restart or a user pause)."""
    return f"{AGENT_SESSION_PREFIX}{job_id}:{kind}"


def job_instructions_key(job_id: str) -> str:
    """Where the store keeps steering instructions reviewers appended to ``job_id``."""
    return f"{JOB_INSTRUCTIONS_PREFIX}{job_id}"


def job_workdir_key(job_id: str) -> str:
    """Where an active job records the checkout worktree it holds, so a restart or
    retry reuses the same directory and disk cleanup does not remove it before the
    job ends."""
    return f"{JOB_WORKDIR_PREFIX}{job_id}"


def work_session_key(job_id: str) -> str:
    """Where a job that did agent work (a review, a follow-up, a change) keeps the
    session its agent finished in: runtime, account, session id, and the checkout it
    worked in, so the conversation about that work goes on in the same session."""
    return f"work-session:{job_id}"


def step_from_event(event: AgentEvent, runtime: str, task_kind: str) -> JobStep | None:
    """The step ``event`` adds to a job's progress, or ``None`` for events that add
    nothing a person would read (usage counters)."""
    base = {"runtime": runtime, "task_kind": task_kind}
    kind = event.type
    if kind == AgentEventType.STARTED:
        return JobStep(kind="start", **base)
    if kind in (AgentEventType.MESSAGE, AgentEventType.THINKING):
        text, _ = redact_secrets(event.text)
        step = "message" if kind == AgentEventType.MESSAGE else "thinking"
        return JobStep(kind=step, text=text, **base) if text.strip() else None
    if kind == AgentEventType.TOOL_CALL:
        return JobStep(
            kind="tool",
            text=_clean(event.text, 200),
            detail=_clean(_input_summary(event.data), 600),
            **base,
        )
    if kind == AgentEventType.TOOL_RESULT:
        failed = event.data.get("is_error") or (
            isinstance(event.data.get("exit_code"), int)
            and event.data["exit_code"] != 0
        )
        output = event.text or str(event.data.get("output") or "")
        return JobStep(kind="result", detail=_clean(output, 600), ok=not failed, **base)
    if kind == AgentEventType.PERMISSION_REQUEST:
        return JobStep(
            kind="question",
            text=_clean(event.text, 300),
            ok=event.data.get("allow"),
            detail="automatic" if event.data.get("automatic") else "",
            **base,
        )
    if kind == AgentEventType.ERROR:
        return JobStep(kind="error", text=_clean(event.text, 1000), **base)
    if kind == AgentEventType.FINAL:
        result = event.result
        ok = bool(result and result.ok)
        error = (result.error or "") if result else ""
        return JobStep(
            kind="done",
            ok=ok,
            text=_clean(error, 1000),
            output=_clean(event.text, FINAL_OUTPUT_LIMIT),
            **base,
        )
    return None
