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

"""OpenCode (``opencode acp``), checked against version 2.4.5 (``@opencode/cli``).

``opencode run --auto`` approves everything that is not denied and cannot ask the
caller, so the service runs ``opencode acp`` (see ``agents.acp``). Its ACP server
leaves the default ``build`` mode in place and applies OpenCode's ``permission``
config, passed inline in ``OPENCODE_CONFIG_CONTENT`` with the options that are set
(``agent_options.OPENCODE``). Outside bypass mode edits, shell commands, web
fetches, and paths outside the worktree all ask, so the automatic rules and reviewers
see each one; read-only tasks deny edits outright. The model and reasoning level
are the session config options ``model`` and ``effort``. On this host the handshake,
``session/new``, and ``session/set_config_option`` passed; prompts could not be run
because the account had no quota left, so the permission flow follows the ACP
specification.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from ...domain.agents import AgentTask
from ...domain.settings import ModelSpec
from ..acp import AcpRuntime
from ..exec import RunFiles


def _model_entry(model: str, spec: ModelSpec | None) -> dict[str, Any]:
    """A model under the provider's ``models``: its name, and its ``limit`` when both
    how much it reads and how much it writes are known."""
    entry: dict[str, Any] = {"name": model}
    if spec is not None and spec.context_window and spec.max_output:
        entry["limit"] = {"context": spec.context_window, "output": spec.max_output}
    return entry


OPENCODE_KEYS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
)
"""Provider keys OpenCode reads from its environment (``default_env_allow``)."""
FREE_MODELS = "opencode/"
"""OpenCode Zen's models, some of them free and usable without an account."""
_EFFORT_LEVELS = {"minimal": "low"}
"""Map effort names OpenCode does not accept to its closest level."""
_AUTH_TABLES = ("credential", "account", "control_account")
"""Tables in OpenCode 2.x's ``opencode.db`` that hold stored sign-ins or keys."""


def _db_has_credentials(path: Path) -> bool | None:
    """Whether OpenCode 2.x's SQLite store has a saved credential or account.

    Returns ``False`` when the file is absent or empty of credentials, ``True`` when
    a row exists, and ``None`` when the file is a link or cannot be queried.
    """
    if path.is_symlink():
        return None
    if not path.is_file():
        return False
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1.0)
    except (sqlite3.Error, OSError):
        return None
    try:
        for table in _AUTH_TABLES:
            try:
                if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                    return True
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    continue
                return None
            except sqlite3.Error:
                return None
        return False
    finally:
        conn.close()


class OpenCodeRuntime(AcpRuntime):
    """OpenCode's ACP server."""

    home_paths = (".config/opencode", ".local/share/opencode")
    default_name = "opencode"
    default_binary = "opencode"
    default_env_allow = (
        "OPENCODE_*",
        "ANTHROPIC_*",
        "OPENAI_*",
        "GEMINI_*",
        "OPENROUTER_*",
    )

    def acp_argv(self, task: AgentTask, files: RunFiles, binary: str) -> list[str]:
        return [binary, "acp"]

    async def signed_in(self, home: Path | None = None) -> bool | None:
        """Whether OpenCode has a model the service was given to run it on (checked
        against 2.4.5): credentials it stored (``~/.local/share/opencode/opencode.db``
        in 2.x or legacy ``~/.local/share/opencode/auth.json`` in 1.x), a provider's
        key in the service's environment, or one of OpenCode Zen's ``opencode/...``
        models chosen as its model. Without any of them it still runs, on a free
        OpenCode Zen model nobody chose to send the work to, so it counts as not
        signed in. ``None`` when its store cannot be read or its own config may name
        providers."""
        if (self.model or "").startswith(FREE_MODELS):
            return True
        if any(os.environ.get(k) for k in OPENCODE_KEYS):
            return True
        root = home or self.account_home or Path.home()
        share = root / ".local/share/opencode"
        auth_file = share / "auth.json"
        if auth_file.is_symlink():
            return None
        try:
            auth = json.loads(auth_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            auth = {}
        except (OSError, ValueError):
            return None
        if isinstance(auth, dict) and auth:
            return True
        db_state = _db_has_credentials(share / "opencode.db")
        if db_state is not False:
            return db_state
        config = root / ".config/opencode"
        if any(
            (config / name).is_file()
            for name in ("opencode.json", "opencode.jsonc", "config.json")
        ):
            return None
        return False

    def task_env(self, task: AgentTask) -> dict[str, str]:
        if task.permissions == "bypass":
            permission: dict[str, str] = {
                "edit": "allow",
                "bash": "allow",
                "webfetch": "allow",
                "external_directory": "allow",
            }
        else:
            permission = {
                "edit": "deny" if task.mode == "read_only" else "ask",
                "bash": "ask",
                "webfetch": "ask",
                "external_directory": "ask",
            }
        config: dict[str, Any] = {"permission": permission, **self.option_config()}
        if self.provider is not None:
            config["provider"] = {self._provider_id(): self._provider_config()}
        return {"OPENCODE_CONFIG_CONTENT": json.dumps(config)}

    def option_config(self) -> dict[str, Any]:
        """The options set (``agent_options.OPENCODE``), as OpenCode's config keys; they
        travel inline with the run and are never written to its config file."""
        o, config = self.options, {}
        if o.get("share"):
            config["share"] = o["share"]
        if isinstance(o.get("snapshot"), bool):
            config["snapshot"] = o["snapshot"]
        compaction = {
            name: o[key]
            for key, name in (("auto_compact", "auto"), ("prune", "prune"))
            if isinstance(o.get(key), bool)
        }
        if compaction:
            config["compaction"] = compaction
        if o.get("update_check") is False:
            config["autoupdate"] = False
        return config

    def _provider_id(self) -> str:
        assert self.provider is not None
        return f"am-{self.provider.id}"

    def _provider_config(self) -> dict[str, Any]:
        """OpenCode's provider entry; the key is an ``{env:...}`` reference, not the value."""
        p = self.provider
        assert p is not None
        npm = {
            "anthropic": "@ai-sdk/anthropic",
            "openai": "@ai-sdk/openai-compatible",
            "openai-responses": "@ai-sdk/openai",
        }[p.protocol]
        options: dict[str, Any] = {"baseURL": p.base_url}
        if p.api_key:
            options["apiKey"] = "{env:AM_PROVIDER_API_KEY}"
        models = [
            *p.models,
            *([self.model] if self.model and self.model not in p.models else []),
        ]
        return {
            "npm": npm,
            "name": p.name or p.id,
            "options": options,
            "models": {m: _model_entry(m, p.spec(m)) for m in models},
        }

    def provider_env(self) -> dict[str, str | None]:
        if self.provider is None or not self.provider.api_key:
            return {}
        return {"AM_PROVIDER_API_KEY": self.provider.api_key}

    def prompt_text(self, task: AgentTask) -> str:
        dirs = [
            str(d) for d in [*task.skill_dirs, *task.extra_dirs, *task.reference_dirs]
        ]
        if not dirs:
            return task.prompt
        listing = "\n".join(f"- {d}" for d in dirs)
        return (
            "Skills and reference material for this task are in these directories; read "
            f"the SKILL.md files there when they apply:\n{listing}\n\n{task.prompt}"
        )

    def session_setup(
        self, task: AgentTask, session: dict[str, Any]
    ) -> list[tuple[str, dict[str, Any]]]:
        calls: list[tuple[str, dict[str, Any]]] = []
        model = task.model or self.model
        if model and self.provider is not None and "/" not in model:
            model = f"{self._provider_id()}/{model}"
        if model:
            calls.append(
                ("session/set_config_option", {"configId": "model", "value": model})
            )
        if task.effort:
            level = _EFFORT_LEVELS.get(task.effort, task.effort)
            calls.append(
                ("session/set_config_option", {"configId": "effort", "value": level})
            )
        return calls
