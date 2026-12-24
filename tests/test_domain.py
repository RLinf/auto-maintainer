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

"""Pure domain rules: review states, scoring, merge gate, markers, commands, CODEOWNERS, calendar."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from auto_maintainer.domain.actions import (
    Action,
    ActionKind,
    ActionStatus,
)
from auto_maintainer.domain.calendar import BusinessCalendar
from auto_maintainer.domain.codeowners import (
    code_owner_report,
    owners_for,
    owners_of_paths,
    parse_codeowners,
)
from auto_maintainer.domain.events import parse_commands
from auto_maintainer.domain.markers import build_marker, parse_markers
from auto_maintainer.domain.merge_gate import (
    MergeArm,
    evaluate_merge_gate,
    squash_message,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.profile import RepoProfile, Timing
from auto_maintainer.domain.records import ActionRecord, PrAssignee
from auto_maintainer.domain.review import (
    QualityAssessment,
    ReviewResult,
    ReviewState,
    classify_review_state,
    quality_band,
    render_review,
    review_quality,
)
from auto_maintainer.domain.review_progress import review_progress
from auto_maintainer.domain.scoring import (
    DEFAULT_RUBRIC,
    Evaluation,
    Rubric,
    StageGoal,
    priority_key,
    recompute,
)
from auto_maintainer.domain.snapshot import (
    CheckConclusion,
    CheckRun,
    CheckStatus,
    Commit,
    IssueComment,
    Mergeable,
    PrFile,
    RepoInfo,
    Review,
    ReviewEventState,
    ReviewThread,
    ThreadComment,
)
from auto_maintainer.testing.fakes import make_pr

BOT = "bot[bot]"
T0 = datetime(2026, 1, 5, 9, tzinfo=UTC)


def _review(
    state: ReviewEventState,
    sha: str,
    minutes: int = 0,
    author: str = BOT,
    body: str | None = None,
) -> Review:
    """A review; by default one the service posted, with its marker."""
    return Review(
        id=minutes + 1,
        author=author,
        state=state,
        commit_sha=sha,
        submitted_at=T0 + timedelta(minutes=minutes),
        body=build_marker("review", 42, sha, f"act_{minutes}") + "\nx"
        if body is None
        else body,
    )


class TestReviewState:
    def test_new_self_draft_closed(self) -> None:
        assert classify_review_state(make_pr(), {BOT}).state == ReviewState.NEW_REVIEW
        assert (
            classify_review_state(make_pr(author=BOT), {BOT}).state
            == ReviewState.SELF_PR
        )
        assert (
            classify_review_state(make_pr(is_draft=True), {BOT}).state
            == ReviewState.DRAFT
        )
        assert (
            classify_review_state(
                make_pr(is_draft=True), {BOT}, include_drafts=True
            ).state
            == ReviewState.NEW_REVIEW
        )

    def test_followup_and_up_to_date(self) -> None:
        pr = make_pr(
            sha="b" * 40, reviews=[_review(ReviewEventState.COMMENTED, "a" * 40)]
        )
        cls = classify_review_state(pr, {BOT})
        assert cls.state == ReviewState.FOLLOWUP_REVIEW and cls.reviewed_sha == "a" * 40
        assert (
            classify_review_state(
                pr.model_copy(update={"head_sha": "a" * 40}), {BOT}
            ).state
            == ReviewState.UP_TO_DATE
        )

    def test_approved_new_commits(self) -> None:
        pr = make_pr(
            sha="b" * 40, reviews=[_review(ReviewEventState.APPROVED, "a" * 40)]
        )
        assert (
            classify_review_state(pr, {BOT}).state == ReviewState.APPROVED_NEW_COMMITS
        )

    def test_marked_comments_count_and_unmarked_do_not(self) -> None:
        plain = IssueComment(id=1, author=BOT, body="thanks", created_at=T0)
        assert (
            classify_review_state(make_pr(comments=[plain]), {BOT}).state
            == ReviewState.NEW_REVIEW
        )
        marked = IssueComment(
            id=2,
            author=BOT,
            body=build_marker("review", 42, "a" * 40, "act_1") + "\nbody",
            created_at=T0,
        )
        assert (
            classify_review_state(make_pr(comments=[marked]), {BOT}).state
            == ReviewState.UP_TO_DATE
        )
        legacy = IssueComment(
            id=3, author="lead", body="<!-- old-bot: sha=abcdef1 -->", created_at=T0
        )
        pr = make_pr(comments=[legacy])
        assert (
            classify_review_state(
                pr, {"lead"}, [r"<!--\s*old-bot:\s*sha=([0-9a-f]{7,40})\s*-->"]
            ).state
            == ReviewState.FOLLOWUP_REVIEW
        )

    def test_a_review_written_by_hand_does_not_count(self) -> None:
        """The service may act as a maintainer's own account; that maintainer's own
        approval is not a review by the service."""
        lgtm = _review(ReviewEventState.APPROVED, "a" * 40, body="LGTM!")
        pr = make_pr(sha="a" * 40, reviews=[lgtm])
        assert classify_review_state(pr, {BOT}).state == ReviewState.NEW_REVIEW
        ours = _review(ReviewEventState.COMMENTED, "a" * 40, minutes=1)
        pr = make_pr(sha="a" * 40, reviews=[ours, lgtm])
        cls = classify_review_state(pr, {BOT})
        assert cls.state == ReviewState.UP_TO_DATE
        assert cls.latest_review_state == "COMMENTED"

    def test_dismissed_without_body_is_ignored(self) -> None:
        pr = make_pr(reviews=[_review(ReviewEventState.DISMISSED, "a" * 40, body="")])
        assert classify_review_state(pr, {BOT}).state == ReviewState.NEW_REVIEW


def test_render_review_puts_diff_findings_inline() -> None:
    profile = RepoProfile(repo="acme/widget")
    result = ReviewResult.model_validate(
        {
            "summary": "S",
            "findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "correctness",
                    "title": "A",
                    "body": "a",
                    "path": "x.py",
                    "line": 3,
                    "suggestion": "y = 1",
                },
                {
                    "id": "F2",
                    "severity": "minor",
                    "category": "docs",
                    "title": "B",
                    "body": "b",
                    "path": "README.md",
                    "line": 1,
                },
            ],
            "recommendation": "Changes requested",
        }
    )
    out = render_review(result, profile, {"x.py"})
    assert [c.path for c in out.comments] == [
        "x.py"
    ] and "```suggestion" in out.comments[0].body
    assert (
        out.body.startswith("### Summary")
        and "(`x.py:3`)" in out.body
        and "  b" in out.body
    )


DIFF = """diff --git a/x.py b/x.py
index 1..2 100644
--- a/x.py
+++ b/x.py
@@ -10,6 +10,8 @@ def f():
 a
+b
+c
 d
@@ -40 +42,2 @@
-e
+f
+g
diff --git a/gone.py b/gone.py
--- a/gone.py
+++ /dev/null
@@ -1,3 +0,0 @@
-x
-y
-z
diff --git a/new.py b/new.py
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+p
+q
"""


def test_the_lines_a_diff_shows_are_where_inline_comments_go() -> None:
    from auto_maintainer.domain.diffs import commentable, fits, hunk_of

    ranges = commentable(DIFF)
    assert ranges["x.py"] == {
        "LEFT": [(10, 15), (40, 40)],
        "RIGHT": [(10, 17), (42, 43)],
    }
    assert ranges["gone.py"] == {"LEFT": [(1, 3)], "RIGHT": []}
    assert ranges["new.py"]["RIGHT"] == [(1, 2)]
    assert fits(ranges, "x.py", 12, 10) is True
    assert fits(ranges, "x.py", 42, 17) is False  # spans two hunks
    assert fits(ranges, "x.py", 30) is False
    assert fits(ranges, "x.py", 40, side="LEFT") is True
    assert fits(ranges, "elsewhere.py", 1) is None  # the diff does not reach it
    assert hunk_of(ranges, "x.py", 43) == (42, 43)


def test_render_review_puts_only_lines_the_diff_shows_inline() -> None:
    from auto_maintainer.domain.diffs import commentable

    def finding(n: int, line: int, start: int | None = None, **kw: str) -> dict:
        return {
            "id": f"F{n}",
            "severity": "major",
            "category": "correctness",
            "title": f"T{n}",
            "body": f"body {n}",
            "path": "x.py",
            "line": line,
            "start_line": start,
            **kw,
        }

    result = ReviewResult.model_validate(
        {
            "summary": "S",
            "findings": [
                finding(1, 12),
                finding(2, 30),  # between the hunks
                finding(3, 43, 35),  # starts before its hunk: cut to it
                finding(4, 43, 35, suggestion="h"),  # a suggestion keeps its lines
            ],
            "recommendation": "Changes requested",
        }
    )
    out = render_review(
        result, RepoProfile(repo="acme/widget"), {"x.py"}, ranges=commentable(DIFF)
    )
    assert [(c.line, c.start_line) for c in out.comments] == [(12, None), (43, 42)]
    assert "(`x.py:30`)" in out.body and "  body 2" in out.body
    assert "(`x.py:43`)" in out.body and "  body 4" in out.body


def test_quality_bands_and_lenient_scores() -> None:
    assert [quality_band(n) for n in (100, 90, 89, 75, 60, 59, 40, 39, 0)] == [
        "excellent",
        "excellent",
        "good",
        "good",
        "fair",
        "poor",
        "poor",
        "bad",
        "bad",
    ]
    base = {"summary": "s", "recommendation": "Ready"}
    scored = ReviewResult.model_validate({**base, "quality": {"score": 87.6}})
    assert scored.quality is not None and scored.quality.score == 88
    clamped = ReviewResult.model_validate({**base, "quality": {"score": 130}})
    assert clamped.quality is not None and clamped.quality.score == 100
    assert ReviewResult.model_validate({**base, "quality": "great"}).quality is None


def _review_record(
    kind: str, quality: int | None, minute: int, status=ActionStatus.EXECUTED
) -> ActionRecord:
    result = {"quality": {"score": quality, "reason": f"r{minute}"}} if quality else {}
    return ActionRecord(
        action=Action(
            kind=ActionKind.REVIEW_POST,
            repo="acme/widget",
            number=42,
            head_sha=f"{minute:040x}",
            payload={"body": "b", "kind": kind, "result": result},
            created_at=T0 + timedelta(minutes=minute),
        ),
        status=status,
    )


def test_quality_is_the_latest_review_that_judged_one() -> None:
    first = _review_record("review", 62, 1)
    followup = _review_record("followup", 81, 2)
    q = review_quality([followup, first])
    assert q is not None and (q.score, q.band, q.kind, q.reason) == (
        81,
        "good",
        "followup",
        "r2",
    )

    rejected = _review_record("followup", 30, 3, ActionStatus.DENIED)
    assert review_quality([first, followup, rejected]) == q, (
        "a rejected draft is ignored"
    )

    draft = _review_record("followup", 70, 4, ActionStatus.PROPOSED)
    q = review_quality([first, followup, draft])
    assert q is not None and (q.score, q.posted) == (70, False)

    unjudged = _review_record("followup", None, 5)
    q = review_quality([first, followup, unjudged])
    assert q is not None and q.score == 81, "falls back to the last review that judged"

    assessed = QualityAssessment(
        score=55, reason="again", action_id=unjudged.action.id, at=T0
    )
    q = review_quality([first, followup, unjudged], assessed)
    assert q is not None and (q.score, q.rescored, q.band) == (55, True, "poor")
    assert review_quality([_review_record("review", None, 1)]) is None


def test_a_skills_own_headings_are_not_doubled() -> None:
    result = ReviewResult.model_validate(
        {
            "summary": "s",
            "recommendation": "Ready",
            "sections": {"### 1. What settings did you use?": "A800, 8 GPUs."},
        }
    )
    out = render_review(result, RepoProfile(repo="acme/widget"), set(), own_format=True)
    assert out.body.startswith("### 1. What settings did you use?\n\nA800")


def test_a_skills_own_format_lists_the_findings_its_sections_refer_to() -> None:
    finding = {"severity": "major", "category": "docs", "title": "t"}
    result = ReviewResult.model_validate(
        {
            "summary": "s",
            "recommendation": "Changes requested",
            "sections": {"### 9. What is your recommendation?": "Fix `F1` and `F2`."},
            "findings": [
                {**finding, "id": "F1", "body": "Push it."},
                {
                    **finding,
                    "id": "F2",
                    "body": "Rename it.",
                    "path": "a.py",
                    "line": 3,
                },
            ],
        }
    )
    profile = RepoProfile(repo="acme/widget")
    out = render_review(result, profile, {"a.py"}, own_format=True)
    assert out.body == (
        "### 9. What is your recommendation?\n\nFix `F1` and `F2`.\n\n"
        "### Findings\n\n"
        "- **F1 · major · docs: t**\n  Push it.\n"
        "- **F2 · major · docs: t** (`a.py:3`)"
    )
    assert out.comments[0].body == "Rename it.", "inline text keeps the skill's form"

    own_list = result.model_copy(
        update={"sections": {**result.sections, "Findings": "- F1, F2"}}
    )
    out = render_review(own_list, profile, {"a.py"}, own_format=True)
    assert out.body.count("Findings") == 1, "a skill's own findings section stays"
    clean = result.model_copy(update={"findings": []})
    out = render_review(clean, profile, set(), own_format=True)
    assert "Findings" not in out.body


def test_minor_and_nit_findings_stay_out_of_inline_threads() -> None:
    """Only critical/major findings create GitHub inline review threads; minor/nit
    render in a collapsible non-blocking <details> block so they never trip
    threads_resolved merge gates."""
    from auto_maintainer.domain.review import (
        FollowupResult,
        converged_recommendation,
        filter_review_findings,
        render_followup,
    )

    profile = RepoProfile(repo="acme/widget")
    result = ReviewResult.model_validate(
        {
            "summary": "Summary",
            "recommendation": "Changes requested",
            "findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Real bug",
                    "body": "Crashes on empty input.",
                    "path": "x.py",
                    "line": 10,
                },
                {
                    "id": "F2",
                    "severity": "minor",
                    "category": "style",
                    "title": "Rename helper",
                    "body": "Prefer clearer name.",
                    "path": "x.py",
                    "line": 20,
                },
                {
                    "id": "F3",
                    "severity": "nit",
                    "category": "docs",
                    "title": "Typo in comment",
                    "body": "Fix typo.",
                    "path": "x.py",
                    "line": 30,
                },
            ],
        }
    )
    rendered = render_review(result, profile, {"x.py"})
    assert [c.line for c in rendered.comments] == [10]
    assert "<details>" in rendered.body
    assert "Non-blocking suggestions (2 minor/nit" in rendered.body
    assert "Rename helper" in rendered.body and "Typo in comment" in rendered.body

    # Dropping F1 via filter_review_findings automatically converges Changes requested -> Ready.
    filtered = filter_review_findings(result, {"F2", "F3"}, profile)
    assert [f.id for f in filtered.findings] == ["F2", "F3"]
    assert filtered.recommendation == "Ready"
    assert render_review(filtered, profile, {"x.py"}).comments == []

    # Same graded rule on follow-ups: only critical/major new findings go inline.
    fu = FollowupResult.model_validate(
        {
            "statuses": [{"id": "F1", "status": "resolved", "fixed_in": "b" * 40}],
            "new_findings": [
                {
                    "id": "F2",
                    "severity": "nit",
                    "category": "style",
                    "title": "Minor polish",
                    "body": "Optional cleanup.",
                    "path": "x.py",
                    "line": 12,
                }
            ],
            "recommendation": "Ready",
        }
    )
    fu_rendered = render_followup(fu, "b" * 40, "a" * 40, profile, diff_paths={"x.py"})
    assert fu_rendered.comments == []
    assert "<details>" in fu_rendered.body and "Minor polish" in fu_rendered.body
    assert converged_recommendation(
        "Changes requested", profile, has_blocking=False
    ) == (
        "Ready",
        "ready",
    )
    assert converged_recommendation("Blocked", profile, has_blocking=False) == (
        "Blocked",
        "blocked",
    )


def test_dropped_inline_findings_stay_in_the_main_comment_with_own_findings_section() -> (
    None
):
    from auto_maintainer.domain.diffs import commentable

    profile = RepoProfile(repo="acme/widget")
    result = ReviewResult.model_validate(
        {
            "summary": "s",
            "recommendation": "Changes requested",
            "sections": {
                "Summary": "One summary.",
                "Findings": "| ID | Location |\n|---|---|\n| F1 | inline |\n| F2 | inline |\n| F3 | inline |",
            },
            "findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "correctness",
                    "title": "In hunk",
                    "body": "Placed inline.",
                    "path": "x.py",
                    "line": 12,
                },
                {
                    "id": "F2",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Out of hunk",
                    "body": "Dropped by hunk check.\nSecond line.",
                    "path": "x.py",
                    "start_line": 25,
                    "line": 30,
                    "suggestion": "fixed()",
                },
                {
                    "id": "F3",
                    "severity": "minor",
                    "category": "docs",
                    "title": "Not in diff",
                    "body": "Dropped because path is not in diff.",
                    "path": "other.py",
                    "line": 5,
                },
            ],
        }
    )
    out = render_review(
        result, profile, {"x.py"}, own_format=True, ranges=commentable(DIFF)
    )
    assert [(c.path, c.line) for c in out.comments] == [("x.py", 12)]
    assert out.body.count("### Findings") == 1
    assert "Placed inline." not in out.body, "placed inline finding is not repeated"
    assert "**F2 · major · correctness: Out of hunk** (`x.py:25-30`)" in out.body
    assert "  Dropped by hunk check.\n  Second line." in out.body
    assert "  ```suggestion\n  fixed()\n  ```" in out.body
    assert "**F3 · minor · docs: Not in diff** (`other.py:5`)" in out.body
    assert "  Dropped because path is not in diff." in out.body

    capped = profile.model_copy(
        update={"review": profile.review.model_copy(update={"max_inline_comments": 0})}
    )
    over_cap = render_review(
        result, capped, {"x.py"}, own_format=True, ranges=commentable(DIFF)
    )
    assert over_cap.comments == []
    assert "**F1 · major · correctness: In hunk** (`x.py:12`)" in over_cap.body
    assert "  Placed inline." in over_cap.body

    template_override = render_review(
        result, profile, {"x.py"}, own_format=False, ranges=commentable(DIFF)
    )
    assert "**F2 · major · correctness: Out of hunk** (`x.py:25-30`)" in (
        template_override.body
    )


def test_filter_review_findings_prunes_own_format_sections_and_verdict() -> None:
    """Filtering findings on a skill-owned review prunes dropped table rows and
    #### F<n> subsections, updates leading verdict/count lines, avoids stray empty
    headings or duplicate advisory blocks, and preserves unplaced no-line findings."""
    from auto_maintainer.domain.review import filter_review_findings

    profile = RepoProfile(repo="acme/widget")
    result = ReviewResult.model_validate(
        {
            "summary": "Skill review.",
            "recommendation": "Changes requested",
            "sections": {
                "": "**Changes requested** · 1 critical, 1 major, 1 minor · head `abc1234`",
                "Reproduction": "Not run.",
                "Findings": (
                    "| ID | Severity | Category | Title | Location | Posted |\n"
                    "|---|---|---|---|---|---|\n"
                    "| F1 | Critical | correctness | Race condition | `x.py:12` | inline |\n"
                    "| F2 | Major | design | Missing guard | `x.py:99` | here |\n"
                    "| F3 | Minor | style | Rename var | `x.py:13` | here |\n\n"
                    "#### F2 — Missing guard\n\n"
                    "Long detail for F2 that must be pruned when unchecked.\n\n"
                    "#### F3 — Rename var\n\n"
                    "Detailed note for F3 that should stay without a duplicate details block."
                ),
            },
            "findings": [
                {
                    "id": "F1",
                    "severity": "critical",
                    "category": "correctness",
                    "title": "Race condition",
                    "body": "**F1 · critical · correctness: Race condition**\n\nUnsafe shared dict.",
                    "path": "x.py",
                    "line": 12,
                },
                {
                    "id": "F2",
                    "severity": "major",
                    "category": "design",
                    "title": "Missing guard",
                    "body": "Long detail for F2.",
                    "path": "x.py",
                    "line": None,
                },
                {
                    "id": "F3",
                    "severity": "minor",
                    "category": "style",
                    "title": "Rename var",
                    "body": "Detailed note for F3.",
                    "path": "x.py",
                    "line": 13,
                },
            ],
        }
    )

    # Initial render: no stray "### " for empty preamble key, F1 heading isn't doubled,
    # and F3 isn't duplicated into <details> because #### F3 is already in Findings.
    initial = render_review(result, profile, {"x.py"}, own_format=True)
    assert initial.body.startswith(
        "**Changes requested** · 1 critical, 1 major, 1 minor · head `abc1234`"
    )
    assert "### \n" not in initial.body
    assert len(initial.comments) == 1
    assert initial.comments[0].body.count("**F1") == 1
    assert "<details>" not in initial.body

    # Uncheck F1 and F2, keep only F3 (minor).
    filtered = filter_review_findings(result, {"F3"}, profile)
    assert filtered.recommendation == "Ready"
    rendered = render_review(filtered, profile, {"x.py"}, own_format=True)
    assert rendered.comments == []
    assert rendered.body.startswith("**Ready** · 1 minor · head `abc1234`")
    assert "| F1 |" not in rendered.body
    assert "| F2 |" not in rendered.body
    assert "| F3 |" in rendered.body
    assert "#### F2" not in rendered.body
    assert "Long detail for F2" not in rendered.body
    assert "#### F3 — Rename var" in rendered.body
    assert "<details>" not in rendered.body

    # Uncheck every finding -> empty table collapses to "No findings.".
    empty = filter_review_findings(result, set(), profile)
    rendered_empty = render_review(empty, profile, {"x.py"}, own_format=True)
    assert rendered_empty.body.startswith("**Ready** · no findings · head `abc1234`")
    assert "| ID |" not in rendered_empty.body
    assert "No findings." in rendered_empty.body

    # Unplaced blocking finding with line=None not detailed in Findings is still shown.
    no_line = ReviewResult.model_validate(
        {
            "summary": "s",
            "recommendation": "Changes requested",
            "sections": {"Findings": "| ID | Severity |\n|---|---|\n| F1 | Major |"},
            "findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "design",
                    "title": "Cross-file contract",
                    "body": "Needs alignment across modules.",
                }
            ],
        }
    )
    rendered_no_line = render_review(no_line, profile, {"x.py"}, own_format=True)
    assert "**F1 · major · design: Cross-file contract**" in rendered_no_line.body
    assert "Needs alignment across modules." in rendered_no_line.body


def test_filter_and_render_drop_internal_sections_stale_rows_and_bold_blocks() -> None:
    """Internal skill sections (Check summary (not posted), Inline comments) are
    never posted, stale table rows / headings absent from result.findings are
    pruned via kept_ids, and standalone bold finding blocks are pruned cleanly."""
    from auto_maintainer.domain.review import (
        _prune_markdown_for_findings,
        filter_review_findings,
    )

    profile = RepoProfile(repo="acme/widget")
    result = ReviewResult.model_validate(
        {
            "summary": "Skill review with internal sections and stale rows.",
            "recommendation": "Changes requested",
            "sections": {
                "Reproduction": "- Result: **Passed**",
                "Findings": (
                    "| ID | Severity | Summary |\n"
                    "|---|---|---|\n"
                    "| `F1` | major | Real bug |\n"
                    "| F2 | minor | Minor style |\n"
                    "| F9 | minor | Stale row already absent from findings |\n\n"
                    "#### F9 — Stale finding\n\n"
                    "Leftover detail from earlier edit."
                ),
                "Inline comments": (
                    "`x.py:20`\n\n"
                    "**F2 · minor · style: Minor style**\n\n"
                    "Duplicate inline dump."
                ),
                "Check summary (not posted)": "- Checks: preflight passed.",
            },
            "findings": [
                {
                    "id": "F1",
                    "severity": "major",
                    "category": "correctness",
                    "title": "Real bug",
                    "body": "**F1 · major · correctness: Real bug**\n\nFix crash.",
                    "path": "x.py",
                    "line": 12,
                },
                {
                    "id": "F2",
                    "severity": "minor",
                    "category": "style",
                    "title": "Minor style",
                    "body": "**F2 · minor · style: Minor style**\n\nRename local var.",
                    "path": "x.py",
                    "line": 20,
                },
            ],
        }
    )

    initial = render_review(result, profile, {"x.py"}, own_format=True)
    assert "Check summary" not in initial.body
    assert "### Inline comments" not in initial.body
    # F2 inside <details> must not repeat the **F2 · ...** heading twice.
    assert initial.body.count("**F2 · minor · style: Minor style**") == 1

    # Keeping only F1 removes F2 AND stale F9 from the table & subsections.
    filtered = filter_review_findings(result, {"F1"}, profile)
    assert "Check summary (not posted)" not in filtered.sections
    assert "Inline comments" not in filtered.sections
    rendered = render_review(filtered, profile, {"x.py"}, own_format=True)
    assert "| `F1` |" in rendered.body
    assert "| F2 |" not in rendered.body
    assert "| F9 |" not in rendered.body
    assert "Stale finding" not in rendered.body
    assert "Leftover detail" not in rendered.body
    assert "<details>" not in rendered.body

    # Standalone bold finding block with preceding location line is pruned too.
    pruned = _prune_markdown_for_findings(
        "`x.py:12`\n\n**F1 · major · correctness: Keep me**\n\nKept body.\n\n"
        "`x.py:20`\n\n**F2 · minor · style: Drop me**\n\nDropped body.",
        {"F2"},
        filtered.findings,
        "Changes requested",
        kept_ids={"F1"},
    )
    assert "Keep me" in pruned and "Kept body." in pruned
    assert "Drop me" not in pruned and "Dropped body." not in pruned
    assert "`x.py:20`" not in pruned


def test_scoring_boosts_are_capped_and_expire() -> None:
    goals = [
        StageGoal(id="A", title="a", keywords=["ascend"], boost=4),
        StageGoal(id="B", title="b", keywords=["npu"], boost=4),
        StageGoal(
            id="C",
            title="c",
            keywords=["npu"],
            boost=4,
            expires_at=T0 - timedelta(days=1),
        ),
    ]
    ev = Evaluation(
        repo="r/r",
        number=1,
        scores={"impact": 8, "urgency": 6, "strategic": 7, "readiness": 9},
    )
    out = recompute(ev, DEFAULT_RUBRIC, goals, "Ascend NPU support", now=T0)
    assert (
        out.base == 74.5 and out.boost == 5.0 and out.total == 79.5 and out.tier == "P0"
    )
    assert out.matched_goals == ["A", "B"]
    pinned = recompute(
        ev.model_copy(update={"tier_override": "P3"}), DEFAULT_RUBRIC, goals, "", now=T0
    )
    assert pinned.tier == "P3"
    with pytest.raises(ValueError, match="sum to 1.0"):
        Rubric(dimensions={"a": {"weight": 0.5}})


def _gate_pr(**kw):
    defaults = {
        "reviews": [
            Review(
                id=1,
                author="bob",
                state=ReviewEventState.APPROVED,
                commit_sha="a" * 40,
                submitted_at=T0,
            )
        ],
        "checks": [
            CheckRun(
                id=1,
                name="unit",
                workflow="CI",
                status=CheckStatus.COMPLETED,
                conclusion=CheckConclusion.SUCCESS,
            )
        ],
        "mergeable": Mergeable.MERGEABLE,
    }
    defaults.update(kw)
    return make_pr(**defaults)


def _gate(pr, profile=None, arm=True, **kw):
    profile = profile or RepoProfile.model_validate(
        {
            "repo": "acme/widget",
            "merge": {"enabled": True},
            "ci": {"required_workflows": ["CI"]},
            "labels": {"roles": {"ci_gate": "run-ci", "changes_requested": "waiting"}},
        }
    )
    a = (
        MergeArm(
            repo="acme/widget",
            number=42,
            sha=pr.head_sha,
            armed_by="maria",
            armed_at=T0,
            armer_permission=Permission.MAINTAIN,
        )
        if arm
        else None
    )
    args = {
        "reviewer_permissions": {"bob": Permission.WRITE},
        "service_identities": {BOT},
        "blocking_checks": {},
        "paused": False,
        "now": T0,
    }
    args.update(kw)
    return evaluate_merge_gate(pr, profile, RepoInfo(name="acme/widget"), a, **args)


class TestMergeGate:
    def test_merges_when_everything_holds(self) -> None:
        assert _gate(_gate_pr()).outcome == "merge"

    def test_needs_an_arm_and_a_human_approval(self) -> None:
        assert _gate(_gate_pr(), arm=False).outcome == "blocked"
        assert (
            _gate(_gate_pr(), reviewer_permissions={"bob": Permission.READ}).outcome
            == "blocked"
        )
        bot = _gate_pr(
            reviews=[
                Review(
                    id=1, author=BOT, state=ReviewEventState.APPROVED, submitted_at=T0
                )
            ]
        )
        assert (
            _gate(bot, reviewer_permissions={BOT: Permission.ADMIN}).outcome
            == "blocked"
        )

    def test_waits_for_ci_and_asks_for_the_gate_label(self) -> None:
        running = _gate_pr(
            checks=[
                CheckRun(
                    id=1, name="unit", workflow="CI", status=CheckStatus.IN_PROGRESS
                )
            ]
        )
        assert _gate(running).outcome == "wait"
        missing = _gate(_gate_pr(checks=[]))
        assert missing.outcome == "wait" and missing.needs_ci_gate

    def test_blocks_on_threads_labels_conflicts_and_hygiene(self) -> None:
        assert (
            _gate(_gate_pr(threads=[ReviewThread(id="t", is_resolved=False)])).outcome
            == "blocked"
        )
        assert _gate(_gate_pr(labels=["waiting"])).outcome == "blocked"
        assert _gate(_gate_pr(mergeable=Mergeable.CONFLICTING)).outcome == "blocked"
        assert (
            _gate(_gate_pr(), blocking_checks={"signoff": False}).outcome == "blocked"
        )
        assert _gate(_gate_pr(), paused=True).outcome == "blocked"

    def test_arm_must_match_head_and_branch_updates(self) -> None:
        moved = _gate_pr().model_copy(update={"head_sha": "b" * 40})
        a = MergeArm(
            repo="acme/widget",
            number=42,
            sha="a" * 40,
            armed_by="maria",
            armed_at=T0,
            armer_permission=Permission.MAINTAIN,
        )
        profile = RepoProfile.model_validate(
            {"repo": "acme/widget", "merge": {"enabled": True}}
        )
        result = evaluate_merge_gate(
            moved,
            profile,
            RepoInfo(name="acme/widget"),
            a,
            {"bob": Permission.WRITE},
            {BOT},
            {},
            False,
            T0,
        )
        assert result.outcome == "blocked"
        behind = _gate(_gate_pr(behind_base=True))
        assert behind.outcome == "update_branch"

    def test_squash_message_keeps_trailers_once(self) -> None:
        profile = RepoProfile.model_validate(
            {
                "repo": "acme/widget",
                "merge": {
                    "message": {
                        "preserve_trailers": ["Signed-off-by", "Co-authored-by"]
                    }
                },
            }
        )
        pr = make_pr(
            commits=[
                Commit(sha="1" * 40, message="feat: a\n\nSigned-off-by: A <a@x>"),
                Commit(
                    sha="2" * 40,
                    message="fix: b\n\nSigned-off-by: A <a@x>\nCo-authored-by: B <b@x>\nReviewed-by: C",
                ),
            ]
        )
        subject, body = squash_message(pr, profile)
        assert subject.endswith("(#42)")
        assert body == "Signed-off-by: A <a@x>\nCo-authored-by: B <b@x>"

    def test_squash_message_keeps_sign_offs_unless_the_repository_says_not(
        self,
    ) -> None:
        """A merge commit on the default branch keeps the contributors' sign-offs,
        which checks there may require, with no setting; ``[]`` keeps none."""
        pr = make_pr(
            commits=[
                Commit(sha="1" * 40, message="feat: a\n\nSigned-off-by: A <a@x>"),
                Commit(sha="2" * 40, message="Merge branch 'main' into a"),
            ]
        )
        _, body = squash_message(pr, RepoProfile(repo="acme/widget"))
        assert body == "Signed-off-by: A <a@x>"
        none = RepoProfile.model_validate(
            {"repo": "acme/widget", "merge": {"message": {"preserve_trailers": []}}}
        )
        assert squash_message(pr, none)[1] == ""


def test_markers_and_commands() -> None:
    m = parse_markers(build_marker("hygiene", 3, "f" * 40, "act_x") + "\ntext")
    assert m[0].kind == "hygiene" and m[0].pr == 3 and m[0].action == "act_x"
    cmds = parse_commands(
        "/am merge\n> /am merge cancel\n```\n/am pause\n```\n/am label bug docs\n/am nope"
    )
    assert [(c.name, c.args) for c in cmds] == [
        ("merge", []),
        ("label", ["bug", "docs"]),
    ]
    assert parse_commands("/am merge cancel")[0].name == "merge_cancel"


def test_codeowners_last_match_wins() -> None:
    rules = parse_codeowners("* @all\n/docs/ @writer\n*.py @py\n/src/core/** @core\n")
    assert owners_for(rules, "README.md") == ("all",)
    assert owners_for(rules, "docs/x.md") == ("writer",)
    assert owners_for(rules, "tools/x.py") == ("py",)
    assert owners_for(rules, "src/core/a/b.py") == ("core",)
    assert owners_of_paths(rules, ["docs/x.md", "a.py"]) == ["writer", "py"]


def test_code_owner_report_groups_files_and_reads_verdicts() -> None:
    """Files go to the owners of their last matching rule; a part counts as
    approved by a user owner's standing approval, never the author's; a team is
    only asked or not; a later comment leaves an approval standing."""
    rules = parse_codeowners(
        "* @lead\n/docs/ @writer @acme/docs\n/src/core/ @core @alice\n/vendor/\n"
    )
    sha = "b" * 40
    pr = make_pr(
        sha=sha,
        author="alice",
        files=[
            PrFile(path="src/core/a.py"),
            PrFile(path="src/core/b.py"),
            PrFile(path="docs/x.md"),
            PrFile(path="vendor/lib.c"),
            PrFile(path="README.md"),
        ],
        requested_reviewers=["lead", "walt"],
        requested_teams=["docs"],
        reviews=[
            Review(
                id=1,
                author="core",
                state=ReviewEventState.APPROVED,
                commit_sha="a" * 40,
            ),
            Review(
                id=2, author="core", state=ReviewEventState.COMMENTED, commit_sha=sha
            ),
            Review(
                id=3, author="alice", state=ReviewEventState.APPROVED, commit_sha=sha
            ),
            Review(
                id=4,
                author="writer",
                state=ReviewEventState.CHANGES_REQUESTED,
                commit_sha=sha,
            ),
        ],
    )
    report = code_owner_report(rules, pr)
    parts = {tuple(p.owners): p for p in report.parts}
    assert parts[("core", "alice")].files == ["src/core/a.py", "src/core/b.py"]
    assert parts[("core", "alice")].approved_by == ["core"], "not the author"
    assert parts[("writer", "acme/docs")].approved_by == []
    assert parts[("lead",)].files == ["README.md"]
    assert report.unowned == ["vendor/lib.c"], "a rule without owners owns nothing"
    people = {p.login: p for p in report.people}
    assert (people["core"].verdict, people["core"].at_head) == ("APPROVED", False)
    assert people["alice"].author and people["core"].files == 2
    assert people["writer"].verdict == "CHANGES_REQUESTED"
    assert people["acme/docs"].team and people["acme/docs"].requested
    assert people["lead"].requested and not people["core"].requested
    assert "walt" not in people
    assert {login: p.need for login, p in people.items()} == {
        "core": "approved",
        "alice": "author",
        "writer": "one_of",
        "acme/docs": "one_of",
        "lead": "needed",
    }
    assert report.waiting == [["writer", "acme/docs"], ["lead"]]


def test_one_owners_approval_covers_a_co_owner() -> None:
    """As on #1761: one person owns all the files and shares some with another; their
    approval leaves nobody else needed, whatever the number of parts."""
    rules = parse_codeowners("* @lin\n/rlinf/robotics/ @guo @lin\n")
    pr = make_pr(
        author="quanlu",
        files=[PrFile(path="docs/a.md"), PrFile(path="rlinf/robotics/b.py")],
        reviews=[Review(id=1, author="lin", state=ReviewEventState.APPROVED)],
    )
    report = code_owner_report(rules, pr)
    assert len(report.parts) == 2 and report.waiting == []
    people = {p.login: p.need for p in report.people}
    assert people == {"lin": "approved", "guo": "covered"}
    assert [p.covered_by for p in report.people if p.login == "guo"] == [["lin"]]


def test_business_days() -> None:
    cal = BusinessCalendar(
        Timing(holidays=[date(2026, 1, 7)], workdays=[date(2026, 1, 10)])
    )
    monday = datetime(2026, 1, 5, 10, tzinfo=UTC)
    friday = datetime(2026, 1, 9, 18, tzinfo=UTC)
    assert cal.business_days_between(monday, friday) == 3, (
        "Tue, Thu, Fri; Wed is a holiday"
    )
    assert cal.business_days_between(monday, friday + timedelta(days=1)) == 4, (
        "Sat the 10th is a working day"
    )
    assert cal.business_days_between(monday, friday + timedelta(days=2)) == 4, (
        "Sun is a weekend day"
    )


def test_commit_trailers() -> None:
    c = Commit(
        sha="1" * 40,
        message="feat: x\n\nbody\n\nSigned-off-by: A <a@x>\nCo-authored-by: B <b@x>",
    )
    assert c.trailers == [("Signed-off-by", "A <a@x>"), ("Co-authored-by", "B <b@x>")]
    assert Commit(sha="1" * 40, message="feat: x").trailers == []
    # CRLF line endings and trailer immediately following a body line.
    crlf = Commit(
        sha="2" * 40,
        message="feat: y\r\n\r\nSome body.\r\nSigned-off-by: A <a@x>\r\nCo-authored-by: B <b@x>\r\n",
    )
    assert crlf.trailers == [
        ("Signed-off-by", "A <a@x>"),
        ("Co-authored-by", "B <b@x>"),
    ]
    # Trailing `# Conflicts:` block left by git merge must not hide trailers.
    conflict = Commit(
        sha="3" * 40,
        message=(
            "Merge remote-tracking branch 'origin/main' into feat\n\n"
            "Signed-off-by: A <a@x>\n\n"
            "# Conflicts:\n#\tfoo.py\n"
        ),
    )
    assert conflict.trailers == [("Signed-off-by", "A <a@x>")]
    # Blank line between trailers keeps both; non-trailer prose earlier in body is ignored.
    gapped = Commit(
        sha="4" * 40,
        message=(
            "feat: z\n\nNote: not a trailer\nMore text.\n\n"
            "Signed-off-by: A <a@x>\n\nCo-authored-by: B <b@x>"
        ),
    )
    assert gapped.trailers == [
        ("Signed-off-by", "A <a@x>"),
        ("Co-authored-by", "B <b@x>"),
    ]


def test_review_progress_counts_each_reviewers_resolved_threads_over_time() -> None:
    """A reviewer's feedback is the threads they opened; resolved ones are
    addressed, outdated ones count apart. The author's own threads are notes. The
    timeline puts the pushes between the reviews, and each review carries the
    threads it opened."""
    head = "c" * 40

    def thread(i: int, who: str, minutes: int, resolved=False, outdated=False):
        return ReviewThread(
            id=f"t{i}",
            is_resolved=resolved,
            is_outdated=outdated,
            comments=[
                ThreadComment(
                    id=i, author=who, created_at=T0 + timedelta(minutes=minutes)
                )
            ],
        )

    pr = make_pr(
        sha=head,
        author="alice",
        created_at=T0,
        commits=[
            Commit(sha="a" * 40, committed_at=T0 - timedelta(hours=1)),
            Commit(sha="b" * 40, committed_at=T0 + timedelta(minutes=90)),
            Commit(sha=head, committed_at=T0 + timedelta(minutes=95), message="fix: x"),
        ],
        reviews=[
            Review(
                id=1,
                author="bob",
                state=ReviewEventState.CHANGES_REQUESTED,
                submitted_at=T0 + timedelta(minutes=60),
                commit_sha="a" * 40,
            ),
            Review(
                id=2,
                author="carol",
                state=ReviewEventState.APPROVED,
                submitted_at=T0 + timedelta(minutes=120),
                commit_sha=head,
            ),
            Review(
                id=3,
                author="bob",
                state=ReviewEventState.COMMENTED,
                submitted_at=T0 + timedelta(minutes=130),
                commit_sha=head,
            ),
        ],
        threads=[
            thread(1, "bob", 59, resolved=True),
            thread(2, "bob", 59, outdated=True),
            thread(3, "bob", 59),
            thread(4, "bob", 129, resolved=True),
            thread(5, "alice", 70),
        ],
        requested_reviewers=["dave"],
    )
    roles = [
        PrAssignee(
            repo=pr.repo,
            number=pr.number,
            login="erin",
            role="reviewer",
            kind="assigned",
            by="maria",
            at=T0 + timedelta(minutes=5),
        )
    ]
    progress = review_progress(pr, roles)
    people = {r.login: r for r in progress.reviewers}
    assert [r.login for r in progress.reviewers] == ["erin", "bob", "carol", "alice"], (
        "assigned reviewers first; author threads are tracked equally; dave, whom GitHub only asks, has not reviewed"
    )
    bob = people["bob"]
    assert (bob.verdict, bob.at_head, bob.reviews) == ("CHANGES_REQUESTED", False, 2)
    assert (bob.threads, bob.resolved, bob.outdated, bob.addressed) == (4, 2, 1, 0.5)
    assert (people["alice"].threads, people["alice"].resolved) == (1, 0)
    assert people["carol"].at_head and people["carol"].addressed is None
    assert people["erin"].assigned
    assert (progress.threads, progress.resolved, progress.addressed) == (5, 2, 0.4)
    assert progress.approved_at_head == ["carol"]
    assert progress.changes_requested_by == ["bob"]
    steps = [
        (e.kind, e.login, e.threads, e.resolved, e.commits) for e in progress.timeline
    ]
    assert steps == [
        ("opened", "alice", 0, 0, 1),
        ("role", "erin", 0, 0, 0),
        ("review", "bob", 3, 1, 0),
        ("review", "alice", 1, 0, 0),
        ("commits", "alice", 0, 0, 2),
        ("review", "carol", 0, 0, 0),
        ("review", "bob", 1, 1, 0),
    ]


def test_priority_ranks_by_tier_before_score() -> None:
    """An override sets a PR's tier and leaves its score, so ranking goes by tier
    first: a P0 with a low score comes before a P1 with a high one."""

    def ev(n: int, total: float, tier: str | None) -> Evaluation:
        return Evaluation(repo="a/b", number=n, total=total, tier=tier)

    pinned, scored, low = ev(1, 60.0, "P0"), ev(2, 75.0, "P1"), ev(3, 70.0, "P1")
    ranked = sorted(
        [scored, None, low, pinned], key=lambda e: priority_key(e, DEFAULT_RUBRIC)
    )
    assert ranked == [pinned, scored, low, None]


def test_a_resolution_may_only_combine_both_sides() -> None:
    from auto_maintainer.domain.conflicts import union_problem

    base = 'TARGETS="embodied reason"\n'
    ours = 'TARGETS="embodied reason agentic"\n'
    theirs = 'TARGETS="embodied reason diffusion"\n'
    # Both install targets on one line: no word is new, nothing added is lost.
    assert (
        union_problem(
            base, ours, theirs, 'TARGETS="embodied reason agentic diffusion"\n'
        )
        is None
    )
    assert "drops diffusion" in str(union_problem(base, ours, theirs, ours))
    assert "writes wild" in str(
        union_problem(
            base, ours, theirs, 'TARGETS="embodied reason agentic diffusion wild"\n'
        )
    )
    assert (
        union_problem(base, ours, theirs, "<<<<<<< HEAD\n") == "conflict markers remain"
    )
    assert union_problem(base, None, theirs, theirs) == "one side deleted the file"
    # A reStructuredText heading's underline is not a conflict marker.
    page = "Title\n=======\n"
    assert union_problem("", page, page + "more\n", page + "more\n") is None


def test_a_conflicted_file_is_of_the_first_enabled_kind_its_path_matches() -> None:
    from auto_maintainer.domain.conflicts import glob_match, kind_of

    kinds = RepoProfile(repo="acme/widget").merge.schedule.resolve.kinds
    named = {
        p: (k.name if (k := kind_of(p, kinds)) else None)
        for p in [
            "README.md",
            "docs/source-zh/a.rst",
            "examples/README.md",
            "requirements/install.sh",
            "pyproject.toml",
            "docs/conf.py",
            "src/x.py",
        ]
    }
    assert named == {
        "README.md": "readme",
        "docs/source-zh/a.rst": "docs",
        "examples/README.md": "readme",
        "requirements/install.sh": "install_targets",
        "pyproject.toml": "install_targets",
        "docs/conf.py": None,
        "src/x.py": None,
    }
    assert glob_match("docs/**", "docs/a/b.md") and not glob_match(
        "docs/*", "docs/a/b.md"
    )
    off = [k.model_copy(update={"enabled": False}) for k in kinds]
    assert kind_of("README.md", off) is None


def test_a_required_check_whose_workflow_skips_the_pr_never_runs() -> None:
    from auto_maintainer.domain.workflows import never_run

    files = {
        "docs.yml": "on:\n  pull_request:\n    paths: ['docs/**', '!docs/drafts/**']\njobs:\n  build-docs: {}\n",
        "lint.yml": "on: [pull_request]\njobs:\n  lint:\n    name: lint\n",
        "ci.yml": "on:\n  pull_request:\n    branches: [main]\njobs:\n  unit: {}\n",
    }
    assert never_run(files, ["build-docs", "lint", "DCO"], ["src/a.py"], "main") == {
        "build-docs": "workflow docs.yml: it runs only for PRs that change docs/**, !docs/drafts/**"
    }
    assert never_run(files, ["build-docs"], ["docs/a.md"], "main") == {}
    assert never_run(files, ["build-docs"], ["docs/drafts/a.md"], "main")
    assert never_run(files, ["unit"], ["src/a.py"], "release/1") == {
        "unit": "workflow ci.yml: it runs only for PRs into main"
    }


def test_the_squash_signs_off_for_the_authors_only_when_asked_and_none_did() -> None:
    from auto_maintainer.domain.merge_gate import squash_message

    unsigned = make_pr(
        commits=[
            Commit(
                sha="1" * 40,
                message="feat: a",
                author_login="alice",
                author_name="Alice",
                author_email="a@x",
            ),
            Commit(
                sha="2" * 40, message="Merge branch 'main' into a", author_login="bob"
            ),
            Commit(sha="3" * 40, message="fix: b", author_login="dependabot[bot]"),
            Commit(sha="4" * 40, message="fix: c", author_login="carol"),
        ]
    )
    plain = RepoProfile(repo="acme/widget")
    plain_body = squash_message(unsigned, plain)[1]
    assert plain_body == "Co-authored-by: carol <carol@users.noreply.github.com>"
    asked = RepoProfile.model_validate(
        {"repo": "acme/widget", "merge": {"message": {"signoff_from_authors": True}}}
    )
    _, body = squash_message(unsigned, asked)
    assert body == (
        "Signed-off-by: Alice <a@x>\n"
        "Signed-off-by: carol <carol@users.noreply.github.com>\n"
        "Co-authored-by: carol <carol@users.noreply.github.com>"
    ), body
    signed = unsigned.model_copy(
        update={
            "commits": [
                Commit(sha="5" * 40, message="feat: d\n\nSigned-off-by: Dan <d@x>")
            ]
        }
    )
    assert squash_message(signed, asked)[1] == "Signed-off-by: Dan <d@x>", (
        "a sign-off of their own is kept, and none is added"
    )


def test_squash_message_credits_commit_coauthors_and_deduplicates() -> None:
    """Squashing a multi-author PR adds Co-authored-by for other human commit
    authors (matching GitHub's default squash attribution), skips bots and
    base-branch merges, deduplicates against commit trailers case-insensitively,
    and respects preserve_trailers."""
    from auto_maintainer.domain.merge_gate import squash_message

    pr = make_pr(
        author="alice",
        commits=[
            Commit(
                sha="1" * 40,
                message="feat: core\n\nSigned-off-by: Alice <a@x>\nCo-Authored-By: Claude <noreply@anthropic.com>",
                author_login="alice",
                author_name="Alice",
                author_email="a@x",
            ),
            Commit(
                sha="2" * 40,
                message="Merge branch 'main' into feat",
                author_login="updater",
                author_name="Updater",
                author_email="u@x",
            ),
            Commit(
                sha="3" * 40,
                message="chore: bump",
                author_login="dependabot[bot]",
                author_name="dependabot[bot]",
                author_email="49699333+dependabot[bot]@users.noreply.github.com",
            ),
            Commit(
                sha="4" * 40,
                message="perf: speed up\n\nSigned-off-by: Bob <b@x>\nCo-authored-by: Claude <noreply@anthropic.com>",
                author_login="bob",
                author_name="Bob",
                author_email="b@x",
            ),
            Commit(
                sha="5" * 40,
                message="fix: second commit by bob",
                author_login="bob",
                author_name="Bob Alt",
                author_email="bob-alt@x",
            ),
            Commit(
                sha="6" * 40,
                message="docs: unlinked commit by external contributor",
                author_login=None,
                author_name="Carol",
                author_email="c@x",
            ),
            Commit(
                sha="7" * 40,
                message="fix: unlinked commit with PR author's own email",
                author_login=None,
                author_name="Alice",
                author_email="a@x",
            ),
            Commit(
                sha="8" * 40,
                message="fix: apply suggestion\r\n\r\nCo-authored-by: Dan <d@x>\r\n",
                author_login="dan",
                author_name="Dan",
                author_email="d@x",
            ),
        ],
    )
    _, body = squash_message(pr, RepoProfile(repo="acme/widget"))
    assert body.splitlines() == [
        "Signed-off-by: Alice <a@x>",
        "Signed-off-by: Bob <b@x>",
        "Co-Authored-By: Claude <noreply@anthropic.com>",
        "Co-authored-by: Dan <d@x>",
        "Co-authored-by: Bob <b@x>",
        "Co-authored-by: Carol <c@x>",
    ], body

    no_coauthors = RepoProfile.model_validate(
        {
            "repo": "acme/widget",
            "merge": {"message": {"preserve_trailers": ["Signed-off-by"]}},
        }
    )
    assert squash_message(pr, no_coauthors)[1] == (
        "Signed-off-by: Alice <a@x>\nSigned-off-by: Bob <b@x>"
    )


def test_an_approved_profile_from_before_keeps_resolving_conflicts_off() -> None:
    """The default profile turns it on, so a repository gets it through a profile
    change its maintainers approve; a lock that does not name it stays as it was."""
    from auto_maintainer.testing.harness import load_defaults

    assert not RepoProfile(repo="acme/widget").merge.schedule.resolve.enabled
    defaults, _, _ = load_defaults()
    assert defaults["merge"]["schedule"]["resolve"]["enabled"] is True


def test_thread_comment_helpers() -> None:
    from auto_maintainer.domain.snapshot import (
        comment_excerpt,
        comment_url,
        find_thread_comment,
    )

    gh = make_pr(
        url="https://github.com/acme/widget/pull/42",
        threads=[
            ReviewThread(
                id="t1",
                path="src/a.py",
                line=15,
                comments=[
                    ThreadComment(id=101, author="bot", body="**F1 · major: bug**"),
                    ThreadComment(id=102, author="alice", body="Fixed."),
                ],
            )
        ],
    )
    gl = make_pr(url="https://gitlab.example.com/acme/widget/-/merge_requests/42")
    assert (
        comment_url(gh, 101) == "https://github.com/acme/widget/pull/42#discussion_r101"
    )
    assert (
        comment_url(gl, 101)
        == "https://gitlab.example.com/acme/widget/-/merge_requests/42#note_101"
    )
    assert comment_url(make_pr(url=""), 101) == ""

    assert (
        comment_excerpt("<!-- am:review -->\n\n  First line  \nSecond") == "First line"
    )
    assert comment_excerpt("   \n\n") == ""
    assert comment_excerpt("a" * 30, limit=10) == "aaaaaaaaa…"

    found = find_thread_comment(gh, 102)
    assert found is not None
    assert found[0].id == "t1" and found[1].author == "alice"
    assert find_thread_comment(gh, 999) is None
