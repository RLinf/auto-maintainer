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

"""The Agent Client Protocol (ACP) transport: JSON-RPC 2.0 over standard input and output.

The service is the client. It sends ``initialize``, ``session/new`` with the task's
working directory, the adapter's setup calls (mode, model), and ``session/prompt``
with the prompt. ``session/update`` notifications carry the agent's messages and tool
calls; the ``session/prompt`` response carries ``stopReason`` and, for some agents,
``usage``. The agent's ``session/request_permission`` requests become questions: the
automatic rules in ``approver`` settle the clearly safe ones and a reviewer the rest.
The client declares no file-system or terminal capabilities, so the agent uses its
own tools. Checked against Antigravity 1.5.1 (``agy acp``); OpenCode 2.4.5 passed
the handshake.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..domain.agents import (
    AgentAnswer,
    AgentChoices,
    AgentEvent,
    AgentEventType,
    AgentQuestion,
    AgentTask,
    Capabilities,
    InputQuestion,
    ModelChoice,
    QuestionKind,
    QuestionOption,
)
from .adapters import loads_object, partial, short, waiting_on_background
from .approver import auto_answer
from .exec import (
    Ask,
    Conversation,
    ExecRuntime,
    Invocation,
    RunFiles,
    Step,
    classify_failure,
    isolation_env,
    resolve_binary,
)
from .sandbox import build_env

_OPTION_KINDS = {
    "allow_once": "allow",
    "allow_always": "allow_session",
    "reject_once": "deny",
    "reject_always": "deny",
}
_OK_STOPS = {"end_turn", "max_tokens", "max_turn_requests"}

MAX_CONTINUATIONS = 3
"""Turns an agent may be asked to go on after one ended on a refused request."""

MAX_ASKS = 3
"""Questions an agent may ask with its own question tool in one run."""

WAKEUP_SETTLE_SECONDS = 30.0
"""Seconds of silence after a background subagent wakes an ACP session before
treating the follow-up message as complete."""

WAKEUP_TIMEOUT_SECONDS = 600.0
"""Seconds an ACP session waits in ``awaiting_wakeup`` without any wakeup message
before asking the agent to continue instead of hanging until the task deadline."""

MAX_BACKGROUND_WAITS = 20
"""Background wait/polling yields an ACP session may take before ending."""

_BACKGROUND_TOOL_CUES = (
    "invoke_subagent",
    "run_workflow",
    "swarm",
    "schedule",
)
_BACKGROUND_TITLE_RE = re.compile(
    r"^(?:run\s+)?(" + "|".join(_BACKGROUND_TOOL_CUES) + r")(?=$|[\s:(])",
    re.IGNORECASE,
)

ANSWERED = (
    "{by} answered your question:\n{answers}\n\nGo on with your task from where you "
    "are and finish with the result your task asks for, in its format."
)
UNANSWERED = (
    "Nobody can answer your question now ({why}). Decide on your own from what you "
    "have read, say in your answer what you assumed, and finish with the result your "
    "task asks for, in its format."
)


@dataclass
class _Asked:
    """A question the agent asked with its own tool (Antigravity's ``ask_question``),
    which ends its turn: a person's answer starts the next turn."""

    questions: list[dict[str, Any]]


CONTINUE = (
    "The service refused what you asked to do: {refused}. That is final; do not try it "
    "again or another way around it. Continue your task without it, from what you have "
    "read, and finish with the result your task asks for."
)
"""Some agents (Antigravity) end their turn when a request is refused, waiting for a
person to say what to do instead; nobody will, so the conversation says it."""

WAKEUP_CONTINUE = (
    "No background wakeup arrived after you ended your turn. Check any subagent or "
    "workflow you started, or continue without it, and finish with the result your "
    "task asks for."
)


class AcpRuntime(ExecRuntime):
    """Base class for CLIs that speak ACP; subclasses build the command line."""

    def capabilities(self) -> Capabilities:
        return Capabilities(
            schema_flag=False,
            read_only_mode=False,
            sessions=True,  # ``session/load``, in a new process
            acp=True,
            streaming=True,
            skill_dirs=False,
            bypass=True,
            questions=True,
        )

    def acp_argv(self, task: AgentTask, files: RunFiles, binary: str) -> list[str]:
        """The command that starts the ACP server; subclasses override."""
        raise NotImplementedError

    async def choices(self) -> AgentChoices | None:
        """Ask the CLI itself: start its ACP server, open a session, read the model
        and reasoning options it offers, and stop. No prompt is sent, so it costs no
        tokens. Kept for ``CHOICES_TTL`` seconds."""
        cached = getattr(self, "_choices", None)
        if cached is not None and time.monotonic() - cached[0] < CHOICES_TTL:
            return cached[1]
        binary = resolve_binary(self.binary, self.search_dirs)
        if binary is None:
            return None
        with tempfile.TemporaryDirectory(prefix="am-acp-probe-") as tmp:
            root = Path(tmp)
            task = AgentTask(
                kind="probe",
                prompt="",
                workdir=root,
                mode="workspace_write",
                permissions="bypass" if self.container_sandbox is not None else "auto",
            )
            files = RunFiles.create(root, "probe")
            argv = [*self.acp_argv(task, files, binary), *self.extra_args]
            if self.command_prefix:
                fill = {"workdir": str(root), "run_dir": str(files.dir)}
                argv = [*(p.format(**fill) for p in self.command_prefix), *argv]
            env = build_env(task, self.env_allow)
            env.update(isolation_env(files.dir))
            for name, value in self.provider_env().items():
                if value is None:
                    env.pop(name, None)
                else:
                    env[name] = value
            env.update(self.task_env(task))
            run = self.contained(argv, env, root, home=self.account_home)
            try:
                session = await _open_session(run.argv, run.env, run.cwd)
            finally:
                await run.end()
        live = choices_from_session(session) if session is not None else None
        found = _with_known_choices(live, self.known_choices)
        # A CLI that did not answer (still starting, not signed in) is asked again
        # within a minute instead of an hour, while its known choices still show.
        kept = time.monotonic() - (0 if live else CHOICES_TTL - CHOICES_RETRY)
        self._choices = (kept, found)
        return found

    def session_setup(
        self, task: AgentTask, session: dict[str, Any]
    ) -> list[tuple[str, dict[str, Any]]]:
        """Calls to make after ``session/new`` and before the prompt (mode, model)."""
        return []

    def prompt_text(self, task: AgentTask) -> str:
        return task.prompt

    def build_invocation(
        self, task: AgentTask, files: RunFiles, binary: str
    ) -> Invocation:
        return Invocation(argv=[*self.acp_argv(task, files, binary), *self.extra_args])

    def conversation(self, task: AgentTask, files: RunFiles) -> Conversation:
        return AcpConversation(self, task, files)

    def auto_answer(
        self, task: AgentTask, question: AgentQuestion
    ) -> AgentAnswer | None:
        if task.permissions == "bypass":
            return AgentAnswer(allow=True, by="service", automatic=True)
        return auto_answer(task, question, self.approve_commands)


CHOICES_TTL = 3600.0
"""Seconds a CLI's reported models and reasoning levels are reused."""
CHOICES_RETRY = 60.0
"""Seconds before asking again a CLI that did not report them."""


def _with_known_choices(
    live: AgentChoices | None, known: AgentChoices | None
) -> AgentChoices | None:
    """``live`` from ``session/new`` with missing models or reasoning levels filled
    from ``known``; ``known`` itself when the CLI did not answer."""
    if live is None:
        return known
    if known is None:
        return live
    if live.models and live.efforts:
        return live
    return live.model_copy(
        update={
            "models": live.models or list(known.models),
            "efforts": live.efforts or list(known.efforts),
            "source": "cli" if (live.models or live.efforts) else known.source,
        }
    )


def _select_options(raw: Any) -> list[dict[str, Any]]:
    """Flatten ACP select options, which may be flat or grouped under ``options``."""
    out: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("options"), list):
            out.extend(o for o in item["options"] if isinstance(o, dict))
        else:
            out.append(item)
    return out


def choices_from_session(session: dict[str, Any]) -> AgentChoices:
    """The models and reasoning levels in a ``session/new`` result: its config
    options of category ``model`` and ``thought_level``, else its ``models``."""
    models: list[ModelChoice] = []
    default_model: str | None = None
    efforts: list[str] = []
    default_effort: str | None = None
    for option in session.get("configOptions") or []:
        if not isinstance(option, dict):
            continue
        values = [
            ModelChoice(
                id=str(o.get("value") or o.get("id")), name=str(o.get("name") or "")
            )
            for o in _select_options(option.get("options"))
            if o.get("value") or o.get("id")
        ]
        kind = option.get("category") or option.get("id")
        current = option.get("currentValue")
        if kind == "model":
            models, default_model = values, str(current) if current else None
        elif kind in ("thought_level", "effort", "reasoning_effort"):
            efforts = [v.id for v in values]
            default_effort = str(current) if current else None
    if not models and isinstance(session.get("models"), dict):
        listed = session["models"]
        models = [
            ModelChoice(id=str(m["modelId"]), name=str(m.get("name") or ""))
            for m in listed.get("availableModels") or []
            if isinstance(m, dict) and m.get("modelId")
        ]
        current = listed.get("currentModelId")
        default_model = str(current) if current else None
    return AgentChoices(
        models=models,
        default_model=default_model,
        efforts=efforts,
        default_effort=default_effort,
        source="cli",
    )


async def _open_session(
    argv: list[str], env: dict[str, str], cwd: Path, timeout: float = 30.0
) -> dict[str, Any] | None:
    """Start an ACP server, send ``initialize`` and ``session/new``, and return the
    session's result; ``None`` when it does not answer in ``timeout`` seconds."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    assert proc.stdin is not None and proc.stdout is not None

    async def call(request_id: int, method: str, params: dict[str, Any]) -> Any:
        assert proc.stdin is not None and proc.stdout is not None
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        proc.stdin.write((json.dumps(message) + "\n").encode())
        await proc.stdin.drain()
        while True:
            line = await proc.stdout.readline()
            if not line:
                return None
            reply = loads_object(line.decode("utf-8", "replace"))
            if reply is not None and reply.get("id") == request_id:
                return reply.get("result")

    async def handshake() -> dict[str, Any] | None:
        await call(
            1,
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
            },
        )
        result = await call(2, "session/new", {"cwd": str(cwd), "mcpServers": []})
        return result if isinstance(result, dict) else None

    try:
        return await asyncio.wait_for(handshake(), timeout)
    except (TimeoutError, OSError, ValueError):
        return None
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)


class AcpConversation(Conversation):
    """One ACP session for one task.

    A reviewer's message (``tell``) cancels the turn in progress (``session/cancel``);
    when the agent ends it, the message starts the next turn of the same session, so
    the agent keeps what it read and goes on with the message in mind.
    """

    takes_messages = True

    def __init__(
        self,
        runtime: AcpRuntime,
        task: AgentTask,
        files: RunFiles | None = None,
        *,
        wakeup_settle: float = WAKEUP_SETTLE_SECONDS,
        wakeup_timeout: float = WAKEUP_TIMEOUT_SECONDS,
    ) -> None:
        self.runtime = runtime
        self.task = task
        self.files = files
        self.wakeup_settle = wakeup_settle
        self.wakeup_timeout = wakeup_timeout
        self.asking: list[dict[str, Any]] = []
        """Questions the agent asked with its own tool during the current turn."""
        self.asks = 0
        self.next_id = 0
        self.pending: dict[str, str] = {}
        self.setup: list[tuple[str, dict[str, Any]]] = []
        self.session_id: str | None = None
        self.current: list[str] = []
        self.last_message = ""
        self.refused: list[str] = []
        """What the service refused during the current turn, with why."""
        self.spoke = False
        """Whether the agent wrote a message during the current turn."""
        self.continuations = 0
        self.told: list[str] = []
        """Reviewers' messages waiting for the next turn."""
        self.cancelling = False
        """Whether the turn in progress was cancelled for a message."""
        self.loading = False
        """Whether ``session/load`` is under way: the agent replays the session's
        history, which is not this run's work and is not reported again."""
        self.resumed = False
        """Whether ``session/load`` succeeded for ``task.resume_session``."""
        self.background_launched = 0
        """Background subagents, workflows, or timers launched during the current turn."""
        self.background_active = False
        """Whether background work was launched and has not yet concluded."""
        self.background_waits = 0
        """How many times this session has yielded while waiting for background work."""
        self.active_tools: set[str] = set()
        """In-flight tool call IDs."""
        self.awaiting_wakeup = False
        """Whether ``session/prompt`` returned ``end_turn`` while a background
        subagent is still running and will wake the session via ``session/update``."""
        self.wakeup_spoke = False
        """Whether the session wrote message text after waking from a subagent."""

    # -- Conversation ------------------------------------------------------------------

    def opening(self) -> list[str]:
        return [
            self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                },
            )
        ]

    def feed(self, line: str) -> Step:
        msg = loads_object(line)
        if msg is None:
            return Step()
        if "method" in msg and "id" in msg:
            return self._agent_request(msg)
        if "method" in msg:
            if msg["method"] == "session/update" and self.loading:
                return Step()
            if msg["method"] == "session/update":
                return Step(
                    events=self._update((msg.get("params") or {}).get("update") or {})
                )
            return Step()
        if "id" in msg:
            return self._response(msg)
        return Step()

    def answer(self, ask: Ask, answer: AgentAnswer) -> list[str]:
        if isinstance(ask.token, _Asked):
            return [self._prompt(_answer_text(ask.token, answer))]
        request_id, options = ask.token
        wanted = {"allow", "allow_session"} if answer.allow else {"deny"}
        chosen = (
            answer.option_id
            if any(o["optionId"] == answer.option_id for o in options)
            else None
        )
        if chosen is None:
            order = ["allow"] if answer.allow else ["deny"]
            for kind in order:
                chosen = next(
                    (
                        o["optionId"]
                        for o in options
                        if _OPTION_KINDS.get(o.get("kind")) == kind
                    ),
                    None,
                )
                if chosen:
                    break
        if chosen is None or _OPTION_KINDS.get(_kind_of(options, chosen)) not in wanted:
            outcome: dict[str, Any] = {"outcome": "cancelled"}
        else:
            outcome = {"outcome": "selected", "optionId": chosen}
        if not answer.allow:
            what = ask.question.detail or ask.question.title
            self.refused.append(
                f"{what[:200]} ({answer.message[:300]})"
                if answer.message
                else what[:200]
            )
        return [
            _line({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": outcome}})
        ]

    def tell(self, text: str) -> list[str]:
        self.told.append(text)
        if self.awaiting_wakeup:
            self.awaiting_wakeup = False
            self.wakeup_spoke = False
            self.background_launched = 0
            self.background_active = False
            return self._told_turn().send
        if self.cancelling or "session/prompt" not in self.pending.values():
            # Before the first turn the message goes with the task; between turns
            # it starts the next one.
            return []
        self.cancelling = True
        return [
            _line(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self.session_id},
                }
            )
        ]

    def idle_timeout(self) -> float | None:
        if not self.awaiting_wakeup or self.active_tools:
            return None
        return self.wakeup_settle if self.wakeup_spoke else self.wakeup_timeout

    def on_idle(self) -> Step:
        if not self.awaiting_wakeup or self.active_tools:
            return Step()
        self._flush()
        if not self.wakeup_spoke:
            self.awaiting_wakeup = False
            self.background_launched = 0
            self.background_active = False
            if self.continuations < MAX_CONTINUATIONS:
                self.continuations += 1
                return Step(
                    events=[
                        AgentEvent(
                            type=AgentEventType.MESSAGE,
                            text="[no background wakeup arrived; asking the agent to continue]",
                        )
                    ],
                    send=[self._prompt(WAKEUP_CONTINUE)],
                )
            return Step(events=[partial(text=self.last_message)], done=True)
        if (
            (self.background_launched > 0 or self.background_active)
            and self.background_waits < MAX_BACKGROUND_WAITS
            and _waiting_on_background(self.last_message)
        ):
            if self.background_launched > 0:
                self.background_launched -= 1
            self.background_waits += 1
            self.wakeup_spoke = False
            return Step()
        self.awaiting_wakeup = False
        self.wakeup_spoke = False
        self.background_launched = 0
        self.background_active = False
        return Step(events=[partial(text=self.last_message)], done=True)

    def on_eof(self) -> Step:
        if not self.awaiting_wakeup:
            return Step()
        self._flush()
        self.awaiting_wakeup = False
        self.wakeup_spoke = False
        self.background_launched = 0
        self.background_active = False
        return (
            Step(events=[partial(text=self.last_message)])
            if self.last_message
            else Step()
        )

    # -- internals ---------------------------------------------------------------------

    def _told_turn(self) -> Step:
        """The next turn, carrying the reviewers' messages that wait."""
        text = "\n\n".join(self.told)
        self.told = []
        self.cancelling = False
        return Step(send=[self._prompt(text)])

    def _request(self, method: str, params: dict[str, Any]) -> str:
        self.next_id += 1
        self.pending[str(self.next_id)] = method
        return _line(
            {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        )

    def _response(self, msg: dict[str, Any]) -> Step:
        method = self.pending.pop(str(msg.get("id")), None)
        if method is None:
            return Step()
        if method == "session/prompt" and self.told:
            # The turn ended, cancelled for a message or not: the message goes next.
            self._flush()
            return self._told_turn()
        if (
            method == "session/prompt"
            and "error" not in msg
            and self.asking
            and self.asks < MAX_ASKS
        ):
            # The agent ended its turn to ask with its own tool: a person answers,
            # and the answer starts the next turn of the same session.
            self._flush()
            self.asks += 1
            asked = _Asked(self.asking)
            self.asking = []
            return Step(asks=[Ask(question=_input_question(asked), token=asked)])
        if method == "session/load":
            self.loading = False
            if "error" in msg:
                # The agent cannot resume that session: start afresh with the task.
                error = msg.get("error") or {}
                return Step(
                    events=[
                        AgentEvent(
                            type=AgentEventType.MESSAGE,
                            text="[the earlier session could not be resumed: "
                            f"{str(error.get('message') or error)[:200]}; starting a "
                            "new one]",
                        )
                    ],
                    send=[self._new_session()],
                )
            result = msg.get("result") or {}
            self.resumed = True
            self.session_id = str(result.get("sessionId") or self.task.resume_session)
            self.setup = list(self.runtime.session_setup(self.task, result))
            return Step(
                events=[
                    AgentEvent(
                        type=AgentEventType.MESSAGE,
                        text="[resumed the agent's earlier session]",
                    ),
                    partial(session=self.session_id),
                ],
                send=self._next_setup(),
            )
        if "error" in msg:
            error = msg.get("error") or {}
            text = str(error.get("message") or error)
            if method in ("initialize", "session/new", "session/prompt"):
                kind = classify_failure(None, "", text)
                return Step(
                    events=[
                        AgentEvent(type=AgentEventType.ERROR, text=text),
                        partial(
                            is_error=True,
                            error=f"{method} failed: {text}",
                            error_kind=kind,
                        ),
                    ],
                    done=True,
                )
            return Step(
                events=[
                    AgentEvent(
                        type=AgentEventType.MESSAGE, text=f"[{method} failed: {text}]"
                    )
                ],
                send=self._next_setup(),
            )
        result = msg.get("result") or {}
        if method == "initialize":
            can_load = bool((result.get("agentCapabilities") or {}).get("loadSession"))
            if self.task.resume_session and can_load:
                self.loading = True
                return Step(
                    send=[
                        self._request(
                            "session/load",
                            {
                                "sessionId": self.task.resume_session,
                                "cwd": str(self.task.workdir),
                                "mcpServers": [],
                            },
                        )
                    ]
                )
            return Step(send=[self._new_session()])
        if method == "session/new":
            self.session_id = str(result.get("sessionId") or "")
            self.setup = list(self.runtime.session_setup(self.task, result))
            return Step(
                events=[partial(session=self.session_id)], send=self._next_setup()
            )
        if method == "session/prompt":
            self._flush()
            stop = str(result.get("stopReason") or "")
            if (
                stop == "end_turn"
                and self.refused
                and not self.spoke
                and self.continuations < MAX_CONTINUATIONS
            ):
                # The turn ended on a refusal with nothing said: ask the agent to go on.
                self.continuations += 1
                refused = "; ".join(self.refused[-3:])
                return Step(
                    events=[
                        AgentEvent(
                            type=AgentEventType.MESSAGE,
                            text=f"[continuing after a refusal: {refused[:300]}]",
                        )
                    ],
                    send=[self._prompt(CONTINUE.format(refused=refused))],
                )
            usage = result.get("usage") or {}
            usage_payload = (
                {
                    "input_tokens": int(usage.get("inputTokens") or 0)
                    + int(usage.get("cachedReadTokens") or 0)
                    + int(usage.get("cachedWriteTokens") or 0),
                    "cached_input_tokens": int(usage.get("cachedReadTokens") or 0),
                    "output_tokens": int(usage.get("outputTokens") or 0)
                    + int(usage.get("thoughtTokens") or 0),
                }
                if usage
                else None
            )
            if (
                stop == "end_turn"
                and self.background_launched > 0
                and self.background_waits < MAX_BACKGROUND_WAITS
                and _waiting_on_background(self.last_message)
            ):
                # Some ACP agents (Antigravity) return end_turn when yielding to a
                # background subagent or timer, then stream the wakeup reply
                # asynchronously via session/update notifications with no new
                # session/prompt response.
                self.background_launched -= 1
                self.background_waits += 1
                self.awaiting_wakeup = True
                self.wakeup_spoke = False
                self.active_tools.clear()
                return Step(
                    events=[
                        AgentEvent(
                            type=AgentEventType.MESSAGE,
                            text="[waiting for background subagent to finish]",
                        ),
                        partial(text=self.last_message, usage=usage_payload),
                    ],
                    done=False,
                )
            self.background_active = False
            error = (
                None if stop in _OK_STOPS else f"the agent stopped: {stop or 'unknown'}"
            )
            error_kind: str | None = None
            if error is None:
                out_tokens = (usage_payload or {}).get("output_tokens", 0)
                sentinel = _sentinel_error(self.last_message, output_tokens=out_tokens)
                if sentinel is not None:
                    error = sentinel
                    error_kind = classify_failure(None, "", sentinel)
            return Step(
                events=[
                    partial(
                        text=self.last_message,
                        usage=usage_payload,
                        is_error=bool(error) or None,
                        error=error,
                        error_kind=error_kind,
                    )
                ],
                done=True,
            )
        return Step(send=self._next_setup())

    def _new_session(self) -> str:
        return self._request(
            "session/new", {"cwd": str(self.task.workdir), "mcpServers": []}
        )

    def _next_setup(self) -> list[str]:
        if self.setup:
            method, params = self.setup.pop(0)
            return [self._request(method, {"sessionId": self.session_id, **params})]
        if (
            self.session_id is not None
            and "session/prompt" not in self.pending.values()
        ):
            task = (
                self.task.model_copy(update={"prompt": self.task.fresh_prompt})
                if self.task.resume_session
                and not self.resumed
                and self.task.fresh_prompt
                else self.task
            )
            first = "\n\n".join([self.runtime.prompt_text(task), *self.told])
            self.told = []
            if self.files is not None:
                first = self.runtime.fitted_prompt(first, self.files)
            return [self._prompt(first)]
        return []

    def _prompt(self, text: str) -> str:
        """A turn of the session; what the service refused, whether the agent
        spoke, and what it asked are counted per turn."""
        self.refused = []
        self.spoke = False
        self.asking = []
        self.background_launched = 0
        self.background_active = False
        return self._request(
            "session/prompt",
            {"sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]},
        )

    def _agent_request(self, msg: dict[str, Any]) -> Step:
        method = msg.get("method")
        if method != "session/request_permission":
            return Step(
                send=[
                    _line(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {
                                "code": -32601,
                                "message": f"{method} is not supported",
                            },
                        }
                    )
                ]
            )
        params = msg.get("params") or {}
        call = params.get("toolCall") or {}
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        raw = call.get("rawInput") or call.get("args") or {}
        command = ""
        if isinstance(raw, dict):
            command = str(
                raw.get("command") or raw.get("CommandLine") or raw.get("cmd") or ""
            )
        paths = [
            str(loc.get("path"))
            for loc in call.get("locations") or []
            if isinstance(loc, dict) and loc.get("path")
        ]
        kind = str(call.get("kind") or "other")
        title = str(call.get("title") or call.get("name") or kind)
        question = AgentQuestion(
            kind=QuestionKind.PERMISSION,
            title=f"{_VERBS.get(kind, 'use a tool')}: {short(title, 200)}",
            detail=command or short(raw, 4000),
            tool=kind,
            paths=paths,
            options=[
                QuestionOption(
                    id=str(o.get("optionId")),
                    label=str(o.get("name") or o.get("optionId")),
                    kind=_OPTION_KINDS.get(str(o.get("kind")), "deny"),  # type: ignore[arg-type]
                )
                for o in options
            ],
        )
        if kind == "execute" and not command:
            question = question.model_copy(update={"detail": short(raw, 4000)})
        return Step(asks=[Ask(question=question, token=(msg["id"], options))])

    def _update(self, update: dict[str, Any]) -> list[AgentEvent]:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content") or {}
            text = content.get("text") if isinstance(content, dict) else None
            if text:
                self.current.append(str(text))
                has_text = bool(str(text).strip())
                self.spoke = self.spoke or has_text
                if self.awaiting_wakeup and has_text:
                    self.wakeup_spoke = True
                return [AgentEvent(type=AgentEventType.MESSAGE, text=str(text))]
            return []
        if kind == "agent_thought_chunk":
            content = update.get("content") or {}
            text = content.get("text") if isinstance(content, dict) else None
            return (
                [AgentEvent(type=AgentEventType.THINKING, text=str(text))]
                if text
                else []
            )
        if kind == "tool_call":
            self._flush()
            if _is_background_tool(update):
                self.background_launched += 1
                self.background_active = True
            tool_id = update.get("toolCallId")
            if tool_id:
                self.active_tools.add(str(tool_id))
            if self.awaiting_wakeup:
                self.wakeup_spoke = False
            asked = _asked_questions(update)
            if asked:
                self.asking = asked
            return [
                AgentEvent(
                    type=AgentEventType.TOOL_CALL,
                    text=str(update.get("title") or update.get("kind") or ""),
                    data={"id": update.get("toolCallId"), "kind": update.get("kind")},
                )
            ]
        if kind == "tool_call_update" and update.get("status") in (
            "completed",
            "failed",
        ):
            tool_id = update.get("toolCallId")
            if tool_id:
                self.active_tools.discard(str(tool_id))
            return [
                AgentEvent(
                    type=AgentEventType.TOOL_RESULT,
                    text=str(update.get("title") or ""),
                    data={
                        "id": update.get("toolCallId"),
                        "is_error": update.get("status") == "failed",
                    },
                )
            ]
        return []

    def _flush(self) -> None:
        text = "".join(self.current).strip()
        if text:
            self.last_message = text
        self.current = []


_VERBS = {
    "read": "read",
    "edit": "edit",
    "delete": "delete",
    "move": "move",
    "search": "search",
    "execute": "run",
    "fetch": "fetch",
    "think": "think",
}


def _kind_of(options: list[dict[str, Any]], option_id: str) -> str:
    return next(
        (str(o.get("kind")) for o in options if o.get("optionId") == option_id), ""
    )


def _line(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _is_background_tool(update: dict[str, Any]) -> bool:
    """Whether ``tool_call`` launches a background subagent or workflow that can
    wake the session asynchronously after ``end_turn``."""
    kind = str(update.get("kind") or "").strip().lower()
    if kind not in ("", "other"):
        return False
    raw_name = str(update.get("name") or "").strip().lower()
    if raw_name:
        tool = re.split(r"[:/.]|__", raw_name)[-1]
        if tool not in _BACKGROUND_TOOL_CUES:
            return False
    else:
        title = str(update.get("title") or "").strip()
        match = _BACKGROUND_TITLE_RE.match(title)
        if match is None:
            return False
        tool = match.group(1).lower()
    if tool == "swarm":
        args = update.get("args") or update.get("rawInput")
        if isinstance(args, dict) and args.get("action") not in (None, "add"):
            return False
    return True


_SENTINEL_ERROR_RE = re.compile(
    r"^\s*⚠\s*(?:agent executor error|NOT_FOUND\s*\(code\s*404\)|INTERNAL\s*\(code\s*500\)|"
    r"UNAVAILABLE\s*\(code\s*503\)|DEADLINE_EXCEEDED|RESOURCE_EXHAUSTED|CORTEX_STEP_STATUS_|"
    r".*?(?:quota|rate.?limit|usage limit|limit reached|too many requests|credit balance|"
    r"not logged in|authentication required|unauthori[sz]ed|token (?:has )?expired))",
    re.IGNORECASE,
)
_BARE_QUOTA_BANNER_RE = re.compile(
    r"^(?:(?:individual\s+)?(?:quota|usage limit|rate.?limit)\s+(?:reached|exceeded)|"
    r"please upgrade your subscription|authentication required\b)",
    re.IGNORECASE,
)


def _sentinel_error(text: str, *, output_tokens: int = 0) -> str | None:
    """Detect CLI/backend fatal error banners that an ACP agent emits as plain
    text alongside ``stopReason: end_turn`` (such as Antigravity's
    ``⚠ agent executor error: ...``, ``⚠ NOT_FOUND (code 404): ...``, or
    ``⚠ Individual quota reached. ... Resets in 44h18m``)."""
    stripped = text.strip()
    if not stripped or len(stripped) > 1000:
        return None
    if _SENTINEL_ERROR_RE.match(stripped):
        return stripped.lstrip("⚠").strip()
    if (
        output_tokens == 0
        and len(stripped) <= 300
        and _BARE_QUOTA_BANNER_RE.match(stripped)
    ):
        return stripped
    return None


def _waiting_on_background(text: str) -> bool:
    """Whether ``text`` looks like an agent yielding its turn while a background
    subagent, timer, or workflow finishes."""
    return waiting_on_background(text)


def _asked_questions(update: dict[str, Any]) -> list[dict[str, Any]]:
    """The questions in a call of the agent's own question tool, if it is one."""
    name = str(update.get("name") or update.get("title") or "")
    if not name.endswith("ask_question"):
        return []
    args = update.get("args") or update.get("rawInput") or {}
    questions = args.get("questions") if isinstance(args, dict) else None
    return [
        q
        for q in questions or []
        if isinstance(q, dict) and str(q.get("question") or "").strip()
    ]


def _input_question(asked: _Asked) -> AgentQuestion:
    inputs = [
        InputQuestion(
            id=str(i),
            question=short(q.get("question"), 2_000),
            options=[short(o, 300) for o in q.get("options") or [] if str(o).strip()],
            free_text=True,
        )
        for i, q in enumerate(asked.questions)
    ]
    return AgentQuestion(
        kind=QuestionKind.INPUT,
        title=short(inputs[0].question, 200),
        inputs=inputs,
        tool="ask_question",
    )


def _answer_text(asked: _Asked, answer: AgentAnswer) -> str:
    if not answer.allow and not answer.answers:
        return UNANSWERED.format(why=answer.message or "no answer")
    lines = []
    for i, q in enumerate(asked.questions):
        given = answer.answers.get(str(i)) or []
        lines.append(
            f"Q: {q.get('question')}\nA: {'; '.join(given) if given else '(no answer)'}"
        )
    if answer.message:
        lines.append(answer.message)
    return ANSWERED.format(by=answer.by or "a reviewer", answers="\n\n".join(lines))
