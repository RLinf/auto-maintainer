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

"""Agent tasks, the events a runtime streams, and results (design 5.7)."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .ids import new_id

QUICK_TIMEOUT_SECONDS = 300
"""The longest a ``quick`` task may run."""

REPO_SKILL_FOLDERS = (
    ".agents/skills",
    ".claude/skills",
    ".codex/skills",
    ".gemini/skills",
    ".opencode/skills",
)
"""Where a repository keeps skills for coding agents, relative to its root."""


class SkillInfo(BaseModel):
    """A skill a review can follow: the repository's own (``path`` to its
    ``SKILL.md``) or the service's (``path`` empty)."""

    name: str
    path: str = ""
    description: str = ""

    @property
    def reviews(self) -> bool:
        """Whether its name or folder says it reviews, which makes it the repository's
        review skill under ``review.skill: builtin:<name>``."""
        return "review" in self.name.lower() or "review" in self.path.lower()


def parse_skill(text: str, folder: str, path: str = "") -> SkillInfo:
    """A ``SKILL.md``'s name and description from its front matter, else its folder."""
    meta: dict[str, str] = {}
    if text.startswith("---"):
        for key, value in re.findall(
            r"^(name|description):\s*(.+)$", text[:2000], re.M
        ):
            meta.setdefault(key, value.strip().strip("\"'"))
    return SkillInfo(
        name=meta.get("name") or folder,
        path=path,
        description=meta.get("description", ""),
    )


class TaskKind(StrEnum):
    TRIAGE = "triage"
    REVIEW = "review"
    VERIFY = "verify"
    FOLLOWUP = "followup"
    EVALUATE = "evaluate"
    CALIBRATE = "calibrate"
    CI_DIAGNOSE = "ci_diagnose"
    CI_ROOT_CAUSE = "ci_root_cause"
    HYGIENE = "hygiene"
    ONBOARD = "onboard"
    CHAT = "chat"
    LEARN = "learn"
    SELF_IMPROVE = "self_improve"
    FIX = "fix"
    REPRODUCE = "reproduce"
    PROBE = "probe"
    GOVERNANCE = "governance"
    TRANSLATE = "translate"
    """A review translated into the dashboard's language, for reading only."""
    COMMENT_CHECK = "comment_check"
    """Whether a PR's open review comments are addressed by its code now."""
    FORM = "form"
    """A finished review's or follow-up's report put into the fields the service
    posts, by the agent that wrote it, continuing its session."""
    ISSUE_EVALUATE = "issue_evaluate"
    """Classify and score an issue's priority."""
    ISSUE_DIAGNOSE = "issue_diagnose"
    """Verify an issue against the codebase and draft a reply."""
    ISSUE_COMMENT_TRIAGE = "issue_comment_triage"
    """Classify whether unhandled tracking-issue comments need a reply."""
    CLASSIFY = "classify"
    """Classify pull requests into repository categories and concrete task topics."""
    MAINLINE_PLAN = "mainline_plan"
    """Synthesize and reconcile repository task mainlines from Feishu docs or notes."""


class Capabilities(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_flag: bool = False
    """The CLI enforces a JSON schema on the final answer."""
    read_only_mode: bool = False
    sessions: bool = False
    acp: bool = False
    streaming: bool = False
    skill_dirs: bool = False
    """The CLI can be pointed at extra skill or instruction directories."""
    bypass: bool = False
    """The CLI has a mode that skips every permission prompt and sandbox."""
    questions: bool = False
    """The CLI can hand its permission prompts and questions to the service while it
    runs, so a reviewer can answer them on the dashboard."""


PermissionMode = Literal["restricted", "auto", "bypass"]
"""How an agent run handles actions that need permission (design 5.7).

``auto`` (the default) runs the CLI in its own auto mode and sends whatever it would
ask a person to the dashboard, where a reviewer answers. ``restricted`` denies those
requests without asking anyone. ``bypass`` skips every permission check and sandbox,
and only runs when the route, the operator, and the input's trust all allow it."""


class AgentTask(BaseModel):
    """A request for judgment."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    kind: TaskKind
    prompt: str
    workdir: Path
    mode: Literal["read_only", "workspace_write"] = "read_only"
    permissions: PermissionMode = "auto"
    """The router sets this for every attempt from the route and the runtime."""
    question_timeout_seconds: int = 1800
    """How long a question waits for a reviewer before it counts as denied."""
    untrusted_input: bool = True
    """Whether the prompt carries text from people outside the repository's team."""
    output_schema: dict[str, Any] | None = None
    """JSON schema of the structured result, from the playbook's Pydantic model."""
    skill_dirs: list[Path] = Field(default_factory=list)
    extra_dirs: list[Path] = Field(default_factory=list)
    reference_dirs: list[Path] = Field(default_factory=list)
    """Folders the agent may read but never change, such as the service's own code
    beside a conversation's checkout; a container mounts them read-only."""
    resume_session: str | None = None
    service_account: bool = False
    """Run on the service's account even where the requester turned their own on for
    this agent: their default names the service's (``PersonalDefault``). The router
    sets it per attempt."""
    fresh_prompt: str | None = None
    """For a task that resumes ``resume_session``: what the same agent runs afresh
    when its CLI cannot take that session up (another checkout or account, a session
    it no longer has), before the route's other agents. It carries all a fresh run
    needs."""
    model: str | None = None
    effort: str | None = None
    budget: Literal["normal", "quick"] = "normal"
    """``quick`` caps the run whatever its route and agent say: low effort and
    ``QUICK_TIMEOUT_SECONDS``, for checks that must cost far less than a review."""
    timeout_seconds: int = 1800
    min_timeout_seconds: int | None = None
    """The least time the task needs, over its route's timeout: the time left in the
    test machine session the agent works in, and some to report."""
    env: dict[str, str] = Field(default_factory=dict)
    """Extra environment for the subprocess, on top of the sandbox allowlist."""
    use_uv_cache: bool = False
    """Mount the shared ``uv`` package cache in the agent's container. Set only for
    trusted tasks on ``code_repo`` (``self_improve`` and self-PR conflict resolution),
    never for watched repositories."""
    repo: str | None = None
    pr: int | None = None
    """The PR the task is about, shown to reviewers next to the agent's questions."""
    job_id: str | None = None
    requested_by: str | None = None
    """The maintainer who asked for this work; the agent's questions go to them first,
    and the agents they run on their own accounts go first in its route."""
    agent_chosen: bool = False
    """The route's agent was chosen for this task (the requester picked it), so the
    router keeps the route's order instead of putting the requester's own agents
    first."""
    activity: str | None = None
    """What the person was doing, where the task kind alone does not say: a
    review's discussion (``review_talk``) runs as a ``review`` task, the People
    conversation (``people_talk``) as ``governance``. Usage counts it apart."""
    records_token: str | None = None
    """For a conversation with a person: the token of the service's records door
    (``web/records.py``) for that person. The run gets the ``am-read`` command and the
    door's socket (``env`` names it as ``AM_RECORDS_SOCKET``), and reads the dashboard
    as that person, read-only."""
    lab_session: str | None = None
    """The token of a reproduction session on a test machine: the run gets the
    ``lab`` command and the lab socket (``env`` names it as ``AM_LAB_SOCKET``), and
    nothing else does (design 5.10)."""
    messages: bool = False
    """Reviewers may talk to the agent while it runs (``AgentRunner.tell`` with
    ``job_id``): set for the agent writing a review or a follow-up."""
    id: str = Field(default_factory=lambda: new_id("run"))


class QuestionKind(StrEnum):
    PERMISSION = "permission"
    """The agent wants to run a command, edit files, or use a tool."""
    INPUT = "input"
    """The agent asks one or more questions and waits for answers."""


class QuestionState(StrEnum):
    PENDING = "pending"
    ANSWERED = "answered"
    EXPIRED = "expired"
    """No reviewer answered in time; the request was denied."""
    CANCELLED = "cancelled"
    """The run ended before anyone answered."""


class QuestionOption(BaseModel):
    """One answer a reviewer can pick for a permission request."""

    id: str
    label: str
    kind: Literal["allow", "allow_session", "deny", "cancel"]


class InputQuestion(BaseModel):
    """One question in an input request."""

    id: str
    question: str
    header: str = ""
    options: list[str] = Field(default_factory=list)
    free_text: bool = True


class AgentAnswer(BaseModel):
    """How a reviewer, or the service on its own, answered a question."""

    allow: bool
    option_id: str | None = None
    answers: dict[str, list[str]] = Field(default_factory=dict)
    """For input questions: answers keyed by question id."""
    message: str = ""
    """Sent back to the agent, for example the reason for a denial."""
    by: str = ""
    """The reviewer's login, or ``service`` for automatic answers."""
    automatic: bool = False
    at: datetime | None = None


class AgentQuestion(BaseModel):
    """Something an agent asked while it ran, waiting for a reviewer."""

    id: str = Field(default_factory=lambda: new_id("q"))
    kind: QuestionKind
    title: str
    detail: str = ""
    """What exactly the agent wants: the command, the files, or the tool input."""
    tool: str = ""
    paths: list[str] = Field(default_factory=list)
    options: list[QuestionOption] = Field(default_factory=list)
    inputs: list[InputQuestion] = Field(default_factory=list)
    runtime: str = ""
    run_id: str = ""
    task_kind: str = ""
    repo: str | None = None
    pr: int | None = None
    job_id: str | None = None
    asked_for: str | None = None
    """The maintainer who requested the work, whom the question is for; anyone who may
    answer for the repository still can."""
    untrusted_input: bool = True
    state: QuestionState = QuestionState.PENDING
    created_at: datetime | None = None
    expires_at: datetime | None = None
    answer: AgentAnswer | None = None
    waiter: str = ""
    """``host:pid`` of the process whose agent waits for the answer."""


def denial(message: str, by: str = "service") -> AgentAnswer:
    """An automatic refusal with the reason the agent is told."""
    return AgentAnswer(allow=False, message=message, by=by, automatic=True)


class AgentEventType(StrEnum):
    STARTED = "started"
    """Reported by the router when an attempt begins; adapters never emit it."""
    MESSAGE = "message"
    THINKING = "thinking"
    """The agent's reasoning as the CLI reports it, for people watching; never parsed."""
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    USAGE = "usage"
    PERMISSION_REQUEST = "permission_request"
    ERROR = "error"
    SESSION = "session"
    """The CLI's own session id (``data["session"]``), as soon as the run has one:
    a job the service restarted resumes its agent from it."""
    FINAL = "final"


class Usage(BaseModel):
    input_tokens: int = 0
    """Every token the model read, including ``cached_input_tokens``."""
    cached_input_tokens: int = 0
    """The part of ``input_tokens`` read from the provider's prompt cache, which
    costs a fraction of the rest."""
    output_tokens: int = 0
    """Every token the model wrote, including its reasoning."""
    cost_usd: float | None = None


class AgentResult(BaseModel):
    runtime: str
    ok: bool
    text: str = ""
    """The final message."""
    structured: dict[str, Any] | None = None
    session: str | None = None
    usage: Usage = Field(default_factory=Usage)
    account: str | None = None
    """The person whose own agent account ran it; ``None`` for the service's."""
    service_account: str | None = None
    """Which service account pool slot ran it (e.g. ``default`` or ``backup-1``);
    ``None`` for runs on a person's own account or when unspecified."""
    error: str | None = None
    error_kind: (
        Literal[
            "auth",
            "quota",
            "crash",
            "transient",
            "timeout",
            "invalid_output",
            "limit",
            "other",
        ]
        | None
    ) = None
    """``limit``: the person who asked reached a token limit of theirs on the
    service's agents (``TokenLimits``); the job ends instead of waiting."""
    retry_after_seconds: float | None = None
    """Cooldown duration parsed from a quota/rate-limit error message, when reported."""
    transcript_path: str | None = None
    duration_seconds: float = 0.0


class AgentEvent(BaseModel):
    type: AgentEventType
    text: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    result: AgentResult | None = None
    """Set on the ``final`` event only."""


class ModelChoice(BaseModel):
    id: str
    name: str = ""


class AgentChoices(BaseModel):
    """What an agent CLI offers: its models and reasoning levels, and what it uses
    when the service names none. ``cli`` means the CLI reported them itself (ACP's
    session options); ``known`` means the adapter lists what that CLI accepts."""

    models: list[ModelChoice] = Field(default_factory=list)
    """Empty when the CLI cannot list them; any model name it accepts still works."""
    default_model: str | None = None
    efforts: list[str] = Field(default_factory=list)
    default_effort: str | None = None
    source: Literal["cli", "known"] = "known"


class QuotaBucket(BaseModel):
    """One limit of an agent CLI's account, as the CLI's own ``/usage`` reports it."""

    group: str = ""
    """What shares the limit, such as a family of models."""
    name: str
    """The limit, such as a weekly or a five-hour one."""
    remaining: float | None = None
    """The fraction left, from 0 to 1; ``None`` when the CLI does not say."""
    resets_at: datetime | None = None
    resets: str = ""
    """When it resets, in the CLI's own words, when it gives no exact time."""


class InstalledAgent(BaseModel):
    """An agent CLI the service installed on its host."""

    name: str
    version: str = ""
    path: str
    source: str
    """Where it came from, such as ``npm @openai/codex``."""


class AgentLogin(BaseModel):
    """A sign-in to an agent CLI in progress, run on the host for one account: the
    service's own (``account`` is ``None``) or a person's (their login)."""

    id: str = Field(default_factory=lambda: new_id("login"))
    agent: str
    account: str | None = None
    by: str
    state: Literal["starting", "waiting", "done", "failed", "cancelled"] = "starting"
    url: str = ""
    """The page the person opens to sign in."""
    code: str = ""
    """A one-time code the CLI shows for the person to enter on that page."""
    needs_code: bool = False
    """The CLI waits for the code the sign-in page shows, pasted back."""
    message: str = ""
    started_at: datetime


class PersonalDefault(BaseModel):
    """The agent the work a person asks for tries first when they pick none, on their
    own account (``own``) or on the service's: chosen among both, it replaces "every
    agent I run on my own accounts first"."""

    agent: str
    own: bool = False


class PersonalAgent(BaseModel):
    """How one person runs one agent for the work they ask for."""

    agent: str
    use_own: bool = False
    """Run what this person asks on their own account: their CLI sign-in, or one of
    their own model APIs when ``provider`` names it. Only on hosts that run agents in
    containers."""
    provider: str | None = None
    """The id of the person's own model API (a ``Provider`` of theirs) to run on
    instead of the CLI's sign-in."""
    model: str | None = None
    """The model for this person's requests on this agent: a model of their API
    (its first when unset), a model name for their CLI sign-in, or an override on
    the service's account."""
    effort: str | None = None
    """The reasoning level for this person's requests on this agent; the task's own
    when unset."""
    options: dict[str, Any] = Field(default_factory=dict)
    """The CLI's settings for this person's runs on their own account
    (``domain/agent_options.py``), over the service's; an option they leave out takes
    the service's, else the CLI's default."""


class AgentInstall(BaseModel):
    """An install of an agent CLI that the owner of the service asked for."""

    name: str
    by: str
    state: Literal["running", "done", "failed"] = "running"
    source: str = ""
    started_at: datetime
    finished_at: datetime | None = None
    version: str = ""
    error: str = ""
    lines: list[str] = Field(default_factory=list)
    """The installer's last lines of output, for watching it."""


class AgentQuota(BaseModel):
    """What an agent CLI says is left of its account's limits."""

    runtime: str
    read_at: datetime
    buckets: list[QuotaBucket] = Field(default_factory=list)
    note: str = ""
    """Why nothing was read, or what the CLI adds about its limits."""


def _bucket_matches_model(bucket: QuotaBucket, model: str) -> bool:
    """Whether ``bucket``'s group or name refers to ``model``'s model family."""
    target = model.lower()
    haystack = f"{bucket.group} {bucket.name}".lower()
    if target in haystack:
        return True
    for family in (
        "claude",
        "gemini",
        "gpt",
        "codex",
        "opus",
        "sonnet",
        "haiku",
        "o3",
        "o4",
    ):
        if family in target and family in haystack:
            return True
    tokens = [t for t in re.split(r"[^a-z0-9]+", target) if len(t) >= 3]
    return bool(tokens) and any(t in haystack for t in tokens)


def quota_below_reserve(
    quota: AgentQuota | None,
    min_remaining: float,
    now: datetime,
    model: str | None = None,
) -> str | None:
    """Reason ``quota`` is at or below ``min_remaining`` (e.g. 0.05 for 5% reserve),
    or ``None`` when the account still has headroom or its limits are unknown.

    Buckets whose ``resets_at`` has already passed are ignored so a stale reading
    never keeps a reset account locked out.
    """
    if quota is None or not quota.buckets:
        return None
    active = [
        b
        for b in quota.buckets
        if b.remaining is not None and (b.resets_at is None or b.resets_at > now)
    ]
    if not active:
        return None
    threshold = max(0.0, min_remaining) + 1e-9

    def _reason(bucket: QuotaBucket) -> str:
        assert bucket.remaining is not None
        pct = round(bucket.remaining * 100)
        reserve_pct = round(max(0.0, min_remaining) * 100)
        label = f"{bucket.group} {bucket.name}".strip() or "quota"
        reset = (
            f", resets at {bucket.resets_at.isoformat()}"
            if bucket.resets_at is not None
            else (f", resets {bucket.resets}" if bucket.resets else "")
        )
        return f"{label} at {pct}% (<= {reserve_pct}% reserve{reset})"

    global_buckets = [b for b in active if not b.group.strip()]
    grouped = [b for b in active if b.group.strip()]
    for b in global_buckets:
        if b.remaining is not None and b.remaining <= threshold:
            return _reason(b)
    if not grouped:
        return None
    if model:
        matched = [b for b in grouped if _bucket_matches_model(b, model)]
        if matched:
            for b in matched:
                if b.remaining is not None and b.remaining <= threshold:
                    return _reason(b)
            return None
    # Group by bucket.group: skip when every model group is at/below reserve
    # (or when there is only one group and it is at/below reserve).
    by_group: dict[str, list[QuotaBucket]] = {}
    for b in grouped:
        by_group.setdefault(b.group.strip().lower(), []).append(b)
    exhausted_buckets: list[QuotaBucket] = []
    for buckets in by_group.values():
        low = [
            b for b in buckets if b.remaining is not None and b.remaining <= threshold
        ]
        if not low:
            return None
        exhausted_buckets.append(min(low, key=lambda b: b.remaining or 0.0))
    if exhausted_buckets:
        return _reason(min(exhausted_buckets, key=lambda b: b.remaining or 0.0))
    return None


class RuntimeHealth(BaseModel):
    name: str
    available: bool
    version: str | None = None
    authenticated: bool | None = None
    structured_output: bool | None = None
    latency_seconds: float | None = None
    detail: str = ""
    choices: AgentChoices | None = None
    """Its models and reasoning levels, when it is installed."""
