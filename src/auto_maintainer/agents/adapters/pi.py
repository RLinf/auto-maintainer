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

"""pi (``@earendil-works/pi-coding-agent``, the ``pi`` command), checked against
``dist/cli/args.js``, ``dist/modes/print-mode.js``, ``dist/core/resolve-config-value.js``,
``docs/json.md``, and ``docs/models.md`` of version 1.7.0 (with live smoke tests against
a local mock provider).

``pi -p --mode json`` reads the prompt piped to standard input (``buildInitialMessage``
puts it first in the opening message) and writes its events as JSON lines: tool calls
start and end, each message ends with ``message_end`` (holding assistant text, usage,
and ``stopReason``), and each run ends with ``agent_end`` (carrying ``willRetry`` and
the run's messages). In JSON mode pi exits 0 even when an assistant turn ends with
``stopReason`` ``error`` or ``aborted``, so ``parse_line`` marks the run failed on a
final ``agent_end`` whose last assistant message failed, and ``finish`` catches a
stream that reported an error with no answer. ``--no-session`` keeps nothing;
``--offline`` and ``PI_OFFLINE=1`` / ``PI_SKIP_VERSION_CHECK=1`` stop startup network
requests and version checks.

pi cannot ask: its ``bash`` tool runs anything. Its interactive UI, where it signs in
(``/login``), also runs any shell command typed after ``!``, so the service never
shows it to anyone: the dashboard signs pi in to a subscription (``login_options``)
through ``agents/pi_login.mjs``, which calls pi's own login (``ModelRuntime.login`` in
1.7.0+, or ``AuthStorage.login`` in older ``@mariozechner/pi-coding-agent`` installs)
and relays only the page to open, a device code, or a request to paste the code, the
way every CLI's sign-in is relayed (``agents/login.py``). Outside bypass mode a task
therefore gets only the tools that cannot run code (``--tools``): read, grep, find,
and ls, with edit and write for a task that may change its checkout. In a container
the service runs it in bypass mode with every tool. It signs in with ``/login`` (kept
in ``~/.pi/agent``, mounted into containers) or a provider's API key in its usual
environment variable; a model provider from the service settings goes into a
``models.json`` of the run's own (``PI_CODING_AGENT_DIR``), whose ``apiKey`` uses
``$AM_PROVIDER_API_KEY`` environment interpolation (or bare ``AM_PROVIDER_API_KEY``
for an un-upgraded ``@mariozechner/pi-coding-agent`` install) instead of holding the
key (``core/resolve-config-value``), with what is known of the model: ``contextWindow``,
``maxTokens``, ``reasoning``, ``input``, and a ``thinkingLevelMap`` that hides
unsupported default levels (``minimal`` through ``high``) and opts in to ``xhigh`` or
``max`` when the model accepts them (``docs/models.md``).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from ...domain.agents import (
    AgentChoices,
    AgentEvent,
    AgentEventType,
    AgentTask,
    Capabilities,
)
from ...domain.settings import ModelSpec
from ..exec import ExecRuntime, Invocation, RunFiles, RunState, write_private
from . import partial, short

READ_TOOLS = "read,grep,find,ls"
WRITE_TOOLS = "read,grep,find,ls,edit,write"
_THINKING = {
    "off": "off",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}
_API = {
    "openai": "openai-completions",
    "openai-responses": "openai-responses",
    "anthropic": "anthropic-messages",
    "google": "google-generative-ai",
}
_DEFAULT_LEVELS = ("minimal", "low", "medium", "high")
_OPT_IN_LEVELS = ("xhigh", "max")
_LEVELS = (*_DEFAULT_LEVELS, *_OPT_IN_LEVELS)
"""pi's thinking levels above ``off``; ``xhigh`` and ``max`` are opt-in in ``thinkingLevelMap``."""
PROVIDER = "am"
"""The name of the service's model provider in a run's ``models.json``."""
LOGIN_SCRIPT = Path(__file__).resolve().parent.parent / "pi_login.mjs"
PACKAGE = "@earendil-works/pi-coding-agent"
LEGACY_PACKAGE = "@mariozechner/pi-coding-agent"
PACKAGES = (PACKAGE, LEGACY_PACKAGE)


def _package_info(binary: str) -> tuple[Path, str] | None:
    """pi's package folder and npm name, found from its command (a link to
    ``dist/bundle/cli.js``, or ``dist/cli.js`` on legacy installs)."""
    for folder in Path(binary).resolve().parents:
        manifest = folder / "package.json"
        if manifest.is_file():
            try:
                name = json.loads(manifest.read_text(encoding="utf-8")).get("name")
            except (OSError, ValueError, AttributeError):
                return None
            return (folder, name) if name in PACKAGES else None
    return None


def package_of(binary: str) -> Path | None:
    """pi's package folder, found from its command (a link to ``dist/bundle/cli.js``
    or ``dist/cli.js``)."""
    info = _package_info(binary)
    return info[0] if info is not None else None


def model_entry(model: str, spec: ModelSpec | None) -> dict[str, Any]:
    """The ``models.json`` entry of ``model``, with what its provider's settings know
    of it; pi's defaults stand for the rest."""
    entry: dict[str, Any] = {"id": model}
    if spec is None:
        return entry
    if spec.context_window:
        entry["contextWindow"] = spec.context_window
    if spec.max_output:
        entry["maxTokens"] = spec.max_output
    if spec.images is not None:
        entry["input"] = ["text", "image"] if spec.images else ["text"]
    if spec.reasoning:
        accepted = set(spec.reasoning)
        entry["reasoning"] = True
        mapping: dict[str, str | None] = {
            level: None for level in _DEFAULT_LEVELS if level not in accepted
        }
        for level in _OPT_IN_LEVELS:
            if level in accepted:
                mapping[level] = level
        if mapping:
            entry["thinkingLevelMap"] = mapping
    elif spec.tested_at:
        entry["reasoning"] = False
    return entry


class PiRuntime(ExecRuntime):
    """pi in print mode, one task per run."""

    known_choices = AgentChoices(efforts=list(_LEVELS))

    default_name = "pi"
    default_binary = "pi"
    home_paths = (".pi",)
    session_paths = (".pi/agent/sessions/*/*.jsonl",)
    login_marker = ".pi/agent/auth.json"
    login_options = (
        ("anthropic", "Claude Pro/Max"),
        ("openai-codex", "ChatGPT Plus/Pro (Codex)"),
        ("github-copilot", "GitHub Copilot"),
    )
    default_env_allow = (
        "PI_*",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
    )
    line_mode = True

    def __init__(self, name: str, **kwargs: Any) -> None:
        super().__init__(name, **kwargs)
        self._agent_dirs: dict[str, str] = {}

    def capabilities(self) -> Capabilities:
        return Capabilities(streaming=True, bypass=True, read_only_mode=True)

    def login_command(self, binary: str, option: str | None) -> list[str]:
        package = package_of(binary)
        node = shutil.which("node")
        if package is None or node is None:
            raise RuntimeError("pi's package or Node.js is not where the service looks")
        return [node, str(LOGIN_SCRIPT), str(package), str(option)]

    def login_env(self, env: dict[str, str]) -> dict[str, str]:
        # The sign-in belongs in the account's home, not a folder the host names.
        return {k: v for k, v in env.items() if k != "PI_CODING_AGENT_DIR"}

    async def signed_in(self, home: Path | None = None) -> bool | None:
        """Whether pi holds a sign-in or a key for any provider in the account's
        ``.pi/agent/auth.json``."""
        path = (home or Path.home()) / self.login_marker
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return None
        return isinstance(data, dict) and bool(data)

    def provider_env(self) -> dict[str, str | None]:
        p = self.provider
        return {"AM_PROVIDER_API_KEY": p.api_key} if p is not None and p.api_key else {}

    def task_env(self, task: AgentTask) -> dict[str, str]:
        env = {"PI_OFFLINE": "1", "PI_SKIP_VERSION_CHECK": "1"}
        agent_dir = self._agent_dirs.pop(task.id, None)
        if agent_dir:
            env["PI_CODING_AGENT_DIR"] = agent_dir
        return env

    def build_invocation(
        self, task: AgentTask, files: RunFiles, binary: str
    ) -> Invocation:
        argv = [binary, "-p", "--mode", "json", "--no-session", "--offline"]
        if task.permissions != "bypass":
            tools = WRITE_TOOLS if task.mode == "workspace_write" else READ_TOOLS
            argv += ["--tools", tools]
        model = task.model or self.model
        p = self.provider
        info = _package_info(binary)
        legacy = info is not None and info[1] == LEGACY_PACKAGE
        if p is not None and p.base_url and model and p.protocol in _API:
            agent_dir = files.dir / "pi-agent"
            agent_dir.mkdir(parents=True, exist_ok=True)
            write_private(
                agent_dir / "models.json",
                json.dumps(
                    {
                        "providers": {
                            PROVIDER: {
                                "baseUrl": p.base_url,
                                "api": _API[p.protocol],
                                "apiKey": (
                                    "AM_PROVIDER_API_KEY"
                                    if legacy
                                    else "$AM_PROVIDER_API_KEY"
                                ),
                                "models": [model_entry(model, p.spec(model))],
                            }
                        }
                    }
                ),
            )
            self._agent_dirs[task.id] = str(agent_dir)
            argv += ["--provider", PROVIDER, "--model", model]
        elif model:
            argv += ["--model", model]
        level = _THINKING.get(task.effort or "")
        if legacy and level == "max":
            level = "xhigh"
        if level:
            argv += ["--thinking", level]
        return Invocation(argv=[*argv, *self.extra_args], stdin=task.prompt)

    def finish(
        self, task: AgentTask, files: RunFiles, state: RunState, stderr: str
    ) -> None:
        if state.error and not state.text:
            state.is_error = True

    def parse_line(self, line: str) -> list[AgentEvent]:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        if kind == "tool_execution_start":
            return [
                AgentEvent(
                    type=AgentEventType.TOOL_CALL,
                    text=f"{event.get('toolName')}: {short(event.get('args'), 300)}",
                    data={"tool": event.get("toolName"), "args": event.get("args")},
                )
            ]
        if kind == "tool_execution_end":
            result = event.get("result") or {}
            text = "".join(
                c.get("text", "")
                for c in result.get("content") or []
                if isinstance(c, dict)
            )
            return [
                AgentEvent(
                    type=AgentEventType.TOOL_RESULT,
                    text=short(text, 2000),
                    data={"tool": event.get("toolName"), "error": event.get("isError")},
                )
            ]
        if kind == "agent_end":
            if event.get("willRetry"):
                return []
            messages = event.get("messages") or []
            for msg in reversed(messages):
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    if msg.get("stopReason") in ("error", "aborted"):
                        err = str(msg.get("errorMessage") or msg.get("stopReason"))
                        return [partial(is_error=True, error=err)]
                    break
            return []
        if kind != "message_end":
            return []
        message = event.get("message") or {}
        if message.get("role") != "assistant":
            return []
        out: list[AgentEvent] = []
        usage = message.get("usage") or {}
        if usage:
            cost = (usage.get("cost") or {}).get("total")
            out.append(
                AgentEvent(
                    type=AgentEventType.USAGE,
                    data={
                        "input_tokens": int(usage.get("input") or 0)
                        + int(usage.get("cacheRead") or 0)
                        + int(usage.get("cacheWrite") or 0),
                        "cached_input_tokens": int(usage.get("cacheRead") or 0),
                        "output_tokens": int(usage.get("output") or 0),
                        "cost_usd": float(cost) if cost is not None else None,
                    },
                )
            )
        if message.get("stopReason") in ("error", "aborted"):
            out.append(
                AgentEvent(
                    type=AgentEventType.ERROR,
                    text=str(message.get("errorMessage") or message.get("stopReason")),
                )
            )
            return out
        content = message.get("content")
        text = (
            content
            if isinstance(content, str)
            else "".join(
                c.get("text", "")
                for c in content or []
                if isinstance(c, dict) and c.get("type") == "text"
            )
        ).strip()
        if text:
            out += [
                AgentEvent(type=AgentEventType.MESSAGE, text=text),
                partial(text=text),
            ]
        return out
