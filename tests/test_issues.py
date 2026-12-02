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

"""Issues management: classification, base priority, verification, editable replies, and API."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from auto_maintainer.domain.actions import ActionKind, ProposalState
from auto_maintainer.domain.issues import (
    BASE_CATEGORY_SCORES,
    classify_issue_heuristic,
    heuristic_issue_evaluation,
    issue_priority_key,
    recompute_issue_priority,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.ports import UserToken
from auto_maintainer.domain.scoring import StageGoal
from auto_maintainer.domain.snapshot import IssueComment, IssueSnapshot
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

REPO = "acme/widget"


def _issue(
    number: int,
    title: str,
    *,
    body: str = "",
    labels: list[str] | None = None,
    author: str = "reporter",
    comments: list[IssueComment] | None = None,
) -> IssueSnapshot:
    return IssueSnapshot(
        repo=REPO,
        number=number,
        title=title,
        body=body,
        author=author,
        labels=labels or [],
        created_at=datetime(2026, 12, 1, 10, tzinfo=UTC),
        updated_at=datetime(2026, 12, 2, 10, tzinfo=UTC),
        url=f"https://github.com/{REPO}/issues/{number}",
        comments_count=len(comments or []),
        comments=comments or [],
    )


@contextlib.asynccontextmanager
async def _client(app, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


def test_heuristic_classification_and_base_priority_order() -> None:
    """Bugs outrank performance, feature requests, docs, questions, and chores by default."""
    bug = _issue(1, "[Bug] Crash during training", labels=["bug"])
    perf = _issue(2, "perf: high GPU memory usage", body="CUDA OOM on batch 64")
    feat = _issue(3, "[Feature] Support new robot arm", labels=["enhancement"])
    docs = _issue(4, "docs: broken install link", labels=["documentation"])
    question = _issue(5, "How to configure multi-node rollout?")
    chore = _issue(6, "chore: update lockfile")

    assert classify_issue_heuristic(bug) == "bug"
    assert classify_issue_heuristic(perf) == "performance"
    assert classify_issue_heuristic(feat) == "feature"
    assert classify_issue_heuristic(docs) == "docs"
    assert classify_issue_heuristic(question) == "question"
    assert classify_issue_heuristic(chore) == "chore"

    evals = [
        heuristic_issue_evaluation(i) for i in [chore, question, docs, feat, perf, bug]
    ]
    ranked = sorted(evals, key=issue_priority_key)
    assert [e.effective_category for e in ranked] == [
        "bug",
        "performance",
        "feature",
        "docs",
        "question",
        "chore",
    ]
    assert (
        BASE_CATEGORY_SCORES["bug"]
        > BASE_CATEGORY_SCORES["feature"]
        > BASE_CATEGORY_SCORES["question"]
    )


def test_recompute_blends_category_base_dimensions_and_stage_goals() -> None:
    bug = _issue(10, "Crash on empty batch", labels=["bug"])
    feat = _issue(11, "Add new sampler", labels=["enhancement"])
    goal = StageGoal(
        id="g1",
        title="Stabilize training",
        keywords=["crash"],
        boost=4.0,
    )
    same_dims = {"severity": 6.0, "impact": 6.0, "strategic": 6.0, "clarity": 6.0}
    ev_bug = recompute_issue_priority(
        heuristic_issue_evaluation(bug).model_copy(update={"scores": same_dims}),
        [goal],
        "Crash on empty batch bug",
    )
    ev_feat = recompute_issue_priority(
        heuristic_issue_evaluation(feat).model_copy(update={"scores": same_dims}),
        [goal],
        "Add new sampler enhancement",
    )
    assert ev_bug.total > ev_feat.total
    assert ev_bug.boost == 4.0 and ev_bug.matched_goals == ["g1"]
    assert ev_bug.tier == "P1"
    assert ev_feat.tier == "P2"

    overridden = recompute_issue_priority(
        ev_feat.model_copy(update={"tier_override": "P0", "category_override": "bug"}),
        [],
        "",
    )
    assert overridden.tier == "P0"
    assert overridden.effective_category == "bug"
    assert overridden.base_category == BASE_CATEGORY_SCORES["bug"]


@pytest.fixture
async def h(tmp_path: Path):
    harness = await Harness.create(tmp_path)
    harness.forge.set_permission(REPO, "walt", Permission.WRITE)
    harness.forge.issues[(REPO, 101)] = _issue(
        101,
        "[Bug] Crash when batch size is 0",
        body="Steps to reproduce: pass batch_size=0, raises ZeroDivisionError.",
        labels=["bug"],
        author="alice",
        comments=[
            IssueComment(
                id=1,
                author="bob",
                body="I can reproduce this on main as well.",
                created_at=datetime(2026, 12, 2, 11, tzinfo=UTC),
            )
        ],
    )
    harness.forge.issues[(REPO, 102)] = _issue(
        102,
        "[Feature] Add YAML export for metrics",
        body="Would be nice to export training metrics as YAML.",
        labels=["enhancement"],
        author="carol",
    )
    harness.forge.issues[(REPO, 103)] = _issue(
        103,
        "How do I enable checkpointing?",
        body="Where is the checkpoint flag documented?",
        author="dan",
    )
    yield harness
    await harness.close()


async def test_issues_list_sync_override_and_evaluate_api(
    h: Harness, tmp_path: Path
) -> None:
    h.runner.on(
        "issue_evaluate",
        lambda task: {
            "category": "feature",
            "scores": {"severity": 5, "impact": 9, "strategic": 9, "clarity": 8},
            "summary": "Requests YAML metrics export.",
            "rationale": "High user demand and aligns with reporting roadmap.",
        },
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        rows = (await maria.get(f"/api/issues?repo={REPO}")).json()
        assert [r["number"] for r in rows] == [101, 102, 103], (
            "bug ranks first, then feature request, then question"
        )
        assert rows[0]["category"] == "bug" and rows[0]["tier"] == "P0"
        assert rows[1]["category"] == "feature" and rows[1]["tier"] == "P2"
        assert rows[2]["category"] == "question" and rows[2]["tier"] == "P3"

        # Agent priority evaluation updates scores and rationale.
        queued = await maria.post(
            "/api/issues/evaluate", json={"repo": REPO, "numbers": [102]}
        )
        assert queued.status_code == 200
        await h.settle()

        detail = (await maria.get(f"/api/issues/{REPO}/102")).json()
        assert detail["evaluation"]["evaluated_by"] == "agent"
        assert detail["evaluation"]["summary"] == "Requests YAML metrics export."
        assert detail["evaluation"]["total"] > 65.0
        assert detail["evaluation"]["tier"] == "P1"

        # Maintainer override changes tier and category and survives.
        over = await maria.post(
            f"/api/issues/{REPO}/103/override",
            json={"tier": "P1", "category": "docs", "reason": "blocks onboarding"},
        )
        assert over.status_code == 200
        assert over.json()["tier"] == "P1"
        assert over.json()["effective_category"] == "docs"

        # Sync marks removed issues closed.
        del h.forge.issues[(REPO, 103)]
        synced = (await maria.post(f"/api/issues/sync?repo={REPO}")).json()
        assert synced["total"] == 2
        after = (await maria.get(f"/api/issues?repo={REPO}")).json()
        assert [r["number"] for r in after] == [101, 102]


async def test_one_click_issue_verification_drafts_editable_reply_and_posts(
    h: Harness, tmp_path: Path
) -> None:
    """One-click verification inspects the default branch, saves the diagnosis,
    and creates an editable issue.comment proposal that the maintainer can edit
    and post under their own GitHub account."""
    await h.service.a.user_tokens.set("maria", UserToken(token="m"))  # type: ignore[union-attr]
    h.runner.on(
        "issue_diagnose",
        lambda task: {
            "category": "bug",
            "verdict": "confirmed",
            "confidence": "high",
            "summary": "Confirmed ZeroDivisionError when batch_size=0 in trainer.py.",
            "evidence": [
                "`trainer.py:42` divides `loss / batch_size` without checking `batch_size > 0`."
            ],
            "suggested_labels": ["needs review"],
            "draft_reply": (
                "Thanks @alice for the report! We confirmed this issue in `trainer.py:42` "
                "where `batch_size == 0` causes a `ZeroDivisionError`. We will guard this input."
            ),
            "scores": {"severity": 9, "impact": 8, "strategic": 7, "clarity": 9},
            "rationale": "Confirmed reproducible crash on main.",
        },
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post(f"/api/issues/{REPO}/101/diagnose", json={})
        assert res.status_code == 200, res.text
        await h.settle()

        detail = (await maria.get(f"/api/issues/{REPO}/101")).json()
        assert detail["diagnosis"]["verdict"] == "confirmed"
        assert detail["diagnosis"]["confidence"] == "high"
        assert "trainer.py:42" in detail["diagnosis"]["evidence"][0]
        assert detail["evaluation"]["tier"] == "P0"

        comment_props = [
            p
            for p in detail["proposals"]
            if p["action"]["action"]["kind"] == ActionKind.ISSUE_COMMENT
        ]
        label_props = [
            p
            for p in detail["proposals"]
            if p["action"]["action"]["kind"] == ActionKind.ISSUE_LABEL
        ]
        assert len(comment_props) == 1
        assert len(label_props) == 1
        prop_id = comment_props[0]["id"]

        # Maintainer edits the reply draft before posting, and posts as themselves.
        edited_body = (
            "Thanks @alice! Confirmed in `trainer.py:42`; a fix PR is on the way."
        )
        edited = await maria.post(
            f"/api/proposals/{prop_id}/edit",
            json={"payload": {"body": edited_body}},
        )
        assert edited.status_code == 200, edited.text

        approved = await maria.post(
            f"/api/proposals/{prop_id}/approve",
            json={"post_as_me": True},
        )
        assert approved.status_code == 200, approved.text
        await h.settle()

    comments = h.forge.writes_of("create_comment")
    assert len(comments) == 1
    assert comments[0]["number"] == 101
    assert "Thanks @alice! Confirmed in `trainer.py:42`" in comments[0]["body"]
    prop = await h.store.get_proposal(prop_id)
    assert prop is not None and prop.state == ProposalState.EXECUTED


async def test_manual_issue_reply_draft_and_access_control(
    h: Harness, tmp_path: Path
) -> None:
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "outsider") as outsider:
        denied = await outsider.get(f"/api/issues?repo={REPO}")
        assert denied.status_code == 403

    async with _client(app, "maria") as maria:
        res = await maria.post(
            f"/api/issues/{REPO}/102/draft",
            json={"body": "Thanks @carol, we can add YAML export in the next release."},
        )
        assert res.status_code == 200
        assert res.json()["proposal_id"] is not None
        detail = (await maria.get(f"/api/issues/{REPO}/102")).json()
        assert len(detail["proposals"]) == 1
