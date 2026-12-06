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

"""Claude Code (``claude``), checked against version 2.1.318.

Print mode with ``--output-format stream-json --verbose`` emits one JSON object per
line: ``system`` events (``init`` carries the session), ``assistant`` and ``user``
messages, and a closing ``result`` event with ``result``, ``structured_output``
(when ``--json-schema`` was given), ``session_id``, ``usage``, ``total_cost_usd``,
and ``is_error``.

The run is a conversation (``--input-format stream-json``): the service sends an
``initialize`` control request and the prompt as a user message, and keeps standard
input open. In ``auto`` mode (``--permission-mode auto``) Claude Code's classifier
approves safe actions on its own; with ``--permission-prompt-tool stdio`` everything
it would ask a person arrives as a ``control_request`` of subtype ``can_use_tool``
(tool name, input, description, blocked path), which a reviewer answers on the
dashboard with ``allow`` or ``deny``. Standard input closes after the ``result``.

``restricted`` runs keep ``--permission-prompts none``: read-only tasks use
``--permission-mode dontAsk``, writing tasks ``acceptEdits``, each with an
``--allowedTools`` list, and anything else is denied without a prompt. Read-only
tasks get a ``--tools`` set without edit tools in every mode. ``--setting-sources``
is empty by default, so neither a target repository's ``.claude/settings.json`` nor
the host user's settings (whose allow rules would skip the prompts) apply, and
``--strict-mcp-config`` keeps a repository's ``.mcp.json`` servers from starting.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ...domain.agents import (
    AgentAnswer,
    AgentChoices,
    AgentEvent,
    AgentEventType,
    AgentQuestion,
    AgentQuota,
    AgentTask,
    Capabilities,
    ModelChoice,
    QuestionKind,
    QuestionOption,
    QuotaBucket,
)
from ..exec import (
    QUOTA_READ_SECONDS,
    Ask,
    Conversation,
    ExecRuntime,
    Invocation,
    RunFiles,
    Step,
)
from . import loads_object, partial, short, waiting_on_background

READ_ONLY_TOOLS = ("Read", "Grep", "Glob", "Bash")
READ_ONLY_ALLOWED = (
    "Read",
    "Grep",
    "Glob",
    "Bash(git diff:*)",
    "Bash(git log:*)",
    "Bash(git show:*)",
    "Bash(git status:*)",
    "Bash(git blame:*)",
    "Bash(git grep:*)",
    "Bash(git ls-files:*)",
    "Bash(ls:*)",
)
WRITE_ALLOWED = (
    "Read",
    "Grep",
    "Glob",
    "Edit",
    "Write",
    "Bash(git:*)",
    "Bash(uv run:*)",
    "Bash(uv sync:*)",
    "Bash(pytest:*)",
    "Bash(ruff:*)",
    "Bash(ls:*)",
)


_PROVIDER_MODEL_VARS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)


class ClaudeCodeRuntime(ExecRuntime):
    """Claude Code in print mode.

    Args:
        setting_sources: Value for ``--setting-sources``; empty by default so neither
            target repositories nor the host user's settings change permissions.
        read_only_allowed: ``--allowedTools`` entries for read-only tasks.
        write_allowed: ``--allowedTools`` entries for ``workspace_write`` tasks.
        **kwargs: Passed to ``ExecRuntime``.
    """

    known_choices = AgentChoices(
        models=[
            ModelChoice(id="opus", name="Opus (latest)"),
            ModelChoice(id="sonnet", name="Sonnet (latest)"),
            ModelChoice(id="haiku", name="Haiku (latest)"),
        ],
        efforts=["low", "medium", "high", "xhigh", "max"],
    )

    home_paths = (".claude", ".claude.json")
    session_paths = (
        ".claude/projects/*/*.jsonl",
        ".claude/todos/*",
        ".claude/shell-snapshots/*",
        ".claude/file-history/*",
        ".claude/debug/*",
    )
    login_args = ("auth", "login")
    login_marker = ".claude/.credentials.json"
    """Claude Code's sign-in (checked against 2.1.319): without a browser it prints
    a page whose result is a code, and reads that code from standard input."""

    async def signed_in(self, home: Path | None = None) -> bool | None:
        """``claude auth status``: JSON with ``loggedIn``."""
        out = await self.cli_output("auth", "status", home=home, check=False)
        try:
            return bool(json.loads(out or "")["loggedIn"])
        except (ValueError, KeyError, TypeError):
            return None

    default_name = "claude-code"
    default_binary = "claude"
    default_env_allow = (
        "ANTHROPIC_*",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_*",
        "AWS_*",
        "GOOGLE_*",
        "VERTEX_*",
    )

    def __init__(
        self,
        name: str | None = None,
        *,
        setting_sources: str = "",
        read_only_allowed: Iterable[str] = READ_ONLY_ALLOWED,
        write_allowed: Iterable[str] = WRITE_ALLOWED,
        **kwargs: Any,
    ) -> None:
        super().__init__(name, **kwargs)
        self.setting_sources = setting_sources
        self.read_only_allowed = list(read_only_allowed)
        self.write_allowed = list(write_allowed)

    def capabilities(self) -> Capabilities:
        return Capabilities(
            schema_flag=True,
            read_only_mode=True,
            sessions=True,
            acp=False,
            streaming=True,
            skill_dirs=True,
            bypass=True,
            questions=True,
        )

    def bypass_env(self) -> dict[str, str]:
        """Claude Code refuses ``--dangerously-skip-permissions`` as root unless told it
        runs in a sandbox; operators accept that by setting ``allow_bypass``."""
        return {"IS_SANDBOX": "1"} if os.geteuid() == 0 else {}

    def provider_env(self) -> dict[str, str | None]:
        """Point Claude Code at an Anthropic-compatible endpoint.

        The key goes in ``ANTHROPIC_AUTH_TOKEN`` (sent as a bearer token); an inherited
        ``ANTHROPIC_API_KEY`` would take precedence over it, so it is removed. Every
        auxiliary and subagent model variable is pinned to the configured model and
        non-essential traffic is disabled, since custom endpoints reject built-in
        Anthropic model IDs. A known output limit of the model caps
        ``CLAUDE_CODE_MAX_OUTPUT_TOKENS``, so Claude Code never asks it for more than
        it writes.
        """
        p = self.provider
        if p is None:
            return {}
        env: dict[str, str | None] = {
            "ANTHROPIC_BASE_URL": p.base_url,
            "ANTHROPIC_AUTH_TOKEN": p.api_key or None,
            "ANTHROPIC_API_KEY": None,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        if self.model:
            for name in _PROVIDER_MODEL_VARS:
                env[name] = self.model
        spec = p.spec(self.model or (p.models[0] if p.models else None))
        if spec is not None and spec.max_output:
            env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(spec.max_output)
        return env

    def option_env(self) -> dict[str, str]:
        """The options Claude Code reads from its environment (``agent_options``)."""
        o, env = self.options, {}
        if o.get("web_fetch") is False:
            env["CLAUDE_CODE_DISABLE_WEB_FETCH"] = "1"
        if o.get("nonessential_traffic") is False:
            env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        for key, name in (
            ("bash_timeout_seconds", "BASH_DEFAULT_TIMEOUT_MS"),
            ("bash_max_timeout_seconds", "BASH_MAX_TIMEOUT_MS"),
        ):
            if o.get(key) is not None:
                env[name] = str(int(float(o[key]) * 1000))
        return env

    def cli_settings(self) -> dict[str, Any]:
        """The options passed as ``--settings`` for this run alone: only those set, so
        the CLI's own defaults stand for the rest (runs load no settings file)."""
        o, settings = self.options, {}
        sandbox: dict[str, Any] = {}
        for key, name in (
            ("sandbox", "enabled"),
            ("sandbox_auto_allow", "autoAllowBashIfSandboxed"),
            ("sandbox_weaker_nested", "enableWeakerNestedSandbox"),
        ):
            if isinstance(o.get(key), bool):
                sandbox[name] = o[key]
        if o.get("sandbox_allowed_domains"):
            sandbox["network"] = {"allowedDomains": list(o["sandbox_allowed_domains"])}
        if sandbox:
            settings["sandbox"] = sandbox
        if isinstance(o.get("thinking"), bool):
            settings["alwaysThinkingEnabled"] = o["thinking"]
        if isinstance(o.get("auto_compact"), bool):
            settings["autoCompactEnabled"] = o["auto_compact"]
        if o.get("attribution") is False:
            settings["attribution"] = {"commit": "", "pr": ""}
        return settings

    def task_env(self, task: AgentTask) -> dict[str, str]:
        """The options read from the environment, and on a custom provider the
        auxiliary and subagent model variables pinned to the task's model."""
        p = self.provider
        if p is None:
            return self.option_env()
        env: dict[str, str] = {
            **self.option_env(),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        model = task.model or self.model
        if model:
            for name in _PROVIDER_MODEL_VARS:
                env[name] = model
        spec = p.spec(model or (p.models[0] if p.models else None))
        if spec is not None and spec.max_output:
            env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(spec.max_output)
        return env

    def build_invocation(
        self, task: AgentTask, files: RunFiles, binary: str
    ) -> Invocation:
        argv = [
            binary,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if task.permissions == "bypass":
            argv += ["--dangerously-skip-permissions", "--permission-prompts", "none"]
        elif task.permissions == "auto":
            argv += ["--permission-mode", "auto", "--permission-prompt-tool", "stdio"]
        else:
            argv += [
                "--permission-prompts",
                "none",
                "--permission-mode",
                "dontAsk" if task.mode == "read_only" else "acceptEdits",
            ]
        if task.permissions != "bypass":
            if task.mode == "read_only":
                argv += ["--tools", ",".join(READ_ONLY_TOOLS)]
                argv += ["--allowedTools", *self.read_only_allowed]
            else:
                argv += ["--allowedTools", *self.write_allowed]
        argv += ["--setting-sources", self.setting_sources]
        settings = self.cli_settings()
        if settings:
            argv += ["--settings", json.dumps(settings, separators=(",", ":"))]
        argv.append("--strict-mcp-config")
        if task.output_schema is not None:
            argv += [
                "--json-schema",
                json.dumps(task.output_schema, separators=(",", ":")),
            ]
        dirs = [
            str(d) for d in [*task.skill_dirs, *task.extra_dirs, *task.reference_dirs]
        ]
        if dirs:
            argv += ["--add-dir", *dirs]
        if task.resume_session:
            argv += ["--resume", task.resume_session]
        model = task.model or self.model
        if model:
            argv += ["--model", model]
        if task.effort:
            argv += ["--effort", task.effort]
        if self.options.get("fallback_model"):
            argv += ["--fallback-model", str(self.options["fallback_model"])]
        argv += self.extra_args
        return Invocation(argv=argv)

    def conversation(self, task: AgentTask, files: RunFiles) -> Conversation:
        return ClaudeConversation(self, task)

    def parse_line(self, line: str) -> list[AgentEvent]:
        data = loads_object(line)
        if data is None:
            return super().parse_line(line)
        kind = data.get("type")
        if kind == "system":
            subtype = data.get("subtype")
            if subtype == "init":
                return [partial(session=data.get("session_id"))]
            if subtype == "model_refusal_fallback":
                # The model's safeguards stopped the request and Claude Code went on
                # with another model; when that one fails too (an account's model
                # API that does not offer it answers 403), the run fails for the
                # refusal, not for its sign-in, so no breaker opens on the account.
                original = data.get("originalModel") or "the model"
                fallback = data.get("fallbackModel") or "another model"
                why = data.get("apiRefusalCategory")
                return [
                    partial(
                        refusal=f"{original}'s safeguards stopped this request"
                        + (f" ({why})" if why else "")
                        + f", so Claude Code went on with {fallback}.",
                        error_kind="other",
                    )
                ]
            content = str(data.get("content") or "")
            if subtype == "informational" and "safeguards" in content:
                return [partial(refusal=content.split(" · ")[0] + ".")]
            return []
        if kind == "assistant":
            events: list[AgentEvent] = []
            for block in (data.get("message") or {}).get("content") or []:
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    events.append(
                        AgentEvent(type=AgentEventType.MESSAGE, text=block["text"])
                    )
                elif btype == "thinking" and block.get("thinking"):
                    events.append(
                        AgentEvent(
                            type=AgentEventType.THINKING, text=str(block["thinking"])
                        )
                    )
                elif btype == "tool_use":
                    events.append(
                        AgentEvent(
                            type=AgentEventType.TOOL_CALL,
                            text=str(block.get("name", "")),
                            data={
                                "id": block.get("id"),
                                "name": block.get("name"),
                                "input": block.get("input"),
                            },
                        )
                    )
            return events
        if kind == "user":
            events = []
            content = (data.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result":
                    events.append(
                        AgentEvent(
                            type=AgentEventType.TOOL_RESULT,
                            text=short(block.get("content", ""), 500),
                            data={
                                "tool_use_id": block.get("tool_use_id"),
                                "is_error": bool(block.get("is_error")),
                            },
                        )
                    )
            return events
        if kind == "result":
            usage = data.get("usage") or {}
            is_error = bool(data.get("is_error")) or data.get("subtype") != "success"
            error = None
            if is_error:
                error = str(
                    data.get("result")
                    or data.get("subtype")
                    or "claude reported an error"
                )
                if data.get("api_error_status"):
                    error = f"{error} (API status {data['api_error_status']})"
            return [
                partial(
                    text=data.get("result")
                    if isinstance(data.get("result"), str)
                    else None,
                    structured=data.get("structured_output")
                    if isinstance(data.get("structured_output"), dict)
                    else None,
                    session=data.get("session_id"),
                    usage={
                        "input_tokens": int(usage.get("input_tokens") or 0)
                        + int(usage.get("cache_creation_input_tokens") or 0)
                        + int(usage.get("cache_read_input_tokens") or 0),
                        "cached_input_tokens": int(
                            usage.get("cache_read_input_tokens") or 0
                        ),
                        "output_tokens": int(usage.get("output_tokens") or 0),
                        "cost_usd": data.get("total_cost_usd"),
                    },
                    is_error=is_error or None,
                    error=error,
                )
            ]
        return []

    async def quota(self) -> AgentQuota | None:
        """``claude -p /usage --output-format json`` (checked against 2.1.319): the
        slash command runs no turn and spends no tokens; its ``result`` is text."""
        out = await self.cli_output(
            "-p", "/usage", "--output-format", "json", timeout=QUOTA_READ_SECONDS
        )
        now = datetime.now(UTC)
        try:
            text = str(json.loads(out)["result"]) if out else ""
        except (ValueError, KeyError, TypeError):
            text = ""
        if not text:
            return AgentQuota(
                runtime=self.name, read_at=now, note="claude /usage failed"
            )
        return claude_quota(self.name, text, now)


_LIMIT_LINE = re.compile(
    r"^\s*(?P<name>[^:\n]+):\s*(?P<used>\d+(?:\.\d+)?)%\s*used(?:\s*·\s*resets\s*(?P<resets>.+))?$",
    re.MULTILINE,
)


def claude_quota(name: str, text: str, now: datetime) -> AgentQuota:
    """The limits in Claude Code's ``/usage`` text: lines such as ``Current week (all
    models): 39% used · resets Nov 13, 8am (Asia/Shanghai)``. Its reset times are
    local and without a year, so they stay in its words."""
    buckets = [
        QuotaBucket(
            name=m["name"].strip(),
            remaining=max(0.0, 1 - float(m["used"]) / 100),
            resets=(m["resets"] or "").strip(),
        )
        for m in _LIMIT_LINE.finditer(text)
    ]
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return AgentQuota(
        runtime=name,
        read_at=now,
        buckets=buckets,
        note=first if buckets else "claude reported no limits",
    )


MAX_CONTINUATIONS = 3
"""Silent wakeup timeouts before a Claude Code run stops waiting."""

MAX_BACKGROUND_WAITS = 20
"""Background wait yields a Claude Code run may take before ending."""

WAKEUP_SETTLE_SECONDS = 15.0
"""Seconds after all tracked background tasks notify completion before prompting
Claude Code to continue if it did not start its next turn automatically."""

WAKEUP_TIMEOUT_SECONDS = 600.0
"""Seconds a Claude Code session waits for background subagents without output
before asking Claude Code to check on them and finish."""

WAKEUP_CONTINUE = (
    "Check the status and results of any background subagent or task you started "
    "(or continue without them if they cannot finish), and finish with the complete "
    "result your task asks for."
)

_TASK_ID_RE = re.compile(r"<task-id>\s*([^<\s]+)\s*</task-id>", re.IGNORECASE)


class ClaudeConversation(Conversation):
    """Claude Code's stream-json control protocol for one task.

    A reviewer's message (``tell``) waits for the turn in progress to end and then
    goes as the next user message of the same session; the run ends with the last
    turn's result. When Claude Code ends a turn while waiting for background
    subagents or tasks, standard input stays open for their completion and the
    follow-up turn that writes the final result.
    """

    takes_messages = True

    def __init__(
        self,
        runtime: ClaudeCodeRuntime,
        task: AgentTask,
        *,
        wakeup_settle: float = WAKEUP_SETTLE_SECONDS,
        wakeup_timeout: float = WAKEUP_TIMEOUT_SECONDS,
    ) -> None:
        self.runtime = runtime
        self.task = task
        self.told: list[str] = []
        self.wakeup_settle = wakeup_settle
        self.wakeup_timeout = wakeup_timeout
        self.active_tasks: set[str] = set()
        self.background_explicit = False
        self.subagent_used = False
        self.awaiting_wakeup = False
        self.task_notified = False
        self.continuations = 0
        self.background_waits = 0

    def opening(self) -> list[str]:
        return [
            json.dumps(
                {
                    "type": "control_request",
                    "request_id": f"init-{self.task.id}",
                    "request": {"subtype": "initialize", "hooks": None},
                }
            ),
            self._user(self.task.prompt),
        ]

    def feed(self, line: str) -> Step:
        data = loads_object(line)
        if data is not None and data.get("type") == "control_request":
            return self._control(data)
        if data is not None and data.get("type") in (
            "control_response",
            "control_cancel_request",
        ):
            return Step()
        if data is not None:
            self._track_background(data)
        ended = data is not None and data.get("type") == "result"
        if not ended:
            return Step(events=self.runtime.parse_line(line))
        assert data is not None
        events = self.runtime.parse_line(line)
        ok = data.get("subtype") == "success" and not data.get("is_error")
        if ok and self.told:
            text = "\n\n".join(self.told)
            self.told = []
            self.awaiting_wakeup = False
            self.task_notified = False
            return Step(events=events, send=[self._user(text)])
        result_text = data.get("result") if isinstance(data.get("result"), str) else ""
        has_structured = isinstance(data.get("structured_output"), dict)
        explicit_bg = bool(self.active_tasks) or self.background_explicit
        waiting = (
            explicit_bg and waiting_on_background(result_text, allow_empty=True)
        ) or (
            self.subagent_used and waiting_on_background(result_text, allow_empty=False)
        )
        if (
            ok
            and not has_structured
            and waiting
            and self.background_waits < MAX_BACKGROUND_WAITS
        ):
            self.background_waits += 1
            self.awaiting_wakeup = True
            self.task_notified = False
            return Step(
                events=[
                    *events,
                    AgentEvent(
                        type=AgentEventType.MESSAGE,
                        text="[waiting for background subagent to finish]",
                    ),
                ],
                done=False,
            )
        self.awaiting_wakeup = False
        self.task_notified = False
        self.background_explicit = False
        self.subagent_used = False
        self.active_tasks.clear()
        return Step(events=events, done=True)

    def tell(self, text: str) -> list[str]:
        if self.awaiting_wakeup:
            self.awaiting_wakeup = False
            self.task_notified = False
            return [self._user(text)]
        self.told.append(text)
        return []

    def idle_timeout(self) -> float | None:
        if not self.awaiting_wakeup:
            return None
        if self.task_notified and not self.active_tasks:
            return self.wakeup_settle
        return self.wakeup_timeout

    def on_idle(self) -> Step:
        if not self.awaiting_wakeup:
            return Step()
        self.awaiting_wakeup = False
        notified = self.task_notified and not self.active_tasks
        self.task_notified = False
        if notified or self.continuations < MAX_CONTINUATIONS:
            if not notified:
                self.continuations += 1
            note = (
                "[background subagent finished; asking Claude Code to continue]"
                if notified
                else "[no background wakeup arrived; asking Claude Code to continue]"
            )
            return Step(
                events=[AgentEvent(type=AgentEventType.MESSAGE, text=note)],
                send=[self._user(WAKEUP_CONTINUE)],
            )
        return Step(done=True)

    def _track_background(self, data: dict[str, Any]) -> None:
        kind = data.get("type")
        if kind == "system":
            subtype = data.get("subtype")
            if subtype == "task_started":
                self.background_explicit = True
                if data.get("task_id"):
                    self.active_tasks.add(str(data["task_id"]))
            elif subtype == "task_notification":
                if data.get("task_id"):
                    self.active_tasks.discard(str(data["task_id"]))
                if self.awaiting_wakeup:
                    self.task_notified = True
            return
        if kind == "assistant":
            if self.awaiting_wakeup:
                self.awaiting_wakeup = False
                self.task_notified = False
            for block in (data.get("message") or {}).get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or "")
                if name in ("Agent", "Task"):
                    self.subagent_used = True
                inp = block.get("input")
                if isinstance(inp, dict) and (
                    inp.get("run_in_background") or inp.get("background")
                ):
                    self.background_explicit = True
            return
        if kind == "user":
            content = (data.get("message") or {}).get("content")
            chunks: list[str] = []
            if isinstance(content, str):
                chunks.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        val = block.get("text") or block.get("content")
                        if isinstance(val, str):
                            chunks.append(val)
            text = "\n".join(chunks)
            if "<task-notification>" in text:
                for match in _TASK_ID_RE.finditer(text):
                    self.active_tasks.discard(match.group(1))
                if self.awaiting_wakeup:
                    self.task_notified = True

    def _user(self, text: str) -> str:
        return json.dumps(
            {"type": "user", "message": {"role": "user", "content": text}},
            ensure_ascii=False,
        )

    def answer(self, ask: Ask, answer: AgentAnswer) -> list[str]:
        request_id, tool_input = ask.token
        if answer.allow:
            response: dict[str, Any] = {"behavior": "allow", "updatedInput": tool_input}
        else:
            response = {
                "behavior": "deny",
                "message": answer.message or "A reviewer denied this request.",
            }
        return [
            json.dumps(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": request_id,
                        "response": response,
                    },
                },
                ensure_ascii=False,
            )
        ]

    def _control(self, data: dict[str, Any]) -> Step:
        request = data.get("request") or {}
        request_id = data.get("request_id")
        if request.get("subtype") != "can_use_tool":
            return Step(
                send=[
                    json.dumps(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "error",
                                "request_id": request_id,
                                "error": f"{request.get('subtype')} is not supported",
                            },
                        }
                    )
                ]
            )
        tool = str(request.get("tool_name") or "")
        tool_input = request.get("input") or {}
        detail = (
            str(tool_input.get("command"))
            if isinstance(tool_input, dict) and tool_input.get("command")
            else short(tool_input, 4000)
        )
        description = str(request.get("description") or "")
        paths = [str(request["blocked_path"])] if request.get("blocked_path") else []
        if isinstance(tool_input, dict) and tool_input.get("file_path"):
            paths.append(str(tool_input["file_path"]))
        question = AgentQuestion(
            kind=QuestionKind.PERMISSION,
            title=f"use {tool}"
            + (f": {short(description, 200)}" if description else ""),
            detail=detail,
            tool=tool,
            paths=paths,
            options=[
                QuestionOption(id="allow", label="Allow", kind="allow"),
                QuestionOption(id="deny", label="Deny", kind="deny"),
            ],
        )
        return Step(asks=[Ask(question=question, token=(request_id, tool_input))])
