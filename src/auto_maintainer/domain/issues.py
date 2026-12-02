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

"""Issue classification, base priority scoring, and verification records.

Everything here is internal (scores, tiers, diagnoses, rationales). Public replies
go through the action pipeline and leak guard as ``issue.comment`` actions.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .clock import utc_now
from .scoring import Dimension, StageGoal
from .snapshot import IssueSnapshot

IssueCategory = Literal[
    "bug", "performance", "tracking", "feature", "docs", "question", "chore"
]
ISSUE_CATEGORIES: tuple[IssueCategory, ...] = (
    "bug",
    "performance",
    "tracking",
    "feature",
    "docs",
    "question",
    "chore",
)

IssueVerdict = Literal[
    "confirmed",
    "reasonable",
    "already_fixed",
    "already_supported",
    "not_reproduced",
    "needs_info",
    "invalid",
    "not_planned",
    "answered",
]
ISSUE_VERDICTS: tuple[IssueVerdict, ...] = (
    "confirmed",
    "reasonable",
    "already_fixed",
    "already_supported",
    "not_reproduced",
    "needs_info",
    "invalid",
    "not_planned",
    "answered",
)

BASE_CATEGORY_SCORES: dict[IssueCategory, float] = {
    "bug": 80.0,
    "performance": 68.0,
    "tracking": 62.0,
    "feature": 58.0,
    "docs": 45.0,
    "question": 40.0,
    "chore": 35.0,
}
"""Baseline priority score (0-100) by issue type. Bug reports start highest,
followed by performance issues and feature requests, then documentation, usage
questions, and maintenance chores."""

CATEGORY_WEIGHT = 0.35
"""Share of an agent-scored issue's base total that comes from its category's
baseline priority; the rest comes from the four scored dimensions."""

ISSUE_DIMENSIONS: dict[str, Dimension] = {
    "severity": Dimension(
        weight=0.35,
        rule="Crash, silent wrong result, data loss, security flaw, or hard blocker.",
    ),
    "impact": Dimension(
        weight=0.30,
        rule="How many users, models, environments, or core workflows are affected.",
    ),
    "strategic": Dimension(
        weight=0.20,
        rule="Alignment with the project's current roadmap, goals, and core architecture.",
    ),
    "clarity": Dimension(
        weight=0.15,
        rule="Actionable reproduction steps, logs, or a concrete, well-scoped proposal.",
    ),
}

ISSUE_TIERS: dict[str, float] = {"P0": 78.0, "P1": 65.0, "P2": 52.0}
ISSUE_FALLBACK_TIER = "P3"
ISSUE_TIER_ORDER: tuple[str, ...] = ("P0", "P1", "P2", "P3")
ISSUE_BOOST_CAP = 5.0


def tier_for_issue(total: float) -> str:
    for name in sorted(ISSUE_TIERS, key=lambda t: -ISSUE_TIERS[t]):
        if total >= ISSUE_TIERS[name]:
            return name
    return ISSUE_FALLBACK_TIER


_LABEL_HINTS: tuple[tuple[IssueCategory, tuple[str, ...]], ...] = (
    ("bug", ("bug", "defect", "regression", "crash", "error", "fix", "broken")),
    ("performance", ("perf", "performance", "speed", "memory", "oom", "latency")),
    (
        "tracking",
        (
            "tracking",
            "tracker",
            "roadmap",
            "umbrella",
            "epic",
            "call for contribution",
            "contribution tasks",
        ),
    ),
    (
        "feature",
        ("feature", "enhancement", "proposal", "rfc", "request", "new ", "support"),
    ),
    ("docs", ("doc", "docs", "documentation", "readme", "typo", "tutorial", "guide")),
    ("question", ("question", "help", "support", "discussion", "usage", "how-to")),
    ("chore", ("chore", "ci", "build", "infra", "dependencies", "refactor", "cleanup")),
)

_TITLE_PREFIX_HINTS: tuple[tuple[IssueCategory, re.Pattern[str]], ...] = (
    (
        "bug",
        re.compile(
            r"^\s*(?:\[\s*bug\s*\]|bug\b|fix(?:\([^)]+\))?:|crash\b|error\b|regression\b)",
            re.I,
        ),
    ),
    (
        "performance",
        re.compile(r"^\s*(?:\[\s*perf\s*\]|perf(?:\([^)]+\))?:|oom\b|slow\b)", re.I),
    ),
    (
        "feature",
        re.compile(
            r"^\s*(?:\[\s*(?:feature|feat|enhancement|rfc|request)\s*\]|feat(?:\([^)]+\))?:|feature\s+request\b|support\b|add\b)",
            re.I,
        ),
    ),
    (
        "docs",
        re.compile(r"^\s*(?:\[\s*docs?\s*\]|docs?(?:\([^)]+\))?:|typo\b)", re.I),
    ),
    (
        "question",
        re.compile(
            r"^\s*(?:\[\s*(?:question|help|q&a)\s*\]|how\s+to\b|how\s+do\b|why\s+does\b|question\b)",
            re.I,
        ),
    ),
    (
        "chore",
        re.compile(
            r"^\s*(?:\[\s*(?:chore|ci|build)\s*\]|(?:chore|ci|build|refactor)(?:\([^)]+\))?:)",
            re.I,
        ),
    ),
)

_BODY_HINTS: tuple[tuple[IssueCategory, tuple[str, ...]], ...] = (
    (
        "bug",
        (
            "traceback (most recent call last)",
            "runtimeerror:",
            "valueerror:",
            "typeerror:",
            "assertionerror:",
            "segmentation fault",
            "steps to reproduce",
            "expected behavior",
            "actual behavior",
            "bug report",
            "报错",
            "复现步骤",
        ),
    ),
    (
        "performance",
        (
            "out of memory",
            "cuda oom",
            "memory leak",
            "throughput",
            "bottleneck",
            "显存溢出",
        ),
    ),
    (
        "feature",
        (
            "feature request",
            "is your feature request related",
            "proposed solution",
            "would be nice to have",
            "support for",
            "新功能",
            "功能建议",
        ),
    ),
    ("docs", ("documentation", "readme", "broken link", "文档", "typo")),
    (
        "question",
        ("how to ", "how can i ", "is it possible to ", "请问", "怎么用", "如何使用"),
    ),
)


_CHECKLIST_LINE_RE = re.compile(r"^\s*[-*]\s+\[[ xX]\]\s+\S", re.MULTILINE)
_TRACKING_HINT_RE = re.compile(
    r"\b(?:tracker|tracking|roadmap|contribution\s+tasks?|call\s+for\s+contribution|"
    r"claim\s+a\s+task|task\s+list|umbrella|epic|subtasks?)\b|认领|任务列表|任务追踪",
    re.I,
)


def is_tracking_issue(issue: IssueSnapshot) -> bool:
    """Whether ``issue`` looks like a multi-task tracking / contribution-assignment issue."""
    labels_low = [lbl.strip().lower() for lbl in issue.labels if lbl.strip()]
    if any(
        any(
            tok in lbl for tok in ("tracking", "tracker", "roadmap", "umbrella", "epic")
        )
        for lbl in labels_low
    ):
        return True
    body = issue.body or ""
    checklist_count = len(_CHECKLIST_LINE_RE.findall(body))
    if checklist_count >= 5:
        return True
    return bool(
        checklist_count >= 3
        and _TRACKING_HINT_RE.search(f"{issue.title or ''}\n{body[:2500]}")
    )


def classify_issue_heuristic(issue: IssueSnapshot) -> IssueCategory:
    """Best-effort category from labels, title prefixes, checklist structure, and body keywords."""
    labels_low = [lbl.strip().lower() for lbl in issue.labels if lbl.strip()]
    for category, tokens in _LABEL_HINTS:
        if any(any(tok in lbl for tok in tokens) for lbl in labels_low):
            return category
    if is_tracking_issue(issue):
        return "tracking"
    title = issue.title or ""
    for category, pattern in _TITLE_PREFIX_HINTS:
        if pattern.search(title):
            return category
    if title.strip().endswith(("?", "？")):
        return "question"
    text = f"{title}\n{issue.body[:2000]}".lower()
    for category, phrases in _BODY_HINTS:
        if any(phrase in text for phrase in phrases):
            return category
    return "chore"


class IssueEvaluation(BaseModel):
    """An issue's internal classification and priority score."""

    repo: str
    number: int
    title: str = ""
    category: IssueCategory = "chore"
    category_override: IssueCategory | None = None
    scores: dict[str, float] = Field(default_factory=dict)
    summary: str = ""
    rationale: str = ""
    base_category: float = 35.0
    dimension_score: float = 0.0
    boost: float = 0.0
    manual_boost: float = 0.0
    total: float = 35.0
    tier: str = ISSUE_FALLBACK_TIER
    tier_override: str | None = None
    override_reason: str | None = None
    override_by: str | None = None
    override_at: datetime | None = None
    matched_goals: list[str] = Field(default_factory=list)
    evaluated_at: datetime = Field(default_factory=utc_now)
    evaluated_by: Literal["heuristic", "agent", "human"] = "heuristic"

    @property
    def effective_category(self) -> IssueCategory:
        return self.category_override or self.category

    @field_validator("scores")
    @classmethod
    def _scores_in_range(cls, value: dict[str, float]) -> dict[str, float]:
        for name, score in value.items():
            if not 0.0 <= float(score) <= 10.0:
                raise ValueError(
                    f"score for {name!r} must be in [0, 10], found {score}"
                )
        return {k: round(float(v), 1) for k, v in value.items()}


class IssueDiagnosis(BaseModel):
    """Result of verifying an issue against the repository and drafting a reply."""

    repo: str
    number: int
    category: IssueCategory = "bug"
    verdict: IssueVerdict = "needs_info"
    confidence: Literal["high", "medium", "low"] = "medium"
    summary: str = ""
    evidence: list[str] = Field(default_factory=list)
    suggested_labels: list[str] = Field(default_factory=list)
    draft_reply: str = ""
    action_id: str | None = None
    diagnosed_at: datetime = Field(default_factory=utc_now)
    diagnosed_by: str = "agent"
    requested_by: str | None = None


def recompute_issue_priority(
    evaluation: IssueEvaluation,
    goals: list[StageGoal] = (),  # type: ignore[assignment]
    haystack: str = "",
    now: datetime | None = None,
) -> IssueEvaluation:
    """Recompute ``base_category``, ``dimension_score``, ``boost``, ``total``, and
    ``tier`` from category baseline + optional agent dimension scores + stage goals."""
    now = now or utc_now()
    effective_cat = evaluation.effective_category
    base_cat = BASE_CATEGORY_SCORES.get(effective_cat, 35.0)
    if evaluation.scores:
        dim_score = round(
            10.0
            * sum(
                dim.weight * evaluation.scores.get(name, 0.0)
                for name, dim in ISSUE_DIMENSIONS.items()
            ),
            1,
        )
        base = round(
            CATEGORY_WEIGHT * base_cat + (1.0 - CATEGORY_WEIGHT) * dim_score, 1
        )
    else:
        dim_score = 0.0
        base = base_cat
    matched = [g for g in goals if g.is_live(now) and g.matches(haystack)]
    boost = round(min(sum(g.boost for g in matched), ISSUE_BOOST_CAP), 1)
    total = round(max(0.0, min(100.0, base + boost + evaluation.manual_boost)), 1)
    tier = (
        evaluation.tier_override
        if evaluation.tier_override in ISSUE_TIER_ORDER
        else tier_for_issue(total)
    )
    return evaluation.model_copy(
        update={
            "base_category": base_cat,
            "dimension_score": dim_score,
            "boost": boost,
            "total": total,
            "tier": tier,
            "matched_goals": [g.id for g in matched],
        }
    )


def heuristic_issue_evaluation(
    issue: IssueSnapshot,
    goals: list[StageGoal] = (),  # type: ignore[assignment]
    now: datetime | None = None,
) -> IssueEvaluation:
    """Immediate zero-cost baseline classification and priority before an agent runs."""
    now = now or utc_now()
    category = classify_issue_heuristic(issue)
    haystack = " ".join([issue.title, " ".join(issue.labels), issue.body[:1000]])
    ev = IssueEvaluation(
        repo=issue.repo,
        number=issue.number,
        title=issue.title,
        category=category,
        evaluated_at=now,
        evaluated_by="heuristic",
    )
    return recompute_issue_priority(ev, list(goals), haystack, now)


def issue_priority_key(evaluation: IssueEvaluation | None) -> tuple[int, float]:
    """Ascending sort key: tier rank first (P0 -> P3), then total score descending."""
    if evaluation is None:
        return (len(ISSUE_TIER_ORDER), 0.0)
    rank = (
        ISSUE_TIER_ORDER.index(evaluation.tier)
        if evaluation.tier in ISSUE_TIER_ORDER
        else len(ISSUE_TIER_ORDER)
    )
    return (rank, -evaluation.total)
