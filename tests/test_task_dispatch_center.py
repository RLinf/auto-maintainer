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
from auto_maintainer.domain.records import PersonAlias, PrAssignee
from auto_maintainer.domain.review import ReviewState
from auto_maintainer.domain.scoring import Evaluation
from auto_maintainer.domain.snapshot import CheckRun, IssueSnapshot, PrFile, PrSnapshot
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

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
        pr3, ReviewState.NEW_REVIEW, by_pr.get(3, []), tier="P0", now=NOW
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
    assert "Task Center Digest" in d_card["header"]["title"]["content"]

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
    assert '<at id="ou_carol"></at>' in a_card["elements"][0]["content"]


@pytest.mark.asyncio
async def test_dispatch_store_web_api_plan_and_feishu_digest(tmp_path: Path) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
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

        # Non-maintainer alice can update HER OWN profile, but gets 403 for bob's profile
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
                '<at id="ou_alice"></at>'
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
    finally:
        await h.close()
