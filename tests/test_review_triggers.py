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

"""What starts a review: manual requests (the default), the periodic scan, and events."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from auto_maintainer.domain.actions import ActionKind, ActionStatus, ProposalState
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.scoring import Evaluation
from auto_maintainer.domain.snapshot import Commit, PrFile
from auto_maintainer.playbooks.review_scan import scan_due
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness

REPO = "acme/widget"
REVIEW = {
    "summary": "Guards against empty batches.",
    "findings": [
        {
            "id": "F1",
            "severity": "minor",
            "category": "tests",
            "title": "Missing case",
            "body": "b",
            "path": "src/a.py",
            "line": 3,
        }
    ],
    "recommendation": "Ready",
    "quality": {"score": 84, "reason": "A small fix in the right place."},
}


def _pr(number: int, sha: str, **kw):
    return make_pr(
        number=number,
        sha=sha,
        files=[PrFile(path="src/a.py")],
        commits=[Commit(sha=sha, message="fix: a\n\nSigned-off-by: A <a@x>")],
        **kw,
    )


def _answers(h: Harness) -> None:
    h.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    h.runner.on(
        "evaluate",
        lambda t: {
            "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
            "summary": "s",
            "rationale": "r",
        },
    )
    h.runner.on("review", lambda t: REVIEW)
    h.runner.on("verify", lambda t: {"verdicts": [{"id": "F1", "confirmed": True}]})
    h.runner.on(
        "followup",
        lambda t: {
            "statuses": [{"id": "F1", "status": "resolved"}],
            "recommendation": "Ready",
        },
    )


def _request(number: int, by: str = "maria") -> Event:
    return Event(
        kind=EventKind.DASHBOARD_COMMAND,
        repo=REPO,
        number=number,
        payload={"command": "review", "by": by, "source": "dashboard"},
    )


def _kinds(h: Harness, kind: str) -> list:
    return [t for t in h.runner.tasks if str(t.kind) == kind]


async def test_manual_is_the_default_and_drafts_go_to_the_requester(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path, layer={"extends": ["dco"]})
    try:
        _answers(h)
        h.forge.put_pr(_pr(42, "a" * 40))
        await h.poll()
        assert not _kinds(h, "review"), "manual mode reviews nothing on its own"

        await h.emit(_request(42))
        [proposal] = await h.store.list_proposals(ProposalState.PENDING)
        record = await h.store.get_action(proposal.action_id)
        assert (
            record.action.kind == ActionKind.REVIEW_POST
            and proposal.requested_by == "maria"
        )
        assert record.decision.rule == "requested_review", (
            "a requested draft is a proposal even in shadow"
        )
        assert not h.forge.writes_of("create_review")

        await h.service.pipeline.approve(proposal.id, "maria")
        await h.settle()
        [posted] = h.forge.writes_of("create_review")
        assert "approved by maria" in posted["body"]

        pr = await h.forge.get_pr(REPO, 42)
        h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))
        await h.poll()
        assert not _kinds(h, "followup"), "new commits wait for the reviewer to ask"
        await h.emit(_request(42))
        assert len(_kinds(h, "followup")) == 1 and len(_kinds(h, "review")) == 1
        drafts = [
            p
            for p in await h.store.list_proposals(ProposalState.PENDING)
            if p.requested_by == "maria"
        ]
        assert drafts, "the follow-up is a draft for the reviewer too"
    finally:
        await h.close()


async def test_up_to_date_requests_and_comment_requests(tmp_path: Path) -> None:
    from auto_maintainer.domain.snapshot import IssueComment

    h = await Harness.create(tmp_path, layer={})
    try:
        _answers(h)
        h.forge.put_pr(_pr(42, "a" * 40))
        await h.poll()
        h.forge.put_pr(
            (await h.forge.get_pr(REPO, 42)).model_copy(
                update={
                    "comments": [
                        IssueComment(id=7, author="outsider", body="/am review")
                    ]
                }
            )
        )
        await h.poll()
        assert not _kinds(h, "review"), (
            "a commenter without write access cannot request reviews"
        )
        h.forge.put_pr(
            (await h.forge.get_pr(REPO, 42)).model_copy(
                update={
                    "comments": [IssueComment(id=8, author="maria", body="/am review")]
                }
            )
        )
        await h.poll()
        assert len(_kinds(h, "review")) == 1
        [proposal] = await h.store.list_proposals(ProposalState.PENDING)
        assert proposal.requested_by == "maria"
    finally:
        await h.close()


async def test_dev_mode_keeps_requested_drafts_in_shadow(tmp_path: Path) -> None:
    h = await Harness.create(tmp_path, layer={}, dev_mode=True)
    try:
        _answers(h)
        h.forge.put_pr(_pr(42, "a" * 40))
        await h.poll()
        await h.emit(_request(42))
        assert not await h.store.list_proposals(ProposalState.PENDING)
        assert [
            r.status for r in await h.store.list_actions(kinds=[ActionKind.REVIEW_POST])
        ] == [ActionStatus.SHADOWED]
    finally:
        await h.close()


async def test_periodic_scan_reviews_a_bounded_batch_by_priority(
    tmp_path: Path,
) -> None:
    layer = {
        "review": {
            "trigger": "scan",
            "scan": {"schedule": "0 */6 * * *", "max_prs": 1},
            "quick_quality": False,
        }
    }
    h = await Harness.create(tmp_path, layer=layer)
    try:
        _answers(h)
        h.forge.put_pr(_pr(40, "a" * 40))
        h.forge.put_pr(_pr(41, "b" * 40))
        await h.poll()
        assert not _kinds(h, "review"), "scan mode waits for the schedule"
        await h.store.save_evaluation(Evaluation(repo=REPO, number=40, total=50.0))
        await h.store.save_evaluation(Evaluation(repo=REPO, number=41, total=80.0))

        tick = Event(kind=EventKind.SCHEDULE_TICK, payload={"name": "review_scan"})
        await h.emit(tick)
        assert [
            t.prompt.split("review PR #")[1].split(" ")[0] for t in _kinds(h, "review")
        ] == ["41"]
        assert not await h.store.list_proposals(ProposalState.PENDING), (
            "scan drafts follow policy (shadow here)"
        )

        await h.emit(tick.model_copy(update={"id": "evt_again"}))
        assert len(_kinds(h, "review")) == 1, "not due again yet"

        h.clock.advance(hours=6)
        await h.emit(tick.model_copy(update={"id": "evt_later"}))
        assert [
            t.prompt.split("review PR #")[1].split(" ")[0] for t in _kinds(h, "review")
        ] == ["41", "40"]
    finally:
        await h.close()


def test_scan_due() -> None:
    last = datetime(2026, 1, 5, 6, 30, tzinfo=UTC)
    assert scan_due("0 */6 * * *", None, last)
    assert not scan_due("0 */6 * * *", last, datetime(2026, 1, 5, 11, 59, tzinfo=UTC))
    assert scan_due("0 */6 * * *", last, datetime(2026, 1, 5, 12, 0, tzinfo=UTC))


async def test_a_poll_keeps_fresher_details_without_announcing_a_change(
    tmp_path: Path,
) -> None:
    """Commit times reach stored snapshots (for review progress) even when nothing
    that makes an event changed, and the poll announces nothing for them."""
    from datetime import UTC, datetime

    from auto_maintainer.domain.snapshot import Commit

    h = await Harness.create(tmp_path, layer={"extends": ["dco"]})
    try:
        pr = _pr(42, "a" * 40).model_copy(update={"commits": [Commit(sha="a" * 40)]})
        h.forge.put_pr(pr)
        await h.poll()
        when = datetime(2026, 11, 1, tzinfo=UTC)
        h.forge.put_pr(
            pr.model_copy(update={"commits": [Commit(sha="a" * 40, committed_at=when)]})
        )
        assert await h.poll() == []
        stored = await h.store.get_snapshot(REPO, 42)
        assert stored.commits[0].committed_at == when
    finally:
        await h.close()


async def test_a_requested_follow_up_drafts_beside_one_a_scan_recorded(
    tmp_path: Path,
) -> None:
    """A follow-up someone asks for at a commit a scan already followed up (and
    recorded in shadow) still drafts for them: on 2026-11-19 #1807's requested
    follow-up shared the scan's key, its draft was dropped as a duplicate, and its
    conversation never opened."""
    from auto_maintainer.domain.actions import ReviewPostPayload, make_action
    from auto_maintainer.domain.records import ActionRecord

    h = await Harness.create(tmp_path, layer={"extends": ["dco"]})
    try:
        _answers(h)
        h.forge.put_pr(_pr(42, "a" * 40))
        await h.emit(_request(42))
        [first] = await h.store.list_proposals(ProposalState.PENDING)
        await h.service.pipeline.approve(first.id, "maria")
        await h.settle()
        pr = await h.forge.get_pr(REPO, 42)
        h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))
        await h.store.add_action(
            ActionRecord(
                action=make_action(
                    ActionKind.REVIEW_POST,
                    REPO,
                    ReviewPostPayload(body="### Follow-up", kind="followup"),
                    number=42,
                    head_sha="b" * 40,
                ),
                status=ActionStatus.SHADOWED,
            )
        )
        await h.emit(_request(42))
        drafts = [
            await h.store.get_action(p.action_id)
            for p in await h.store.list_proposals(ProposalState.PENDING)
            if p.requested_by == "maria"
        ]
        assert [
            r.action.payload.get("kind")
            for r in drafts
            if r is not None and r.action.kind == ActionKind.REVIEW_POST
        ] == ["followup"]
    finally:
        await h.close()


async def test_pushes_settle_and_a_newer_push_stops_the_older_ones_jobs(
    tmp_path: Path,
) -> None:
    """With reviews on every update, a push's review waits for more pushes, and a
    newer push stops the jobs nobody asked for that still work on the older commit."""
    from auto_maintainer.domain.records import JobStatus
    from auto_maintainer.playbooks.requests import SETTLE_SECONDS

    h = await Harness.create(
        tmp_path, layer={"extends": ["dco"], "review": {"trigger": "events"}}
    )
    try:
        _answers(h)
        h.forge.put_pr(_pr(42, "a" * 40))
        await h.poll()
        assert len(_kinds(h, "review")) == 1, "a new PR is reviewed at once"
        pr = await h.forge.get_pr(REPO, 42)
        h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))
        await h.poll()
        waiting = [
            j
            for j in await h.store.list_jobs([JobStatus.QUEUED], repo=REPO, number=42)
            if j.playbook in ("review", "followup")
        ]
        assert waiting and len(_kinds(h, "review")) == 1, "the push's jobs wait"
        h.forge.put_pr(pr.model_copy(update={"head_sha": "c" * 40}))
        await h.poll()
        for job in waiting:
            stopped = await h.store.get_job(job.id)
            assert stopped is not None and stopped.status == JobStatus.CANCELLED
            assert "newer push" in (stopped.error or "")
        h.clock.advance(seconds=SETTLE_SECONDS + 1)
        await h.settle()
        followups = _kinds(h, "followup")
        assert len(followups) == 1 and len(_kinds(h, "review")) == 1, (
            "one follow-up, of the newest commit"
        )
    finally:
        await h.close()


async def test_a_recorded_review_makes_the_next_push_a_follow_up(
    tmp_path: Path,
) -> None:
    """A review nobody posted (recorded in shadow) still counts: the next commit
    gets a follow-up — blind full review in turn 1, then reconciling the recorded
    findings in turn 2 — not another first review."""
    from auto_maintainer.playbooks.requests import SETTLE_SECONDS
    from auto_maintainer.testing.fakes import report

    h = await Harness.create(
        tmp_path,
        layer={
            "extends": ["dco"],
            "review": {"trigger": "events", "followup_mode": "blind_full"},
        },
    )
    try:
        _answers(h)
        h.runner.on("followup", lambda t: report("# Independent review\n\nLooks good."))
        h.runner.on(
            "form",
            lambda t: {
                "statuses": [{"id": "F1", "status": "resolved"}],
                "new_findings": [],
                "recommendation": "Ready",
            },
        )
        h.forge.put_pr(_pr(42, "a" * 40))
        await h.poll()
        assert len(_kinds(h, "review")) == 1
        assert not h.forge.writes_of("create_review"), "recorded in shadow only"
        pr = await h.forge.get_pr(REPO, 42)
        h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))
        await h.poll()
        h.clock.advance(seconds=SETTLE_SECONDS + 1)
        await h.settle()
        assert len(_kinds(h, "review")) == 1, "no second full review"
        [followup] = _kinds(h, "followup")
        assert "Missing case" not in followup.prompt, "turn 1 is a blind full review"
        [form] = _kinds(h, "form")
        assert "Missing case" in form.prompt, (
            "turn 2 reconciles the recorded findings against the blind review"
        )
    finally:
        await h.close()


async def test_a_new_review_supersedes_older_head_review_drafts_and_items(
    tmp_path: Path,
) -> None:
    """Requested review drafts outlive a push, then are superseded once a new review
    runs at a newer head (even when requested by another reviewer). A skipped review
    request leaves existing drafts untouched."""
    from auto_maintainer.domain.snapshot import IssueComment

    h = await Harness.create(tmp_path, layer={"extends": ["dco"]})
    try:
        _answers(h)
        h.forge.put_pr(_pr(42, "1" * 40))
        await h.poll()

        # First review at head 1... for maria.
        await h.emit(_request(42, by="maria"))
        pending_1 = await h.store.list_proposals(ProposalState.PENDING)
        assert len(pending_1) == 1
        draft_1 = await h.store.get_action(pending_1[0].action_id)
        assert draft_1 is not None and draft_1.action.head_sha == "1" * 40

        # Push head 2...: maria's requested draft stays pending until a new review runs.
        pr = await h.forge.get_pr(REPO, 42)
        h.forge.put_pr(pr.model_copy(update={"head_sha": "2" * 40}))
        await h.poll()
        assert [p.id for p in await h.store.list_proposals(ProposalState.PENDING)] == [
            pending_1[0].id
        ]

        # Unauthorized /am review skips and must not supersede existing drafts.
        pr = await h.forge.get_pr(REPO, 42)
        h.forge.put_pr(
            pr.model_copy(
                update={
                    "comments": [
                        IssueComment(id=9, author="outsider", body="/am review")
                    ]
                }
            )
        )
        await h.poll()
        assert [p.id for p in await h.store.list_proposals(ProposalState.PENDING)] == [
            pending_1[0].id
        ]

        # Another reviewer (walt) triggers a review at head 2...: maria's older draft
        # at head 1... is superseded and only walt's draft at head 2... remains pending.
        await h.emit(_request(42, by="walt"))
        pending_2 = await h.store.list_proposals(ProposalState.PENDING)
        assert len(pending_2) == 1
        draft_2 = await h.store.get_action(pending_2[0].action_id)
        assert draft_2 is not None and draft_2.action.head_sha == "2" * 40
        assert pending_2[0].requested_by == "walt"
        old_prop = await h.store.get_proposal(pending_1[0].id)
        assert old_prop is not None and old_prop.state == ProposalState.SUPERSEDED
    finally:
        await h.close()


async def test_a_followup_review_supersedes_older_head_pending_review_drafts(
    tmp_path: Path,
) -> None:
    """When a PR already has a posted review, triggering a follow-up at head c
    supersedes unposted follow-up drafts from an earlier head b."""
    h = await Harness.create(tmp_path, layer={"extends": ["dco"]})
    try:
        _answers(h)
        h.forge.put_pr(_pr(42, "a" * 40))
        await h.poll()

        # First review at head a, posted so subsequent commits run followup.
        await h.emit(_request(42, by="maria"))
        [first] = await h.store.list_proposals(ProposalState.PENDING)
        await h.service.pipeline.approve(first.id, "maria")
        await h.settle()

        # Head b: maria requests a follow-up, leaving its draft pending.
        pr = await h.forge.get_pr(REPO, 42)
        h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))
        await h.poll()
        await h.emit(_request(42, by="maria"))
        pending_b = await h.store.list_proposals(ProposalState.PENDING)
        assert pending_b
        b_review = [
            p
            for p in pending_b
            if (await h.store.get_action(p.action_id)).action.kind
            == ActionKind.REVIEW_POST
        ]
        assert len(b_review) == 1

        # Head c: walt triggers a follow-up -> supersedes maria's pending follow-up at b.
        pr = await h.forge.get_pr(REPO, 42)
        h.forge.put_pr(pr.model_copy(update={"head_sha": "c" * 40}))
        await h.poll()
        await h.emit(_request(42, by="walt"))
        pending_c = await h.store.list_proposals(ProposalState.PENDING)
        assert pending_c
        for p in pending_c:
            rec = await h.store.get_action(p.action_id)
            assert rec is not None and rec.action.head_sha == "c" * 40
        old = await h.store.get_proposal(b_review[0].id)
        assert old is not None and old.state == ProposalState.SUPERSEDED
    finally:
        await h.close()
