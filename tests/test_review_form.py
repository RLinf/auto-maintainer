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

"""A review in two turns (``playbooks/review_form.py``): the agent follows the review
skill as a person asks for a review and ends with the skill's report; the same agent
then fills in the fields the service posts."""

from __future__ import annotations

from pathlib import Path

import pytest

from auto_maintainer.domain.actions import ActionKind, ProposalState
from auto_maintainer.domain.agents import AgentResult, AgentTask
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.markers import build_marker
from auto_maintainer.domain.records import ReviewRecord
from auto_maintainer.domain.snapshot import Commit, PrFile, Review, ReviewEventState
from auto_maintainer.testing.fakes import make_pr, report
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.jobs import final_output

REPO = "acme/widget"
REPORT = "# Review of #42\n\n## Findings\n\nF1 · major · correctness: the last batch is skipped."
FORM = {
    "summary": "Handles empty batches; skips the last one.",
    "findings": [
        {
            "id": "F1",
            "severity": "major",
            "category": "correctness",
            "title": "The last batch is skipped",
            "body": "The loop stops one batch early.",
            "path": "src/loader.py",
            "line": 1,
        }
    ],
    "recommendation": "Changes requested",
}


@pytest.fixture
async def h(tmp_path: Path):
    harness = await Harness.create(tmp_path)
    harness.service.a.workspace.diff_text = (
        "diff --git a/src/loader.py b/src/loader.py\n--- a/src/loader.py\n"
        "+++ b/src/loader.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    harness.forge.put_pr(
        make_pr(
            number=42,
            files=[PrFile(path="src/loader.py")],
            commits=[Commit(sha="a" * 40, message="fix: loader")],
        )
    )
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.on(
        "evaluate", lambda t: {"scores": {}, "summary": "s", "rationale": "r"}
    )
    harness.runner.on("review", lambda t: report(REPORT))
    yield harness
    await harness.close()


async def _ask(h: Harness) -> None:
    await h.emit(
        Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=REPO,
            number=42,
            payload={"command": "review", "by": "maria", "source": "dashboard"},
        )
    )


def _tasks(h: Harness, kind: str) -> list[AgentTask]:
    return [t for t in h.runner.tasks if str(t.kind) == kind]


async def test_the_reviewer_is_asked_as_a_person_asks_and_fills_in_its_report(
    h: Harness,
) -> None:
    h.runner.on("form", lambda t: FORM)
    await _ask(h)
    [review] = _tasks(h, "review")
    assert review.prompt.startswith("Use the `pr-review` skill (")
    assert "to review PR #42 in acme/widget." in review.prompt.split("\n")[0]
    assert "diff --git" not in review.prompt, "the agent reads the diff itself"
    assert "Fill `quality`" not in review.prompt and "`labels`" not in review.prompt
    assert review.output_schema is None, "the review ends with the skill's report"

    [form] = _tasks(h, "form")
    assert form.resume_session == "session-1", "the agent that wrote it fills it in"
    assert form.budget == "quick" and form.mode == "read_only"
    assert form.fresh_prompt == form.prompt
    assert REPORT in form.prompt, "an agent that starts afresh has the report"
    assert "Fill `quality`" in form.prompt, "scored once the review is written"
    [draft] = await h.store.list_actions(
        repo=REPO, number=42, kinds=[ActionKind.REVIEW_POST]
    )
    assert draft.action.payload["result"]["findings"][0]["id"] == "F1"
    [job] = [j for j in await h.store.list_jobs() if j.playbook == "review"]
    steps = await h.service.progress.steps(job.id)
    assert final_output(steps, "review") == REPORT, "its final output is the report"


async def test_a_form_that_fails_runs_again_without_the_review(h: Harness) -> None:
    answers = iter(
        [
            AgentResult(
                runtime="scripted", ok=False, error="it crashed", error_kind="crash"
            ),
            FORM,
        ]
    )
    h.runner.on("form", lambda t: next(answers))
    await _ask(h)
    [job] = [j for j in await h.store.list_jobs() if j.playbook == "review"]
    assert job.status == "queued", "it runs again later"
    h.clock.advance(minutes=5)
    await h.settle()
    assert len(_tasks(h, "review")) == 1, "the report it wrote is kept"
    first, again = _tasks(h, "form")
    assert again.resume_session == first.resume_session == "session-1"
    assert await h.store.list_actions(
        repo=REPO, number=42, kinds=[ActionKind.REVIEW_POST]
    )


async def _post_first_review(h: Harness, form_result: dict | None = None) -> None:
    """Run and approve a first review at head ``a*40`` so subsequent pushes trigger follow-ups."""
    h.runner.on("form", lambda t: form_result or FORM)
    await _ask(h)
    proposals = await h.store.list_proposals(ProposalState.PENDING)
    review_proposal = None
    for p in proposals:
        rec = await h.store.get_action(p.action_id)
        if rec is not None and rec.action.kind == ActionKind.REVIEW_POST:
            review_proposal = p
            break
    assert review_proposal is not None
    await h.service.pipeline.approve(review_proposal.id, "maria")
    await h.settle()


async def test_followup_runs_blind_full_review_then_reconciles_in_same_session(
    h: Harness,
) -> None:
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    profile.review.followup_mode = "blind_full"
    await _post_first_review(h)
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))

    followup_report = (
        "# Independent Review of #42\n\n"
        "## Findings\n\n"
        "F1 · major · correctness: empty input still raises ZeroDivisionError."
    )
    h.runner.on(
        "followup",
        lambda t: AgentResult(
            runtime="scripted", ok=True, text=followup_report, session="session-fu-1"
        ),
    )
    h.runner.on(
        "form",
        lambda t: {
            "statuses": [
                {
                    "id": "F1",
                    "title": "The last batch is skipped",
                    "status": "resolved",
                    "fixed_in": "b" * 40,
                }
            ],
            "new_findings": [
                {
                    "id": "F2",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Empty input raises ZeroDivisionError",
                    "body": "Guard len(items) == 0 before dividing.",
                    "path": "src/loader.py",
                    "line": 1,
                },
                {
                    "id": "F3",
                    "severity": "minor",
                    "category": "design",
                    "title": "Out-of-hunk context note",
                    "body": "Line 99 is outside the diff hunk so it stays in the body.",
                    "path": "src/loader.py",
                    "line": 99,
                },
            ],
            "summary": "Fixed batch loop; one pre-existing bug remains.",
            "recommendation": "Changes requested",
        },
    )

    await _ask(h)

    [fu] = _tasks(h, "followup")
    assert fu.prompt.startswith("Use the `pr-review` skill (")
    assert "to review PR #42 in acme/widget." in fu.prompt.split("\n")[0]
    assert "The last batch is skipped" not in fu.prompt, "Stage 1 must be blind"
    assert "earlier.findings" not in fu.prompt
    assert "a" * 40 not in fu.prompt and "git diff" not in fu.prompt

    forms = _tasks(h, "form")
    reconcile = forms[-1]
    assert reconcile.resume_session == "session-fu-1", (
        "Stage 2 continues Stage 1's session"
    )
    assert "The last batch is skipped" in reconcile.prompt
    assert "a" * 40 in reconcile.prompt and "git diff" in reconcile.prompt
    assert "starting at `F2`" in reconcile.prompt
    assert followup_report in reconcile.prompt

    drafts = await h.store.list_actions(
        repo=REPO, number=42, kinds=[ActionKind.REVIEW_POST]
    )
    fu_draft = next(d for d in drafts if d.action.payload.get("kind") == "followup")
    assert "### New findings\n" in fu_draft.action.payload["body"]
    assert "New findings since" not in fu_draft.action.payload["body"]
    # Line 1 is in the diff hunk; line 99 is outside the diff hunk and dropped from inline.
    inline = fu_draft.action.payload["comments"]
    assert len(inline) == 1 and inline[0]["line"] == 1
    assert "Out-of-hunk context note" in fu_draft.action.payload["body"]

    [job] = [
        j
        for j in await h.store.list_jobs()
        if j.playbook == "followup" and not (j.result or {}).get("handed_to")
    ]
    steps = await h.service.progress.steps(job.id)
    assert final_output(steps, "followup") == followup_report


async def test_approved_new_commits_also_uses_blind_full_review(h: Harness) -> None:
    """Commits after an approval run the exact same blind full review + reconcile flow
    when ``review.followup_mode == 'blind_full'``."""
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    profile.review.followup_mode = "blind_full"
    bot = h.forge.login
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "b" * 40,
                "reviews": [
                    Review(
                        id=1,
                        author=bot,
                        state=ReviewEventState.APPROVED,
                        commit_sha="a" * 40,
                        body=f"Looks good.\n\n{build_marker('review', 42, 'a' * 40, 'act-1')}",
                    )
                ],
            }
        )
    )
    await h.store.add_review_record(
        ReviewRecord(
            repo=REPO,
            number=42,
            sha="a" * 40,
            kind="review",
            action_id="act-1",
            result={"findings": [], "summary": "LGTM", "recommendation": "Ready"},
        )
    )
    h.runner.on(
        "followup",
        lambda t: AgentResult(
            runtime="scripted",
            ok=True,
            text="# Full Review\n\nF1: found a race condition.",
            session="s-ap",
        ),
    )
    h.runner.on(
        "form",
        lambda t: {
            "statuses": [],
            "new_findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Race condition",
                    "body": "Shared map mutated without lock.",
                    "path": "src/loader.py",
                    "line": 1,
                }
            ],
            "summary": "Found a race condition.",
            "recommendation": "Changes requested",
        },
    )

    await _ask(h)

    [fu] = _tasks(h, "followup")
    assert "check only whether they bring a regression" not in fu.prompt
    assert "fresh, independent full review" in fu.prompt
    assert "a" * 40 not in fu.prompt

    [reconcile] = _tasks(h, "form")
    assert reconcile.resume_session == "s-ap"
    assert "no earlier findings remain open" in reconcile.prompt
    assert "starting at `F1`" in reconcile.prompt


async def test_followup_excludes_previously_resolved_findings_and_advances_next_id(
    h: Harness,
) -> None:
    """On round 3, findings already resolved in round 2 are omitted from Stage 2's open
    list, while ``next_id`` advances past all prior IDs (including resolved ones)."""
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    profile.review.followup_mode = "blind_full"
    bot = h.forge.login
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "c" * 40,
                "reviews": [
                    Review(
                        id=1,
                        author=bot,
                        state=ReviewEventState.COMMENTED,
                        commit_sha="b" * 40,
                        body=f"Follow-up.\n\n{build_marker('followup', 42, 'b' * 40, 'act-2')}",
                    )
                ],
            }
        )
    )
    await h.store.add_review_record(
        ReviewRecord(
            repo=REPO,
            number=42,
            sha="a" * 40,
            kind="review",
            action_id="act-1",
            result={
                "findings": [
                    {
                        "id": "F1",
                        "severity": "major",
                        "title": "Already fixed bug",
                        "path": "src/loader.py",
                        "line": 1,
                        "body": "Fixed in round 2.",
                    },
                    {
                        "id": "F2",
                        "severity": "major",
                        "title": "Still partial bug",
                        "path": "src/loader.py",
                        "line": 1,
                        "body": "Missing None guard.",
                    },
                ]
            },
        )
    )
    await h.store.add_review_record(
        ReviewRecord(
            repo=REPO,
            number=42,
            sha="b" * 40,
            kind="followup",
            action_id="act-2",
            result={
                "statuses": [
                    {"id": "F1", "status": "resolved", "fixed_in": "b" * 40},
                    {
                        "id": "F2",
                        "status": "partial",
                        "note": "still misses None",
                    },
                ],
                "new_findings": [
                    {
                        "id": "F3",
                        "severity": "minor",
                        "title": "Round 2 new issue",
                        "path": "src/loader.py",
                        "line": 1,
                        "body": "Added in round 2.",
                    }
                ],
            },
        )
    )
    h.runner.on(
        "followup",
        lambda t: AgentResult(
            runtime="scripted", ok=True, text="# Round 3 review", session="s-r3"
        ),
    )
    h.runner.on(
        "form",
        lambda t: {
            "statuses": [
                {"id": "F2", "status": "resolved", "fixed_in": "c" * 40},
                {"id": "F3", "status": "resolved", "fixed_in": "c" * 40},
            ],
            "new_findings": [],
            "recommendation": "Ready",
        },
    )

    await _ask(h)

    [fu] = _tasks(h, "followup")
    assert "Already fixed bug" not in fu.prompt
    assert "Still partial bug" not in fu.prompt
    assert "Round 2 new issue" not in fu.prompt

    [reconcile] = _tasks(h, "form")
    assert "Already fixed bug" not in reconcile.prompt, "F1 was resolved in round 2"
    assert "Still partial bug" in reconcile.prompt
    assert "still misses None" in reconcile.prompt
    assert "Round 2 new issue" in reconcile.prompt
    assert "starting at `F4`" in reconcile.prompt


async def test_followup_does_not_skip_reconcile_when_stage1_returns_review_json(
    h: Harness,
) -> None:
    """A custom review skill returning ``ReviewResult``-shaped JSON in Stage 1 must
    still run Stage 2 reconciliation instead of silently validating as empty
    ``FollowupResult``."""
    await _post_first_review(h)
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))

    h.runner.on(
        "followup",
        lambda t: {
            "findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Independent finding",
                    "body": "Found in Stage 1 JSON.",
                    "path": "src/loader.py",
                    "line": 1,
                }
            ],
            "summary": "Review JSON",
            "recommendation": "Changes requested",
        },
    )
    h.runner.on(
        "form",
        lambda t: {
            "statuses": [{"id": "F1", "status": "resolved", "fixed_in": "b" * 40}],
            "new_findings": [
                {
                    "id": "F2",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Independent finding",
                    "body": "Found in Stage 1 JSON.",
                    "path": "src/loader.py",
                    "line": 1,
                }
            ],
            "recommendation": "Changes requested",
        },
    )

    await _ask(h)

    forms = _tasks(h, "form")
    assert len(forms) == 2, "Stage 2 ran for both first review and follow-up"
    drafts = await h.store.list_actions(
        repo=REPO, number=42, kinds=[ActionKind.REVIEW_POST]
    )
    fu_draft = next(d for d in drafts if d.action.payload.get("kind") == "followup")
    assert len(fu_draft.action.payload["result"]["new_findings"]) == 1
    assert fu_draft.action.payload["result"]["new_findings"][0]["id"] == "F2"


async def test_followup_reconcile_failure_retries_without_rerunning_stage1(
    h: Harness,
) -> None:
    await _post_first_review(h)
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))

    h.runner.on(
        "followup",
        lambda t: AgentResult(
            runtime="scripted", ok=True, text="# Blind report", session="s-retry"
        ),
    )
    answers = iter(
        [
            AgentResult(
                runtime="scripted", ok=False, error="form crashed", error_kind="crash"
            ),
            {
                "statuses": [{"id": "F1", "status": "resolved", "fixed_in": "b" * 40}],
                "new_findings": [],
                "recommendation": "Ready",
            },
        ]
    )
    h.runner.on("form", lambda t: next(answers))

    await _ask(h)
    [job] = [
        j
        for j in await h.store.list_jobs()
        if j.playbook == "followup" and not (j.result or {}).get("handed_to")
    ]
    assert job.status == "queued"
    h.clock.advance(minutes=5)
    await h.settle()
    assert len(_tasks(h, "followup")) == 1, "Stage 1 blind report is kept"
    fu_forms = [t for t in _tasks(h, "form") if t.resume_session == "s-retry"]
    assert len(fu_forms) == 2


async def test_minor_only_review_converges_changes_requested_to_ready(
    h: Harness,
) -> None:
    """When a review has only minor/nit findings, a Changes requested verdict
    converges to Ready and leaves no GitHub inline review threads."""
    h.runner.on(
        "form",
        lambda t: {
            "summary": "Clean PR with one minor suggestion.",
            "findings": [
                {
                    "id": "F1",
                    "severity": "minor",
                    "category": "style",
                    "title": "Minor naming suggestion",
                    "body": "Consider renaming `x` to `batch`.",
                    "path": "src/loader.py",
                    "line": 1,
                }
            ],
            "recommendation": "Changes requested",
        },
    )
    await _ask(h)
    [draft] = await h.store.list_actions(
        repo=REPO, number=42, kinds=[ActionKind.REVIEW_POST]
    )
    assert draft.action.payload["recommendation"] == "Ready"
    assert draft.action.payload["comments"] == []
    assert "<details>" in draft.action.payload["body"]


async def test_filter_proposal_findings_endpoint_updates_draft_and_converges(
    h: Harness, tmp_path: Path
) -> None:
    """POST /api/proposals/{id}/findings drops unchecked findings, re-renders body
    and inline comments, and converges Changes requested -> Ready when no blocking
    findings remain."""
    from httpx import ASGITransport, AsyncClient

    from auto_maintainer.web.app import create_app

    h.runner.on(
        "form",
        lambda t: {
            "summary": "Mixed findings.",
            "findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Real bug",
                    "body": "Skips last item.",
                    "path": "src/loader.py",
                    "line": 1,
                },
                {
                    "id": "F2",
                    "severity": "nit",
                    "category": "style",
                    "title": "Nitpick",
                    "body": "Extra blank line.",
                    "path": "src/loader.py",
                    "line": 1,
                },
            ],
            "recommendation": "Changes requested",
        },
    )
    await _ask(h)
    proposals = await h.store.list_proposals(ProposalState.PENDING)
    review_prop = None
    for p in proposals:
        rec = await h.store.get_action(p.action_id)
        if rec is not None and rec.action.kind == ActionKind.REVIEW_POST:
            review_prop = p
            break
    assert review_prop is not None
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get("/auth/dev?login=maria")
        csrf = client.cookies.get("am_csrf", "")
        res = await client.post(
            f"/api/proposals/{review_prop.id}/findings",
            json={"keep_ids": ["F2"]},
            headers={"x-am-csrf": csrf},
        )
        assert res.status_code == 200, res.text
        updated = res.json()["action"]["action"]["payload"]
        assert updated["recommendation"] == "Ready"
        assert updated["comments"] == []
        assert [f["id"] for f in updated["result"]["findings"]] == ["F2"]
        assert "Real bug" not in updated["body"]
        assert "Nitpick" in updated["body"]


async def test_filter_proposal_findings_preserves_own_format_and_diff_ranges(
    h: Harness, tmp_path: Path
) -> None:
    """POST /api/proposals/{id}/findings preserves own_format (even when section
    keys are a subset of template or for pre-existing drafts without own_format),
    prunes dropped findings from sections, honors diff hunk ranges so out-of-hunk
    findings don't become invalid inline comments, and re-warms translation."""
    from httpx import ASGITransport, AsyncClient

    from auto_maintainer.playbooks.translate import drain_pretranslations
    from auto_maintainer.web.app import create_app

    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    profile.languages.internal = "zh"
    profile.review.skill = "repo:.agents/skills/review-pr/SKILL.md"
    h.forge.diffs[(REPO, 42)] = h.service.a.workspace.diff_text

    # Provide a skill-owned review whose section keys ("Summary", "Findings") are a
    # subset of the default template, plus an out-of-hunk finding (line=99) and a
    # valid in-hunk finding (line=1).
    h.runner.on(
        "form",
        lambda t: {
            "summary": "Skill review.",
            "sections": {
                "Summary": "**Changes requested** · 2 major · head `aaaaaaa`",
                "Findings": (
                    "| ID | Severity | Title |\n"
                    "|---|---|---|\n"
                    "| F1 | Major | In-hunk bug |\n"
                    "| F2 | Major | Out-of-hunk bug |\n\n"
                    "#### F2 — Out-of-hunk bug\n\n"
                    "Out of hunk detail."
                ),
            },
            "findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "correctness",
                    "title": "In-hunk bug",
                    "body": "**F1 · major · correctness: In-hunk bug**\n\nFix line 1.",
                    "path": "src/loader.py",
                    "line": 1,
                },
                {
                    "id": "F2",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Out-of-hunk bug",
                    "body": "Out of hunk detail.",
                    "path": "src/loader.py",
                    "line": 99,
                },
            ],
            "recommendation": "Changes requested",
        },
    )
    h.runner.on(
        "translate",
        lambda t: {"body": "*(中文)* 译文", "comments": ["*(中文)* 行内"]},
    )
    await _ask(h)
    await drain_pretranslations()

    proposals = await h.store.list_proposals(ProposalState.PENDING)
    review_prop = None
    for p in proposals:
        rec = await h.store.get_action(p.action_id)
        if rec is not None and rec.action.kind == ActionKind.REVIEW_POST:
            review_prop = p
            break
    assert review_prop is not None
    # Simulate a legacy draft created before own_format was persisted in payload.
    orig_rec = await h.store.get_action(review_prop.action_id)
    assert orig_rec is not None
    assert orig_rec.action.payload.get("own_format") is True
    legacy_payload = {
        k: v for k, v in orig_rec.action.payload.items() if k != "own_format"
    }
    await h.service.pipeline.save_edits(review_prop.id, "maria", legacy_payload)
    tr_before = len([t for t in h.runner.tasks if t.kind == "translate"])

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get("/auth/dev?login=maria")
        csrf = client.cookies.get("am_csrf", "")
        # Keep both F1 and F2 first: F2 (line 99, out of hunk) must NOT become inline,
        # and own_format must be inferred cleanly without injecting "### Tests and docs".
        res_both = await client.post(
            f"/api/proposals/{review_prop.id}/findings",
            json={"keep_ids": ["F1", "F2"]},
            headers={"x-am-csrf": csrf},
        )
        assert res_both.status_code == 200, res_both.text
        p_both = res_both.json()["action"]["action"]["payload"]
        assert p_both["own_format"] is True
        assert "### Tests and docs" not in p_both["body"]
        assert [(c["path"], c["line"]) for c in p_both["comments"]] == [
            ("src/loader.py", 1)
        ]
        assert p_both["comments"][0]["body"].count("**F1") == 1

        # Now drop F2 and keep only F1.
        res_one = await client.post(
            f"/api/proposals/{review_prop.id}/findings",
            json={"keep_ids": ["F1"]},
            headers={"x-am-csrf": csrf},
        )
        assert res_one.status_code == 200, res_one.text
        p_one = res_one.json()["action"]["action"]["payload"]
        assert "**Changes requested** · 1 major · head `aaaaaaa`" in p_one["body"]
        assert "| F2 |" not in p_one["body"]
        assert "#### F2" not in p_one["body"]
        assert "### Tests and docs" not in p_one["body"]

    await drain_pretranslations()
    assert len([t for t in h.runner.tasks if t.kind == "translate"]) > tr_before


async def test_adaptive_followup_uses_delta_for_small_push_and_escalates_for_large_or_force_push(
    h: Harness,
) -> None:
    """Default ``review.followup_mode='auto'`` runs a fast focused delta follow-up
    for small pushes (<= 5 files, <= 150 changed lines), escalates to a blind full
    review for larger pushes, and falls back to blind full when ``previous_sha`` is
    unreachable after a force-push."""
    await _post_first_review(h)
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))

    # 1. Small push (1 file, 2 changed lines) -> focused delta follow-up.
    h.runner.on(
        "followup",
        lambda t: AgentResult(
            runtime="scripted", ok=True, text="# Delta follow-up", session="s-delta"
        ),
    )
    h.runner.on(
        "form",
        lambda t: {
            "statuses": [{"id": "F1", "status": "resolved", "fixed_in": "b" * 40}],
            "new_findings": [],
            "summary": "Fixed F1.",
            "recommendation": "Ready",
        },
    )
    await _ask(h)

    [fu_delta] = _tasks(h, "followup")
    assert "focused delta follow-up" in fu_delta.prompt
    assert f"git diff {'a' * 40}..HEAD" in fu_delta.prompt
    assert "The last batch is skipped" in fu_delta.prompt
    form_delta = _tasks(h, "form")[-1]
    assert form_delta.budget == "quick"
    assert "do not review again or run commands" in form_delta.prompt
    delta_jobs = [
        j
        for j in await h.store.list_jobs()
        if j.playbook == "followup" and not (j.result or {}).get("handed_to")
    ]
    assert delta_jobs[-1].result["followup_scope"] == "delta"
    assert delta_jobs[-1].result["delta_files"] == 1
    assert delta_jobs[-1].result["delta_lines"] == 2

    # 2. Large push (>150 changed lines) -> escalates automatically to blind_full.
    big_diff = (
        "diff --git a/src/loader.py b/src/loader.py\n"
        "--- a/src/loader.py\n+++ b/src/loader.py\n"
        "@@ -1,1 +1,160 @@\n" + "".join(f"+line_{i} = {i}\n" for i in range(160))
    )
    h.service.a.workspace.diffs_by_range[("a" * 40, "c" * 40)] = big_diff
    h.forge.put_pr(pr.model_copy(update={"head_sha": "c" * 40}))
    await _ask(h)

    fu_big = _tasks(h, "followup")[-1]
    assert "fresh, independent full review" in fu_big.prompt
    assert "The last batch is skipped" not in fu_big.prompt
    big_jobs = [
        j
        for j in await h.store.list_jobs()
        if j.playbook == "followup" and not (j.result or {}).get("handed_to")
    ]
    assert any(j.result.get("followup_scope") == "blind_full" for j in big_jobs)

    # 3. Force-push where previous_sha is unreachable (diff None) -> falls back to blind_full.
    h.service.a.workspace.diffs_by_range[("a" * 40, "d" * 40)] = None
    h.forge.put_pr(pr.model_copy(update={"head_sha": "d" * 40}))
    await _ask(h)

    fu_force = _tasks(h, "followup")[-1]
    assert "fresh, independent full review" in fu_force.prompt
    assert "The last batch is skipped" not in fu_force.prompt
