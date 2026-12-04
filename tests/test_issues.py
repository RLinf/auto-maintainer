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
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from auto_maintainer.domain.actions import ActionKind, ProposalState
from auto_maintainer.domain.issue_tasks import (
    TaskUpdateOp,
    apply_task_updates,
    parse_tracking_issue,
)
from auto_maintainer.domain.issues import (
    BASE_CATEGORY_SCORES,
    classify_issue_heuristic,
    heuristic_issue_evaluation,
    is_tracking_issue,
    issue_priority_key,
    recompute_issue_priority,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.ports import UserToken
from auto_maintainer.domain.scoring import StageGoal
from auto_maintainer.domain.snapshot import IssueComment, IssueSnapshot, LinkedPr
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


_TRACKING_BODY = """\
Community contribution tasks tracker.

### How to Contribute
1. Comment to claim a task.
2. Minimal PR checklist:
   - [ ] Self-contained code
   - [ ] README with launch command
   - [ ] Tests included

### 1. Algorithms

#### Core RL
- [ ] `[Easy]` **Dr. GRPO** — Unbiased GRPO【🚀contributing in acme/widget-hub#4, thanks @quincy 】
- [ ] `[Easy]` **CISPO** — Clipped IS policy optimization【🚀contributing, thanks @sharon 】
- [ ] `[Medium]` **FQL** — Flow Q-Learning【🚀contributing, thanks @dormant 】
- [ ] `[Easy]` **GSPO** — Sequence-level policy optimization

### 2. Environments

#### Benchmarks
- [x] `[Easy]` **SmolEnv** — Lightweight benchmark【🎉done in [acme/widget-hub#2](https://github.com/acme/widget-hub/pull/2), thanks @asaka 】
- [ ] `[Medium]` **VLABench** — Long-horizon benchmark
- [ ] `[Medium]` **LocoBench** — Locomotion benchmark
"""


def _tracking_issue() -> IssueSnapshot:
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    return IssueSnapshot(
        repo=REPO,
        number=200,
        title="v0.5 Community Contribution Tasks",
        body=_TRACKING_BODY,
        author="maria",
        created_at=now - timedelta(days=25),
        updated_at=now,
        url=f"https://github.com/{REPO}/issues/200",
        comments_count=6,
        comments=[
            IssueComment(
                id=1,
                author="dormant",
                body="I'd like to claim FQL!",
                created_at=now - timedelta(days=20),
            ),
            IssueComment(
                id=2,
                author="maria",
                body="> I'd like to claim FQL!\n\nWelcome @dormant! Marked FQL in progress.",
                created_at=now - timedelta(days=19),
            ),
            IssueComment(
                id=3,
                author="sharon",
                body="I opened acme/widget-hub#10 for CISPO! All tests passed.",
                created_at=now - timedelta(days=1),
            ),
            IssueComment(
                id=4,
                author="cyan",
                body="I'd like to claim VLABench and check the observation parity.",
                created_at=now - timedelta(hours=5),
            ),
            IssueComment(
                id=5,
                author="bob",
                body="Hi, I'd like to claim CISPO as well if nobody is working on it.",
                created_at=now - timedelta(hours=3),
            ),
            IssueComment(
                id=6,
                author="quincy",
                body="Would you be open to adding **NewAlgo** as a new task under Algorithms?",
                created_at=now - timedelta(hours=2),
            ),
        ],
        linked_prs=[
            LinkedPr(
                repo="acme/widget-hub",
                number=2,
                title="feat: add SmolEnv",
                state="MERGED",
                author="asaka",
                url="https://github.com/acme/widget-hub/pull/2",
                merged_at=now - timedelta(days=10),
            ),
            LinkedPr(
                repo="acme/widget-hub",
                number=4,
                title="feat: add Dr. GRPO",
                state="MERGED",
                author="quincy",
                url="https://github.com/acme/widget-hub/pull/4",
                merged_at=now - timedelta(hours=1),
            ),
            LinkedPr(
                repo="acme/widget-hub",
                number=10,
                title="feat: add CISPO",
                state="OPEN",
                author="sharon",
                url="https://github.com/acme/widget-hub/pull/10",
                updated_at=now - timedelta(hours=4),
            ),
        ],
    )


def test_tracking_issue_parsing_drift_conflicts_stale_and_body_updates() -> None:
    issue = _tracking_issue()
    assert is_tracking_issue(issue)
    assert classify_issue_heuristic(issue) == "tracking"

    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    board = parse_tracking_issue(issue, maintainers={"maria"}, now=now, stale_days=14)

    # Skipped meta checklist items under "How to Contribute"
    titles = [t.title for t in board.tasks]
    assert titles == [
        "Dr. GRPO",
        "CISPO",
        "FQL",
        "GSPO",
        "SmolEnv",
        "VLABench",
        "LocoBench",
    ]
    by_title = {t.title: t for t in board.tasks}

    # Dr. GRPO has a MERGED PR -> pr_merged + mark_done drift
    assert by_title["Dr. GRPO"].status == "pr_merged"
    assert by_title["Dr. GRPO"].drift is not None
    assert by_title["Dr. GRPO"].drift.kind == "mark_done"

    # CISPO has an OPEN cross-repo PR not yet in body -> pr_open + link_pr drift
    assert by_title["CISPO"].status == "pr_open"
    assert by_title["CISPO"].drift is not None
    assert by_title["CISPO"].drift.kind == "link_pr"
    assert "acme/widget-hub#10" in by_title["CISPO"].drift.prs

    # FQL claimed 20 days ago with no PR -> stale
    assert by_title["FQL"].status == "stale"
    assert by_title["FQL"].is_stale is True
    assert by_title["FQL"].days_inactive is not None
    assert by_title["FQL"].days_inactive >= 19

    # VLABench claimed in comment #4 -> in_progress + mark_claimed drift
    assert by_title["VLABench"].status == "in_progress"
    assert by_title["VLABench"].drift is not None
    assert by_title["VLABench"].drift.kind == "mark_claimed"
    assert by_title["VLABench"].drift.assignee == "cyan"

    # SmolEnv is checked [x] -> done, no drift
    assert by_title["SmolEnv"].status == "done"
    assert by_title["SmolEnv"].drift is None

    # Comment #1 was handled by #2; comments #3, #4, #5, #6 are pending
    by_cid = {c.id: c for c in board.comments}
    assert by_cid[1].handled is True
    assert by_cid[3].handled is False
    assert by_cid[4].handled is False
    assert by_cid[5].handled is False
    assert by_cid[5].conflicts and by_cid[5].conflicts[0].task_title == "CISPO"
    assert by_cid[6].proposed_title == "NewAlgo"
    assert board.summary.pending_comments == 4
    assert board.summary.merged_to_close_count == 1
    assert board.summary.stale_count == 1

    # Apply batched updates: mark Dr. GRPO done, link CISPO PR, release FQL, add NewAlgo
    preview = apply_task_updates(
        issue.title,
        issue.body,
        [
            TaskUpdateOp(
                op="set_status",
                line_index=by_title["Dr. GRPO"].line_index,
                checked=True,
                assignee="quincy",
                prs=["acme/widget-hub#4"],
                done=True,
            ),
            TaskUpdateOp(
                op="set_status",
                line_index=by_title["CISPO"].line_index,
                checked=False,
                assignee="sharon",
                prs=["acme/widget-hub#10"],
                done=False,
            ),
            TaskUpdateOp(op="release", line_index=by_title["FQL"].line_index),
            TaskUpdateOp(
                op="add_task",
                section="1. Algorithms",
                subsection="Core RL",
                title="NewAlgo",
                description="Fresh algorithm",
                tags=["Easy"],
                assignee="quincy",
            ),
        ],
    )
    assert "- [x] `[Easy]` **Dr. GRPO**" in preview.new_body
    assert "🎉done in acme/widget-hub#4, thanks @quincy" in preview.new_body
    assert "🚀contributing in acme/widget-hub#10, thanks @sharon" in preview.new_body
    assert "- [ ] `[Medium]` **FQL** — Flow Q-Learning\n" in preview.new_body
    assert (
        "- [ ] `[Easy]` **NewAlgo** — Fresh algorithm【🚀contributing, thanks @quincy 】"
        in preview.new_body
    )
    assert preview.changed_lines > 0
    assert "@@" in preview.diff


async def test_tracking_issue_api_apply_only_as_person_and_comment_reply(
    h: Harness, tmp_path: Path
) -> None:
    """Tracking issue API returns board state, previews diffs, enforces ONLY_AS_PERSON
    on issue.edit, supports paired comment drafts, instant nudge drafts, and
    comment-targeted codebase-aware agent replies."""
    issue = _tracking_issue()
    h.forge.issues[(REPO, 200)] = issue
    await h.service.a.user_tokens.set("maria", UserToken(token="m"))  # type: ignore[union-attr]
    h.runner.on(
        "issue_diagnose",
        lambda task: {
            "summary": "Confirmed VLABench is unclaimed and gave EnvWorker pointer.",
            "evidence": [
                "`envs/base.py:EnvWorker` provides the chunked step interface."
            ],
            "draft_reply": (
                "Welcome @cyan! There is no overlapping work on **VLABench**. "
                "You can subclass `EnvWorker` in `envs/base.py` for the hub worker."
            ),
        },
    )

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        await maria.post(f"/api/issues/sync?repo={REPO}")
        listing = (await maria.get(f"/api/issues?repo={REPO}")).json()
        row200 = next(r for r in listing if r["number"] == 200)
        assert row200["category"] == "tracking"
        assert row200["tracking"]["total"] == 7
        assert row200["tracking"]["pending_comments"] == 4

        detail = (await maria.get(f"/api/issues/{REPO}/200")).json()
        assert detail["tracking"] is not None
        cispo = next(t for t in detail["tracking"]["tasks"] if t["title"] == "CISPO")

        # 1. Preview diff
        prev = (
            await maria.post(
                f"/api/issues/{REPO}/200/tasks/preview",
                json={
                    "operations": [
                        {
                            "op": "set_status",
                            "line_index": cispo["line_index"],
                            "checked": False,
                            "assignee": "sharon",
                            "prs": ["acme/widget-hub#10"],
                            "done": False,
                        }
                    ]
                },
            )
        ).json()
        assert "acme/widget-hub#10" in prev["diff"]

        # 2. Apply creates editable issue.edit + paired issue.comment proposals
        applied = (
            await maria.post(
                f"/api/issues/{REPO}/200/tasks/apply",
                json={
                    "operations": [
                        {
                            "op": "set_status",
                            "line_index": cispo["line_index"],
                            "checked": False,
                            "assignee": "sharon",
                            "prs": ["acme/widget-hub#10"],
                            "done": False,
                        }
                    ],
                    "reply_body": "Thanks @sharon! Linked acme/widget-hub#10 in the tracker.",
                },
            )
        ).json()
        edit_prop_id = applied["edit_proposal_id"]
        reply_prop_id = applied["reply_proposal_id"]
        assert edit_prop_id and reply_prop_id

        # Approving issue.edit WITHOUT as_me must be refused (ONLY_AS_PERSON)
        refused = await maria.post(f"/api/proposals/{edit_prop_id}/approve", json={})
        assert refused.status_code == 409

        # Approving issue.edit WITH as_me executes update_issue as maria
        ok_edit = await maria.post(
            f"/api/proposals/{edit_prop_id}/approve", json={"as_me": True}
        )
        assert ok_edit.status_code == 200, ok_edit.text
        ok_reply = await maria.post(
            f"/api/proposals/{reply_prop_id}/approve", json={"as_me": True}
        )
        assert ok_reply.status_code == 200, ok_reply.text
        await h.settle()

        edits = h.forge.writes_of("update_issue")
        assert len(edits) == 1
        assert edits[0]["number"] == 200
        assert "acme/widget-hub#10, thanks @sharon" in edits[0]["body"]

        # 3. Comment-targeted codebase-aware AI reply draft
        ai_res = await maria.post(
            f"/api/issues/{REPO}/200/comments/4/draft-reply",
            json={"instructions": "Point to EnvWorker"},
        )
        assert ai_res.status_code == 200
        await h.settle()

        # 4. Instant nudge draft (stale check-in)
        nudge = await maria.post(
            f"/api/issues/{REPO}/200/tasks/nudge-draft",
            json={
                "kind": "stale",
                "task_title": "FQL",
                "assignee": "dormant",
                "days_inactive": 20,
            },
        )
        assert nudge.status_code == 200
        assert nudge.json()["proposal_id"] is not None

        after_detail = (await maria.get(f"/api/issues/{REPO}/200")).json()
        pending_bodies = [
            p["action"]["action"]["payload"]["body"]
            for p in after_detail["proposals"]
            if p["action"]["action"]["kind"] == ActionKind.ISSUE_COMMENT
        ]
        assert any("Welcome @cyan!" in b for b in pending_bodies)
        assert any("@dormant" in b and "20 days" in b for b in pending_bodies)


async def test_issue_comment_updates_snapshot_and_clears_needs_reply(
    h: Harness, tmp_path: Path
) -> None:
    """Approving an issue.comment proposal immediately updates the stored
    IssueSnapshot so replied comments stop showing as 'Needs reply' without
    waiting for a manual refresh, even if the forge read lags briefly."""
    issue = _tracking_issue()
    h.forge.issues[(REPO, 200)] = issue
    await h.service.a.user_tokens.set("maria", UserToken(token="m"))  # type: ignore[union-attr]

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        await maria.post(f"/api/issues/sync?repo={REPO}")
        before = (await maria.get(f"/api/issues/{REPO}/200")).json()
        by_cid = {c["id"]: c for c in before["tracking"]["comments"]}
        assert by_cid[3]["handled"] is False
        assert before["tracking"]["summary"]["pending_comments"] == 4

        # 1. Post a reply to @sharon as maria -> immediately marked handled.
        draft = (
            await maria.post(
                f"/api/issues/{REPO}/200/draft",
                json={"body": "Thanks @sharon! Reviewing acme/widget-hub#10 shortly."},
            )
        ).json()
        ok = await maria.post(
            f"/api/proposals/{draft['proposal_id']}/approve", json={"as_me": True}
        )
        assert ok.status_code == 200, ok.text
        await h.settle()

        stored = await h.store.get_issue_snapshot(REPO, 200)
        assert stored is not None
        assert any("@sharon" in c.body and c.author == "maria" for c in stored.comments)

        after = (await maria.get(f"/api/issues/{REPO}/200")).json()
        by_cid_after = {c["id"]: c for c in after["tracking"]["comments"]}
        assert by_cid_after[3]["handled"] is True
        assert by_cid_after[3]["handled_by"] == "maria"
        assert after["tracking"]["summary"]["pending_comments"] == 3

        listing = (await maria.get(f"/api/issues?repo={REPO}")).json()
        row200 = next(r for r in listing if r["number"] == 200)
        assert row200["tracking"]["pending_comments"] == 3

        # 2. Post a reply to @bob as the service account, simulating forge read lag.
        stale_snapshot = h.forge.issues[(REPO, 200)]
        orig_get_issue = h.forge.get_issue

        async def lagging_get_issue(repo: str, number: int):
            if repo == REPO and number == 200:
                return stale_snapshot
            return await orig_get_issue(repo, number)

        h.forge.get_issue = lagging_get_issue  # type: ignore[method-assign]
        try:
            draft2 = (
                await maria.post(
                    f"/api/issues/{REPO}/200/draft",
                    json={"body": "Hi @bob, CISPO is already claimed by @sharon."},
                )
            ).json()
            ok2 = await maria.post(
                f"/api/proposals/{draft2['proposal_id']}/approve", json={}
            )
            assert ok2.status_code == 200, ok2.text
            await h.settle()

            stored2 = await h.store.get_issue_snapshot(REPO, 200)
            assert stored2 is not None
            assert any("Hi @bob" in c.body for c in stored2.comments)

            after2 = (await maria.get(f"/api/issues/{REPO}/200")).json()
            by_cid2 = {c["id"]: c for c in after2["tracking"]["comments"]}
            assert by_cid2[5]["handled"] is True
            assert after2["tracking"]["summary"]["pending_comments"] == 2
        finally:
            h.forge.get_issue = orig_get_issue  # type: ignore[method-assign]


async def test_issue_detail_and_poller_refresh_external_replies_and_body_edits(
    h: Harness, tmp_path: Path
) -> None:
    """Open issue detail views and background polling pick up new comments and body
    edits made directly on the forge, and recognize maintainers from governance.yaml."""
    issue = _tracking_issue()
    h.forge.issues[(REPO, 200)] = issue
    # Register a second maintainer (different from issue.author "maria") in governance.
    h.memory.files[f"repos/{REPO}/governance.yaml"] = (
        "schema: 1\n"
        "established: true\n"
        "roles:\n"
        "  - id: maintainer\n"
        "    name: Maintainer\n"
        "    level: 2\n"
        "    maintains: true\n"
        "members:\n"
        "  - login: maria\n"
        "    role: maintainer\n"
        "  - login: alex\n"
        "    role: maintainer\n"
    )

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        # Prime the local snapshot cache (comments & linked_prs already present).
        first = (await maria.get(f"/api/issues/{REPO}/200")).json()
        by_cid = {c["id"]: c for c in first["tracking"]["comments"]}
        assert by_cid[4]["handled"] is False
        assert by_cid[6]["handled"] is False

        # External reply by maintainer @alex + external body edit on the forge.
        now = datetime(2026, 12, 20, 14, tzinfo=UTC)
        ext_reply = IssueComment(
            id=99,
            author="alex",
            body="Welcome @cyan! Feel free to take VLABench.",
            created_at=now,
            updated_at=now,
        )
        updated_body = issue.body.replace(
            "- [ ] `[Medium]` **VLABench** — Long-horizon benchmark",
            "- [ ] `[Medium]` **VLABench** — Long-horizon benchmark【🚀contributing, thanks @cyan 】",
        )
        h.forge.issues[(REPO, 200)] = issue.model_copy(
            update={
                "body": updated_body,
                "comments": [*issue.comments, ext_reply],
                "comments_count": len(issue.comments) + 1,
                "updated_at": now,
            }
        )

        # Reloading issue_detail (without /refresh) picks up the external reply & body edit.
        second = (await maria.get(f"/api/issues/{REPO}/200")).json()
        assert "thanks @cyan" in second["issue"]["body"]
        by_cid2 = {c["id"]: c for c in second["tracking"]["comments"]}
        assert by_cid2[4]["handled"] is True
        assert by_cid2[4]["handled_by"] == "alex"
        assert second["tracking"]["summary"]["pending_comments"] == 3

        # Simulate GitHub's list_open_issues omitting comments while a new reply arrives,
        # and verify background polling fetches full issue details and updates the store.
        later = datetime(2026, 12, 20, 15, tzinfo=UTC)
        ext_reply2 = IssueComment(
            id=100,
            author="alex",
            body="Sounds great @quincy, let's add NewAlgo!",
            created_at=later,
            updated_at=later,
        )
        cur = h.forge.issues[(REPO, 200)]
        h.forge.issues[(REPO, 200)] = cur.model_copy(
            update={
                "comments": [*cur.comments, ext_reply2],
                "comments_count": len(cur.comments) + 1,
                "updated_at": later,
            }
        )
        orig_list = h.forge.list_open_issues

        async def list_without_comments(repo: str):
            items = await orig_list(repo)
            return [
                i.model_copy(update={"comments": [], "linked_prs": []}) for i in items
            ]

        h.forge.list_open_issues = list_without_comments  # type: ignore[method-assign]
        try:
            await h.service.poller.poll_repo(REPO)
        finally:
            h.forge.list_open_issues = orig_list  # type: ignore[method-assign]

        listing = (await maria.get(f"/api/issues?repo={REPO}")).json()
        row200 = next(r for r in listing if r["number"] == 200)
        assert row200["tracking"]["pending_comments"] == 2


async def test_comment_reply_proposes_paired_task_list_edit(
    h: Harness, tmp_path: Path
) -> None:
    """Drafting a reply to a contributor comment on a tracking issue also proposes
    the corresponding top task-list issue.edit (linking contributor & PR/issue refs,
    splitting/adding a sub-task line, or appending a claim without clobbering another
    contributor's badge)."""
    issue = _tracking_issue()
    h.forge.issues[(REPO, 200)] = issue
    await h.service.a.user_tokens.set("maria", UserToken(token="m"))  # type: ignore[union-attr]

    board = parse_tracking_issue(issue, maintainers={"maria"})
    by_title = {t.title: t for t in board.tasks}
    vla_line = by_title["VLABench"].line_index
    loco_line = by_title["LocoBench"].line_index
    cispo_line = by_title["CISPO"].line_index

    seen_prompts: list[str] = []

    # 1. Link contributor + multiple PR/issue refs on an existing task line.
    def reply_vlabench(task):
        seen_prompts.append(task.prompt)
        return {
            "summary": "Confirmed VLABench claim and linked #301, #302, #303.",
            "evidence": ["`envs/base.py:EnvWorker`"],
            "draft_reply": "Welcome @cyan! Linking #301, #302, #303 in the tracker.",
            "task_updates": [
                {
                    "op": "set_status",
                    "line_index": vla_line,
                    "assignee": "@cyan",
                    "prs": [
                        "#301",
                        "302",
                        f"https://github.com/{REPO}/issues/303",
                        "#200",  # self-reference must be stripped
                    ],
                    "done": False,
                }
            ],
        }

    h.runner.on("issue_diagnose", reply_vlabench)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post(
            f"/api/issues/{REPO}/200/comments/4/draft-reply", json={}
        )
        assert res.status_code == 200
        await h.settle()

        assert seen_prompts and f"line_index={vla_line}" in seen_prompts[0]
        assert "Tracking issue sections:" in seen_prompts[0]

        detail = (await maria.get(f"/api/issues/{REPO}/200")).json()
        comment_props = [
            p
            for p in detail["proposals"]
            if p["action"]["action"]["kind"] == ActionKind.ISSUE_COMMENT
        ]
        edit_props = [
            p
            for p in detail["proposals"]
            if p["action"]["action"]["kind"] == ActionKind.ISSUE_EDIT
        ]
        assert len(comment_props) == 1
        assert len(edit_props) == 1
        edit_payload = edit_props[0]["action"]["action"]["payload"]
        assert edit_payload["base_body"] == issue.body
        assert (
            "**VLABench** — Long-horizon benchmark"
            "【🚀contributing in #301, #302, #303, thanks @cyan 】"
            in edit_payload["body"]
        )
        assert "#200" not in edit_payload["body"]

        # Approving the paired issue.edit as maria updates the forge & local snapshot.
        ok = await maria.post(
            f"/api/proposals/{edit_props[0]['id']}/approve", json={"as_me": True}
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
        assert len(h.forge.writes_of("update_issue")) == 1

        # 2. Split out a dedicated sub-task line right after an existing line +
        #    append a partial-scope claim without clobbering another contributor.
        def reply_split_and_append(task):
            return {
                "summary": "Split LocoBench EDU and appended @bob's scope on CISPO.",
                "evidence": [],
                "draft_reply": "Thanks @quincy! Added a dedicated LocoBench EDU line.",
                "task_updates": [
                    {
                        "op": "add_task",
                        "line_index": loco_line,
                        "title": "LocoBench EDU",
                        "description": "Quadruped EDU variant",
                        "tags": ["Medium"],
                        "assignee": "quincy",
                        "prs": ["#401 #402 #403"],
                    },
                    {
                        "op": "set_status",
                        "line_index": cispo_line,
                        "assignee": "bob",
                        "scope": "Async variant",
                        "prs": ["#404"],
                        # Omit append_claim: sanitizer must still preserve @sharon!
                    },
                    {
                        "op": "set_status",
                        "line_index": 9999,  # invalid index -> ignored
                        "assignee": "stranger",
                    },
                ],
            }

        h.runner.on("issue_diagnose", reply_split_and_append)
        res2 = await maria.post(
            f"/api/issues/{REPO}/200/comments/6/draft-reply", json={}
        )
        assert res2.status_code == 200
        await h.settle()

        detail2 = (await maria.get(f"/api/issues/{REPO}/200")).json()
        edit_props2 = [
            p
            for p in detail2["proposals"]
            if p["action"]["action"]["kind"] == ActionKind.ISSUE_EDIT
        ]
        assert len(edit_props2) == 1
        body2 = edit_props2[0]["action"]["action"]["payload"]["body"]
        lines2 = body2.splitlines()
        loco_idx = next(i for i, ln in enumerate(lines2) if "**LocoBench**" in ln)
        assert lines2[loco_idx + 1] == (
            "- [ ] `[Medium]` **LocoBench EDU** — Quadruped EDU variant"
            "【🚀contributing in #401, #402, #403, thanks @quincy 】"
        )
        cispo_ln = next(ln for ln in lines2 if "**CISPO**" in ln)
        assert "thanks @sharon" in cispo_ln
        assert "🚀 Async variant contributing in #404, thanks @bob" in cispo_ln


def test_apply_task_updates_append_replaces_same_assignee_and_splits_at_line() -> None:
    """Updating a contributor's badge on a multi-claim line replaces their badge
    without duplicating it or touching other contributors; add_task with line_index
    inserts right below that line matching its bullet and indent."""
    body = (
        "### Robots\n"
        "  * [ ] **Quadruped** — Real-world"
        "【🚀 G1 contributing in #10, thanks @alice 】"
        "【🚀 Go2 contributing in #20, thanks @quincy 】\n"
        "  * [ ] **Other** — Next item\n"
    )
    prev = apply_task_updates(
        "Tracker",
        body,
        [
            TaskUpdateOp(
                op="set_status",
                line_index=1,
                assignee="quincy",
                scope="Go2 EDU",
                prs=["#20", "#21", "#22"],
                append_claim=True,
            ),
            TaskUpdateOp(
                op="add_task",
                line_index=1,
                title="Go2 Air",
                assignee="quincy",
                prs=["#23"],
            ),
        ],
    )
    lines = prev.new_body.splitlines()
    assert lines[1].count("@quincy") == 1
    assert "thanks @alice" in lines[1]
    assert "🚀 Go2 EDU contributing in #20, #21, #22, thanks @quincy" in lines[1]
    assert lines[2] == "  * [ ] **Go2 Air**【🚀contributing in #23, thanks @quincy 】"
    assert lines[3] == "  * [ ] **Other** — Next item"


async def test_tracking_comment_resolve_batch_reopen_and_persistence(
    h: Harness, tmp_path: Path
) -> None:
    """Single and batch Resolve persist in the store across reloads/syncs without
    posting any GitHub comment, decrement pending_comments on both list and detail
    APIs, stay distinct from Replied, and support Reopen (undo)."""
    issue = _tracking_issue()
    h.forge.issues[(REPO, 200)] = issue

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "outsider") as outsider:
        denied = await outsider.post(
            f"/api/issues/{REPO}/200/comments/resolve",
            json={"comment_ids": [3], "resolved": True},
        )
        assert denied.status_code == 403

    async with _client(app, "maria") as maria:
        await maria.post(f"/api/issues/sync?repo={REPO}")
        before = (await maria.get(f"/api/issues/{REPO}/200")).json()
        assert before["tracking"]["summary"]["pending_comments"] == 4
        assert before["tracking"]["summary"]["resolved_comments"] == 0

        # 1. Single-click resolve comment #3
        res1 = await maria.post(
            f"/api/issues/{REPO}/200/comments/resolve",
            json={"comment_ids": [3], "resolved": True},
        )
        assert res1.status_code == 200, res1.text
        assert res1.json()["count"] == 1
        assert not h.forge.writes_of("create_comment")

        # 2. Batch resolve comments #4 and #5
        res2 = await maria.post(
            f"/api/issues/{REPO}/200/comments/resolve",
            json={"comment_ids": [4, 5], "resolved": True},
        )
        assert res2.status_code == 200, res2.text
        assert res2.json()["count"] == 2
        assert not h.forge.writes_of("create_comment")

        # Survives sync and reload
        await maria.post(f"/api/issues/sync?repo={REPO}")
        detail = (await maria.get(f"/api/issues/{REPO}/200")).json()
        assert detail["tracking"]["summary"]["pending_comments"] == 1
        assert detail["tracking"]["summary"]["resolved_comments"] == 3
        by_cid = {c["id"]: c for c in detail["tracking"]["comments"]}
        # Comment #1 was replied to on GitHub (handled=True, resolved=False)
        assert by_cid[1]["handled"] is True
        assert by_cid[1]["resolved"] is False
        # Comment #3 was manually resolved (handled=False, resolved=True, resolved_by="maria")
        assert by_cid[3]["handled"] is False
        assert by_cid[3]["resolved"] is True
        assert by_cid[3]["resolved_by"] == "maria"
        # Comment #6 remains pending
        assert by_cid[6]["handled"] is False
        assert by_cid[6]["resolved"] is False

        # Issues list badge reflects only remaining pending comment
        listing = (await maria.get(f"/api/issues?repo={REPO}")).json()
        row200 = next(r for r in listing if r["number"] == 200)
        assert row200["tracking"]["pending_comments"] == 1

        # 3. Reopen (Undo) comment #3
        reopened = await maria.post(
            f"/api/issues/{REPO}/200/comments/resolve",
            json={"comment_ids": [3], "resolved": False},
        )
        assert reopened.status_code == 200, reopened.text
        after_reopen = (await maria.get(f"/api/issues/{REPO}/200")).json()
        assert after_reopen["tracking"]["summary"]["pending_comments"] == 2
        assert after_reopen["tracking"]["summary"]["resolved_comments"] == 2
        by_cid_reopen = {c["id"]: c for c in after_reopen["tracking"]["comments"]}
        assert by_cid_reopen[3]["resolved"] is False
        assert by_cid_reopen[3]["resolved_by"] is None


async def test_tracking_comment_auto_triage_caching_and_manual_triage(
    h: Harness, tmp_path: Path
) -> None:
    """Auto-triage runs in the background on newly synced unhandled tracking-issue
    comments using the quick model, caches per comment ID + updated_at, splits
    badge counts so only comments needing a reply count in pending_comments,
    re-triages when a comment is edited, and supports manual AI triage."""
    from auto_maintainer.agents.router import is_quick
    from auto_maintainer.domain.agents import TaskKind

    issue = _tracking_issue()
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    thanks_comment = IssueComment(
        id=7,
        author="dormant",
        body="Thanks a lot, got it!",
        created_at=now - timedelta(minutes=30),
        updated_at=now - timedelta(minutes=30),
    )
    issue = issue.model_copy(
        update={
            "comments": [*issue.comments, thanks_comment],
            "comments_count": len(issue.comments) + 1,
        }
    )
    h.forge.issues[(REPO, 200)] = issue

    triage_calls: list[dict] = []

    def triage_handler(task):
        assert task.kind == TaskKind.ISSUE_COMMENT_TRIAGE
        assert task.budget == "quick"
        assert is_quick(task)
        assert "Tracking task list:" in task.prompt
        triage_calls.append({"prompt": task.prompt, "by": task.requested_by})
        items = []
        for cid, needs_reply, reason in [
            (3, True, "PR link update"),
            (4, True, "Task claim"),
            (5, True, "Task claim conflict"),
            (6, True, "New task proposal"),
            (7, False, "Polite acknowledgement"),
            (8, False, "Polite thanks"),
        ]:
            if f"Comment ID {cid} " in task.prompt:
                items.append(
                    {
                        "comment_id": cid,
                        "needs_reply": needs_reply,
                        "reason": reason,
                    }
                )
        return {"items": items}

    h.runner.on("issue_comment_triage", triage_handler)

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        # 1. Syncing a tracking issue automatically triages newly synced unhandled comments.
        await maria.post(f"/api/issues/sync?repo={REPO}")
        await h.settle()
        assert len(triage_calls) == 1
        assert "Immediately preceding comments:" in triage_calls[0]["prompt"]

        detail = (await maria.get(f"/api/issues/{REPO}/200")).json()
        # Comments 3, 4, 5, 6 need reply; comment 7 is low-priority (likely no reply needed)
        assert detail["tracking"]["summary"]["pending_comments"] == 4
        assert detail["tracking"]["summary"]["low_priority_comments"] == 1
        by_cid = {c["id"]: c for c in detail["tracking"]["comments"]}
        assert by_cid[7]["triage_needs_reply"] is False
        assert by_cid[7]["triage_reason"] == "Polite acknowledgement"
        assert by_cid[4]["triage_needs_reply"] is True
        assert by_cid[4]["triage_reason"] == "Task claim"

        # Issues list badge counts only comments needing a reply (4, not 5)
        listing = (await maria.get(f"/api/issues?repo={REPO}")).json()
        row200 = next(r for r in listing if r["number"] == 200)
        assert row200["tracking"]["pending_comments"] == 4
        assert row200["tracking"]["low_priority_comments"] == 1

        # 2. Polling again with no new/edited comments uses cache (no new agent call)
        await h.poll(REPO)
        assert len(triage_calls) == 1

        # 3. A newly posted polite comment #8 triggers auto-triage for #8 only
        later = now + timedelta(minutes=10)
        new_comment = IssueComment(
            id=8,
            author="cyan",
            body="Sounds good, thank you!",
            created_at=later,
            updated_at=later,
        )
        cur = h.forge.issues[(REPO, 200)]
        h.forge.issues[(REPO, 200)] = cur.model_copy(
            update={
                "comments": [*cur.comments, new_comment],
                "comments_count": len(cur.comments) + 1,
                "updated_at": later,
            }
        )
        await h.poll(REPO)
        assert len(triage_calls) == 2
        assert "Comment ID 8 " in triage_calls[1]["prompt"]
        assert "Comment ID 4 " not in triage_calls[1]["prompt"]

        detail2 = (await maria.get(f"/api/issues/{REPO}/200")).json()
        assert detail2["tracking"]["summary"]["pending_comments"] == 4
        assert detail2["tracking"]["summary"]["low_priority_comments"] == 2

        # 4. Editing comment #7 (changing updated_at) invalidates its cache and re-triages it
        edited_at = later + timedelta(minutes=5)
        h.runner.on(
            "issue_comment_triage",
            lambda task: {
                "items": [
                    {
                        "comment_id": 7,
                        "needs_reply": True,
                        "reason": "Question added on edit",
                    }
                ]
            },
        )
        cur2 = h.forge.issues[(REPO, 200)]
        edited_comments = [
            c.model_copy(
                update={
                    "body": "Thanks! Also, should I target main or dev branch?",
                    "updated_at": edited_at,
                }
            )
            if c.id == 7
            else c
            for c in cur2.comments
        ]
        h.forge.issues[(REPO, 200)] = cur2.model_copy(
            update={"comments": edited_comments, "updated_at": edited_at}
        )
        await h.poll(REPO)

        detail3 = (await maria.get(f"/api/issues/{REPO}/200")).json()
        assert detail3["tracking"]["summary"]["pending_comments"] == 5
        assert detail3["tracking"]["summary"]["low_priority_comments"] == 1
        by_cid3 = {c["id"]: c for c in detail3["tracking"]["comments"]}
        assert by_cid3[7]["triage_needs_reply"] is True
        assert by_cid3[7]["triage_reason"] == "Question added on edit"

        # 5. Manual AI triage button with force=True re-runs triage on existing comments
        manual_ran = []
        h.runner.on(
            "issue_comment_triage",
            lambda task: (
                manual_ran.append(task.requested_by),
                {
                    "items": [
                        {
                            "comment_id": 7,
                            "needs_reply": False,
                            "reason": "Already answered",
                        }
                    ]
                },
            )[1],
        )
        res_manual = await maria.post(
            f"/api/issues/{REPO}/200/comments/triage",
            json={"force": True},
        )
        assert res_manual.status_code == 200, res_manual.text
        await h.settle()
        assert manual_ran == ["maria"]
        detail4 = (await maria.get(f"/api/issues/{REPO}/200")).json()
        assert detail4["tracking"]["summary"]["pending_comments"] == 4
        assert detail4["tracking"]["summary"]["low_priority_comments"] == 2


async def test_ai_draft_reply_no_reply_needed_skips_filler_draft_and_updates_triage(
    h: Harness, tmp_path: Path
) -> None:
    """When AI draft reply judges that a comment needs no GitHub reply, it creates
    no issue.comment proposal, records needs_reply=False in the job result, and
    updates the triage cache so the maintainer can resolve it directly."""
    issue = _tracking_issue()
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    polite = IssueComment(
        id=9,
        author="dormant",
        body="Got it, thanks!",
        created_at=now,
        updated_at=now,
    )
    issue = issue.model_copy(
        update={
            "comments": [*issue.comments, polite],
            "comments_count": len(issue.comments) + 1,
        }
    )
    h.forge.issues[(REPO, 200)] = issue

    h.runner.on(
        "issue_diagnose",
        lambda task: {
            "needs_reply": False,
            "no_reply_reason": "Polite thank-you with no new claim or question.",
            "summary": "Contributor acknowledged earlier reply; no GitHub comment needed.",
            "evidence": [],
            "draft_reply": "",
            "task_updates": [],
        },
    )

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, "maria") as maria:
        res = await maria.post(
            f"/api/issues/{REPO}/200/comments/9/draft-reply", json={}
        )
        assert res.status_code == 200, res.text
        evt_id = res.json()["event"]
        await h.settle()

        # No filler issue.comment proposal was created
        detail = (await maria.get(f"/api/issues/{REPO}/200")).json()
        comment_props = [
            p
            for p in detail["proposals"]
            if p["action"]["action"]["kind"] == ActionKind.ISSUE_COMMENT
        ]
        assert not comment_props

        # Comment #9 moved to low-priority / likely no reply needed
        by_cid = {c["id"]: c for c in detail["tracking"]["comments"]}
        assert by_cid[9]["triage_needs_reply"] is False
        assert "Polite thank-you" in by_cid[9]["triage_reason"]
        assert detail["tracking"]["summary"]["pending_comments"] == 4
        assert detail["tracking"]["summary"]["low_priority_comments"] == 1

        # Job view exposes needs_reply=False and comment_id so UI offers Resolve directly
        job_view = (await maria.get(f"/api/jobs/{evt_id}")).json()
        assert job_view["result"]["needs_reply"] is False
        assert job_view["result"]["comment_id"] == 9
        assert "Polite thank-you" in job_view["result"]["no_reply_reason"]
