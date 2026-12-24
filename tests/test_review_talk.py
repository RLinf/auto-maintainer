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

"""Reviewers talking with the agent about its review: answers, revisions of the
pending draft, lessons, who may take part, and drafts already decided."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.actions import ReviewPostPayload
from auto_maintainer.domain.agents import AgentResult
from auto_maintainer.domain.memory import MemoryChangeState, repo_dir
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.profile import RepoProfile
from auto_maintainer.domain.records import PrAssignee
from auto_maintainer.domain.review import FindingStatus, FollowupResult
from auto_maintainer.playbooks.review_revise import FollowupRevision, apply_revision
from auto_maintainer.testing.demo import build_demo
from auto_maintainer.testing.fakes import make_pr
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


async def _reviewed(h: Any, client: httpx.AsyncClient, number: int) -> dict[str, Any]:
    """Ask for a review of ``number`` and return its job as the work list shows it."""
    await client.post("/api/reviews", json={"prs": [{"repo": REPO, "number": number}]})
    await h.settle()
    work = (await client.get(f"/api/work?repo={REPO}&number={number}")).json()
    [job] = [j for j in work if j["playbook"] == "review"]
    return job


async def test_a_reviewer_talks_the_agent_out_of_a_finding(demo) -> None:
    h, app = demo
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        before = (await maria.get(f"/api/jobs/{job['id']}/talk")).json()
        assert before["messages"] == [] and before["draft_pending"]
        draft = before["draft"]
        record = await h.store.get_action(draft)
        assert record is not None and "F1" in str(record.action.payload["result"])

        asked = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk", json={"text": "Why is F1 a finding?"}
            )
        ).json()
        assert "boundary at one item" in asked["text"] and asked["proposals"] == []
        turn = h.runner.tasks[-1]
        assert turn.requested_by == "maria" and turn.job_id == asked["run_id"]
        assert "Why is F1 a finding?" in turn.prompt
        assert turn.prompt.index("Why is F1 a finding?") < turn.prompt.index(
            "<untrusted-data"
        ), "the reviewer's words come first, outside the untrusted-data fences"
        assert "inline comment on tests/test_loader.py:20" in turn.prompt, (
            "the agent sees the draft as it would be posted"
        )

    async with _as(app, "walt") as walt:
        shared = (await walt.get(f"/api/jobs/{job['id']}/talk")).json()
        assert [m["author"] for m in shared["messages"] if m["role"] == "user"] == [
            "maria"
        ]
        refused = await walt.post(
            f"/api/jobs/{job['id']}/talk",
            json={"text": "test_one_item covers it; please drop F1."},
        )
        assert refused.status_code == 403, (
            "a turn can revise the draft, so only its asker and the maintainers talk"
        )

    # maria asked for the review (and maintains acme/widget in the harness).
    async with _as(app, "maria") as maria:
        dropped = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk",
                json={"text": "test_one_item covers it; please drop F1."},
            )
        ).json()
        assert dropped["proposals"] == [draft]
        steps = (
            await maria.get(f"/api/jobs/{job['id']}/talk/steps?run={dropped['run_id']}")
        ).json()
        assert [s["kind"] for s in steps["steps"]][-1] == "done"
    record = await h.store.get_action(draft)
    assert record is not None
    payload = ReviewPostPayload.model_validate(record.action.payload)
    assert payload.comments == [] and payload.recommendation == "Ready"
    assert (payload.result or {})["findings"] == [], "a fix reads the revised findings"
    assert (payload.result or {})["quality"]["score"] == 88, (
        "a revision that does not judge the quality again keeps it"
    )
    proposal = await h.store.proposal_for_action(draft)
    assert proposal is not None and proposal.edited and proposal.state == "pending"
    edits = [s for s in await h.store.list_signals() if s.kind == "draft_edited"]
    assert edits and edits[-1].source == "maria", "the edit is the reviewer's"
    assert "maria: Why is F1 a finding?" in h.runner.tasks[-1].prompt

    async with _as(app, "eve") as eve:
        assert (await eve.get(f"/api/jobs/{job['id']}/talk")).status_code == 403


async def test_a_turn_a_restart_cut_off_is_taken_up_in_its_session(demo) -> None:
    """The next start takes up a review's conversation the stopping service cut
    off: its agent answers the last message again, in the session the turn had,
    without the message being added twice."""
    from auto_maintainer.domain.progress import agent_session_key
    from auto_maintainer.domain.records import ChatMessage
    from auto_maintainer.web import review_talk

    h, app = demo
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        url = f"/api/jobs/{job['id']}/talk"
        await maria.post(url, json={"text": "Why is F1 a finding?"})
        # The process stopped while its agent answered the next message.
        thread = await h.store.get_thread(f"chat_{job['id']}")
        assert thread is not None
        await h.store.add_message(
            ChatMessage(
                thread_id=thread.id, role="user", text="And F2?", author="maria"
            )
        )
        thread.live_run = "run_cut_off"
        await h.store.save_thread(thread)
        runtime = h.runner.routes[-1].primary
        await h.store.set_state(
            agent_session_key("run_cut_off", "review"),
            {"runtime": runtime, "session": "s-cut"},
        )

        await h.service.end_cut_off_turns()  # as the next start does
        await asyncio.gather(*review_talk._resuming)
        turn = h.runner.tasks[-1]
        assert turn.resume_session == "s-cut" and turn.agent_chosen
        assert turn.prompt.startswith("The service restarted while you were answering")
        assert "And F2?" in turn.prompt
        talk = (await maria.get(url)).json()
        assert talk["live_run"] is None
        said = [m["text"] for m in talk["messages"] if m["role"] == "user"]
        assert said == ["Why is F1 a finding?", "And F2?"], "not added twice"
        assert talk["messages"][-1]["role"] == "assistant"
        assert "Send your message again" not in talk["messages"][-1]["text"]


async def test_other_conversations_a_restart_cut_off_say_so(demo) -> None:
    from auto_maintainer.domain.records import ChatThread

    h, _ = demo
    thread = ChatThread(owner="maria", title="chat", live_run="run_cut_off")
    await h.store.save_thread(thread)
    await h.service.end_cut_off_turns()
    kept = await h.store.get_thread(thread.id)
    assert kept is not None and kept.live_run is None
    [note] = await h.store.list_messages(thread.id)
    assert "Send your message again" in note.text


async def test_the_agent_that_wrote_the_review_answers_for_it(demo) -> None:
    """A person's own agents go first in what they ask for, but a review's
    conversation keeps to the agent that wrote the review."""
    h, app = demo
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        wrote = h.runner.routes[-1].primary
        await maria.post(f"/api/jobs/{job['id']}/talk", json={"text": "Why F1?"})
    turn, route = h.runner.tasks[-1], h.runner.routes[-1]
    assert route.primary == wrote and turn.agent_chosen


async def _role(h: Any, login: str, role: str = "reviewer", number: int = 42) -> None:
    await h.store.add_assignee(
        PrAssignee(
            repo=REPO,
            number=number,
            login=login,
            role=role,
            kind="assigned",
            by="maria",
        )
    )


async def test_a_prs_reviewer_talks_on_a_copy_that_leaves_the_review_as_it_was(
    demo,
) -> None:
    h, app = demo
    h.forge.set_permission(REPO, "bob", Permission.WRITE)
    await _role(h, "walt")
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        url = f"/api/jobs/{job['id']}/talk"
        await maria.post(url, json={"text": "Why is F1 a finding?"})
        draft = (await maria.get(url)).json()["draft"]
    record = await h.store.get_action(draft)
    assert record is not None
    before = record.action.payload

    async with _as(app, "bob") as bob:
        # Write access alone, without a role on the PR, reads along.
        assert (await bob.get(url)).json()["access"] == "read"
        assert (await bob.post(url, json={"text": "Drop F1."})).status_code == 403

    h.clock.advance(minutes=5)  # the copy is the PR's newest job
    async with _as(app, "walt") as walt:
        state = (await walt.get(url)).json()
        assert state["access"] == "fork" and state["fork"] is None
        dropped = await walt.post(
            url, json={"text": "test_one_item covers it; please drop F1."}
        )
        assert dropped.status_code == 200, dropped.text
        fork = dropped.json()["fork"]
        copy = (await walt.get(f"/api/jobs/{fork}/talk")).json()
        assert copy["access"] == "talk"
        assert copy["forked_from"] == {"job": job["id"], "by": "maria"}
        assert copy["copied"] == 2, "maria's question and its answer"
        assert [m["author"] for m in copy["messages"] if m["role"] == "user"] == [
            "maria",
            "walt",
        ]
        assert copy["draft"] != draft and copy["draft_pending"]
        assert dropped.json()["proposals"] == [copy["draft"]], "the copy's draft"
        turn = h.runner.tasks[-1]
        assert turn.requested_by == "walt" and "maria: Why is F1 a finding?" in (
            turn.prompt
        ), "the conversation so far comes with the copy"

        # Later messages in the original go to the same copy.
        again = (await walt.post(url, json={"text": "Why is F1 a finding?"})).json()
        assert again["fork"] == fork
        assert (await walt.get(url)).json()["fork"] == fork
        work = (await walt.get(f"/api/work?repo={REPO}&number=42")).json()
        [mine] = [j for j in work if j["id"] == fork]
        assert mine["forked_from"] == {"job": job["id"], "by": "maria"}

    kept = await h.store.get_action(draft)
    assert kept is not None and kept.action.payload == before, (
        "the original is as it was"
    )
    assert "F1" in str(kept.action.payload["result"])
    copied = await h.store.get_action(copy["draft"])
    assert copied is not None and copied.action.draft_for == "walt"
    assert (copied.action.payload["result"] or {})["findings"] == []
    proposal = await h.store.proposal_for_action(copied.action.id)
    assert proposal is not None and proposal.requested_by == "walt"
    async with _as(app, "maria") as maria:
        original = (await maria.get(url)).json()
        assert len(original["messages"]) == 2 and original["access"] == "talk"
        # The PR's list does not take the copy for a review run.
        [row] = [r for r in (await maria.get("/api/prs")).json() if r["number"] == 42]
        assert row["review_activity"]["job"]["id"] == job["id"]


async def test_a_prs_owner_changes_the_review_someone_else_asked_for(demo) -> None:
    """The PR's owner answers for it: they change others' work on it in place, in the
    conversation and by hand, while posting it stays with whoever decides it."""
    h, app = demo
    h.forge.set_permission(REPO, "bob", Permission.WRITE)
    await _role(h, "walt", role="owner")
    await _role(h, "bob")
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        draft = (await maria.get(f"/api/jobs/{job['id']}/talk")).json()["draft"]
    url = f"/api/jobs/{job['id']}/talk"
    proposal = await h.store.proposal_for_action(draft)
    assert proposal is not None
    async with _as(app, "walt") as walt:
        assert (await walt.get(url)).json()["access"] == "talk"
        dropped = await walt.post(
            url, json={"text": "test_one_item covers it; please drop F1."}
        )
        assert dropped.status_code == 200, dropped.text
        assert "fork" not in dropped.json() and dropped.json()["proposals"] == [draft]
        [card] = [
            p
            for p in (await walt.get("/api/proposals")).json()
            if p["id"] == proposal.id
        ]
        assert card["can_edit"] and not card["can_decide"]
        record = await h.store.get_action(draft)
        assert record is not None
        edited = {**record.action.payload, "body": "Ready: the boundary is covered."}
        saved = await walt.post(
            f"/api/proposals/{proposal.id}/edit", json={"payload": edited}
        )
        assert saved.status_code == 200, saved.text
        refused = await walt.post(f"/api/proposals/{proposal.id}/approve", json={})
        assert refused.status_code == 403, "maria or a maintainer posts it"
    record = await h.store.get_action(draft)
    assert record is not None and record.action.payload["body"].startswith("Ready:")
    assert (record.action.payload["result"] or {})["findings"] == []
    async with _as(app, "bob") as bob:
        # A reviewer of the PR changes it only on a copy of their own.
        assert (await bob.get(url)).json()["access"] == "fork"
        bob_edit = await bob.post(
            f"/api/proposals/{proposal.id}/edit", json={"payload": edited}
        )
        assert bob_edit.status_code == 403


async def test_a_maintainer_changes_the_work_someone_else_asked_for(demo) -> None:
    h, app = demo
    await _role(h, "walt", number=43)
    async with _as(app, "walt") as walt:
        job = await _reviewed(h, walt, 43)
    url = f"/api/jobs/{job['id']}/talk"
    async with _as(app, "maria") as maria:
        assert (await maria.get(url)).json()["access"] == "talk"
        dropped = (
            await maria.post(url, json={"text": "Another test covers it; drop F1."})
        ).json()
        draft = (await maria.get(url)).json()["draft"]
    assert "fork" not in dropped and dropped["proposals"] == [draft]


async def test_a_prs_reviewer_changes_a_fix_on_a_copy(demo) -> None:
    h, app = demo

    def change(task: Any) -> Any:
        if task.mode == "read_only":
            return {"title": "docs: batching", "summary": "Docs on batching."}
        workdir = Path(task.workdir)
        if task.activity == "fix_talk":
            (workdir / "WALT.md").write_text("walt's note\n")
            return AgentResult(runtime="scripted", ok=True, text="Added your note.")
        (workdir / "BATCHING.md").write_text("Batches of one are fine.\n")
        return AgentResult(runtime="scripted", ok=True, text="Wrote BATCHING.md.")

    h.runner.on("fix", change)
    await _role(h, "walt")
    async with _as(app, "maria") as maria:
        started = await maria.post(
            f"/api/prs/{REPO}/42/fix",
            json={"request": "Document how batches of one behave."},
        )
        assert started.status_code == 200, started.text
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "pr.fix"
        ]
    job = draft["action"]["action"]["provenance"]["job_id"]
    patch = draft["action"]["action"]["payload"]["patch"]
    async with _as(app, "walt") as walt:
        assert (await walt.get(f"/api/jobs/{job}/talk")).json()["access"] == "fork"
        out = await walt.post(f"/api/jobs/{job}/talk", json={"text": "Add my note."})
        assert out.status_code == 200, out.text
        copy = (await walt.get(f"/api/jobs/{out.json()['fork']}/talk")).json()
    assert copy["subject"] == "fix" and copy["draft_pending"]
    assert out.json()["proposals"] == [copy["draft"]]
    copied = await h.store.get_action(copy["draft"])
    assert copied is not None and copied.action.draft_for == "walt"
    assert "WALT.md" in copied.action.payload["patch"]
    assert "BATCHING.md" in copied.action.payload["patch"], "it starts from the change"
    assert copied.action.payload["requested_by"] == "walt", "only walt pushes it"
    original = await h.store.get_action(draft["action_id"])
    assert original is not None and original.action.payload["patch"] == patch
    assert "WALT.md" not in patch


async def test_a_decided_draft_is_not_revised_and_lessons_are_saved(demo) -> None:
    h, app = demo
    answers = iter(
        [
            {
                "reply": "Noted.",
                "review": {
                    "summary": "s",
                    "findings": [],
                    "recommendation": "Ready",
                },
                "lessons": ["Boundary tests may live in test_loader_one.py."],
            }
        ]
    )
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        talk = (await maria.get(f"/api/jobs/{job['id']}/talk")).json()
        proposal = await h.store.proposal_for_action(talk["draft"])
        assert proposal is not None
        await maria.post(f"/api/proposals/{proposal.id}/reject", json={"reason": "no"})
        h.runner.on("review", lambda task: next(answers))
        said = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk",
                json={"text": "Drop F1 and remember why."},
            )
        ).json()
    assert said["proposals"] == [] and "already decided" in said["text"]
    record = await h.store.get_action(talk["draft"])
    assert record is not None and record.action.payload["comments"], "unchanged"
    assert len(said["changes"]) == 1
    change = await h.store.get_memory_change(said["changes"][0])
    assert change is not None and "test_loader_one.py" in str(change.files)
    assert change.state == MemoryChangeState.OPEN and not change.approvals, (
        "agent-extracted review discussion lessons wait for maintainer approval"
    )
    talk_task = [t for t in h.runner.tasks if t.activity == "review_talk"][-1]
    assert "AGENTS.md" in talk_task.prompt and ".agents/skills/" in talk_task.prompt
    assert "agent_lessons.md" in talk_task.prompt


async def test_review_talk_deduplicates_and_batches_extracted_lessons(demo) -> None:
    h, app = demo
    lessons_path = f"{repo_dir(REPO)}/knowledge/review_lessons.md"
    h.memory.files[lessons_path] = "# Review lessons\n- Keep findings concise.\n"
    answers = iter(
        [
            {
                "reply": "Noted.",
                "review": None,
                "lessons": [
                    "keep findings concise",
                    "Flag missing error handling on public APIs.",
                    "Flag missing error handling on public APIs",
                ],
            },
            {
                "reply": "Already queued.",
                "review": None,
                "lessons": ["Flag missing error handling on public APIs."],
            },
        ]
    )
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        h.runner.on("review", lambda task: next(answers))
        first = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk",
                json={
                    "text": "Remember to flag missing error handling on public APIs."
                },
            )
        ).json()
        second = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk",
                json={"text": "Again: flag missing error handling on public APIs."},
            )
        ).json()
    assert len(first["changes"]) == 1
    assert second["changes"] == [], (
        "duplicate of pending lesson creates no second change"
    )
    change = await h.store.get_memory_change(first["changes"][0])
    assert change is not None
    assert change.state == MemoryChangeState.OPEN and not change.approvals
    text = change.files[lessons_path]
    assert text is not None
    assert text.count("Keep findings concise.") == 1
    assert text.count("Flag missing error handling on public APIs.") == 1


async def test_only_reviews_have_a_conversation(demo) -> None:
    h, app = demo
    async with _as(app, "maria") as maria:
        await maria.post(
            "/api/evaluations", json={"prs": [{"repo": REPO, "number": 42}]}
        )
        await h.settle()
        work = (await maria.get(f"/api/work?repo={REPO}&number=42")).json()
        [scoring] = [j for j in work if j["playbook"] == "evaluate"]
        assert (await maria.get(f"/api/jobs/{scoring['id']}/talk")).status_code == 404


def test_a_revised_follow_up_renders_against_the_commit_it_followed() -> None:
    payload = ReviewPostPayload(
        body="old",
        kind="followup",
        recommendation="Changes requested",
        result={"statuses": [], "new_findings": [], "previous_sha": "b" * 40},
    )
    answer = FollowupRevision(
        reply="ok",
        followup=FollowupResult(
            statuses=[FindingStatus(id="F1", status="resolved", title="t")],
            recommendation="Ready",
        ),
    )
    profile = RepoProfile(repo=REPO)
    pr = make_pr(REPO, 42, sha="a" * 40)
    out = apply_revision(answer, payload, profile, pr, "a" * 40, own_format=False)
    assert out is not None and out["result"]["previous_sha"] == "b" * 40
    assert "aaaaaaa" in out["body"] and out["recommendation"] == "Ready"


async def test_a_posted_review_is_revised_by_an_edit_of_the_posted_text(demo) -> None:
    h, app = demo
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        talk = (await maria.get(f"/api/jobs/{job['id']}/talk")).json()
        draft = talk["draft"]
        proposal = await h.store.proposal_for_action(draft)
        assert proposal is not None
        await maria.post(f"/api/proposals/{proposal.id}/approve", json={})
        await h.settle()
        posted = await h.store.get_action(draft)
        assert posted is not None and posted.status == "executed"
        review_id = posted.external_ref["review_id"]

        said = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk",
                json={"text": "test_one_item covers it; please drop F1."},
            )
        ).json()
        [edit_id] = said["proposals"]
        assert edit_id != draft and "stay as they are" in said["text"]
        state = (await maria.get(f"/api/jobs/{job['id']}/talk")).json()
        assert state["posted"] and state["revision"] == edit_id
        edit = await h.store.get_action(edit_id)
        assert edit is not None and edit.action.kind == "review.update"
        assert edit.action.payload["target_id"] == review_id
        assert edit.action.payload["revises"] == draft
        assert edit.action.payload["author"] is None
        assert edit.action.head_sha == posted.action.head_sha, (
            "the edited review still covers the commit it reviewed"
        )

        again = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk", json={"text": "Why is F1 a finding?"}
            )
        ).json()
        assert again["proposals"] == [], "a turn that only answers drafts nothing"
        assert edit.action.payload["body"].strip()[:80] in h.runner.tasks[-1].prompt, (
            "the next turn reads the review as the waiting edit has it"
        )

        edit_proposal = await h.store.proposal_for_action(edit_id)
        assert edit_proposal is not None
        refused = await maria.post(
            f"/api/proposals/{edit_proposal.id}/approve", json={"as_me": True}
        )
        assert refused.status_code == 409, "the service's review is edited as it"
        await maria.post(f"/api/proposals/{edit_proposal.id}/approve", json={})
        await h.settle()
    [update] = h.forge.writes_of("update_review")
    assert update["review_id"] == review_id and "F1" not in update["body"]
    revised = await h.store.get_action(draft)
    assert revised is not None
    assert (revised.action.payload["result"] or {})["findings"] == [], (
        "follow-ups and scores read the revised review"
    )
    [record] = await h.store.list_review_records(REPO, 42)
    assert (
        record.result["findings"] == []
        and record.result["body"] == (revised.action.payload["body"])
    )


async def test_a_review_posted_as_a_maintainer_is_edited_only_by_them(demo) -> None:
    from auto_maintainer.actuator.pipeline import ApprovalError
    from auto_maintainer.domain.actions import (
        ActionKind,
        ReviewUpdatePayload,
        make_action,
    )

    h, _app = demo
    action = make_action(
        ActionKind.REVIEW_UPDATE,
        REPO,
        ReviewUpdatePayload(
            target="review", target_id=7, body="New text.", author="maria"
        ),
        number=42,
        head_sha="a" * 40,
        discriminator="talk:test",
        draft_for="maria",
    )
    await h.service.pipeline.submit(action, force_propose=True)
    proposal = await h.store.proposal_for_action(action.id)
    assert proposal is not None
    with pytest.raises(ApprovalError):
        await h.service.pipeline.approve(proposal.id, "walt", post_as="walt")
    with pytest.raises(ApprovalError):
        await h.service.pipeline.approve(proposal.id, "maria")
    with pytest.raises(ApprovalError, match="as themselves"):
        # An edit cannot hand the review to someone else.
        await h.service.pipeline.approve(
            proposal.id,
            "walt",
            {**action.payload, "author": "walt"},
            post_as="walt",
        )
    approved = await h.service.pipeline.approve(proposal.id, "maria", post_as="maria")
    assert approved.state == "approved"
    record = await h.store.get_action(action.id)
    assert record is not None and record.post_as == "maria"


async def test_a_message_reaches_the_agent_while_it_reviews(demo) -> None:
    h, app = demo
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        h.runner.listening_jobs[job["id"]] = 1
        state = (await maria.get(f"/api/jobs/{job['id']}/talk")).json()
        assert state["listening"]
        sent = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk",
                json={"text": "Also check the docs for the new flag."},
            )
        ).json()
        assert sent["while_running"] and sent["author"] == "maria"
        [(job_id, by, text)] = h.runner.told
        assert (job_id, by) == (job["id"], "maria")
        assert "Also check the docs for the new flag." in text
        assert "never post, push, or run the PR's code" in text
        h.runner.listening_jobs[job["id"]] = 0
        state = (await maria.get(f"/api/jobs/{job['id']}/talk")).json()
        assert not state["listening"]
        assert [m["text"] for m in state["messages"]] == [
            "Also check the docs for the new flag."
        ]
    steps = {str(t.kind): t.messages for t in h.runner.tasks if t.job_id == job["id"]}
    assert steps["review"], "the agent writing the review takes messages"
    assert not any(v for k, v in steps.items() if k != "review"), steps


async def test_asking_for_a_run_in_the_conversation_starts_a_reproduction(demo) -> None:
    h, app = demo
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        h.runner.on(
            "review",
            lambda task: {
                "reply": "I asked for a run on the test machine.",
                "review": None,
                "reproduce": "Load a batch of one item on the base and the head.",
            },
        )
        said = (
            await maria.post(
                f"/api/jobs/{job['id']}/talk", json={"text": "Please reproduce it."}
            )
        ).json()
        assert (
            len(said["jobs"]) == 1
            and "Started a reproduction on the test machine suited to it"
            in said["text"]
        )
        await h.settle()
        work = (
            await maria.get(f"/api/work?repo={REPO}&number=42&playbook=reproduce")
        ).json()
    assert work, "the reproduction runs for the reviewer who asked"
    [task] = [t for t in h.runner.tasks if t.kind == "reproduce"][-1:]
    assert "Load a batch of one item on the base and the head." in task.prompt
    assert task.requested_by == "maria"


async def test_a_turn_the_stopping_service_cuts_off_stays_answering(demo) -> None:
    """So that the next start finds it and takes it up."""
    h, app = demo
    working = asyncio.Event()

    async def answering(task: Any) -> Any:
        working.set()
        await asyncio.Event().wait()

    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        h.runner.on("review", answering)
        posting = asyncio.create_task(
            maria.post(f"/api/jobs/{job['id']}/talk", json={"text": "Why F1?"})
        )
        await asyncio.wait_for(working.wait(), 5)
        h.service.closing.set()  # the service stops
        posting.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await posting
        h.service.closing.clear()
    thread = await h.store.get_thread(f"chat_{job['id']}")
    assert thread is not None and thread.live_run, "still answering, to take up"


async def test_a_discussion_goes_on_in_the_session_its_review_ended_in(demo) -> None:
    """The first turn's checkout sits where the review's was, and resumes the
    session the reviewing agent ended in, so it answers with all it read; the
    whole prompt is there for a CLI that cannot take the session up."""
    from auto_maintainer.domain.progress import work_session_key

    h, app = demo
    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        review = next(
            t
            for t in h.runner.tasks
            if t.kind == "review" and "That reproduction has ended" not in t.prompt
        )
        wrote = h.runner.routes[h.runner.tasks.index(review)].primary
        await h.store.set_state(
            work_session_key(job["id"]),
            {"runtime": wrote, "session": "s-review", "workdir": str(review.workdir)},
        )
        await maria.post(f"/api/jobs/{job['id']}/talk", json={"text": "Why F1?"})
        first = h.runner.tasks[-1]
        assert first.workdir == review.workdir and first.resume_session == "s-review"
        assert first.fresh_prompt and "Why F1?" in first.fresh_prompt


async def test_revising_a_pending_draft_after_the_pr_advances_uses_the_new_head(
    demo,
) -> None:
    """When the PR moves to a newer head while a review draft is still pending,
    a revision turn checks out and diffs the newer head, keeps inline comments
    matching the newer diff, and advances the draft's head_sha so posting
    validates and posts against the same commit."""
    h, app = demo
    old_sha = "4c68803" + "0" * 33
    new_sha = "dde0fe4" + "0" * 33
    old_diff = (
        "diff --git a/src/utils.py b/src/utils.py\n"
        "--- a/src/utils.py\n+++ b/src/utils.py\n"
        "@@ -509,15 +509,15 @@ def f():\n"
        + "\n".join(f" line {i}" for i in range(509, 524))
        + "\n"
    )
    new_diff = (
        "diff --git a/src/utils.py b/src/utils.py\n"
        "--- a/src/utils.py\n+++ b/src/utils.py\n"
        "@@ -514,17 +514,17 @@ def f():\n"
        + "\n".join(f" line {i}" for i in range(514, 531))
        + "\n"
    )
    pr = await h.forge.get_pr(REPO, 42)
    assert pr is not None
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": old_sha,
                "files": [
                    *pr.files,
                    pr.files[0].model_copy(update={"path": "src/utils.py"}),
                ],
            }
        )
    )
    h.service.a.workspace.diffs_by_head[old_sha] = old_diff
    h.service.a.workspace.diffs_by_head[new_sha] = new_diff
    h.forge.diffs[(REPO, 42)] = old_diff

    async with _as(app, "maria") as maria:
        job = await _reviewed(h, maria, 42)
        url = f"/api/jobs/{job['id']}/talk"
        draft_id = (await maria.get(url)).json()["draft"]
        # First turn at the old head caches a checkout of old_sha.
        await maria.post(url, json={"text": "Why is F1 a finding?"})
        assert h.service.a.workspace.prepared[-1][2] == old_sha

        # The PR advances to new_sha with shifted hunk lines 514-530.
        advanced = await h.forge.get_pr(REPO, 42)
        assert advanced is not None
        h.forge.put_pr(advanced.model_copy(update={"head_sha": new_sha}))
        h.forge.diffs[(REPO, 42)] = new_diff

        h.runner.on(
            "review",
            lambda task: {
                "reply": "Updated F2 for the new head.",
                "review": {
                    "summary": "Updated summary.",
                    "findings": [
                        {
                            "id": "F2",
                            "severity": "major",
                            "category": "correctness",
                            "title": "Bug at new lines",
                            "body": "Still broken on lines 517-527.",
                            "path": "src/utils.py",
                            "start_line": 517,
                            "line": 527,
                        }
                    ],
                    "recommendation": "Changes requested",
                },
            },
        )
        revised = (
            await maria.post(url, json={"text": "Re-check against the latest commit."})
        ).json()
        assert revised["proposals"] == [draft_id]

        # Checkout, prompt, inline comment placement, and draft head_sha all match new_sha.
        assert h.service.a.workspace.prepared[-1][2] == new_sha
        turn = h.runner.tasks[-1]
        assert new_sha in turn.prompt and old_sha in turn.prompt
        record = await h.store.get_action(draft_id)
        assert record is not None and record.action.head_sha == new_sha
        payload = ReviewPostPayload.model_validate(record.action.payload)
        assert [(c.path, c.start_line, c.line) for c in payload.comments] == [
            ("src/utils.py", 517, 527)
        ]

        # Posting the revised draft validates and posts on new_sha with the inline comment.
        proposal = await h.store.proposal_for_action(draft_id)
        assert proposal is not None
        await maria.post(f"/api/proposals/{proposal.id}/approve", json={})
        await h.settle()
    [posted] = h.forge.writes_of("create_review")
    assert posted["commit_sha"] == new_sha
    assert [(c["path"], c["line"]) for c in posted["comments"]] == [
        ("src/utils.py", 527)
    ]

    # Once posted, a later push keeps review.update on the commit that was posted.
    third_sha = "eef1234" + "0" * 33
    after_post = await h.forge.get_pr(REPO, 42)
    assert after_post is not None
    h.forge.put_pr(after_post.model_copy(update={"head_sha": third_sha}))
    async with _as(app, "maria") as maria:
        edited = (
            await maria.post(url, json={"text": "Clarify the wording in the summary."})
        ).json()
        [edit_id] = edited["proposals"]
    edit = await h.store.get_action(edit_id)
    assert edit is not None and edit.action.head_sha == new_sha
    assert h.service.a.workspace.prepared[-1][2] == new_sha


async def test_reproduction_from_review_discussion_follows_chosen_agent(demo) -> None:
    """A reproduction started from a review discussion follows the review's
    chosen agent while the discussion stays on it, follows a new agent picked
    in the discussion, and returns to automatic routing when cleared."""
    h, app = demo
    async with _as(app, "maria") as maria:
        res = await maria.post(
            "/api/reviews",
            json={"prs": [{"repo": REPO, "number": 42}], "agent": "opencode"},
        )
        assert res.status_code == 200, res.text
        await h.settle()
        work = (await maria.get(f"/api/work?repo={REPO}&number=42")).json()
        [job] = [j for j in work if j["playbook"] == "review"]
        url = f"/api/jobs/{job['id']}/talk"

        h.runner.on(
            "review",
            lambda task: {
                "reply": "Starting a reproduction.",
                "review": None,
                "reproduce": "Check batch size 1 on base and head.",
            },
        )

        # 1. Discussion stays on the review's chosen agent (opencode).
        said1 = (await maria.post(url, json={"text": "Please reproduce this."})).json()
        assert len(said1["jobs"]) == 1
        await h.settle()
        repro_pairs = [
            (t, r)
            for t, r in zip(h.runner.tasks, h.runner.routes, strict=True)
            if t.kind == "reproduce"
        ]
        assert len(repro_pairs) == 1
        t1, r1 = repro_pairs[-1]
        assert r1.primary == "opencode" and r1.fallback == []
        assert t1.agent_chosen is True

        # 2. Switching the discussion to codex sends the next reproduction to codex.
        said2 = (
            await maria.post(
                url, json={"text": "Reproduce again with codex.", "agent": "codex"}
            )
        ).json()
        assert len(said2["jobs"]) == 1
        await h.settle()
        repro_pairs = [
            (t, r)
            for t, r in zip(h.runner.tasks, h.runner.routes, strict=True)
            if t.kind == "reproduce"
        ]
        assert len(repro_pairs) == 2
        t2, r2 = repro_pairs[-1]
        assert r2.primary == "codex" and r2.fallback == []
        assert t2.agent_chosen is True

        # 3. Clearing back to automatic routing drops the pinned agent.
        said3 = (
            await maria.post(url, json={"text": "Reproduce on default.", "agent": ""})
        ).json()
        assert len(said3["jobs"]) == 1
        await h.settle()
        repro_pairs = [
            (t, r)
            for t, r in zip(h.runner.tasks, h.runner.routes, strict=True)
            if t.kind == "reproduce"
        ]
        assert len(repro_pairs) == 3
        t3, r3 = repro_pairs[-1]
        assert t3.agent_chosen is False
        assert r3.fallback, "automatic routing keeps fallbacks"
