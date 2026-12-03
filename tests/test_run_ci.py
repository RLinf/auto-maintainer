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

"""Run CI: the one step that gets CI going on a PR's head, run as the person who
pressed it."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.run_ci import plan_run_ci
from auto_maintainer.domain.snapshot import CheckConclusion, CheckRun, CheckStatus
from auto_maintainer.testing.demo import build_demo
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.web.app import create_app

REPO = "acme/widget"


def _check(run_id: int, status: str, conclusion: str | None, attempt: int = 1):
    return CheckRun(
        id=run_id * 10 + attempt,
        name=f"job-{run_id}",
        workflow=f"wf-{run_id}",
        status=CheckStatus(status),
        conclusion=CheckConclusion(conclusion) if conclusion else None,
        run_id=run_id,
        run_attempt=attempt,
    )


@pytest.mark.parametrize(
    ("labels", "checks", "state", "reruns"),
    [
        ([], [_check(1, "completed", "success")], "gated", []),
        (["run-ci"], [_check(1, "completed", "failure", 2)], "failed", [(1, 2)]),
        (
            ["run-ci"],
            [_check(1, "completed", "failure"), _check(2, "in_progress", None)],
            "failed",
            [(1, 1)],
        ),
        (["run-ci"], [_check(2, "in_progress", None)], "running", []),
        (["run-ci"], [_check(1, "completed", "success")], "passed", []),
        (["run-ci"], [], "none", []),
        (
            ["run-ci"],
            [_check(1, "completed", "success"), _check(2, "queued", "action_required")],
            "approval",
            [],
        ),
    ],
)
def test_run_ci_does_the_one_step_ci_needs(
    labels: list[str], checks: list[CheckRun], state: str, reruns: list
) -> None:
    pr = make_pr(labels=labels, checks=checks)
    plan = plan_run_ci(pr, "run-ci")
    assert plan.state == state
    assert [(r.run_id, r.attempt) for r in plan.reruns] == reruns
    assert plan.can_run is (state in ("gated", "failed", "approval"))


def test_without_a_gate_label_failed_runs_are_rerun() -> None:
    pr = make_pr(labels=[], checks=[_check(3, "completed", "timed_out")])
    plan = plan_run_ci(pr, None)
    assert plan.state == "failed" and plan.reruns[0].run_id == 3


@pytest.fixture
async def demo(tmp_path: Path):
    h = await build_demo(tmp_path)
    h.forge.set_permission(REPO, "walt", Permission.WRITE)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    yield h, app
    await h.close()


@contextlib.asynccontextmanager
async def _as(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


async def test_pressing_run_ci_adds_the_gate_then_reruns_what_failed(demo) -> None:
    h, app = demo
    async with _as(app, "walt") as walt:
        detail = (await walt.get(f"/api/prs/{REPO}/43")).json()
        assert detail["run_ci"]["state"] == "gated"
        assert detail["run_ci"]["label"] == "run-ci"
        first = await walt.post(f"/api/prs/{REPO}/43/ci")
        assert first.status_code == 200, first.text
        await h.settle()
        assert "run-ci" in h.forge.prs[(REPO, 43)].labels
        # the PR page sees it at once, and now offers to rerun the failed run
        detail = (await walt.get(f"/api/prs/{REPO}/43")).json()
        assert "run-ci" in detail["pr"]["labels"]
        assert detail["run_ci"]["state"] == "failed"
        second = await walt.post(f"/api/prs/{REPO}/43/ci")
        assert second.status_code == 200, second.text
        await h.settle()
        assert [w["run_id"] for w in h.forge.writes_of("rerun_failed_jobs")] == [11]
        # pressing again at the same attempt does not rerun twice
        await walt.post(f"/api/prs/{REPO}/43/ci")
        await h.settle()
        assert len(h.forge.writes_of("rerun_failed_jobs")) == 1
        assert (await walt.get(f"/api/audit?repo={REPO}")).status_code == 403, (
            "a reviewer does not see the audit log"
        )
    async with _as(app, "maria") as maria:
        audit = (await maria.get(f"/api/audit?repo={REPO}")).json()
        assert any(a["actor"] == "walt" and "approved" in a["summary"] for a in audit)


async def test_run_ci_reruns_past_the_rerun_budget(demo) -> None:
    from auto_maintainer.domain.actions import (
        ActionKind,
        ActionStatus,
        RerunPayload,
        make_action,
    )
    from auto_maintainer.domain.records import ActionRecord

    h, app = demo
    pr = h.forge.prs[(REPO, 43)]
    h.forge.put_pr(pr.model_copy(update={"labels": [*pr.labels, "run-ci"]}))
    # Earlier automatic reruns of run 11 at this head used the whole budget.
    for n in range(2):
        await h.store.add_action(
            ActionRecord(
                action=make_action(
                    ActionKind.CI_RERUN_FAILED,
                    REPO,
                    RerunPayload(run_id=11),
                    number=43,
                    head_sha=pr.head_sha,
                    discriminator=f"earlier:{n}",
                ),
                status=ActionStatus.EXECUTED,
            )
        )
    async with _as(app, "walt") as walt:
        out = await walt.post(f"/api/prs/{REPO}/43/ci")
        assert out.status_code == 200, out.text
        assert out.json()["plan"]["state"] == "failed"
        await h.settle()
    assert [w["run_id"] for w in h.forge.writes_of("rerun_failed_jobs")] == [11]


async def test_there_is_nothing_to_run_when_ci_passed(demo) -> None:
    h, app = demo
    async with _as(app, "maria") as maria:
        await maria.post(f"/api/prs/{REPO}/42/ci")
        await h.settle()
        detail = (await maria.get(f"/api/prs/{REPO}/42")).json()
        assert detail["run_ci"]["state"] == "passed"
        again = await maria.post(f"/api/prs/{REPO}/42/ci")
        assert again.status_code == 409 and "passed" in again.text
    async with _as(app, "eve") as eve:
        assert (await eve.post(f"/api/prs/{REPO}/42/ci")).status_code == 403


async def test_a_maintainer_turns_on_automatic_flaky_reruns_in_one_step(demo) -> None:
    from auto_maintainer.domain.actions import ActionKind, Autonomy

    h, app = demo
    async with _as(app, "walt") as walt:
        view = (await walt.get(f"/api/repos/{REPO}/agreement")).json()
        assert view["levels"]["ci.rerun_failed"] == "auto"  # the demo already runs it
        assert view["levels"]["lab.reproduce"] == "shadow"
        assert view["can_configure"] is False
        proposed = (
            await walt.put(
                f"/api/repos/{REPO}/policy/label.ci_gate", json={"level": "auto"}
            )
        ).json()
        assert proposed["applied"] is False
        assert (
            await walt.put(
                f"/api/repos/{REPO}/policy/memory.commit", json={"level": "auto"}
            )
        ).status_code == 422
        assert (
            await walt.put(f"/api/repos/{REPO}/policy/nothing", json={"level": "auto"})
        ).status_code == 404
    async with _as(app, "maria") as maria:
        applied = (
            await maria.put(
                f"/api/repos/{REPO}/policy/label.ci_gate", json={"level": "auto"}
            )
        ).json()
        assert applied["applied"] is True
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    assert profile.policy[ActionKind.LABEL_CI_GATE].level == Autonomy.AUTO


def test_ci_a_maintainer_must_approve_is_not_passed() -> None:
    """GitHub holds a first-time contributor's workflows until a maintainer approves
    them: they have not run, so CI has neither passed nor failed."""
    from auto_maintainer.domain.merge_gate import AWAITING_APPROVAL

    held = _check(2, "queued", "action_required")
    pr = make_pr(labels=["run-ci"], checks=[_check(1, "completed", "success"), held])
    plan = plan_run_ci(pr, "run-ci")
    assert plan.waiting == ["wf-2"] and plan.approve_url and not held.failed
    assert held.awaiting_approval
    assert AWAITING_APPROVAL.startswith("waiting for a maintainer to approve")


async def test_ci_held_for_approval_is_approved_and_run_as_the_person(demo) -> None:
    from auto_maintainer.domain.settings import UserToken

    h, app = demo
    held = _check(7, "queued", "action_required")
    h.forge.put_pr(make_pr(number=50, labels=["run-ci"], checks=[held]))
    await h.poll()
    async with _as(app, "walt") as walt:
        detail = (await walt.get(f"/api/prs/{REPO}/50")).json()
        assert detail["run_ci"]["state"] == "approval"
        assert detail["run_ci"]["approve_runs"] == [7]
        refused = await walt.post(f"/api/prs/{REPO}/50/ci")
        assert refused.status_code == 403, "only with walt's own GitHub sign-in"
        await h.service.a.user_tokens.set("walt", UserToken(token="t"))
        out = (await walt.post(f"/api/prs/{REPO}/50/ci")).json()
        assert out["actions"][0]["kind"] == "ci.approve_run"
        await h.settle()
    [approved] = h.forge.writes_of("approve_workflow_run")
    assert approved["run_id"] == 7 and approved["by"] == "walt", (
        "as walt, not the service"
    )


async def test_after_a_ci_action_the_pr_is_read_again_as_its_runs_start(
    demo,
) -> None:
    """The forge moves runs from waiting to running a little after a rerun or an
    approval: the PR is read again on a schedule, besides at once, so its page
    shows the runs going without waiting for the next poll."""
    import asyncio

    h, app = demo
    reads: list[int] = []
    refresh = h.service._refresh_pr

    async def counted(repo: str, number: int) -> None:
        reads.append(number)
        await refresh(repo, number)

    h.service._refresh_pr = counted
    h.service.settle_seconds = (0.05, 0.05)
    async with _as(app, "walt") as walt:
        await walt.post(f"/api/prs/{REPO}/43/ci")  # adds the CI gate label
        await h.settle()
        assert reads.count(43) >= 1, "at once"
        settle_tasks = [
            t
            for t in list(h.service._background_tasks)
            if t.get_name().startswith("settle-")
        ]
        if settle_tasks:
            await asyncio.gather(*settle_tasks)
    assert reads.count(43) == 3, "and twice more while the runs start"


async def test_after_an_approval_the_pr_is_read_again_as_the_forge_counts_it(
    demo,
) -> None:
    """GitHub counts an approval in the PR's review decision a moment after the
    call returns: the PR is read again on a schedule, so the Merge scheduling page
    sees it schedulable without waiting for the next poll."""
    import asyncio

    from auto_maintainer.domain.settings import UserToken

    h, app = demo
    reads: list[int] = []
    refresh = h.service._refresh_pr

    async def counted(repo: str, number: int) -> None:
        reads.append(number)
        await refresh(repo, number)

    h.service._refresh_pr = counted
    h.service.settle_seconds = (0.05, 0.05)
    await h.service.a.user_tokens.set("walt", UserToken(token="w"))
    async with _as(app, "walt") as walt:
        out = await walt.post(f"/api/prs/{REPO}/43/approve", json={})
        assert out.status_code == 200, out.text
        await h.settle()
        assert reads.count(43) >= 1, "at once"
        settle_tasks = [
            t
            for t in list(h.service._background_tasks)
            if t.get_name().startswith("settle-")
        ]
        if settle_tasks:
            await asyncio.gather(*settle_tasks)
    assert reads.count(43) == 3, "and twice more while the forge catches up"


async def test_test_harnesses_skip_settle_sleeps_and_keep_settle_out_of_install_tasks(
    demo,
) -> None:
    h, app = demo
    assert h.service.settle_seconds == ()
    assert not any(
        t.get_name().startswith("settle-") for t in h.service._background_tasks
    )
    assert not h.service._install_tasks

    h.service.settle_seconds = (60.0,)
    async with _as(app, "walt") as walt:
        await walt.post(f"/api/prs/{REPO}/43/ci")
        await h.settle()
    settle_tasks = [
        t for t in h.service._background_tasks if t.get_name().startswith("settle-")
    ]
    assert len(settle_tasks) == 1
    assert not h.service._install_tasks
