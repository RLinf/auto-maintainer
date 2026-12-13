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

"""Agents that talk back: questions reach the desk, answers reach the CLI.

The fake CLIs replay the message shapes observed from Claude Code 2.1.318
(``--permission-prompt-tool stdio``), the Codex 0.162.1 app server, and the ACP
server of Antigravity 1.5.1.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from auto_maintainer.agents.adapters.antigravity import AntigravityRuntime
from auto_maintainer.agents.adapters.claude_code import ClaudeCodeRuntime
from auto_maintainer.agents.adapters.codex import CodexRuntime
from auto_maintainer.domain.agents import (
    AgentAnswer,
    AgentEventType,
    AgentTask,
    QuestionKind,
    TaskKind,
)


class FakeDesk:
    """Implements ``AgentQuestions``: records questions and answers from a script."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.questions: list[Any] = []
        self.timeouts: list[float] = []

    async def ask(self, question: Any, timeout_seconds: float) -> Any:
        self.questions.append(question)
        self.timeouts.append(timeout_seconds)
        return self.answers.pop(0)


SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
}


def _task(tmp_path: Path, **kw: object) -> AgentTask:
    data: dict[str, object] = {
        "kind": TaskKind.REVIEW,
        "prompt": "Review it.",
        "workdir": tmp_path,
        "repo": "acme/widget",
        "pr": 42,
        # A review someone asked for: its questions go to people.
        "requested_by": "maria",
    }
    data.update(kw)
    return AgentTask.model_validate(data)


async def _run(runtime, task):
    events = [e async for e in runtime.run(task)]
    return events[:-1], events[-1].result


def _sent(cli, key: str, value: str) -> list[dict]:
    return [m for m in cli.received() if m.get(key) == value]


# -- Claude Code -----------------------------------------------------------------------

CAN_USE_TOOL = {
    "type": "control_request",
    "request_id": "req-7",
    "request": {
        "subtype": "can_use_tool",
        "tool_name": "Bash",
        "input": {"command": "echo hi > out.txt", "description": "Write hi"},
        "description": "Write hi",
        "blocked_path": "/w/out.txt",
    },
}
RESULT = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": '{"ok": true}',
    "session_id": "s1",
}


async def test_claude_prompt_goes_to_a_reviewer(tmp_path: Path, talking_cli) -> None:
    cli = talking_cli(
        [
            {"wait": '"type": "user"', "emit": [CAN_USE_TOOL]},
            {"wait": '"type": "control_response"', "emit": [RESULT]},
        ]
    )
    desk = FakeDesk(AgentAnswer(allow=True, by="maria"))
    rt = ClaudeCodeRuntime(
        binary=str(cli.path), runs_dir=tmp_path / "runs", questions=desk
    )
    events, result = await _run(rt, _task(tmp_path, output_schema=SCHEMA))
    assert result.ok and result.structured == {"ok": True}
    [question] = desk.questions
    assert question.kind == QuestionKind.PERMISSION and question.tool == "Bash"
    assert question.detail == "echo hi > out.txt" and "/w/out.txt" in question.paths
    assert (question.repo, question.pr, question.runtime) == (
        "acme/widget",
        42,
        "claude-code",
    )
    assert desk.timeouts == [1800]
    [reply] = _sent(cli, "type", "control_response")
    assert reply["response"]["request_id"] == "req-7"
    assert reply["response"]["response"] == {
        "behavior": "allow",
        "updatedInput": CAN_USE_TOOL["request"]["input"],
    }
    assert any(
        e.type == AgentEventType.PERMISSION_REQUEST and e.data["by"] == "maria"
        for e in events
    )


async def test_claude_denial_carries_the_reviewers_reason(
    tmp_path: Path, talking_cli
) -> None:
    cli = talking_cli(
        [
            {"wait": '"type": "user"', "emit": [CAN_USE_TOOL]},
            {"wait": '"type": "control_response"', "emit": [RESULT]},
        ]
    )
    desk = FakeDesk(AgentAnswer(allow=False, message="not in a review", by="maria"))
    rt = ClaudeCodeRuntime(
        binary=str(cli.path), runs_dir=tmp_path / "runs", questions=desk
    )
    await _run(rt, _task(tmp_path))
    [reply] = _sent(cli, "type", "control_response")
    assert reply["response"]["response"] == {
        "behavior": "deny",
        "message": "not in a review",
    }


async def test_restricted_runs_deny_without_asking(tmp_path: Path, talking_cli) -> None:
    cli = talking_cli(
        [
            {"wait": '"type": "user"', "emit": [CAN_USE_TOOL]},
            {"wait": '"type": "control_response"', "emit": [RESULT]},
        ]
    )
    desk = FakeDesk()
    rt = ClaudeCodeRuntime(
        binary=str(cli.path), runs_dir=tmp_path / "runs", questions=desk
    )
    await _run(rt, _task(tmp_path, permissions="restricted"))
    assert desk.questions == []
    [reply] = _sent(cli, "type", "control_response")
    assert reply["response"]["response"]["behavior"] == "deny"


async def test_waiting_for_a_reviewer_does_not_count_against_the_timeout(
    tmp_path: Path, talking_cli
) -> None:
    class SlowDesk(FakeDesk):
        async def ask(self, question, timeout_seconds):
            await asyncio.sleep(1.5)
            return await super().ask(question, timeout_seconds)

    cli = talking_cli(
        [
            {"wait": '"type": "user"', "emit": [CAN_USE_TOOL]},
            {"wait": '"type": "control_response"', "emit": [RESULT]},
        ]
    )
    desk = SlowDesk(AgentAnswer(allow=True, by="maria"))
    rt = ClaudeCodeRuntime(
        binary=str(cli.path), runs_dir=tmp_path / "runs", questions=desk
    )
    _, result = await _run(rt, _task(tmp_path, timeout_seconds=1))
    assert result.ok, result.error


# -- Codex app server --------------------------------------------------------------------


def _codex_steps(server_request: dict, answer_marker: str) -> list[dict]:
    return [
        {"wait": '"initialize"', "emit": [{"id": 1, "result": {"userAgent": "codex"}}]},
        {
            "wait": '"thread/start"',
            "emit": [{"id": 2, "result": {"thread": {"id": "t1"}}}],
        },
        {
            "wait": '"turn/start"',
            "emit": [
                {"id": 3, "result": {"turn": {"id": "u1", "status": "inProgress"}}},
                server_request,
            ],
        },
        {
            "wait": answer_marker,
            "emit": [
                {
                    "method": "item/completed",
                    "params": {
                        "item": {
                            "type": "agentMessage",
                            "id": "m",
                            "text": '{"ok":true}',
                        }
                    },
                },
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "tokenUsage": {
                            "total": {
                                "inputTokens": 100,
                                "cachedInputTokens": 60,
                                "outputTokens": 7,
                                "reasoningOutputTokens": 3,
                            }
                        }
                    },
                },
                {
                    "method": "turn/completed",
                    "params": {"turn": {"id": "u1", "status": "completed"}},
                },
            ],
        },
    ]


async def test_codex_user_input_goes_to_a_reviewer(tmp_path: Path, talking_cli) -> None:
    ask = {
        "id": 0,
        "method": "item/tool/requestUserInput",
        "params": {
            "threadId": "t1",
            "turnId": "u1",
            "itemId": "i",
            "isBlocking": True,
            "questions": [
                {
                    "id": "scope",
                    "header": "Scope",
                    "question": "Review the docs too?",
                    "options": [
                        {"label": "Yes", "description": "include docs"},
                        {"label": "No", "description": "code only"},
                    ],
                }
            ],
        },
    }
    cli = talking_cli(_codex_steps(ask, '"answers"'))
    desk = FakeDesk(AgentAnswer(allow=True, answers={"scope": ["Yes"]}, by="maria"))
    rt = CodexRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs", questions=desk)
    _, result = await _run(rt, _task(tmp_path, output_schema=SCHEMA, effort="max"))
    assert result.ok and result.structured == {"ok": True} and result.session == "t1"
    assert result.usage.input_tokens == 100 and result.usage.output_tokens == 10
    assert result.usage.cached_input_tokens == 60, "a part of Codex's input"
    [question] = desk.questions
    assert question.kind == QuestionKind.INPUT
    assert (
        question.inputs[0].options == ["Yes", "No"]
        and question.inputs[0].header == "Scope"
    )
    [start] = _sent(cli, "method", "thread/start")
    assert start["params"] == {
        "cwd": str(tmp_path),
        "sandbox": "read-only",
        "approvalPolicy": "on-request",
        "approvalsReviewer": "auto_review",
    }
    [turn] = _sent(cli, "method", "turn/start")
    assert turn["params"]["effort"] == "xhigh"
    assert turn["params"]["outputSchema"]["additionalProperties"] is False
    assert _sent(cli, "method", "initialized")
    reply = next(m for m in cli.received() if m.get("id") == 0)
    assert reply["result"] == {"answers": {"scope": {"answers": ["Yes"]}}}


async def test_codex_approval_decisions(tmp_path: Path, talking_cli) -> None:
    ask = {
        "id": 5,
        "method": "item/commandExecution/requestApproval",
        "params": {
            "threadId": "t1",
            "turnId": "u1",
            "itemId": "e",
            "startedAtMs": 1,
            "command": "curl https://example.com",
            "reason": "needs network",
            "availableDecisions": ["accept", "acceptForSession", "decline"],
        },
    }
    cli = talking_cli(_codex_steps(ask, '"decision"'))
    desk = FakeDesk(AgentAnswer(allow=False, option_id="decline", by="maria"))
    rt = CodexRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs", questions=desk)
    await _run(rt, _task(tmp_path))
    [question] = desk.questions
    assert (
        question.detail == "curl https://example.com"
        and "needs network" in question.title
    )
    assert [o.id for o in question.options] == ["accept", "acceptForSession", "decline"]
    reply = next(m for m in cli.received() if m.get("id") == 5)
    assert reply["result"] == {"decision": "decline"}


async def test_codex_strict_schema_round_trips_review_form(
    tmp_path: Path, talking_cli
) -> None:
    from auto_maintainer.agents.structured import validate_strict_schema
    from auto_maintainer.playbooks.review import REVIEW_FORM_MODEL

    wire_answer = json.dumps(
        {
            "summary": "Ready to merge.",
            "findings": [],
            "dismissed": [],
            "tests_run": [],
            "sections": [
                {"key": "Overview", "value": "Clean refactor."},
                {"key": "Testing", "value": "Unit tests added."},
            ],
            "recommendation": "approve",
            "remaining_actions": [],
            "labels": [],
            "quality": {
                "score": 88,
                "reason": "Clean change.",
                "reasons": [
                    {"key": "en", "value": "Clean change."},
                    {"key": "zh", "value": "改动清晰。"},
                ],
                "checks": [
                    {"key": "requirements", "value": True},
                    {"key": "tests", "value": True},
                    {"key": "docs", "value": None},
                ],
            },
        },
        ensure_ascii=False,
    )
    cli = talking_cli(
        [
            {"wait": '"initialize"', "emit": [{"id": 1, "result": {}}]},
            {
                "wait": '"thread/start"',
                "emit": [{"id": 2, "result": {"thread": {"id": "t1"}}}],
            },
            {
                "wait": '"turn/start"',
                "emit": [
                    {"id": 3, "result": {"turn": {"id": "u1", "status": "inProgress"}}},
                    {
                        "method": "item/completed",
                        "params": {
                            "item": {
                                "type": "agentMessage",
                                "id": "m",
                                "text": wire_answer,
                            }
                        },
                    },
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "u1", "status": "completed"}},
                    },
                ],
            },
        ]
    )
    rt = CodexRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    _, result = await _run(
        rt, _task(tmp_path, output_schema=REVIEW_FORM_MODEL.model_json_schema())
    )
    [turn] = _sent(cli, "method", "turn/start")
    sent_schema = turn["params"]["outputSchema"]
    assert validate_strict_schema(sent_schema) == []
    assert sent_schema["properties"]["sections"]["type"] == "array"
    assert result.ok and result.structured is not None
    parsed = REVIEW_FORM_MODEL.model_validate(result.structured)
    assert parsed.sections == {
        "Overview": "Clean refactor.",
        "Testing": "Unit tests added.",
    }
    assert parsed.quality is not None
    assert parsed.quality.reasons == {"en": "Clean change.", "zh": "改动清晰。"}
    assert parsed.quality.checks == {"requirements": True, "tests": True, "docs": None}


async def test_codex_falls_back_to_prompt_for_open_object_schema(
    tmp_path: Path, talking_cli
) -> None:
    from auto_maintainer.playbooks.onboard import OnboardAnswer

    cli = talking_cli(
        [
            {"wait": '"initialize"', "emit": [{"id": 1, "result": {}}]},
            {
                "wait": '"thread/start"',
                "emit": [{"id": 2, "result": {"thread": {"id": "t1"}}}],
            },
            {
                "wait": '"turn/start"',
                "emit": [
                    {"id": 3, "result": {"turn": {"id": "u1", "status": "inProgress"}}},
                    {
                        "method": "item/completed",
                        "params": {
                            "item": {
                                "type": "agentMessage",
                                "id": "m",
                                "text": '```json\n{"profile": {"review": {"trigger": "manual"}}, "questions": [], "rationale": "ok"}\n```',
                            }
                        },
                    },
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"id": "u1", "status": "completed"}},
                    },
                ],
            },
        ]
    )
    rt = CodexRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    _, result = await _run(
        rt, _task(tmp_path, output_schema=OnboardAnswer.model_json_schema())
    )
    [turn] = _sent(cli, "method", "turn/start")
    assert "outputSchema" not in turn["params"]
    assert "## Output format" in turn["params"]["input"][0]["text"]
    assert result.ok and result.structured is not None
    parsed = OnboardAnswer.model_validate(result.structured)
    assert parsed.profile == {"review": {"trigger": "manual"}}


# -- ACP (Antigravity) ---------------------------------------------------------------------


def _permission(
    request_id: str, kind: str, title: str, raw: dict, locations=()
) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "session/request_permission",
        "params": {
            "sessionId": "s1",
            "toolCall": {
                "toolCallId": f"call-{request_id}",
                "kind": kind,
                "title": title,
                "rawInput": raw,
                "locations": [{"path": p} for p in locations],
            },
            "options": [
                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
            ],
        },
    }


def _chunk(text: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "s1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    }


async def test_acp_settles_safe_requests_and_asks_for_the_rest(
    tmp_path: Path, talking_cli
) -> None:
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    _permission(
                        "p1", "execute", "git diff", {"CommandLine": "git diff HEAD~1"}
                    )
                ],
            },
            {
                "wait": '"p1"',
                "emit": [
                    _permission(
                        "p2", "execute", "curl", {"CommandLine": "curl https://x.test"}
                    )
                ],
            },
            {
                "wait": '"p2"',
                "emit": [
                    _permission(
                        "p3", "edit", "edit a file", {}, [str(tmp_path / "a.py")]
                    ),
                ],
            },
            {
                "wait": '"p3"',
                "emit": [
                    _chunk('{"ok": '),
                    _chunk("true}"),
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "result": {
                            "stopReason": "end_turn",
                            "usage": {
                                "inputTokens": 10,
                                "cachedReadTokens": 30,
                                "outputTokens": 2,
                            },
                        },
                    },
                ],
            },
        ]
    )
    desk = FakeDesk(
        AgentAnswer(allow=False, option_id="deny", by="maria", message="no network")
    )
    rt = AntigravityRuntime(
        binary=str(cli.path), runs_dir=tmp_path / "runs", questions=desk
    )
    events, result = await _run(rt, _task(tmp_path, output_schema=SCHEMA))
    assert result.ok and result.structured == {"ok": True}, result.error
    assert result.usage.input_tokens == 40, "ACP counts cache reads apart"
    assert result.usage.cached_input_tokens == 30
    [question] = desk.questions
    assert question.detail == "curl https://x.test" and question.tool == "execute"
    replies = {
        m["id"]: m["result"]["outcome"]
        for m in cli.received()
        if m.get("id") in ("p1", "p2", "p3")
    }
    assert replies["p1"] == {"outcome": "selected", "optionId": "allow"}
    assert replies["p2"] == {"outcome": "selected", "optionId": "deny"}
    assert replies["p3"] == {"outcome": "selected", "optionId": "deny"}
    automatic = [
        e
        for e in events
        if e.type == AgentEventType.PERMISSION_REQUEST and e.data["automatic"]
    ]
    assert len(automatic) == 2
    [new] = _sent(cli, "method", "session/new")
    assert new["params"] == {"cwd": str(tmp_path), "mcpServers": []}
    [mode] = _sent(cli, "method", "session/set_mode")
    assert mode["params"] == {"sessionId": "s1", "modeId": "default"}
    [prompt] = _sent(cli, "method", "session/prompt")
    assert prompt["params"]["prompt"][0]["text"].startswith("Review it.")


async def test_acp_failure_to_start_a_session_ends_the_run(
    tmp_path: Path, talking_cli
) -> None:
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {}}],
            },
            {
                "wait": '"session/new"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "error": {"code": -32000, "message": "Authentication required"},
                    }
                ],
            },
        ]
    )
    rt = AntigravityRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    _, result = await _run(rt, _task(tmp_path))
    assert not result.ok and result.error_kind == "auth"
    assert json.dumps(cli.argv())


def test_acp_thoughts_are_thinking_events_and_stay_out_of_the_answer(
    tmp_path: Path,
) -> None:
    from auto_maintainer.agents.acp import AcpConversation
    from auto_maintainer.agents.adapters.antigravity import AntigravityRuntime
    from auto_maintainer.domain.agents import AgentEventType, AgentTask

    conversation = AcpConversation(
        AntigravityRuntime(runs_dir=tmp_path),
        AgentTask(kind="review", prompt="x", workdir=tmp_path),
    )
    [event] = conversation._update(
        {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": "Checking the diff"},
        }
    )
    assert event.type == AgentEventType.THINKING and event.text == "Checking the diff"
    assert conversation.current == []


async def test_an_acp_cli_reports_its_models_and_levels_without_a_prompt(
    tmp_path: Path, talking_cli
) -> None:
    from auto_maintainer.agents.adapters.antigravity import AntigravityRuntime

    session = {
        "sessionId": "s1",
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "currentValue": "gemini-4-argon",
                "options": [
                    {"value": "gemini-4-argon", "name": "Gemini 4 Argon"},
                    {"value": "claude-opus-5-5", "name": "Claude Opus 5.5"},
                ],
            },
            {
                "id": "thought_level",
                "category": "thought_level",
                "currentValue": "medium",
                "options": [{"value": v, "name": v} for v in ("low", "medium", "high")],
            },
        ],
    }
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": session}],
            },
            {"wait": '"session/prompt"', "emit": []},
        ]
    )
    runtime = AntigravityRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    choices = await runtime.choices()
    assert choices is not None and choices.source == "cli"
    assert [m.id for m in choices.models] == ["gemini-4-argon", "claude-opus-5-5"]
    assert choices.models[0].name == "Gemini 4 Argon"
    assert choices.default_model == "gemini-4-argon"
    assert choices.efforts == ["low", "medium", "high"]
    assert choices.default_effort == "medium"
    assert await runtime.choices() is choices, "kept for an hour"


async def test_acp_choices_fall_back_to_known_and_flatten_groups(
    tmp_path: Path, talking_cli
) -> None:
    """When an ACP CLI fails to answer ``session/new`` it falls back to its
    adapter's ``known_choices`` (retrying sooner); grouped select options are
    flattened, and missing efforts are filled from ``known_choices``."""
    from auto_maintainer.agents.adapters.antigravity import AntigravityRuntime
    from auto_maintainer.agents.adapters.dsh import DshRuntime
    from auto_maintainer.agents.adapters.pi import PiRuntime

    broken = tmp_path / "broken-agy"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    failed_rt = AntigravityRuntime(binary=str(broken), runs_dir=tmp_path / "runs")
    fallback = await failed_rt.choices()
    assert fallback is not None and fallback.source == "known"
    assert fallback.efforts == ["low", "medium", "high"]
    assert failed_rt.cached_choices() == fallback

    grouped_session = {
        "sessionId": "s2",
        "configOptions": [
            {
                "id": "model",
                "category": "model",
                "currentValue": "gemini-4-argon",
                "options": [
                    {
                        "group": "google",
                        "options": [
                            {"value": "gemini-4-argon", "name": "Gemini 4 Argon"}
                        ],
                    }
                ],
            }
        ],
    }
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": grouped_session}],
            },
            {"wait": '"session/prompt"', "emit": []},
        ]
    )
    rt = AntigravityRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs2")
    merged = await rt.choices()
    assert merged is not None and merged.source == "cli"
    assert [m.id for m in merged.models] == ["gemini-4-argon"]
    assert merged.efforts == ["low", "medium", "high"]

    assert PiRuntime("pi").cached_choices().efforts == [
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]
    assert DshRuntime("dsh").cached_choices().efforts == ["low", "high", "max"]


async def test_a_background_read_only_task_is_not_left_waiting_on_people(
    tmp_path: Path,
) -> None:
    """Triage, scoring, and scheduled reviews have nobody waiting for them: what the
    automatic rules do not settle is denied at once instead of becoming a question
    that holds the run until it expires."""
    from auto_maintainer.agents.adapters.antigravity import AntigravityRuntime
    from auto_maintainer.domain.agents import AgentQuestion

    runtime = AntigravityRuntime(runs_dir=tmp_path / "runs")
    desk = FakeDesk(AgentAnswer(allow=True, by="maria"))
    runtime.questions = desk
    question = AgentQuestion(
        kind=QuestionKind.PERMISSION, title="run", tool="execute", detail="pytest -q"
    )
    background = _task(tmp_path, requested_by=None, kind=TaskKind.EVALUATE)
    answer = await runtime.resolve(background, question)
    assert answer.allow is False and "background" in (answer.message or "")
    assert desk.questions == []
    requested = await runtime.resolve(_task(tmp_path), question)
    assert requested.allow is True and len(desk.questions) == 1


async def test_an_agent_that_stops_on_a_refusal_is_told_to_go_on(
    tmp_path: Path, talking_cli
) -> None:
    """Antigravity ends its turn when a request is refused, waiting for a person; the
    conversation tells it what was refused and to finish without it."""
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    _permission("p1", "execute", "pytest", {"CommandLine": "pytest -q"})
                ],
            },
            {
                "wait": '"p1"',
                "emit": [
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}}
                ],
            },
            {
                "wait": "do not try it again",
                "emit": [
                    _chunk('{"ok": true}'),
                    {"jsonrpc": "2.0", "id": 5, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )
    rt = AntigravityRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    task = _task(tmp_path, output_schema=SCHEMA, requested_by=None)
    _, result = await _run(rt, task)
    assert result.ok and result.structured == {"ok": True}, result.error
    prompts = _sent(cli, "method", "session/prompt")
    assert len(prompts) == 2
    again = prompts[1]["params"]["prompt"][0]["text"]
    assert "pytest -q" in again and "do not try it again" in again


# -- messages from reviewers while the agent works ---------------------------------------


def _thought(text: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "s1",
            "update": {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    }


async def _run_telling(runtime, task, inbox, message: str):
    """Run ``task`` and send ``message`` once the agent is at work."""
    from auto_maintainer.agents.exec import Told

    events, told = [], False
    async for event in runtime.run(task):
        if not told and event.type in (AgentEventType.THINKING, AgentEventType.MESSAGE):
            told = inbox.put(task.job_id, Told(by="maria", text=message))
        events.append(event)
    return events[:-1], events[-1].result, told


async def test_a_message_cancels_an_acp_turn_and_starts_the_next(
    tmp_path: Path, talking_cli
) -> None:
    from auto_maintainer.agents.exec import Inbox

    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {"wait": '"session/prompt"', "emit": [_thought("Reading the diff")]},
            {
                "wait": '"session/cancel"',
                "emit": [
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "cancelled"}}
                ],
            },
            {
                "wait": "check the docs too",
                "emit": [
                    _chunk('{"ok": true}'),
                    {"jsonrpc": "2.0", "id": 5, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )
    inbox = Inbox()
    rt = AntigravityRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    rt.inbox = inbox
    task = _task(tmp_path, output_schema=SCHEMA, job_id="job1", messages=True)
    events, result, told = await _run_telling(rt, task, inbox, "check the docs too")
    assert told and result.ok and result.structured == {"ok": True}, result.error
    prompts = _sent(cli, "method", "session/prompt")
    assert len(prompts) == 2 and prompts[1]["params"]["sessionId"] == "s1"
    assert prompts[1]["params"]["prompt"][0]["text"] == "check the docs too"
    assert any(e.data.get("told_by") == "maria" for e in events)
    assert not inbox.listening("job1"), "the box closes with the run"


async def test_claude_reads_a_message_when_its_turn_ends(
    tmp_path: Path, talking_cli
) -> None:
    from auto_maintainer.agents.exec import Inbox

    first = {**RESULT, "result": '{"ok": false}'}
    cli = talking_cli(
        [
            {
                "wait": '"type": "user"',
                "emit": [
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "text", "text": "Reading"}]},
                    }
                ],
            },
            {"sleep": 0.5, "emit": [first]},
            {"wait": "check the docs too", "emit": [RESULT]},
        ]
    )
    inbox = Inbox()
    rt = ClaudeCodeRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    rt.inbox = inbox
    task = _task(tmp_path, output_schema=SCHEMA, job_id="job1", messages=True)
    _, result, told = await _run_telling(rt, task, inbox, "check the docs too")
    assert told and result.ok and result.structured == {"ok": True}, result.error
    users = _sent(cli, "type", "user")
    assert [u["message"]["content"] for u in users][1:] == ["check the docs too"]


async def test_codex_reads_a_message_when_its_turn_ends(
    tmp_path: Path, talking_cli
) -> None:
    from auto_maintainer.agents.exec import Inbox

    cli = talking_cli(
        [
            {"wait": '"initialize"', "emit": [{"id": 1, "result": {}}]},
            {
                "wait": '"thread/start"',
                "emit": [{"id": 2, "result": {"thread": {"id": "th_steer"}}}],
            },
            {
                "wait": '"turn/start"',
                "emit": [
                    {
                        "method": "item/completed",
                        "params": {
                            "item": {"type": "agentMessage", "text": "Reading the diff"}
                        },
                    }
                ],
            },
            {
                "sleep": 0.4,
                "emit": [
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"status": "completed"}},
                    }
                ],
            },
            {
                "wait": "check the docs too",
                "emit": [
                    {
                        "method": "item/completed",
                        "params": {
                            "item": {"type": "agentMessage", "text": '{"ok": true}'}
                        },
                    },
                    {
                        "method": "turn/completed",
                        "params": {"turn": {"status": "completed"}},
                    },
                ],
            },
        ]
    )
    inbox = Inbox()
    rt = CodexRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    rt.inbox = inbox
    task = _task(tmp_path, output_schema=SCHEMA, job_id="job1", messages=True)
    events, result, told = await _run_telling(rt, task, inbox, "check the docs too")
    assert told and result.ok and result.structured == {"ok": True}, result.error
    turns = _sent(cli, "method", "turn/start")
    assert len(turns) == 2
    assert turns[1]["params"]["threadId"] == "th_steer"
    assert turns[1]["params"]["input"][0]["text"] == "check the docs too"
    assert any(e.data.get("told_by") == "maria" for e in events)
    assert not inbox.listening("job1")


async def test_a_task_that_does_not_listen_takes_no_message(
    tmp_path: Path, talking_cli
) -> None:
    from auto_maintainer.agents.exec import Inbox

    cli = talking_cli(
        [
            {
                "wait": '"type": "user"',
                "emit": [
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "text", "text": "Reading"}]},
                    }
                ],
            },
            {"sleep": 0.3, "emit": [RESULT]},
        ]
    )
    inbox = Inbox()
    rt = ClaudeCodeRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    rt.inbox = inbox
    task = _task(tmp_path, output_schema=SCHEMA, job_id="job1")
    _, result, told = await _run_telling(rt, task, inbox, "check the docs too")
    assert result.ok and not told, "only a task with messages set opens a box"


# -- long prompts and the agent's own question tool ------------------------------------


def test_a_prompt_longer_than_the_cli_takes_points_at_the_whole_task(
    tmp_path: Path,
) -> None:
    from auto_maintainer.agents.acp import AcpConversation
    from auto_maintainer.agents.exec import RunFiles

    runtime = AntigravityRuntime(runs_dir=tmp_path)
    runtime.max_prompt_bytes = 2_000  # type: ignore[misc]
    files = RunFiles.create(tmp_path / "runs", "run_long")
    prompt = "Answer the newest message: run the tests.\n" + "context line\n" * 1_000
    talk = AcpConversation(runtime, _task(tmp_path, prompt=prompt), files)
    talk.session_id = "s1"
    [line] = talk._next_setup()
    sent = json.loads(line)["params"]["prompt"][0]["text"]
    assert len(sent.encode()) <= 2_000 and sent.startswith("Answer the newest message")
    assert str(files.dir / "task.md") in sent
    assert (files.dir / "task.md").read_text() == prompt
    short = AcpConversation(runtime, _task(tmp_path, prompt="Short."), files)
    short.session_id = "s1"
    assert json.loads(short._next_setup()[0])["params"]["prompt"][0]["text"] == "Short."


def test_fitted_prompt_keeps_output_format_and_repair_suffix(tmp_path: Path) -> None:
    """When a long prompt is cut to ``max_prompt_bytes``, a trailing ``## Output format``
    or repair section stays visible so structured runs do not lose their schema."""
    from auto_maintainer.agents.exec import RunFiles
    from auto_maintainer.agents.structured import repair_prompt, schema_instructions

    runtime = AntigravityRuntime(runs_dir=tmp_path)
    runtime.max_prompt_bytes = 2_400  # type: ignore[misc]
    files = RunFiles.create(tmp_path / "runs", "run_schema_long")

    with_schema = (
        "Review this PR.\n" + "diff line\n" * 500 + schema_instructions(SCHEMA)
    )
    sent = runtime.fitted_prompt(with_schema, files)
    assert len(sent.encode()) <= 2_400
    assert sent.startswith("Review this PR.")
    assert str(files.dir / "task.md") in sent
    assert "## Output format" in sent and '"ok"' in sent

    with_repair = (
        "Review this PR.\n"
        + "diff line\n" * 500
        + "\n\n"
        + repair_prompt("missing field ok", "partial prose", SCHEMA)
    )
    sent_repair = runtime.fitted_prompt(with_repair, files)
    assert len(sent_repair.encode()) <= 2_400
    assert "Your previous answer could not be used: missing field ok" in sent_repair
    assert "## Output format" in sent_repair and '"ok"' in sent_repair
    assert (files.dir / "task.md").read_text() == with_repair


async def test_acp_uses_fresh_prompt_when_session_cannot_be_loaded(
    tmp_path: Path, talking_cli
) -> None:
    """When ``resume_session`` is set and the ACP server either lacks ``loadSession``
    or rejects ``session/load``, the new session receives ``fresh_prompt`` rather than
    the contextless continuation/repair prompt."""
    no_load = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "protocolVersion": 1,
                            "agentCapabilities": {"loadSession": False},
                        },
                    }
                ],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s-new"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    _chunk('{"ok": true}'),
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )
    rt = AntigravityRuntime(binary=str(no_load.path), runs_dir=tmp_path / "runs")
    _, result = await _run(
        rt,
        _task(
            tmp_path,
            prompt="Only the repair snippet.",
            resume_session="s-old",
            fresh_prompt="Full task context.\n\nOnly the repair snippet.",
            output_schema=SCHEMA,
        ),
    )
    assert result.ok and result.structured == {"ok": True}
    [prompt] = _sent(no_load, "method", "session/prompt")
    assert prompt["params"]["prompt"][0]["text"].startswith("Full task context.")

    load_err = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "protocolVersion": 1,
                            "agentCapabilities": {"loadSession": True},
                        },
                    }
                ],
            },
            {
                "wait": '"session/load"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "error": {"code": -32602, "message": "session expired"},
                    }
                ],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {"sessionId": "s2"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 4, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    _chunk('{"ok": true}'),
                    {"jsonrpc": "2.0", "id": 5, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )
    rt2 = AntigravityRuntime(binary=str(load_err.path), runs_dir=tmp_path / "runs")
    _, result2 = await _run(
        rt2,
        _task(
            tmp_path,
            prompt="Only the repair snippet.",
            resume_session="s-old",
            fresh_prompt="Full task context.\n\nOnly the repair snippet.",
            output_schema=SCHEMA,
        ),
    )
    assert result2.ok and result2.structured == {"ok": True}
    [prompt2] = _sent(load_err, "method", "session/prompt")
    assert prompt2["params"]["prompt"][0]["text"].startswith("Full task context.")


async def test_a_question_the_agent_asks_with_its_own_tool_reaches_a_person(
    tmp_path: Path, talking_cli
) -> None:
    """Antigravity asks with its own ``ask_question`` tool, which ends its turn; the
    question goes to the desk, even in bypass mode, and the answer starts the next
    turn of the same session."""
    ask = {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "s1",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-1",
                "name": "ask_question",
                "title": "Run ask_question",
                "args": {
                    "questions": [
                        {
                            "question": "Which machine should run it?",
                            "options": ["a800", "none"],
                            "is_multi_select": False,
                        }
                    ]
                },
            },
        },
    }
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    ask,
                    _chunk("Which machine should run it?"),
                    {"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}},
                ],
            },
            {
                "wait": "maria answered your question",
                "emit": [
                    _chunk('{"ok": true}'),
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )
    desk = FakeDesk(AgentAnswer(allow=True, answers={"0": ["a800"]}, by="maria"))
    rt = AntigravityRuntime(
        binary=str(cli.path),
        runs_dir=tmp_path / "runs",
        questions=desk,
        allow_bypass=True,
    )
    task = _task(tmp_path, output_schema=SCHEMA, permissions="bypass")
    _, result = await _run(rt, task)
    assert result.ok and result.structured == {"ok": True}, result.error
    [question] = desk.questions
    assert question.kind == QuestionKind.INPUT and question.asked_for == "maria"
    assert question.inputs[0].options == ["a800", "none"]
    answer = _sent(cli, "method", "session/prompt")[-1]["params"]["prompt"][0]["text"]
    assert "Q: Which machine should run it?\nA: a800" in answer


async def test_a_question_is_withdrawn_when_its_agent_stops_waiting(
    tmp_path: Path, talking_cli
) -> None:
    """The agent's container ends while a person is being asked: the question is
    withdrawn rather than left for an answer nothing would read, and the run fails
    as a crash, not as invalid output that a repair turn would retry blind."""
    ask = {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "s1",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-1",
                "name": "ask_question",
                "args": {"questions": [{"question": "Which scope?", "options": ["a"]}]},
            },
        },
    }
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    ask,
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
            {"sleep": 0.3, "die": True},
        ]
    )

    class SlowDesk:
        def __init__(self) -> None:
            self.withdrawn = False

        async def ask(self, question: Any, timeout_seconds: float) -> Any:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.withdrawn = True
                raise

    desk = SlowDesk()
    rt = AntigravityRuntime(
        binary=str(cli.path), runs_dir=tmp_path / "runs", questions=desk
    )
    _, result = await _run(rt, _task(tmp_path, output_schema=SCHEMA))
    assert desk.withdrawn, "the question is withdrawn from the desk"
    assert not result.ok and result.error_kind == "crash"
    assert "stopped while it waited for an answer to: Which scope?" in result.error


def _replayed(text: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": "s0",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    }


async def test_an_acp_agent_resumes_its_session_after_a_restart(
    tmp_path: Path, talking_cli
) -> None:
    """A job that a restart cut off runs again with the agent's own session: the
    ACP server loads it (replaying its history, which is not this run's work) and
    the prompt continues it."""
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "protocolVersion": 1,
                            "agentCapabilities": {"loadSession": True},
                        },
                    }
                ],
            },
            {
                "wait": '"session/load"',
                "emit": [
                    _replayed("Installing the environment, as before the restart."),
                    {"jsonrpc": "2.0", "id": 2, "result": {}},
                ],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    _replayed('{"ok": true}'),
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )
    rt = AntigravityRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    events, result = await _run(
        rt, _task(tmp_path, output_schema=SCHEMA, resume_session="s0")
    )
    assert result.ok and result.structured == {"ok": True} and result.session == "s0"
    [load] = _sent(cli, "method", "session/load")
    assert load["params"]["sessionId"] == "s0"
    assert not _sent(cli, "method", "session/new")
    texts = " ".join(e.text for e in events)
    assert "as before the restart" not in texts, "the replayed history is not reported"
    assert [e.data["session"] for e in events if e.type == "session"] == ["s0"]


async def test_an_acp_session_that_cannot_load_starts_afresh(
    tmp_path: Path, talking_cli
) -> None:
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "protocolVersion": 1,
                            "agentCapabilities": {"loadSession": True},
                        },
                    }
                ],
            },
            {
                "wait": '"session/load"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "error": {"code": -32602, "message": "no such session"},
                    }
                ],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 4, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    _replayed('{"ok": true}'),
                    {"jsonrpc": "2.0", "id": 5, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )
    rt = AntigravityRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    events, result = await _run(
        rt, _task(tmp_path, output_schema=SCHEMA, resume_session="s0")
    )
    assert result.ok and result.session == "s1"
    assert any("could not be resumed" in e.text for e in events)
    [prompt] = _sent(cli, "method", "session/prompt")
    assert prompt["params"]["prompt"][0]["text"].startswith("Review it."), (
        "the fresh session gets the whole task"
    )


async def test_acp_waits_for_background_subagent_wakeup(tmp_path: Path) -> None:
    """When an ACP agent (such as Antigravity) returns ``end_turn`` while waiting
    for a background ``invoke_subagent``, the runtime keeps stdin open until the
    asynchronous ``session/update`` wakeup streams the final report and settles."""
    import sys

    from auto_maintainer.agents.acp import (
        AcpConversation,
        AcpRuntime,
        _waiting_on_background,
    )
    from auto_maintainer.agents.exec import RunFiles

    assert _waiting_on_background(
        "Waiting for the independent GPU reproduction run (abc) to complete before finalizing the review."
    )
    assert _waiting_on_background(
        "I've launched the `research` subagent (conversation://123) and am waiting for its reply."
    )
    assert _waiting_on_background("")
    assert not _waiting_on_background(
        "# PR Review\n\nFound a deadlock where worker is waiting for a lock.\n\n## Verdict\nRequest changes."
    )

    script = tmp_path / "fake_acp.py"
    script.write_text(
        """
import json, sys, time

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        emit({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc1",
            "title": "Run invoke_subagent",
            "kind": "other",
        }}})
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc1",
            "status": "completed",
        }}})
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Waiting for the GPU reproduction subagent to finish before finalizing the review."},
        }}})
        emit({"jsonrpc": "2.0", "id": mid, "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 100, "outputTokens": 20},
        }})
        time.sleep(0.15)
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc2",
            "title": "Read log",
            "kind": "read",
        }}})
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "tc2",
            "status": "completed",
        }}})
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "# Final PR Review\\n\\nConfirmed 10 bugs and GPU reproduction."},
        }}})
""",
        encoding="utf-8",
    )

    class _FakeAcp(AcpRuntime):
        name = "fake_acp"

        def acp_argv(self, task: AgentTask, files: RunFiles, binary: str) -> list[str]:
            return [binary, str(script)]

        def conversation(self, task: AgentTask, files: RunFiles):
            return AcpConversation(self, task, files, wakeup_settle=0.25)

    rt = _FakeAcp(binary=sys.executable, runs_dir=tmp_path / "runs")
    events, result = await _run(rt, _task(tmp_path))
    assert result.ok is True
    assert "# Final PR Review" in result.text
    assert "Confirmed 10 bugs and GPU reproduction." in result.text
    assert result.usage.input_tokens == 100
    assert any("waiting for background subagent" in e.text for e in events)


async def test_acp_shell_tool_mentioning_schedule_does_not_await_wakeup(
    tmp_path: Path, talking_cli
) -> None:
    """A shell or file ``tool_call`` whose title mentions ``schedule`` or ``subagent``
    is not a background subagent launch, and ending a turn while waiting on a shell
    command finishes the turn instead of hanging in ``awaiting_wakeup``."""
    from auto_maintainer.agents.acp import _is_background_tool, _waiting_on_background

    assert _is_background_tool({"title": "Run invoke_subagent", "kind": "other"})
    assert _is_background_tool({"name": "run_workflow", "kind": "other"})
    assert _is_background_tool(
        {"name": "swarm", "args": {"action": "add"}, "kind": "other"}
    )
    assert not _is_background_tool(
        {"name": "swarm", "args": {"action": "status"}, "kind": "other"}
    )
    assert not _is_background_tool(
        {
            "title": "Run uv run pytest -q tests/test_merge_schedule.py",
            "kind": "execute",
        }
    )
    assert not _is_background_tool(
        {"title": "tests/test_merge_schedule.py", "kind": "other"}
    )
    assert not _is_background_tool(
        {"name": "read_file", "title": "Read tests/test_subagent.py", "kind": "read"}
    )
    assert not _waiting_on_background(
        "I am waiting for the formatting, lint, and test command to finish."
    )

    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc1",
                                "title": "Run uv run pytest -q tests/test_merge_schedule.py",
                                "kind": "execute",
                            },
                        },
                    },
                    _chunk(
                        "I am waiting for the formatting, lint, and test command to finish."
                    ),
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )
    rt = AntigravityRuntime(binary=str(cli.path), runs_dir=tmp_path / "runs")
    events, result = await _run(rt, _task(tmp_path, timeout_seconds=2))
    assert result.ok, result.error
    assert "waiting for the formatting" in result.text
    assert not any("waiting for background subagent" in e.text for e in events)


async def test_acp_awaiting_wakeup_times_out_and_prompts_when_no_wakeup_arrives(
    tmp_path: Path, talking_cli
) -> None:
    """When ``awaiting_wakeup`` is entered with ``wakeup_spoke=False`` and the ACP
    server never pushes an async wakeup notification, ``idle_timeout`` bounds the
    wait and ``on_idle`` prompts the agent to continue instead of hanging until the
    full task timeout."""
    from auto_maintainer.agents.acp import MAX_CONTINUATIONS, AcpConversation
    from auto_maintainer.agents.exec import RunFiles

    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc1",
                                "title": "Run invoke_subagent",
                                "kind": "other",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "tc1",
                                "status": "completed",
                            },
                        },
                    },
                    _chunk("Waiting for the research subagent to reply."),
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
            {
                "wait": "No background wakeup arrived",
                "emit": [
                    _chunk('{"ok": true}'),
                    {"jsonrpc": "2.0", "id": 5, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )

    class _ShortWakeupAntigravity(AntigravityRuntime):
        def conversation(self, task: AgentTask, files: RunFiles):
            return AcpConversation(
                self, task, files, wakeup_settle=0.1, wakeup_timeout=0.15
            )

    rt = _ShortWakeupAntigravity(binary=str(cli.path), runs_dir=tmp_path / "runs")
    events, result = await _run(
        rt, _task(tmp_path, output_schema=SCHEMA, timeout_seconds=5)
    )
    assert result.ok and result.structured == {"ok": True}, result.error
    assert any("no background wakeup arrived" in e.text for e in events)

    # Once continuations are exhausted, on_idle ends the session rather than looping.
    conv = AcpConversation(rt, _task(tmp_path), wakeup_settle=0.1, wakeup_timeout=0.15)
    conv.awaiting_wakeup = True
    conv.wakeup_spoke = False
    conv.continuations = MAX_CONTINUATIONS
    conv.last_message = "partial report"
    assert conv.idle_timeout() == 0.15
    step = conv.on_idle()
    assert step.done is True and not conv.awaiting_wakeup


async def test_claude_waits_for_background_subagents_before_finishing(
    tmp_path: Path,
) -> None:
    """When Claude Code launches background subagents and ends a turn saying it is
    waiting for their results (seen on ``job_3ab05dfc4197429c``), ``ClaudeConversation``
    keeps standard input open instead of treating that interim message as the final
    report."""
    import sys

    from auto_maintainer.agents.adapters import waiting_on_background
    from auto_maintainer.agents.adapters.claude_code import ClaudeConversation
    from auto_maintainer.agents.exec import RunFiles

    interim = (
        "The reproduction agent and the shared-layer audit are both still running. "
        "I'll wait for their results before writing the review."
    )
    assert waiting_on_background(interim)

    script = tmp_path / "fake_claude.py"
    script.write_text(
        f"""
import json, sys, time

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    if msg.get("type") == "control_request":
        emit({{"type": "control_response", "response": {{"subtype": "success", "request_id": msg["request_id"], "response": {{}}}}}})
    elif msg.get("type") == "user":
        emit({{"type": "system", "subtype": "init", "session_id": "s-bg"}})
        emit({{"type": "assistant", "message": {{"content": [
            {{"type": "tool_use", "id": "t1", "name": "Agent", "input": {{"description": "repro", "run_in_background": True}}}},
            {{"type": "tool_use", "id": "t2", "name": "Agent", "input": {{"description": "audit", "run_in_background": True}}}}
        ]}}}})
        emit({{"type": "system", "subtype": "task_started", "task_id": "bg1"}})
        emit({{"type": "system", "subtype": "task_started", "task_id": "bg2"}})
        emit({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": {interim!r}}}]}}}})
        emit({{"type": "result", "subtype": "success", "is_error": False, "result": {interim!r}, "session_id": "s-bg"}})
        time.sleep(0.1)
        emit({{"type": "system", "subtype": "task_notification", "task_id": "bg1"}})
        emit({{"type": "system", "subtype": "task_notification", "task_id": "bg2"}})
        emit({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "# Complete Review\\n\\nAll subagent findings included."}}]}}}})
        emit({{"type": "result", "subtype": "success", "is_error": False, "result": "# Complete Review\\n\\nAll subagent findings included.", "session_id": "s-bg"}})
        break
""",
        encoding="utf-8",
    )

    class _FakeClaude(ClaudeCodeRuntime):
        def build_invocation(self, task: AgentTask, files: RunFiles, binary: str):
            from auto_maintainer.agents.exec import Invocation

            return Invocation(argv=[binary, str(script)])

        def conversation(self, task: AgentTask, files: RunFiles):
            return ClaudeConversation(self, task, wakeup_settle=0.2, wakeup_timeout=0.5)

    rt = _FakeClaude(binary=sys.executable, runs_dir=tmp_path / "runs")
    events, result = await _run(rt, _task(tmp_path))
    assert result.ok, result.error
    assert "# Complete Review" in result.text
    assert "All subagent findings included." in result.text
    assert any("waiting for background subagent" in e.text for e in events)


async def test_claude_prompts_continuation_after_task_notification_if_idle(
    tmp_path: Path, talking_cli
) -> None:
    """If Claude Code emits ``task_notification`` for all tracked tasks but does not
    start a follow-up turn automatically, ``on_idle`` prompts it to collect results
    and finish."""
    from auto_maintainer.agents.adapters.claude_code import ClaudeConversation
    from auto_maintainer.agents.exec import RunFiles

    interim = (
        "The reproduction agent is still running. "
        "I'll wait for its results before writing the review."
    )
    cli = talking_cli(
        [
            {
                "wait": '"type": "user"',
                "emit": [
                    {"type": "system", "subtype": "init", "session_id": "s-bg2"},
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "t1",
                                    "name": "Agent",
                                    "input": {"run_in_background": True},
                                }
                            ]
                        },
                    },
                    {"type": "system", "subtype": "task_started", "task_id": "bg1"},
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": interim,
                        "session_id": "s-bg2",
                    },
                    {
                        "type": "system",
                        "subtype": "task_notification",
                        "task_id": "bg1",
                    },
                ],
            },
            {
                "wait": "Check the status and results",
                "emit": [
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "# Final Review\n\nCollected background result.",
                        "session_id": "s-bg2",
                    }
                ],
            },
        ]
    )

    class _ShortClaude(ClaudeCodeRuntime):
        def conversation(self, task: AgentTask, files: RunFiles):
            return ClaudeConversation(self, task, wakeup_settle=0.1, wakeup_timeout=0.5)

    rt = _ShortClaude(binary=str(cli.path), runs_dir=tmp_path / "runs")
    events, result = await _run(rt, _task(tmp_path, timeout_seconds=5))
    assert result.ok, result.error
    assert "# Final Review" in result.text
    assert any("background subagent finished" in e.text for e in events)


async def test_acp_handles_schedule_and_multiple_polling_turns_for_subagents(
    tmp_path: Path,
) -> None:
    """When an ACP agent (such as Antigravity on ``job_0f6e4bf16c7f41d6``) launches
    subagents and spends multiple ``schedule``/polling turns waiting for them,
    ``AcpConversation`` stays alive across every polling turn until the final report."""
    import sys

    from auto_maintainer.agents.acp import (
        AcpConversation,
        AcpRuntime,
        _is_background_tool,
    )
    from auto_maintainer.agents.exec import RunFiles

    assert _is_background_tool({"name": "schedule", "kind": "other"})
    assert _is_background_tool({"title": "Run schedule", "kind": "other"})

    script = tmp_path / "fake_acp_poll.py"
    script.write_text(
        """
import json, sys, time

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        emit({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        emit({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s-poll"}})
    elif method == "session/prompt":
        # Turn 1: launch 1 subagent and schedule a timer, then yield.
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call", "toolCallId": "tc1",
            "name": "invoke_subagent", "kind": "other",
        }}})
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "tc1", "status": "completed",
        }}})
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Waiting for the subagent to finish."},
        }}})
        emit({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})

        # Polling wake 1: subagent still running, sets a schedule timer.
        time.sleep(0.08)
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call", "toolCallId": "tc2",
            "name": "schedule", "kind": "other",
        }}})
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "tc2", "status": "completed",
        }}})
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Subagent is still running; I'll wait for the timer check."},
        }}})

        # Polling wake 2 (after settle): still running, no new invoke_subagent.
        time.sleep(0.22)
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "Still running; waiting on the subagent's results before writing the review."},
        }}})

        # Final wake: subagent completes and writes the review.
        time.sleep(0.22)
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "# Complete Architecture Review\\n\\nAll subagents completed."},
        }}})
""",
        encoding="utf-8",
    )

    class _FakePollAcp(AcpRuntime):
        name = "fake_poll_acp"

        def acp_argv(self, task: AgentTask, files: RunFiles, binary: str) -> list[str]:
            return [binary, str(script)]

        def conversation(self, task: AgentTask, files: RunFiles):
            return AcpConversation(
                self, task, files, wakeup_settle=0.15, wakeup_timeout=1.0
            )

    rt = _FakePollAcp(binary=sys.executable, runs_dir=tmp_path / "runs")
    _, result = await _run(rt, _task(tmp_path, timeout_seconds=5))
    assert result.ok, result.error
    assert "# Complete Architecture Review" in result.text
    assert "All subagents completed." in result.text


def test_waiting_on_background_rejects_completed_reports_and_ci_prose() -> None:
    """Completed reports (multi-section, long, JSON) and CI/PR-status prose are
    not mistaken for an active background yield, while short active yields match."""
    from auto_maintainer.agents.adapters import waiting_on_background

    # Multi-section review report whose final paragraph mentions CI waiting and a
    # completed fresh-agent pass.
    completed_report = (
        "# PR Review\n\n"
        "## Summary\n"
        "Looks good overall with two minor findings.\n\n"
        "## Verification\n"
        "Simulator CI failed waiting for `run-ci` label; "
        "fresh-agent docs readability pass completed."
    )
    assert not waiting_on_background(completed_report)

    # Short single-paragraph CI/PR-status prose (no headings).
    assert not waiting_on_background(
        "Simulator CI failed waiting for run-ci label; "
        "fresh-agent docs readability pass completed."
    )
    assert not waiting_on_background(
        "Subagent docs readability pass completed. "
        "Simulator CI failed waiting for run-ci label."
    )
    assert not waiting_on_background(
        "The GitHub Actions workflow is still running and waiting for the run-ci label."
    )
    assert not waiting_on_background(
        "Waiting for the PR author's reply before merging."
    )

    # Long completed report without markdown headings.
    long_report = (
        "Detailed review finding. " * 60
        + "\n\nWaiting for the subagent to finish before finalizing."
    )
    assert not waiting_on_background(long_report)

    # Structured JSON output (raw or fenced).
    assert not waiting_on_background(
        '{"summary": "Waiting for subagent reply", "verdict": "comment"}'
    )
    assert not waiting_on_background(
        'Result:\n```json\n{"summary": "Waiting for subagent reply"}\n```'
    )

    # Legitimate short yields still match, including CI-modified subagent names
    # and cross-clause pronoun waits.
    assert waiting_on_background("Waiting for the review subagent to finish.")
    assert waiting_on_background("Waiting for the CI reproduction subagent to finish.")
    assert waiting_on_background(
        "Simulator CI is waiting for run-ci label. "
        "Meanwhile, waiting for the GPU reproduction subagent to finish."
    )
    assert waiting_on_background(
        "I launched the research subagent (conversation://123). "
        "Waiting for it to finish."
    )


async def test_acp_completed_report_with_ci_prose_does_not_stall_in_wakeup(
    tmp_path: Path, talking_cli
) -> None:
    """A turn that launched a background subagent and finishes with a completed
    report mentioning CI waiting ends at once instead of entering ``awaiting_wakeup``."""
    from auto_maintainer.agents.acp import AcpConversation
    from auto_maintainer.agents.exec import RunFiles

    report = (
        "# PR Review\n\n"
        "## Findings\n"
        "No blocking issues found.\n\n"
        "## Verification\n"
        "Simulator CI failed waiting for run-ci label; "
        "fresh-agent docs readability pass completed."
    )
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc1",
                                "title": "Run invoke_subagent",
                                "kind": "other",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "tc1",
                                "status": "completed",
                            },
                        },
                    },
                    _chunk(report),
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )

    class _LongWakeupAntigravity(AntigravityRuntime):
        def conversation(self, task: AgentTask, files: RunFiles):
            return AcpConversation(
                self, task, files, wakeup_settle=30.0, wakeup_timeout=600.0
            )

    rt = _LongWakeupAntigravity(binary=str(cli.path), runs_dir=tmp_path / "runs")
    events, result = await _run(rt, _task(tmp_path, timeout_seconds=3))
    assert result.ok, result.error
    assert "fresh-agent docs readability pass completed" in result.text
    assert not any("waiting for background subagent" in e.text for e in events)


async def test_acp_wakeup_continue_does_not_loop_without_new_background_task(
    tmp_path: Path, talking_cli
) -> None:
    """After ``WAKEUP_CONTINUE``, ending a turn that launched no new background
    tool finishes immediately rather than re-entering a 600s wakeup wait; launching
    a new background tool on the continuation turn still enters wakeup wait."""
    from auto_maintainer.agents.acp import AcpConversation
    from auto_maintainer.agents.exec import RunFiles

    # Case 1: continuation launches no new background tool, even if its reply
    # still mentions waiting on a subagent -> finishes immediately.
    cli = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s1"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc1",
                                "title": "Run invoke_subagent",
                                "kind": "other",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "tc1",
                                "status": "completed",
                            },
                        },
                    },
                    _chunk("Waiting for the research subagent to reply."),
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
            {
                "wait": "No background wakeup arrived",
                "emit": [
                    _chunk("Waiting for the research subagent to reply."),
                    {"jsonrpc": "2.0", "id": 5, "result": {"stopReason": "end_turn"}},
                ],
            },
        ]
    )

    class _ShortWakeupAntigravity(AntigravityRuntime):
        def conversation(self, task: AgentTask, files: RunFiles):
            return AcpConversation(
                self, task, files, wakeup_settle=0.1, wakeup_timeout=0.15
            )

    rt = _ShortWakeupAntigravity(binary=str(cli.path), runs_dir=tmp_path / "runs")
    events, result = await _run(rt, _task(tmp_path, timeout_seconds=5))
    assert result.ok, result.error
    assert sum(1 for e in events if "no background wakeup arrived" in e.text) == 1, (
        "must not loop wakeup waits across continuations without a new background launch"
    )
    assert sum(1 for e in events if "waiting for background subagent" in e.text) == 1

    # Case 2: continuation launches a new ``schedule`` tool and yields -> still
    # enters wakeup wait and collects the async wakeup reply.
    cli2 = talking_cli(
        [
            {
                "wait": '"initialize"',
                "emit": [{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}],
            },
            {
                "wait": '"session/new"',
                "emit": [{"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "s2"}}],
            },
            {
                "wait": '"session/set_mode"',
                "emit": [{"jsonrpc": "2.0", "id": 3, "result": {}}],
            },
            {
                "wait": '"session/prompt"',
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s2",
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc1",
                                "name": "invoke_subagent",
                                "kind": "other",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s2",
                            "update": {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "tc1",
                                "status": "completed",
                            },
                        },
                    },
                    _chunk("Waiting for the research subagent to reply."),
                    {"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}},
                ],
            },
            {
                "wait": "No background wakeup arrived",
                "emit": [
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s2",
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "tc2",
                                "name": "schedule",
                                "kind": "other",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s2",
                            "update": {
                                "sessionUpdate": "tool_call_update",
                                "toolCallId": "tc2",
                                "status": "completed",
                            },
                        },
                    },
                    _chunk("Subagent is still running; I'll wait for the timer check."),
                    {"jsonrpc": "2.0", "id": 5, "result": {"stopReason": "end_turn"}},
                    _chunk("# Final Review\n\nCollected after timer."),
                ],
            },
        ]
    )

    rt2 = _ShortWakeupAntigravity(binary=str(cli2.path), runs_dir=tmp_path / "runs2")
    events2, result2 = await _run(rt2, _task(tmp_path, timeout_seconds=5))
    assert result2.ok, result2.error
    assert "Collected after timer." in result2.text
    assert sum(1 for e in events2 if "waiting for background subagent" in e.text) == 2
