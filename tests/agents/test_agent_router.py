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

"""AgentRouter: fallback, breakers, budgets, structured output and repair."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel

from auto_maintainer.agents.adapters.generic import GenericRuntime
from auto_maintainer.agents.registry import Budget
from auto_maintainer.agents.router import AgentRouter
from auto_maintainer.agents.scripted import ScriptedAgentRuntime
from auto_maintainer.domain.agents import AgentResult, AgentTask, Capabilities, TaskKind
from auto_maintainer.domain.clock import FixedClock
from auto_maintainer.domain.profile import Route
from auto_maintainer.domain.records import AgentRunRecord


class Verdict(BaseModel):
    ok: bool
    note: str = ""


def _task(**kw: object) -> AgentTask:
    data: dict[str, object] = {
        "kind": TaskKind.REVIEW,
        "prompt": "Judge it.",
        "workdir": Path("/tmp"),
        "repo": "o/r",
    }
    data.update(kw)
    return AgentTask.model_validate(data)


def _fail(kind: str) -> AgentResult:
    return AgentResult(runtime="x", ok=False, error=f"{kind} failure", error_kind=kind)  # type: ignore[arg-type]


def _ok(
    text: str = "", structured: dict | None = None, session: str | None = None
) -> AgentResult:
    return AgentResult(
        runtime="x", ok=True, text=text, structured=structured, session=session
    )


def _router(
    *runtimes: ScriptedAgentRuntime, **kw: object
) -> tuple[AgentRouter, list[AgentRunRecord]]:
    records: list[AgentRunRecord] = []

    async def record(run: AgentRunRecord) -> None:
        records.append(run)

    router = AgentRouter({r.name: r for r in runtimes}, record_run=record, **kw)  # type: ignore[arg-type]
    return router, records


async def test_falls_back_and_records_every_attempt() -> None:
    a = ScriptedAgentRuntime("a", [_fail("auth")])
    b = ScriptedAgentRuntime("b", [{"ok": True}])
    router, records = _router(a, b)
    result = await router.run(_task(), Route(primary="a", fallback=["b"]), Verdict)
    assert (
        result.ok
        and result.runtime == "b"
        and result.structured == {"ok": True, "note": ""}
    )
    assert [r.runtime for r in records] == ["a", "b"] and [r.ok for r in records] == [
        False,
        True,
    ]
    assert records[0].repo == "o/r" and records[0].task_kind == "review"


async def test_skips_a_cli_that_is_not_installed_without_opening_its_breaker(
    tmp_path: Path,
) -> None:
    cli = tmp_path / "bin" / "agent-cli"
    missing = GenericRuntime(
        "missing", command=[str(cli), "{prompt}"], runs_dir=tmp_path / "runs"
    )
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, records = _router(missing, b)  # type: ignore[arg-type]
    route = Route(primary="missing", fallback=["b"])
    assert (await router.run(_task(), route, Verdict)).runtime == "b"
    assert [r.runtime for r in records] == ["b"], "no attempt on a missing CLI"
    assert "missing" not in router.breakers

    alone = await router.run(_task(), Route(primary="missing"), Verdict)
    assert not alone.ok and "missing: not installed" in (alone.error or "")

    cli.parent.mkdir()
    cli.write_text("#!/bin/sh\necho '{\"ok\": true}'\n", encoding="utf-8")
    cli.chmod(0o755)
    assert (await router.run(_task(), route, Verdict)).runtime == "missing"


async def test_model_applies_to_primary_only_effort_and_timeout_to_all() -> None:
    a = ScriptedAgentRuntime("a", [_fail("crash")])
    b = ScriptedAgentRuntime("b", [{"ok": True}])
    router, _ = _router(a, b)
    await router.run(
        _task(),
        Route(
            primary="a", fallback=["b"], model="big", effort="high", timeout_seconds=60
        ),
        Verdict,
    )
    assert a.tasks[0].model == "big" and b.tasks[0].model is None
    assert a.tasks[0].effort == b.tasks[0].effort == "high"
    assert b.tasks[0].timeout_seconds == 60


async def test_a_quick_task_stays_quick_whatever_its_route_says() -> None:
    a = ScriptedAgentRuntime("a", [{"ok": True}])
    a.effort = "high"  # type: ignore[attr-defined]
    router, _ = _router(a)
    route = Route(primary="a", effort="high", timeout_seconds=3600)
    await router.run(_task(budget="quick"), route, Verdict)
    assert (a.tasks[0].effort, a.tasks[0].timeout_seconds) == ("low", 300)


async def test_breaker_opens_on_quota_and_closes_after_cooldown() -> None:
    clock = FixedClock()
    a = ScriptedAgentRuntime("a", [_fail("quota")], default={"ok": True})
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, _ = _router(a, b, clock=clock, cooldown_seconds=600)
    route = Route(primary="a", fallback=["b"])
    assert (await router.run(_task(), route, Verdict)).runtime == "b"
    assert (await router.run(_task(), route, Verdict)).runtime == "b"
    assert len(a.tasks) == 1
    clock.advance(seconds=601)
    assert (await router.run(_task(), route, Verdict)).runtime == "a"


async def test_repair_resumes_the_session_when_supported() -> None:
    a = ScriptedAgentRuntime(
        "a",
        [_ok(text="not json", session="s-1"), _ok(text='```json\n{"ok": false}\n```')],
    )
    router, records = _router(a)
    result = await router.run(_task(), Route(primary="a"), Verdict)
    assert result.ok and result.structured == {"ok": False, "note": ""}
    repair = a.tasks[1]
    assert repair.resume_session == "s-1" and "could not be used" in repair.prompt
    assert repair.id.endswith("-repair") and len(records) == 2


async def test_a_session_the_cli_cannot_take_up_runs_afresh_on_the_same_agent() -> None:
    """A conversation resumes the session its work ended in; when the CLI cannot
    take it up, the same agent answers from the whole prompt before any other."""
    a = ScriptedAgentRuntime("a", [_fail("other"), {"ok": True}])
    b = ScriptedAgentRuntime("b", [{"ok": True}])
    router, _ = _router(a, b)
    task = _task(prompt="Go on.", resume_session="s-gone", fresh_prompt="Judge it.")
    result = await router.run(task, Route(primary="a", fallback=["b"]), Verdict)
    assert result.ok and result.runtime == "a" and not b.tasks
    resumed, fresh = a.tasks
    assert resumed.resume_session == "s-gone" and resumed.prompt == "Go on."
    assert fresh.resume_session is None and fresh.prompt == "Judge it."
    # Without a prompt to start afresh from, the route's next agent answers.
    a2 = ScriptedAgentRuntime("a", [_fail("other")])
    b2 = ScriptedAgentRuntime("b", [{"ok": True}])
    router, _ = _router(a2, b2)
    plain = _task(resume_session="s-gone")
    result = await router.run(plain, Route(primary="a", fallback=["b"]), Verdict)
    assert result.runtime == "b" and len(a2.tasks) == 1


async def test_repair_starts_fresh_without_sessions() -> None:
    caps = Capabilities(schema_flag=False, sessions=False)
    a = ScriptedAgentRuntime(
        "a", [_ok(text='{"ok": "maybe"}'), _ok(text='{"ok": true}')], capabilities=caps
    )
    router, _ = _router(a)
    result = await router.run(_task(), Route(primary="a"), Verdict)
    assert result.ok
    first, second = a.tasks
    assert (
        "## Output format" in first.prompt
    )  # no schema flag: instructions in the prompt
    assert second.resume_session is None and second.prompt.startswith("Judge it.")
    assert "could not be used" in second.prompt


async def test_two_invalid_answers_fall_back_and_open_the_breaker() -> None:
    clock = FixedClock()
    a = ScriptedAgentRuntime(
        "a", [_ok(text="nope"), _ok(text="still nope")], default={"ok": True}
    )
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, _ = _router(a, b, clock=clock)
    route = Route(primary="a", fallback=["b"])
    result = await router.run(_task(), route, Verdict)
    assert result.ok and result.runtime == "b"
    await router.run(_task(), route, Verdict)
    assert len(a.tasks) == 2  # skipped while the breaker is open
    other = await router.run(_task(kind=TaskKind.TRIAGE), route, Verdict)
    assert other.runtime == "a", "invalid answers pause only that kind of task"


async def test_schema_flag_runtimes_get_the_schema_not_instructions() -> None:
    a = ScriptedAgentRuntime("a", [{"ok": True}])
    router, _ = _router(a)
    await router.run(_task(), Route(primary="a"), Verdict)
    assert a.tasks[0].output_schema == Verdict.model_json_schema()
    assert "## Output format" not in a.tasks[0].prompt


async def test_budget_skips_a_runtime() -> None:
    async def usage(name: str) -> tuple[int, float]:
        return (5, 1.0) if name == "a" else (0, 0.0)

    a = ScriptedAgentRuntime("a", default={"ok": True})
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, _ = _router(a, b, budgets={"a": Budget(daily_runs=5)}, usage_today=usage)
    result = await router.run(_task(), Route(primary="a", fallback=["b"]), Verdict)
    assert result.runtime == "b" and not a.tasks


async def test_nothing_usable_explains_why() -> None:
    a = ScriptedAgentRuntime("a")
    router, _ = _router(a, disabled=["a"])
    result = await router.run(_task(), Route(primary="a", fallback=["ghost"]), Verdict)
    assert (
        not result.ok
        and "a: disabled" in (result.error or "")
        and "ghost: not configured" in (result.error or "")
    )


async def test_without_a_model_the_result_passes_through() -> None:
    a = ScriptedAgentRuntime("a", [_ok(text="plain answer")])
    router, _ = _router(a)
    result = await router.run(_task(), Route(primary="a"))
    assert result.ok and result.text == "plain answer" and result.structured is None


async def test_adapter_exceptions_become_crash_results() -> None:
    def boom(task: AgentTask) -> AgentResult:
        raise RuntimeError("adapter bug")

    a = ScriptedAgentRuntime("a", [boom])
    router, records = _router(a)
    result = await router.run(_task(), Route(primary="a"), Verdict)
    assert not result.ok and result.error_kind == "crash" and records[0].ok is False


async def test_health_reports_breakers() -> None:
    a = ScriptedAgentRuntime("a", [_fail("crash")])
    router, _ = _router(a)
    await router.run(_task(), Route(primary="a"), Verdict)
    [health] = await router.health()
    assert health.available and "circuit open" in health.detail


@pytest.mark.parametrize("kind", ["auth", "quota", "crash"])
async def test_breaking_failures_open_immediately(kind: str) -> None:
    a = ScriptedAgentRuntime("a", [_fail(kind)], default={"ok": True})
    router, _ = _router(a)
    await router.run(_task(), Route(primary="a"), Verdict)
    second = await router.run(_task(), Route(primary="a"), Verdict)
    assert not second.ok and "circuit open" in (second.error or "")


async def test_transient_failure_falls_back_without_opening_breaker() -> None:
    """A per-session / transient error (e.g. Antigravity executor state glitch)
    falls back to other runtimes when available, but never opens a global circuit
    breaker that would block unrelated conversations."""
    a = ScriptedAgentRuntime("a", [_fail("transient")], default={"ok": True})
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, _ = _router(a, b)
    first = await router.run(_task(), Route(primary="a", fallback=["b"]), Verdict)
    assert first.ok and first.runtime == "b"
    assert "a" not in router.breakers
    # A subsequent unrelated task on `a` runs immediately instead of seeing circuit open.
    second = await router.run(_task(), Route(primary="a"), Verdict)
    assert second.ok and second.runtime == "a"


async def test_sole_runtime_crash_uses_short_cooldown() -> None:
    """When the sole usable runtime crashes, cap its circuit breaker to a short
    cool-down (60s) instead of locking out the whole service for 30 minutes."""
    clock = FixedClock()
    a = ScriptedAgentRuntime("a", [_fail("crash")], default={"ok": True})
    router, _ = _router(a, clock=clock, cooldown_seconds=1800)
    await router.run(_task(), Route(primary="a"), Verdict)
    immediate = await router.run(_task(), Route(primary="a"), Verdict)
    assert not immediate.ok and "circuit open (crash)" in (immediate.error or "")
    clock.advance(seconds=61)
    recovered = await router.run(_task(), Route(primary="a"), Verdict)
    assert recovered.ok and recovered.runtime == "a"


async def test_a_timeout_pauses_only_its_kind_of_task() -> None:
    a = ScriptedAgentRuntime("a", [_fail("timeout")], default={"ok": True})
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, _ = _router(a, b)
    long = _task(kind=TaskKind.REPRODUCE)
    first = await router.run(long, Route(primary="a", fallback=["b"]), Verdict)
    assert first.ok and first.runtime == "b"
    again = await router.run(long, Route(primary="a"), Verdict)
    assert not again.ok and "circuit open (timeout)" in (again.error or "")
    review = await router.run(_task(), Route(primary="a"), Verdict)
    assert review.ok, "a reproduction that ran out of time leaves reviews running"


async def test_timeout_without_usable_fallback_does_not_open_breaker() -> None:
    """When the primary runtime times out and no fallback is usable, do not open a
    timeout breaker that would lock out the sole usable runtime."""
    a = ScriptedAgentRuntime("a", [_fail("timeout")], default={"ok": True})
    b = ScriptedAgentRuntime("b", default={"ok": True})
    c = ScriptedAgentRuntime("c", default={"ok": True})
    router, records = _router(a, b, c, disabled=["c"])

    async def check(name: str) -> bool | None:
        return name == "a"

    router.signed_in_check = check
    route = Route(primary="a", fallback=["b", "c"])
    long = _task(kind=TaskKind.REPRODUCE)
    first = await router.run(long, route, Verdict)
    assert not first.ok and first.error_kind == "timeout"
    assert [r.runtime for r in records] == ["a"] and not b.tasks and not c.tasks
    assert ("a", "reproduce") not in router.output_breakers
    second = await router.run(long, route, Verdict)
    assert second.ok and second.runtime == "a"


async def test_timeout_with_lab_session_skips_in_place_fallback() -> None:
    """A timed-out task holding a test-machine session opens the primary's per-kind
    breaker when another runtime is usable, but does not run a fallback on the
    expired session."""
    a = ScriptedAgentRuntime("a", [_fail("timeout")], default={"ok": True})
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, records = _router(a, b)
    route = Route(primary="a", fallback=["b"])
    timed = await router.run(
        _task(kind=TaskKind.REPRODUCE, lab_session="tok-1"), route, Verdict
    )
    assert not timed.ok and timed.error_kind == "timeout"
    assert [r.runtime for r in records] == ["a"] and not b.tasks
    next_run = await router.run(
        _task(kind=TaskKind.REPRODUCE, lab_session="tok-2"), route, Verdict
    )
    assert next_run.ok and next_run.runtime == "b"


async def test_a_turn_that_ends_early_is_asked_to_finish_the_work() -> None:
    a = ScriptedAgentRuntime(
        "a",
        [_ok("I started the install and will continue once it ends.", session="s1")],
        default={"ok": True},
    )
    router, _ = _router(a)
    result = await router.run(_task(), Route(primary="a"), Verdict)
    assert result.ok
    repair = a.tasks[-1]
    assert repair.resume_session == "s1"
    assert (
        "finish it now" in repair.prompt and "wait for every command" in repair.prompt
    )


async def test_an_agents_own_effort_wins_over_the_routes() -> None:
    a = ScriptedAgentRuntime("a", default={"ok": True})
    a.effort = "high"  # type: ignore[attr-defined]
    b = ScriptedAgentRuntime("b", [_fail("crash")], default={"ok": True})
    router, _ = _router(a, b)
    await router.run(_task(), Route(primary="a", effort="low"), Verdict)
    await router.run(_task(), Route(primary="b", fallback=["a"], effort="low"), Verdict)
    assert [t.effort for t in a.tasks] == ["high", "high"]
    assert b.tasks[0].effort == "low", (
        "an agent without its own level follows the route"
    )


async def test_a_task_in_a_session_gets_at_least_the_sessions_time() -> None:
    a = ScriptedAgentRuntime("a", default={"ok": True})
    router, _ = _router(a)
    route = Route(primary="a", timeout_seconds=1800)
    await router.run(_task(min_timeout_seconds=5400), route, Verdict)
    await router.run(_task(), route, Verdict)
    assert [t.timeout_seconds for t in a.tasks] == [5400, 1800], (
        "the route's timeout holds unless the task needs longer"
    )


async def test_tasks_about_the_service_may_read_its_own_code(tmp_path: Path) -> None:
    """A conversation, or configuring the service, gets the service's code read-only
    and is told where it is; work on a target repository is not offered it, nor is a
    task that works in that code already."""
    code = tmp_path / "service-code" / "abc123"
    code.mkdir(parents=True)
    a = ScriptedAgentRuntime("a", default={"ok": True})
    router, _ = _router(a, service_code=code)
    route = Route(primary="a")
    await router.run(_task(kind=TaskKind.CHAT), route, Verdict)
    await router.run(_task(kind=TaskKind.FIX, activity="fix_talk"), route, Verdict)
    await router.run(_task(kind=TaskKind.CHAT, workdir=code), route, Verdict)
    await router.run(_task(kind=TaskKind.CI_DIAGNOSE), route, Verdict)
    chat, talk, inside, diagnose = a.tasks
    assert chat.reference_dirs == [code] and f"is at {code}, read-only" in chat.prompt
    assert talk.reference_dirs == [code]
    assert inside.reference_dirs == [] and str(code) not in inside.prompt
    assert diagnose.reference_dirs == [] and str(code) not in diagnose.prompt


async def test_an_agent_signed_out_without_a_provider_is_passed_over() -> None:
    """An agent whose account is not signed in and that has no model provider would
    only fail, so routes and the default pass over it; with a provider it runs."""
    a = ScriptedAgentRuntime("a", [{"ok": True}])
    b = ScriptedAgentRuntime("b", [{"ok": True}])
    router, records = _router(a, b)
    signed = {"a": False, "b": None}

    async def check(name: str) -> bool | None:
        return signed[name]

    router.signed_in_check = check
    route = Route(primary="a", fallback=["b"])
    result = await router.run(_task(), route, Verdict)
    assert result.ok and result.runtime == "b"
    assert [r.runtime for r in records] == ["b"], "a never ran"
    assert router.runs_on(route) == "b" and not router.usable("a")
    assert router.ready("a"), "it is still installed"

    signed["a"] = True
    a.provider = None
    assert await router._unusable("a") is None and router.usable("a")


async def test_a_signed_out_agent_still_runs_on_its_requesters_own_account() -> None:
    from auto_maintainer.domain.agents import PersonalAgent

    a = ScriptedAgentRuntime("a", [{"ok": True}])
    a.container_sandbox = object()  # type: ignore[attr-defined]
    router, _ = _router(a)

    async def check(name: str) -> bool | None:
        return False

    class People:
        async def get(self, login: str) -> dict[str, PersonalAgent]:
            return (
                {"a": PersonalAgent(agent="a", use_own=True)}
                if login == "maria"
                else {}
            )

    router.signed_in_check = check
    router.people = People()  # type: ignore[assignment]
    assert await router._unusable("a", "review", _task(requested_by="maria")) is None
    assert await router._unusable("a", "review", _task(requested_by="walt"))


class _People:
    """maria runs ``b`` on her own account; nobody else runs any. ``chosen``: the
    default each person picked."""

    def __init__(self) -> None:
        self.chosen: dict[str, object] = {}

    async def default(self, login: str) -> object:
        return self.chosen.get(login.lower())

    async def get(self, login: str) -> dict[str, object]:
        from auto_maintainer.domain.agents import PersonalAgent

        return (
            {"b": PersonalAgent(agent="b", use_own=True)}
            if login.lower() == "maria"
            else {}
        )

    async def providers(self, login: str) -> dict[str, object]:
        return {}

    def home(self, login: str) -> Path:
        return Path("/people") / login


def _own(name: str, script: list) -> ScriptedAgentRuntime:
    runtime = ScriptedAgentRuntime(name, script)
    runtime.container_sandbox = object()  # type: ignore[attr-defined]
    runtime.account_home = None  # type: ignore[attr-defined]
    return runtime


async def test_a_persons_cli_settings_reach_their_own_runs_alone() -> None:
    """On their own account a person's settings win over the service's, on a copy
    of the runtime for that run; the service's runtime keeps its own."""
    from auto_maintainer.domain.agents import PersonalAgent

    runtime = _own("b", [])
    runtime.options = {"web_search": "cached", "network_access": False}  # type: ignore[attr-defined]
    router, _ = _router(runtime)

    class People(_People):
        async def get(self, login: str) -> dict[str, object]:
            return {
                "b": PersonalAgent(
                    agent="b", use_own=True, options={"network_access": True}
                )
            }

    router.people = People()  # type: ignore[assignment]
    mine, _ = await router._account(runtime, _task(requested_by="maria"))
    assert mine is not runtime
    assert mine.options == {"web_search": "cached", "network_access": True}  # type: ignore[attr-defined]
    assert runtime.options == {"web_search": "cached", "network_access": False}  # type: ignore[attr-defined]
    service, _ = await router._account(
        runtime, _task(requested_by="maria", service_account=True)
    )
    assert service is runtime, "the service's account runs with the service's"


async def test_what_a_person_asks_for_tries_their_own_agents_first() -> None:
    """Their own agent goes first, unless they chose the agent, the task resumes a
    session, or it verifies (a second opinion from the route's agent); nobody
    else's task moves."""
    a = _own("a", [])
    b = _own("b", [])
    router, _ = _router(a, b)
    router.people = _People()  # type: ignore[assignment]
    route = Route(primary="a", fallback=[], model="a-model")
    a.default = b.default = {"ok": True}

    mine = await router.run(_task(requested_by="Maria"), route, Verdict)
    assert mine.ok and mine.runtime == "b"
    assert b.tasks[-1].model is None, "the route's model is the route's agent's"
    assert (await router.run(_task(requested_by="walt"), route, Verdict)).runtime == "a"
    assert (await router.run(_task(), route, Verdict)).runtime == "a"
    for kept in (
        _task(requested_by="maria", agent_chosen=True),
        _task(requested_by="maria", resume_session="s1"),
        _task(requested_by="maria", kind=TaskKind.VERIFY),
    ):
        assert (await router.run(kept, route, Verdict)).runtime == "a", kept
    assert await router.own_agents("maria") == ["b"]
    assert await router.own_agents("walt") == []


async def test_a_persons_own_account_failing_leaves_the_services_running() -> None:
    a = _own("a", [])
    b = _own("b", [_fail("auth")])
    b.default = a.default = {"ok": True}
    router, _ = _router(a, b)
    router.people = _People()  # type: ignore[assignment]
    route = Route(primary="b", fallback=["a"])

    first = await router.run(_task(requested_by="maria"), route, Verdict)
    assert first.ok and first.runtime == "a", "her account failed; the route went on"
    assert "b" not in router.breakers and router.breakers["b@maria"].open_until
    assert (await router.run(_task(requested_by="maria"), route, Verdict)).runtime == (
        "a"
    ), "her own breaker is open"
    assert (await router.run(_task(requested_by="walt"), route, Verdict)).runtime == (
        "b"
    ), "the service's account of b still runs"


async def test_a_person_over_their_token_limit_gets_no_service_agent() -> None:
    async def limit(login: str) -> str | None:
        return "token limit: walt used 2.0M of 2.0M tokens" if login == "walt" else None

    a = ScriptedAgentRuntime("a", default={"ok": True})
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, records = _router(a, b)
    router.person_limit = limit
    route = Route(primary="a", fallback=["b"])
    refused = await router.run(_task(requested_by="walt"), route, Verdict)
    assert not refused.ok and refused.error_kind == "limit"
    assert refused.error == "token limit: walt used 2.0M of 2.0M tokens", "said once"
    assert not a.tasks and not b.tasks and not records
    assert (await router.run(_task(requested_by="maria"), route, Verdict)).ok
    assert (await router.run(_task(), route, Verdict)).ok, "nobody's own work is free"
    assert "a" not in router.breakers or not router.breakers["a"].open_until


async def test_a_person_without_the_services_agents_runs_on_their_own_only() -> None:
    """A guest reviewer's tasks run on their own agent accounts (design 2.7): the
    service's are refused them, with why, and their own goes on."""
    from auto_maintainer.domain.access import ServiceUse

    async def use(login: str, repo: str | None) -> ServiceUse:
        return (
            ServiceUse(agents=False, models=False) if login != "owner" else ServiceUse()
        )

    a = _own("a", [])
    b = _own("b", [])
    a.default = b.default = {"ok": True}
    router, _ = _router(a, b)
    router.people = _People()  # type: ignore[assignment]
    router.service_use = use
    route = Route(primary="a", fallback=["b"])
    refused = await router.run(_task(requested_by="walt"), route, Verdict)
    assert not refused.ok and not a.tasks and not b.tasks
    assert "the service's agent account, which walt may not use" in (
        refused.error or ""
    )
    mine = await router.run(_task(requested_by="maria"), route, Verdict)
    assert mine.ok and mine.runtime == "b", "her own account of b"
    assert (await router.run(_task(), route, Verdict)).ok, "the service's own work"
    assert (await router.run(_task(requested_by="owner"), route, Verdict)).ok


async def test_quick_tasks_run_on_an_agents_quick_model() -> None:
    """The service settings' ``quick_model`` takes triage, scores, form, translate,
    and other short answers, unless the route names a model; other work keeps the
    agent's model."""
    a = ScriptedAgentRuntime("a", default={"ok": True})
    a.quick_model = "fast"  # type: ignore[attr-defined]
    a.effort = "high"  # type: ignore[attr-defined]
    router, _ = _router(a)
    route = Route(primary="a")
    for task in (
        _task(kind=TaskKind.TRIAGE),
        _task(kind=TaskKind.REVIEW),
        _task(kind=TaskKind.REVIEW, budget="quick"),
        _task(kind=TaskKind.CI_DIAGNOSE),
        _task(kind=TaskKind.FORM, budget="quick"),
        _task(kind=TaskKind.TRANSLATE, budget="quick"),
    ):
        await router.run(task, route)
    await router.run(_task(kind=TaskKind.TRIAGE), Route(primary="a", model="named"))
    assert [t.model for t in a.tasks] == [
        "fast",
        None,
        "fast",
        "fast",
        "fast",
        "fast",
        "named",
    ]
    # budget="quick" forces low effort even when the runtime itself defaults to high.
    assert a.tasks[1].effort == "high"
    assert a.tasks[4].effort == "low"
    assert a.tasks[5].effort == "low"


async def test_personal_heavy_model_does_not_override_quick_model_for_translate_or_form() -> (
    None
):
    """A user's personal model choice (e.g. a heavy review model on the service
    account or their own CLI sign-in) applies to normal tasks such as review, but
    quick tasks (translate, form) still use ``quick_model`` and low effort."""
    from auto_maintainer.domain.agents import PersonalAgent

    svc_rt = ScriptedAgentRuntime("a", default={"ok": True})
    svc_rt.quick_model = "fast-mini"  # type: ignore[attr-defined]
    svc_rt.effort = "high"  # type: ignore[attr-defined]

    own_rt = _own("b", [])
    own_rt.quick_model = "fast-mini"  # type: ignore[attr-defined]
    own_rt.effort = "high"  # type: ignore[attr-defined]

    class People(_People):
        async def get(self, login: str) -> dict[str, object]:
            return {
                "a": PersonalAgent(
                    agent="a", use_own=False, model="heavy-pro", effort="high"
                ),
                "b": PersonalAgent(
                    agent="b", use_own=True, model="heavy-pro", effort="high"
                ),
            }

    router, _ = _router(svc_rt, own_rt)
    router.people = People()  # type: ignore[assignment]

    # Service account: review gets heavy-pro/high; translate & form get fast-mini/low.
    route_a = Route(primary="a")
    await router.run(
        _task(kind=TaskKind.REVIEW, requested_by="maria", agent_chosen=True), route_a
    )
    await router.run(
        _task(
            kind=TaskKind.TRANSLATE,
            budget="quick",
            requested_by="maria",
            agent_chosen=True,
        ),
        route_a,
    )
    await router.run(
        _task(
            kind=TaskKind.FORM,
            budget="quick",
            requested_by="maria",
            agent_chosen=True,
        ),
        route_a,
    )
    assert [(t.model, t.effort) for t in svc_rt.tasks] == [
        ("heavy-pro", "high"),
        ("fast-mini", "low"),
        ("fast-mini", "low"),
    ]

    # Personal CLI sign-in (no custom API): review gets heavy-pro/high; translate gets fast-mini/low.
    route_b = Route(primary="b")
    await router.run(
        _task(kind=TaskKind.REVIEW, requested_by="maria", agent_chosen=True), route_b
    )
    await router.run(
        _task(
            kind=TaskKind.TRANSLATE,
            budget="quick",
            requested_by="maria",
            agent_chosen=True,
        ),
        route_b,
    )
    assert [(t.model, t.effort) for t in own_rt.tasks] == [
        ("heavy-pro", "high"),
        ("fast-mini", "low"),
    ]


async def test_a_runtime_that_answered_is_not_probed_on_every_page() -> None:
    """Each probe starts its CLI in a container, so one that answered is kept a while:
    asked again only when asked fresh, when the settings make a new runtime, or when
    it did not answer."""
    from auto_maintainer.domain.agents import RuntimeHealth

    class Probed:
        def __init__(self, name: str, available: bool = True) -> None:
            self.name, self.available, self.probes = name, available, 0

        async def probe(self) -> RuntimeHealth:
            self.probes += 1
            return RuntimeHealth(name=self.name, available=self.available)

    up, down = Probed("codex"), Probed("antigravity", available=False)
    router = AgentRouter({"codex": up, "antigravity": down})  # type: ignore[dict-item]
    await router.health()
    await router.health()
    assert (up.probes, down.probes) == (1, 2), "kept only once it answers"
    await router.health(fresh=True)
    assert up.probes == 2
    again = Probed("codex")
    router.runtimes["codex"] = again
    await router.health()
    assert again.probes == 1, "new settings, a new runtime: probed at once"


async def test_invalidate_probe_drops_the_cached_probe_and_ignores_in_flight_stale_ones() -> (
    None
):
    """``invalidate_probe`` forces the next ``health()`` to re-probe that runtime
    without disturbing others, and a probe already running when invalidated does not
    re-cache the old result."""
    import asyncio

    from auto_maintainer.domain.agents import RuntimeHealth

    started = asyncio.Event()
    release = asyncio.Event()

    class Probed:
        def __init__(self, name: str, version: str) -> None:
            self.name, self.version, self.probes = name, version, 0
            self.wait = False

        async def probe(self) -> RuntimeHealth:
            self.probes += 1
            seen = self.version
            if self.wait:
                started.set()
                await release.wait()
            return RuntimeHealth(name=self.name, available=True, version=seen)

    agy = Probed("antigravity", "1.0.0")
    codex = Probed("codex", "2.0.0")
    router = AgentRouter({"antigravity": agy, "codex": codex})  # type: ignore[dict-item]

    first = {h.name: h.version for h in await router.health()}
    assert first == {"antigravity": "1.0.0", "codex": "2.0.0"}
    assert (agy.probes, codex.probes) == (1, 1)

    agy.version = "1.1.0"
    router.invalidate_probe("antigravity")
    after_one = {h.name: h.version for h in await router.health()}
    assert after_one == {"antigravity": "1.1.0", "codex": "2.0.0"}
    assert (agy.probes, codex.probes) == (2, 1), (
        "only the invalidated runtime re-probed"
    )

    router.invalidate_probe()
    await router.health()
    assert (agy.probes, codex.probes) == (3, 2), (
        "invalidate_probe() drops every runtime"
    )

    # An in-flight probe started before invalidation must not cache the old version.
    agy.wait = True
    in_flight = asyncio.create_task(router.health(fresh=True))
    await started.wait()
    agy.version = "1.2.0"
    agy.wait = False
    router.invalidate_probe("antigravity")
    release.set()
    stale = {h.name: h.version for h in await in_flight}
    assert stale["antigravity"] == "1.1.0"

    fresh = {h.name: h.version for h in await router.health()}
    assert fresh["antigravity"] == "1.2.0"
    assert agy.probes == 5


async def test_a_persons_default_picks_the_agent_and_its_account() -> None:
    """A person chooses what their requests try first among the service's agents
    and their own: the service's account of an agent they also run on their own,
    or their own account; without a choice, their own agents go first."""
    from auto_maintainer.domain.agents import PersonalDefault

    a = _own("a", [])
    b = _own("b", [])
    router, _ = _router(a, b)
    people = _People()
    router.people = people  # type: ignore[assignment]
    route = Route(primary="a", fallback=[])
    a.default = b.default = {"ok": True}

    people.chosen["maria"] = PersonalDefault(agent="b", own=False)
    first = await router.run(_task(requested_by="maria"), route, Verdict)
    assert first.runtime == "b" and b.tasks[-1].service_account, (
        "the service's account of an agent she also runs on her own"
    )
    assert not await router._on_own_account(b, b.tasks[-1])

    people.chosen["maria"] = PersonalDefault(agent="a", own=False)
    again = await router.run(_task(requested_by="maria"), route, Verdict)
    assert again.runtime == "a", "the service's agent, before her own"

    people.chosen["maria"] = PersonalDefault(agent="b", own=True)
    mine = await router.run(_task(requested_by="maria"), route, Verdict)
    assert mine.runtime == "b" and not b.tasks[-1].service_account
    assert await router._on_own_account(b, b.tasks[-1])

    people.chosen.pop("maria")
    plain = await router.run(_task(requested_by="maria"), route, Verdict)
    assert plain.runtime == "b", "no choice: her own agents first, as before"


async def test_reset_breakers_clears_output_and_runtime_breakers_on_sign_in() -> None:
    """Signing into a new agent account (or reconfiguring a runtime) clears both
    runtime breakers and per-task output/timeout breakers immediately."""
    from datetime import timedelta

    from auto_maintainer.agents.router import BreakerState

    a = _own("a", [])
    router, _ = _router(a)
    until = router.clock.now() + timedelta(minutes=30)

    # Open both service breakers (runtime + output) and a personal breaker
    router.breakers["a"] = BreakerState(open_until=until, reason="quota")
    router.output_breakers[("a", "chat")] = BreakerState(
        open_until=until, reason="invalid output twice in a row", invalid_streak=2
    )
    router.output_breakers[("a@maria", "chat")] = BreakerState(
        open_until=until, reason="invalid output twice in a row", invalid_streak=2
    )
    router.signed_out.add("a")

    # Service sign-in clears service runtime + output breakers & signed_out,
    # while leaving personal breakers untouched.
    router.reset_breakers("a")
    assert "a" not in router.breakers
    assert ("a", "chat") not in router.output_breakers
    assert "a" not in router.signed_out
    assert ("a@maria", "chat") in router.output_breakers

    # Personal sign-in clears only that user's breakers.
    router.reset_breakers("a", account="Maria")
    assert ("a@maria", "chat") not in router.output_breakers

    # reconfigure() on a changed runtime clears output_breakers too.
    router.output_breakers[("a", "review")] = BreakerState(
        open_until=until, reason="invalid output twice in a row", invalid_streak=2
    )
    router.reconfigure({"a": _own("a", [])})
    assert ("a", "review") not in router.output_breakers


async def test_succeeded_clears_open_output_breaker_for_that_kind() -> None:
    """A succeeding run clears an open per-kind output breaker (e.g. opened by a
    concurrent failure) without disturbing other task kinds' breakers."""
    from datetime import timedelta

    from auto_maintainer.agents.router import BreakerState

    clock = FixedClock()
    router_ref: list[AgentRouter] = []

    def succeed_after_concurrent_open(task: AgentTask) -> AgentResult:
        r = router_ref[0]
        until = clock.now() + timedelta(minutes=30)
        r.output_breakers[("a", "review")] = BreakerState(
            open_until=until, reason="invalid output twice in a row", invalid_streak=2
        )
        r.output_breakers[("a", "reproduce")] = BreakerState(
            open_until=until, reason="timeout"
        )
        return _ok(structured={"ok": True})

    a = ScriptedAgentRuntime("a", [succeed_after_concurrent_open], default={"ok": True})
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, _ = _router(a, b, clock=clock)
    router_ref.append(router)
    route = Route(primary="a", fallback=["b"])

    first = await router.run(_task(), route, Verdict)
    assert first.ok and first.runtime == "a"
    assert ("a", "review") not in router.output_breakers
    assert ("a", "reproduce") in router.output_breakers

    second = await router.run(_task(), route, Verdict)
    assert second.ok and second.runtime == "a" and not b.tasks
    [health_a, _] = await router.health()
    assert "review paused" not in health_a.detail
    assert "reproduce paused" in health_a.detail


async def test_resumed_invalid_output_defers_breaker_until_fresh_retry_finishes() -> (
    None
):
    """When a resumed session fails structured validation and ``fresh_prompt`` is
    available, the output breaker does not open before the fresh retry finishes; if
    the fresh retry succeeds, the breaker stays clear, and if it also fails with a
    usable fallback, the breaker opens."""
    clock = FixedClock()
    saw_breaker_open = False
    router_ref: list[AgentRouter] = []

    def fresh_ok(task: AgentTask) -> AgentResult:
        nonlocal saw_breaker_open
        held = router_ref[0].output_breakers.get(("a", "review"))
        saw_breaker_open = bool(held and held.open_until)
        return _ok(structured={"ok": True})

    a = ScriptedAgentRuntime(
        "a",
        [
            _ok(text="not json", session="s-old"),
            _ok(text="still not json", session="s-old"),
            fresh_ok,
        ],
        default={"ok": True},
    )
    b = ScriptedAgentRuntime("b", default={"ok": True})
    router, _ = _router(a, b, clock=clock)
    router_ref.append(router)
    route = Route(primary="a", fallback=["b"])
    resumed = _task(
        prompt="Continue.", resume_session="s-old", fresh_prompt="Judge it."
    )

    result = await router.run(resumed, route, Verdict)
    assert result.ok and result.runtime == "a" and not b.tasks
    assert not saw_breaker_open, "output breaker must not open before fresh retry"
    assert ("a", "review") not in router.output_breakers

    next_run = await router.run(_task(), route, Verdict)
    assert next_run.ok and next_run.runtime == "a" and not b.tasks

    # If the fresh retry also fails structured validation, the breaker opens and falls back.
    a2 = ScriptedAgentRuntime(
        "a",
        [
            _ok(text="bad 1", session="s-old"),
            _ok(text="bad 2", session="s-old"),
            _ok(text="bad fresh 1"),
            _ok(text="bad fresh 2"),
        ],
        default={"ok": True},
    )
    b2 = ScriptedAgentRuntime("b", default={"ok": True})
    router2, _ = _router(a2, b2, clock=clock)
    failed_fresh = await router2.run(resumed, route, Verdict)
    assert failed_fresh.ok and failed_fresh.runtime == "b"
    assert len(a2.tasks) == 4
    held = router2.output_breakers.get(("a", "review"))
    assert held is not None and held.open_until is not None
    after = await router2.run(_task(), route, Verdict)
    assert after.ok and after.runtime == "b" and len(a2.tasks) == 4


async def test_invalid_output_without_usable_fallback_does_not_open_breaker() -> None:
    """When the primary runtime returns invalid structured output and no fallback is
    usable, do not open an output breaker that would lock out the sole usable runtime."""
    clock = FixedClock()
    a = ScriptedAgentRuntime(
        "a", [_ok(text="nope"), _ok(text="still nope")], default={"ok": True}
    )
    b = ScriptedAgentRuntime("b", default={"ok": True})
    c = ScriptedAgentRuntime("c", default={"ok": True})
    router, records = _router(a, b, c, clock=clock, disabled=["c"])

    async def check(name: str) -> bool | None:
        return name == "a"

    router.signed_in_check = check
    route = Route(primary="a", fallback=["b", "c"])

    first = await router.run(_task(), route, Verdict)
    assert not first.ok and first.error_kind == "invalid_output"
    assert [r.runtime for r in records] == ["a", "a"] and not b.tasks and not c.tasks
    assert ("a", "review") not in router.output_breakers

    second = await router.run(_task(), route, Verdict)
    assert second.ok and second.runtime == "a"

    # Without an output_model, two consecutive invalid_output errors on a sole runtime
    # also avoid opening the breaker, while with a usable fallback they open it.
    solo = ScriptedAgentRuntime(
        "a",
        [_fail("invalid_output"), _fail("invalid_output")],
        default=_ok(text="ok"),
    )
    solo_router, _ = _router(solo, clock=clock)
    assert not (await solo_router.run(_task(), Route(primary="a"))).ok
    assert not (await solo_router.run(_task(), Route(primary="a"))).ok
    assert ("a", "review") not in solo_router.output_breakers
    assert (await solo_router.run(_task(), Route(primary="a"))).ok

    pair_a = ScriptedAgentRuntime(
        "a",
        [_fail("invalid_output"), _fail("invalid_output")],
        default=_ok(text="ok"),
    )
    pair_b = ScriptedAgentRuntime("b", default=_ok(text="ok"))
    pair_router, _ = _router(pair_a, pair_b, clock=clock)
    pair_route = Route(primary="a", fallback=["b"])
    assert (await pair_router.run(_task(), pair_route)).runtime == "b"
    assert pair_router.output_breakers[("a", "review")].open_until is None
    assert (await pair_router.run(_task(), pair_route)).runtime == "b"
    assert pair_router.output_breakers[("a", "review")].open_until is not None
    assert (await pair_router.run(_task(), pair_route)).runtime == "b"
    assert len(pair_a.tasks) == 2


async def test_repair_turn_carries_fresh_prompt_for_session_runtimes() -> None:
    """When a runtime advertises sessions (such as ACP) without a schema flag, the
    repair turn still carries ``fresh_prompt`` with the full task and repair
    instructions (without duplicating ``## Output format``) in case the CLI starts a
    fresh session instead of loading the previous one."""
    caps = Capabilities(schema_flag=False, sessions=True)
    a = ScriptedAgentRuntime(
        "a",
        [_ok(text="not json", session="s-1"), _ok(text='```json\n{"ok": true}\n```')],
        capabilities=caps,
    )
    router, _ = _router(a)
    result = await router.run(
        _task(prompt="Review PR #1."), Route(primary="a"), Verdict
    )
    assert result.ok and result.structured == {"ok": True, "note": ""}
    repair = a.tasks[1]
    assert repair.resume_session == "s-1"
    assert repair.fresh_prompt is not None
    assert repair.fresh_prompt.startswith("Review PR #1.")
    assert "could not be used" in repair.fresh_prompt
    assert repair.fresh_prompt.count("## Output format") == 1


async def test_personal_fallback_does_not_open_sole_service_runtime_breaker() -> None:
    """When only ``a`` is signed in on the service and ``maria`` has her own ``b``,
    a failure on ``a`` still falls back to ``maria``'s ``b`` for her request without
    opening ``a``'s shared service output breaker (or skipping ``SOLE_CRASH_COOLDOWN``)
    for everyone else."""
    from auto_maintainer.domain.agents import PersonalDefault

    clock = FixedClock()
    a = _own(
        "a", [_ok(text="bad 1"), _ok(text="bad 2"), _fail("timeout"), _fail("crash")]
    )
    b = _own("b", [])
    a.default = b.default = {"ok": True}
    router, _ = _router(a, b, clock=clock, cooldown_seconds=1800)
    people = _People()
    people.chosen["maria"] = PersonalDefault(agent="a", own=False)
    router.people = people  # type: ignore[assignment]

    async def check(name: str) -> bool | None:
        return name == "a"

    router.signed_in_check = check
    route = Route(primary="a", fallback=["b"])

    # Invalid output on sole service runtime `a`: falls back to maria's own `b`,
    # does NOT open the shared service output breaker for `a`.
    inv = await router.run(_task(requested_by="maria"), route, Verdict)
    assert inv.ok and inv.runtime == "b"
    assert ("a", "review") not in router.output_breakers

    # Timeout on sole service runtime `a`: falls back to maria's own `b`,
    # does NOT open the shared service output breaker for `a`.
    to = await router.run(_task(requested_by="maria"), route, Verdict)
    assert to.ok and to.runtime == "b"
    assert ("a", "review") not in router.output_breakers

    # Crash on sole service runtime `a`: falls back to maria's own `b`,
    # and keeps the short SOLE_CRASH_COOLDOWN (60s) rather than 30 minutes.
    cr = await router.run(_task(requested_by="maria"), route, Verdict)
    assert cr.ok and cr.runtime == "b"
    assert "a" in router.breakers
    clock.advance(seconds=61)
    scheduled = await router.run(_task(), route, Verdict)
    assert scheduled.ok and scheduled.runtime == "a"
