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

"""Reviews a maintainer asks for: the repository's own skills, questions for the
person who asked (never about posting), one review per commit and agent, posting the
draft as yourself, and when reviews start on their own."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.agents.approver import posting_request
from auto_maintainer.domain.actions import (
    ActionKind,
    ActionStatus,
    ReviewPostPayload,
    make_action,
)
from auto_maintainer.domain.agents import (
    AgentQuestion,
    AgentResult,
    InputQuestion,
    QuestionKind,
    TaskKind,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.records import ActionRecord, Job, JobStatus
from auto_maintainer.domain.settings import UserToken
from auto_maintainer.domain.snapshot import CheckConclusion, CheckRun, CheckStatus
from auto_maintainer.testing.demo import build_demo
from auto_maintainer.testing.fakes import report
from auto_maintainer.web.app import create_app

REPO = "acme/widget"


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


def _skill(h: Any, number: int, sha: str) -> None:
    """A review skill in the repository, where the workspace checks the PR out."""
    root = h.service.a.workspace.root / f"{REPO.replace('/', '__')}-{number}-{sha[:7]}"
    skill = root / ".agents" / "skills" / "code-review" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: code-review\ndescription: How this project reviews PRs\n---\nRead it.\n"
    )


# -- what agents may ask ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "text", "posting"),
    [
        ("permission", "gh pr comment 42 --body 'nice'", True),
        ("permission", "gh api repos/a/b/pulls/1/reviews -X POST -f body=x", True),
        ("permission", "git push origin HEAD", True),
        ("permission", "gh pr view 42 --json files", False),
        ("input", "Should I post these review comments to the PR?", True),
        ("input", "要把评审发布到 GitHub 吗？", True),
        ("input", "Is the retry loop meant to be unbounded?", False),
    ],
)
def test_questions_about_posting_never_reach_anyone(
    kind: str, text: str, posting: bool
) -> None:
    if kind == "permission":
        q = AgentQuestion(
            kind=QuestionKind.PERMISSION,
            title="Run a command",
            tool="execute",
            detail=text,
        )
    else:
        q = AgentQuestion(
            kind=QuestionKind.INPUT,
            title="Question",
            inputs=[InputQuestion(id="q", question=text, header="", options=[])],
        )
    assert posting_request(q) is posting


# -- requested reviews ---------------------------------------------------------------------


async def _review(app: Any, login: str, number: int, agent: str | None = None) -> dict:
    async with _as(app, login) as client:
        r = await client.post(
            "/api/reviews",
            json={"prs": [{"repo": REPO, "number": number}], "agent": agent},
        )
        assert r.status_code == 200, r.text
        return r.json()[0]


async def test_a_requested_review_follows_the_repos_skill_and_asks_the_requester(
    demo,
) -> None:
    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    _skill(h, 42, pr.head_sha)
    started = await _review(app, "maria", 42, agent="codex")
    assert started["run"] == "review" and started["agent"] == "codex"
    await h.settle()
    [i] = _reviews(h)
    task, route = h.runner.tasks[i], h.runner.routes[i]
    assert task.prompt.startswith(
        "Use the `code-review` skill (`.agents/skills/code-review/SKILL.md`) to "
        "review PR #42 in acme/widget."
    )
    assert "You review for maria" in task.prompt
    assert "do not ask questions" not in task.prompt
    assert task.requested_by == "maria"
    assert route.primary == "codex" and route.fallback == []


async def test_one_review_per_commit_and_agent(demo) -> None:
    h, app = demo
    await _review(app, "maria", 42, agent="codex")
    await h.settle()
    again = await _review(app, "walt", 42, agent="codex")
    assert again["run"] == "drafted" and again["by"] == "maria"
    other = await _review(app, "walt", 42, agent="claude-code")
    assert other["run"] == "review" and other["agent"] == "claude-code"

    pr = h.forge.prs[(REPO, 43)]
    await h.store.upsert_job(
        Job(
            playbook="review",
            key="review:acme/widget#43:req:x",
            repo=REPO,
            number=43,
            pool="agent",
            status=JobStatus.RUNNING,
            events=[{"sha": pr.head_sha, "payload": {"by": "maria", "agent": "codex"}}],
        )
    )
    joined = await _review(app, "walt", 43, agent="codex")
    assert joined["run"] == "joined" and joined["by"] == "maria"
    assert joined.get("event")


async def test_fresh_review_runs_beside_others_active_or_drafted_review(demo) -> None:
    """With ``fresh=True``, a reviewer starts a separate review even while another
    person is running or already drafted the same agent at this commit, or when the
    PR is already up to date; their own active run on the same agent still joins."""
    h, app = demo
    pr43 = h.forge.prs[(REPO, 43)]
    maria_job = Job(
        playbook="review",
        key="review:acme/widget#43:req:maria-1",
        repo=REPO,
        number=43,
        pool="agent",
        status=JobStatus.RUNNING,
        events=[
            {
                "id": "evt-maria-1",
                "sha": pr43.head_sha,
                "payload": {"by": "maria", "agent": "codex"},
            }
        ],
    )
    await h.store.upsert_job(maria_job)
    # Without fresh, walt joins maria's active codex review.
    async with _as(app, "walt") as walt:
        joined = (
            await walt.post(f"/api/prs/{REPO}/43/review", json={"agent": "codex"})
        ).json()
        assert joined["run"] == "joined" and joined["by"] == "maria"
        assert joined["event"] == "evt-maria-1"

        # With fresh=True, walt starts his own review on the same agent alongside maria's.
        started = (
            await walt.post(
                f"/api/prs/{REPO}/43/review",
                json={"agent": "codex", "fresh": True},
            )
        ).json()
        assert started["run"] == "review" and started.get("fresh") is True
        assert started["agent"] == "codex"
    await h.settle()
    await h.store.save_job(maria_job.model_copy(update={"status": JobStatus.DONE}))
    # Now walt has a pending codex draft on #43; fresh=True lets him re-run instead of returning drafted.
    async with _as(app, "walt") as walt:
        drafted = (
            await walt.post(f"/api/prs/{REPO}/43/review", json={"agent": "codex"})
        ).json()
        assert drafted["run"] == "drafted" and drafted["by"] == "walt"
        rerun = (
            await walt.post(
                f"/api/prs/{REPO}/43/review",
                json={"agent": "codex", "fresh": True},
            )
        ).json()
        assert rerun["run"] == "review" and rerun.get("fresh") is True
    await h.settle()

    # Own active review on the same agent still joins (prevents double-click duplicates),
    # while switching agent starts in parallel.
    pr42 = h.forge.prs[(REPO, 42)]
    await h.store.upsert_job(
        Job(
            playbook="review",
            key="review:acme/widget#42:req:walt-running",
            repo=REPO,
            number=42,
            pool="agent",
            status=JobStatus.RUNNING,
            events=[
                {
                    "id": "evt-walt-running",
                    "sha": pr42.head_sha,
                    "payload": {"by": "walt", "agent": "codex"},
                }
            ],
        )
    )
    async with _as(app, "walt") as walt:
        self_joined = (
            await walt.post(
                f"/api/prs/{REPO}/42/review",
                json={"agent": "codex", "fresh": True},
            )
        ).json()
        assert self_joined["run"] == "joined" and self_joined["by"] == "walt"
        other_agent = (
            await walt.post(f"/api/prs/{REPO}/42/review", json={"agent": "claude-code"})
        ).json()
        assert other_agent["run"] == "review" and other_agent["agent"] == "claude-code"
    await h.settle()

    # On an UP_TO_DATE PR, fresh=True runs a new full review instead of skipping.
    async with _as(app, "walt") as walt:
        [draft] = [
            p
            for p in (await walt.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
            and p["action"]["action"]["number"] == 42
        ]
        posted = await walt.post(f"/api/proposals/{draft['id']}/approve", json={})
        assert posted.status_code == 200
        await h.settle()
    await h.poll()
    before_count = len(_reviews(h))
    async with _as(app, "maria") as maria:
        fresh_up_to_date = (
            await maria.post(
                f"/api/prs/{REPO}/42/review",
                json={"agent": "claude-code", "fresh": True},
            )
        ).json()
        assert fresh_up_to_date["run"] == "review"
        assert fresh_up_to_date.get("full") is True
        assert fresh_up_to_date.get("fresh") is True
    await h.settle()
    assert len(_reviews(h)) == before_count + 1


async def test_a_draft_posted_as_yourself_still_counts_as_the_services_review(
    demo,
) -> None:
    h, app = demo
    await _review(app, "maria", 42)
    await h.settle()
    async with _as(app, "maria") as maria:
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        ]
        assert (await maria.get("/api/me")).json()["can_post_as_me"] is False
        refused = await maria.post(
            f"/api/proposals/{draft['id']}/approve", json={"as_me": True}
        )
        assert refused.status_code == 409
        await h.service.a.user_tokens.set("maria", UserToken(token="t"))
        assert (await maria.get("/api/me")).json()["can_post_as_me"] is True
        ok = await maria.post(
            f"/api/proposals/{draft['id']}/approve", json={"as_me": True}
        )
        assert ok.status_code == 200
        await h.settle()
        [review] = h.forge.prs[(REPO, 42)].reviews
        assert review.author == "maria"
        await h.poll()
        [row] = [r for r in (await maria.get("/api/prs")).json() if r["number"] == 42]
        assert row["review_state"] == "UP_TO_DATE"
    again = await _review(app, "walt", 42)
    assert again["run"] == "skip"


async def test_a_prs_reviewer_gets_a_review_of_their_own_beside_anothers(
    demo,
) -> None:
    """A PR reviewed for maria: walt, one of its reviewers here, still starts a
    review of his own, which he may post as himself though the service's account
    posted maria's at this commit; someone without a role there, or with a review
    of their own, is told it is reviewed."""
    from auto_maintainer.domain.records import PrAssignee

    h, app = demo
    await _review(app, "maria", 42)
    await h.settle()
    async with _as(app, "maria") as maria:
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        ]
        posted = await maria.post(f"/api/proposals/{draft['id']}/approve", json={})
        assert posted.status_code == 200, posted.text
        await h.settle()
    await h.poll()
    assert (await _review(app, "walt", 42))["run"] == "skip", "no role on #42"

    await h.store.add_assignee(
        PrAssignee(repo=REPO, number=42, login="walt", role="reviewer", by="maria")
    )
    async with _as(app, "walt") as walt:
        assert (await walt.get(f"/api/prs/{REPO}/42")).json()["own_review"] is True
    started = await _review(app, "walt", 42)
    assert started["run"] == "review" and started.get("own") is True
    await h.settle()
    reviews = [h.runner.tasks[i] for i in _reviews(h)]
    assert len(reviews) == 2 and reviews[-1].requested_by == "walt"
    async with _as(app, "walt") as walt:
        [mine] = [
            p
            for p in (await walt.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
            and p["requested_by"] == "walt"
        ]
        as_service = await walt.post(f"/api/proposals/{mine['id']}/approve", json={})
        assert as_service.status_code == 200
        await h.settle()
        record = await h.store.get_action(mine["action"]["action"]["id"])
        assert record is not None and record.decision is not None
        assert record.decision.rule == "limit.one_per_sha", (
            "the service's account posted a review of this commit already"
        )
    # The draft comes back to him, to post as himself.
    await h.service.a.user_tokens.set("walt", UserToken(token="w"))
    async with _as(app, "walt") as walt:
        [mine] = [
            p
            for p in (await walt.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
            and p["requested_by"] == "walt"
        ]
        as_him = await walt.post(
            f"/api/proposals/{mine['id']}/approve", json={"as_me": True}
        )
        assert as_him.status_code == 200, as_him.text
        await h.settle()
    assert [r.author for r in h.forge.prs[(REPO, 42)].reviews][-1] == "walt"
    await h.poll()
    assert (await _review(app, "walt", 42))["run"] == "skip", "his own covers him now"


async def _full(app: Any, login: str, number: int, agent: str | None = None) -> dict:
    async with _as(app, login) as client:
        r = await client.post(
            f"/api/prs/{REPO}/{number}/review", json={"agent": agent, "full": True}
        )
        assert r.status_code == 200, r.text
        return r.json()


async def test_a_full_review_runs_though_the_pr_was_reviewed(demo) -> None:
    """A reviewed PR gets a follow-up on what changed, or nothing at the same commit;
    a full review asked for by name reviews the whole PR again, joining only another
    full review."""
    h, app = demo
    await _review(app, "maria", 42)
    await h.settle()
    async with _as(app, "maria") as maria:
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        ]
        posted = await maria.post(f"/api/proposals/{draft['id']}/approve", json={})
        assert posted.status_code == 200, posted.text
        await h.settle()
    await h.poll()
    assert (await _review(app, "maria", 42))["run"] == "skip", "reviewed at this head"

    started = await _full(app, "maria", 42)
    assert started["run"] == "review" and started.get("full") is True
    await h.settle()
    kinds = [t.kind for t in h.runner.tasks]
    assert len(_reviews(h)) == 2 and TaskKind.FOLLOWUP not in kinds
    again = await _full(app, "walt", 42)
    assert again["run"] == "drafted" and again["by"] == "maria"

    pr = h.forge.prs[(REPO, 42)]
    h.forge.put_pr(pr.model_copy(update={"head_sha": "c" * 40}))
    await h.poll()
    plain = await _review(app, "walt", 42)
    assert plain["run"] == "followup"
    full = await _full(app, "walt", 42)
    assert full["run"] == "review", "a follow-up in progress is not the full review"
    await h.settle()
    kinds = [t.kind for t in h.runner.tasks]
    assert len(_reviews(h)) == 3 and kinds.count(TaskKind.FOLLOWUP) == 1


def test_am_review_full_asks_for_a_full_review() -> None:
    from auto_maintainer.domain.events import Event, EventKind, parse_commands
    from auto_maintainer.playbooks.requests import review_request

    def asked(body: str) -> Any:
        return review_request(
            Event(
                kind=EventKind.PR_COMMENT,
                repo=REPO,
                number=42,
                payload={
                    "author": "walt",
                    "commands": [c.model_dump() for c in parse_commands(body)],
                },
            )
        )

    assert asked("/am review full").full is True
    assert asked("/am review").full is False
    assert asked("looks fine") is None


# -- when reviews start on their own -------------------------------------------------------


async def test_only_the_services_owner_sets_when_reviews_start_on_their_own(
    demo,
) -> None:
    """Reviews that start on their own run on the service's agents and test machines:
    only its owner changes when (maria here), and a change to it made any other way,
    approved by a maintainer who is not the owner, waits for the owner."""
    from auto_maintainer.domain.memory import MemoryChangeState
    from auto_maintainer.profiles.gate import OWNER_APPROVAL

    h, app = demo
    body = {"trigger": "scan", "every_hours": 3, "max_prs": 4, "followups": False}
    async with _as(app, "walt") as walt:
        current = (await walt.get(f"/api/repos/{REPO}/review-automation")).json()
        assert current["trigger"] == "manual" and current["can_configure"] is False
        assert "owner" in current["reason"]
        refused = await walt.put(f"/api/repos/{REPO}/review-automation", json=body)
        assert refused.status_code == 403
    async with _as(app, "maria") as maria:
        applied = (
            await maria.put(f"/api/repos/{REPO}/review-automation", json=body)
        ).json()
        assert applied["applied"] is True
        now = (await maria.get(f"/api/repos/{REPO}/review-automation")).json()
    assert now["trigger"] == "scan" and now["every_hours"] == 3
    assert now["max_prs"] == 4 and now["followups"] is False
    profile = await h.service.profiles.active(REPO)
    assert profile is not None and profile.review.scan.schedule == "0 */3 * * *"

    # Another maintainer, not the owner, turns on reviews of every update some
    # other way (the settings editor, chat): it waits for the owner.
    h.forge.set_permission(REPO, "olga", Permission.ADMIN)
    layer = {"review": {"trigger": "events"}}
    _, change = await h.service.profiles.propose_memory_layer(
        REPO, layer, "olga", "review: every update"
    )
    await h.store.save_memory_change(change)
    await h.service.submit_memory_change(change)
    _, state = await h.service.approve_memory_change(change.id, "olga")
    assert state == MemoryChangeState.OPEN, "a maintainer alone does not change it"
    _, state = await h.service.approve_memory_change(change.id, "maria")
    assert state == MemoryChangeState.MERGED
    stored = await h.store.get_memory_change(change.id)
    assert stored is not None and stored.approvals.get(OWNER_APPROVAL) == ["maria"]
    profile = await h.service.profiles.active(REPO)
    assert profile is not None and profile.review.trigger == "events"


# -- fixing what a review found --------------------------------------------------------------


async def test_a_fix_is_drafted_for_the_reviewer_and_opened_as_them(demo) -> None:
    h, app = demo
    await _review(app, "maria", 42)
    await h.settle()

    def fix(task: Any) -> Any:
        if task.mode == "read_only":
            # The second, short task describes the diff the edit left.
            assert "test_one.py" in task.prompt and "Added a test" in task.prompt
            return {
                "title": "test(loader): cover a batch of one",
                "summary": "Adds the missing boundary test.",
                "fixed": [{"id": "F1", "change": "added a test for one item"}],
            }
        assert task.prompt.startswith("Fix PR #42 in acme/widget for maria")
        assert "review skill" not in task.prompt and "SKILL.md" not in task.prompt, (
            "a fix is not a review: it follows no review skill"
        )
        assert task.requested_by == "maria" and task.mode == "workspace_write"
        (Path(task.workdir) / "tests").mkdir(exist_ok=True)
        (Path(task.workdir) / "tests" / "test_one.py").write_text(
            "def test_one(): ...\n"
        )
        # Like a long edit on some CLIs: a plain closing message, no JSON.
        return AgentResult(runtime="scripted", ok=True, text="Added a test for F1.")

    h.runner.on("fix", fix)
    async with _as(app, "maria") as maria:
        started = await maria.post(f"/api/prs/{REPO}/42/fix", json={"agent": "codex"})
        assert started.status_code == 200, started.text
        await h.settle()
        fixes = [i for i, t in enumerate(h.runner.tasks) if t.kind == TaskKind.FIX]
        assert len(fixes) == 2, "the edit, then the description of its diff"
        assert all(h.runner.routes[i].primary == "codex" for i in fixes)
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        payload = draft["action"]["action"]["payload"]
        assert payload["files"] == ["tests/test_one.py"] and payload["findings"] == [
            "F1"
        ]
        assert draft["requested_by"] == "maria"
        refused = await maria.post(f"/api/proposals/{draft['id']}/approve", json={})
        assert refused.status_code == 409
        await h.service.a.user_tokens.set("maria", UserToken(token="t"))
        ok = await maria.post(
            f"/api/proposals/{draft['id']}/approve", json={"as_me": True}
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
    pr = h.forge.prs[(REPO, 42)]
    publisher = h.service.a.publisher
    assert publisher is not None
    [pushed] = [p for p in publisher.published if p["branch"].startswith("am/fix-42-")]
    assert pushed["push_to"] == "maria/widget"
    assert pushed["author"] == ("maria", "maria@users.noreply.github.com")
    assert pushed["base"] == pr.head_sha and "Signed-off-by: maria" in pushed["message"]
    [opened] = h.forge.writes_of("create_pr")
    assert (
        opened["base"] == pr.head_ref and opened["head"] == f"maria:{pushed['branch']}"
    )
    assert (
        opened["author"] == "maria"
        and opened["title"] == "test(loader): cover a batch of one"
    )


async def test_a_fix_can_go_straight_onto_the_prs_branch(demo) -> None:
    h, app = demo
    await _review(app, "maria", 42)
    await h.settle()

    def fix(task: Any) -> Any:
        if task.mode == "read_only":
            return {"title": "test: cover one", "summary": "Adds a test.", "fixed": []}
        (Path(task.workdir) / "test_one.py").write_text("def test_one(): ...\n")
        return AgentResult(runtime="scripted", ok=True, text="Added a test.")

    h.runner.on("fix", fix)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        await maria.post(f"/api/prs/{REPO}/42/fix", json={})
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        payload = {**draft["action"]["action"]["payload"], "target": "branch"}
        ok = await maria.post(
            f"/api/proposals/{draft['id']}/approve",
            json={"as_me": True, "payload": payload},
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
    pr = h.forge.prs[(REPO, 42)]
    publisher = h.service.a.publisher
    assert publisher is not None
    [pushed] = publisher.published
    assert pushed["branch"] == pr.head_ref and pushed["base"] == pr.head_sha
    assert pushed["push_to"] == (pr.head_repo or REPO)
    assert pushed["author"] == ("maria", "maria@users.noreply.github.com")
    assert not h.forge.writes_of("create_pr"), "no PR into the PR"


async def _followup(h: Any, number: int, statuses: list, new: list) -> str:
    """A follow-up of the PR's review, drafted after it, as the store keeps it."""
    pr = h.forge.prs[(REPO, number)]
    record, _ = await h.service.store.add_action(
        ActionRecord(
            action=make_action(
                ActionKind.REVIEW_POST,
                REPO,
                ReviewPostPayload(
                    body="### Follow-up",
                    kind="followup",
                    result={
                        "statuses": statuses,
                        "new_findings": new,
                        "recommendation": "Changes",
                    },
                ),
                number=number,
                head_sha=pr.head_sha,
                discriminator="followup-test",
            ),
            status=ActionStatus.SHADOWED,
        )
    )
    return record.action.id


async def test_a_fix_works_from_the_newest_follow_up(demo) -> None:
    h, app = demo
    await _review(app, "maria", 42)
    await h.settle()
    new = {
        "id": "F8",
        "severity": "major",
        "category": "correctness",
        "title": "Reset drops the seed",
        "body": "reset() ignores the seed it is given.",
        "path": "env.py",
        "line": 119,
    }
    followup = await _followup(
        h,
        42,
        [
            {"id": "F1", "status": "partial", "note": "only the empty case"},
            {"id": "F2", "title": "Old typo", "status": "resolved"},
        ],
        [new],
    )
    prompts: list[str] = []

    def fix(task: Any) -> Any:
        if task.mode == "read_only":
            return {"title": "fix: seed and boundary", "summary": "Fixes.", "fixed": []}
        prompts.append(task.prompt)
        (Path(task.workdir) / "env.py").write_text("seed = 1\n")
        return AgentResult(runtime="scripted", ok=True, text="Fixed.")

    h.runner.on("fix", fix)
    async with _as(app, "maria") as maria:
        started = await maria.post(f"/api/prs/{REPO}/42/fix", json={})
        assert started.json()["review"] == followup, "the newest review, a follow-up"
        await h.settle()
        [prompt] = prompts
        # The earlier finding it marks partly addressed keeps its full text.
        assert "F1 [major] Test does not cover a batch size of one" in prompt
        assert "only the empty case" in prompt
        assert "F8 [major] Reset drops the seed (env.py:119)" in prompt
        assert "Old typo" not in prompt, "a resolved finding is not fixed again"
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        assert draft["action"]["action"]["payload"]["findings"] == ["F1", "F8"]


async def test_a_follow_up_with_everything_resolved_leaves_nothing_to_fix(
    demo,
) -> None:
    h, app = demo
    await _review(app, "maria", 42)
    await h.settle()
    await _followup(h, 42, [{"id": "F1", "status": "resolved"}], [])
    async with _as(app, "maria") as maria:
        await maria.post(f"/api/prs/{REPO}/42/fix", json={})
        await h.settle()
    assert not [t for t in h.runner.tasks if t.kind == TaskKind.FIX]
    jobs = [j for j in await h.service.store.list_jobs(limit=50) if j.playbook == "fix"]
    assert [j.result for j in jobs] == [
        {"skipped": "the review has no findings to fix"}
    ]


async def test_merging_the_base_branch_without_conflicts_is_githubs_update(
    demo,
) -> None:
    h, app = demo
    async with _as(app, "maria") as maria:
        refused = await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})
        assert refused.status_code == 403, "pushed as a person, never the service"
        await h.service.a.user_tokens.set("maria", UserToken(token="t"))
        out = (await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})).json()
        await h.settle()
    assert out["run"] == "update" and out["status"] == "executed"
    [update] = h.forge.writes_of("update_branch")
    assert update["number"] == 42 and update["author"] == "maria"


async def test_merging_the_base_branch_reports_the_forges_refusal(demo) -> None:
    h, app = demo
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    h.forge.fail_next["update_branch"] = RuntimeError("GitHub API error 403: refused")
    async with _as(app, "maria") as maria:
        out = (await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})).json()
    assert out["status"] == "failed", "the outcome of the press, not that it queued"
    assert "refused" in out["error"]


async def test_merging_the_base_falls_back_to_agent_when_unknown_mergeable_conflicts(
    demo,
) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    h.forge.prs[(REPO, 42)] = pr.model_copy(update={"mergeable": Mergeable.UNKNOWN})
    h.forge.fail_next["update_branch"] = RuntimeError(
        f"GitHub API error 422: PUT /repos/{REPO}/pulls/42/update-branch: "
        "merge conflict between base and head"
    )
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "src/loader.py": "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> main\n"
    }

    def resolve(task: Any) -> Any:
        (Path(task.workdir) / "src" / "loader.py").write_text("mine and theirs\n")
        return AgentResult(runtime="scripted", ok=True, text="Kept both changes.")

    h.runner.on("fix", resolve)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        out = (await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})).json()
        assert out["run"] == "resolve"
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
    assert draft["action"]["action"]["payload"]["resolved"] == {
        "src/loader.py": "mine and theirs\n"
    }


async def test_merging_the_base_does_not_fall_back_on_non_conflict_422(demo) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    h.forge.prs[(REPO, 42)] = pr.model_copy(update={"mergeable": Mergeable.UNKNOWN})
    h.forge.fail_next["update_branch"] = RuntimeError(
        f"GitHub API error 422: PUT /repos/{REPO}/pulls/42/update-branch: "
        "expected head sha didn't match current head ref."
    )
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        out = (await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})).json()
        await h.settle()
    assert out["run"] == "update" and out["status"] == "failed"
    assert "expected head sha" in out["error"]
    assert not [
        j
        for j in await h.service.store.list_jobs(limit=20)
        if j.playbook == "merge_base"
    ]


async def test_an_agent_resolves_conflicts_and_the_merge_is_pushed_as_the_approver(
    demo,
) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    h.forge.prs[(REPO, 42)] = pr.model_copy(update={"mergeable": Mergeable.CONFLICTING})
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "src/loader.py": "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> main\n"
    }

    def resolve(task: Any) -> Any:
        assert "resolving merge conflicts for maria" in task.prompt
        assert task.use_uv_cache is False
        assert (
            "src/loader.py" in task.prompt
            and "Do not run the PR's tests" in task.prompt
            and "Change nothing outside the conflicted files" in task.prompt
        )
        (Path(task.workdir) / "src" / "loader.py").write_text("mine and theirs\n")
        other = Path(task.workdir) / "tests" / "other.py"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("unrelated edit\n")
        return AgentResult(runtime="scripted", ok=True, text="Kept both changes.")

    h.runner.on("fix", resolve)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        out = (await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})).json()
        assert out["run"] == "resolve"
        await h.settle()
        assert h.sandbox.runs == [], "watched-repo merge_base runs no checks"
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        payload = draft["action"]["action"]["payload"]
        assert payload["merge_ref"] == "main" and payload["target"] == "branch"
        assert payload["resolved"] == {"src/loader.py": "mine and theirs\n"}
        assert "tests/other.py" not in payload["patch"]
        ok = await maria.post(
            f"/api/proposals/{draft['id']}/approve", json={"as_me": True}
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
    publisher = h.service.a.publisher
    assert publisher is not None
    [pushed] = publisher.published
    assert pushed["merge_sha"] == "d" * 40 and pushed["branch"] == pr.head_ref
    assert pushed["resolved"] == {"src/loader.py": "mine and theirs\n"}
    assert pushed["author"][0] == "maria"


async def test_a_merge_agent_deleting_a_conflicted_file_records_deleted_and_publishes(
    demo,
) -> None:
    """When the agent resolves a conflict by removing a file (e.g. ``git rm``),
    post-processing skips reading the deleted path, records it in ``deleted`` and
    ``files``, and passes ``deleted`` to the publisher on approval."""
    from auto_maintainer.domain.snapshot import Mergeable

    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    h.forge.prs[(REPO, 42)] = pr.model_copy(update={"mergeable": Mergeable.CONFLICTING})
    removed = "docs/source-en/rst_source/extending/session_server_runner.rst"
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "src/loader.py": "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> main\n",
        removed: "<<<<<<< HEAD\nold doc\n=======\n>>>>>>> main\n",
    }

    def resolve(task: Any) -> Any:
        (Path(task.workdir) / "src" / "loader.py").write_text("mine and theirs\n")
        (Path(task.workdir) / removed).unlink()
        return AgentResult(
            runtime="scripted",
            ok=True,
            text=f"Resolved src/loader.py and removed {removed}.",
        )

    h.runner.on("fix", resolve)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        out = (await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})).json()
        assert out["run"] == "resolve"
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        payload = draft["action"]["action"]["payload"]
        assert payload["resolved"] == {"src/loader.py": "mine and theirs\n"}
        assert payload["deleted"] == [removed]
        assert payload["files"] == [removed, "src/loader.py"]
        ok = await maria.post(
            f"/api/proposals/{draft['id']}/approve", json={"as_me": True}
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
    publisher = h.service.a.publisher
    assert publisher is not None
    [pushed] = publisher.published
    assert pushed["merge_sha"] == "d" * 40 and pushed["branch"] == pr.head_ref
    assert pushed["resolved"] == {"src/loader.py": "mine and theirs\n"}
    assert pushed["deleted"] == [removed]


async def test_watched_repo_merge_base_still_blocks_steering_file_conflicts(
    demo,
) -> None:
    """Conflicts in agent instruction files remain blocked on watched repositories."""
    from auto_maintainer.domain.snapshot import Mergeable

    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    h.forge.prs[(REPO, 42)] = pr.model_copy(update={"mergeable": Mergeable.CONFLICTING})
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "AGENTS.md": "<<<<<<< HEAD\nour rule\n=======\nmain's rule\n>>>>>>> main\n"
    }
    h.service.a.workspace.merge_steering = ["AGENTS.md"]  # type: ignore[attr-defined]
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        out = (await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})).json()
        assert out["run"] == "resolve"
        await h.settle()
        proposals = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
    assert h.service.a.workspace.merge_allow_steering == [False]  # type: ignore[attr-defined]
    assert proposals == []
    assert not [t for t in h.runner.tasks if str(t.kind) == "fix"]
    [job] = [
        j
        for j in await h.service.store.list_jobs(limit=20)
        if j.playbook == "merge_base"
    ]
    assert job.status == "failed"
    assert "files that steer coding agents" in (job.error or "")
    assert job.result == {"steering": ["AGENTS.md"]}


async def test_talking_with_the_merge_agent_changes_only_its_resolution(demo) -> None:
    """The conversation about a merge of the base changes the conflicted files'
    resolution on the pending draft; the draft stays a merge, and a file outside
    the conflicts stays out of it."""
    from auto_maintainer.domain.snapshot import Mergeable

    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    h.forge.prs[(REPO, 42)] = pr.model_copy(update={"mergeable": Mergeable.CONFLICTING})
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "src/loader.py": "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> main\n"
    }
    talks: list[Any] = []

    def resolve(task: Any) -> Any:
        loader = Path(task.workdir) / "src" / "loader.py"
        if task.activity == "fix_talk":
            talks.append(task)
            loader.write_text("theirs only\n")
            (Path(task.workdir) / "OTHER.md").write_text("not the merge's\n")
            return AgentResult(runtime="scripted", ok=True, text="Kept main's side.")
        loader.write_text("mine and theirs\n")
        return AgentResult(runtime="scripted", ok=True, text="Kept both changes.")

    h.runner.on("fix", resolve)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        job = draft["action"]["action"]["provenance"]["job_id"]
        state = (await maria.get(f"/api/jobs/{job}/talk")).json()
        assert state["draft"] == draft["action_id"] and state["draft_pending"]
        said = await maria.post(
            f"/api/jobs/{job}/talk", json={"text": "Keep only main's side."}
        )
        assert said.status_code == 200, said.text
    [turn] = talks
    assert "resolving the conflicts" in turn.prompt and "merge commit" in turn.prompt
    assert said.json()["proposals"] == [draft["action_id"]]
    assert "OTHER.md" in said.json()["text"], "it says what the merge leaves out"
    record = await h.store.get_action(draft["action_id"])
    assert record is not None
    payload = record.action.payload
    assert payload["resolved"] == {"src/loader.py": "theirs only\n"}
    assert payload["merge_sha"] == "d" * 40 and payload["merge_ref"] == "main"
    assert payload["title"] == "Merge main into #42", "the schedule reads the title"
    assert "OTHER.md" not in payload["patch"]


async def test_talking_with_the_merge_agent_can_delete_a_conflicted_file(demo) -> None:
    """A follow-up turn on a merge draft may delete a conflicted file instead of
    leaving text on disk, updating ``deleted`` and ``resolved`` on the pending draft."""
    from auto_maintainer.domain.snapshot import Mergeable

    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    h.forge.prs[(REPO, 42)] = pr.model_copy(update={"mergeable": Mergeable.CONFLICTING})
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "docs/obsolete.rst": "<<<<<<< HEAD\nold doc\n=======\n>>>>>>> main\n",
        "src/loader.py": "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> main\n",
    }

    def resolve(task: Any) -> Any:
        workdir = Path(task.workdir)
        if task.activity == "fix_talk":
            (workdir / "docs" / "obsolete.rst").unlink()
            return AgentResult(
                runtime="scripted", ok=True, text="Removed obsolete doc."
            )
        (workdir / "docs" / "obsolete.rst").write_text("old doc\n")
        (workdir / "src" / "loader.py").write_text("mine and theirs\n")
        return AgentResult(runtime="scripted", ok=True, text="Kept both files.")

    h.runner.on("fix", resolve)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        job = draft["action"]["action"]["provenance"]["job_id"]
        said = await maria.post(
            f"/api/jobs/{job}/talk", json={"text": "Delete docs/obsolete.rst."}
        )
        assert said.status_code == 200, said.text
    assert said.json()["proposals"] == [draft["action_id"]]
    record = await h.store.get_action(draft["action_id"])
    assert record is not None
    payload = record.action.payload
    assert payload["resolved"] == {"src/loader.py": "mine and theirs\n"}
    assert payload["deleted"] == ["docs/obsolete.rst"]
    assert payload["files"] == ["docs/obsolete.rst", "src/loader.py"]


async def test_a_merge_goes_as_a_pr_into_the_pr_when_its_fork_refuses_pushes(
    demo,
) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h, app = demo
    pr = h.forge.prs[(REPO, 42)].model_copy(
        update={
            "mergeable": Mergeable.CONFLICTING,
            "head_repo": "alice/widget",
            "maintainer_can_modify": False,
        }
    )
    h.forge.put_pr(pr)
    await h.store.save_snapshot(pr)
    h.service.a.workspace.merge_conflicts = {  # type: ignore[attr-defined]
        "src/loader.py": "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> main\n"
    }

    def resolve(task: Any) -> Any:
        (Path(task.workdir) / "src" / "loader.py").write_text("mine and theirs\n")
        return AgentResult(runtime="scripted", ok=True, text="Kept both changes.")

    h.runner.on("fix", resolve)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        await maria.post(f"/api/prs/{REPO}/42/merge-base", json={})
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        assert draft["can_push"] is False, "the fork does not let maintainers push"
        payload = {**draft["action"]["action"]["payload"], "target": "pr"}
        ok = await maria.post(
            f"/api/proposals/{draft['id']}/approve",
            json={"as_me": True, "payload": payload},
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
    publisher = h.service.a.publisher
    assert publisher is not None
    [pushed] = publisher.published
    assert pushed["push_to"] == "maria/widget"
    assert pushed["branch"].startswith("am/merge-42-")
    assert pushed["merge_sha"] == "d" * 40
    assert pushed["resolved"] == {"src/loader.py": "mine and theirs\n"}
    [opened] = h.forge.writes_of("create_pr")
    assert opened["repo"] == "alice/widget" and opened["base"] == pr.head_ref
    assert opened["head"] == f"maria:{pushed['branch']}"


# -- labels the review suggests ----------------------------------------------------------


def _reviews(h: Any) -> list[int]:
    """Where the review agents' tasks are in the runner's list, apart from the
    revisions of their drafts a reproduction asks for."""
    return [
        i
        for i, t in enumerate(h.runner.tasks)
        if t.kind == TaskKind.REVIEW and "That reproduction has ended" not in t.prompt
    ]


def _review_with_labels(labels: list[str]):
    from auto_maintainer.testing.demo import _answer

    def answer(task: Any) -> dict:
        return {
            **_answer(task.model_copy(update={"kind": TaskKind.REVIEW})),
            "labels": labels,
        }

    return answer


async def test_a_review_suggests_only_the_repositorys_own_labels(demo) -> None:
    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    h.runner.on("review", lambda t: report())
    h.runner.on(
        "form",
        _review_with_labels(
            [
                "enhancement",
                "needs review",  # a role label the service manages
                "no-such-label",
                *pr.labels,  # already on the PR
                "documentation",
                "enhancement",
                "reproduced",
            ]
        ),
    )
    await _review(app, "maria", 42)
    await h.settle()
    [task] = [t for t in h.runner.tasks if t.kind == TaskKind.FORM]
    offered = task.prompt.split("source='repository.labels'")[1]
    offered = offered.split("</untrusted-data>")[0]
    assert "documentation" in offered and "enhancement" in offered
    assert "needs review" not in offered and "run-ci" not in offered
    async with _as(app, "maria") as maria:
        drafts = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "label.apply"
            and p["action"]["action"]["payload"]["labels"]
        ]
    [labels] = drafts
    assert labels["requested_by"] == "maria"
    assert labels["action"]["action"]["payload"]["labels"] == [
        "enhancement",
        "documentation",
        "reproduced",
    ]
    async with _as(app, "maria") as maria:
        ok = await maria.post(f"/api/proposals/{labels['id']}/approve", json={})
        assert ok.status_code == 200, ok.text
    await h.settle()
    # the PR page shows the new labels at once, not after the next poll
    snapshot = await h.store.get_snapshot(REPO, 42)
    assert snapshot is not None
    assert {"enhancement", "documentation", "reproduced"} <= set(snapshot.labels)


async def test_a_repository_can_turn_label_suggestions_off(demo) -> None:
    from auto_maintainer.domain.memory import profile_path
    from auto_maintainer.profiles.layers import dump_yaml, parse_yaml

    h, app = demo
    layer = parse_yaml(h.memory.files[profile_path(REPO)], "settings")
    layer["review"] = {**(layer.get("review") or {}), "suggest_labels": False}
    h.memory.files[profile_path(REPO)] = dump_yaml(layer)
    await h.approve_directly(REPO, "maria")
    h.runner.on("review", lambda t: report())
    h.runner.on("form", _review_with_labels(["enhancement"]))
    await _review(app, "maria", 42)
    await h.settle()
    [task] = [t for t in h.runner.tasks if t.kind == TaskKind.FORM]
    assert "`labels`" not in task.prompt
    async with _as(app, "maria") as maria:
        assert not [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "label.apply"
            and p["action"]["action"]["payload"]["labels"]
        ]


async def test_ready_review_does_not_propose_ci_gate_by_default_while_run_ci_still_works(
    demo,
) -> None:
    h, app = demo
    h.runner.on("review", lambda t: report())
    h.runner.on("form", _review_with_labels([]))
    await _review(app, "maria", 43)
    await h.settle()
    async with _as(app, "maria") as maria:
        proposals = (await maria.get("/api/proposals")).json()
        assert not [
            p for p in proposals if p["action"]["action"]["kind"] == "label.ci_gate"
        ]
        # Run CI still uses labels.roles.ci_gate even though reviews do not suggest it.
        out = await maria.post(f"/api/prs/{REPO}/43/ci")
        assert out.status_code == 200, out.text
    await h.settle()
    assert "run-ci" in h.forge.prs[(REPO, 43)].labels


async def test_review_suggest_ci_gate_opt_in_skips_present_and_rejected(demo) -> None:
    from auto_maintainer.domain.memory import profile_path
    from auto_maintainer.profiles.layers import dump_yaml, parse_yaml

    h, app = demo
    layer = parse_yaml(h.memory.files[profile_path(REPO)], "settings")
    layer["review"] = {**(layer.get("review") or {}), "suggest_ci_gate": True}
    h.memory.files[profile_path(REPO)] = dump_yaml(layer)
    await h.approve_directly(REPO, "maria")
    h.runner.on("review", lambda t: report())
    h.runner.on("form", _review_with_labels([]))
    h.runner.on("learn", lambda t: {"disposition": "PR_SPECIFIC", "why": "w"})

    # PR #42 already has run-ci -> no label.ci_gate proposal.
    pr42 = h.forge.prs[(REPO, 42)]
    h.forge.put_pr(pr42.model_copy(update={"labels": [*pr42.labels, "run-ci"]}))
    await _review(app, "maria", 42)
    await h.settle()
    async with _as(app, "maria") as maria:
        assert not [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "label.ci_gate"
            and p["action"]["action"]["number"] == 42
        ]

    # PR #43 lacks run-ci -> proposed when suggest_ci_gate is enabled.
    await _review(app, "maria", 43)
    await h.settle()
    async with _as(app, "maria") as maria:
        gate_props = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "label.ci_gate"
            and p["action"]["action"]["number"] == 43
        ]
        assert len(gate_props) == 1
        rejected = await maria.post(
            f"/api/proposals/{gate_props[0]['id']}/reject",
            json={"reason": "do not trigger CI from review"},
        )
        assert rejected.status_code == 200, rejected.text
    await h.settle()

    # After rejection on #43, another full review does not propose label.ci_gate again.
    async with _as(app, "maria") as maria:
        again = await maria.post(f"/api/prs/{REPO}/43/review", json={"full": True})
        assert again.status_code == 200, again.text
    await h.settle()
    async with _as(app, "maria") as maria:
        assert not [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "label.ci_gate"
            and p["action"]["action"]["number"] == 43
        ]


# -- the repository's own review format ----------------------------------------------


QUESTIONS = [
    "1. What settings did you use to reproduce this PR?",
    "2. What were the reproduction results?",
    "9. What is your recommendation?",
]


def _skill_review(task: Any) -> dict:
    return {
        "summary": "Guards against empty batches.",
        "findings": [
            {
                "id": "F1",
                "severity": "major",
                "category": "correctness",
                "title": "Off-by-one in the batch loop",
                "body": "The loop skips the last batch.",
                "path": "src/loader.py",
                "line": 1,
            }
        ],
        "sections": {
            QUESTIONS[0]: "- No run was made; it needs one GPU.",
            QUESTIONS[1]: "- Not reproduced.",
            QUESTIONS[2]: "Changes requested\n- Fix F1 (`src/loader.py:1`).",
        },
        "recommendation": "Changes requested",
    }


async def test_a_review_posts_in_the_format_of_the_repositorys_skill(demo) -> None:
    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    _skill(h, 42, pr.head_sha)
    h.runner.on("review", lambda t: report())
    h.runner.on("form", _skill_review)
    await _review(app, "maria", 42)
    await h.settle()
    [task] = [h.runner.tasks[i] for i in _reviews(h)]
    [form] = [t for t in h.runner.tasks if t.kind == TaskKind.FORM]
    assert "keyed by its heading word for word" in form.prompt
    assert form.resume_session == "session-1", "the agent that wrote it fills it in"
    assert "sections" not in task.prompt, "the review is the skill's alone"
    assert "Test machine gpu-01 is yours while you work" in task.prompt
    assert task.lab_session, "the reviewing agent tests the PR in its own session"
    async with _as(app, "maria") as maria:
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        ]
    payload = draft["action"]["action"]["payload"]
    headings = [
        line[4:] for line in payload["body"].splitlines() if line.startswith("### ")
    ]
    assert headings == [*QUESTIONS, "Findings"], (
        "the skill's sections, in its order, word for word, then the findings by id"
    )
    assert "### Summary" not in payload["body"]
    [comment] = payload["comments"]
    assert comment["path"] == "src/loader.py"
    assert comment["body"] == "The loop skips the last batch.", "posted as written"


async def test_a_review_reports_the_reproduction_on_record(demo) -> None:
    from auto_maintainer.domain.actions import (
        ActionKind,
        ActionStatus,
        LabReproducePayload,
        make_action,
    )
    from auto_maintainer.domain.records import ActionRecord

    h, app = demo
    pr = h.forge.prs[(REPO, 42)]
    _skill(h, 42, pr.head_sha)
    action = make_action(
        ActionKind.LAB_REPRODUCE,
        REPO,
        LabReproducePayload(
            lab="gpu-01",
            summary="Run the loader on an empty batch.",
            script="python -m loader --empty",
            expect="head passes, base crashes",
        ),
        number=42,
        head_sha=pr.head_sha,
        discriminator="req:x",
    )
    await h.store.add_action(
        ActionRecord(
            action=action,
            status=ActionStatus.EXECUTED,
            approver="maria",
            external_ref={
                "runs": {
                    "base": {"exit_code": 1, "tail": "Traceback"},
                    "head": {"exit_code": 0, "tail": "ok"},
                }
            },
        )
    )
    await h.store.upsert_job(
        Job(
            playbook="reproduce",
            key="reproduce:acme/widget#42:req:x",
            repo=REPO,
            number=42,
            pool="agent",
            status=JobStatus.DONE,
            result={"conclusion": "reproduced", "notes": "fails before, passes after"},
        )
    )
    h.runner.on("review", _skill_review)
    await _review(app, "maria", 42)
    await h.settle()
    [task] = [h.runner.tasks[i] for i in _reviews(h)]
    record = task.prompt.split("is on record")[1]
    assert "gpu-01" in record and '"conclusion": "reproduced"' in record
    assert "Traceback" not in record, "run output stays with the job"


async def test_a_change_asked_in_own_words_gets_the_outside_services_logs(
    demo,
) -> None:
    """A person asking to fix a failed docs build means a log the agent's tools do
    not reach: the service reads the outside service's build and hands it over."""
    h, app = demo
    url = "https://app.readthedocs.org/projects/widget/builds/9/"
    pr = h.forge.prs[(REPO, 42)]
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    *pr.checks,
                    CheckRun(
                        id=9,
                        name="docs/readthedocs.org:widget",
                        status=CheckStatus.COMPLETED,
                        conclusion=CheckConclusion.FAILURE,
                        details_url=url,
                    ),
                ]
            }
        )
    )
    h.forge.status_logs[url] = "refs/pull/42/head is still at an older commit"
    asked: list[Any] = []

    def change(task: Any) -> Any:
        asked.append(task)
        return AgentResult(runtime="scripted", ok=True, text="Nothing to change.")

    h.runner.on("fix", change)
    async with _as(app, "maria") as maria:
        started = await maria.post(
            f"/api/prs/{REPO}/42/fix", json={"request": "Fix the docs build."}
        )
        assert started.status_code == 200, started.text
        await h.settle()
    assert "refs/pull/42/head is still at an older commit" in asked[0].prompt


async def test_a_change_in_the_persons_own_words_needs_no_review(demo) -> None:
    """A PR the service never reviewed is changed as the person describes, on the
    PR page or in a conversation, which is told when the diff is ready; the diff
    waits for them to push it as themselves."""
    h, app = demo
    asked: list[Any] = []

    def change(task: Any) -> Any:
        if task.mode == "read_only":
            return {"title": "docs: explain batching", "summary": "Explains it."}
        asked.append(task)
        (Path(task.workdir) / "BATCHING.md").write_text("Batches of one are fine.\n")
        return AgentResult(runtime="scripted", ok=True, text="Wrote BATCHING.md.")

    h.runner.on("fix", change)
    async with _as(app, "maria") as maria:
        none = await maria.post(f"/api/prs/{REPO}/42/fix", json={})
        assert none.status_code == 409, "no review, and nothing asked"
        started = await maria.post(
            f"/api/prs/{REPO}/42/fix",
            json={"request": "Document how batches of one behave."},
        )
        assert started.status_code == 200, started.text
        await h.settle()
        [task] = asked
        assert "do what maria asks below" in task.prompt
        assert "Document how batches of one behave." in task.prompt
        assert "Review findings" not in task.prompt
        assert task.requested_by == "maria" and task.mode == "workspace_write"
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        payload = draft["action"]["action"]["payload"]
        assert payload["files"] == ["BATCHING.md"] and payload["findings"] == []
        assert draft["requested_by"] == "maria"

        def chat(task: Any) -> dict[str, Any]:
            return {
                "reply": "An agent is making that change.",
                "proposals": [
                    {
                        "kind": "change",
                        "repo": REPO,
                        "number": 42,
                        "request": "Mention batches of one in the README.",
                    }
                ],
            }

        h.runner.on("chat", chat)
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = await maria.post(
            f"/api/chat/threads/{thread['id']}/messages",
            json={"text": "Mention batches of one in the README of #42."},
        )
        assert sent.status_code == 200, sent.text
        await app.state.live_turns.wait(sent.json()["run"], timeout=5)
        answer = (await maria.get(f"/api/chat/threads/{thread['id']}/messages")).json()[
            -1
        ]
        assert answer["jobs"], "the change starts at once"
        await h.settle()
        assert "Mention batches of one in the README." in asked[-1].prompt
        said = [
            m["text"]
            for m in (
                await maria.get(f"/api/chat/threads/{thread['id']}/messages")
            ).json()
            if m["role"] == "assistant"
        ]
        assert any("The changes to #42 are ready" in m for m in said)


async def test_a_person_talks_with_the_agent_that_changed_their_pr(demo) -> None:
    """A fix's agent answers in its job's conversation: a change replaces the
    pending draft's diff and its description, as the person's edit; once the draft
    is decided, a change is a new draft for them to push. Others who do not
    maintain the repository only read along."""
    h, app = demo
    turns: list[Any] = []

    def change(task: Any) -> Any:
        if task.mode == "read_only":
            n = len(turns)
            return {"title": f"docs: batching, take {n}", "summary": f"Take {n}."}
        workdir = Path(task.workdir)
        if task.activity == "fix_talk":
            turns.append(task)
            if "Why" in task.prompt.split("The newest message")[1]:
                return AgentResult(
                    runtime="scripted", ok=True, text="Because batches are lazy."
                )
            (workdir / f"NOTE{len(turns)}.md").write_text(f"note {len(turns)}\n")
            return AgentResult(runtime="scripted", ok=True, text="Added a note.")
        (workdir / "BATCHING.md").write_text("Batches of one are fine.\n")
        return AgentResult(runtime="scripted", ok=True, text="Wrote BATCHING.md.")

    h.runner.on("fix", change)
    async with _as(app, "maria") as maria:
        started = await maria.post(
            f"/api/prs/{REPO}/42/fix",
            json={"request": "Document how batches of one behave."},
        )
        assert started.status_code == 200, started.text
        await h.settle()

        async def drafts() -> list[dict[str, Any]]:
            return [
                p
                for p in (await maria.get("/api/proposals")).json()
                if p["action"]["action"]["kind"] == "pr.fix"
            ]

        [draft] = await drafts()
        job = draft["action"]["action"]["provenance"]["job_id"]
        state = (await maria.get(f"/api/jobs/{job}/talk")).json()
        assert state["subject"] == "fix" and state["draft_pending"] and state["open"]

        why = await maria.post(f"/api/jobs/{job}/talk", json={"text": "Why lazy?"})
        assert why.status_code == 200, why.text
        assert why.json()["text"] == "Because batches are lazy."
        assert why.json()["proposals"] == [], "nothing changed"
        assert "Document how batches of one behave." in turns[0].prompt
        assert "BATCHING.md" in turns[0].prompt, "the change as it stands"
        assert turns[0].mode == "workspace_write"
        assert turns[0].requested_by == "maria"

        more = await maria.post(
            f"/api/jobs/{job}/talk", json={"text": "Also add a note."}
        )
        assert more.status_code == 200, more.text
        [revised] = await drafts()
        assert more.json()["proposals"] == [revised["action_id"]]
        payload = revised["action"]["action"]["payload"]
        assert payload["files"] == ["BATCHING.md", "NOTE2.md"]
        assert payload["title"] == "docs: batching, take 2"
        assert "Take 2." in payload["body"]
        assert revised["edited"], "saved as maria's edit"

    async with _as(app, "walt") as walt:
        denied = await walt.post(f"/api/jobs/{job}/talk", json={"text": "Hi"})
        assert denied.status_code == 403

    async with _as(app, "maria") as maria:
        rejected = await maria.post(
            f"/api/proposals/{revised['id']}/reject", json={"reason": "not yet"}
        )
        assert rejected.status_code == 200, rejected.text
        again = await maria.post(
            f"/api/jobs/{job}/talk", json={"text": "Add one more note."}
        )
        assert again.status_code == 200, again.text
        [new] = await drafts()
        assert new["id"] != revised["id"] and again.json()["proposals"] == [
            new["action_id"]
        ]
        payload = new["action"]["action"]["payload"]
        assert payload["files"] == ["BATCHING.md", "NOTE2.md", "NOTE3.md"]
        assert new["requested_by"] == "maria"
        assert "already decided" in again.json()["text"]
        state = (await maria.get(f"/api/jobs/{job}/talk")).json()
        assert state["draft"] == new["action_id"] and state["draft_pending"]


async def _fix_with_pr_text(h: Any, app: Any, pr_text: dict[str, str]) -> Any:
    """A change asked in the person's own words whose description also gives the PR
    a new title or description; the draft, once it waits for maria."""

    def change(task: Any) -> Any:
        if task.mode == "read_only":
            assert "Rename the PR" in task.prompt
            assert h.forge.prs[(REPO, 42)].title in task.prompt, "the title it has"
            return {"title": "docs: explain batching", "summary": "Explains it."} | (
                pr_text
            )
        assert "give the new ones in your final message" in task.prompt
        (Path(task.workdir) / "BATCHING.md").write_text("Batches of one are fine.\n")
        return AgentResult(runtime="scripted", ok=True, text="Wrote BATCHING.md.")

    h.runner.on("fix", change)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        started = await maria.post(
            f"/api/prs/{REPO}/42/fix",
            json={"request": "Document batches of one. Rename the PR to match."},
        )
        assert started.status_code == 200, started.text
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
    return draft


@pytest.mark.parametrize("target", ["pr", "branch"])
async def test_a_change_gives_the_pr_itself_a_new_title_and_description(
    demo, target: str
) -> None:
    """The new title and description go onto the PR that was changed, as the
    approver, whether the change is a PR into it or a commit on its branch."""
    h, app = demo
    old_body = h.forge.prs[(REPO, 42)].body
    draft = await _fix_with_pr_text(
        h, app, {"pr_title": "feat(loader): batches of one", "pr_body": "Handles one."}
    )
    payload = draft["action"]["action"]["payload"]
    assert payload["pr_title"] == "feat(loader): batches of one"
    assert payload["pr_body"] == "Handles one."
    async with _as(app, "maria") as maria:
        ok = await maria.post(
            f"/api/proposals/{draft['id']}/approve",
            json={"as_me": True, "payload": {**payload, "target": target}},
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
    publisher = h.service.a.publisher
    assert publisher is not None and len(publisher.published) == 1
    assert len(h.forge.writes_of("create_pr")) == (target == "pr")
    [edited] = h.forge.writes_of("update_pr")
    assert edited["number"] == 42 and edited["author"] == "maria"
    assert edited["title"] == "feat(loader): batches of one"
    assert edited["body"] == "Handles one." != old_body
    record = await h.store.get_action(draft["action_id"])
    assert record is not None and record.status == "executed"


async def test_a_new_pr_description_that_the_leak_guard_blocks_pushes_nothing(
    demo,
) -> None:
    h, app = demo
    draft = await _fix_with_pr_text(h, app, {"pr_body": "Handles one. @carol"})
    async with _as(app, "maria") as maria:
        ok = await maria.post(
            f"/api/proposals/{draft['id']}/approve", json={"as_me": True}
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
    publisher = h.service.a.publisher
    assert publisher is not None and publisher.published == []
    assert not h.forge.writes_of("update_pr")
    record = await h.store.get_action(draft["action_id"])
    assert record is not None and record.status != "executed"
    assert "carol" in str(record.error)


async def test_a_refused_pr_edit_after_the_push_does_not_push_again(demo) -> None:
    h, app = demo
    draft = await _fix_with_pr_text(h, app, {"pr_title": "feat: batches of one"})
    h.forge.fail_next["update_pr"] = RuntimeError("403 Forbidden")
    async with _as(app, "maria") as maria:
        await maria.post(f"/api/proposals/{draft['id']}/approve", json={"as_me": True})
        await h.settle()
    publisher = h.service.a.publisher
    assert publisher is not None and len(publisher.published) == 1
    record = await h.store.get_action(draft["action_id"])
    assert record is not None and record.status == "executed"
    assert "403" in str(record.external_ref.get("edit_error"))


async def test_talking_about_a_change_carries_or_drops_the_prs_new_title(
    demo,
) -> None:
    """A turn that changes the diff describes it again, told of the title the
    draft gives the PR: the new description decides whether it stays."""
    h, app = demo
    described: list[str] = []
    keep = {"pr_title": "feat(loader): batches of one"}

    def change(task: Any) -> Any:
        if task.mode == "read_only":
            described.append(task.prompt)
            return {"title": "docs: explain batching", "summary": "Explains it."} | keep
        if task.activity == "fix_talk":
            (Path(task.workdir) / f"NOTE{len(described)}.md").write_text("note\n")
            return AgentResult(runtime="scripted", ok=True, text="Added a note.")
        (Path(task.workdir) / "BATCHING.md").write_text("Batches of one are fine.\n")
        return AgentResult(runtime="scripted", ok=True, text="Wrote BATCHING.md.")

    h.runner.on("fix", change)
    async with _as(app, "maria") as maria:
        await maria.post(
            f"/api/prs/{REPO}/42/fix",
            json={"request": "Document batches of one. Rename the PR to match."},
        )
        await h.settle()

        async def payload() -> dict[str, Any]:
            [draft] = [
                p
                for p in (await maria.get("/api/proposals")).json()
                if p["action"]["action"]["kind"] == "pr.fix"
            ]
            return draft["action"]["action"]

        job = (await payload())["provenance"]["job_id"]
        assert (await payload())["payload"]["pr_title"] == keep["pr_title"]
        await maria.post(f"/api/jobs/{job}/talk", json={"text": "Add a note."})
        assert "feat(loader): batches of one" in described[-1]
        assert (await payload())["payload"]["pr_title"] == keep["pr_title"]
        keep = {}
        await maria.post(
            f"/api/jobs/{job}/talk",
            json={"text": "Another note, and keep the PR's title after all."},
        )
        assert (await payload())["payload"]["pr_title"] is None


def _asks_pr_text(task: Any) -> bool:
    """The short task that reads whether a PR title or description was asked for."""
    props = (task.output_schema or {}).get("properties", {})
    return "pr_title" in props and "summary" not in props


async def test_a_request_for_only_the_prs_title_drafts_an_edit_of_the_pr(
    demo,
) -> None:
    """Asked only for the PR's own title and description, the agent changes no file;
    the draft is an edit of the PR, set only as whoever approves it."""
    h, app = demo

    def change(task: Any) -> Any:
        if _asks_pr_text(task):
            assert "Only rename the PR" in task.prompt
            assert task.budget == "quick" and task.mode == "read_only"
            return {
                "pr_title": "feat(loader): batches of one",
                "pr_body": "Handles one.",
            }
        assert "when that is all they want, change no file." in task.prompt
        return AgentResult(
            runtime="scripted", ok=True, text="Title: feat(loader): batches of one"
        )

    h.runner.on("fix", change)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        started = await maria.post(
            f"/api/prs/{REPO}/42/fix",
            json={"request": "Only rename the PR to say it handles batches of one."},
        )
        assert started.status_code == 200, started.text
        await h.settle()
        drafts = (await maria.get("/api/proposals")).json()
        assert not [p for p in drafts if p["action"]["action"]["kind"] == "pr.fix"]
        [edit] = [p for p in drafts if p["action"]["action"]["kind"] == "pr.edit"]
        assert edit["requested_by"] == "maria"
        assert edit["action"]["action"]["provenance"]["job_id"], "talked about there"
        assert edit["action"]["action"]["payload"] == {
            "title": "feat(loader): batches of one",
            "body": "Handles one.",
        }
        ok = await maria.post(
            f"/api/proposals/{edit['id']}/approve", json={"as_me": True}
        )
        assert ok.status_code == 200, ok.text
        await h.settle()
    [edited] = h.forge.writes_of("update_pr")
    assert (
        edited["author"] == "maria"
        and edited["title"] == "feat(loader): batches of one"
    )
    publisher = h.service.a.publisher
    assert publisher is None or publisher.published == [], "nothing is pushed"


async def test_in_the_conversation_a_new_title_rides_the_code_or_stands_alone(
    demo,
) -> None:
    """A turn that changes no code but asks for the PR's title sets it on the pending
    fix draft; once the person wants only the title, the agent undoes the code and
    the title becomes an edit of the PR alone, the code draft left for them to
    reject. A question asks for nothing."""
    h, app = demo
    texts = iter(
        [
            {},
            {"pr_title": "feat(loader): batches of one"},
            {"pr_title": "feat: batches of one"},
        ]
    )

    def change(task: Any) -> Any:
        if _asks_pr_text(task):
            return next(texts)
        if task.mode == "read_only":
            return {"title": "docs: explain batching", "summary": "Explains it."}
        workdir = Path(task.workdir)
        if task.activity == "fix_talk":
            if "only the title" in task.prompt.split("The newest message")[1]:
                (workdir / "BATCHING.md").unlink()
            return AgentResult(runtime="scripted", ok=True, text="Done.")
        (workdir / "BATCHING.md").write_text("Batches of one are fine.\n")
        return AgentResult(runtime="scripted", ok=True, text="Wrote BATCHING.md.")

    h.runner.on("fix", change)
    async with _as(app, "maria") as maria:
        await maria.post(
            f"/api/prs/{REPO}/42/fix", json={"request": "Document batches of one."}
        )
        await h.settle()

        async def drafts(kind: str) -> list[dict[str, Any]]:
            return [
                p
                for p in (await maria.get("/api/proposals")).json()
                if p["action"]["action"]["kind"] == kind
            ]

        [fix] = await drafts("pr.fix")
        job = fix["action"]["action"]["provenance"]["job_id"]
        asked = await maria.post(f"/api/jobs/{job}/talk", json={"text": "Why?"})
        assert asked.json()["proposals"] == [] and await drafts("pr.edit") == []

        titled = await maria.post(
            f"/api/jobs/{job}/talk", json={"text": "Rename the PR too."}
        )
        assert titled.json()["proposals"] == [fix["action_id"]]
        [fix] = await drafts("pr.fix")
        assert fix["action"]["action"]["payload"]["pr_title"] == (
            "feat(loader): batches of one"
        )
        assert fix["action"]["action"]["payload"]["files"] == ["BATCHING.md"]

        alone = await maria.post(
            f"/api/jobs/{job}/talk", json={"text": "I want only the title changed."}
        )
        [edit] = await drafts("pr.edit")
        assert alone.json()["proposals"] == [edit["action_id"]]
        assert edit["action"]["action"]["payload"]["title"] == "feat: batches of one"
        assert "reject it" in alone.json()["text"]
        assert [p["id"] for p in await drafts("pr.fix")] == [fix["id"]], "still waits"


@pytest.mark.parametrize("draft_pr", [True, False])
async def test_chat_change_opens_new_or_draft_pr_against_default_branch(
    demo, draft_pr: bool
) -> None:
    """In chat, ``kind=change`` without a PR number edits a checkout of the target
    repository's default branch and drafts a ``pr.fix`` action that opens a new PR
    (or draft PR when asked) against the default branch as the approving maintainer."""
    h, app = demo
    asked: list[Any] = []

    def change(task: Any) -> Any:
        if task.mode == "read_only":
            return {
                "title": "docs(skills): add write-doc skill",
                "summary": "Adds a concise documentation writing skill.",
            }
        asked.append(task)
        skill = Path(task.workdir) / ".agents" / "skills" / "write-doc" / "SKILL.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        if task.activity == "fix_talk":
            skill.write_text("---\nname: write-doc\n---\nKeep sections brief.\n")
            return AgentResult(runtime="scripted", ok=True, text="Tightened the skill.")
        skill.write_text("---\nname: write-doc\n---\nWrite clearly.\n")
        return AgentResult(runtime="scripted", ok=True, text="Added write-doc skill.")

    def chat(task: Any) -> dict[str, Any]:
        return {
            "reply": "Preparing that PR against the default branch now.",
            "proposals": [
                {
                    "kind": "change",
                    "repo": REPO.upper() if draft_pr else REPO,
                    "draft": draft_pr,
                    "request": "Add a write-doc skill under .agents/skills/write-doc/SKILL.md.",
                }
            ],
        }

    h.runner.on("fix", change)
    h.runner.on("chat", chat)
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    async with _as(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = await maria.post(
            f"/api/chat/threads/{thread['id']}/messages",
            json={"text": "Open a PR adding the write-doc skill."},
        )
        assert sent.status_code == 200, sent.text
        await app.state.live_turns.wait(sent.json()["run"], timeout=5)
        answer = (await maria.get(f"/api/chat/threads/{thread['id']}/messages")).json()[
            -1
        ]
        assert answer["jobs"], "the change starts at once without an open PR"
        await h.settle()

        [task] = asked
        assert task.requested_by == "maria" and task.mode == "workspace_write"
        assert "against `main` of `acme/widget`" in task.prompt
        assert ("draft pull request" in task.prompt) is draft_pr

        messages = (
            await maria.get(f"/api/chat/threads/{thread['id']}/messages")
        ).json()
        expected_notice = (
            "The draft PR for acme/widget is ready"
            if draft_pr
            else "The PR for acme/widget is ready"
        )
        assert any(
            expected_notice in m["text"] for m in messages if m["role"] == "assistant"
        )

        [proposal] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
        assert proposal["can_push"] is False
        assert proposal["requested_by"] == "maria"
        action = proposal["action"]["action"]
        assert action["number"] is None
        assert action["head_sha"] == "d" * 40
        payload = action["payload"]
        assert payload["base_ref"] == "main"
        assert payload["base_sha"] == "d" * 40
        assert payload["draft"] is draft_pr
        assert payload["files"] == [".agents/skills/write-doc/SKILL.md"]

        # Without as_me, the service refuses to push or open the PR itself.
        refused = await maria.post(f"/api/proposals/{proposal['id']}/approve", json={})
        assert refused.status_code == 409

        # Pushing straight onto the default branch is refused; the proposal returns to pending.
        direct = await maria.post(
            f"/api/proposals/{proposal['id']}/approve",
            json={"as_me": True, "payload": {**payload, "target": "branch"}},
        )
        assert direct.status_code == 200, direct.text
        await h.settle()
        publisher = h.service.a.publisher
        assert publisher is not None and publisher.published == []
        assert h.forge.writes_of("create_pr") == []
        [proposal] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["id"] == proposal["id"]
        ]
        assert proposal["state"] == "pending"
        assert any("cannot push straight" in w for w in proposal["warnings"])

        # Discussing the new-PR job revises the pending draft while keeping draft and base_ref.
        job_id = action["provenance"]["job_id"]
        talk_state = await maria.get(f"/api/jobs/{job_id}/talk")
        assert talk_state.status_code == 200, talk_state.text
        revised = await maria.post(
            f"/api/jobs/{job_id}/talk",
            json={"text": "Make the skill instructions shorter."},
        )
        assert revised.status_code == 200, revised.text
        assert revised.json()["proposals"] == [proposal["action_id"]]
        [proposal] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["id"] == proposal["id"]
        ]
        payload = proposal["action"]["action"]["payload"]
        assert payload["draft"] is draft_pr and payload["base_ref"] == "main"
        assert "Keep sections brief." in payload["patch"]

        ok = await maria.post(
            f"/api/proposals/{proposal['id']}/approve",
            json={"as_me": True, "payload": {**payload, "target": "pr"}},
        )
        assert ok.status_code == 200, ok.text
        await h.settle()

    assert publisher is not None
    [pushed] = publisher.published
    assert pushed["push_to"] == "maria/widget"
    assert pushed["branch"] == f"am/pr-{action['id'][-6:]}"
    assert pushed["base"] == "d" * 40
    assert pushed["author"] == ("maria", "maria@users.noreply.github.com")
    assert "Signed-off-by: maria" in pushed["message"]
    [opened] = h.forge.writes_of("create_pr")
    assert opened["repo"] == REPO
    assert opened["base"] == "main"
    assert opened["head"] == f"maria:{pushed['branch']}"
    assert opened["author"] == "maria"
    assert opened["title"] == "docs(skills): add write-doc skill"
    assert opened["draft"] is draft_pr


async def test_new_pr_change_that_touches_no_files_drafts_nothing(demo) -> None:
    h, app = demo
    h.runner.on(
        "fix",
        lambda task: AgentResult(
            runtime="scripted", ok=True, text="The skill already exists."
        ),
    )
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "Checking now.",
            "proposals": [
                {
                    "kind": "change",
                    "repo": REPO,
                    "draft": True,
                    "request": "Add write-doc skill if missing.",
                }
            ],
        },
    )
    async with _as(app, "maria") as maria:
        before = [p["id"] for p in (await maria.get("/api/proposals")).json()]
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = await maria.post(
            f"/api/chat/threads/{thread['id']}/messages",
            json={"text": "Open a draft PR if write-doc is missing."},
        )
        await app.state.live_turns.wait(sent.json()["run"], timeout=5)
        await h.settle()
        after = (await maria.get("/api/proposals")).json()
        assert [p["id"] for p in after] == before
        assert [p for p in after if p["action"]["action"]["kind"] == "pr.fix"] == []
        messages = (
            await maria.get(f"/api/chat/threads/{thread['id']}/messages")
        ).json()
        assert any(
            "The agent changed nothing in acme/widget." in m["text"]
            for m in messages
            if m["role"] == "assistant"
        )


async def test_the_waiting_count_holds_ones_own_drafts_not_every_reviewers(
    demo,
) -> None:
    """A maintainer may decide every reviewer's draft, but only their own, and what
    nobody in particular asked for, wait on them."""
    h, app = demo
    await _review(app, "maria", 42)
    await _review(app, "walt", 43)
    await h.settle()
    async with _as(app, "maria") as maria:
        listed = (await maria.get("/api/proposals")).json()
    drafts = {
        p["action"]["action"]["number"]: p
        for p in listed
        if p["action"]["action"]["kind"] == "review.post"
    }
    assert drafts[42]["can_decide"] and drafts[42]["waits_on_me"]
    assert drafts[43]["can_decide"], "she maintains the repository"
    assert not drafts[43]["waits_on_me"], "walt's draft waits on walt"
    unasked = [p for p in listed if not p["requester"] and p["can_decide"]]
    assert all(p["waits_on_me"] for p in unasked), "the service's own: its maintainers'"
    async with _as(app, "walt") as walt:
        mine = {
            p["action"]["action"]["number"]: p["waits_on_me"]
            for p in (await walt.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        }
    assert mine.get(43) is True and not mine.get(42)


async def test_requesting_a_review_on_the_dashboard_immediately_supersedes_older_head_drafts(
    demo,
) -> None:
    """Triggering a review on a newer head clears pending drafts from older heads at
    once (even before the new job runs), while a second agent on the same head keeps
    the current head's draft."""
    from auto_maintainer.domain.actions import ProposalState

    h, app = demo
    await _review(app, "maria", 42, agent="codex")
    await h.settle()
    old_drafts = [
        p
        for p in await h.store.list_proposals(ProposalState.PENDING, REPO)
        if (await h.store.get_action(p.action_id)).action.number == 42
        and (await h.store.get_action(p.action_id)).action.kind
        == ActionKind.REVIEW_POST
    ]
    assert len(old_drafts) == 1

    # Author pushes a new commit: maria's requested draft survives the push.
    pr = h.forge.prs[(REPO, 42)]
    h.forge.put_pr(pr.model_copy(update={"head_sha": "e" * 40}))
    await h.poll()
    still = await h.store.get_proposal(old_drafts[0].id)
    assert still is not None and still.state == ProposalState.PENDING

    # Walt requests a review at the new head: older draft is superseded immediately
    # upon triggering (before h.settle() even runs the new review).
    started = await _review(app, "walt", 42, agent="codex")
    assert started["run"] == "review"
    cleared = await h.store.get_proposal(old_drafts[0].id)
    assert cleared is not None and cleared.state == ProposalState.SUPERSEDED

    await h.settle()
    at_e = [
        p
        for p in await h.store.list_proposals(ProposalState.PENDING, REPO)
        if (await h.store.get_action(p.action_id)).action.number == 42
        and (await h.store.get_action(p.action_id)).action.kind
        == ActionKind.REVIEW_POST
    ]
    assert len(at_e) == 1 and at_e[0].requested_by == "walt"

    # A different agent on the SAME head keeps walt's draft at head e.
    second = await _review(app, "maria", 42, agent="claude-code")
    assert second["run"] == "review"
    await h.settle()
    both = [
        p
        for p in await h.store.list_proposals(ProposalState.PENDING, REPO)
        if (await h.store.get_action(p.action_id)).action.number == 42
        and (await h.store.get_action(p.action_id)).action.kind
        == ActionKind.REVIEW_POST
    ]
    assert {p.requested_by for p in both} == {"walt", "maria"}


async def test_failed_fix_proposal_can_be_viewed_recovered_and_retried(demo) -> None:
    """Already-failed ``pr.fix`` proposals show under ``?state=failed&kind=pr.fix``,
    can be reopened to pending by a maintainer or requester (never by an unrelated
    reviewer, and never for non-``pr.fix`` failures), and then switched to a PR
    and pushed."""
    from auto_maintainer.domain.actions import (
        FixPrPayload,
        Proposal,
        ProposalState,
    )

    h, app = demo
    await h.service.a.user_tokens.set("maria", UserToken(token="t"))
    pr = h.forge.prs[(REPO, 42)]
    h.forge.put_pr(
        pr.model_copy(update={"head_repo": "fork/widget", "head_ref": "feat"})
    )

    # Seed an already-failed pr.fix proposal (as produced before NotWritten wrapping).
    fix_action = make_action(
        ActionKind.PR_FIX,
        REPO,
        FixPrPayload(
            title="Fix fork issue",
            body="Applies the fix.",
            patch="diff --git a/env.py b/env.py\n",
            base_sha=pr.head_sha,
            target="branch",
            requested_by="maria",
        ),
        number=42,
        head_sha=pr.head_sha,
        draft_for="maria",
    )
    error_text = (
        "ProcError: git exited with 128: remote: Permission to fork/widget.git "
        "denied to maria (HTTP 403)"
    )
    await h.store.add_action(
        ActionRecord(
            action=fix_action,
            status=ActionStatus.FAILED,
            error=error_text,
            approver="maria",
            post_as="maria",
        )
    )
    fix_proposal = Proposal(
        action_id=fix_action.id,
        repo=REPO,
        state=ProposalState.FAILED,
        decided_by="maria",
        decided_at=h.clock.now(),
        requested_by="maria",
    )
    await h.store.add_proposal(fix_proposal)

    # Seed a failed non-pr.fix proposal to verify filtering and reopen restriction.
    review_action = make_action(
        ActionKind.REVIEW_POST,
        REPO,
        ReviewPostPayload(body="A failed review."),
        number=42,
        head_sha=pr.head_sha,
        draft_for="maria",
    )
    await h.store.add_action(
        ActionRecord(
            action=review_action,
            status=ActionStatus.FAILED,
            error="RuntimeError: boom",
        )
    )
    review_proposal = Proposal(
        action_id=review_action.id,
        repo=REPO,
        state=ProposalState.FAILED,
        decided_by="maria",
        decided_at=h.clock.now(),
        requested_by="maria",
    )
    await h.store.add_proposal(review_proposal)

    # Walt (non-maintainer who did not ask for maria's draft) cannot reopen it.
    async with _as(app, "walt") as walt:
        denied = await walt.post(f"/api/proposals/{fix_proposal.id}/reopen")
        assert denied.status_code == 403

    async with _as(app, "maria") as maria:
        # Pending list excludes it; failed pr.fix list includes only the fix draft.
        pending = (await maria.get("/api/proposals")).json()
        assert fix_proposal.id not in {p["id"] for p in pending}

        failed_fixes = (
            await maria.get("/api/proposals?state=failed&kind=pr.fix")
        ).json()
        assert [p["id"] for p in failed_fixes] == [fix_proposal.id]
        assert failed_fixes[0]["action"]["error"] == error_text
        assert failed_fixes[0]["can_decide"] is True

        # Non-pr.fix failed proposals cannot be reopened.
        refused_kind = await maria.post(f"/api/proposals/{review_proposal.id}/reopen")
        assert refused_kind.status_code == 409

        # Reopen the failed fix draft.
        reopened = await maria.post(f"/api/proposals/{fix_proposal.id}/reopen")
        assert reopened.status_code == 200, reopened.text
        body = reopened.json()
        assert body["state"] == "pending"
        assert body["decided_by"] is None
        assert any(w == f"not done: {error_text}" for w in body["warnings"])
        assert body["action"]["status"] == "proposed"
        assert body["action"]["post_as"] is None
        assert body["action"]["approver"] is None

        # Reopening again when already pending fails with 409.
        again = await maria.post(f"/api/proposals/{fix_proposal.id}/reopen")
        assert again.status_code == 409

        # Now it is back in pending proposals and gone from failed fixes.
        assert fix_proposal.id in {
            p["id"] for p in (await maria.get("/api/proposals")).json()
        }
        assert (await maria.get("/api/proposals?state=failed&kind=pr.fix")).json() == []

        # Switch delivery mode to opening a fix PR and approve as maria.
        approved = await maria.post(
            f"/api/proposals/{fix_proposal.id}/approve",
            json={"payload": {**fix_action.payload, "target": "pr"}, "as_me": True},
        )
        assert approved.status_code == 200, approved.text
        await h.settle()

    publisher = await h.service.a.publisher_for_user("maria", None)  # type: ignore[misc]
    assert publisher is not None and len(publisher.published) == 1
    assert publisher.published[0]["push_to"] == "maria/widget"
    assert publisher.published[0]["branch"].startswith("am/fix-42-")
    [created] = h.forge.writes_of("create_pr")
    assert created["repo"] == "fork/widget"
    assert created["head"] == f"maria:{publisher.published[0]['branch']}"
    done = await h.store.get_proposal(fix_proposal.id)
    assert done is not None and done.state == ProposalState.EXECUTED
