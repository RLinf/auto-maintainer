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

"""The pi adapter: its command line per permission mode, a model provider through
a run's own models.json, its JSON event stream (as pi's docs/json.md shows it), and
its sign-in through pi's own login, without its terminal UI."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from auto_maintainer.agents.adapters.pi import PiRuntime, model_entry
from auto_maintainer.agents.exec import RunFiles
from auto_maintainer.agents.registry import DEFAULT_RUNTIMES, build_runtime
from auto_maintainer.domain.agents import (
    AgentEventType,
    AgentLogin,
    AgentTask,
    TaskKind,
)
from auto_maintainer.domain.settings import ModelSpec, ProviderBinding


def _task(tmp_path: Path, **kw: object) -> AgentTask:
    data: dict[str, object] = {
        "kind": TaskKind.REVIEW,
        "prompt": "Review it.",
        "workdir": tmp_path,
    }
    data.update(kw)
    return AgentTask.model_validate(data)


def _files(tmp_path: Path) -> RunFiles:
    return RunFiles.create(tmp_path / "runs", "run_pi")


def test_pi_is_on_by_default_through_its_own_adapter() -> None:
    assert DEFAULT_RUNTIMES["pi"].adapter == "pi" and DEFAULT_RUNTIMES["pi"].enabled
    assert isinstance(build_runtime("pi", DEFAULT_RUNTIMES["pi"]), PiRuntime)


def test_only_bypass_mode_gives_pi_its_bash_tool(tmp_path: Path) -> None:
    pi = PiRuntime("pi")
    files = _files(tmp_path)
    read = pi.build_invocation(_task(tmp_path), files, "pi")
    assert read.argv == [
        "pi",
        "-p",
        "--mode",
        "json",
        "--no-session",
        "--offline",
        "--tools",
        "read,grep,find,ls",
    ]
    assert read.stdin == "Review it.", "the prompt goes in on standard input"
    write = pi.build_invocation(_task(tmp_path, mode="workspace_write"), files, "pi")
    assert write.argv[-1] == "read,grep,find,ls,edit,write"
    bypass = pi.build_invocation(
        _task(
            tmp_path,
            permissions="bypass",
            model="anthropic/claude-sonnet-4",
            effort="max",
        ),
        files,
        "pi",
    )
    assert "--tools" not in bypass.argv
    assert bypass.argv[-4:] == [
        "--model",
        "anthropic/claude-sonnet-4",
        "--thinking",
        "max",
    ]
    assert pi.task_env(_task(tmp_path)) == {
        "PI_OFFLINE": "1",
        "PI_SKIP_VERSION_CHECK": "1",
    }


def test_model_entry_hides_missing_default_levels_and_opts_in_to_xhigh_and_max() -> (
    None
):
    low_high = model_entry(
        "m1", ModelSpec(id="m1", reasoning=["low", "high"], tested_at="2026-11-01")
    )
    assert low_high == {
        "id": "m1",
        "reasoning": True,
        "thinkingLevelMap": {"minimal": None, "medium": None},
    }
    full = model_entry(
        "m2",
        ModelSpec(
            id="m2",
            reasoning=["low", "medium", "high", "xhigh", "max"],
            tested_at="2026-11-01",
        ),
    )
    assert full == {
        "id": "m2",
        "reasoning": True,
        "thinkingLevelMap": {"minimal": None, "xhigh": "xhigh", "max": "max"},
    }


def test_a_model_provider_goes_into_the_runs_own_models_json(tmp_path: Path) -> None:
    key = "sk-" + "k" * 30
    pi = PiRuntime(
        "pi",
        model="deepseek-chat",
        provider=ProviderBinding(
            id="ds",
            name="DeepSeek",
            protocol="openai",
            base_url="https://api.deepseek.com/v1",
            api_key=key,
        ),
    )
    task = _task(tmp_path)
    files = _files(tmp_path)
    inv = pi.build_invocation(task, files, "pi")
    assert inv.argv[-4:] == ["--provider", "am", "--model", "deepseek-chat"]
    written = (files.dir / "pi-agent" / "models.json").read_text()
    assert key not in written, "the key stays in the environment"
    assert json.loads(written)["providers"]["am"] == {
        "baseUrl": "https://api.deepseek.com/v1",
        "api": "openai-completions",
        "apiKey": "$AM_PROVIDER_API_KEY",
        "models": [{"id": "deepseek-chat"}],
    }
    assert pi.task_env(task)["PI_CODING_AGENT_DIR"] == str(files.dir / "pi-agent")
    assert pi.provider_env() == {"AM_PROVIDER_API_KEY": key}

    # Un-upgraded @mariozechner/pi-coding-agent installs still read bare env names and clamp max to xhigh.
    legacy = tmp_path / "node_modules/@mariozechner/pi-coding-agent"
    (legacy / "dist").mkdir(parents=True)
    (legacy / "package.json").write_text('{"name": "@mariozechner/pi-coding-agent"}')
    legacy_cli = legacy / "dist/cli.js"
    legacy_cli.write_text("#!/usr/bin/env node\n")
    legacy_task = _task(tmp_path, effort="max")
    legacy_files = RunFiles.create(tmp_path / "runs", "run_pi_legacy")
    legacy_inv = pi.build_invocation(legacy_task, legacy_files, str(legacy_cli))
    assert legacy_inv.argv[-2:] == ["--thinking", "xhigh"]
    legacy_models = json.loads(
        (legacy_files.dir / "pi-agent" / "models.json").read_text()
    )
    assert legacy_models["providers"]["am"]["apiKey"] == "AM_PROVIDER_API_KEY"


def test_pis_json_events_become_steps_usage_and_the_answer() -> None:
    pi = PiRuntime("pi")
    lines = [
        {"type": "session", "version": 3, "id": "u", "cwd": "/w"},
        {"type": "message_end", "message": {"role": "user", "content": "Review it."}},
        {
            "type": "tool_execution_start",
            "toolCallId": "c1",
            "toolName": "bash",
            "args": {"command": "ls -la"},
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "c1",
            "toolName": "bash",
            "result": {"content": [{"type": "text", "text": "a.py"}]},
            "isError": False,
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "hm"},
                    {"type": "text", "text": '{"ok": true}'},
                ],
                "stopReason": "stop",
                "usage": {
                    "input": 100,
                    "output": 7,
                    "cacheRead": 20,
                    "cost": {"total": 0.01},
                },
            },
        },
    ]
    events = [e for line in lines for e in pi.parse_line(json.dumps(line))]
    kinds = [e.type for e in events]
    assert kinds == [
        AgentEventType.TOOL_CALL,
        AgentEventType.TOOL_RESULT,
        AgentEventType.USAGE,
        AgentEventType.MESSAGE,
        AgentEventType.FINAL,
    ]
    assert events[0].text.startswith("bash:") and events[1].text == "a.py"
    assert events[2].data == {
        "input_tokens": 120,
        "cached_input_tokens": 20,
        "output_tokens": 7,
        "cost_usd": 0.01,
    }
    assert events[3].text == '{"ok": true}'
    failed = pi.parse_line(
        json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [],
                    "stopReason": "error",
                    "errorMessage": "401 invalid key",
                },
            }
        )
    )
    assert (
        failed[-1].type == AgentEventType.ERROR and failed[-1].text == "401 invalid key"
    )
    assert pi.parse_line("not json") == []


async def test_a_run_reads_the_answer_from_a_pi_that_speaks_json(
    tmp_path: Path,
) -> None:
    script = tmp_path / "pi"
    script.write_text(
        "#!/bin/sh\n"
        "prompt=$(cat)\n"
        'echo \'{"type":"session","version":3,"id":"u"}\'\n'
        'printf \'{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"saw: %s"}],"stopReason":"stop","usage":{"input":5,"output":2}}}\\n\' "$prompt"\n'
    )
    script.chmod(0o755)
    pi = PiRuntime("pi", binary=str(script), runs_dir=tmp_path / "runs")
    events = [e async for e in pi.run(_task(tmp_path, prompt="hello"))]
    result = events[-1].result
    assert result is not None and result.ok, result
    assert result.text == "saw: hello"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (5, 2)


async def test_json_mode_error_with_exit_zero_fails_unless_retried_and_recovered(
    tmp_path: Path,
) -> None:
    """In JSON mode pi 1.7.0 exits 0 even on stopReason=error; a final error fails
    the run, while a transient error with willRetry=true followed by a good turn passes."""
    failing = tmp_path / "pi-fail"
    failing.write_text(
        "#!/bin/sh\n"
        "cat >/dev/null\n"
        'echo \'{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"starting"}],"stopReason":"toolUse"}}\'\n'
        'echo \'{"type":"message_end","message":{"role":"assistant","content":[],"stopReason":"error","errorMessage":"401 invalid key"}}\'\n'
        'echo \'{"type":"agent_end","messages":[{"role":"assistant","stopReason":"error","errorMessage":"401 invalid key"}],"willRetry":false}\'\n'
    )
    failing.chmod(0o755)
    pi = PiRuntime("pi", binary=str(failing), runs_dir=tmp_path / "runs")
    events = [e async for e in pi.run(_task(tmp_path, prompt="hello"))]
    result = events[-1].result
    assert result is not None and not result.ok
    assert result.error == "401 invalid key"

    retried = tmp_path / "pi-retry"
    retried.write_text(
        "#!/bin/sh\n"
        "cat >/dev/null\n"
        'echo \'{"type":"message_end","message":{"role":"assistant","content":[],"stopReason":"error","errorMessage":"529 overloaded"}}\'\n'
        'echo \'{"type":"agent_end","messages":[{"role":"assistant","stopReason":"error","errorMessage":"529 overloaded"}],"willRetry":true}\'\n'
        'echo \'{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"recovered"}],"stopReason":"stop"}}\'\n'
        'echo \'{"type":"agent_end","messages":[{"role":"assistant","stopReason":"stop"}],"willRetry":false}\'\n'
    )
    retried.chmod(0o755)
    pi_retry = PiRuntime("pi", binary=str(retried), runs_dir=tmp_path / "runs2")
    events2 = [e async for e in pi_retry.run(_task(tmp_path, prompt="hello"))]
    result2 = events2[-1].result
    assert result2 is not None and result2.ok and result2.text == "recovered"


FAKE_PI_RUNTIME = """
import { mkdirSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
export class ModelRuntime {
  static async create() { return new ModelRuntime(); }
  getProvider(id) {
    if (id === "anthropic") {
      return { id, name: "Anthropic", auth: { oauth: { name: "Anthropic (Claude Pro/Max)" } } };
    }
    if (id === "openai-codex") {
      return { id, name: "OpenAI Codex", auth: { oauth: { name: "OpenAI (ChatGPT Plus/Pro)" } } };
    }
    if (id === "github-copilot") {
      return { id, name: "GitHub Copilot", auth: { oauth: { name: "GitHub Copilot" } } };
    }
    return undefined;
  }
  async login(id, type, interaction) {
    if (type !== "oauth") throw new Error("expected oauth");
    const dir = join(homedir(), ".pi", "agent");
    mkdirSync(dir, { recursive: true });
    if (id === "anthropic") {
      const method = await interaction.prompt({
        type: "select",
        message: "Select Anthropic login method:",
        options: [
          { id: "browser", label: "Browser login (default)" },
          { id: "copy_code", label: "Copy code login (headless)" },
        ],
      });
      if (method !== "copy_code") throw new Error("expected headless copy_code method");
      interaction.notify({
        type: "auth_url",
        url: "https://auth.example/authorize?x=1",
        instructions: "Complete login in your browser, then copy the code and paste it here.",
      });
      const code = await interaction.prompt({
        type: "manual_code",
        message: "Paste the code Anthropic shows after you sign in:",
      });
      interaction.notify({ type: "progress", message: "Exchanging authorization code for tokens..." });
      writeFileSync(join(dir, "auth.json"), JSON.stringify({ [id]: { type: "oauth", access: code } }));
      return;
    }
    if (id === "github-copilot") {
      const domain = await interaction.prompt({
        type: "text",
        message: "GitHub Enterprise URL/domain (blank for github.com)",
      });
      if (domain !== "") throw new Error("expected blank default domain");
      interaction.notify({
        type: "device_code",
        verificationUri: "https://github.com/login/device",
        userCode: "ABCD-1234",
      });
      writeFileSync(join(dir, "auth.json"), JSON.stringify({ [id]: { type: "oauth", access: "gh-tok" } }));
    }
  }
  async settleCredentialWrites() {}
}
"""

FAKE_LEGACY_PI = """
import { mkdirSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
export class AuthStorage {
  static create() { return new AuthStorage(); }
  getOAuthProviders() {
    return [{ id: "anthropic", name: "Claude Pro/Max", usesCallbackServer: true }];
  }
  async login(id, cb) {
    cb.onAuth({ url: "https://auth.example/authorize?x=1", instructions: "Log in" });
    const code = await cb.onManualCodeInput();
    cb.onProgress("Exchanging authorization code for tokens...");
    const dir = join(homedir(), ".pi", "agent");
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "auth.json"), JSON.stringify({ [id]: { access: code } }));
  }
}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
async def test_pi_signs_in_through_its_own_login_without_its_terminal_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dashboard relays pi's own ModelRuntime sign-in (from dist/bundle/index.js):
    the page to open, then the pasted code (or device code for Copilot/Codex); nothing
    but a listed account kind starts one, and the sign-in lands in the account's home,
    whatever the host's ``PI_CODING_AGENT_DIR`` says."""
    package = tmp_path / "node_modules/@earendil-works/pi-coding-agent"
    (package / "dist/bundle").mkdir(parents=True)
    (package / "package.json").write_text(
        '{"name": "@earendil-works/pi-coding-agent", "type": "module"}'
    )
    (package / "dist/bundle/index.js").write_text(FAKE_PI_RUNTIME)
    (package / "dist/bundle/cli.js").write_text("#!/usr/bin/env node\n")
    (package / "dist/bundle/cli.js").chmod(0o755)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/pi").symlink_to(package / "dist/bundle/cli.js")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "elsewhere"))
    runtime = PiRuntime("pi", binary=str(tmp_path / "bin/pi"))
    home = tmp_path / "home"
    assert await runtime.signed_in(home) is False

    def state() -> AgentLogin:
        return AgentLogin(agent="pi", by="maria", started_at=datetime.now(UTC))

    for option in (None, "; sh", "openai"):
        with pytest.raises(RuntimeError, match="choose what pi signs in to"):
            runtime.start_login(home, state(), option)
    login = state()
    process = runtime.start_login(home, login, "anthropic")
    for _ in range(200):
        if login.needs_code:
            break
        await asyncio.sleep(0.05)
    assert login.url == "https://auth.example/authorize?x=1" and login.needs_code
    await process.submit("c1#s1")
    await asyncio.wait_for(process.wait(), 20)
    assert login.state == "done", login.message
    saved = json.loads((home / ".pi/agent/auth.json").read_text())
    assert saved == {"anthropic": {"type": "oauth", "access": "c1#s1"}}
    assert not (tmp_path / "elsewhere").exists()
    assert await runtime.signed_in(home) is True

    # Device-code sign-in (GitHub Copilot skips the optional enterprise prompt).
    copilot_home = tmp_path / "copilot_home"
    copilot_login = state()
    copilot_proc = runtime.start_login(copilot_home, copilot_login, "github-copilot")
    await asyncio.wait_for(copilot_proc.wait(), 20)
    assert copilot_login.state == "done", copilot_login.message
    assert copilot_login.url == "https://github.com/login/device"
    assert copilot_login.code == "ABCD-1234"
    assert json.loads((copilot_home / ".pi/agent/auth.json").read_text()) == {
        "github-copilot": {"type": "oauth", "access": "gh-tok"}
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
async def test_pi_login_keeps_compatibility_with_legacy_mariozechner_install(
    tmp_path: Path,
) -> None:
    package = tmp_path / "node_modules/@mariozechner/pi-coding-agent"
    (package / "dist").mkdir(parents=True)
    (package / "package.json").write_text(
        '{"name": "@mariozechner/pi-coding-agent", "type": "module"}'
    )
    (package / "dist/index.js").write_text(FAKE_LEGACY_PI)
    (package / "dist/cli.js").write_text("#!/usr/bin/env node\n")
    (package / "dist/cli.js").chmod(0o755)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/pi").symlink_to(package / "dist/cli.js")
    runtime = PiRuntime("pi", binary=str(tmp_path / "bin/pi"))
    home = tmp_path / "home"
    login = AgentLogin(agent="pi", by="maria", started_at=datetime.now(UTC))
    process = runtime.start_login(home, login, "anthropic")
    for _ in range(200):
        if login.needs_code:
            break
        await asyncio.sleep(0.05)
    assert login.url == "https://auth.example/authorize?x=1" and login.needs_code
    await process.submit("http://localhost:53692/callback?code=c1&state=s")
    await asyncio.wait_for(process.wait(), 20)
    assert login.state == "done", login.message
    assert json.loads((home / ".pi/agent/auth.json").read_text()) == {
        "anthropic": {"access": "http://localhost:53692/callback?code=c1&state=s"}
    }
