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

"""Review states, review results, and how they render (design 5.6)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from .actions import ActionKind, ActionStatus, InlineComment
from .diffs import Ranges, fits, hunk_of
from .ids import same_commit, short_sha
from .markers import REVIEW_KINDS, parse_markers
from .profile import RepoProfile
from .records import ActionRecord
from .snapshot import PrSnapshot, PrState, ReviewEventState


class ReviewState(StrEnum):
    NEW_REVIEW = "NEW_REVIEW"
    FOLLOWUP_REVIEW = "FOLLOWUP_REVIEW"
    APPROVED_NEW_COMMITS = "APPROVED_NEW_COMMITS"
    UP_TO_DATE = "UP_TO_DATE"
    SELF_PR = "SELF_PR"
    DRAFT = "DRAFT"
    CLOSED = "CLOSED"


class ReviewClassification(BaseModel):
    state: ReviewState
    reviewed_sha: str | None = None
    latest_review_state: str | None = None
    latest_review_id: int | None = None
    latest_comment_id: int | None = None


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def classify_review_state(
    pr: PrSnapshot,
    identities: set[str],
    legacy_markers: list[str] | None = None,
    include_drafts: bool = False,
    own_actions: frozenset[str] = frozenset(),
) -> ReviewClassification:
    """Classify where ``pr`` stands relative to the service's own reviews.

    ``identities`` are the logins whose reviews count as the service's (lowercase
    or not). Only reviews and comments carrying a review marker count, so a review a
    person wrote by hand never does, even when the service acts as that person's
    account; a dismissed review with no body does not either. A review by anyone
    else counts too when its marker names one of ``own_actions``: a draft of this
    service that a maintainer posted as themselves. A marker alone never does, so
    nobody can fake a review.
    """
    if pr.state != PrState.OPEN:
        return ReviewClassification(state=ReviewState.CLOSED)
    if pr.is_draft and not include_drafts:
        return ReviewClassification(state=ReviewState.DRAFT)
    ids = {i.lower() for i in identities}
    if pr.author.lower() in ids:
        return ReviewClassification(state=ReviewState.SELF_PR)

    events: list[tuple[datetime, str, str | None, int | None, int | None]] = []

    def ours(author: str, body: str) -> bool:
        if author.lower() in ids:
            return True
        return bool(own_actions) and any(
            m.action in own_actions for m in parse_markers(body)
        )

    for r in pr.reviews:
        if not ours(r.author, r.body) or r.state == ReviewEventState.PENDING:
            continue
        if r.state == ReviewEventState.DISMISSED and not r.body.strip():
            continue
        markers = [
            m for m in parse_markers(r.body, legacy_markers) if m.kind in REVIEW_KINDS
        ]
        if not markers:
            continue
        sha = next((m.sha for m in reversed(markers) if m.sha), r.commit_sha)
        events.append((r.submitted_at or _EPOCH, r.state.value, sha, r.id, None))
    for c in pr.comments:
        if not ours(c.author, c.body):
            continue
        markers = [
            m for m in parse_markers(c.body, legacy_markers) if m.kind in REVIEW_KINDS
        ]
        if not markers:
            continue
        sha = next((m.sha for m in reversed(markers) if m.sha), None)
        events.append(
            (c.updated_at or c.created_at or _EPOCH, "COMMENTED", sha, None, c.id)
        )

    if not events:
        return ReviewClassification(state=ReviewState.NEW_REVIEW)
    events.sort(key=lambda e: e[0])
    _, latest_state, latest_sha, review_id, comment_id = events[-1]
    reviewed_sha = latest_sha or next((e[2] for e in reversed(events) if e[2]), None)
    current = same_commit(latest_sha, pr.head_sha)
    if latest_state == ReviewEventState.APPROVED:
        state = ReviewState.UP_TO_DATE if current else ReviewState.APPROVED_NEW_COMMITS
    else:
        state = ReviewState.UP_TO_DATE if current else ReviewState.FOLLOWUP_REVIEW
    return ReviewClassification(
        state=state,
        reviewed_sha=reviewed_sha,
        latest_review_state=latest_state,
        latest_review_id=review_id,
        latest_comment_id=comment_id,
    )


# ---------------------------------------------------------------------------
# Review results returned by agents.
# ---------------------------------------------------------------------------

Severity = Literal["critical", "major", "minor", "nit"]
BLOCKING_SEVERITIES: frozenset[str] = frozenset({"critical", "major"})
"""Severities that justify blocking merge and posting a GitHub inline review thread;
``minor`` and ``nit`` render in a collapsible non-blocking section of the main comment
so they never trigger ``threads_resolved`` merge gates."""


class Finding(BaseModel):
    id: str = Field(description="Stable ID such as F1.")
    severity: Severity
    category: str = Field(
        description="correctness, design, reuse, tests, docs, metadata, or a profile category."
    )
    title: str
    body: str = Field(description="What is wrong, the trigger, and the evidence.")
    path: str | None = None
    line: int | None = None
    start_line: int | None = None
    suggestion: str | None = Field(
        default=None, description="Replacement code for the line range, if any."
    )
    verified: bool | None = None


class DismissedFinding(BaseModel):
    title: str
    reason: str


class TestRun(BaseModel):
    command: str
    where: str = ""
    result: str
    skipped_reason: str | None = None


class QualityVerdict(BaseModel):
    """The reviewing agent's judgment of the PR's quality, following the repository's
    quality guide (``review.quality``). Internal: never posted."""

    score: int = Field(
        ge=0,
        le=100,
        description="0 to 100, as the quality guide you were given defines it.",
    )
    reason: str = Field(
        default="",
        description="What most decides the score, in plain words (Markdown).",
    )
    reasons: dict[str, str] = Field(
        default_factory=dict,
        description="The reason in each language you were asked for, keyed by its "
        "code: plain words for a maintainer new to the PR, no code or file names "
        "(Markdown).",
    )
    """The dashboard shows each person the reason in their language, else ``reason``."""
    checks: dict[str, bool | None] = Field(
        default_factory=dict,
        description="Each check you were asked for: true when the PR meets it, false "
        "when it does not, null when it does not apply.",
    )
    """The basics the agent checked before scoring, by area (``playbooks.prompts.
    QUALITY_CHECKS``), for reviewers to see at a glance."""

    @field_validator("checks", mode="before")
    @classmethod
    def _flags(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return {}
        return {str(k): v for k, v in value.items() if v is None or isinstance(v, bool)}

    @field_validator("score", mode="before")
    @classmethod
    def _round(cls, value: Any) -> Any:
        if isinstance(value, float):
            return round(value)
        return value

    @field_validator("reasons", mode="before")
    @classmethod
    def _texts(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return {}
        return {str(k): v.strip() for k, v in value.items() if isinstance(v, str)}

    @model_validator(mode="after")
    def _one_reason(self) -> QualityVerdict:
        if not self.reason and self.reasons:
            self.reason = self.reasons.get("en") or next(iter(self.reasons.values()))
        return self


def _lenient_quality(value: Any) -> Any:
    """A quality the agent got wrong is dropped rather than failing its review: a
    score outside 0 to 100 is clamped, and anything else unreadable becomes ``None``."""
    if value is None or isinstance(value, QualityVerdict):
        return value
    if isinstance(value, int | float):
        value = {"score": value}
    if not isinstance(value, dict):
        return None
    raw = value.get("score")
    if isinstance(raw, str):
        try:
            raw = float(raw.strip())
        except ValueError:
            return None
    if not isinstance(raw, int | float) or isinstance(raw, bool):
        return None
    return {
        "score": max(0, min(100, round(raw))),
        "reason": str(value.get("reason") or ""),
        "reasons": value.get("reasons") or {},
        "checks": value.get("checks") or {},
    }


_QUALITY_DESCRIPTION = (
    "Your judgment of the PR's quality, following the quality guide you were given. "
    "Internal: never mention it in the summary, the sections, or the findings."
)


class ReviewResult(BaseModel):
    """The structure every review skill returns (design 5.6)."""

    summary: str
    findings: list[Finding] = Field(default_factory=list)
    dismissed: list[DismissedFinding] = Field(default_factory=list)
    tests_run: list[TestRun] = Field(
        default_factory=list,
        description="Tests a reproduction ran on a test machine, from its record; "
        "never tests you ran yourself on this machine.",
    )
    sections: dict[str, str] = Field(default_factory=dict)
    recommendation: str
    remaining_actions: list[str] = Field(default_factory=list)
    labels: list[str] = Field(
        default_factory=list,
        description="Labels from the list you were given that this PR should carry "
        "and does not have yet; empty when none clearly applies.",
    )
    quality: QualityVerdict | None = Field(
        default=None, description=_QUALITY_DESCRIPTION
    )
    reproduction: str = Field(
        default="",
        description="When you have a test machine and the review skill says the PR "
        "needs a reproduction: the brief for the skill's reproduction agent, which the "
        "service runs (what the skill says a brief holds, and how many GPUs the run "
        "needs). Empty otherwise.",
    )

    _quality = field_validator("quality", mode="before")(_lenient_quality)


class FindingStatus(BaseModel):
    id: str
    title: str = ""
    status: Literal["resolved", "open", "partial"]
    fixed_in: str | None = None
    note: str = ""


class FollowupResult(BaseModel):
    statuses: list[FindingStatus] = Field(default_factory=list)
    new_findings: list[Finding] = Field(default_factory=list)
    summary: str = ""
    recommendation: str
    labels: list[str] = Field(
        default_factory=list,
        description="Labels from the list you were given that this PR should carry "
        "now and does not have yet; empty when none clearly applies.",
    )
    quality: QualityVerdict | None = Field(
        default=None,
        description=_QUALITY_DESCRIPTION + " Judge the PR as it is at its head now.",
    )

    _quality = field_validator("quality", mode="before")(_lenient_quality)


class RenderedReview(BaseModel):
    body: str
    comments: list[InlineComment] = Field(default_factory=list)


def _finding_heading(f: Finding) -> str:
    return f"**{f.id} · {f.severity} · {f.category}: {f.title}**"


def _inline_body(f: Finding, own_format: bool = False) -> str:
    """An inline comment: the finding's heading and body, or, when the repository's
    skill sets the format (or ``f.body`` already starts with the finding heading),
    the body as the agent wrote it."""
    text = f.body.strip()
    already_headed = bool(
        f.id and re.match(rf"^\*\*{re.escape(f.id)}\s*[·:]", text, re.IGNORECASE)
    )
    parts = (
        [text] if (own_format or already_headed) else [_finding_heading(f), "", text]
    )
    if f.suggestion:
        parts += ["", "```suggestion", f.suggestion.rstrip("\n"), "```"]
    return "\n".join(parts)


def _place_finding(
    f: Finding, diff_paths: set[str] | None, ranges: Ranges | None
) -> tuple[int, int | None] | None:
    """The lines an inline comment on ``f`` covers, or ``None`` for the body."""
    if not f.path or f.line is None:
        return None
    if diff_paths is not None and f.path not in diff_paths:
        return None
    start = f.start_line if f.start_line and f.start_line < f.line else None
    if ranges is None or fits(ranges, f.path, f.line, start) is not False:
        return f.line, start
    hunk = hunk_of(ranges, f.path, f.line)
    if hunk is None or f.suggestion:  # a suggestion replaces exactly its lines
        return None
    return f.line, (hunk[0] if hunk[0] < f.line else None)


def _finding_body_without_heading(f: Finding) -> str:
    """The finding's body without a redundant leading ``**F1 · ...**`` or
    ``#### F1 · ...`` heading line when the caller already renders its heading."""
    text = f.body.strip()
    if not text or not f.id:
        return text
    lines = text.splitlines()
    first = lines[0].strip()
    if re.match(
        rf"^(?:#{{2,6}}\s+|\*\*){re.escape(f.id)}\b",
        first,
        re.IGNORECASE,
    ):
        rest = "\n".join(lines[1:]).strip()
        return rest or text
    return text


def _advisory_block(items: list[Finding]) -> str:
    """Render non-blocking ``minor``/``nit`` findings in a collapsible details block."""
    if not items:
        return ""
    count = len(items)
    noun = "suggestion" if count == 1 else "suggestions"
    lines = [
        "<details>",
        f"<summary>Non-blocking {noun} ({count} minor/nit — do not block merge)</summary>",
        "",
    ]
    for f in items:
        where = f" (`{f.path}:{f.line}`)" if f.path and f.line else ""
        lines.append(f"- {_finding_heading(f)}{where}")
        if text := _finding_body_without_heading(f):
            lines.append(
                "\n".join(f"  {line}" if line else "" for line in text.splitlines())
            )
        if f.suggestion:
            lines.append("  ```suggestion")
            lines.extend(f"  {line}" for line in f.suggestion.rstrip("\n").splitlines())
            lines.append("  ```")
    lines += ["", "</details>"]
    return "\n".join(lines)


def converged_recommendation(
    recommendation: str,
    profile: RepoProfile,
    *,
    has_blocking: bool,
) -> tuple[str, str]:
    """Resolve ``recommendation`` against ``profile`` and enforce convergence:
    when no blocking (``critical``/``major``) issue remains open, a ``changes``
    verdict converges to ``ready`` (``blocked`` is preserved)."""
    meaning = profile.review.meaning_of(recommendation)
    if meaning is None:
        meaning = "changes" if has_blocking else "ready"
        return profile.review.recommendations[meaning], meaning
    if meaning == "changes" and not has_blocking:
        return profile.review.recommendations["ready"], "ready"
    return recommendation, meaning


_ADVISORY_DETAILS_RE = re.compile(
    r"\n*<details>\s*<summary>Non-blocking\b[\s\S]*?</details>\s*",
    re.IGNORECASE,
)
_TABLE_FINDING_ROW_RE = re.compile(
    r"^\s*\|\s*(?:\*\*|`)?(?:\[)?(F\d+)(?:\]\([^)]*\))?(?:\*\*|`)?\s*\|",
    re.IGNORECASE,
)
_TABLE_SEP_ROW_RE = re.compile(r"^\s*\|(?:\s*:?-+:?\s*\|)+\s*$")
_SUBHEADING_FINDING_RE = re.compile(
    r"^(#{2,6})\s+(?:\*\*|`)?(F\d+)(?:\*\*|`)?(?:\s*[·:\-—–\s]|$)",
    re.IGNORECASE,
)
_BULLET_FINDING_RE = re.compile(
    r"^[-*]\s+(?:\*\*|`)?(F\d+)(?:\*\*|`)?(?:\s*[·:\-—–\s]|$)",
    re.IGNORECASE,
)
_BOLD_FINDING_LINE_RE = re.compile(
    r"^\s*\*\*(F\d+)\s*[·:\-—–]",
    re.IGNORECASE,
)
_LOCATION_ONLY_LINE_RE = re.compile(r"^\s*`[^`\n]+:\d+(?:-\d+)?`\s*$")
_VERDICT_LINE_RE = re.compile(
    r"^(\*\*)(.+?)(\*\*\s*·\s*)([^·\n]*?(?:critical|major|minor|nit|no findings)[^·\n]*?)(\s*·.*)?$",
    re.IGNORECASE,
)


def _is_internal_section(heading: str, *, has_findings: bool) -> bool:
    """Whether a section heading returned by a skill is internal-only and must not
    be posted to the forge (e.g. ``Check summary (not posted)`` or a redundant
    ``Inline comments`` dump when findings are structured)."""
    clean = heading.strip().lstrip("#").strip().lower()
    if "(not posted)" in clean:
        return True
    return has_findings and clean in {"inline comments", "inline comment"}


def _has_finding_detail(text: str, finding_id: str) -> bool:
    """Whether ``text`` already contains a detail heading or bullet for ``finding_id``."""
    if not finding_id:
        return False
    pat = re.compile(
        rf"(?:^#{{2,6}}\s+|^[-*]\s+)(?:\*\*|`)?{re.escape(finding_id)}(?:\*\*|`)?(?:\s*[·:\-—–\s]|$)",
        re.IGNORECASE | re.MULTILINE,
    )
    return bool(pat.search(text))


def _severity_summary(findings: list[Finding]) -> str:
    counts = {
        sev: sum(1 for f in findings if f.severity == sev)
        for sev in ("critical", "major", "minor", "nit")
    }
    parts = [f"{n} {sev}" for sev, n in counts.items() if n > 0]
    return ", ".join(parts) if parts else "no findings"


def _prune_markdown_for_findings(
    text: str,
    dropped_ids: set[str],
    kept: list[Finding],
    recommendation: str,
    *,
    kept_ids: set[str] | None = None,
    is_findings_section: bool = False,
) -> str:
    """Remove dropped finding rows, subsections, bullets, and standalone finding
    blocks from Markdown sections and keep any leading verdict/count line in sync.

    When ``kept_ids`` is given, any finding id ``F<n>`` in a table row, subheading,
    bullet, or bold finding block that is not in ``kept_ids`` is pruned as well
    (cleaning stale rows left over from earlier filtering or skill mismatches)."""
    cleaned = _ADVISORY_DETAILS_RE.sub("\n\n", text)
    lines = cleaned.splitlines()
    out: list[str] = []
    skip_heading_level: int | None = None
    skip_bullet = False
    skip_bold_block = False

    def _is_dropped(fid: str) -> bool:
        up = fid.upper()
        if up in dropped_ids:
            return True
        return kept_ids is not None and up not in kept_ids

    for line in lines:
        stripped = line.strip()
        if skip_heading_level is not None:
            m_any_h = re.match(r"^(#{1,6})\s+", line)
            if m_any_h and len(m_any_h.group(1)) <= skip_heading_level:
                skip_heading_level = None
            else:
                continue
        if skip_bullet:
            if not stripped or line.startswith(("  ", "\t")):
                continue
            skip_bullet = False
        if skip_bold_block:
            if (
                re.match(r"^#{1,6}\s+", line)
                or _BOLD_FINDING_LINE_RE.match(line)
                or _LOCATION_ONLY_LINE_RE.match(line)
                or stripped.lower().startswith("<details>")
            ):
                skip_bold_block = False
            else:
                continue

        if dropped_ids or kept_ids is not None:
            m_sub = _SUBHEADING_FINDING_RE.match(line)
            if m_sub and _is_dropped(m_sub.group(2)):
                skip_heading_level = len(m_sub.group(1))
                continue
            m_row = _TABLE_FINDING_ROW_RE.match(line)
            if m_row and _is_dropped(m_row.group(1)):
                continue
            m_bul = _BULLET_FINDING_RE.match(line)
            if m_bul and _is_dropped(m_bul.group(1)):
                skip_bullet = True
                continue
            m_bold = _BOLD_FINDING_LINE_RE.match(line)
            if m_bold and _is_dropped(m_bold.group(1)):
                # Drop an immediately preceding bare `` `path:line` `` location line too.
                while out and not out[-1].strip():
                    out.pop()
                if out and _LOCATION_ONLY_LINE_RE.match(out[-1]):
                    out.pop()
                skip_bold_block = True
                continue

        m_verdict = _VERDICT_LINE_RE.match(line)
        if m_verdict:
            line = (
                f"{m_verdict.group(1)}{recommendation}{m_verdict.group(3)}"
                f"{_severity_summary(kept)}{m_verdict.group(5) or ''}"
            )
        out.append(line)

    # Drop any Markdown table that lost all of its data rows.
    compact: list[str] = []
    i = 0
    while i < len(out):
        if (
            i + 1 < len(out)
            and out[i].lstrip().startswith("|")
            and _TABLE_SEP_ROW_RE.match(out[i + 1])
        ):
            j = i + 2
            while j < len(out) and out[j].lstrip().startswith("|"):
                j += 1
            if j == i + 2:
                i = j
                continue
            compact.extend(out[i:j])
            i = j
            continue
        compact.append(out[i])
        i += 1

    result_text = re.sub(r"\n{3,}", "\n\n", "\n".join(compact)).strip()
    if is_findings_section and not result_text and not kept:
        return "No findings."
    return result_text


def filter_review_findings(
    result: ReviewResult, keep_ids: set[str], profile: RepoProfile
) -> ReviewResult:
    """Keep only findings in ``keep_ids``, prune dropped/stale findings from
    skill-owned ``sections``, drop internal-only sections, and recalculate
    recommendation when no blocking findings remain."""
    kept = [f for f in result.findings if f.id in keep_ids]
    kept_ids = {f.id.upper() for f in kept if f.id}
    dropped_ids = {f.id.upper() for f in result.findings if f.id} - kept_ids
    has_blocking = any(f.severity in BLOCKING_SEVERITIES for f in kept)
    rec, _ = converged_recommendation(
        result.recommendation, profile, has_blocking=has_blocking
    )
    new_sections = result.sections
    if result.sections:
        had_findings = bool(result.findings)
        new_sections = {
            k: _prune_markdown_for_findings(
                v,
                dropped_ids,
                kept,
                rec,
                kept_ids=kept_ids,
                is_findings_section=k.strip().lstrip("#").strip().lower() == "findings",
            )
            for k, v in result.sections.items()
            if not _is_internal_section(k, has_findings=had_findings)
        }
    return result.model_copy(
        update={"findings": kept, "recommendation": rec, "sections": new_sections}
    )


def filter_followup_findings(
    result: FollowupResult,
    keep_ids: set[str],
    profile: RepoProfile,
    *,
    blocking_prior_ids: set[str] | None = None,
) -> FollowupResult:
    """Keep only ``new_findings`` in ``keep_ids`` and recalculate recommendation
    when no blocking prior or new findings remain."""
    kept_new = [f for f in result.new_findings if f.id in keep_ids]
    dropped_ids = {f.id.upper() for f in result.new_findings if f.id} - {
        f.id.upper() for f in kept_new if f.id
    }
    open_prior = [s for s in result.statuses if s.status in ("open", "partial")]
    has_blocking_prior = (
        any(s.id in blocking_prior_ids for s in open_prior)
        if blocking_prior_ids is not None
        else bool(open_prior)
    )
    has_blocking = has_blocking_prior or any(
        f.severity in BLOCKING_SEVERITIES for f in kept_new
    )
    rec, _ = converged_recommendation(
        result.recommendation, profile, has_blocking=has_blocking
    )
    summary = result.summary
    if summary and dropped_ids:
        summary = _prune_markdown_for_findings(summary, dropped_ids, kept_new, rec)
    return result.model_copy(
        update={"new_findings": kept_new, "recommendation": rec, "summary": summary}
    )


def render_review(
    result: ReviewResult,
    profile: RepoProfile,
    diff_paths: set[str] | None,
    *,
    own_format: bool = False,
    ranges: Ranges | None = None,
) -> RenderedReview:
    """Render a review into a main comment and inline comments.

    A finding goes inline when it names a path in the diff and a line that the
    diff's hunks show (``ranges``, from ``diffs.commentable``), since the forge
    refuses the whole review over a comment on any other line; a range that starts
    before its hunk is cut to the hunk. The rest go in the main comment with their
    location. Sections come from the profile's template: built-in
    section names are filled from the result's fields, and any other section from
    ``result.sections``. With ``own_format`` (the repository's review skill sets
    the format) the main comment is ``result.sections`` as the agent returned them,
    in its order, when it returned any, followed by the findings listed by id, so a
    section that refers to ``F1`` can be looked up; when ``result.sections`` already
    includes a Findings section, any inline finding dropped by ``place()`` or
    ``max_inline_comments`` is appended to it instead of being discarded.
    """

    blocking = [f for f in result.findings if f.severity in BLOCKING_SEVERITIES]
    advisory = [f for f in result.findings if f.severity not in BLOCKING_SEVERITIES]
    placed = [
        (f, where)
        for f in blocking
        if (where := _place_finding(f, diff_paths, ranges)) is not None
    ]
    placed = placed[: profile.review.max_inline_comments]
    placed_keys = {id(f) for f, _ in placed}
    dropped = [
        f
        for f in blocking
        if f.path and f.line is not None and id(f) not in placed_keys
    ]
    comments = [
        InlineComment(
            path=f.path or "",
            line=line,
            start_line=start,
            body=_inline_body(f, own_format),
        )
        for f, (line, start) in placed
    ]

    def findings_text() -> str:
        if not result.findings:
            return "- No issues found."
        parts: list[str] = []
        if blocking:
            lines = []
            for f in blocking:
                where = f" (`{f.path}:{f.line}`)" if f.path and f.line else ""
                lines.append(f"- {_finding_heading(f)}{where}")
                if id(f) not in placed_keys:
                    lines.append(f"  {f.body.strip()}")
            parts.append("\n".join(lines))
        else:
            parts.append("- No blocking issues found.")
        if advisory:
            parts.append(_advisory_block(advisory))
        return "\n\n".join(parts)

    def dropped_text(items: list[Finding] | None = None) -> str:
        blocks = []
        for f in dropped if items is None else items:
            if f.path and f.line is not None:
                loc = (
                    f"{f.start_line}-{f.line}"
                    if f.start_line and f.start_line < f.line
                    else str(f.line)
                )
                where = f" (`{f.path}:{loc}`)"
            elif f.path:
                where = f" (`{f.path}`)"
            else:
                where = ""
            parts = [f"- {_finding_heading(f)}{where}"]
            if text := _finding_body_without_heading(f):
                parts.append(
                    "\n".join(f"  {line}" if line else "" for line in text.splitlines())
                )
            if f.suggestion:
                parts.append(
                    "\n".join(
                        [
                            "  ```suggestion",
                            *(
                                f"  {line}"
                                for line in f.suggestion.rstrip("\n").splitlines()
                            ),
                            "  ```",
                        ]
                    )
                )
            blocks.append("\n".join(parts))
        return "\n".join(blocks)

    def tests_text() -> str:
        if not result.tests_run:
            return "- No tests were run for this review."
        out = []
        for t in result.tests_run:
            where = f" on {t.where}" if t.where else ""
            if t.skipped_reason:
                out.append(f"- Skipped `{t.command}`{where}: {t.skipped_reason}")
            else:
                out.append(f"- `{t.command}`{where}: {t.result}")
        return "\n".join(out)

    def recommendation_text() -> str:
        lines = [f"**{result.recommendation}**"]
        lines += [f"- {a}" for a in result.remaining_actions]
        return "\n".join(lines)

    builtin = {
        "summary": lambda: result.summary.strip(),
        "findings": findings_text,
        "tests and docs": tests_text,
        "recommendation": recommendation_text,
    }
    if own_format and any(text.strip() for text in result.sections.values()):
        headings = [
            (heading.strip().lstrip("#").strip(), text.strip())
            for heading, text in result.sections.items()
            if text.strip()
            and not _is_internal_section(heading, has_findings=bool(result.findings))
        ]
        listed = next(
            (s for s in profile.review.template if s.lower() == "findings"), "Findings"
        )
        findings_idx = next(
            (i for i, (h, _) in enumerate(headings) if h.lower() == listed.lower()),
            None,
        )
        if result.findings and findings_idx is None:
            headings.append((listed, findings_text()))
        elif findings_idx is not None:
            heading, text = headings[findings_idx]
            unplaced_blocking = [
                f
                for f in blocking
                if id(f) not in placed_keys and not _has_finding_detail(text, f.id)
            ]
            undetailed_advisory = [
                f for f in advisory if not _has_finding_detail(text, f.id)
            ]
            extra_parts: list[str] = []
            if unplaced_blocking:
                extra_parts.append(dropped_text(unplaced_blocking))
            if undetailed_advisory:
                extra_parts.append(_advisory_block(undetailed_advisory))
            if extra_parts:
                headings[findings_idx] = (
                    heading,
                    "\n\n".join([text, *extra_parts]),
                )
        body = "\n\n".join(
            f"### {heading}\n\n{text}" if heading else text
            for heading, text in headings
        )
        return RenderedReview(body=body, comments=comments)
    blocks = []
    for section in profile.review.template:
        if section in result.sections:
            text = result.sections[section].strip()
            if section.lower() == "findings":
                unplaced_blocking = [
                    f
                    for f in blocking
                    if id(f) not in placed_keys and not _has_finding_detail(text, f.id)
                ]
                undetailed_advisory = [
                    f for f in advisory if not _has_finding_detail(text, f.id)
                ]
                extra_parts = [
                    p
                    for p in (
                        dropped_text(unplaced_blocking) if unplaced_blocking else "",
                        _advisory_block(undetailed_advisory)
                        if undetailed_advisory
                        else "",
                    )
                    if p
                ]
                if extra_parts:
                    text = "\n\n".join([p for p in (text, *extra_parts) if p])
        elif section.lower() in builtin:
            text = builtin[section.lower()]()
        else:
            text = "- Not assessed in this review."
        blocks.append(f"### {section}\n\n{text}")
    return RenderedReview(body="\n\n".join(blocks), comments=comments)


def missing_sections(result: ReviewResult, profile: RepoProfile) -> list[str]:
    """Template sections that neither the result nor a built-in field answers."""
    builtin = {"summary", "findings", "tests and docs", "recommendation"}
    return [
        s
        for s in profile.review.template
        if s not in result.sections and s.lower() not in builtin
    ]


def render_followup(
    result: FollowupResult,
    head_sha: str,
    previous_sha: str | None,
    profile: RepoProfile,
    *,
    diff_paths: set[str] | None = None,
    ranges: Ranges | None = None,
) -> RenderedReview:
    """Render a follow-up: a status per earlier finding, then new findings."""
    head7 = short_sha(head_sha)
    resolved = [s for s in result.statuses if s.status == "resolved"]
    if (
        result.statuses
        and len(resolved) == len(result.statuses)
        and not result.new_findings
    ):
        body = f"All earlier review comments are resolved as of `{head7}`."
        return RenderedReview(
            body=f"### Follow-up at `{head7}`\n\n{body}\n\n**{result.recommendation}**"
        )
    lines = [f"### Follow-up at `{head7}`", ""]
    if result.summary:
        lines += [result.summary.strip(), ""]
    for s in result.statuses:
        label = s.title or s.id
        if s.status == "resolved":
            lines.append(
                f"- ✅ Resolved in `{short_sha(s.fixed_in or head_sha)}`: {label}"
            )
        elif s.status == "partial":
            lines.append(f"- ◐ Partly addressed: {label}. {s.note}".rstrip())
        else:
            lines.append(f"- ⚠️ Still open: {label}. {s.note}".rstrip())
    comments: list[InlineComment] = []
    blocking_new = [f for f in result.new_findings if f.severity in BLOCKING_SEVERITIES]
    advisory_new = [
        f for f in result.new_findings if f.severity not in BLOCKING_SEVERITIES
    ]
    if blocking_new:
        lines += ["", "### New findings", ""]
        for f in blocking_new:
            where = f" (`{f.path}:{f.line}`)" if f.path and f.line else ""
            lines.append(f"- {_finding_heading(f)}{where}")
            lines.append(f"  {f.body.strip()}")
            placed = _place_finding(f, diff_paths, ranges)
            if placed is not None:
                line, start = placed
                comments.append(
                    InlineComment(
                        path=f.path or "",
                        line=line,
                        start_line=start,
                        body=_inline_body(f),
                    )
                )
    if advisory_new:
        lines += ["", _advisory_block(advisory_new)]
    lines += ["", "### Recommendation", "", f"**{result.recommendation}**"]
    return RenderedReview(
        body="\n".join(lines).strip(),
        comments=comments[: profile.review.max_inline_comments],
    )


# ---------------------------------------------------------------------------
# Quality: the reviewing agent's judgment of the PR (design 5.6).
# ---------------------------------------------------------------------------

QualityBand = Literal["excellent", "good", "fair", "poor", "bad"]

QUALITY_BANDS: tuple[tuple[int, QualityBand], ...] = (
    (90, "excellent"),
    (75, "good"),
    (60, "fair"),
    (40, "poor"),
    (0, "bad"),
)
"""The lowest score of each band, best first; the default quality guide describes
the same bands to the agent."""

_COUNTED_DRAFTS = {
    ActionStatus.SHADOWED,
    ActionStatus.PROPOSED,
    ActionStatus.QUEUED,
    ActionStatus.INTENT,
    ActionStatus.SUPERSEDED,
    ActionStatus.FAILED,
}
"""Statuses of an unposted review that still state the service's latest
assessment. A draft a maintainer rejected (``denied``) does not."""


class QualityAssessment(QualityVerdict):
    """A quality an agent gave a review after it was written: for a review that had
    none, or when a maintainer asked for the PR to be scored again."""

    action_id: str
    """The ``review.post`` action it scores."""
    sha: str = ""
    at: datetime


class ReviewQuality(BaseModel):
    """A PR's quality as the agent judged it in its latest review that has one, or in
    a later assessment of that review. Internal: it never reaches a public action."""

    score: int = Field(ge=0, le=100)
    band: QualityBand
    reason: str = ""
    reasons: dict[str, str] = Field(default_factory=dict)
    """The reason by language code; ``reason`` where a language is missing."""
    checks: dict[str, bool | None] = Field(default_factory=dict)
    sha: str = ""
    """The head the judged review looked at."""
    kind: Literal["review", "followup"] = "review"
    posted: bool = True
    """Whether that review was posted, or is a draft or a shadow run."""
    action_id: str = ""
    rescored: bool = False
    """Whether the score comes from a later assessment, not from the review itself."""


def quality_band(score: int) -> QualityBand:
    """The band a score falls in."""
    for floor, band in QUALITY_BANDS:
        if score >= floor:
            return band
    return "bad"


class QuickQuality(QualityVerdict):
    """A quick score of a PR from its diff, by the same quality guide, for choosing
    what to review first. The quality its review judges (``ReviewQuality``) is the
    accurate one and takes its place once there is one. Internal."""

    sha: str = ""
    """The head it covers."""
    at: datetime
    lines: int | None = None
    """The PR's changed lines when it was scored, for ``barely_moved``."""
    paths: str | None = None
    """A digest of the PR's changed files when it was scored."""
    scored_sha: str | None = None
    """The head an agent looked at, when the score was carried over to ``sha`` from
    it (``barely_moved``)."""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def band(self) -> QualityBand:
        return quality_band(self.score)


def paths_digest(paths: Iterable[str]) -> str:
    """A short digest of a set of file paths."""
    return hashlib.sha256("\n".join(sorted(set(paths))).encode()).hexdigest()[:16]


def barely_moved(quick: QuickQuality, lines: int, paths: Iterable[str]) -> bool:
    """Whether a PR whose head moved past ``quick`` still changes the same files by
    about as many lines (within ``max(10, 5%)``), so its quick score still stands: a
    quick score orders the review queue, and an agent call for each small push cost
    about 60,000 tokens."""
    if quick.lines is None or quick.paths is None:
        return False
    if quick.paths != paths_digest(paths):
        return False
    return abs(lines - quick.lines) <= max(10, quick.lines // 20)


def review_chain(records: Iterable[ActionRecord]) -> list[ActionRecord]:
    """A PR's reviews as follow-ups build on them, oldest first: the posted
    ``review.post`` actions, then the latest one when it is a newer draft or shadow
    run."""
    reviews = sorted(
        (
            r
            for r in records
            if r.action.kind == ActionKind.REVIEW_POST
            and (r.status == ActionStatus.EXECUTED or r.status in _COUNTED_DRAFTS)
        ),
        key=lambda r: r.action.created_at,
    )
    chain = [r for r in reviews if r.status == ActionStatus.EXECUTED]
    if reviews and reviews[-1].status != ActionStatus.EXECUTED:
        chain.append(reviews[-1])
    return chain


def review_quality(
    records: Iterable[ActionRecord], assessed: QualityAssessment | None = None
) -> ReviewQuality | None:
    """The quality of one PR from its ``review.post`` actions, in any order: the
    newest review in its chain with a quality, where ``assessed`` replaces the
    quality of the review it scores. ``None`` when no review has one."""
    for record in reversed(review_chain(records)):
        verdict: QualityVerdict | None
        rescored = assessed is not None and assessed.action_id == record.action.id
        if rescored:
            verdict = assessed
        else:
            raw = (record.action.payload.get("result") or {}).get("quality")
            try:
                verdict = QualityVerdict.model_validate(_lenient_quality(raw))
            except ValueError:
                verdict = None
        if verdict is None:
            continue
        return ReviewQuality(
            score=verdict.score,
            band=quality_band(verdict.score),
            reason=verdict.reason,
            reasons=verdict.reasons,
            checks=verdict.checks,
            sha=record.action.head_sha or "",
            kind="followup"
            if record.action.payload.get("kind") == "followup"
            else "review",
            posted=record.status == ActionStatus.EXECUTED,
            action_id=record.action.id,
            rescored=rescored,
        )
    return None
