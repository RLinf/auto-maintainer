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

"""M2 tests: migration 0009, issue assignees & member dispatch CRUD, ball-in-court,
team workload & OOO, smart assignee recommendations, SLA radar, My Desk,
AI Sprint/Dispatch planner, Feishu interactive cards, and web API."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.agents import AgentResult, TaskKind
from auto_maintainer.domain.dispatch import (
    IssueAssignee,
    MemberDispatchProfile,
    build_feishu_assignment_card,
    build_feishu_digest_card,
    build_feishu_sla_alert_card,
    compute_dispatch_radar,
    compute_module_affinities,
    compute_my_desk,
    compute_pr_court,
    compute_team_workload,
    recommend_assignees,
)
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.governance import Governance, Member, Role
from auto_maintainer.domain.issues import IssueEvaluation
from auto_maintainer.domain.mainlines import (
    FocusRatio,
    Mainline,
    MainlineDeliverable,
    MainlineRoadmap,
    PrMainlineMatch,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.profile import Ci, CiStart, Labels, RepoProfile
from auto_maintainer.domain.records import PersonAlias, PrAssignee
from auto_maintainer.domain.review import ReviewState
from auto_maintainer.domain.run_ci import has_failing_ci
from auto_maintainer.domain.scoring import Evaluation
from auto_maintainer.domain.snapshot import (
    CheckRun,
    IssueSnapshot,
    PrFile,
    PrSnapshot,
    PrState,
    Review,
)
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app
from auto_maintainer.web.auth import User
from auto_maintainer.web.chat import (
    ProposedAction,
    _chat_assign,
    _chat_exclude_reviewer,
    _chat_run_ci,
)
from auto_maintainer.web.feishu_bot import handle_feishu_message

REPO = "acme/widget"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _pr(
    number: int,
    title: str,
    *,
    author: str = "contrib",
    hours_ago: float = 20.0,
    failing: bool = False,
    draft: bool = False,
    paths: list[str] | None = None,
) -> PrSnapshot:
    ts = NOW - timedelta(hours=hours_ago)
    checks = (
        [CheckRun(id=1, name="unit", status="completed", conclusion="failure")]
        if failing
        else []
    )
    return PrSnapshot(
        repo=REPO,
        number=number,
        title=title,
        body="",
        author=author,
        is_draft=draft,
        base_ref="main",
        head_ref=f"feat/pr-{number}",
        head_sha=f"{number:040x}",
        url=f"https://github.com/{REPO}/pull/{number}",
        labels=[],
        checks=checks,
        files=[PrFile(path=p, additions=10, deletions=2) for p in (paths or [])],
        additions=10,
        deletions=2,
        created_at=ts,
        updated_at=ts,
    )


def _issue(number: int, title: str, *, hours_ago: float = 30.0) -> IssueSnapshot:
    ts = NOW - timedelta(hours=hours_ago)
    return IssueSnapshot(
        repo=REPO,
        number=number,
        title=title,
        body="details",
        author="user1",
        url=f"https://github.com/{REPO}/issues/{number}",
        labels=["bug"],
        created_at=ts,
        updated_at=ts,
    )


@contextlib.asynccontextmanager
async def _client(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


def test_court_workload_recommendations_radar_mydesk_and_cards() -> None:
    pr1 = _pr(1, "feat: hw arm driver", hours_ago=24, paths=["drivers/hw/arm.py"])
    pr2 = _pr(2, "fix: sim crash", hours_ago=40, paths=["envs/sim/run.py"])
    pr3 = _pr(3, "feat: gripper", hours_ago=10, failing=True, author="bob")
    pr4 = _pr(4, "docs: readme", hours_ago=5, author="alice")

    pas = [
        PrAssignee(
            repo=REPO,
            number=2,
            login="alice",
            role="reviewer",
            kind="assigned",
            by="maria",
            at=NOW,
        ),
        PrAssignee(
            repo=REPO,
            number=3,
            login="bob",
            role="owner",
            kind="claimed",
            by="bob",
            at=NOW,
        ),
        PrAssignee(
            repo=REPO,
            number=4,
            login="alice",
            role="owner",
            kind="claimed",
            by="alice",
            at=NOW,
        ),
    ]
    by_pr: dict[int, list[PrAssignee]] = {}
    for a in pas:
        by_pr.setdefault(a.number, []).append(a)

    c1 = compute_pr_court(
        pr1,
        ReviewState.NEW_REVIEW,
        by_pr.get(1, []),
        tier="P0",
        critical_path=True,
        now=NOW,
    )
    c2 = compute_pr_court(
        pr2, ReviewState.NEW_REVIEW, by_pr.get(2, []), tier="P1", now=NOW
    )
    c3 = compute_pr_court(
        pr3, ReviewState.UP_TO_DATE, by_pr.get(3, []), tier="P0", now=NOW
    )
    c4 = compute_pr_court(
        pr4, ReviewState.UP_TO_DATE, by_pr.get(4, []), tier="P2", now=NOW
    )

    assert c1.court == "triage" and c1.overdue is True
    assert c2.court == "reviewer" and c2.overdue is True
    assert c3.court == "ci"
    assert c4.court == "merge" and c4.overdue is False

    gov = Governance(
        repo=REPO,
        roles=[Role(id="maintainer", name="Maintainer", level=2, maintains=True)],
        members=[
            Member(login="alice", role="maintainer", areas=["envs/sim"]),
            Member(login="bob", role="maintainer", areas=["drivers/hw"]),
            Member(login="carol", role="maintainer", areas=["drivers/hw"]),
        ],
    )
    profiles = [
        MemberDispatchProfile(
            repo=REPO, login="alice", weekly_review_cap=1, weekly_owner_cap=1
        ),
        MemberDispatchProfile(
            repo=REPO,
            login="bob",
            weekly_review_cap=6,
            ooo_until="2026-12-20",
            ooo_note="Vacation",
        ),
        MemberDispatchProfile(
            repo=REPO,
            login="carol",
            weekly_review_cap=6,
            focus_areas=["drivers/hw"],
            feishu_open_id="ou_carol",
        ),
    ]
    workloads = compute_team_workload(
        governance=gov,
        dispatch_profiles=profiles,
        pr_assignees=pas,
        issue_assignees=[],
        open_pr_nums={1, 2, 3, 4},
        open_issue_nums={10},
        courts={1: c1, 2: c2, 3: c3, 4: c4},
        aliases=[PersonAlias(login="carol", alias="卡罗尔", set_by="maria")],
        now=NOW,
    )
    w_by_login = {w.login: w for w in workloads}
    assert w_by_login["bob"].status == "ooo"
    assert w_by_login["alice"].status == "overloaded"
    assert w_by_login["carol"].status == "available"

    # Carol should be recommended for PR #1 (drivers/hw): Bob is OOO, Alice is overloaded
    sugs = recommend_assignees(
        title=pr1.title,
        paths=["drivers/hw/arm.py"],
        workloads=workloads,
        exclude_logins={pr1.author},
    )
    assert sugs and sugs[0].login == "carol"
    assert all(s.login != "bob" for s in sugs)

    iss10 = _issue(10, "Critical crash on boot")
    iev10 = IssueEvaluation(
        repo=REPO, number=10, title=iss10.title, category="bug", tier="P0", total=90.0
    )
    alerts = compute_dispatch_radar(
        repo=REPO,
        open_prs=[pr1, pr2, pr3, pr4],
        courts={1: c1, 2: c2, 3: c3, 4: c4},
        pr_evals={
            1: Evaluation(repo=REPO, number=1, title=pr1.title, total=85.0, tier="P0"),
            2: Evaluation(repo=REPO, number=2, title=pr2.title, total=70.0, tier="P1"),
            3: Evaluation(repo=REPO, number=3, title=pr3.title, total=82.0, tier="P0"),
        },
        pr_alignments={
            1: PrMainlineMatch(
                repo=REPO, number=1, mainline_id="hw", alignment="critical_path"
            )
        },
        roadmap=MainlineRoadmap(
            mainlines=[
                Mainline(
                    id="hw",
                    title="Real Hardware",
                    priority="P0",
                    deliverables=[
                        MainlineDeliverable(id="d1", title="Arm v2", owner="alice")
                    ],
                )
            ]
        ),
        open_issues=[iss10],
        issue_evals={10: iev10},
        issue_assignees=[],
        pr_suggestions={1: sugs, 2: [], 3: [], 4: []},
        issue_suggestions={10: sugs},
        now=NOW,
    )
    kinds = {a.kind for a in alerts}
    assert {
        "unstaffed_pr",
        "review_overdue",
        "ci_blocked_critical",
        "unowned_p0_issue",
    } <= kinds

    desk = compute_my_desk(
        login="alice",
        open_prs=[pr1, pr2, pr3, pr4],
        courts={1: c1, 2: c2, 3: c3, 4: c4},
        pr_assignees=pas,
        pr_evals={},
        pr_alignments={},
        roadmap=MainlineRoadmap(
            mainlines=[
                Mainline(
                    id="hw",
                    title="Real Hardware",
                    priority="P0",
                    deliverables=[
                        MainlineDeliverable(id="d1", title="Arm v2", owner="alice")
                    ],
                )
            ]
        ),
        reconciliation=None,
        open_issues=[iss10],
        issue_assignees=[
            IssueAssignee(
                repo=REPO, number=10, login="alice", role="owner", by="maria", at=NOW
            )
        ],
        issue_evals={10: iev10},
        workloads=workloads,
    )
    assert [p.number for p in desk.blocking_others] == [2]
    assert [p.number for p in desk.ready_to_land] == [4]
    assert len(desk.my_tasks) == 2

    # Feishu card builders
    d_card = build_feishu_digest_card(
        REPO,
        focus_ratio=FocusRatio(critical_path=1, on_track=1, off_track=2, total_open=4),
        summaries=[],
        court_counts={"triage": 1, "reviewer": 1, "author": 0, "ci": 1, "merge": 1},
        sla_alerts=alerts,
        gaps_count=1,
    )
    assert d_card["header"]["template"] == "red"
    assert "Daily Progress Digest" in d_card["header"]["title"]["content"]

    s_card = build_feishu_sla_alert_card(REPO, alerts)
    assert "SLA Radar Alert" in s_card["header"]["title"]["content"]

    a_card = build_feishu_assignment_card(
        REPO,
        kind="pr",
        number=1,
        title=pr1.title,
        role="reviewer",
        assignee_login="carol",
        assigned_by="maria",
        feishu_open_id="ou_carol",
        reason="area match",
    )
    assert "<at id=ou_carol></at>" in a_card["elements"][0]["content"]


def test_unreviewed_or_ci_gated_prs_are_never_ci_blocked() -> None:
    profile = RepoProfile(
        repo=REPO,
        labels=Labels(roles={"ci_gate": "run-ci"}),
        ci=Ci(
            start=CiStart(
                gate_jobs=["check-changes", "ci-test-finish"],
                summary_jobs=["ci-test-finish"],
            )
        ),
    )

    # 1. Unreviewed PR with failing CI stays in triage (if unassigned) or reviewer (if assigned)
    unreviewed = _pr(10, "feat: new env", failing=True, author="contrib")
    c_unstaffed = compute_pr_court(unreviewed, ReviewState.NEW_REVIEW, [], now=NOW)
    assert c_unstaffed.court == "triage"

    reviewer = [
        PrAssignee(
            repo=REPO,
            number=10,
            login="alice",
            role="reviewer",
            kind="assigned",
            by="maria",
            at=NOW,
        )
    ]
    c_assigned = compute_pr_court(unreviewed, ReviewState.NEW_REVIEW, reviewer, now=NOW)
    assert c_assigned.court == "reviewer"
    c_followup = compute_pr_court(
        unreviewed, ReviewState.FOLLOWUP_REVIEW, reviewer, now=NOW
    )
    assert c_followup.court == "reviewer"

    # 2. Gate/summary jobs failing without `run-ci` label are NOT CI failures
    gated_pr = PrSnapshot(
        repo=REPO,
        number=11,
        title="feat: gated ci",
        body="",
        author="contrib",
        base_ref="main",
        head_ref="feat/gated",
        head_sha="b" * 40,
        url=f"https://github.com/{REPO}/pull/11",
        labels=[],
        checks=[
            CheckRun(
                id=1, name="check-changes", status="completed", conclusion="failure"
            ),
            CheckRun(
                id=2, name="ci-test-finish", status="completed", conclusion="failure"
            ),
        ],
        created_at=NOW,
        updated_at=NOW,
    )
    assert has_failing_ci(gated_pr, profile) is False
    c_gated = compute_pr_court(
        gated_pr,
        ReviewState.UP_TO_DATE,
        reviewer,
        ci_failed=has_failing_ci(gated_pr, profile),
        now=NOW,
    )
    assert c_gated.court == "merge"

    # 3. A real non-gate job failing after review IS CI blocked
    real_fail_pr = gated_pr.model_copy(
        update={
            "checks": [
                *gated_pr.checks,
                CheckRun(id=3, name="lint", status="completed", conclusion="failure"),
            ]
        }
    )
    assert has_failing_ci(real_fail_pr, profile) is True
    c_real_fail = compute_pr_court(
        real_fail_pr,
        ReviewState.UP_TO_DATE,
        reviewer,
        ci_failed=has_failing_ci(real_fail_pr, profile),
        now=NOW,
    )
    assert c_real_fail.court == "ci"


@pytest.mark.asyncio
async def test_dispatch_store_web_api_plan_and_feishu_digest(tmp_path: Path) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.forge.set_permission(REPO, "alice", Permission.WRITE)
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.feishu.webhook_configured = True
        h.feishu.app_configured = True

        pr1 = _pr(
            201, "feat: real robot arm", author="contrib", paths=["drivers/arm.py"]
        )
        h.forge.prs[(REPO, 201)] = pr1
        await h.store.save_snapshot(pr1)

        iss1 = _issue(301, "P0 crash in scheduler")
        h.forge.issues[(REPO, 301)] = iss1
        await h.store.save_issue_snapshot(iss1)
        await h.store.save_issue_evaluation(
            IssueEvaluation(
                repo=REPO,
                number=301,
                title=iss1.title,
                category="bug",
                tier="P0",
                total=92.0,
            )
        )

        # Verify migration 0009 store CRUD directly
        ia = await h.store.add_issue_assignee(
            IssueAssignee(
                repo=REPO, number=301, login="bob", role="owner", by="maria", at=NOW
            )
        )
        assert ia.login == "bob"
        assert len(await h.store.list_issue_assignees(REPO, 301)) == 1
        assert await h.store.remove_issue_assignee(REPO, 301, "bob", "owner") is True
        assert await h.store.list_issue_assignees(REPO, 301) == []

        # Disabled digest tick sends ZERO Feishu cards and runs ZERO agents
        await h.emit(Event(kind=EventKind.SCHEDULE_TICK, payload={"name": "stale"}))
        assert h.feishu.sent_cards == []
        assert not any(t.kind == TaskKind.MAINLINE_PLAN for t in h.runner.tasks)

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # Pre-bind alice's verified Feishu open_id (only owner/admin or bot verification sets ou_...)
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="alice", feishu_open_id="ou_alice")
        )

        # Non-maintainer alice can update HER OWN profile (keeping her bound ou_alice),
        # but gets 403 for bob's profile
        async with _client(app, "alice") as ca:
            own = await ca.put(
                f"/api/repos/{REPO}/dispatch/members/alice",
                json={
                    "weekly_review_cap": 8,
                    "weekly_owner_cap": 4,
                    "focus_areas": ["drivers"],
                    "feishu_open_id": "ou_alice",
                },
            )
            assert own.status_code == 200, own.text
            other = await ca.put(
                f"/api/repos/{REPO}/dispatch/members/bob",
                json={"weekly_review_cap": 2},
            )
            assert other.status_code == 403

        # Maintainer maria dispatches PR #201 and Issue #301 to alice with Feishu notify
        async with _client(app, "maria") as cm:
            assign = await cm.post(
                f"/api/repos/{REPO}/dispatch/assign",
                json={
                    "items": [
                        {
                            "kind": "pr",
                            "number": 201,
                            "login": "alice",
                            "role": "reviewer",
                            "reason": "area match",
                        },
                        {
                            "kind": "issue",
                            "number": 301,
                            "login": "alice",
                            "role": "owner",
                            "reason": "P0 bug",
                        },
                    ],
                    "notify_feishu": True,
                },
            )
            assert assign.status_code == 200, assign.text
            assert assign.json()["assigned"] == 2
            assert assign.json()["feishu_sent"] == 2
            assert len(h.feishu.sent_cards) == 2
            assert (
                "<at id=ou_alice></at>"
                in h.feishu.sent_cards[0][1]["elements"][0]["content"]
            )

            # Issue list exposes service_assignees
            iss_list = await cm.get(f"/api/issues?repo={REPO}")
            assert iss_list.status_code == 200
            row301 = next(r for r in iss_list.json() if r["number"] == 301)
            assert row301["service_assignees"][0]["login"] == "alice"

            # Trigger AI Weekly Sprint & Dispatch Plan
            h.runner.on(
                TaskKind.MAINLINE_PLAN,
                lambda task: AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "headline": "Focus on landing PR #201",
                        "must_land": [
                            {
                                "number": 201,
                                "title": pr1.title,
                                "reason": "Unblocks hardware track",
                                "next_step": "Complete review",
                            }
                        ],
                        "must_start": [],
                        "rebalance": [
                            {
                                "kind": "pr",
                                "number": 201,
                                "role": "reviewer",
                                "to_login": "alice",
                                "reason": "Available domain expert",
                            }
                        ],
                        "defer": [],
                    },
                ),
            )
            plan_res = await cm.post(f"/api/repos/{REPO}/dispatch/plan", json={})
            assert plan_res.status_code == 200, plan_res.text
            await h.settle()

            view = await cm.get(f"/api/repos/{REPO}/dispatch")
            assert view.status_code == 200, view.text
            vdata = view.json()
            assert vdata["sprint_plan"] is not None
            assert vdata["sprint_plan"]["headline"] == "Focus on landing PR #201"
            assert len(vdata["sprint_plan"]["rebalance"]) == 1

            # Enable digest & send digest card now
            cfg_res = await cm.put(
                f"/api/repos/{REPO}/dispatch/digest-config",
                json={
                    "enabled": True,
                    "chat_id": "oc_team",
                    "cadence": "daily",
                    "alert_on_sla": True,
                },
            )
            assert cfg_res.status_code == 200, cfg_res.text

            send_res = await cm.post(
                f"/api/repos/{REPO}/dispatch/send-digest", json={"kind": "digest"}
            )
            assert send_res.status_code == 200, send_res.text
            assert send_res.json()["sent"] is True
            assert h.feishu.sent_cards[-1][0] == "oc_team"

            # Scheduled stale tick now sends digest card automatically
            before = len(h.feishu.sent_cards)
            await h.emit(Event(kind=EventKind.SCHEDULE_TICK, payload={"name": "stale"}))
            assert len(h.feishu.sent_cards) == before + 1

            # Assigned PRs view includes PR #201 with alice as reviewer
            view2 = await cm.get(f"/api/repos/{REPO}/dispatch")
            assert view2.status_code == 200
            assigned = view2.json()["assigned_prs"]
            assert any(
                p["number"] == 201 and p["assignees"][0]["login"] == "alice"
                for p in assigned
            )

            # Language settings persist and render Chinese digest preview
            lang_res = await cm.put(
                f"/api/repos/{REPO}/dispatch/digest-config",
                json={
                    "enabled": True,
                    "chat_id": "oc_team",
                    "cadence": "daily",
                    "alert_on_sla": True,
                    "language": "zh",
                    "reply_language": "zh",
                },
            )
            assert lang_res.status_code == 200
            assert lang_res.json()["digest_config"]["language"] == "zh"
            assert lang_res.json()["digest_config"]["reply_language"] == "zh"
            view3 = await cm.get(f"/api/repos/{REPO}/dispatch")
            assert "主线聚焦" in view3.json()["digest_preview"]
    finally:
        await h.close()


def test_module_affinity_and_reviewer_exclusion_and_localized_cards() -> None:
    gov = Governance(
        repo=REPO,
        roles=[Role(id="maintainer", name="Maintainer", level=2, maintains=True)],
        members=[
            Member(login="alice", role="maintainer"),
            Member(login="bob", role="maintainer"),
            Member(login="carol", role="maintainer"),
            Member(login="dave", role="maintainer"),
            Member(login="pm-nonrev", role="maintainer"),
        ],
    )
    profiles = [
        MemberDispatchProfile(
            repo=REPO,
            login="pm-nonrev",
            exclude_from_review=True,
            exclude_reason="PM does not review code",
        ),
        MemberDispatchProfile(
            repo=REPO,
            login="dependabot[bot]",
        ),
    ]
    # Historical PRs: alice authored & carol reviewed rlinf/envs/libero; bob only touched docs
    hist_prs = [
        _pr(
            101,
            "feat: libero env v1",
            author="alice",
            paths=["rlinf/envs/libero/sim.py"],
        ).model_copy(
            update={
                "state": PrState.MERGED,
                "reviews": [
                    Review(id=1, author="carol", state="APPROVED", submitted_at=NOW)
                ],
            }
        ),
        _pr(
            102,
            "fix: libero reset",
            author="alice",
            paths=["rlinf/envs/libero/reset.py"],
        ).model_copy(
            update={
                "state": PrState.MERGED,
                "reviews": [
                    Review(id=2, author="carol", state="APPROVED", submitted_at=NOW)
                ],
            }
        ),
        _pr(103, "docs: intro", author="bob", paths=["docs/en/intro.md"]).model_copy(
            update={"state": PrState.MERGED}
        ),
    ]
    workloads = compute_team_workload(
        governance=gov,
        dispatch_profiles=profiles,
        pr_assignees=[],
        issue_assignees=[],
        open_pr_nums=set(),
        open_issue_nums=set(),
        courts={},
        now=NOW,
    )
    w_by = {w.login: w for w in workloads}
    assert w_by["pm-nonrev"].status == "excluded"
    assert w_by["dependabot[bot]"].status == "excluded"

    affinity = compute_module_affinities(hist_prs, now=NOW)
    sugs = recommend_assignees(
        title="feat: libero camera support",
        paths=["rlinf/envs/libero/camera.py"],
        workloads=workloads,
        exclude_logins={"external_dev"},
        affinity=affinity,
        language="zh",
    )
    top_logins = [s.login for s in sugs]
    assert "pm-nonrev" not in top_logins
    assert "dependabot[bot]" not in top_logins
    assert set(top_logins[:2]) == {"alice", "carol"}
    assert any("rlinf/envs/libero" in s.reason for s in sugs[:2])

    # Chinese Feishu digest & assignment cards
    zh_digest = build_feishu_digest_card(
        REPO,
        focus_ratio=FocusRatio(critical_path=1, on_track=1, off_track=0, total_open=2),
        summaries=[],
        court_counts={"triage": 1, "reviewer": 1, "author": 0, "ci": 0, "merge": 0},
        sla_alerts=[],
        gaps_count=0,
        language="zh",
    )
    assert "每日进展简报" in zh_digest["header"]["title"]["content"]
    zh_assign = build_feishu_assignment_card(
        REPO,
        kind="pr",
        number=55,
        title="feat: libero",
        role="reviewer",
        assignee_login="carol",
        assigned_by="maria",
        language="zh",
    )
    assert "任务指派通知" in zh_assign["header"]["title"]["content"]


@pytest.mark.asyncio
async def test_chat_assign_exclude_and_run_ci_are_permission_gated(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "policy": {"label.ci_gate": {"level": "propose"}},
        },
    )
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "viewer1", Permission.READ)
        h.feishu.webhook_configured = True

        pr = _pr(77, "feat: gated pr", author="contrib")
        h.forge.prs[(REPO, 77)] = pr
        await h.store.save_snapshot(pr)

        viewer = User(login="viewer1")
        maintainer = User(login="maria")

        # 1. Viewer cannot assign others, exclude others, or schedule CI
        deny_assign = await _chat_assign(
            h.service,
            viewer,
            ProposedAction(
                kind="assign",
                repo=REPO,
                number=77,
                logins=["alice"],
                assign_role="reviewer",
            ),
            [REPO],
        )
        assert "Permission denied" in deny_assign
        assert await h.store.list_assignees(REPO, 77) == []

        deny_excl = await _chat_exclude_reviewer(
            h.service,
            viewer,
            ProposedAction(
                kind="exclude_reviewer", repo=REPO, logins=["pm_user"], exclude=True
            ),
            [REPO],
        )
        assert "Permission denied" in deny_excl

        deny_ci_ids, deny_ci_note = await _chat_run_ci(
            h.service,
            viewer,
            ProposedAction(kind="run_ci", repo=REPO, number=77),
            [REPO],
        )
        assert deny_ci_ids == []
        assert "Permission denied" in deny_ci_note

        # 2. Maintainer CAN assign PR, exclude reviewer, and propose scheduling CI
        ok_assign = await _chat_assign(
            h.service,
            maintainer,
            ProposedAction(
                kind="assign",
                repo=REPO,
                number=77,
                logins=["alice"],
                assign_role="reviewer",
                summary="module expert",
            ),
            [REPO],
        )
        assert "@alice" in ok_assign
        got = await h.store.list_assignees(REPO, 77)
        assert len(got) == 1 and got[0].login == "alice"

        ok_excl = await _chat_exclude_reviewer(
            h.service,
            maintainer,
            ProposedAction(
                kind="exclude_reviewer",
                repo=REPO,
                logins=["pm_user"],
                exclude=True,
                summary="PM account",
            ),
            [REPO],
        )
        assert "excluded from" in ok_excl
        profs = {p.login: p for p in await h.store.list_member_dispatch(REPO)}
        assert profs["pm_user"].exclude_from_review is True

        ci_ids, ci_note = await _chat_run_ci(
            h.service,
            maintainer,
            ProposedAction(
                kind="run_ci",
                repo=REPO,
                number=77,
                notify_feishu=True,
                summary="Ready for GPU CI",
            ),
            [REPO],
        )
        assert len(ci_ids) == 1
        assert "Prepared CI scheduling proposal" in ci_note
        assert any(
            "CI" in str(c[1].get("header", {}).get("title", {}).get("content", ""))
            for c in h.feishu.sent_cards
        )
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_bot_webhook_challenge_identity_and_permissions(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "policy": {"label.ci_gate": {"level": "propose"}},
        },
    )
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "viewer1", Permission.READ)
        h.forge.set_permission(REPO, "reviewer1", Permission.WRITE)
        h.feishu.app_configured = True
        h.feishu.webhook_configured = True
        await h.service.a.secrets.set(
            "FEISHU_VERIFICATION_TOKEN", "verify_tok_123", "maria"
        )

        pr = _pr(88, "feat: feishu bot ci", author="contrib")
        h.forge.prs[(REPO, 88)] = pr
        await h.store.save_snapshot(pr)

        # Bind maria & reviewer1 via open_id, viewer1 via Feishu email
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(
                repo=REPO, login="reviewer1", feishu_open_id="ou_reviewer1"
            )
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(
                repo=REPO, login="viewer1", feishu_open_id="viewer1@company.com"
            )
        )
        h.feishu.user_info["ou_viewer1"] = {
            "open_id": "ou_viewer1",
            "email": "viewer1@company.com",
            "name": "Viewer One",
        }

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # Wrong token rejected with 403
            bad = await client.post(
                "/webhooks/feishu",
                json={"type": "url_verification", "challenge": "abc", "token": "wrong"},
            )
            assert bad.status_code == 403

            # Valid URL verification challenge succeeds without CSRF cookie
            ok = await client.post(
                "/webhooks/feishu",
                json={
                    "type": "url_verification",
                    "challenge": "chal_xyz",
                    "token": "verify_tok_123",
                },
            )
            assert ok.status_code == 200
            assert ok.json() == {"challenge": "chal_xyz"}

        # 1. Unbound Feishu user gets guidance card and zero state changes
        res_unbound = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_unbound",
            chat_id="oc_grp",
            sender_open_id="ou_stranger",
            text="把 PR #88 分配给 @alice",
        )
        assert res_unbound["bound"] is False
        assert h.feishu.replied_messages[-1][0] == "om_unbound"
        assert await h.store.list_assignees(REPO, 88) == []

        # Scripted chat response asking to assign PR #88 and run CI
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "好的，我来为你处理 PR #88。",
                    "proposals": [
                        {
                            "kind": "assign",
                            "repo": REPO,
                            "number": 88,
                            "logins": ["alice"],
                            "assign_role": "reviewer",
                        },
                        {
                            "kind": "run_ci",
                            "repo": REPO,
                            "number": 88,
                            "notify_feishu": True,
                        },
                    ],
                },
            ),
        )

        # 2. Bound viewer1 (matched via email, Role.VIEWER) is blocked before agent runs
        res_viewer = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_viewer",
            chat_id="oc_grp",
            sender_open_id="ou_viewer1",
            text="把 PR #88 分配给 @alice 并调度 CI",
        )
        assert res_viewer["bound"] is True
        assert res_viewer["ok"] is False
        assert res_viewer["reason"] == "no discuss grant"
        assert await h.store.list_assignees(REPO, 88) == []

        # 3. Bound reviewer1 (Role.REVIEWER, has discuss but no pr.assign / merge.schedule)
        #    can chat, yet is strictly refused on assign & run_ci
        res_rev = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_reviewer",
            chat_id="oc_grp",
            sender_open_id="ou_reviewer1",
            text="把 PR #88 分配给 @alice 并调度 CI",
        )
        assert res_rev["bound"] is True
        assert res_rev["ok"] is True
        assert await h.store.list_assignees(REPO, 88) == []
        assert res_rev["proposals"] == []
        assert any("Permission denied" in n for n in res_rev["notes"])

        # 4. Bound maintainer maria succeeds: assigns PR #88, proposes CI, replies in Feishu
        res_maint = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_maria",
            chat_id="oc_grp",
            sender_open_id="ou_maria",
            text="@auto-maintainer 把 PR #88 分配给 @alice 并通知可以调度 CI",
        )
        assert res_maint["ok"] is True
        assert res_maint["login"] == "maria"
        assert len(res_maint["proposals"]) == 1
        got = await h.store.list_assignees(REPO, 88)
        assert len(got) == 1 and got[0].login == "alice"
        assert h.feishu.replied_messages[-1][0] == "om_maria"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_bot_full_parity_merge_schedule_binding_group_sync_and_dms(
    tmp_path: Path,
) -> None:
    """Covers:
    1. Feishu group member auto-sync (email prefix + unique display name)
    2. First-chat secure GitHub self-binding via one-time link (prevents spoofing)
    3. Full-parity multi-turn Feishu DM (schedule_merge + preference + configure + improve)
    4. Permission enforcement on schedule_merge for non-privileged users
    5. Concise person-assigned Daily Digest + proactive personal review DM reminders
    """
    h = await Harness.create(
        tmp_path,
        layer={
            "merge": {"enabled": True, "arming": {"who": "write"}},
        },
    )
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "alice", Permission.WRITE)
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.feishu.app_configured = True
        h.feishu.webhook_configured = True
        h.service.settings.base_url = "https://am.example.com"
        h.service.settings.code_repo = REPO

        pr = _pr(91, "feat: add merge schedule chat", author="contrib")
        h.forge.prs[(REPO, 91)] = pr
        await h.store.save_snapshot(pr)
        await h.store.add_assignee(
            PrAssignee(repo=REPO, number=91, login="alice", role="reviewer", by="maria")
        )
        await h.store.add_assignee(
            PrAssignee(repo=REPO, number=91, login="bob", role="owner", by="maria")
        )
        await h.store.set_alias(
            PersonAlias(login="bob", alias="Bob Lin", set_by="maria")
        )

        # Seed Feishu group members: alice matches via email prefix, bob via unique alias
        h.feishu.chat_members["oc_team"] = [
            {"open_id": "ou_alice", "name": "Alice Wang"},
            {"open_id": "ou_bob", "name": "Bob Lin"},
            {"open_id": "ou_unknown", "name": "External Guest"},
        ]
        h.feishu.user_info["ou_alice"] = {
            "open_id": "ou_alice",
            "email": "alice@company.com",
            "name": "Alice Wang",
        }
        h.feishu.user_info["ou_bob"] = {
            "open_id": "ou_bob",
            "email": "bl@company.com",
            "name": "Bob Lin",
        }
        h.feishu.user_info["ou_maria"] = {
            "open_id": "ou_maria",
            "email": "maria.dev@company.com",
            "name": "Maria",
        }

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. Maintainer syncs Feishu group members; non-maintainer refused
        async with _client(app, "alice") as c_alice:
            deny = await c_alice.post(
                f"/api/repos/{REPO}/dispatch/feishu-sync-members",
                json={"chat_id": "oc_team"},
            )
            assert deny.status_code == 403

        async with _client(app, "maria") as c_maria:
            sync_r = await c_maria.post(
                f"/api/repos/{REPO}/dispatch/feishu-sync-members",
                json={"chat_id": "oc_team"},
            )
            assert sync_r.status_code == 200, sync_r.text
            sdata = sync_r.json()
            matched_logins = {m["login"] for m in sdata["matched"]}
            assert matched_logins == {"alice", "bob"}
            assert len(sdata["unmatched"]) == 1

        # 2. First-chat self-binding for maria via Feishu DM
        res_bind_ask = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_bind_1",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text="绑定 maria",
            chat_type="p2p",
        )
        assert res_bind_ask["bound"] is False
        tok = res_bind_ask["bind_token"]
        assert tok

        # Unauthenticated POST cannot hijack binding
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as anon:
            r_anon = await anon.post(f"/feishu/bind/{tok}")
            assert r_anon.status_code == 401

        # Signed-in maria views and confirms one-time bind link
        async with _client(app, "maria") as c_maria:
            page = await c_maria.get(f"/feishu/bind/{tok}")
            assert page.status_code == 200
            assert "@maria" in page.text
            conf = await c_maria.post(f"/feishu/bind/{tok}")
            assert conf.status_code == 200
            assert "绑定成功" in conf.text
            # One-time token is consumed
            reuse = await c_maria.post(f"/feishu/bind/{tok}")
            assert reuse.status_code == 410

        assert any(dest == "ou_maria" for dest, _ in h.feishu.sent_user_cards)

        # 3. Bound reviewer alice (no merge.schedule grant) is refused on schedule_merge
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "尝试调度 PR #91 合并。",
                    "proposals": [
                        {
                            "kind": "schedule_merge",
                            "repo": REPO,
                            "number": 91,
                            "merge_op": "arm",
                            "force": True,
                        }
                    ],
                },
            ),
        )
        res_alice = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_alice_merge",
            chat_id="oc_dm_alice",
            sender_open_id="ou_alice",
            text="把 PR #91 加入合并队列",
            chat_type="p2p",
        )
        assert res_alice["ok"] is True
        assert any("Permission denied" in n for n in res_alice["notes"])
        assert await h.store.get_arm(REPO, 91) is None

        # 4. Bound maintainer maria in 1-on-1 DM has full parity:
        #    schedule_merge + preference + improve request persisted in a ChatThread
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "已为你把 #91 加入合并队列、记住偏好，并创建系统改进请求卡片。",
                    "proposals": [
                        {
                            "kind": "schedule_merge",
                            "repo": REPO,
                            "number": 91,
                            "merge_op": "arm",
                            "force": True,
                        },
                        {
                            "kind": "preference",
                            "lesson": "回答时先给结论再展开细节",
                            "about": "conversations",
                        },
                        {
                            "kind": "improve",
                            "request": "在首页增加按作者过滤 PR 的快捷按钮",
                        },
                    ],
                },
            ),
        )
        res_maria = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_maria_dm",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text="把 PR #91 强制加入合并队列，记住回答先给结论，并提一个首页按作者筛选的改进",
            chat_type="p2p",
        )
        assert res_maria["ok"] is True
        assert res_maria["login"] == "maria"
        assert res_maria["thread_id"] == "feishu_p2p_oc_dm_maria"
        arm = await h.store.get_arm(REPO, 91)
        assert arm is not None and arm.armed_by == "maria"
        assert len(res_maria["requests"]) == 1
        assert res_maria["requests"][0]["kind"] == "improve"
        msgs = await h.store.list_messages(res_maria["thread_id"])
        assert len(msgs) == 2 and msgs[1].requests[0].kind == "improve"
        card_md = h.feishu.replied_messages[-1][1]["elements"][0]["content"]
        assert "/chat/feishu_p2p_oc_dm_maria" in card_md

        # 5. Concise person-assigned Daily Digest + proactive personal DM reminders
        h.feishu.sent_cards.clear()
        h.feishu.sent_user_cards.clear()
        async with _client(app, "maria") as c_maria:
            await c_maria.put(
                f"/api/repos/{REPO}/dispatch/digest-config",
                json={
                    "enabled": True,
                    "chat_id": "oc_team",
                    "cadence": "daily",
                    "alert_on_sla": False,
                    "dm_reminders": True,
                    "language": "zh",
                    "reply_language": "auto",
                },
            )
            send_r = await c_maria.post(
                f"/api/repos/{REPO}/dispatch/send-digest",
                json={"kind": "digest"},
            )
            assert send_r.status_code == 200, send_r.text
            sres = send_r.json()
            assert sres["sent"] is True
            assert sres["dms_sent"] >= 1
            digest_md = h.feishu.sent_cards[-1][1]["elements"][0]["content"]
            assert "今日优先行动（指定到人）" in digest_md
            assert "@alice" in digest_md
            assert "#91" in digest_md
            # Alice received proactive personal DM card with review reminder & quick reply hint
            alice_dms = [
                card for dest, card in h.feishu.sent_user_cards if dest == "ou_alice"
            ]
            assert len(alice_dms) == 1
            dm_md = alice_dms[0]["elements"][0]["content"]
            assert "#91" in dm_md
            assert "直接回复我操作" in dm_md
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_chat_lightweight_quick_model_and_smart_escalation(
    tmp_path: Path,
) -> None:
    """When the primary agent has quick_model configured (e.g. gemini-4-hydrogen),
    chat starts on budget='quick', stays fast for routine questions, escalates once
    to budget='normal' when the lightweight agent returns escalate=True, and goes
    straight to budget='normal' when the user explicitly requests deep thinking."""
    from auto_maintainer.domain.settings import ServiceConfig

    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        h.feishu.webhook_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        # Configure primary chat runtime with quick_model (like antigravity -> gemini-4-hydrogen)
        primary = h.service.settings.routing["chat"].primary
        h.service.service_config = ServiceConfig(
            agents={
                primary: {
                    "effort": "high",
                    "quick_model": "gemini-4-hydrogen",
                }
            }
        )
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. Routine question stays on lightweight budget='quick' (single call)
        seen_budgets: list[str] = []

        def _routine(task: Any) -> AgentResult:
            seen_budgets.append(task.budget)
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={"reply": "当前有 0 个阻塞 PR。", "proposals": []},
            )

        h.runner.on(TaskKind.CHAT, _routine)
        r1 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_q1",
            chat_id="oc_dm_esc",
            sender_open_id="ou_maria",
            text="现在有阻塞的 PR 吗？",
            chat_type="p2p",
        )
        assert r1["ok"] is True
        assert seen_budgets == ["quick"]
        assert "深度思考" not in r1["reply"]

        # 2. Complex question: quick pass returns escalate=True -> escalates once to budget='normal'
        seen_budgets.clear()
        seen_prompts: list[str] = []

        def _escalate(task: Any) -> AgentResult:
            seen_budgets.append(task.budget)
            seen_prompts.append(task.prompt)
            if task.budget == "quick":
                return AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "reply": "需要跨模块分析调度死锁原因",
                        "proposals": [],
                        "escalate": True,
                        "escalate_reason": "涉及并发调度器死锁的深层代码分析",
                    },
                )
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "深入分析完成：根因在于锁顺序不一致。",
                    "proposals": [],
                },
            )

        h.runner.on(TaskKind.CHAT, _escalate)
        r2 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_q2",
            chat_id="oc_dm_esc",
            sender_open_id="ou_maria",
            text="帮我分析一下并发调度器为什么偶发死锁？",
            chat_type="p2p",
        )
        assert r2["ok"] is True
        assert seen_budgets == ["quick", "normal"]
        assert "Escalated to Deep Reasoning Model" in seen_prompts[1]
        assert "已自动升级至深度思考模式" in r2["reply"]
        assert "锁顺序不一致" in r2["reply"]

        # 3. Explicit user hint ("深度思考") skips quick tier directly to budget='normal'
        seen_budgets.clear()
        r3 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_q3",
            chat_id="oc_dm_esc",
            sender_open_id="ou_maria",
            text="请用深度思考重新设计一下队列架构",
            chat_type="p2p",
        )
        assert r3["ok"] is True
        assert seen_budgets == ["normal"]
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_access_centralized_person_profile_and_feishu_sync(
    tmp_path: Path,
) -> None:
    """People & permissions (/api/access) is the single place to edit Feishu ID,
    review capacity, OOO, review exclusion, and sync Feishu group members."""
    h = await Harness.create(tmp_path)
    try:
        h.service.settings.code_repo = REPO
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "alice", Permission.WRITE)
        h.feishu.app_configured = True
        h.feishu.chat_members["oc_all"] = [
            {"open_id": "ou_alice", "name": "Alice"},
        ]
        h.feishu.user_info["ou_alice"] = {
            "open_id": "ou_alice",
            "email": "alice@company.com",
            "name": "Alice",
        }
        pr = _pr(99, "feat: test", author="alice")
        await h.store.save_snapshot(pr)

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. alice can edit her own profile on /api/access/people/alice/profile,
        #    cannot edit maria's profile (403)
        async with _client(app, "alice") as c_alice:
            ok_self = await c_alice.put(
                "/api/access/people/alice/profile",
                json={
                    "feishu_open_id": "alice@company.com",
                    "weekly_review_cap": 8,
                    "weekly_owner_cap": 3,
                    "exclude_from_review": True,
                    "exclude_reason": "On sprint duty",
                },
            )
            assert ok_self.status_code == 200, ok_self.text
            assert ok_self.json()["profile"]["feishu_open_id"] == "alice@company.com"
            assert ok_self.json()["profile"]["exclude_from_review"] is True

            me = await c_alice.get("/api/access/me")
            assert me.status_code == 200
            assert me.json()["profile"]["feishu_open_id"] == "alice@company.com"

            deny_other = await c_alice.put(
                "/api/access/people/maria/profile",
                json={"feishu_open_id": "spoof@company.com"},
            )
            assert deny_other.status_code == 403

        # 2. Owner maria sees everyone's profile in /api/access/people and can sync Feishu group IDs
        async with _client(app, "maria") as c_maria:
            sync_r = await c_maria.post(
                "/api/access/feishu-sync-members",
                json={"chat_id": "oc_all"},
            )
            assert sync_r.status_code == 200, sync_r.text
            assert any(m["login"] == "alice" for m in sync_r.json()["matched"])

            ppl = await c_maria.get("/api/access/people")
            assert ppl.status_code == 200
            by_login = {p["login"]: p for p in ppl.json()}
            assert by_login["alice"]["profile"]["feishu_open_id"] == "ou_alice"
            assert by_login["alice"]["profile"]["exclude_from_review"] is True
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_bot_all_message_types_forward_post_card_quote_and_attachments(
    tmp_path: Path,
) -> None:
    """Feishu bot handles merge_forward chat logs, rich post (with links & images),
    interactive cards, quoted parent messages, share_chat, and image/file attachments."""
    import json

    from auto_maintainer.web.feishu_bot import extract_feishu_message_content

    # Pure extraction unit checks for post, interactive card, share_chat
    post_txt, post_res = extract_feishu_message_content(
        "post",
        json.dumps(
            {
                "title": "版本讨论",
                "content": [
                    [
                        {"tag": "text", "text": "请优先看 "},
                        {
                            "tag": "a",
                            "text": "PR #1966",
                            "href": "https://github.com/acme/widget/pull/1966",
                        },
                        {"tag": "img", "image_key": "img_post_1"},
                    ]
                ],
            }
        ),
        message_id="om_post",
    )
    assert "版本讨论" in post_txt and "PR #1966" in post_txt
    assert len(post_res) == 1 and post_res[0]["file_key"] == "img_post_1"

    card_txt, _ = extract_feishu_message_content(
        "interactive",
        json.dumps(
            {
                "title": "每日进展简报",
                "elements": [
                    [{"tag": "text", "text": "PR #1952 就绪待合入"}],
                ],
            }
        ),
    )
    assert "每日进展简报" in card_txt and "PR #1952" in card_txt

    share_txt, _ = extract_feishu_message_content(
        "share_chat", json.dumps({"chat_id": "oc_shared_99"})
    )
    assert "oc_shared_99" in share_txt

    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        h.feishu.webhook_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        h.feishu.user_info["ou_alice"] = {
            "open_id": "ou_alice",
            "name": "Alice",
            "email": "alice@company.com",
        }
        h.feishu.user_info["ou_bob"] = {
            "open_id": "ou_bob",
            "name": "Bob",
            "email": "bob@company.com",
        }

        # 1. Seed a merge_forward message containing text + image child messages
        h.feishu.messages["om_fwd_1"] = [
            {
                "message_id": "om_fwd_1",
                "msg_type": "merge_forward",
                "body": {"content": '{"text":"Merged and Forwarded Message"}'},
            },
            {
                "message_id": "om_child_1",
                "msg_type": "text",
                "create_time": "1733731200000",
                "sender": {"id": "ou_alice", "sender_type": "user"},
                "body": {
                    "content": json.dumps({"text": "PR #1966 急需合入，谁能帮看？"})
                },
            },
            {
                "message_id": "om_child_2",
                "msg_type": "image",
                "create_time": "1733731260000",
                "sender": {"id": "ou_bob", "sender_type": "user"},
                "body": {"content": json.dumps({"image_key": "img_ci_err"})},
            },
        ]
        h.feishu.resources[("om_child_2", "img_ci_err")] = (
            b"\x89PNG\r\n\x1a\nfake_png_bytes",
            "image/png",
        )

        # 2. Seed a quoted parent message
        h.feishu.messages["om_parent_card"] = [
            {
                "message_id": "om_parent_card",
                "msg_type": "interactive",
                "sender": {"id": "cli_bot", "sender_type": "app"},
                "body": {
                    "content": json.dumps(
                        {
                            "title": "待办提醒",
                            "elements": [
                                [{"tag": "text", "text": "PR #1952 已通过 CI"}]
                            ],
                        }
                    )
                },
            }
        ]

        seen_prompts: list[str] = []
        seen_ref_dirs: list[list[Any]] = []

        def _capture(task: Any) -> AgentResult:
            seen_prompts.append(task.prompt)
            seen_ref_dirs.append(list(task.reference_dirs))
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={"reply": "已看到转发的群聊记录和截图。", "proposals": []},
            )

        h.runner.on(TaskKind.CHAT, _capture)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # Forwarded group chat history (merge_forward) is expanded & image saved to reference_dirs
        res_fwd = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_fwd_1",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            chat_type="p2p",
            message_type="merge_forward",
            raw_content='{"text":"Merged and Forwarded Message"}',
        )
        assert res_fwd["ok"] is True
        assert "PR #1966 急需合入" in seen_prompts[-1]
        assert "Alice" in seen_prompts[-1]
        assert len(seen_ref_dirs[-1]) == 1
        assert "attached file:" in seen_prompts[-1]

        # Reply quoting a previous interactive card carries the quoted card's content
        res_quote = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_reply_1",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            chat_type="p2p",
            message_type="text",
            raw_content=json.dumps({"text": "把这个加入合并队列"}),
            parent_id="om_parent_card",
        )
        assert res_quote["ok"] is True
        assert "PR #1952 已通过 CI" in seen_prompts[-1]
        assert "把这个加入合并队列" in seen_prompts[-1]

        # Unreadable merge_forward (e.g. missing im:message:readonly) gives actionable scope guidance
        res_unreadable = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_fwd_empty",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            chat_type="p2p",
            message_type="merge_forward",
            raw_content='{"text":"Merged and Forwarded Message"}',
        )
        assert res_unreadable["ok"] is False
        assert res_unreadable["reason"] == "merge_forward unreadable"
        last_card_md = h.feishu.replied_messages[-1][1]["elements"][0]["content"]
        assert "im:message:readonly" in last_card_md

        # Webhook endpoint accepts non-text (merge_forward) in p2p DM instead of ignoring it
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            wh = await client.post(
                "/webhooks/feishu",
                json={
                    "header": {
                        "event_id": "evt_fwd_wh_1",
                        "event_type": "im.message.receive_v1",
                    },
                    "event": {
                        "sender": {
                            "sender_type": "user",
                            "sender_id": {"open_id": "ou_maria"},
                        },
                        "message": {
                            "message_id": "om_fwd_1",
                            "chat_id": "oc_dm_maria",
                            "chat_type": "p2p",
                            "message_type": "merge_forward",
                            "content": '{"text":"Merged and Forwarded Message"}',
                        },
                    },
                },
            )
            assert wh.status_code == 200
            assert wh.json()["accepted"] is True
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_bot_merge_forward_images_container_nested_fallback_and_failure(
    tmp_path: Path,
) -> None:
    """Images inside merge_forward (post, image, interactive card, nested forwards)
    try container, upper, and child message IDs plus download_image fallback, map
    each saved filename inline in context, and note undownloadable media cleanly."""
    import json

    from auto_maintainer.web.feishu_bot import extract_feishu_message_content

    # Extraction handles double-wrapped {"post": {"zh_cn": ...}}, img_key alias, and card img
    wrapped_post_txt, wrapped_post_res = extract_feishu_message_content(
        "post",
        json.dumps(
            {
                "post": {
                    "zh_cn": {
                        "title": "",
                        "content": [
                            [{"tag": "text", "text": "看下这个报错"}],
                            [{"tag": "img", "img_key": "img_wrapped_1"}],
                        ],
                    }
                }
            }
        ),
        message_id="om_wrap",
    )
    assert "看下这个报错" in wrapped_post_txt and "[图片]" in wrapped_post_txt
    assert [r["file_key"] for r in wrapped_post_res] == ["img_wrapped_1"]

    card_img_txt, card_img_res = extract_feishu_message_content(
        "interactive",
        json.dumps(
            {
                "title": "告警卡片",
                "elements": [
                    [{"tag": "img", "img_key": "img_card_1"}],
                ],
            }
        ),
        message_id="om_card",
    )
    assert "告警卡片" in card_img_txt and "[图片]" in card_img_txt
    assert [r["file_key"] for r in card_img_res] == ["img_card_1"]

    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        h.feishu.webhook_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        h.feishu.user_info["ou_alice"] = {
            "open_id": "ou_alice",
            "name": "Alice",
            "email": "alice@company.com",
        }

        jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIFfake_jpeg"
        png_bytes = b"\x89PNG\r\n\x1a\nfake_png"

        # 1. merge_forward with a post child (text + inline img) downloadable ONLY via outer container ID,
        #    plus an inline nested merge_forward child downloadable via root container ID,
        #    plus an image child downloadable only via /im/v1/images/{key} fallback.
        h.feishu.messages["om_fwd_root"] = [
            {
                "message_id": "om_fwd_root",
                "msg_type": "merge_forward",
                "body": {"content": '{"text":"Merged and Forwarded Message"}'},
            },
            {
                "message_id": "om_post_child",
                "upper_message_id": "om_fwd_root",
                "msg_type": "post",
                "create_time": "1796809380000",
                "sender": {"id": "ou_alice", "sender_type": "user"},
                "body": {
                    "content": json.dumps(
                        {
                            "title": "",
                            "content": [
                                [{"tag": "text", "text": "我感觉 am 这有些在胡说啊"}],
                                [
                                    {
                                        "tag": "img",
                                        "image_key": "img_v3_post_shot",
                                    }
                                ],
                            ],
                        }
                    )
                },
            },
            {
                "message_id": "om_nested_fwd",
                "upper_message_id": "om_fwd_root",
                "msg_type": "merge_forward",
                "create_time": "1796809440000",
                "sender": {"id": "ou_alice", "sender_type": "user"},
                "body": {"content": '{"text":"Merged and Forwarded Message"}'},
            },
            {
                "message_id": "om_nested_leaf",
                "upper_message_id": "om_nested_fwd",
                "msg_type": "image",
                "create_time": "1796809450000",
                "sender": {"id": "ou_alice", "sender_type": "user"},
                "body": {"content": json.dumps({"image_key": "img_v3_nested"})},
            },
            {
                "message_id": "om_app_img_child",
                "upper_message_id": "om_fwd_root",
                "msg_type": "image",
                "create_time": "1796809500000",
                "sender": {"id": "ou_alice", "sender_type": "user"},
                "body": {"content": json.dumps({"image_key": "img_v3_app_fallback"})},
            },
        ]
        # Only outer container ID works for both post child and nested leaf (simulating 234003 on child ID)
        h.feishu.resources[("om_fwd_root", "img_v3_post_shot")] = (
            jpeg_bytes,
            "image/jpeg",
        )
        h.feishu.resources[("om_fwd_root", "img_v3_nested")] = (
            png_bytes,
            "image/png",
        )
        # Only /im/v1/images/{key} fallback works for img_v3_app_fallback
        h.feishu.images["img_v3_app_fallback"] = (png_bytes, "image/png")

        # 2. merge_forward whose image cannot be downloaded from any endpoint (e.g. Feishu 234043)
        h.feishu.messages["om_fwd_blocked"] = [
            {
                "message_id": "om_fwd_blocked",
                "msg_type": "merge_forward",
                "body": {"content": '{"text":"Merged and Forwarded Message"}'},
            },
            {
                "message_id": "om_blocked_child",
                "upper_message_id": "om_fwd_blocked",
                "msg_type": "post",
                "create_time": "1796809600000",
                "sender": {"id": "ou_alice", "sender_type": "user"},
                "body": {
                    "content": json.dumps(
                        {
                            "title": "",
                            "content": [
                                [{"tag": "text", "text": "见截图"}],
                                [{"tag": "img", "image_key": "img_v3_denied"}],
                            ],
                        }
                    )
                },
            },
        ]

        seen_prompts: list[str] = []
        seen_ref_dirs: list[list[Any]] = []

        def _capture(task: Any) -> AgentResult:
            seen_prompts.append(task.prompt)
            seen_ref_dirs.append(list(task.reference_dirs))
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={"reply": "已查看截图。", "proposals": []},
            )

        h.runner.on(TaskKind.CHAT, _capture)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        res_ok = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_fwd_root",
            chat_id="oc_dm_maria_img",
            sender_open_id="ou_maria",
            chat_type="p2p",
            message_type="merge_forward",
            raw_content='{"text":"Merged and Forwarded Message"}',
        )
        assert res_ok["ok"] is True
        prompt_ok = seen_prompts[-1]
        assert len(seen_ref_dirs[-1]) == 1
        # Inline placeholders map directly to each saved filename (with true .jpg/.png extension)
        assert "[图片: img_v3_post_shot.jpg]" in prompt_ok
        assert "[图片: img_v3_nested.png]" in prompt_ok
        assert "[图片: img_v3_app_fallback.png]" in prompt_ok
        # Nested leaf was expanded once (not duplicated at outer level)
        assert prompt_ok.count("[图片: img_v3_nested.png]") == 1
        assert "attached file: img_v3_post_shot.jpg (image/jpeg" in prompt_ok
        assert "attached file: img_v3_nested.png (image/png" in prompt_ok
        assert "attached file: img_v3_app_fallback.png (image/png" in prompt_ok
        # No internal marker leaked
        assert "\x00" not in prompt_ok

        # Saved files on disk hold the real image bytes
        msgs = await h.store.list_messages(res_ok["thread_id"])
        user_msg = next(m for m in msgs if m.role == "user")
        assert len(user_msg.attachments) == 3
        att_dir = seen_ref_dirs[-1][0]
        jpg_att = next(
            a for a in user_msg.attachments if a.name == "img_v3_post_shot.jpg"
        )
        assert (att_dir / jpg_att.id / jpg_att.name).read_bytes() == jpeg_bytes

        # Blocked merge_forward image degrades cleanly with inline + prompt guidance
        res_blocked = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_fwd_blocked",
            chat_id="oc_dm_maria_blocked",
            sender_open_id="ou_maria",
            chat_type="p2p",
            message_type="merge_forward",
            raw_content='{"text":"Merged and Forwarded Message"}',
        )
        assert res_blocked["ok"] is True
        prompt_blocked = seen_prompts[-1]
        assert "[图片（未能从飞书下载）]" in prompt_blocked
        assert "234043" in prompt_blocked
        assert "\x00" not in prompt_blocked
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_copilot_pull_request_reviewer_filtered_everywhere(
    tmp_path: Path,
) -> None:
    """copilot-pull-request-reviewer is recognized as a bot, never synced by poller
    from GitHub review requests, automatically cleaned if previously forge-synced,
    and excluded from merge-gate approvals and People list."""
    from auto_maintainer.domain.dispatch import is_bot_login
    from auto_maintainer.domain.merge_gate import is_bot
    from auto_maintainer.engine.poller import sync_roles

    assert is_bot_login("copilot-pull-request-reviewer") is True
    assert is_bot_login("Copilot-Pull-Request-Reviewer") is True
    assert is_bot("copilot-pull-request-reviewer") is True

    h = await Harness.create(tmp_path)
    try:
        # Pre-existing stale forge-synced copilot reviewer in store
        await h.store.add_assignee(
            PrAssignee(
                repo=REPO,
                number=77,
                login="copilot-pull-request-reviewer",
                role="reviewer",
                kind="forge",
                by="GitHub",
            )
        )
        pr = _pr(77, "feat: test bot filtering").model_copy(
            update={
                "requested_directly": ["copilot-pull-request-reviewer", "alice"],
                "requested_reviewers": ["copilot-pull-request-reviewer", "alice"],
            }
        )
        changed = await sync_roles(h.store, pr)
        assert changed is True
        assignees = await h.store.list_assignees(REPO, 77)
        logins = [a.login for a in assignees]
        assert "alice" in logins
        assert "copilot-pull-request-reviewer" not in logins
    finally:
        await h.close()
