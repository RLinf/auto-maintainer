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

"""Default-branch (main) post-merge CI monitoring, alerts, diagnosis, rerun, and agent fix."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import respx

from auto_maintainer.domain.actions import ActionKind, ProposalState
from auto_maintainer.domain.agents import AgentResult, TaskKind
from auto_maintainer.domain.branch_ci import (
    branch_failing_checks,
    branch_rerun_targets,
    evaluate_branch_checks,
)
from auto_maintainer.domain.dispatch import MemberDispatchProfile
from auto_maintainer.domain.profile import Ci, CiStart, RepoProfile
from auto_maintainer.domain.settings import UserToken
from auto_maintainer.domain.snapshot import (
    CheckConclusion,
    CheckRun,
    CheckStatus,
    PrState,
)
from auto_maintainer.forges.github import (
    GitHubClient,
    GitHubReader,
    StaticTokenProvider,
)
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app
from auto_maintainer.web.feishu_bot import _handle_card_action

REPO = "acme/widget"
MAIN_SHA = "d" * 40
T0 = datetime(2026, 6, 10, 9, 0, tzinfo=UTC)


def _check(
    cid: int,
    name: str,
    status: CheckStatus = CheckStatus.COMPLETED,
    conclusion: CheckConclusion | None = CheckConclusion.FAILURE,
    *,
    run_id: int | None = 555,
    workflow: str | None = "CI",
    attempt: int | None = 1,
    details_url: str | None = None,
    summary: str | None = None,
) -> CheckRun:
    return CheckRun(
        id=cid,
        name=name,
        workflow=workflow,
        status=status,
        conclusion=conclusion,
        run_id=run_id,
        run_attempt=attempt,
        details_url=details_url
        or (
            f"https://github.com/{REPO}/actions/runs/{run_id}/job/{cid}"
            if run_id
            else None
        ),
        summary=summary,
    )


@contextlib.asynccontextmanager
async def _client(
    h: Harness, data_dir: Path, login: str = "maria"
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(h.service, data_dir=data_dir, allow_dev_login=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as c:
        await c.get(f"/auth/dev?login={login}")
        c.headers["x-am-csrf"] = c.cookies.get("am_csrf") or ""
        yield c


async def test_github_commit_checks_extracts_run_id_attempt_and_summary() -> None:
    """GitHub commit_checks parses run_id, run_attempt, and output summary from check-runs."""
    with respx.mock(base_url="https://api.github.com") as router:
        router.get(f"/repos/{REPO}/commits/{MAIN_SHA}/check-runs").respond(
            200,
            json={
                "total_count": 2,
                "check_runs": [
                    {
                        "id": 9001,
                        "name": "unit-tests",
                        "status": "completed",
                        "conclusion": "failure",
                        "html_url": f"https://github.com/{REPO}/actions/runs/777888/job/9001",
                        "details_url": f"https://github.com/{REPO}/actions/runs/777888/job/9001",
                        "output": {
                            "title": "pytest failed",
                            "summary": "AssertionError: 1 != 2",
                        },
                    },
                    {
                        "id": 9002,
                        "name": "lint",
                        "status": "completed",
                        "conclusion": "failure",
                        "html_url": f"https://github.com/{REPO}/actions/runs/777999/attempts/2/job/9002",
                    },
                ],
            },
        )
        router.get(f"/repos/{REPO}/commits/{MAIN_SHA}/status").respond(
            200, json={"statuses": []}
        )
        gh = GitHubClient(StaticTokenProvider(token="tok"))
        try:
            checks = await GitHubReader(gh).commit_checks(REPO, MAIN_SHA)
        finally:
            await gh.aclose()
    assert len(checks) == 2
    assert checks[0].run_id == 777888
    assert checks[0].run_attempt is None
    assert checks[0].summary == "AssertionError: 1 != 2"
    assert checks[1].run_id == 777999
    assert checks[1].run_attempt == 2


def test_evaluate_branch_checks_and_rerun_targets() -> None:
    """Branch check evaluation excludes gate/summary/optional jobs and deduplicates runs."""
    profile = RepoProfile(
        repo=REPO,
        ci=Ci(
            start=CiStart(
                gate_jobs=["gate"],
                summary_jobs=["ci-summary"],
                optional_checks=["docs-optional"],
            ),
            cancelled_is_failure=False,
        ),
    )
    checks = [
        _check(1, "gate", conclusion=CheckConclusion.FAILURE, run_id=20),
        _check(2, "ci-summary", conclusion=CheckConclusion.FAILURE, run_id=20),
        _check(3, "docs-optional", conclusion=CheckConclusion.FAILURE, run_id=20),
        _check(4, "unit-a", conclusion=CheckConclusion.FAILURE, run_id=20),
        _check(5, "unit-b", conclusion=CheckConclusion.FAILURE, run_id=20),
        _check(6, "build", conclusion=CheckConclusion.SUCCESS, run_id=20),
        _check(
            7, "slow", conclusion=CheckConclusion.CANCELLED, run_id=21, workflow="Slow"
        ),
    ]
    state, real, cancelled, running, passed, _ = evaluate_branch_checks(checks, profile)
    assert state == "failed"
    assert [c.name for c in real] == ["unit-a", "unit-b"]
    assert [c.name for c in cancelled] == ["slow"]
    assert running == 0
    assert passed == 1
    assert [c.name for c in branch_failing_checks(checks, profile)] == [
        "unit-a",
        "unit-b",
    ]
    assert [t.run_id for t in branch_rerun_targets(checks, profile)] == [20]


async def test_poller_branch_ci_alerts_feishu_once_with_actions(tmp_path: Path) -> None:
    """Poller detects failing main CI, sends one Feishu alert with buttons, and deduplicates."""
    h = await Harness.create(tmp_path)
    try:
        h.feishu.app_configured = True
        h.service.info.base_url = "https://am.example.com"
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.store.set_state(
            f"feishu_digest_config:{REPO}",
            {"chat_id": "oc_team_chat", "ci_group_alerts": True},
        )
        merged_pr = make_pr(
            number=88,
            title="Refactor training loop",
            author="dev1",
            state=PrState.MERGED,
            updated_at=T0,
        )
        await h.store.save_snapshot(merged_pr)

        h.forge.commit_check_runs[(REPO, MAIN_SHA)] = [
            _check(
                101,
                "unit-tests",
                conclusion=CheckConclusion.FAILURE,
                run_id=501,
                summary="FAILED tests/test_train.py::test_step - RuntimeError: boom",
            ),
            _check(102, "lint", conclusion=CheckConclusion.SUCCESS, run_id=501),
        ]

        snap = await h.service.poller.poll_branch_ci(REPO)
        await h.settle()
        assert snap is not None
        assert snap.state == "failed"
        assert len(snap.recent_merged_prs) == 1
        assert snap.recent_merged_prs[0].number == 88

        # Both maintainer DM and team group card were sent once.
        assert [dest for dest, _ in h.feishu.sent_user_cards] == ["ou_maria"]
        assert len(h.feishu.sent_cards) == 1
        card = h.feishu.sent_user_cards[0][1]
        assert "main" in card["header"]["title"]["content"]
        md = "\n".join(
            str(el.get("content") or "")
            for el in card.get("elements") or []
            if el.get("tag") == "markdown"
        )
        assert "unit-tests" in md
        assert "#88" in md
        assert "RuntimeError: boom" in md

        action_block = next(el for el in card["elements"] if el.get("tag") == "action")
        actions = [b["value"]["am_action"] for b in action_block["actions"]]
        assert actions == ["rerun_branch_ci", "fix_branch_ci", "diagnose_branch_ci"]

        # Polling again at the same SHA with the same failing checks sends NO duplicate.
        await h.service.poller.poll_branch_ci(REPO)
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1
        assert len(h.feishu.sent_cards) == 1
    finally:
        await h.close()


async def test_branch_ci_api_rerun_diagnose_and_fix_fork_only(tmp_path: Path) -> None:
    """API supports viewing main CI, rerunning failed runs, diagnosing, and agent fix -> fork PR only."""
    h = await Harness.create(
        tmp_path,
        layer={
            "policy": {
                "ci.rerun_failed": {"level": "auto"},
                "pr.fix": {"level": "propose"},
            },
            "ci": {"diagnose": "agent", "root_cause": True},
        },
    )
    try:
        assert h.service.a.user_tokens is not None
        await h.service.a.user_tokens.set("maria", UserToken(token="tok"))
        h.forge.commit_check_runs[(REPO, MAIN_SHA)] = [
            _check(
                201,
                "unit-tests",
                conclusion=CheckConclusion.FAILURE,
                run_id=612,
                summary="AssertionError: expected 42",
            )
        ]
        h.forge.job_logs[(REPO, 201)] = (
            "FAILED tests/test_core.py::test_calc - AssertionError: expected 42\n"
        )

        # 1. GET /api/branch-ci refreshes and returns failing state + rerunnable run.
        async with _client(h, tmp_path / "web") as c:
            resp = await c.get("/api/branch-ci?refresh=true")
            assert resp.status_code == 200
            branches = resp.json()["branches"]
            assert len(branches) == 1
            row = branches[0]
            assert row["repo"] == REPO
            assert row["branch"] == "main"
            assert row["state"] == "failed"
            assert [r["run_id"] for r in row["rerunnable_runs"]] == [612]

            # 2. POST /api/repos/{repo}/branch-ci/rerun triggers CI_RERUN_FAILED with number=None.
            rerun_resp = await c.post(f"/api/repos/{REPO}/branch-ci/rerun")
            assert rerun_resp.status_code == 200
            await h.settle()
            assert any(
                w["repo"] == REPO and w["run_id"] == 612
                for w in h.forge.writes_of("rerun_failed_jobs")
            )

            # 3. POST /api/repos/{repo}/branch-ci/diagnose records a branch CiObservation.
            h.runner.queue(
                TaskKind.CI_DIAGNOSE,
                AgentResult(
                    ok=True,
                    runtime="fake",
                    structured={
                        "jobs": [
                            {
                                "job": "unit-tests",
                                "category": "pr_caused",
                                "confidence": 0.9,
                                "evidence": ["AssertionError: expected 42"],
                                "explanation": "Recent merge broke test_calc.",
                            }
                        ]
                    },
                ),
            )
            h.runner.queue(
                TaskKind.CI_ROOT_CAUSE,
                AgentResult(
                    ok=True,
                    runtime="fake",
                    structured={
                        "causes": [
                            {
                                "jobs": ["unit-tests"],
                                "failing": "tests/test_core.py::test_calc",
                                "origin": "base",
                                "cause": "Off-by-one introduced in main.",
                                "culprits": [],
                                "fix": "Return 42 in calc().",
                                "static": False,
                                "evidence": ["AssertionError: expected 42"],
                                "confidence": 0.9,
                            }
                        ]
                    },
                ),
            )
            diag_resp = await c.post(f"/api/repos/{REPO}/branch-ci/diagnose", json={})
            assert diag_resp.status_code == 200
            await h.settle()
            obs = await h.store.list_ci_observations(REPO, sha=MAIN_SHA)
            assert any(
                o.number is None
                and o.check_name == "unit-tests"
                and o.root_cause is not None
                and "Off-by-one" in o.root_cause.cause
                for o in obs
            )

            # 4. POST /api/repos/{repo}/branch-ci/fix drafts a PR_FIX (number=None)
            # that pushes strictly to maria's personal fork (NEVER target repo).
            fix_calls = 0

            def _fix_handler(task: Any) -> AgentResult:
                nonlocal fix_calls
                fix_calls += 1
                if fix_calls == 1:
                    p = Path(task.workdir) / "fix.py"
                    p.write_text("VALUE = 42\n", encoding="utf-8")
                    return AgentResult(
                        ok=True,
                        runtime="fake",
                        text="Fixed calc() to return 42.",
                    )
                return AgentResult(
                    ok=True,
                    runtime="fake",
                    structured={
                        "title": "Fix unit-tests failure on main",
                        "summary": "Restore expected return value in calc().",
                        "fixed": [{"id": "unit-tests", "change": "Set VALUE = 42"}],
                        "skipped": [],
                    },
                )

            h.runner.on(TaskKind.FIX, _fix_handler)
            fix_resp = await c.post(
                f"/api/repos/{REPO}/branch-ci/fix",
                json={"note": "please fix calc"},
            )
            assert fix_resp.status_code == 200
            await h.settle()

            pending = await h.store.list_proposals(ProposalState.PENDING, REPO)
            fix_props = []
            for prop in pending:
                rec = await h.store.get_action(prop.action_id)
                if (
                    rec is not None
                    and rec.action.kind == ActionKind.PR_FIX
                    and rec.action.number is None
                ):
                    fix_props.append((prop, rec))
            assert len(fix_props) == 1
            prop, rec = fix_props[0]
            assert rec.action.payload["base_ref"] == "main"
            assert rec.action.payload["target"] == "pr"

            # Approve proposal as maria -> pushes strictly to maria/widget fork, opens PR against main.
            approve_resp = await c.post(
                f"/api/proposals/{prop.id}/approve",
                json={"as_me": True},
            )
            assert approve_resp.status_code == 200
            await h.settle()

            done_rec = await h.store.get_action(rec.action.id)
            assert done_rec is not None
            assert done_rec.external_ref["fork"] == "maria/widget"
            created_prs = h.forge.writes_of("create_pr")
            assert created_prs
            assert created_prs[-1]["repo"] == REPO
            assert created_prs[-1]["base"] == "main"
            assert created_prs[-1]["head"].startswith("maria:am/pr-")
    finally:
        await h.close()


async def test_feishu_card_actions_for_branch_ci(tmp_path: Path) -> None:
    """Clicking Feishu branch CI buttons invokes rerun/diagnose/fix under the clicker's identity."""
    h = await Harness.create(
        tmp_path,
        layer={"policy": {"ci.rerun_failed": {"level": "auto"}}},
    )
    try:
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        h.forge.commit_check_runs[(REPO, MAIN_SHA)] = [
            _check(301, "unit-tests", conclusion=CheckConclusion.FAILURE, run_id=700)
        ]
        app = create_app(h.service, data_dir=tmp_path / "web", allow_dev_login=True)

        r1 = await _handle_card_action(
            app,
            h.service,
            {"am_action": "rerun_branch_ci", "repo": REPO},
            "ou_maria",
        )
        assert r1["toast"]["type"] == "success"
        await h.settle()
        assert any(
            w["repo"] == REPO and w["run_id"] == 700
            for w in h.forge.writes_of("rerun_failed_jobs")
        )

        r2 = await _handle_card_action(
            app,
            h.service,
            {"am_action": "diagnose_branch_ci", "repo": REPO},
            "ou_maria",
        )
        assert r2["toast"]["type"] == "success"

        r3 = await _handle_card_action(
            app,
            h.service,
            {"am_action": "fix_branch_ci", "repo": REPO},
            "ou_maria",
        )
        assert r3["toast"]["type"] == "success"
    finally:
        await h.close()
