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

"""Self-improvement: a reviewer's request in chat becomes a PR on the service's code,
which only a maintainer of that repository can merge and deploy."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.actions import ActionKind, ActionStatus
from auto_maintainer.domain.agents import AgentResult, AgentTask
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.ports import CommandResult
from auto_maintainer.playbooks.self_improve import (
    DASHBOARD,
    FORMAT,
    LINT,
    MAX_REPAIRS,
    MAX_STALLED_REPAIRS,
    TESTS,
)
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

CODE = "acme/am"


@pytest.fixture
async def h(tmp_path: Path):
    harness = await Harness.create(tmp_path, code_repo=CODE)
    harness.forge.set_permission(CODE, "walt", Permission.WRITE)
    harness.forge.set_permission("acme/widget", "walt", Permission.WRITE)
    yield harness
    await harness.close()


@contextlib.asynccontextmanager
async def _client(app, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


def _implement(task: AgentTask) -> AgentResult | dict:
    """The agent edits the worktree and ends without any JSON, as Antigravity does on
    long tasks; a second, read-only task describes the diff."""
    assert task.repo == CODE and "Add a ping endpoint" in task.prompt
    if task.mode == "read_only":
        assert "ping.py" in task.prompt, "the summary is written from the diff"
        return {"title": "add a ping endpoint", "summary": "Adds ping()."}
    assert task.mode == "workspace_write" and "AGENTS.md" in task.prompt
    target = Path(task.workdir) / "src" / "ping.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def ping() -> str:\n    return 'pong'\n")
    return AgentResult(runtime="scripted", ok=True, text="Added ping(); pytest passed.")


async def test_a_member_starts_their_own_request_and_it_becomes_a_pr(
    h: Harness, tmp_path: Path
) -> None:
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "I can change my code for that once you approve.",
            "proposals": [{"kind": "improve", "request": "Add a ping endpoint."}],
        },
    )
    h.runner.on("self_improve", _implement)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "walt") as walt:
        thread = (await walt.post("/api/chat/threads", json={"text": "ping"})).json()
        sent = (
            await walt.post(
                f"/api/chat/threads/{thread['id']}/messages",
                json={"text": "Can you answer pings?"},
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        out = (await walt.get(f"/api/chat/threads/{thread['id']}/messages")).json()[-1]
        [card] = out["requests"]
        await h.settle()
        assert h.service.a.publisher.published == [], "nothing starts before approval"  # type: ignore[union-attr]
        [waiting] = (await walt.get("/api/chat/requests")).json()
        assert waiting["can_decide"] is True, "a member of acme/widget starts it"

    async with _client(app, "maria") as maria:
        # The owner sees every card too.
        [waiting] = (await maria.get("/api/chat/requests")).json()
        assert waiting["asked_by"] == "walt" and waiting["can_decide"] is True

    base = f"/api/chat/threads/{thread['id']}"
    async with _client(app, "walt") as walt:
        approved = (await walt.post(f"{base}/requests/{card['id']}/approve")).json()
        [decided] = approved["requests"]
        assert decided["state"] == "approved" and decided["job"]
        assert decided["decided_by"] == "walt"
        await h.settle()
        messages = (await walt.get(f"{base}/messages")).json()

    [published] = h.service.a.publisher.published  # type: ignore[union-attr]
    assert published["repo"] == CODE and published["base"] == "b" * 40
    assert published["branch"].startswith("am/self/add-a-ping-endpoint-")
    assert (
        "ping.py" in published["patch"] and "Requested-by: walt" in published["message"]
    )
    [pr] = h.forge.writes_of("create_service_pr")
    assert (
        pr["repo"] == CODE
        and pr["base"] == "main"
        and pr["head"] == published["branch"]
    )
    assert pr["title"] == "feat: add a ping endpoint"
    assert "Requested by walt in chat, approved to start by walt" in pr["body"]
    assert "must approve the merge" in pr["body"]
    assert "Added ping(); pytest passed." in pr["body"], "the agent's account is kept"
    assert TESTS in h.sandbox.runs and LINT in h.sandbox.runs
    assert FORMAT in h.sandbox.runs and DASHBOARD in h.sandbox.runs
    assert any("I opened" in m["text"] for m in messages if m["role"] == "assistant")
    [work] = [
        t
        for t in h.runner.tasks
        if t.kind == "self_improve" and t.mode == "workspace_write"
    ]
    assert not work.untrusted_input, "a bypass the agent's settings allow applies"
    assert "walt: Can you answer pings?" in work.prompt
    assert "I can change my code" not in work.prompt, (
        "the agent's answers, which can repeat PR text, are not passed on"
    )


async def test_only_the_owner_starts_a_request_its_asker_may_not(
    h: Harness, tmp_path: Path
) -> None:
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "Here is the request.",
            "proposals": [{"kind": "improve", "request": "Add a ping endpoint."}],
        },
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    # eve is a guest reviewer: she talks with agents, but her role does not let her
    # ask for changes to the service (design 2.7).
    h.memory.files["config/access.yaml"] = "people: {eve: {role: guest_reviewer}}\n"
    await h.service.reload_access()
    async with _client(app, "eve") as eve:
        thread = (await eve.post("/api/chat/threads", json={"text": "ping"})).json()
        base = f"/api/chat/threads/{thread['id']}"
        sent = (await eve.post(f"{base}/messages", json={"text": "Pings?"})).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        out = (await eve.get(f"{base}/messages")).json()[-1]
        [card] = out["requests"]
        denied = await eve.post(f"{base}/requests/{card['id']}/approve")
        assert denied.status_code == 403, denied.text
    async with _client(app, "walt") as walt:
        assert (await walt.get("/api/chat/requests")).json() == [], (
            "a member does not see or start someone else's request"
        )
        other = await walt.post(f"{base}/requests/{card['id']}/approve")
        assert other.status_code == 404
    async with _client(app, "maria") as maria:
        approved = (await maria.post(f"{base}/requests/{card['id']}/approve")).json()
    assert approved["requests"][0]["decided_by"] == "maria"
    assert approved["requests"][0]["job"]


async def test_a_conversation_runs_one_code_change_at_a_time(
    h: Harness, tmp_path: Path
) -> None:
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "Here is the request.",
            "proposals": [{"kind": "improve", "request": "Add a ping endpoint."}],
        },
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "ping"})).json()
        base = f"/api/chat/threads/{thread['id']}"
        sent1 = (
            await maria.post(f"{base}/messages", json={"text": "Answer pings."})
        ).json()
        await app.state.live_turns.wait(sent1["run"], timeout=5)
        first = (await maria.get(f"{base}/messages")).json()[-1]
        sent2 = (await maria.post(f"{base}/messages", json={"text": "Again."})).json()
        await app.state.live_turns.wait(sent2["run"], timeout=5)
        waiting = (await maria.get(f"{base}/messages")).json()[-1]
        assert waiting["requests"] == [] and "waiting for approval" in waiting["text"]
        approved = (
            await maria.post(f"{base}/requests/{first['requests'][0]['id']}/approve")
        ).json()
        job_id = approved["requests"][0]["job"]
        await h.service.bus.drain()
        sent3 = (await maria.post(f"{base}/messages", json={"text": "And?"})).json()
        await app.state.live_turns.wait(sent3["run"], timeout=5)
        again = (await maria.get(f"{base}/messages")).json()[-1]
        job = await maria.get(f"/api/jobs/{job_id}")
        assert job.status_code == 200, job.text
    assert again["jobs"] == [job_id] and "did not ask for another" in again["text"]
    assert job.json()["playbook"] == "self_improve"
    improves = [
        j for j in await h.store.list_jobs(limit=1000) if j.playbook == "self_improve"
    ]
    assert len(improves) == 1


async def test_no_change_means_no_pr(h: Harness, tmp_path: Path) -> None:
    from auto_maintainer.domain.events import Event, EventKind

    h.runner.on(
        "self_improve",
        lambda task: AgentResult(
            runtime="scripted", ok=True, text="That is not a code change."
        ),
    )
    await h.emit(
        Event(
            kind=EventKind.DASHBOARD_COMMAND,
            payload={"command": "improve", "request": "x"},
        )
    )
    assert h.forge.writes_of("create_service_pr") == []
    assert h.service.a.publisher.published == []  # type: ignore[union-attr]


def _failing(output: str) -> CommandResult:
    return CommandResult(exit_code=1, stdout=output)


async def _improve(h: Harness, thread_id: str | None = None) -> None:
    from auto_maintainer.domain.events import Event, EventKind

    await h.emit(
        Event(
            kind=EventKind.DASHBOARD_COMMAND,
            payload={
                "command": "improve",
                "request": "Add a ping endpoint.",
                "by": "walt",
                "thread_id": thread_id,
            },
        )
    )


async def test_failing_checks_go_back_to_the_same_agent_session(h: Harness) -> None:
    turns = 0

    def work(task: AgentTask) -> AgentResult | dict:
        nonlocal turns
        if task.mode == "read_only":
            return {"title": "add a ping endpoint", "summary": "Adds ping()."}
        turns += 1
        target = Path(task.workdir) / "src" / "ping.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "def ping() -> str:\n    return 'pong'\n"
            if turns > 1
            else "def ping() -> str:\n    return 'wrong'\n"
        )
        return AgentResult(
            runtime="codex", ok=True, text="Added ping().", session="sess-1"
        )

    h.runner.on("self_improve", work)
    # The first round: the tests fail and the rest pass; the second: all pass.
    h.sandbox.results = [
        _failing("FAILED tests/test_ping.py::test_ping"),
        *[CommandResult(exit_code=0)] * 7,
    ]
    await _improve(h)

    edits = [
        t for t in h.runner.tasks if t.kind == "self_improve" and t.mode != "read_only"
    ]
    assert len(edits) == 2
    first, repair = edits
    assert first.resume_session is None
    assert repair.resume_session == "sess-1", "the agent goes on in its own session"
    assert {t.requested_by for t in edits} == {"walt"}, (
        "walt's tokens, not the service's"
    )
    assert "FAILED tests/test_ping.py::test_ping" in repair.prompt
    assert "Add a ping endpoint." in repair.prompt
    assert "do not leave a failure unfixed" in repair.prompt.lower()
    assert "if a check fails for a reason the change did not cause" not in repair.prompt
    route = h.runner.routes[h.runner.tasks.index(repair)]
    assert route.primary == "codex" and "codex" not in route.fallback
    assert h.sandbox.runs.count(TESTS) == 2 and FORMAT in h.sandbox.runs
    assert all(h.sandbox.untrusted), "the agent's code runs only where agents run"
    [pr] = h.forge.writes_of("create_service_pr")
    assert "tests: `" in pr["body"] and "failed" not in pr["body"].split("## Checks")[1]


async def test_checks_that_keep_failing_open_no_pr(h: Harness, tmp_path: Path) -> None:
    def work(task: AgentTask) -> AgentResult:
        (Path(task.workdir) / "ping.py").write_text("def ping(): ...\n")
        return AgentResult(runtime="codex", ok=True, text="Tried.", session="s")

    h.runner.on("self_improve", work)
    h.sandbox.results = [
        CommandResult(exit_code=0),
        _failing("E501 line too long"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
    ] * (MAX_REPAIRS + 1)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "walt") as walt:
        thread = (await walt.post("/api/chat/threads", json={"text": "ping"})).json()
        await _improve(h, thread["id"])
        messages = (await walt.get(f"/api/chat/threads/{thread['id']}/messages")).json()

    assert h.forge.writes_of("create_service_pr") == []
    assert h.service.a.publisher.published == []  # type: ignore[union-attr]
    edits = [t for t in h.runner.tasks if t.kind == "self_improve"]
    assert len(edits) == 3, (
        "initial turn, one repair with no edits, one pushback turn that still makes no edits"
    )
    assert "made no changes to the worktree" in edits[2].prompt
    assert h.sandbox.runs.count(LINT) == 1, (
        "checks are not re-run when repair turns make no edits"
    )
    [told] = [m["text"] for m in messages if m["role"] == "assistant"]
    assert "I did not open a PR" in told and "lint" in told and "E501" in told
    assert "ping.py" in told
    [job] = [
        j for j in await h.store.list_jobs(limit=100) if j.playbook == "self_improve"
    ]
    assert job.status == "failed" and "lint" in (job.error or "")


async def test_self_improve_recovers_after_unchanged_worktree_pushback(
    h: Harness,
) -> None:
    """When a repair turn makes no edits, the playbook pushes back without re-running
    checks; if the agent then fixes the failure, checks run and the PR opens."""
    turns = 0

    def work(task: AgentTask) -> AgentResult | dict:
        nonlocal turns
        if task.mode == "read_only":
            return {"title": "fix(self): repair flake", "summary": "Fixes ping."}
        turns += 1
        target = Path(task.workdir) / "src" / "ping.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        if turns == 1:
            target.write_text("def ping() -> str:\n    return 'broken'\n")
            return AgentResult(
                runtime="codex", ok=True, text="Added ping().", session="sess-nudge"
            )
        if turns == 2:
            return AgentResult(
                runtime="codex",
                ok=True,
                text="Failure looked unrelated; left untouched.",
                session="sess-nudge",
            )
        assert "made no changes to the worktree" in task.prompt
        target.write_text("def ping() -> str:\n    return 'pong'\n")
        return AgentResult(
            runtime="codex", ok=True, text="Fixed failing test.", session="sess-nudge"
        )

    h.runner.on("self_improve", work)
    h.sandbox.results = [
        _failing("FAILED tests/test_subproc.py::test_flake"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        *[CommandResult(exit_code=0)] * 4,
    ]
    await _improve(h)

    assert turns == 3
    assert h.sandbox.runs.count(TESTS) == 2
    [pr] = h.forge.writes_of("create_service_pr")
    assert "tests: `" in pr["body"] and "failed" not in pr["body"].split("## Checks")[1]


async def test_self_improve_retries_same_failure_after_edits_and_repairs_past_two_turns(
    h: Harness,
) -> None:
    """An edited repair turn that hits the same failure gets another attempt with a
    follow-up hint, and sequential failures across more than two turns are repaired."""
    turns = 0

    def work(task: AgentTask) -> AgentResult | dict:
        nonlocal turns
        if task.mode == "read_only":
            return {"title": "feat(self): add ping", "summary": "Fixes all checks."}
        turns += 1
        target = Path(task.workdir) / "src" / "ping.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"def ping() -> int:\n    return {turns}\n")
        return AgentResult(
            runtime="codex", ok=True, text=f"Turn {turns}.", session="sess-multi"
        )

    h.runner.on("self_improve", work)
    h.sandbox.results = [
        # Initial check run: test_a fails.
        _failing("FAILED tests/test_a.py::test_one"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        # After repair 1 (edited): test_a still fails (same failure once -> allowed).
        _failing("FAILED tests/test_a.py::test_one"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        # After repair 2 (edited): test_a fixed, now test_b fails (pytest -x).
        _failing("FAILED tests/test_b.py::test_two"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        # After repair 3 (edited): tests pass, lint fails.
        CommandResult(exit_code=0),
        _failing("src/ping.py:1:1: F401 unused import"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        # After repair 4 (edited): all checks pass.
        *[CommandResult(exit_code=0)] * 4,
    ]
    await _improve(h)

    edits = [
        t for t in h.runner.tasks if t.kind == "self_improve" and t.mode != "read_only"
    ]
    assert len(edits) == 5  # 1 initial + 4 repairs (> old MAX_REPAIRS=2)
    assert "left the same check failure" in edits[2].prompt
    assert "left the same check failure" not in edits[3].prompt
    assert h.sandbox.runs.count(TESTS) == 5
    [pr] = h.forge.writes_of("create_service_pr")
    assert "tests: `" in pr["body"] and "failed" not in pr["body"].split("## Checks")[1]


async def test_self_improve_stops_after_repeated_stalled_edits(
    h: Harness, tmp_path: Path
) -> None:
    """When consecutive edited repair turns leave the exact same check failure
    ``MAX_STALLED_REPAIRS`` times in a row, the loop stops before ``MAX_REPAIRS``."""
    turns = 0

    def work(task: AgentTask) -> AgentResult:
        nonlocal turns
        turns += 1
        (Path(task.workdir) / "ping.py").write_text(f"def ping(): return {turns}\n")
        return AgentResult(runtime="codex", ok=True, text=f"Try {turns}.", session="s")

    h.runner.on("self_improve", work)
    h.sandbox.results = [
        CommandResult(exit_code=0),
        _failing("E501 line too long"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
    ] * (MAX_REPAIRS + 1)
    await _improve(h)

    assert h.forge.writes_of("create_service_pr") == []
    edits = [t for t in h.runner.tasks if t.kind == "self_improve"]
    assert len(edits) == 1 + MAX_STALLED_REPAIRS
    assert "left the same check failure" in edits[2].prompt
    [job] = [
        j for j in await h.store.list_jobs(limit=100) if j.playbook == "self_improve"
    ]
    assert job.status == "failed" and "lint" in (job.error or "")


async def test_only_code_maintainers_merge_and_deploy(
    h: Harness, tmp_path: Path
) -> None:
    from auto_maintainer.domain.snapshot import CheckConclusion, CheckRun, CheckStatus

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=7,
            head_ref="am/self/ping-1",
            checks=[
                CheckRun(
                    id=1,
                    name="Tests and Ruff",
                    workflow="CI",
                    run_id=10,
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.SUCCESS,
                )
            ],
        )
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "walt") as walt:
        view = (await walt.get("/api/service")).json()
        assert view["can_approve"] is False and "owns this service" in view["reason"]
        assert view["prs"][0]["self_improvement"] is True
        assert view["prs"][0]["ci_status"] == "passed"
        assert view["prs"][0]["ready_to_merge"] is True
        assert view["prs"][0]["merge_blocker"] is None
        assert (await walt.post("/api/service/prs/7/merge")).status_code == 403
        assert (
            await walt.post("/api/service/deploy", json={"sha": "f" * 40})
        ).status_code == 403
    async with _client(app, "stranger") as stranger:
        assert (await stranger.get("/api/service")).status_code == 403
    async with _client(app, "maria") as maria:
        assert (await maria.get("/api/service")).json()["can_approve"] is True
        merged = await maria.post("/api/service/prs/7/merge")
        assert merged.status_code == 200, merged.text
        await h.settle()
        assert h.forge.writes_of("merge_service_pr")[0]["number"] == 7
        deployed = await maria.post("/api/service/deploy", json={"sha": "f" * 40})
        assert deployed.status_code == 200, deployed.text
        await h.settle()
    assert h.service.a.updater.deployed == ["f" * 40]  # type: ignore[union-attr]
    assert h.service.restart_requested.is_set()
    records = await h.store.list_actions(repo=CODE, kinds=[ActionKind.SERVICE_DEPLOY])
    assert records[0].status == ActionStatus.EXECUTED
    assert records[0].action.provenance.requested_by == "maria"


async def test_service_pr_cannot_merge_until_latest_ci_checks_pass(
    h: Harness, tmp_path: Path
) -> None:
    """Self-improvement PRs with failing, running, missing, or cancelled CI checks
    report as not ready to merge and are refused by both the API and the actuator."""
    from auto_maintainer.domain.actions import CodeMergePayload, make_action
    from auto_maintainer.domain.snapshot import CheckConclusion, CheckRun, CheckStatus

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=50,
            head_ref="am/self/failing-50",
            checks=[
                CheckRun(
                    id=1,
                    name="Tests and Ruff",
                    workflow="CI",
                    run_id=10,
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.FAILURE,
                ),
                CheckRun(
                    id=2,
                    name="Dashboard build",
                    workflow="CI",
                    run_id=10,
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.SUCCESS,
                ),
            ],
        )
    )
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=51,
            head_ref="am/self/running-51",
            checks=[
                CheckRun(
                    id=3,
                    name="Tests and Ruff",
                    workflow="CI",
                    run_id=11,
                    status=CheckStatus.IN_PROGRESS,
                    conclusion=None,
                )
            ],
        )
    )
    h.forge.put_pr(
        make_pr(repo=CODE, number=52, head_ref="am/self/no-ci-52", checks=[])
    )
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=53,
            head_ref="am/self/cancelled-53",
            checks=[
                CheckRun(
                    id=4,
                    name="Tests and Ruff",
                    workflow="CI",
                    run_id=12,
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.CANCELLED,
                )
            ],
        )
    )
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=54,
            head_ref="am/self/rerun-passed-54",
            checks=[
                CheckRun(
                    id=5,
                    name="Tests and Ruff",
                    workflow="CI",
                    run_id=13,
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.FAILURE,
                ),
                CheckRun(
                    id=6,
                    name="Tests and Ruff",
                    workflow="CI",
                    run_id=14,
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.SUCCESS,
                ),
            ],
        )
    )

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        view = (await maria.get("/api/service")).json()
        by_num = {p["number"]: p for p in view["prs"]}

        assert by_num[50]["ci_status"] == "failed"
        assert by_num[50]["ci_failed"] == ["Tests and Ruff"]
        assert by_num[50]["ready_to_merge"] is False
        assert "Tests and Ruff" in (by_num[50]["merge_blocker"] or "")

        assert by_num[51]["ci_status"] == "pending"
        assert by_num[51]["ci_running"] == ["Tests and Ruff"]
        assert by_num[51]["ready_to_merge"] is False

        assert by_num[52]["ci_status"] == "unknown"
        assert by_num[52]["ready_to_merge"] is False

        assert by_num[53]["ci_status"] == "unknown"
        assert by_num[53]["ready_to_merge"] is False

        assert by_num[54]["ci_status"] == "passed"
        assert by_num[54]["ready_to_merge"] is True
        assert by_num[54]["merge_blocker"] is None

        for num, snippet in (
            (50, "failing CI checks (Tests and Ruff)"),
            (51, "still has CI checks running (Tests and Ruff)"),
            (52, "no CI checks reported"),
            (53, "does not have passing CI checks yet"),
        ):
            refused = await maria.post(f"/api/service/prs/{num}/merge")
            assert refused.status_code == 409, (num, refused.text)
            assert snippet in refused.text

        assert h.forge.writes_of("merge_service_pr") == []

        # Direct actuator execution refuses non-passing CI too (e.g. if CI changed after queueing).
        direct = make_action(
            ActionKind.CODE_MERGE,
            CODE,
            CodeMergePayload(number=50, approved_by="maria"),
            number=50,
            head_sha="a" * 40,
        )
        rec = await h.service.pipeline.submit(direct)
        await h.settle()
        saved = await h.store.get_action(rec.action.id)
        assert saved is not None and saved.status == ActionStatus.FAILED
        assert "failing CI checks (Tests and Ruff)" in (saved.error or "")
        assert h.forge.writes_of("merge_service_pr") == []

        # Once the newest workflow run passed, merging succeeds.
        ok = await maria.post("/api/service/prs/54/merge")
        assert ok.status_code == 200, ok.text
        await h.settle()
        assert [w["number"] for w in h.forge.writes_of("merge_service_pr")] == [54]


async def test_a_failed_deploy_keeps_the_service_running(
    h: Harness, tmp_path: Path
) -> None:
    h.service.a.updater.fail = True  # type: ignore[union-attr]
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        await maria.post("/api/service/deploy", json={"sha": "f" * 40})
        await h.settle()
    assert not h.service.restart_requested.is_set()
    [record] = await h.store.list_actions(repo=CODE, kinds=[ActionKind.SERVICE_DEPLOY])
    assert record.status == ActionStatus.FAILED and "tests failed" in (
        record.error or ""
    )


async def test_a_deploy_checks_the_commit_as_the_settings_say(
    h: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``deploy_checks``: GitHub CI that passed deploys without the tests here, CI
    that failed stops the deploy, no verdict tests here; ``none`` deploys untested;
    the default tests here."""
    from auto_maintainer.actuator import handlers
    from auto_maintainer.domain.snapshot import CheckConclusion, CheckRun, CheckStatus

    monkeypatch.setattr(handlers, "CI_POLL_SECONDS", 0.0)
    updater = h.service.a.updater
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

    def check(conclusion: str | None, status: str = "completed") -> CheckRun:
        return CheckRun(
            id=1,
            name="Tests and Ruff",
            status=CheckStatus(status),
            conclusion=CheckConclusion(conclusion) if conclusion else None,
        )

    async def deploy(sha: str) -> tuple[ActionStatus, str]:
        async with _client(app, "maria") as maria:
            await maria.post("/api/service/deploy", json={"sha": sha})
            await h.settle()
        records = await h.store.list_actions(
            repo=CODE, kinds=[ActionKind.SERVICE_DEPLOY]
        )
        [record] = [r for r in records if r.action.payload["sha"] == sha]
        return record.status, record.error or ""

    async with _client(app, "maria") as maria:
        put = await maria.put("/api/settings/deploy-checks", json={"mode": "ci"})
        assert put.json()["approved"] is True
    assert h.service.service_config.system.deploy_checks == "ci"

    h.forge.commit_check_runs[(CODE, "a" * 40)] = [check("success")]
    assert (await deploy("a" * 40))[0] == ActionStatus.EXECUTED
    assert updater.tested[-1] is False, "CI passed: no tests here"  # type: ignore[union-attr]

    h.forge.commit_check_runs[(CODE, "b" * 40)] = [check("failure")]
    status, error = await deploy("b" * 40)
    assert status == ActionStatus.FAILED and "CI failed" in error
    assert updater.deployed[-1] != "b" * 40  # type: ignore[union-attr]

    h.forge.commit_check_runs[(CODE, "c" * 40)] = [check("cancelled")]
    assert (await deploy("c" * 40))[0] == ActionStatus.EXECUTED
    assert updater.tested[-1] is True, "a cancelled run is no verdict"  # type: ignore[union-attr]

    async with _client(app, "maria") as maria:
        await maria.put("/api/settings/deploy-checks", json={"mode": "none"})
    assert (await deploy("d" * 40))[0] == ActionStatus.EXECUTED
    assert updater.tested[-1] is False  # type: ignore[union-attr]

    async with _client(app, "maria") as maria:
        await maria.put("/api/settings/deploy-checks", json={"mode": None})
    assert (await deploy("e" * 40))[0] == ActionStatus.EXECUTED
    assert updater.tested[-1] is True, "the default tests here"  # type: ignore[union-attr]


async def test_the_agent_offers_to_add_a_repository_and_a_maintainer_approves(
    h: Harness, tmp_path: Path
) -> None:
    from auto_maintainer.domain.snapshot import RepoInfo

    h.forge.add_repo(RepoInfo(name="acme/gadget", default_branch_sha="f" * 40))
    h.forge.set_permission("acme/gadget", "maria", Permission.ADMIN)
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "I can add it.",
            "proposals": [{"kind": "add_repo", "repo": "acme/gadget"}],
        },
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        base = f"/api/chat/threads/{thread['id']}"
        sent = (
            await maria.post(f"{base}/messages", json={"text": "Add gadget"})
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        out = (await maria.get(f"{base}/messages")).json()[-1]
        [card] = out["requests"]
        assert card["kind"] == "add_repo" and card["text"] == "acme/gadget"
        assert await h.store.get_repo("acme/gadget") is None, "nothing before approval"
        decided = (await maria.post(f"{base}/requests/{card['id']}/approve")).json()
        again = await maria.post(f"{base}/requests/{card['id']}/approve")
    assert decided["requests"][0]["state"] == "approved"
    assert again.status_code == 409
    assert await h.store.get_repo("acme/gadget") is not None


async def test_a_conversation_outside_any_repository_reads_the_services_own_code(
    h: Harness, tmp_path: Path
) -> None:
    h.runner.on(
        "chat", lambda task: {"reply": "It reads the settings file.", "proposals": []}
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = (
            await maria.post(
                f"/api/chat/threads/{thread['id']}/messages",
                json={"text": "How do you pick the agent for a review?"},
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
    [task] = [t for t in h.runner.tasks if str(t.kind) == "chat"]
    running = (await h.service.a.updater.status()).running_sha  # type: ignore[union-attr]
    assert (CODE, None, running) in h.service.a.workspace.prepared  # type: ignore[attr-defined]
    assert Path(task.workdir).name.startswith(CODE.replace("/", "__"))
    assert "a checkout of the service's own code" in task.prompt


async def test_clean_self_pr_updates_its_branch_through_the_forge(
    h: Harness, tmp_path: Path
) -> None:
    h.forge.put_pr(make_pr(repo=CODE, number=7, head_ref="am/self/ping-1"))
    h.forge.put_pr(make_pr(repo=CODE, number=8, head_ref="feature/other"))
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "walt") as walt:
        assert (await walt.post("/api/service/prs/7/merge-base")).status_code == 403
    async with _client(app, "maria") as maria:
        view = (await maria.get("/api/service")).json()
        self_pr = next(p for p in view["prs"] if p["number"] == 7)
        assert self_pr["conflicting"] is False and self_pr["base"] == "main"
        assert (await maria.post("/api/service/prs/8/merge-base")).status_code == 409
        res = await maria.post("/api/service/prs/7/merge-base")
        assert res.status_code == 200, res.text
        out = res.json()
        await h.settle()
        after = (await maria.get("/api/service")).json()
    assert out["run"] == "update" and out["status"] == "executed"
    [update] = h.forge.writes_of("update_branch")
    assert update["repo"] == CODE and update["number"] == 7
    assert any(
        row["kind"] == "code.update" and row["status"] == "executed"
        for row in after["history"]
    )


async def test_self_pr_falls_back_to_agent_when_unknown_mergeable_conflicts(
    h: Harness, tmp_path: Path
) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=10,
            head_ref="am/self/docs-10",
            mergeable=Mergeable.UNKNOWN,
        )
    )
    h.forge.fail_next["update_branch"] = RuntimeError(
        f"GitHub API error 422: PUT /repos/{CODE}/pulls/10/update-branch: "
        "merge conflict between base and head"
    )
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "docs/design.md": "<<<<<<< HEAD\nour section\n=======\nmain's section\n>>>>>>> main\n"
    }

    def resolve(task: AgentTask) -> AgentResult:
        (Path(task.workdir) / "docs" / "design.md").write_text(
            "our section\nmain's section\n"
        )
        return AgentResult(runtime="codex", ok=True, text="Kept both sections.")

    h.runner.on("fix", resolve)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        started = await maria.post(
            "/api/service/prs/10/merge-base", json={"agent": "codex"}
        )
        assert started.status_code == 200, started.text
        assert started.json()["run"] == "resolve"
        await h.settle()
        [proposal] = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
    assert proposal["action"]["action"]["kind"] == "code.update"
    assert proposal["action"]["action"]["payload"]["resolved"] == {
        "docs/design.md": "our section\nmain's section\n"
    }


async def test_self_pr_reports_non_conflict_update_branch_failure(
    h: Harness, tmp_path: Path
) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=11,
            head_ref="am/self/docs-11",
            mergeable=Mergeable.UNKNOWN,
        )
    )
    h.forge.fail_next["update_branch"] = RuntimeError(
        f"GitHub API error 422: PUT /repos/{CODE}/pulls/11/update-branch: "
        "expected head sha didn't match current head ref."
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post("/api/service/prs/11/merge-base")
        assert res.status_code == 200, res.text
        out = res.json()
        await h.settle()
    assert out["run"] == "update" and out["status"] == "failed"
    assert "expected head sha" in out["error"]
    assert not [
        j
        for j in await h.service.store.list_jobs(limit=20)
        if j.playbook == "merge_base"
    ]


async def test_conflicting_self_pr_resolves_docs_conflict_and_pushes_after_approval(
    h: Harness, tmp_path: Path
) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=9,
            head_ref="am/self/docs-9",
            mergeable=Mergeable.CONFLICTING,
        )
    )
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "docs/design.md": "<<<<<<< HEAD\nour section\n=======\nmain's section\n>>>>>>> main\n"
    }
    h.service.a.workspace.merge_clean = {  # type: ignore[attr-defined]
        "README.md": "brought by main\n"
    }

    def resolve(task: AgentTask) -> AgentResult:
        assert task.repo == CODE and "docs/design.md" in task.prompt
        assert task.use_uv_cache is True
        assert "AGENTS.md" in task.prompt
        assert "Change nothing outside the conflicted files" not in task.prompt
        assert "Do not run tests" not in task.prompt
        (Path(task.workdir) / "docs" / "design.md").write_text(
            "our section\nmain's section\n"
        )
        return AgentResult(
            runtime="codex",
            ok=True,
            text="Kept both sections in docs/design.md.",
        )

    h.runner.on("fix", resolve)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        view = (await maria.get("/api/service")).json()
        assert view["prs"][0]["conflicting"] is True
        refused = await maria.post("/api/service/prs/9/merge")
        assert refused.status_code == 409 and "conflicts with main" in refused.text
        assert h.forge.writes_of("merge_service_pr") == []
        started = await maria.post(
            "/api/service/prs/9/merge-base", json={"agent": "codex"}
        )
        assert started.status_code == 200, started.text
        assert started.json()["run"] == "resolve"
        await h.settle()
        assert any(
            j["playbook"] == "merge_base" for j in (await maria.get("/api/work")).json()
        )
        assert h.service.a.publisher.published == []  # type: ignore[union-attr]
        [proposal] = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
        assert proposal["can_decide"] is True
        assert proposal["action"]["action"]["kind"] == "code.update"
        payload = proposal["action"]["action"]["payload"]
        assert payload["runtime"] == "codex"
        assert "docs/design.md" in payload["patch"]
        assert "README.md" not in payload["patch"]
        assert "## Checks" in payload["body"]
        assert (
            TESTS in h.sandbox.runs
            and LINT in h.sandbox.runs
            and FORMAT in h.sandbox.runs
            and DASHBOARD in h.sandbox.runs
        )

    async with _client(app, "walt") as walt:
        [seen] = [
            p for p in (await walt.get("/api/proposals")).json() if p["repo"] == CODE
        ]
        assert seen["can_decide"] is False
        assert (
            await walt.post(f"/api/proposals/{proposal['id']}/approve", json={})
        ).status_code == 403

    async with _client(app, "maria") as maria:
        approved = await maria.post(f"/api/proposals/{proposal['id']}/approve", json={})
        assert approved.status_code == 200, approved.text
        await h.settle()
        after = (await maria.get("/api/service")).json()

    [pushed] = h.service.a.publisher.published  # type: ignore[union-attr]
    assert pushed["repo"] == CODE and pushed["branch"] == "am/self/docs-9"
    assert pushed["merge_sha"] == "d" * 40
    assert pushed["resolved"] == {"docs/design.md": "our section\nmain's section\n"}
    assert "Requested-by: maria" in pushed["message"]
    assert "Signed-off-by:" not in pushed["message"]
    assert any(
        row["kind"] == "code.update" and row["status"] == "executed"
        for row in after["history"]
    )


async def test_conflicting_self_pr_resolves_steering_file_conflict_with_owner_approval(
    h: Harness, tmp_path: Path
) -> None:
    """Trusted self-improvement PRs on ``code_repo`` can resolve conflicts in agent
    instruction files such as ``AGENTS.md``, while ``code.update`` still requires
    owner approval."""
    from auto_maintainer.domain.snapshot import Mergeable

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=46,
            head_ref="am/self/agents-46",
            mergeable=Mergeable.CONFLICTING,
        )
    )
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "AGENTS.md": "<<<<<<< HEAD\nour rule\n=======\nmain's rule\n>>>>>>> main\n"
    }
    h.service.a.workspace.merge_steering = ["AGENTS.md"]  # type: ignore[attr-defined]

    def resolve(task: AgentTask) -> AgentResult:
        assert task.repo == CODE and "AGENTS.md" in task.prompt
        (Path(task.workdir) / "AGENTS.md").write_text("our rule\nmain's rule\n")
        return AgentResult(
            runtime="codex",
            ok=True,
            text="Kept both rules in AGENTS.md.",
        )

    h.runner.on("fix", resolve)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        started = await maria.post("/api/service/prs/46/merge-base")
        assert started.status_code == 200, started.text
        assert started.json()["run"] == "resolve"
        await h.settle()
        assert h.service.a.workspace.merge_allow_steering == [True]  # type: ignore[attr-defined]
        [proposal] = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
        assert proposal["action"]["action"]["kind"] == "code.update"
        payload = proposal["action"]["action"]["payload"]
        assert payload["resolved"] == {"AGENTS.md": "our rule\nmain's rule\n"}
        assert "AGENTS.md" in payload["patch"]

    async with _client(app, "walt") as walt:
        assert (
            await walt.post(f"/api/proposals/{proposal['id']}/approve", json={})
        ).status_code == 403

    async with _client(app, "maria") as maria:
        approved = await maria.post(f"/api/proposals/{proposal['id']}/approve", json={})
        assert approved.status_code == 200, approved.text
        await h.settle()

    [pushed] = h.service.a.publisher.published  # type: ignore[union-attr]
    assert pushed["repo"] == CODE and pushed["branch"] == "am/self/agents-46"
    assert pushed["resolved"] == {"AGENTS.md": "our rule\nmain's rule\n"}


async def test_self_pr_merge_base_updates_non_conflicted_files_and_repairs_checks(
    h: Harness, tmp_path: Path
) -> None:
    """For a conflicting self-improvement PR on ``code_repo``, failing checks go back
    to the same agent session, edits to affected non-conflicted files (and deletions)
    are included in ``code.update``, and untouched files cleanly brought by ``main``
    stay out of the proposal."""
    from auto_maintainer.domain.snapshot import Mergeable

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=47,
            head_ref="am/self/labs-47",
            mergeable=Mergeable.CONFLICTING,
        )
    )
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "src/labs.py": "<<<<<<< HEAD\nour lab\n=======\nmain's lab\n>>>>>>> main\n"
    }
    h.service.a.workspace.merge_clean = {  # type: ignore[attr-defined]
        "README.md": "brought cleanly by main\n",
        "tests/test_lab_sessions.py": "def test_session():\n    assert old_api()\n",
        "tests/obsolete.py": "old test\n",
    }

    turns = 0

    def resolve(task: AgentTask) -> AgentResult:
        nonlocal turns
        turns += 1
        workdir = Path(task.workdir)
        if turns == 1:
            assert task.resume_session is None
            (workdir / "src" / "labs.py").write_text("our lab + main's lab\n")
            return AgentResult(
                runtime="codex",
                ok=True,
                text="Resolved src/labs.py.",
                session="sess-merge",
            )
        assert task.resume_session == "sess-merge"
        assert "FAILED tests/test_lab_sessions.py::test_session" in task.prompt
        (workdir / "tests" / "test_lab_sessions.py").write_text(
            "def test_session():\n    assert new_api()\n"
        )
        (workdir / "tests" / "obsolete.py").unlink()
        return AgentResult(
            runtime="codex",
            ok=True,
            text="Updated tests/test_lab_sessions.py and removed tests/obsolete.py.",
            session="sess-merge",
        )

    h.runner.on("fix", resolve)
    # Round 1: tests fail (semantic mismatch in non-conflicted test file), rest pass.
    # Round 2: all checks pass.
    h.sandbox.results = [
        _failing("FAILED tests/test_lab_sessions.py::test_session"),
        *[CommandResult(exit_code=0)] * 7,
    ]
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        started = await maria.post(
            "/api/service/prs/47/merge-base", json={"agent": "codex"}
        )
        assert started.status_code == 200, started.text
        await h.settle()
        [proposal] = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
        payload = proposal["action"]["action"]["payload"]
        assert payload["resolved"] == {
            "src/labs.py": "our lab + main's lab\n",
            "tests/test_lab_sessions.py": "def test_session():\n    assert new_api()\n",
        }
        assert payload["deleted"] == ["tests/obsolete.py"]
        assert payload["files"] == [
            "src/labs.py",
            "tests/obsolete.py",
            "tests/test_lab_sessions.py",
        ]
        assert "src/labs.py" in payload["patch"]
        assert "tests/test_lab_sessions.py" in payload["patch"]
        assert "README.md" not in payload["patch"]
        assert "## Checks" in payload["body"]
        assert h.sandbox.runs.count(TESTS) == 2 and FORMAT in h.sandbox.runs
        assert all(h.sandbox.untrusted)

        approved = await maria.post(f"/api/proposals/{proposal['id']}/approve", json={})
        assert approved.status_code == 200, approved.text
        await h.settle()

    [pushed] = h.service.a.publisher.published  # type: ignore[union-attr]
    assert pushed["resolved"] == payload["resolved"]
    assert pushed["deleted"] == ["tests/obsolete.py"]


async def test_self_pr_merge_base_failing_checks_propose_no_code_update(
    h: Harness, tmp_path: Path
) -> None:
    """When checks keep failing on a self-PR conflict resolution, no ``code.update``
    is proposed and the job fails."""
    from auto_maintainer.domain.snapshot import Mergeable

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=48,
            head_ref="am/self/labs-48",
            mergeable=Mergeable.CONFLICTING,
        )
    )
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "src/labs.py": "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> main\n"
    }

    def resolve(task: AgentTask) -> AgentResult:
        (Path(task.workdir) / "src" / "labs.py").write_text("a + b\n")
        return AgentResult(runtime="codex", ok=True, text="Resolved.", session="s-fail")

    h.runner.on("fix", resolve)
    h.sandbox.results = [
        CommandResult(exit_code=0),
        _failing("E501 line too long"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
    ] * (MAX_REPAIRS + 1)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post("/api/service/prs/48/merge-base")
        assert res.status_code == 200, res.text
        await h.settle()
        proposals = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
    assert proposals == []
    assert h.service.a.publisher.published == []  # type: ignore[union-attr]
    edits = [t for t in h.runner.tasks if t.kind == "fix"]
    assert len(edits) == 2, "one repair turn, then stops when failures are unchanged"
    [job] = [
        j for j in await h.store.list_jobs(limit=100) if j.playbook == "merge_base"
    ]
    assert job.status == "failed" and "lint" in (job.error or "")


async def test_self_pr_merge_base_syncs_through_pypi_mirror_when_configured(
    h: Harness, tmp_path: Path
) -> None:
    """With ``system.pypi_mirror`` set, self-PR merge resolution passes mirror env to
    the agent, mounts ``uv_cache``, and pre-syncs ``.venv`` through the mirror."""
    from auto_maintainer.domain.snapshot import Mergeable

    mirror = "https://mirror.example/simple"
    h.memory.files["config/service.yaml"] = f"system:\n  pypi_mirror: {mirror}\n"
    await h.service.reload_settings()
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=49,
            head_ref="am/self/mirror-49",
            mergeable=Mergeable.CONFLICTING,
        )
    )
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "src/labs.py": "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> main\n"
    }

    def resolve(task: AgentTask) -> AgentResult:
        (Path(task.workdir) / "src" / "labs.py").write_text("a + b\n")
        return AgentResult(runtime="codex", ok=True, text="Resolved.")

    h.runner.on("fix", resolve)
    h.sandbox.results = [
        _failing("not synced yet"),  # pre-agent: uv sync --frozen --offline
        CommandResult(exit_code=0),  # uv venv --allow-existing .venv
        CommandResult(exit_code=0),  # uv export --frozen ...
        _failing("cache miss"),  # uv pip sync --offline ...
        CommandResult(exit_code=0),  # uv pip sync --default-index <mirror> ...
        CommandResult(exit_code=0),  # uv pip install --offline ...
        CommandResult(exit_code=0),  # pre-checks: uv sync --frozen --offline
        CommandResult(exit_code=0),  # TESTS
        CommandResult(exit_code=0),  # LINT
        CommandResult(exit_code=0),  # FORMAT
        CommandResult(exit_code=0),  # DASHBOARD
    ]
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post("/api/service/prs/49/merge-base")
        assert res.status_code == 200, res.text
        await h.settle()
        [proposal] = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
    assert proposal["action"]["action"]["kind"] == "code.update"
    [task] = [t for t in h.runner.tasks if t.kind == "fix"]
    assert task.use_uv_cache is True
    assert task.env["UV_DEFAULT_INDEX"] == mirror
    assert task.env["PIP_INDEX_URL"] == mirror
    assert any(
        cmd[:3] == ["uv", "pip", "sync"]
        and "--offline" not in cmd
        and "--default-index" in cmd
        and mirror in cmd
        for cmd in h.sandbox.runs
    )


def test_only_files_keeps_resolved_files_from_git_patches() -> None:
    from auto_maintainer.playbooks.merge_base import only_files

    docs_block = (
        "diff --git a/docs/design.md b/docs/design.md\n"
        "index 1111111..2222222 100644\n"
        "--- a/docs/design.md\n"
        "+++ b/docs/design.md\n"
        "@@ -1,2 +1,3 @@\n"
        " our section\n"
        "+main's section (mentions diff --git inline)\n"
    )
    readme_block = (
        "diff --git a/README.md b/README.md\n"
        "new file mode 100644\n"
        "index 0000000..3333333\n"
        "--- /dev/null\n"
        "+++ b/README.md\n"
        "@@ -0,0 +1 @@\n"
        "+brought by main\n"
    )
    spaced_block = (
        "diff --git a/docs/part b/merge guide.md b/docs/part b/merge guide.md\n"
        "index 4444444..5555555 100644\n"
        "--- a/docs/part b/merge guide.md\t\n"
        "+++ b/docs/part b/merge guide.md\t\n"
        "@@ -1 +1,2 @@\n"
        " kept\n"
        "+resolved\n"
    )
    other_spaced_block = (
        "diff --git a/docs/other notes.md b/docs/other notes.md\n"
        "index 6666666..7777777 100644\n"
        "--- a/docs/other notes.md\t\n"
        "+++ b/docs/other notes.md\t\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+from main\n"
    )
    patch = readme_block + docs_block + other_spaced_block + spaced_block

    assert only_files(patch, {"docs/design.md"}) == docs_block
    assert (
        only_files(patch, {"docs/design.md", "docs/part b/merge guide.md"})
        == docs_block + spaced_block
    )
    assert only_files(patch, set()) == ""
    assert only_files("README.md\nbrought by main\n", {"docs/design.md"}) == ""
    assert only_files("+++ README.md\nbrought by main\n", {"docs/design.md"}) == ""
    assert only_files("", {"docs/design.md"}) == ""


async def test_self_improve_pr_opens_under_requesters_account(
    h: Harness, tmp_path: Path
) -> None:
    """When the requester approves starting a self-improvement and has a working
    sign-in, the PR on code_repo is opened by their account, not the service's."""
    from auto_maintainer.domain.ports import UserToken

    await h.service.a.user_tokens.set("walt", UserToken(token="w"))  # type: ignore[union-attr]
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "I can change my code for that once you approve.",
            "proposals": [{"kind": "improve", "request": "Add a ping endpoint."}],
        },
    )
    h.runner.on("self_improve", _implement)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "walt") as walt:
        thread = (await walt.post("/api/chat/threads", json={"text": "ping"})).json()
        base = f"/api/chat/threads/{thread['id']}"
        sent = (
            await walt.post(f"{base}/messages", json={"text": "Can you answer pings?"})
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        [card] = (await walt.get(f"{base}/messages")).json()[-1]["requests"]
        await walt.post(f"{base}/requests/{card['id']}/approve")
        await h.settle()

    [pr] = h.forge.writes_of("create_service_pr")
    assert pr["author"] == "walt"
    [record] = await h.store.list_actions(repo=CODE, kinds=[ActionKind.CODE_PR])
    assert record.status == ActionStatus.EXECUTED
    assert record.post_as == "walt"
    assert record.external_ref.get("posted_as") == "walt"


async def test_self_improve_pr_falls_back_to_service_when_requester_lacks_access(
    h: Harness, tmp_path: Path
) -> None:
    """If the forge refuses the requester's account when opening the PR (e.g. they
    lack write access to code_repo), the actuator falls back to the service account
    without pushing a second time."""
    from auto_maintainer.domain.events import Event, EventKind
    from auto_maintainer.domain.ports import UserToken

    await h.service.a.user_tokens.set("walt", UserToken(token="w"))  # type: ignore[union-attr]
    original_writer_as = h.service.actuator.x.writer_as

    class _RefusingWriter:
        async def create_service_pr(self, *args, **kwargs):
            err = RuntimeError("Resource not accessible by integration")
            err.status = 403  # type: ignore[attr-defined]
            raise err

    async def _writer_as(login: str):
        if login == "walt":
            return _RefusingWriter()
        return await original_writer_as(login) if original_writer_as else None

    h.service.actuator.x.writer_as = _writer_as
    h.runner.on("self_improve", _implement)
    await h.emit(
        Event(
            kind=EventKind.DASHBOARD_COMMAND,
            payload={
                "command": "improve",
                "request": "Add a ping endpoint.",
                "by": "walt",
                "approved_by": "walt",
            },
        )
    )
    assert len(h.service.a.publisher.published) == 1  # type: ignore[union-attr]
    [pr] = h.forge.writes_of("create_service_pr")
    assert pr["author"] == h.forge.login
    [record] = await h.store.list_actions(repo=CODE, kinds=[ActionKind.CODE_PR])
    assert record.status == ActionStatus.EXECUTED
    assert record.post_as is None
    assert "posted_as" not in record.external_ref


async def test_self_improve_never_uses_requesters_token_when_someone_else_approved(
    h: Harness, tmp_path: Path
) -> None:
    """A guest requester's token is never used when the owner approved starting the
    self-improvement on their behalf."""
    from auto_maintainer.domain.events import Event, EventKind
    from auto_maintainer.domain.ports import UserToken

    await h.service.a.user_tokens.set("eve", UserToken(token="e"))  # type: ignore[union-attr]
    h.runner.on("self_improve", _implement)
    await h.emit(
        Event(
            kind=EventKind.DASHBOARD_COMMAND,
            payload={
                "command": "improve",
                "request": "Add a ping endpoint.",
                "by": "eve",
                "approved_by": "maria",
            },
        )
    )
    [pr] = h.forge.writes_of("create_service_pr")
    assert pr["author"] == h.forge.login
    [record] = await h.store.list_actions(repo=CODE, kinds=[ActionKind.CODE_PR])
    assert record.status == ActionStatus.EXECUTED
    assert record.post_as is None
    assert "posted_as" not in record.external_ref


async def test_self_improve_syncs_through_pypi_mirror_when_configured(
    h: Harness,
) -> None:
    """With ``system.pypi_mirror`` set, self-improvement passes mirror env to the
    agent, instructs ``uv run --frozen``, and pre-syncs ``.venv`` through the mirror
    (trying ``--offline`` first) before running checks."""
    mirror = "https://mirror.example/simple"
    h.memory.files["config/service.yaml"] = f"system:\n  pypi_mirror: {mirror}\n"
    await h.service.reload_settings()
    h.runner.on("self_improve", _implement)
    # Pre-agent sync: offline fails -> venv + export succeed -> pip sync offline fails
    # -> pip sync online succeeds -> pip install offline succeeds.
    # Pre-checks sync: offline succeeds immediately (already synced).
    # Then TESTS, LINT, FORMAT succeed.
    h.sandbox.results = [
        _failing("not synced yet"),  # pre-agent: uv sync --frozen --offline
        CommandResult(exit_code=0),  # uv venv --allow-existing .venv
        CommandResult(exit_code=0),  # uv export --frozen ...
        _failing("cache miss"),  # uv pip sync --offline ...
        CommandResult(exit_code=0),  # uv pip sync --default-index <mirror> ...
        CommandResult(exit_code=0),  # uv pip install --offline ...
        CommandResult(exit_code=0),  # pre-checks: uv sync --frozen --offline
        CommandResult(exit_code=0),  # TESTS
        CommandResult(exit_code=0),  # LINT
        CommandResult(exit_code=0),  # FORMAT
        CommandResult(exit_code=0),  # DASHBOARD
    ]
    await _improve(h)

    [edit] = [
        t
        for t in h.runner.tasks
        if t.kind == "self_improve" and t.mode == "workspace_write"
    ]
    assert edit.env["UV_DEFAULT_INDEX"] == mirror
    assert edit.env["PIP_INDEX_URL"] == mirror
    assert "uv run --frozen pytest" in edit.prompt
    assert any(
        cmd[:3] == ["uv", "pip", "sync"]
        and "--offline" not in cmd
        and "--default-index" in cmd
        and mirror in cmd
        for cmd in h.sandbox.runs
    )
    assert (
        TESTS in h.sandbox.runs
        and LINT in h.sandbox.runs
        and FORMAT in h.sandbox.runs
        and DASHBOARD in h.sandbox.runs
    )
    assert len(h.forge.writes_of("create_service_pr")) == 1


def _failing_check(
    name: str = "Tests and Ruff",
    *,
    check_id: int = 901,
    run_id: int = 77,
    workflow: str = "CI",
):
    from auto_maintainer.domain.snapshot import CheckConclusion, CheckRun, CheckStatus

    return CheckRun(
        id=check_id,
        name=name,
        workflow=workflow,
        status=CheckStatus.COMPLETED,
        conclusion=CheckConclusion.FAILURE,
        run_id=run_id,
    )


def _passing_check(
    name: str = "Tests and Ruff",
    *,
    check_id: int = 902,
    run_id: int = 78,
    workflow: str = "CI",
):
    from auto_maintainer.domain.snapshot import CheckConclusion, CheckRun, CheckStatus

    return CheckRun(
        id=check_id,
        name=name,
        workflow=workflow,
        status=CheckStatus.COMPLETED,
        conclusion=CheckConclusion.SUCCESS,
        run_id=run_id,
    )


async def test_service_pr_fix_ci_fixes_verifies_and_pushes_after_owner_approval(
    h: Harness, tmp_path: Path
) -> None:
    """Only the owner can trigger one-click CI fixing on a failing ``am/self/*`` PR;
    the playbook verifies the fix with the service's checks and drafts a ``code.update``
    patch proposal that pushes onto the ``am/self/*`` branch only after owner approval."""
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=46,
            head_ref="am/self/fix-46",
            checks=[_failing_check("Tests and Ruff", check_id=901, run_id=77)],
        )
    )
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=47,
            head_ref="am/self/clean-47",
            checks=[_passing_check("Tests and Ruff")],
        )
    )
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=48,
            head_ref="feature/other",
            checks=[_failing_check("Tests and Ruff")],
        )
    )
    h.forge.job_logs[901] = (
        "FAILED tests/test_example.py::test_ping - AssertionError: expected 200\n"
    )

    def fix(task: AgentTask) -> Any:
        if task.mode == "read_only":
            return {
                "title": "fix(self): make test_ping pass",
                "summary": "Fixed the status code returned by ping.",
                "fixed": [
                    {
                        "id": "Tests and Ruff",
                        "change": "return 200 in ping handler",
                    }
                ],
            }
        assert task.repo == CODE and task.pr == 46
        assert "Tests and Ruff: failure (run 77)" in task.prompt
        assert "AssertionError: expected 200" in task.prompt
        assert "focus on test_ping" in task.prompt
        (Path(task.workdir) / "src" / "ping.py").parent.mkdir(
            parents=True, exist_ok=True
        )
        (Path(task.workdir) / "src" / "ping.py").write_text("status = 200\n")
        return AgentResult(
            runtime="codex",
            ok=True,
            text="Fixed ping status code and verified pytest and ruff.",
        )

    h.runner.on("self_improve", fix)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "walt") as walt:
        assert (await walt.post("/api/service/prs/46/fix-ci")).status_code == 403
    async with _client(app, "maria") as maria:
        assert (await maria.post("/api/service/prs/999/fix-ci")).status_code == 404
        assert (await maria.post("/api/service/prs/48/fix-ci")).status_code == 409
        assert (await maria.post("/api/service/prs/47/fix-ci")).status_code == 409
        assert (
            await maria.post(
                "/api/service/prs/46/fix-ci", json={"jobs": ["Dashboard build"]}
            )
        ).status_code == 409

        started = await maria.post(
            "/api/service/prs/46/fix-ci",
            json={"agent": "codex", "note": "focus on test_ping"},
        )
        assert started.status_code == 200, started.text
        out = started.json()
        assert out["repo"] == CODE and out["number"] == 46
        assert out["failed"] == ["Tests and Ruff"]
        await h.settle()

        work_jobs = (await maria.get("/api/work")).json()
        [job] = [j for j in work_jobs if j["playbook"] == "fix_ci"]
        assert (await maria.get(f"/api/jobs/{job['id']}/talk")).status_code == 404
        assert (
            TESTS in h.sandbox.runs
            and LINT in h.sandbox.runs
            and FORMAT in h.sandbox.runs
            and DASHBOARD in h.sandbox.runs
        )
        assert h.service.a.publisher.published == []  # type: ignore[union-attr]

        [proposal] = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
        assert proposal["can_decide"] is True
        assert proposal["action"]["action"]["kind"] == "code.update"
        payload = proposal["action"]["action"]["payload"]
        assert payload["merge_sha"] is None
        assert payload["files"] == ["src/ping.py"]
        assert "status = 200" in payload["patch"]
        assert payload["title"] == "fix(self): make test_ping pass"
        assert "## Checks" in payload["body"]
        assert payload["runtime"] == "codex"

    async with _client(app, "walt") as walt:
        [seen] = [
            p for p in (await walt.get("/api/proposals")).json() if p["repo"] == CODE
        ]
        assert seen["can_decide"] is False
        assert (
            await walt.post(f"/api/proposals/{proposal['id']}/approve", json={})
        ).status_code == 403

    async with _client(app, "maria") as maria:
        approved = await maria.post(f"/api/proposals/{proposal['id']}/approve", json={})
        assert approved.status_code == 200, approved.text
        await h.settle()
        after = (await maria.get("/api/service")).json()

    [pushed] = h.service.a.publisher.published  # type: ignore[union-attr]
    assert pushed["repo"] == CODE and pushed["branch"] == "am/self/fix-46"
    assert pushed["merge_sha"] is None
    assert "status = 200" in pushed["patch"]
    assert "Requested-by: maria" in pushed["message"]
    assert "Signed-off-by:" not in pushed["message"]
    assert any(
        row["kind"] == "code.update" and row["status"] == "executed"
        for row in after["history"]
    )


async def test_service_pr_fix_ci_repairs_failed_verification_then_drafts(
    h: Harness, tmp_path: Path
) -> None:
    """When verification fails on the first pass, the agent gets a repair turn with
    the failure output and drafts ``code.update`` once checks pass."""
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=49,
            head_ref="am/self/fix-49",
            checks=[_failing_check("Tests and Ruff")],
        )
    )
    turns = 0

    def fix(task: AgentTask) -> Any:
        nonlocal turns
        if task.mode == "read_only":
            return {
                "title": "fix(self): fix ruff formatting",
                "summary": "Formatted and fixed tests.",
                "fixed": [{"id": "Tests and Ruff", "change": "fixed lint"}],
            }
        turns += 1
        if turns == 1:
            (Path(task.workdir) / "src.py").write_text("x=1\n")
            return AgentResult(runtime="scripted", ok=True, text="First attempt.")
        assert "Would reformat" in task.prompt
        (Path(task.workdir) / "src.py").write_text("x = 1\n")
        return AgentResult(runtime="scripted", ok=True, text="Reformatted src.py.")

    h.runner.on("self_improve", fix)
    h.sandbox.results = [
        CommandResult(exit_code=0),  # tests pass
        CommandResult(exit_code=0),  # lint pass
        _failing("Would reformat: src.py"),  # format fails first
        CommandResult(exit_code=0),  # dashboard pass
        CommandResult(exit_code=0),  # tests pass
        CommandResult(exit_code=0),  # lint pass
        CommandResult(exit_code=0),  # format passes after repair
        CommandResult(exit_code=0),  # dashboard pass
    ]
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post("/api/service/prs/49/fix-ci")
        assert res.status_code == 200, res.text
        await h.settle()
        [proposal] = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
    assert turns == 2
    assert "x = 1" in proposal["action"]["action"]["payload"]["patch"]


async def test_service_pr_fix_ci_fails_without_draft_when_checks_keep_failing(
    h: Harness, tmp_path: Path
) -> None:
    """If verification checks keep failing, no ``code.update`` proposal is drafted."""
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=50,
            head_ref="am/self/fix-50",
            checks=[_failing_check("Tests and Ruff")],
        )
    )

    def fix(task: AgentTask) -> AgentResult:
        (Path(task.workdir) / "src.py").write_text("broken = True\n")
        return AgentResult(runtime="scripted", ok=True, text="Tried fixing.")

    h.runner.on("self_improve", fix)
    h.sandbox.results = [
        _failing("FAILED tests/test_x.py::test_a"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        _failing("FAILED tests/test_x.py::test_a"),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
        CommandResult(exit_code=0),
    ]
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post("/api/service/prs/50/fix-ci")
        assert res.status_code == 200, res.text
        await h.settle()
        assert [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ] == []
    [job] = [j for j in await h.store.list_jobs(limit=20) if j.playbook == "fix_ci"]
    assert job.status == "failed" and "tests" in (job.error or "")


async def test_service_pr_fix_ci_skips_when_agent_changes_nothing(
    h: Harness, tmp_path: Path
) -> None:
    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=51,
            head_ref="am/self/fix-51",
            checks=[_failing_check("Tests and Ruff")],
        )
    )
    h.runner.on(
        "self_improve",
        lambda task: AgentResult(
            runtime="scripted", ok=True, text="Transient runner outage; no code change."
        ),
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post("/api/service/prs/51/fix-ci")
        assert res.status_code == 200, res.text
        await h.settle()
        assert [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ] == []
    [job] = [j for j in await h.store.list_jobs(limit=20) if j.playbook == "fix_ci"]
    assert job.result and job.result["skipped"] == "the agent changed nothing"


async def test_service_pr_fix_ci_proposal_supersedes_when_head_moves(
    h: Harness, tmp_path: Path
) -> None:
    """If the ``am/self/*`` PR moves to a new head before approval, approving the
    ``code.update`` patch proposal marks it superseded and pushes nothing."""
    pr = make_pr(
        repo=CODE,
        number=52,
        sha="1" * 40,
        head_ref="am/self/fix-52",
        checks=[_failing_check("Tests and Ruff")],
    )
    h.forge.put_pr(pr)

    def fix(task: AgentTask) -> Any:
        if task.mode == "read_only":
            return {
                "title": "fix(self): patch check",
                "summary": "Fixed the check.",
                "fixed": [{"id": "Tests and Ruff", "change": "fixed"}],
            }
        (Path(task.workdir) / "src.py").write_text("ok = True\n")
        return AgentResult(runtime="scripted", ok=True, text="Fixed.")

    h.runner.on("self_improve", fix)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        assert (await maria.post("/api/service/prs/52/fix-ci")).status_code == 200
        await h.settle()
        [proposal] = [
            p for p in (await maria.get("/api/proposals")).json() if p["repo"] == CODE
        ]
        h.forge.put_pr(pr.model_copy(update={"head_sha": "2" * 40}))
        approved = await maria.post(f"/api/proposals/{proposal['id']}/approve", json={})
        assert approved.status_code == 200, approved.text
        await h.settle()
    assert h.service.a.publisher.published == []  # type: ignore[union-attr]
    [record] = await h.store.list_actions(repo=CODE, kinds=[ActionKind.CODE_UPDATE])
    assert record.status == ActionStatus.SUPERSEDED


async def test_service_prs_cache_invalidates_on_code_actions(
    h: Harness, tmp_path: Path
) -> None:
    """Completing ``code.pr``, ``code.update``, or ``code.merge`` immediately drops
    the ``service_prs`` cache so the next ``GET /api/service`` reads live PR state."""
    from auto_maintainer.domain.snapshot import (
        CheckConclusion,
        CheckRun,
        CheckStatus,
        PrState,
    )

    h.runner.on("self_improve", _implement)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        # Warm the cache with no open PRs.
        initial = (await maria.get("/api/service")).json()
        assert initial["prs"] == []
        assert ("service_prs", CODE) in h.service._views

        # 1. code.pr opens a PR on the forge and invalidates service_prs immediately.
        await _improve(h)
        assert ("service_prs", CODE) not in h.service._views
        [created] = h.forge.writes_of("create_service_pr")
        pr_num = created["number"]
        h.forge.put_pr(
            make_pr(
                repo=CODE,
                number=pr_num,
                head_ref=created["head"],
                sha="1" * 40,
                checks=[
                    CheckRun(
                        id=1,
                        name="Tests",
                        workflow="CI",
                        run_id=1,
                        status=CheckStatus.IN_PROGRESS,
                    )
                ],
            )
        )
        after_pr = (await maria.get("/api/service")).json()
        assert [p["number"] for p in after_pr["prs"]] == [pr_num]
        assert after_pr["prs"][0]["ci_status"] == "pending"
        assert ("service_prs", CODE) in h.service._views

        # 2. code.update updates the PR branch and invalidates service_prs immediately.
        res = await maria.post(f"/api/service/prs/{pr_num}/merge-base")
        assert res.status_code == 200, res.text
        await h.settle()
        assert ("service_prs", CODE) not in h.service._views
        h.forge.put_pr(
            make_pr(
                repo=CODE,
                number=pr_num,
                head_ref=created["head"],
                sha="2" * 40,
                checks=[
                    CheckRun(
                        id=2,
                        name="Tests",
                        workflow="CI",
                        run_id=2,
                        status=CheckStatus.COMPLETED,
                        conclusion=CheckConclusion.SUCCESS,
                    )
                ],
            )
        )
        after_update = (await maria.get("/api/service")).json()
        assert after_update["prs"][0]["head_sha"] == "2" * 40
        assert after_update["prs"][0]["ci_status"] == "passed"
        assert after_update["prs"][0]["ready_to_merge"] is True
        assert ("service_prs", CODE) in h.service._views

        # 3. code.merge merges the PR and invalidates service_prs immediately.
        merged = await maria.post(f"/api/service/prs/{pr_num}/merge")
        assert merged.status_code == 200, merged.text
        await h.settle()
        assert ("service_prs", CODE) not in h.service._views
        h.forge.put_pr(
            make_pr(
                repo=CODE,
                number=pr_num,
                head_ref=created["head"],
                state=PrState.MERGED,
            )
        )
        after_merge = (await maria.get("/api/service")).json()
        assert after_merge["prs"] == []


async def test_service_endpoint_avoids_stale_prs_and_supports_refresh(
    h: Harness, tmp_path: Path
) -> None:
    """``GET /api/service`` waits for fresh PR data once its short cache expires
    (never serving stale entries up to ``VIEW_STALE_LIMIT``), and ``?refresh=true``
    bypasses the cache immediately and refreshes updater status."""
    from auto_maintainer.domain.snapshot import (
        CheckConclusion,
        CheckRun,
        CheckStatus,
        Mergeable,
    )

    h.forge.put_pr(
        make_pr(
            repo=CODE,
            number=60,
            head_ref="am/self/sync-60",
            mergeable=Mergeable.UNKNOWN,
            checks=[
                CheckRun(
                    id=1,
                    name="Tests",
                    workflow="CI",
                    run_id=10,
                    status=CheckStatus.IN_PROGRESS,
                )
            ],
        )
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        first = (await maria.get("/api/service")).json()
        assert first["prs"][0]["ci_status"] == "pending"
        assert first["prs"][0]["mergeable"] == "UNKNOWN"

        # Update PR on forge while still inside the 10-second cache window.
        h.forge.put_pr(
            make_pr(
                repo=CODE,
                number=60,
                head_ref="am/self/sync-60",
                mergeable=Mergeable.MERGEABLE,
                checks=[
                    CheckRun(
                        id=1,
                        name="Tests",
                        workflow="CI",
                        run_id=10,
                        status=CheckStatus.COMPLETED,
                        conclusion=CheckConclusion.SUCCESS,
                    )
                ],
            )
        )
        # Normal request within the short window reuses cache; ?refresh=true reads live.
        cached = (await maria.get("/api/service")).json()
        assert cached["prs"][0]["ci_status"] == "pending"
        refreshed = (await maria.get("/api/service?refresh=true")).json()
        assert refreshed["prs"][0]["ci_status"] == "passed"
        assert refreshed["prs"][0]["mergeable"] == "MERGEABLE"
        assert refreshed["prs"][0]["ready_to_merge"] is True
        assert h.service.a.updater.status_refreshes == 1  # type: ignore[union-attr]

        # Update PR again and advance past the cache window (still well under VIEW_STALE_LIMIT):
        # /api/service returns the fresh state on that request rather than stale data.
        h.forge.put_pr(
            make_pr(
                repo=CODE,
                number=60,
                head_ref="am/self/sync-60",
                mergeable=Mergeable.CONFLICTING,
                checks=[
                    CheckRun(
                        id=1,
                        name="Tests",
                        workflow="CI",
                        run_id=10,
                        status=CheckStatus.COMPLETED,
                        conclusion=CheckConclusion.SUCCESS,
                    )
                ],
            )
        )
        h.clock.advance(seconds=15)
        after_expiry = (await maria.get("/api/service")).json()
        assert after_expiry["prs"][0]["conflicting"] is True
        assert after_expiry["prs"][0]["ready_to_merge"] is False


def test_acp_sentinel_errors_are_detected_and_classified() -> None:
    from auto_maintainer.agents.acp import _sentinel_error
    from auto_maintainer.agents.exec import classify_failure

    exec_err = _sentinel_error(
        "⚠ agent executor error: expected pending tool step at index 321, got status CORTEX_STEP_STATUS_RUNNING"
    )
    assert exec_err is not None
    assert classify_failure(None, "", exec_err) == "transient"

    not_found = _sentinel_error(
        "⚠ NOT_FOUND (code 404): Requested entity was not found."
    )
    assert not_found is not None
    assert classify_failure(None, "", not_found) == "transient"

    quota = _sentinel_error("⚠ RESOURCE_EXHAUSTED: quota limit reached")
    assert quota is not None
    assert classify_failure(None, "", quota) == "quota"

    assert _sentinel_error("All changes are complete and tests pass.") is None


async def test_self_improve_checks_use_configured_lab_and_report_steps(
    h: Harness, tmp_path: Path
) -> None:
    """When ``system.self_improve_lab`` is configured, ``run_checks`` dispatches to
    the lab runner with live progress steps and falls back to the local sandbox when
    the lab returns ``None``."""
    from types import SimpleNamespace

    from auto_maintainer.domain.ports import CommandResult
    from auto_maintainer.playbooks.self_improve import CHECKS, run_checks

    steps: list[str] = []
    lab_calls: list[str] = []

    async def fake_step(text: str) -> None:
        steps.append(text)

    async def fake_lab_ok(lab, path, checks, *, mirror=None, on_step=None):
        lab_calls.append(lab)
        if on_step:
            await on_step(f"Running tests on {lab}")
        return [
            (n, argv, CommandResult(exit_code=0, duration_seconds=2.5))
            for n, argv, _ in checks
        ]

    ctx = SimpleNamespace(
        service=SimpleNamespace(self_improve_lab="cpu-box"),
        report_step=fake_step,
        run_lab_checks=fake_lab_ok,
        sandbox=h.sandbox,
    )
    out = await run_checks(ctx, tmp_path)  # type: ignore[arg-type]
    assert lab_calls == ["cpu-box"]
    assert len(out) == len(CHECKS)
    assert all(r.exit_code == 0 for _, _, r in out)
    assert any("cpu-box" in s for s in steps)

    # Fallback to local sandbox when lab runner returns None (unreachable / no uv)
    steps.clear()

    async def fake_lab_down(lab, path, checks, *, mirror=None, on_step=None):
        return None

    ctx.run_lab_checks = fake_lab_down
    fallback_out = await run_checks(ctx, tmp_path)  # type: ignore[arg-type]
    assert len(fallback_out) == len(CHECKS)
    assert any("falling back to local sandbox" in s for s in steps)
    assert any("Running tests in local sandbox" in s for s in steps)


async def test_self_improve_lab_setting_endpoint_and_validation(
    h: Harness, tmp_path: Path
) -> None:
    """Owner can configure ``system.self_improve_lab`` via Settings API; unknown
    machine names fail validation."""
    from auto_maintainer.domain.settings import (
        LabMachine,
        ServiceConfig,
        SystemSettings,
        check_settings,
    )

    bad = check_settings(
        ServiceConfig(system=SystemSettings(self_improve_lab="missing-box")),
        {},
    )
    assert any("self_improve_lab" in p for p in bad)

    good = check_settings(
        ServiceConfig(
            system=SystemSettings(self_improve_lab="cpu-box"),
            labs={"cpu-box": LabMachine(host="cpu.internal")},
        ),
        {},
    )
    assert good == []

    # Save a lab machine first, then select it as self_improve_lab via API
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        yaml_doc = "schema: 1\nlabs:\n  cpu-box:\n    host: cpu.internal\n"
        put_doc = await maria.put(
            "/api/settings", json={"yaml": yaml_doc, "title": "add cpu-box"}
        )
        assert put_doc.status_code == 200, put_doc.text

        set_lab = await maria.put(
            "/api/settings/self-improve-lab", json={"lab": "cpu-box"}
        )
        assert set_lab.status_code == 200, set_lab.text
        view = (await maria.get("/api/settings")).json()
        assert view["system"]["self_improve_lab"] == "cpu-box"
        assert h.service.info.self_improve_lab == "cpu-box"

        cleared = await maria.put("/api/settings/self-improve-lab", json={"lab": None})
        assert cleared.status_code == 200
        view2 = (await maria.get("/api/settings")).json()
        assert view2["system"]["self_improve_lab"] is None
        assert h.service.info.self_improve_lab is None


def test_check_failures_recognizes_typescript_vite_and_npm_errors() -> None:
    """``check_failures`` extracts TypeScript, Vite/Rollup, and npm error lines so
    the repair loop distinguishes new dashboard errors from repeated ones."""
    from auto_maintainer.playbooks.self_improve import check_failures

    ts_dup = _failing(
        "\n".join(
            [
                "> auto-maintainer-ui@0.1.0 build",
                "> tsc --noEmit && vite build",
                "src/guide.ts(1518,5): error TS1117: An object literal cannot have multiple properties with the same name.",
            ]
        )
    )
    ts_type = _failing(
        "src/guide.ts(1520,12): error TS2322: Type 'number' is not assignable to type 'string'."
    )
    vite_err = _failing(
        "\n".join(
            [
                "✓ 42 modules transformed.",
                "✗ Build failed in 1.24s",
                "error during build:",
                "[vite:esbuild] Transform failed with 1 error:",
                "src/pages/Settings.tsx:42:10: ERROR: Unexpected token",
            ]
        )
    )
    npm_err = _failing("npm error code EUSAGE\nnpm error Invalid package-lock.json")

    first = check_failures([("dashboard", DASHBOARD, ts_dup)])
    second = check_failures([("dashboard", DASHBOARD, ts_type)])
    assert first and any("src/guide.ts(#,#): error TS#:" in line for line in first)
    assert second and first != second

    vite_seen = check_failures([("dashboard", DASHBOARD, vite_err)])
    assert any("Build failed in #s" in line for line in vite_seen)
    assert any("[vite:esbuild]" in line for line in vite_seen)
    assert any("src/pages/Settings.tsx" in line for line in vite_seen)
    assert not any("modules transformed" in line for line in vite_seen)

    npm_seen = check_failures([("dashboard", DASHBOARD, npm_err)])
    assert any("npm error code EUSAGE" in line for line in npm_seen)


async def test_dashboard_build_failure_enters_repair_loop(h: Harness) -> None:
    """A TypeScript/Vite error in the dashboard build check goes back to the agent
    for repair and opens a PR once fixed."""
    turns = 0

    def work(task: AgentTask) -> AgentResult | dict:
        nonlocal turns
        if task.mode == "read_only":
            return {
                "title": "fix(ui): remove duplicate key",
                "summary": "Fixes TS1117.",
            }
        turns += 1
        target = Path(task.workdir) / "ui" / "src" / "guide.ts"
        target.parent.mkdir(parents=True, exist_ok=True)
        if turns == 1:
            target.write_text("export const x = { a: 1, a: 2 };\n")
            return AgentResult(
                runtime="codex", ok=True, text="Updated guide.ts.", session="sess-ui"
            )
        assert "error TS1117" in task.prompt
        target.write_text("export const x = { a: 1 };\n")
        return AgentResult(
            runtime="codex", ok=True, text="Removed duplicate key.", session="sess-ui"
        )

    h.runner.on("self_improve", work)
    h.sandbox.results = [
        CommandResult(exit_code=0),  # tests
        CommandResult(exit_code=0),  # lint
        CommandResult(exit_code=0),  # format
        _failing(
            "src/guide.ts(1518,5): error TS1117: An object literal cannot have multiple properties with the same name."
        ),
        CommandResult(exit_code=0),  # tests
        CommandResult(exit_code=0),  # lint
        CommandResult(exit_code=0),  # format
        CommandResult(exit_code=0),  # dashboard passes after repair
    ]
    await _improve(h)
    assert turns == 2
    assert h.sandbox.runs.count(DASHBOARD) == 2
    [pr] = h.forge.writes_of("create_service_pr")
    assert "dashboard: `" in pr["body"]


async def test_run_checks_runs_remaining_dashboard_check_locally_when_lab_lacks_npm(
    h: Harness, tmp_path: Path
) -> None:
    """When the test machine runs Python checks but skips ``dashboard`` (no ``npm``),
    ``run_checks`` runs only ``dashboard`` in the local sandbox without re-running
    Python checks."""
    from types import SimpleNamespace

    from auto_maintainer.playbooks.self_improve import CHECKS, run_checks

    steps: list[str] = []

    async def fake_step(text: str) -> None:
        steps.append(text)

    async def lab_without_npm(lab, path, checks, *, mirror=None, on_step=None):
        return [
            (n, argv, CommandResult(exit_code=0, duration_seconds=1.0))
            for n, argv, _ in checks
            if n != "dashboard"
        ]

    ctx = SimpleNamespace(
        service=SimpleNamespace(self_improve_lab="cpu-box"),
        report_step=fake_step,
        run_lab_checks=lab_without_npm,
        sandbox=h.sandbox,
    )
    out = await run_checks(ctx, tmp_path, mirror="https://mirror.example/simple")  # type: ignore[arg-type]
    assert [n for n, _, _ in out] == [n for n, _, _ in CHECKS]
    assert h.sandbox.runs == [DASHBOARD]
    assert any(
        "Running remaining checks in local sandbox: dashboard" in s for s in steps
    )


async def test_lab_run_self_checks_runs_dashboard_and_skips_when_npm_missing(
    h: Harness, tmp_path: Path, monkeypatch
) -> None:
    """``LabExecutor.run_self_checks`` runs the dashboard build on the lab with an
    absolute ``npm_config_cache`` when ``npm`` is present, and skips only ``dashboard``
    when the probe reports ``NPM=0``."""
    from auto_maintainer.domain.settings import LabMachine
    from auto_maintainer.labs import executor as lab_exec
    from auto_maintainer.labs.executor import LabExecutor
    from auto_maintainer.playbooks.self_improve import CHECKS
    from auto_maintainer.testing.fakes import FakeLabHost

    repo = tmp_path / "repo"
    (repo / "ui").mkdir(parents=True)
    (repo / "ui" / "package.json").write_text("{}\n")

    async def fake_files(source: str) -> tuple[list[str], list[str]]:
        return ["ui/package.json"], []

    monkeypatch.setattr(lab_exec, "checkout_files", fake_files)

    host = FakeLabHost("cpu-box")
    host.results = [
        CommandResult(exit_code=0, stdout="HOME=/home/lab\nNPM=1\n"),  # probe
        CommandResult(exit_code=0),  # tar unpack
        CommandResult(exit_code=0),  # uv sync --offline
        CommandResult(exit_code=0),  # tests
        CommandResult(exit_code=0),  # lint
        CommandResult(exit_code=0),  # format
        CommandResult(exit_code=0),  # dashboard
        CommandResult(exit_code=0),  # cleanup
    ]
    runner = LabExecutor({"cpu-box": host}, {}, h.store, h.clock)
    runner.machines = {"cpu-box": LabMachine(host="cpu.internal", workdir="am-labs")}

    out = await runner.run_self_checks("cpu-box", repo, CHECKS)
    assert out is not None
    assert [n for n, _, _ in out] == ["tests", "lint", "format", "dashboard"]
    dash_cmds = [
        (cmd, cwd, env) for cmd, cwd, env in host.commands if "npm run build" in cmd
    ]
    assert len(dash_cmds) == 1
    assert (
        dash_cmds[0][2]["npm_config_cache"] == "/home/lab/am-labs/self-check-cache/npm"
    )
    assert dash_cmds[0][2]["UV_CACHE_DIR"] == "/home/lab/am-labs/self-check-cache/uv"

    # When probe reports NPM=0, Python checks run on the lab and dashboard is omitted.
    host.commands.clear()
    host.results = [
        CommandResult(exit_code=0, stdout="HOME=/home/lab\nNPM=0\n"),  # probe
        CommandResult(exit_code=0),  # tar unpack
        CommandResult(exit_code=0),  # uv sync --offline
        CommandResult(exit_code=0),  # tests
        CommandResult(exit_code=0),  # lint
        CommandResult(exit_code=0),  # format
        CommandResult(exit_code=0),  # cleanup
    ]
    steps: list[str] = []

    async def capture(msg: str) -> None:
        steps.append(msg)

    partial = await runner.run_self_checks("cpu-box", repo, CHECKS, on_step=capture)
    assert partial is not None
    assert [n for n, _, _ in partial] == ["tests", "lint", "format"]
    assert not any("npm run build" in cmd for cmd, _, _ in host.commands)
    assert any("npm not installed" in s for s in steps)
